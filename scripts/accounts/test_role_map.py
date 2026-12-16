"""One authoritative role map, isolated remote transport, and local launch readiness."""
from __future__ import annotations

import io
import fcntl
import json
import os
import shlex
import socket
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from threading import Event
from typing import Literal, Self, cast, override
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from scripts.lib.groups_file_test_support import checked_groups_file, fixture_groups_file
from scripts.lib.signal_test_support import install_signal_pid_guard
from scripts.accounts.home_test_support import scratch_account_home
from scripts.accounts.move_test_support import write_claude_move_credentials
from scripts.accounts import accounts, moves, next_moves, refusal_watch, role_map, worker_names
from scripts.accounts.nix_env_fake import fake_nix_loader, imports_with_nix_loader
from scripts.agents import member_account
from scripts.agents.test_support import write_machine_config
from scripts.lib import atomic_file, conf, limit_stops, peer_reach
from scripts.lib.file_lock import LockAvailability, probe_existing_exclusive
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import staff
from scripts.whoami import agent_accounts, usage_store
from scripts.whoami.account_test_support import store_usage, write_codex_auth

send_role_map_command = role_map.ssh_role_map


def set_fixture_test_route(home: Path, *, claude: str, codex: str = "codex2") -> None:
    path = fixture_groups_file(home)
    groups = cast(dict[str, object], json.loads(path.read_text())) if path.exists() else {}
    groups["test"] = {"claude": claude, "codex": codex}
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(json.dumps(groups))


def setUpModule() -> None:
    install_signal_pid_guard()
    _ = unittest.enterModuleContext(patch.object(accounts, "_start_session_counts_fetch", return_value=True))


class RoleMapReadTime(datetime):
    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls(2026, 10, 16, 15, 24, tzinfo=timezone.utc).astimezone(tz)


class RoleMapTests(unittest.TestCase):
    home: Path = Path()
    server_home: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = cast(object, self.enterContext(patch.object(accounts, "import_module", side_effect=imports_with_nix_loader(fake_nix_loader()))))
        self.home, self.server_home = root / "mac home", root / "natedev home"
        for home in (self.home, self.server_home):
            (home / ".claude").mkdir(parents=True)
            (home / "notes").mkdir()
            _ = (home / ".claude.json").write_text("{}")
            for label in ("claude1", "claude2", "claude3", "codex1", "codex3"):
                _ = (home / "notes" / f"{label}.md").write_text(
                    f"---\nlogin: {label}@example.invalid\n---\n")
        _ = cast(object, self.enterContext(scratch_account_home(self.home, {
            "AGENT_NOTES_DIR": str(self.home / "notes"),
            "USER_ZONE": "America/New_York", "PATH": os.defpath,
        }, clear=True)))
        write_machine_config(Path(os.environ["CONF_DIR"]))
        _ = self.enterContext(patch.object(role_map, "ROLE_MAP_HOST", "natedev"))
        _ = self.enterContext(patch.object(socket, "gethostname", return_value="macbook"))
        _ = self.enterContext(patch.object(role_map, "_login_home", return_value=role_map.LoginHome(self.home)))
        # Every test must opt in to a fake transport; never attempt real ssh.
        _ = self.enterContext(patch.object(role_map, "ssh_role_map",
            side_effect=AssertionError("test did not configure fake role-map ssh")))

    def cli(self, *arguments: str) -> tuple[int, str, str]:
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = accounts.main(list(arguments))
        return code, output.getvalue(), error.getvalue()

    def test_preview_and_submit_the_test_route_on_the_authority(self) -> None:
        self.seed(self.server_home, groups={"units": "claude2"})
        path = checked_groups_file(self.server_home / ".local/state/accounts/groups.json")
        before = path.read_bytes()
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote) as transport:
            code, output, error = self.cli("test-accounts", "preview", "claude3", "codex3")
            self.assertEqual((code, error), (0, ""))
            self.assertIn("Proposed test accounts · Claude claude3 · Codex codex3", output)
            self.assertEqual(path.read_bytes(), before)
            transport.assert_called_once_with(("test-accounts", "preview", "claude3", "codex3"), record_timeout=False)
            code, output, error = self.cli("test-accounts", "submit", "claude3", "codex3")
            self.assertEqual((code, error), (0, ""))
            self.assertIn("Saved test accounts", output)
            self.assertEqual(json.loads(path.read_bytes()), {
                "units": "claude2", "test": {"claude": "claude3", "codex": "codex3"}})
            saved = path.read_bytes()
            code, _, error = self.cli("test-accounts", "submit", "codex3", "codex1")
            self.assertEqual(code, 1)
            self.assertIn("invalid claude test account", error)
            self.assertEqual(path.read_bytes(), saved)

        saved_fields = cast(dict[str, object], json.loads(saved))
        saved_fields["member_pins"] = {"fixture-unit": {"group": "units", "selection": "claude2", "label": "claude4"}}
        _ = path.write_text(json.dumps(saved_fields))
        saved = path.read_bytes()
        cases = (
            ("claude2", "codex3", "the live units group uses this account"),
            ("claude3", "codex1", "the live workers group uses this account"),
            ("claude4", "codex3", "a live member pin uses this account"),
        )
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote):
            for claude, codex, reason in cases:
                code, _, error = self.cli("test-accounts", "preview", claude, codex)
                self.assertEqual(code, 1)
                self.assertIn(reason, error)
        with (scratch_account_home(self.server_home, {}, clear=False),
              patch.object(socket, "gethostname", return_value="natedev")):
            for claude, codex, reason in cases:
                code, _, error = self.cli("test-accounts", "submit", claude, codex)
                self.assertEqual(code, 1)
                self.assertIn(reason, error)
                self.assertEqual(path.read_bytes(), saved)
            selections: tuple[tuple[role_map.Role, str], ...] = (("units", "claude3"), ("workers", "codex3"))
            now = datetime.now(timezone.utc)
            for group, label in selections:
                role_map.write_role_map(role_map.RoleMapChange(group, label, "Fixture selection.", now.isoformat()))
            workers_claude = role_map.NamedWorkersClaudeAccount("claude3", now + timedelta(days=1))
            role_map.write_role_map(role_map.WorkersClaudeRouteChange(workers_claude, "Fixture selection.", now.isoformat()))
            routes = role_map.read_role_map()
            self.assertEqual(accounts.group_accounts().get("units"), "claude3")
            self.assertEqual(routes.workers, "codex3")
            self.assertEqual(routes.workers_claude, workers_claude)
            self.assertEqual(routes.test, role_map.TestAccounts("claude3", "codex3"))

    def test_named_workers_route_reaches_a_mac_launch_and_its_offline_cache(self) -> None:
        self.seed(self.home, groups={"showrunners": "claude1"})
        self.seed(self.server_home, groups={"showrunners": "claude2"})
        self.assertEqual(accounts.setup("claude3"), [])
        directory = accounts.account_dir("claude3")
        _ = (directory / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "claude3@example.invalid"}}))
        # A Mac write goes through the real CLI on a fake authority.
        with (patch.object(role_map, "_login_home", return_value=role_map.LoginHome(self.home)),
              patch.object(role_map, "ssh_role_map", side_effect=self.remote),
              patch.object(accounts, "datetime", RoleMapReadTime)):
            role_map.write_role_map(role_map.WorkersClaudeRouteChange(
                role_map.NamedWorkersClaudeAccount("claude3", RoleMapReadTime.now(timezone.utc) + timedelta(days=2)), "queued workers route",
                RoleMapReadTime.now(timezone.utc).isoformat()))
            with patch.object(role_map, "ssh_role_map", side_effect=self.remote) as fetch:
                selected = accounts.account_for_unscoped_launch(
                    {"CLAUDE_CONFIG_DIR": str(self.home / ".claude99")}, workers=True)
            fetch.assert_called_once_with(("role-map-read",))
            self.assertEqual(selected, accounts.NamedAccount("claude3", directory))
            with (patch.object(role_map, "ssh_role_map", side_effect=OSError("fixture offline")),
                  redirect_stderr(io.StringIO()) as errors):
                cached = accounts.account_for_unscoped_launch({}, workers=True)
            self.assertEqual(cached, selected)
            self.assertIn("natedev fetch failed: fixture offline", errors.getvalue())
            role_map.write_role_map(role_map.WorkersClaudeRouteChange(
                role_map.DEFAULT_WORKERS_CLAUDE_ACCOUNT, "Codex recovered",
                RoleMapReadTime.now(timezone.utc).isoformat()))
            self.assertIsInstance(role_map.read_role_map().workers_claude, role_map.DefaultWorkersClaudeAccount)
        server_config = worker_names.migrated_accounts_state(self.server_home).file
        self.assertNotIn("workers_claude", cast(dict[str, object], json.loads(server_config.read_text())))

    def test_stale_transition_metadata_reports_anomalies_and_keeps_the_account(self) -> None:
        for change, anomaly in (
            ({"move_id": None}, "invalid units transition metadata"),
            ({"reset": "old"}, "invalid units reset"),
            ({"why": 1}, "invalid units reason"),
        ):
            with self.subTest(change=change):
                output = io.StringIO()
                selected = {"label": "claude2", "move_id": "move", "cause": "by hand", "window": "unknown"}
                text = json.dumps({"groups": {"units": {**selected, **change}}, "workers": "codex1"})
                with redirect_stderr(output):
                    result = role_map.decode_role_map(text)
                self.assertEqual(result.groups.get("units"), "claude2" if "move_id" in change else selected)
                self.assertEqual(len(output.getvalue().splitlines()), 1)
                self.assertIn("anomaly:", output.getvalue())
                with self.assertRaisesRegex(role_map.RoleMapAnomaly, anomaly):
                    _ = role_map.decode_role_map_strict(text)

    def test_workers_launch_refuses_an_unreadable_map_without_a_cache(self) -> None:
        self.seed(self.home, groups={})
        self.assertEqual(accounts.setup("claude1"), [])
        directory = accounts.account_dir("claude1")
        _ = (directory / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "claude1@example.invalid"}}))
        caller = {"CLAUDE_CONFIG_DIR": str(directory)}
        with (patch.object(role_map, "_login_home", return_value=role_map.LoginHome(self.home)),
              patch.object(role_map, "ssh_role_map", side_effect=OSError("fixture offline"))):
            with self.assertRaisesRegex(accounts.AccountsError, "no usable map"):
                _ = accounts.account_for_unscoped_launch(caller, workers=True)
        # An old map with no route field still uses the caller's account.
        with (patch.object(role_map, "_login_home", return_value=role_map.LoginHome(self.home)),
              patch.object(role_map, "ssh_role_map", return_value='{"groups": {}, "workers": "codex1"}')):
            self.assertEqual(accounts.account_for_unscoped_launch(caller, workers=True),
                             accounts.NamedAccount("claude1", directory))
        configuration = accounts.accounts_config_file()
        _ = configuration.write_text(json.dumps({"workers": "codex1", "workers_claude": {
            "label": "codex3", "until": "2026-10-20T00:00:00+00:00"}}))
        with (patch.object(role_map, "is_role_map_host", return_value=True),
              self.assertRaisesRegex(accounts.AccountsError, "no usable map")):
            _ = accounts.account_for_unscoped_launch(caller, workers=True)

    def test_workers_route_uses_the_default_account_at_its_end_time(self) -> None:
        self.seed(self.home, groups={})
        for label in ("claude1", "claude3"):
            self.assertEqual(accounts.setup(label), [])
            _ = (accounts.account_dir(label) / ".claude.json").write_text(json.dumps({
                "oauthAccount": {"emailAddress": f"{label}@example.invalid"}}))
        until = RoleMapReadTime.now(timezone.utc)
        wire = json.dumps({"groups": {}, "workers": "codex1", "workers_claude": {
            "label": "claude3", "until": until.isoformat()}})
        caller = {"CLAUDE_CONFIG_DIR": str(accounts.account_dir("claude1"))}
        with patch.object(role_map, "ssh_role_map", return_value=wire):
            for now, label in ((until - timedelta(seconds=1), "claude3"),
                               (until, "claude1"), (until + timedelta(seconds=1), "claude1")):
                with self.subTest(now=now), patch.object(accounts, "datetime", wraps=datetime, now=Mock(return_value=now)):
                    self.assertEqual(accounts.account_for_unscoped_launch(caller, workers=True),
                                     accounts.NamedAccount(label, accounts.account_dir(label)))

    def test_workers_route_without_an_end_time_uses_the_default_account(self) -> None:
        self.seed(self.home, groups={})
        self.assertEqual(accounts.setup("claude1"), [])
        directory = accounts.account_dir("claude1")
        _ = (directory / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "claude1@example.invalid"}}))
        for route in ("claude3", {"label": "claude3"}):
            with self.subTest(route=route), patch.object(role_map, "ssh_role_map", return_value=json.dumps({
                    "groups": {}, "workers": "codex1", "workers_claude": route})):
                self.assertEqual(accounts.account_for_unscoped_launch(
                    {"CLAUDE_CONFIG_DIR": str(directory)}, workers=True), accounts.NamedAccount("claude1", directory))

    def test_remote_command_refusal_retains_the_last_nonempty_stderr_line(self) -> None:
        message = "next: units has 1 entries; position 3 is out of range"
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                ["fixture ssh"], 1, stdout="", stderr=f"fixture diagnostic\n{message}\n\n")) as transport:
            with self.assertRaises(role_map.RemoteCommandRefused) as error:
                _ = send_role_map_command(("next", "remove", "units", "3"))
        self.assertEqual(str(error.exception), message)
        transport.assert_called_once()

    def test_remote_connection_failure_remains_a_transport_error_with_its_reason(self) -> None:
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                ["fixture ssh"], 255, stdout="", stderr="fixture cannot connect\n")) as transport:
            with self.assertRaises(OSError) as error:
                _ = send_role_map_command(("next", "remove", "units", "3"))
        self.assertNotIsInstance(error.exception, role_map.RemoteCommandRefused)
        self.assertEqual(str(error.exception), "fixture cannot connect")
        transport.assert_called_once()

    def test_a_command_stopped_by_the_role_map_limit_writes_one_stop_line(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "role_map_timeout_seconds=19\n")
        with (patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("fixture ssh", 19)),
              patch.object(limit_stops, "record") as stop):
            with self.assertRaises(subprocess.TimeoutExpired):
                _ = send_role_map_command(("next", "remove", "units", "3"))
        stop.assert_called_once_with(limit_stops.ConfigLimit("accounts", "role_map_timeout_seconds"), 19.0,
                                     "accounts next on natedev")

    def test_request_channel_stays_open_until_ssh_is_killed_and_reaped(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "role_map_timeout_seconds=19\n")
        communicate = Mock(side_effect=subprocess.TimeoutExpired("fixture ssh", 3))
        descriptors: list[int] = []
        cleanup: list[str] = []

        def kill() -> None:
            cleanup.append("kill")

        def reap() -> int:
            with self.assertRaises(BlockingIOError):
                _ = os.read(descriptors[0], 1)
            cleanup.append("reap")
            return -9

        process = MagicMock(communicate=communicate, kill=kill, wait=reap)
        cast(Mock, process.__enter__).return_value = process

        def launch(command: tuple[str, ...], *, stdin: int, **_options: object) -> MagicMock:
            self.assertEqual(list(command[:9]), ["ssh", *peer_reach.ssh_options(), "-T", "-S", "none", "mac"])
            descriptors.append(stdin)
            os.set_blocking(stdin, False)
            return process

        with patch.object(subprocess, "Popen", side_effect=launch), patch.object(limit_stops, "record") as stop:
            with self.assertRaises(subprocess.TimeoutExpired):
                _ = send_role_map_command(("claude-stop-local", "{}"), machine="mac",
                    lease=role_map.RequestChannelLease(3))
        stop.assert_not_called()  # The caller's lease ended the command, not the role map limit.
        communicate.assert_called_once_with(None, timeout=3)
        self.assertEqual(cleanup, ["kill", "reap"])
        with self.assertRaises(OSError):
            _ = os.fstat(descriptors[0])

    def test_role_history_append_is_one_whole_line_write(self) -> None:
        self.seed(self.home, groups={"units": "claude1"})
        with (patch.object(socket, "gethostname", return_value="natedev"),
              patch.object(os, "write", wraps=os.write) as write):
            _ = accounts.set_group_account("units", "claude2", why="auto: line-write", origin=accounts.AutoOrigin())
        write.assert_called_once()
        line = cast(bytes, write.call_args.args[1])
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(json.loads(line)["why"], "auto: line-write")
        self.assertEqual(accounts.roles_history_file().read_bytes(), line)

    def test_refusal_selection_records_the_named_source_instead_of_the_previous_account(self) -> None:
        self.seed(self.server_home, groups={"units": "claude3"})
        at = RoleMapReadTime.now(timezone.utc)
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote):
            _ = accounts.set_group_account("units", "claude2", why="claude1 refused: weekly limit", now=at,
                origin=accounts.RefusalOrigin("weekly", accounts.KnownReset(at + timedelta(days=1))))
        groups = self.server_home / ".local/state/accounts/groups.json"
        history = groups.with_name("roles.jsonl")
        row = cast(dict[str, object], json.loads(history.read_text()))
        selection = cast(dict[str, dict[str, object]], json.loads(groups.read_text()))["units"]
        self.assertEqual(row["source_account"], "claude1")
        self.assertEqual(selection["source_account"], "claude1")

    def test_automatic_selection_records_the_resolved_legacy_source(self) -> None:
        self.seed(self.home, groups={"units": "default"})
        at = RoleMapReadTime.now(timezone.utc)
        selected_at = at - timedelta(days=1)
        history = accounts.roles_history_file()
        _ = history.write_text(json.dumps({"group": "units", "label": "default", "at": selected_at.isoformat()}) + "\n")
        _ = accounts.accounts_config_file().write_text(json.dumps({
            "workers": "codex1", "home_cutovers": [{"at": at.isoformat(), "label": "claude1"}],
        }))
        with patch.object(role_map, "is_role_map_host", return_value=True):
            selected = accounts.group_label(accounts.group_accounts(), "units")
            self.assertEqual(selected, "claude1")
            _ = accounts.set_group_account("units", "claude2", why="auto: fixture-rule", now=at,
                                           origin=accounts.AutoOrigin())
        row = cast(dict[str, object], json.loads(history.read_text().splitlines()[-1]))
        selection = cast(dict[str, dict[str, object]], json.loads(accounts.groups_file().read_text()))["units"]
        self.assertEqual(row["source_account"], selected)
        self.assertEqual(selection["source_account"], selected)

    def remote(self, arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
        """Run the real remote CLI against a second scratch home, never a shell or ssh."""
        del record_timeout
        with (scratch_account_home(self.server_home, {
                  "AGENT_NOTES_DIR": str(self.server_home / "notes"),
                  "STAFF_FILE": str(self.server_home / "staff.json"),
              }, clear=False),
              patch.object(socket, "gethostname", return_value="natedev")):
            code, output, error = self.cli(*arguments)
        if arguments[:2] == ("test-accounts", "preview") and code:
            raise role_map.RemoteCommandRefused(error.strip())
        self.assertEqual((code, error), (0, ""))
        return output

    def seed(self, home: Path, *, groups: dict[str, str], workers: str = "codex1") -> None:
        group_file = checked_groups_file(home / ".local/state/accounts/groups.json")
        group_file.parent.mkdir(parents=True, exist_ok=True)
        _ = group_file.write_text(json.dumps(groups))
        config = worker_names.migrated_accounts_state(home).file
        config.parent.mkdir(parents=True, exist_ok=True)
        _ = config.write_text(json.dumps({"workers": workers}))

    def test_next_role_map_write_recovers_interrupted_swap_history(self) -> None:
        self.seed(self.home, groups={"units": "claude1", "showrunners": "claude2"})
        stamp = "2026-10-16T15:24:00+00:00"
        first = role_map.RoleMapChange("units", "claude2", "fixture swap", stamp, uuid4().hex)
        second = role_map.RoleMapChange("showrunners", "claude1", "fixture swap", stamp, uuid4().hex)
        later = role_map.RoleMapChange("units", "claude3", "later move", stamp, uuid4().hex)
        intent = role_map.groups_file().with_name("role-swap-intent.json")
        append = role_map.append_journal_line

        def interrupt(descriptor: int, document: str, *, valid_row: Callable[[object], bool]) -> None:
            row = cast(dict[str, object], json.loads(document))
            if row["move_id"] == second.move_id:
                _ = os.write(descriptor, b'{"at":')
                raise KeyboardInterrupt
            append(descriptor, document, valid_row=valid_row)

        with patch.object(role_map, "is_role_map_host", return_value=True):
            with (patch.object(role_map, "append_journal_line", new=interrupt),
                  self.assertRaises(KeyboardInterrupt)):
                role_map.write_role_swap((first, second),
                                         resolve_legacy_group_source=lambda _group, _label: role_map.UnrecordedSelectionSource())
            self.assertTrue(intent.is_file())
            role_map.write_role_map(later)
        rows = [cast(dict[str, object], json.loads(line)) for line in accounts.roles_history_file().read_text().splitlines()]
        self.assertEqual([row["move_id"] for row in rows], [first.move_id, second.move_id, later.move_id])
        self.assertEqual([row["source_account"] for row in rows], ["claude1", "claude2", "claude2"])
        self.assertFalse(intent.exists())

    def test_workers_read_and_write_the_locked_state_before_and_after_the_move(self) -> None:
        legacy = worker_names.legacy_accounts_state(self.home)
        migrated = worker_names.migrated_accounts_state(self.home)
        legacy.file.parent.mkdir(parents=True)
        evidence = {"home_cutovers": [{"label": "codex1", "at": "2026-10-16T12:00:00Z"}]}
        _ = legacy.file.write_text(json.dumps({"workers": "codex1", **evidence}))
        write = role_map._atomic_write  # pyright: ignore[reportPrivateUsage]

        with patch.object(socket, "gethostname", return_value="natedev"):
            for state, label in ((legacy, "codex3"), (migrated, "codex1")):
                with self.subTest(state=type(state).__name__):
                    if state == migrated:
                        original = legacy.file.read_bytes()
                        self.assertEqual(self.cli("migrate-accounts-state"), (0, f"{migrated.file}\n", ""))
                        self.assertEqual(migrated.file.read_bytes(), original)
                        self.assertEqual(role_map.read_role_map().workers, "codex3")
                        self.assertFalse(legacy.file.exists())
                        self.assertFalse(legacy.lock.exists())

                    def write_under_lock(path: Path, contents: str) -> None:
                        self.assertEqual(path, state.file)
                        self.assertIs(probe_existing_exclusive(state.lock), LockAvailability.HELD)
                        write(path, contents)

                    change = role_map.RoleMapChange("workers", label, "fixture", RoleMapReadTime.now(timezone.utc).isoformat())
                    with patch.object(role_map, "_atomic_write", side_effect=write_under_lock) as write_state:
                        role_map.write_role_map(change)
                    write_state.assert_called_once()
                    self.assertEqual(role_map.read_role_map().workers, label)
                    self.assertEqual(json.loads(state.file.read_text()), {"workers": label, **evidence})
            self.assertEqual(self.cli("migrate-accounts-state"), (0, f"{migrated.file}\n", ""))
        self.assertFalse(legacy.lock.exists())

    def test_the_workers_route_writes_the_accounts_file_only_when_a_value_changes(self) -> None:
        config = worker_names.migrated_accounts_state(self.home).file
        config.parent.mkdir(parents=True)
        original = b'{"workers": "codex1", "home_cutovers": [{"label": "codex1", "at": "2026-10-16T12:00:00Z"}]}'
        _ = config.write_bytes(original)
        stamp = RoleMapReadTime.now(timezone.utc).isoformat()
        named = role_map.NamedWorkersClaudeAccount("claude3", RoleMapReadTime.now(timezone.utc) + timedelta(days=2))
        write = role_map._atomic_write  # pyright: ignore[reportPrivateUsage]

        with (patch.object(socket, "gethostname", return_value="natedev"),
              patch.object(role_map, "_atomic_write", side_effect=write) as write_state):
            role_map.write_role_map(role_map.WorkersClaudeRouteChange(
                role_map.DEFAULT_WORKERS_CLAUDE_ACCOUNT, "Codex refused work for quota", stamp))
            write_state.assert_not_called()
            self.assertEqual(config.read_bytes(), original)
            for expected_writes in (1, 1):
                role_map.write_role_map(role_map.WorkersClaudeRouteChange(named, "queued workers route", stamp))
                self.assertEqual(write_state.call_count, expected_writes)
            self.assertEqual(role_map.read_role_map().workers_claude, named)
            role_map.write_role_map(role_map.WorkersClaudeRouteChange(
                role_map.DEFAULT_WORKERS_CLAUDE_ACCOUNT, "Claude switch did not move work", stamp))
            self.assertEqual(write_state.call_count, 2)
        self.assertNotIn("workers_claude", cast(dict[str, object], json.loads(config.read_text())))

    def test_a_migration_retry_syncs_the_destination_after_a_rename(self) -> None:
        legacy = worker_names.legacy_accounts_state(self.home)
        migrated = worker_names.migrated_accounts_state(self.home)
        legacy.file.parent.mkdir(parents=True)
        original = b'{"workers":"codex1"}\n'
        _ = legacy.file.write_bytes(original)

        with patch.object(atomic_file, "sync_folder", side_effect=OSError("fixture sync failed")) as sync:
            code, output, error = self.cli("migrate-accounts-state")
            self.assertEqual((code, output), (1, ""))
            self.assertIn("fixture sync failed", error)
            sync.assert_called_once_with(migrated.file.parent)
        self.assertFalse(legacy.file.exists())
        self.assertEqual(migrated.file.read_bytes(), original)
        self.assertTrue(legacy.lock.exists())

        with patch.object(atomic_file, "sync_folder", wraps=atomic_file.sync_folder) as sync:
            self.assertEqual(self.cli("migrate-accounts-state"), (0, f"{migrated.file}\n", ""))
            sync.assert_any_call(migrated.file.parent)
        self.assertEqual(migrated.file.read_bytes(), original)
        self.assertFalse(legacy.lock.exists())

    def test_a_waiting_writer_retries_with_the_new_lock_and_file(self) -> None:
        legacy = worker_names.legacy_accounts_state(self.home)
        migrated = worker_names.migrated_accounts_state(self.home)
        legacy.file.parent.mkdir(parents=True)
        _ = legacy.file.write_text('{"workers":"codex1"}')
        legacy.lock.touch()
        inode = legacy.lock.stat().st_ino
        waiting = Event()
        flock, rename = fcntl.flock, Path.rename
        change = role_map.RoleMapChange("workers", "codex3", "fixture", RoleMapReadTime.now(timezone.utc).isoformat())
        writes: list[Future[None]] = []

        def report_contention(descriptor: int, operation: int) -> None:
            if operation == fcntl.LOCK_EX and os.fstat(descriptor).st_ino == inode:
                try:
                    flock(descriptor, operation | fcntl.LOCK_NB)
                except BlockingIOError:
                    waiting.set()
                else:
                    return
            flock(descriptor, operation)

        with ThreadPoolExecutor(max_workers=1) as executor:
            def move_after_contention(path: Path, target: Path) -> Path:
                writes.append(executor.submit(role_map.write_role_map, change))
                self.assertTrue(waiting.wait(TEST_HANG_GUARD_SECS))
                return rename(path, target)

            with (patch.object(socket, "gethostname", return_value="natedev"),
                  patch.object(fcntl, "flock", side_effect=report_contention),
                  patch.object(Path, "rename", autospec=True, side_effect=move_after_contention)):
                self.assertEqual(self.cli("migrate-accounts-state"), (0, f"{migrated.file}\n", ""))
                write, = writes
                write.result(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(json.loads(migrated.file.read_text()), {"workers": "codex3"})
        self.assertTrue(migrated.lock.exists())
        self.assertFalse(legacy.file.exists())
        self.assertFalse(legacy.lock.exists())

    def test_a_reader_retries_when_the_move_removes_its_selected_file(self) -> None:
        legacy = worker_names.legacy_accounts_state(self.home)
        migrated = worker_names.migrated_accounts_state(self.home)
        legacy.file.parent.mkdir(parents=True)
        _ = legacy.file.write_text('{"workers":"codex3"}')
        read = Path.read_text

        def read_after_move(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            if path == legacy.file:
                self.assertEqual(worker_names.migrate_accounts_state(), migrated)
                self.assertFalse(path.exists())
            return read(path, encoding=encoding, errors=errors)

        with (patch.object(socket, "gethostname", return_value="natedev"),
              patch.object(Path, "read_text", autospec=True, side_effect=read_after_move)):
            self.assertEqual(role_map.read_role_map().workers, "codex3")

    def test_an_old_lock_open_after_the_move_does_not_keep_the_old_lock(self) -> None:
        legacy = worker_names.legacy_accounts_state(self.home)
        migrated = worker_names.migrated_accounts_state(self.home)
        legacy.file.parent.mkdir(parents=True)
        _ = legacy.file.write_text('{"workers":"codex1"}')
        opened_after_move = False
        open_file = os.open

        def open_after_move(path: Path, flags: int, mode: int = 0o777) -> int:
            nonlocal opened_after_move
            if path == legacy.lock and not opened_after_move:
                opened_after_move = True
                self.assertEqual(worker_names.migrate_accounts_state(), migrated)
                self.assertFalse(legacy.lock.exists())
            return open_file(path, flags, mode)

        with patch.object(os, "open", side_effect=open_after_move):
            with worker_names.roles_lock() as locked:
                self.assertEqual(locked, migrated)
                self.assertIs(probe_existing_exclusive(migrated.lock), LockAvailability.HELD)
        self.assertTrue(opened_after_move)
        self.assertFalse(legacy.lock.exists())

    def test_a_move_without_an_old_file_refreshes_cached_readers_and_routes_late_writers(self) -> None:
        legacy = worker_names.legacy_accounts_state(self.home)
        migrated = worker_names.migrated_accounts_state(self.home)
        self.assertFalse(legacy.file.exists())

        @role_map.role_map_command
        def read_across_move() -> None:
            self.assertEqual(role_map.read_role_map().workers, "")
            self.assertEqual(self.cli("migrate-accounts-state"), (0, f"{migrated.file}\n", ""))
            self.assertEqual(migrated.file.read_text(), "{}\n")
            self.assertEqual(role_map.read_role_map().workers, "")

        with (patch.object(socket, "gethostname", return_value="natedev"),
              patch.object(worker_names, "read_accounts_document", wraps=worker_names.read_accounts_document) as read):
            read_across_move()
            self.assertEqual(read.call_count, 2)
            role_map.write_role_map(role_map.RoleMapChange(
                "workers", "codex3", "fixture", RoleMapReadTime.now(timezone.utc).isoformat()))
            self.assertEqual(role_map.read_role_map().workers, "codex3")
        self.assertEqual(json.loads(migrated.file.read_text()), {"workers": "codex3"})
        self.assertTrue(migrated.lock.exists())
        self.assertFalse(legacy.file.exists())
        self.assertFalse(legacy.lock.exists())

    def files(self, home: Path) -> dict[str, bytes]:
        return {str(path.relative_to(home)): path.read_bytes()
                for path in home.rglob("*") if path.is_file()}

    def test_scratch_home_reads_its_groups_and_workers_without_transport_or_cache_changes(self) -> None:
        self.seed(self.home, groups={"units": "claude3", "showrunners": "claude2"}, workers="codex3")
        self.seed(self.server_home, groups={"units": "claude1"}, workers="codex1")
        cache = role_map.role_map_cache_file()
        _ = cache.write_text(json.dumps({"at": RoleMapReadTime.now(timezone.utc).isoformat(),
                                        "map": {"groups": {"units": "claude1"}, "workers": "codex1"}}))
        before = self.files(self.home), self.files(self.server_home)
        with (patch.object(role_map, "_login_home", return_value=role_map.LoginHome(self.server_home)),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("scratch read reached ssh")) as ssh):
            selected = role_map.read_role_map()
        ssh.assert_not_called()
        self.assertEqual(selected.groups, {"units": "claude3", "showrunners": "claude2"})
        self.assertEqual(selected.workers, "codex3")
        self.assertEqual((self.files(self.home), self.files(self.server_home)), before)

        alias = self.home.parent / "login home alias"
        alias.symlink_to(self.home, target_is_directory=True)
        for process_home, login_home in ((alias, self.home), (self.home, alias)):
            with (self.subTest(process_home=process_home, login_home=login_home),
                  scratch_account_home(process_home, {}, clear=False),
                  patch.object(role_map, "_login_home", return_value=role_map.LoginHome(login_home)),
                  patch.object(role_map, "ssh_role_map", side_effect=self.remote) as ssh):
                selected = role_map.read_role_map()
            ssh.assert_called_once_with(("role-map-read",))
            self.assertEqual((selected.groups, selected.workers), ({"units": "claude1"}, "codex1"))

    def test_a_role_write_recovers_interrupted_name_conversion_before_appending_history(self) -> None:
        self.seed(self.home, groups={})
        history = accounts.groups_file().with_name("roles.jsonl")
        history.parent.mkdir(parents=True, exist_ok=True)
        earlier = {"at": "2026-10-12T00:00:00Z", "role": "workers", "label": "codex1"}
        converted = json.dumps(earlier) + "\n"
        _ = history.write_text(converted[:17])
        inode = history.stat().st_ino
        recovery = history.with_name(f".{history.name}.workers")
        _ = recovery.write_text(converted)
        with patch.object(role_map, "is_role_map_host", return_value=True):
            role_map.write_role_map(role_map.RoleMapChange("workers", "codex3", "replace stopped writer",
                                                         "2026-10-13T00:00:00Z"))
        rows = [cast(dict[str, object], json.loads(line)) for line in history.read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], earlier)
        self.assertEqual(rows[1]["label"], "codex3")
        self.assertEqual(rows[1]["role"], "workers")
        self.assertEqual(history.stat().st_ino, inode)
        self.assertFalse(recovery.exists())

    def test_an_auto_move_read_recovers_interrupted_role_history_conversion(self) -> None:
        history = self.home / "roles.jsonl"
        complete = json.dumps({"group": "units", "cause": "auto", "why": "auto: recovered"}) + "\n"
        damaged = complete[:17] + "damaged old bytes\n"
        _ = history.write_text(damaged)
        recovery = history.with_name(f".{history.name}.workers")
        _ = recovery.write_text(complete)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(role_map.read_auto_move_history(history), role_map.UnreadableAutoMoveHistory())
        self.assertEqual(history.read_text(), damaged)
        self.assertEqual(recovery.read_text(), complete)

        with patch.object(fcntl, "flock", wraps=fcntl.flock) as flock:
            evidence = role_map.recorded_auto_moves(history)
        self.assertEqual(evidence, role_map.RecordedAutoMoves(frozenset({"recovered"})))
        self.assertEqual(history.read_text(), complete)
        self.assertFalse(recovery.exists())
        self.assertGreaterEqual(sum(call.args[1] == fcntl.LOCK_EX for call in flock.call_args_list), 2)

    def test_auto_move_rerun_repairs_selection_history_once_and_advances_the_queue(self) -> None:
        class Killed(BaseException):
            pass

        self.seed(self.home, groups={"units": "claude1"})
        config = conf.path("accounts")
        _ = write_config_fixture(config, "rate.lookback_minutes=45\n")
        account_config = conf.read(config)
        repair_at = RoleMapReadTime.now(timezone.utc)
        original_at = repair_at - timedelta(minutes=3)
        reset = (repair_at + timedelta(days=1)).isoformat()
        first = next_moves.ClaudeGroupMove("selected-before-stop", "units", 1, 0, "claude3", original_at)
        second = next_moves.ClaudeGroupMove("successor", "units", 1, 0, "claude2", original_at)
        destination = accounts.account_dir(second.to)
        destination.mkdir(exist_ok=True)
        _ = agent_accounts.claude_config_file(destination).write_text(json.dumps({
            "oauthAccount": {"emailAddress": "claude2@example.invalid"},
        }))
        write_claude_move_credentials(destination)
        with patch.object(socket, "gethostname", return_value="natedev"), next_moves.next_moves_lock():
            next_moves.write_next_moves((first, second))
        change = role_map.RoleMapChange("units", "claude3", "auto: " + first.id, original_at.isoformat(),
                                        "interrupted-group-move", "auto", "weekly", reset)
        history = accounts.roles_history_file()
        mkdir = Path.mkdir

        def stop_after_selection(path: Path, mode: int = 0o777, parents: bool = False,
                                 exist_ok: bool = False) -> None:
            if path == history.parent and json.loads(accounts.groups_file().read_text())["units"] != "claude1":
                raise Killed
            mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

        def identity(path: Path) -> agent_accounts.NumberedAccount:
            label = accounts.claude_config_label(path)
            return agent_accounts.NumberedAccount(label, path, label + "@example.invalid")

        weekly = usage_store.StoredWindow(left=0, at=repair_at.isoformat(), resets=reset)
        for label in (first.to, second.to):
            store_usage("Claude", f"{label}@example.invalid", usage_store.StoredUsage(weekly=weekly))
        with (patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(socket, "gethostname", return_value="natedev"),
              patch.object(role_map, "datetime", RoleMapReadTime),
              patch.object(refusal_watch, "datetime", RoleMapReadTime),
              patch.object(accounts, "account_identity", side_effect=identity),
              patch.object(agent_accounts, "claude_live", side_effect=AssertionError("unexpected live usage read")),
              patch.object(refusal_watch, "_notify_blocked_head", return_value=False),
              patch.object(accounts, "prepared_account", side_effect=AssertionError("blocked target was prepared"))):
            with patch.object(Path, "mkdir", new=stop_after_selection):
                with self.assertRaises(Killed):
                    role_map.write_role_map(change)
            self.assertEqual(json.loads(accounts.groups_file().read_text())["units"], {
                "label": "claude3", "move_id": "interrupted-group-move", "cause": "auto",
                "window": "weekly", "why": "auto: " + first.id, "reset": reset, "at": change.at,
                "source_account": "claude1",
            })

            _ = refusal_watch.run_auto_moves(repair_at, account_config=account_config)

            self.assertEqual(next_moves.read_next_moves(), (second,))
            lines = refusal_watch.run_auto_moves(repair_at + timedelta(seconds=1), account_config=account_config)
            self.assertTrue(any("claude2" in line and "at or below" in line for line in lines), lines)
            self.assertEqual(next_moves.read_next_moves(), (second,))
        rows = [json.loads(line) for line in history.read_text().splitlines()]
        self.assertEqual(rows, [{
            "at": change.at, "group": "units", "label": "claude3",
            "why": "auto: " + first.id, "move_id": "interrupted-group-move", "cause": "auto",
            "window": "weekly", "reset": reset, "source_account": "claude1",
        }])

    def test_repaired_role_history_keeps_the_original_selection_time_and_source(self) -> None:
        self.seed(self.home, groups={"showrunners": "claude1"})
        moved_at = RoleMapReadTime.now(timezone.utc)
        change = role_map.RoleMapChange("producers", "claude2", "auto: fixture-rule",
                                        moved_at.isoformat(), "fixture-move", "auto")
        history = accounts.roles_history_file()
        with patch.object(role_map, "is_role_map_host", return_value=True):
            role_map.write_role_map(change)
            original = history.read_text()
            history.unlink()
            role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude3", "fixture move",
                (moved_at + timedelta(minutes=5)).isoformat(), "other-move"))
            targets = (role_map.AutoMoveTarget("fixture-rule", "producers", "claude2"),)
            repaired = role_map.repair_selected_auto_moves(targets, moved_at + timedelta(minutes=20))
        self.assertEqual(repaired, role_map.RecordedAutoMoves(frozenset({"fixture-rule"})))
        self.assertEqual(history.read_text().splitlines(keepends=True)[1:], [original])
        row = cast(dict[str, object], json.loads(original))
        self.assertEqual(row["at"], moved_at.isoformat())
        self.assertEqual(row["source_account"], "claude1")

    def test_scratch_home_writes_its_groups_workers_and_history_without_remote_changes(self) -> None:
        self.seed(self.home, groups={"units": "claude3", "showrunners": "claude1"})
        self.seed(self.server_home, groups={"units": "claude1"}, workers="codex1")
        remote_before = self.files(self.server_home)
        at = RoleMapReadTime.now(timezone.utc).isoformat()
        group = role_map.RoleMapChange("units", "claude2", "scratch selection", at, "scratch-move")
        workers = role_map.RoleMapChange("workers", "codex3", "scratch workers", at)
        with (patch.object(role_map, "_login_home", return_value=role_map.LoginHome(self.server_home)),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("scratch write reached ssh")) as ssh):
            role_map.write_role_map(group)
            role_map.write_role_map(workers)
            selected = role_map.read_role_map()
        ssh.assert_not_called()
        groups = cast(dict[str, object], json.loads(accounts.groups_file().read_text()))
        self.assertEqual(groups["units"], {"label": "claude2", "move_id": "scratch-move",
                                          "cause": "by hand", "window": "unknown", "why": "scratch selection",
                                          "at": at, "source_account": "claude3"})
        self.assertEqual(groups["showrunners"], "claude1")
        self.assertNotIn("test", groups)
        self.assertEqual(selected.groups, groups)
        self.assertEqual(selected.workers, "codex3")
        self.assertEqual(json.loads(accounts.accounts_config_file().read_text()), {"workers": "codex3"})
        history = [json.loads(line) for line in accounts.groups_file().with_name("roles.jsonl").read_text().splitlines()]
        self.assertEqual(history, [
            {"at": at, "group": "units", "label": "claude2", "why": "scratch selection",
             "move_id": "scratch-move", "cause": "by hand", "window": "unknown", "source_account": "claude3"},
            {"at": at, "role": "workers", "label": "codex3", "account_label": "codex3",
             "why": "scratch workers", "cause": "by hand", "window": "unknown", "source_account": "codex1"},
        ])
        self.assertEqual(self.files(self.server_home), remote_before)
        self.assertFalse(role_map.role_map_cache_file().exists())

    def test_producer_account_falls_back_until_the_group_has_a_selection(self) -> None:
        self.seed(self.home, groups={"units": "claude3", "showrunners": "claude1"}, workers="codex3")
        row = staff.StaffRow(staff.StaffId("fixture-producer"), "producer", "fixture-producer", staff.StaffRoot(),
                             current_session=staff.StaffId("fixture-producer-session"))
        runner = accounts.NamedAccount("claude1", accounts.account_dir("claude1"))
        producer = accounts.NamedAccount("claude3", accounts.account_dir("claude3"))
        with (patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(accounts, "_workers_home", return_value=self.home / ".codex3")):
            self.assertNotIn("producers", role_map.read_role_map().groups)
            self.assertEqual(member_account.producer_account("claude"), runner)
            self.assertEqual(member_account.resume_account("claude", row), runner)
            _ = accounts.set_group_account("producers", "claude3", why="fixture")
            selected = role_map.read_role_map()
            self.assertEqual(accounts.group_accounts(),
                             {"units": "claude3", "showrunners": "claude1", "producers": "claude3"})
            self.assertEqual(json.loads(accounts.groups_file().read_text()), selected.groups)
            self.assertEqual(member_account.producer_account("claude"), producer)
            self.assertEqual(member_account.resume_account("claude", row), producer)
            workers = accounts.role_account("workers")
            self.assertEqual(member_account.producer_account("codex"), workers)
            self.assertEqual(member_account.resume_account("codex", row), workers)

    def test_peer_resume_uses_test_accounts_after_a_live_role_map_write(self) -> None:
        self.seed(self.server_home, groups={"units": "claude2", "showrunners": "claude1"})
        for label in ("claude9", "codex9"):
            _ = (self.home / "notes" / f"{label}.md").write_text(f"---\nlogin: {label}@example.invalid\n---\n")
        for label in ("codex1", "codex9"):
            home = self.home / f".{label}"
            home.mkdir()
            write_codex_auth(home, f"{label}@example.invalid")
        prefix = f"i1716-{uuid4().hex}-4"
        parent_id = staff.StaffId(str(uuid4()))
        unit_id = staff.StaffId(str(uuid4()))
        worker_id = staff.StaffId(str(uuid4()))
        parent = staff.StaffRow(parent_id, "test_showrunner", f"{prefix}-parent", staff.StaffRoot(),
                                current_session=staff.StaffId(str(uuid4())))
        unit = staff.StaffRow(unit_id, "test_unit", f"{prefix}-unit", staff.ReportsTo(parent_id),
                              current_session=staff.StaffId(str(uuid4())), unit_type=staff.UnitDetails("direct"))
        worker = staff.StaffRow(worker_id, "test_worker", f"{prefix}-worker", staff.ReportsTo(unit_id),
                                current_session=staff.StaffId(str(uuid4())),
                                role=staff.KnownWorkerRole("impl"))
        atomic_file.write_text_atomic(self.server_home / "staff.json", json.dumps({
            "schema": 2, "rows": [parent.to_json(), unit.to_json(), worker.to_json()],
        }))
        groups = checked_groups_file(self.server_home / ".local/state/accounts/groups.json")
        claude_pin = {"group": "units", "selection": "claude2", "label": "claude3"}
        codex_pin = {"group": "workers", "selection": {"label": "codex1", "revision": ""}, "label": "codex3"}
        live_id = staff.StaffId(str(uuid4()))
        _ = groups.write_text(json.dumps({
            "units": "claude2", "showrunners": "claude1",
            "test": {"claude": "claude9", "codex": "codex9"},
            "member_pins": {live_id: claude_pin},
            "test_member_pins": {unit_id: {"claude": claude_pin}, worker_id: {"codex": codex_pin}},
        }))
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote):
            claude = accounts.NamedAccount("claude9", self.home / ".claude9")
            codex = accounts.CodexWorkersAccount("codex9", self.home / ".codex9")
            (self.home / ".claude9").mkdir()
            self.assertEqual(member_account.resume_account("claude", unit), claude)
            self.assertEqual(member_account.resume_account("codex", worker), codex)

            at = RoleMapReadTime.now(timezone.utc).isoformat()
            role_map.write_role_map(role_map.RoleMapChange("producers", "claude2", "fixture", at, "producer-move"))
            document = cast(dict[str, object], json.loads(groups.read_text()))
            self.assertEqual(document["member_pins"], {live_id: claude_pin})
            self.assertEqual(document["test_member_pins"], {
                unit_id: {"claude": claude_pin}, worker_id: {"codex": codex_pin},
            })

            _ = moves.pin_member(unit_id, "workers", "codex9", action=moves.MemberPinAction.ROLLBACK, test_pin=True)
            self.assertEqual(member_account.resume_account("codex", unit), codex)
            self.assertEqual(member_account.resume_account("claude", unit), claude)

            role_map.write_role_map(role_map.RoleMapChange("units", "claude1", "fixture", at, "unit-move"))
            self.assertEqual(member_account.resume_account("claude", unit), claude)
            self.assertEqual(member_account.resume_account("codex", unit), codex)

            _ = moves.pin_member(worker_id, "showrunners", "claude9", test_pin=True)
            with self.assertRaisesRegex(ValueError, "the codex test account is codex9"):
                _ = moves.pin_member(worker_id, "workers", "codex1", test_pin=True)
            self.assertEqual(member_account.resume_account("codex", worker), codex)
            self.assertEqual(member_account.resume_account("claude", worker), claude)
            document = cast(dict[str, object], json.loads(groups.read_text()))
            self.assertEqual(document["member_pins"], {live_id: claude_pin})

        with (patch.object(role_map, "ssh_role_map", side_effect=OSError("fixture offline")),
              self.assertRaisesRegex(role_map.RoleMapUnavailable, "fixture offline")):
            _ = member_account.resume_account("claude", worker)

    def test_test_accounts_round_trip_and_validate_each_family(self) -> None:
        original = {"groups": {"units": "claude2"}, "workers": "codex2"}
        legacy = role_map.decode_role_map(json.dumps(original))
        self.assertEqual(json.loads(role_map.encode_role_map(legacy)), original)

        for test in ({"claude": "claude9"}, {"codex": "codex9"}, {"claude": "claude9", "codex": "codex9"}):
            document = {**original, "test": test}
            self.assertEqual(json.loads(role_map.encode_role_map(role_map.decode_role_map(json.dumps(document)))), document)

        for test in (None, {"claude": "codex9"}, {"codex": 9}, {"codex": "codex0"}):
            with self.subTest(test=test), redirect_stderr(io.StringIO()) as errors:
                decoded = role_map.decode_role_map_strict(json.dumps({**original, "test": test}))
                self.assertEqual(replace(decoded, test=role_map.TestAccounts()), legacy)
                self.assertIsInstance(decoded.test, role_map.MalformedTestAccounts)
                self.assertIn('"test": null', role_map.encode_role_map(decoded))
                with self.assertRaisesRegex(role_map.RoleAccountUnavailable, "invalid test account route"):
                    _ = decoded.test.account("claude")
                self.assertEqual(errors.getvalue(), "")

    def test_live_launch_reads_a_malformed_test_route_without_a_warning(self) -> None:
        self.seed(self.server_home, groups={"units": "claude2"}, workers="codex2")
        _ = checked_groups_file(self.server_home / ".local/state/accounts/groups.json").write_text('{"units":"claude2","test":null}')
        identity = staff.StaffId(str(uuid4()))
        live = staff.StaffRow(identity, "unit", "fixture-unit", staff.STAFF_ROOT, current_session=identity)
        test = replace(live, kind="test_unit", name="i1716-fixture-unit")
        with (patch.object(role_map, "ssh_role_map", side_effect=self.remote),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(member_account.resume_account("claude", live),
                             accounts.NamedAccount("claude2", self.home / ".claude2"))
            with self.assertRaisesRegex(role_map.RoleAccountUnavailable, "invalid test account route"):
                _ = member_account.resume_account("claude", test)
        self.assertEqual(errors.getvalue(), "")

    def test_live_resume_does_not_send_a_pin_request_to_the_authority(self) -> None:
        identity = staff.StaffId(str(uuid4()))
        row = staff.StaffRow(identity, "unit", "director", staff.STAFF_ROOT, current_session=identity)
        self.seed(self.server_home, groups={"units": "claude2"})
        groups = checked_groups_file(self.server_home / ".local/state/accounts/groups.json")
        pin = {"group": "units", "selection": "claude2", "label": "claude3"}
        _ = groups.write_text(json.dumps({"units": "claude2", "member_pins": {identity: pin}}))
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote) as send:
            selected = member_account.resume_account("claude", row)
        self.assertEqual(selected, accounts.NamedAccount("claude2", self.home / ".claude2"))
        self.assertEqual([call.args[0] for call in send.call_args_list], [("role-map-read",)])

    def test_document_job_resume_uses_the_test_route(self) -> None:
        prefix = f"i1716-{uuid4().hex}-1"
        unit = staff.StaffId(f"{prefix}-unit")
        design_id = str(uuid4())
        self.seed(self.home, groups={"units": "claude3"}, workers="codex3")
        groups = checked_groups_file(self.home / ".local/state/accounts/groups.json")
        _ = groups.write_text('{"test":{"claude":"claude9","codex":"codex9"}}')
        for label in ("claude9", "codex9"):
            _ = (self.home / "notes" / f"{label}.md").write_text(f"---\nlogin: {label}@example.invalid\n---\n")
        cases: tuple[tuple[Literal["designer", "reviewer"], Literal["claude", "codex"], accounts.AccountSelection], ...] = (
            ("designer", "claude", accounts.NamedAccount("claude9", self.home / ".claude9")),
            ("reviewer", "codex", accounts.CodexWorkersAccount("codex9", self.home / ".codex9")),
        )
        for document_role, family, expected in cases:
            with (self.subTest(document_role=document_role, family=family),
                  patch.object(role_map, "is_role_map_host", return_value=True)):
                name = f"{prefix}-{document_role}"
                row = staff.StaffRow(staff.StaffId(name), "test_worker", name, staff.ReportsTo(unit),
                                     current_session=staff.StaffId(f"{name}-native"),
                                     home=staff.SessionHome(self.home / f".{family}3"),
                                     design_claim=staff.DesignWorkerClaim(design_id, document_role))
                self.assertEqual(member_account.resume_account(family, row), expected)

    def test_unreadable_login_home_keeps_reads_and_writes_in_the_process_home(self) -> None:
        self.seed(self.home, groups={"units": "claude3"}, workers="codex3")
        change = role_map.RoleMapChange("units", "claude2", "isolated selection",
                                        RoleMapReadTime.now(timezone.utc).isoformat(), "unread-login-move")
        with (patch.object(role_map, "_login_home", return_value=role_map.LoginHomeUnread()),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("unread login home reached ssh")) as ssh):
            before = role_map.read_role_map()
            role_map.write_role_map(change)
            after = role_map.read_role_map()
        ssh.assert_not_called()
        self.assertEqual((before.groups, before.workers), ({"units": "claude3"}, "codex3"))
        stored = cast(dict[str, object], json.loads(accounts.groups_file().read_text()))
        self.assertEqual(stored["units"], {"label": "claude2", "move_id": "unread-login-move",
                                          "cause": "by hand", "window": "unknown", "why": "isolated selection",
                                          "at": change.at, "source_account": "claude3"})
        self.assertEqual((after.groups, after.workers), (stored, "codex3"))
        history = accounts.groups_file().with_name("roles.jsonl").read_text().splitlines()
        self.assertEqual(len(history), 1)
        self.assertEqual(json.loads(history[0])["move_id"], "unread-login-move")
        self.assertFalse(role_map.role_map_cache_file().exists())

    def test_mac_group_write_changes_only_natedev_and_preserves_transition_history(self) -> None:
        self.seed(self.home, groups={"units": "claude3"})
        self.seed(self.server_home, groups={"showrunners": "claude1"})
        before = self.files(self.home)
        reset = datetime(2026, 10, 20, tzinfo=timezone.utc)
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote) as ssh:
            transition = accounts.set_group_account("units", "claude2", why="weekly refusal",
                now=RoleMapReadTime.now(timezone.utc),
                origin=accounts.RefusalOrigin("weekly", accounts.KnownReset(reset)), move_id="move-from-mac")
        self.assertEqual(ssh.call_count, 1)
        self.assertEqual(transition.move_id, "move-from-mac")
        self.assertEqual(self.files(self.home), before)
        stored = cast(dict[str, object], json.loads(
            (self.server_home / ".local/state/accounts/groups.json").read_text()))
        self.assertEqual(stored["showrunners"], "claude1")
        selected = cast(dict[str, object], stored["units"])
        self.assertEqual(selected, {"label": "claude2", "cause": "refusal", "window": "weekly",
                                   "reset": reset.isoformat(), "move_id": "move-from-mac", "why": "weekly refusal",
                                   "at": RoleMapReadTime.now(timezone.utc).isoformat()})
        history = (self.server_home / ".local/state/accounts/roles.jsonl").read_text().splitlines()
        self.assertEqual(len(history), 1)
        change = cast(dict[str, object], json.loads(history[0]))
        self.assertEqual(change, {"at": RoleMapReadTime.now(timezone.utc).isoformat(), "group": "units",
            "label": "claude2", "why": "weekly refusal", "cause": "refusal", "window": "weekly",
            "reset": reset.isoformat(), "move_id": "move-from-mac"})

    def test_automatic_group_cause_and_rule_reason_survive_remote_transport_and_transition_readback(self) -> None:
        self.seed(self.home, groups={"units": "claude1"})
        self.seed(self.server_home, groups={"units": "claude1", "showrunners": "claude3"})
        before = self.files(self.home)
        change = role_map.RoleMapChange("units", "claude2", "auto: units-low",
            RoleMapReadTime.now(timezone.utc).isoformat(), "automatic-transition", cause="auto")
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote):
            role_map.write_role_map(change)
            transition = accounts.group_transition("units")
        self.assertIsInstance(transition, accounts.GroupTransition)
        assert isinstance(transition, accounts.GroupTransition)
        self.assertEqual(transition.move_id, "automatic-transition")
        self.assertEqual(transition.why, accounts.RecordedTransitionReason("auto: units-low"))
        self.assertEqual(accounts.move_origin_fields(transition.origin), {"cause": "auto", "window": "unknown"})
        history = self.server_home / ".local/state/accounts/roles.jsonl"
        self.assertEqual(json.loads(history.read_text()), {
            "at": change.at, "group": "units", "label": "claude2", "why": "auto: units-low",
            "move_id": "automatic-transition", "cause": "auto", "window": "unknown", "source_account": "claude1"})
        # The readback may create a transport cache, but it never changes local selections or history.
        for path, contents in before.items():
            self.assertEqual((self.home / path).read_bytes(), contents)
        self.assertFalse((self.home / ".local/state/accounts/roles.jsonl").exists())

    def test_failed_mac_write_refuses_once_without_changing_local_map_history_or_cache(self) -> None:
        self.seed(self.home, groups={"units": "claude3"})
        before = self.files(self.home)
        with patch.object(role_map, "ssh_role_map", side_effect=OSError("connection refused")):
            with self.assertRaises(accounts.AccountsError) as refused:
                _ = accounts.set_group_account("units", "claude2", why="operator choice", move_id="failed-move")
        message = str(refused.exception)
        self.assertEqual(message, "accounts: natedev refused units → claude2")
        self.assertEqual(self.files(self.home), before)

    def test_mac_workers_write_preserves_remote_groups_and_all_move_evidence(self) -> None:
        self.seed(self.home, groups={"units": "claude3"}, workers="codex3")
        self.seed(self.server_home, groups={"units": "claude2", "showrunners": "claude1"})
        before = self.files(self.home)
        change = role_map.RoleMapChange("workers", "codex3", "quota exhausted",
            RoleMapReadTime.now(timezone.utc).isoformat(), "worker-move", "refusal", "five_hour", "2026-10-16T17:00:00+00:00")
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote) as ssh:
            role_map.write_role_map(change)
        self.assertEqual(ssh.call_count, 1)
        self.assertEqual(self.files(self.home), before)
        config = worker_names.migrated_accounts_state(self.server_home).file
        self.assertEqual(json.loads(config.read_text()), {"workers": "codex3"})
        groups = self.server_home / ".local/state/accounts/groups.json"
        self.assertEqual(json.loads(groups.read_text()), {"units": "claude2", "showrunners": "claude1"})
        history = (groups.parent / "roles.jsonl").read_text().splitlines()
        self.assertEqual(len(history), 1)
        self.assertEqual(json.loads(history[0]), {"role": "workers", "label": "codex3",
            "account_label": "codex3", "why": "quota exhausted", "at": change.at,
            "move_id": "worker-move", "cause": "refusal", "window": "five_hour", "reset": change.reset,
            "source_account": "codex1"})

    def test_authoritative_workers_write_preserves_home_cutovers_and_every_other_configuration_key(self) -> None:
        self.seed(self.home, groups={"units": "claude2"}, workers="codex1")
        configuration = accounts.accounts_config_file()
        original: dict[str, object] = {
            "workers": "codex1",
            "home_cutovers": [
                {"label": "claude2", "login": "claude@example.invalid", "at": "2026-10-16T12:00:00Z"},
                {"label": "codex2", "login": "codex@example.invalid", "at": "2026-10-16T16:00:00Z"},
            ],
            "unit": "codex2",
            "future_setting": {"enabled": True, "values": [1, "kept", None]},
        }
        _ = configuration.write_text(json.dumps(original))
        groups_before = accounts.groups_file().read_bytes()
        change = role_map.RoleMapChange("workers", "codex3", "operator choice",
                                        RoleMapReadTime.now(timezone.utc).isoformat())
        with patch.object(socket, "gethostname", return_value="natedev"):
            role_map.write_role_map(change)
        self.assertEqual(json.loads(configuration.read_text()), {**original, "workers": "codex3"})
        self.assertEqual(accounts.groups_file().read_bytes(), groups_before)
        entries = (accounts.groups_file().parent / "roles.jsonl").read_text().splitlines()
        self.assertEqual(len(entries), 1)
        self.assertEqual(json.loads(entries[0])["label"], "codex3")

    def test_mac_cli_workers_selection_writes_natedev_without_requiring_a_local_account(self) -> None:
        self.seed(self.home, groups={"units": "claude3"}, workers="codex1")
        self.seed(self.server_home, groups={"units": "claude2"})
        before = self.files(self.home)
        self.assertFalse((self.home / ".codex3").exists())
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote) as ssh:
            self.assertEqual(self.cli("set-role", "workers", "codex3"), (0, "", ""))
        self.assertEqual(ssh.call_count, 1)
        self.assertEqual(self.files(self.home), before)
        config = worker_names.migrated_accounts_state(self.server_home).file
        self.assertEqual(json.loads(config.read_text()), {"workers": "codex3"})
        entries = (self.server_home / ".local/state/accounts/roles.jsonl").read_text().splitlines()
        self.assertEqual(len(entries), 1)
        entry = cast(dict[str, object], json.loads(entries[0]))
        self.assertEqual((entry["role"], entry["label"], entry["why"]), ("workers", "codex3", "by hand"))
        self.assertNotIn("reset", entry)

    def test_mac_read_uses_natedev_selection_and_refreshes_cache_without_overwriting_local_map(self) -> None:
        self.seed(self.home, groups={"units": "claude3"}, workers="codex3")
        self.seed(self.server_home, groups={"units": "claude2", "showrunners": "claude1"})
        local_groups = accounts.groups_file().read_bytes()
        local_workers = accounts.accounts_config_file().read_bytes()
        with (patch.object(role_map, "ssh_role_map", side_effect=self.remote) as ssh,
              patch.object(role_map, "datetime", RoleMapReadTime)):
            selected = role_map.read_role_map()
        self.assertEqual(ssh.call_count, 1)
        self.assertEqual(selected.groups, {"units": "claude2", "showrunners": "claude1"})
        self.assertEqual(selected.workers, "codex1")
        cache = role_map.role_map_cache_file()
        self.assertTrue(cache.is_file())
        self.seed(self.server_home, groups={"units": "claude1"}, workers="codex3")
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote):
            selected = role_map.read_role_map()
        self.assertEqual((selected.groups, selected.workers), ({"units": "claude1"}, "codex3"))
        before_cache = cache.read_bytes()
        with (patch.object(role_map, "ssh_role_map", side_effect=OSError("offline")),
              redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO())):
            cached = role_map.read_role_map()
        self.assertEqual(cached, selected)
        self.assertEqual(cache.read_bytes(), before_cache)
        self.assertEqual(accounts.groups_file().read_bytes(), local_groups)
        self.assertEqual(accounts.accounts_config_file().read_bytes(), local_workers)

    def test_unreachable_natedev_uses_cached_map_and_names_cache_time_in_users_zone(self) -> None:
        self.seed(self.server_home, groups={"units": "claude2"})
        with (patch.object(role_map, "ssh_role_map", side_effect=self.remote),
              patch.object(role_map, "datetime", RoleMapReadTime)):
            expected = role_map.read_role_map()
        output, error = io.StringIO(), io.StringIO()
        with (patch.object(role_map, "ssh_role_map", side_effect=OSError("offline")),
              redirect_stdout(output), redirect_stderr(error)):
            actual = role_map.read_role_map()
        self.assertEqual(actual, expected)
        self.assertEqual((output.getvalue() + error.getvalue()).splitlines(), [
            "role map from 2026-10-16 11:24 EDT; natedev fetch failed: offline"])

    def test_unreachable_natedev_without_cache_refuses_instead_of_using_local_selections(self) -> None:
        self.seed(self.home, groups={"units": "claude3"}, workers="codex3")
        before = self.files(self.home)
        with patch.object(role_map, "ssh_role_map", side_effect=OSError("offline")):
            with self.assertRaises(role_map.RoleMapUnavailable) as refused:
                _ = role_map.read_role_map()
        self.assertEqual(str(refused.exception),
                         "accounts: cannot read role map from natedev; no usable map")
        self.assertEqual(self.files(self.home), before)

    def test_status_refuses_an_unavailable_remote_map_unless_stored(self) -> None:
        self.seed(self.home, groups={"units": "claude3", "showrunners": "claude2"}, workers="codex3")
        expected = "role map: unavailable; cannot read role map from natedev; no usable map; restore access to natedev or its saved role map; run accounts.py status --stored"
        self.assertFalse(role_map.role_map_cache_file().exists())
        before = self.files(self.home)
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=OSError("synthetic offline")) as ssh,
              patch.object(agent_accounts, "claude_live", side_effect=AssertionError("no signed-in Claude")),
              patch.object(accounts, "_codex_live", side_effect=AssertionError("no signed-in Codex")),
              patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess")),
              patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected Popen"))):
            for flags in ((), ("--json",)):
                with self.subTest(flags=flags):
                    observed = [f"* {label}: not set up; no folder holds this account; run accounts.py setup {label}"
                                for label in ("claude1", "claude2", "claude3", "codex1", "codex3")]
                    self.assertEqual(self.cli("status", *flags), (1, "", "\n".join([*observed, expected]) + "\n"))
            self.assertEqual(ssh.call_count, 2)
            ssh.reset_mock()
            code, output, error = self.cli("status", "--json", "--stored")
            ssh.assert_not_called()
        self.assertEqual((code, error), (0, ""))
        document = cast(dict[str, object], json.loads(output))
        rows = cast(list[dict[str, object]], document["accounts"])
        self.assertTrue(rows)
        self.assertTrue(all(row["roles"] == [] for row in rows))
        self.assertIn(expected, cast(list[str], document["problems"]))
        self.assertEqual(self.files(self.home), before)

    def test_stored_role_map_uses_old_cache_without_transport_or_writes_then_restores_remote_reads(self) -> None:
        self.seed(self.home, groups={"units": "claude3"}, workers="codex3")
        self.seed(self.server_home, groups={"units": "claude2", "showrunners": "claude1"}, workers="codex1")
        cache = role_map.role_map_cache_file()
        _ = cache.write_text(json.dumps({"at": "2001-01-02T03:04:00+00:00", "map": {
            "groups": {"units": "claude1", "showrunners": "claude2"}, "workers": "codex3"}}))
        before = self.files(self.home)
        cache_stat = cache.stat()
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("stored role map reached ssh")),
              patch.object(subprocess, "run", side_effect=AssertionError("stored role map spawned a process")),
              patch.object(subprocess, "Popen", side_effect=AssertionError("stored role map spawned Popen")),
              role_map.stored_role_map()):
            selected = role_map.read_role_map()
            again = role_map.read_role_map()
            supplied = role_map.RoleMap({"units": "claude3"}, "codex1")
            with role_map.supplied_role_map(supplied):
                self.assertEqual(role_map.read_role_map(), supplied)
            self.assertEqual(role_map.read_role_map(), selected)
        self.assertEqual((selected.groups, selected.workers),
                         ({"units": "claude1", "showrunners": "claude2"}, "codex3"))
        self.assertEqual(again, selected)
        self.assertEqual(self.files(self.home), before)
        self.assertEqual((cache.stat().st_ino, cache.stat().st_mtime_ns), (cache_stat.st_ino, cache_stat.st_mtime_ns))
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote) as ssh:
            refreshed = role_map.read_role_map()
        ssh.assert_called_once_with(("role-map-read",))
        self.assertEqual((refreshed.groups, refreshed.workers),
                         ({"units": "claude2", "showrunners": "claude1"}, "codex1"))

    def test_stored_status_without_usable_remote_cache_has_empty_roles_and_the_role_problem(self) -> None:
        self.seed(self.home, groups={"units": "claude3", "showrunners": "claude2"}, workers="codex3")
        expected = "role map: unavailable; cannot read role map from natedev; no usable map; restore access to natedev or its saved role map; run accounts.py status --stored"
        cache = role_map.role_map_cache_file()
        for contents in (None, "not JSON", '{"at": "invalid", "map": {}}'):
            if contents is None:
                cache.unlink(missing_ok=True)
            else:
                _ = cache.write_text(contents)
            before = self.files(self.home)
            with (self.subTest(cache=contents),
                  patch.object(role_map, "is_role_map_host", return_value=False),
                  patch.object(role_map, "ssh_role_map", side_effect=AssertionError("stored status reached ssh")),
                  patch.object(agent_accounts, "claude_live", side_effect=AssertionError("stored Claude read")),
                  patch.object(accounts, "_codex_live", side_effect=AssertionError("stored Codex read")),
                  patch.object(subprocess, "run", side_effect=AssertionError("stored subprocess")),
                  patch.object(subprocess, "Popen", side_effect=AssertionError("stored Popen"))):
                code, output, error = self.cli("status", "--json", "--stored")
            self.assertEqual((code, error), (0, ""))
            document = cast(dict[str, object], json.loads(output))
            rows = cast(list[dict[str, object]], document["accounts"])
            self.assertTrue(rows)
            self.assertTrue(all(row["roles"] == [] for row in rows))
            self.assertIn(expected, cast(list[str], document["problems"]))
            self.assertEqual(self.files(self.home), before)

    def test_stored_status_uses_cached_group_assignments_and_workers_instead_of_local_selections(self) -> None:
        self.seed(self.home, groups={"units": "claude3"}, workers="codex3")
        self.assertEqual(accounts.setup("claude2"), [])
        _ = (self.home / ".claude2/.claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "claude2@example.invalid"}}))
        cache = role_map.role_map_cache_file()
        _ = cache.write_text(json.dumps({"at": "2001-01-02T03:04:00+00:00", "map": {
            "groups": {"units": "claude2", "showrunners": "claude2"}, "workers": "codex1"}}))
        before = self.files(self.home)
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("stored status reached ssh")),
              patch.object(agent_accounts, "claude_live", side_effect=AssertionError("stored Claude read")),
              patch.object(accounts, "_codex_live", side_effect=AssertionError("stored Codex read"))):
            code, output, error = self.cli("status", "--json", "--stored")
        self.assertEqual((code, error), (0, ""))
        document = cast(dict[str, object], json.loads(output))
        rows = cast(list[dict[str, object]], document["accounts"])
        selected = next(row for row in rows if row["label"] == "claude2")
        self.assertEqual(selected["roles"], ["units", "showrunners", "producers"])
        self.assertIn("codex1: not set up; no folder holds this account; affected roles: workers; run accounts.py setup codex1",
                      cast(list[str], document["problems"]))
        self.assertEqual(self.files(self.home), before)

    def test_json_status_fetches_the_role_map_once_like_the_table(self) -> None:
        self.seed(self.server_home, groups={"units": "claude2", "showrunners": "claude2"}, workers="codex1")
        for flags in ((), ("--json",)):
            with (self.subTest(flags=flags),
                  patch.object(role_map, "ssh_role_map", side_effect=self.remote) as ssh,
                  patch.object(agent_accounts, "claude_live", side_effect=AssertionError("no signed-in Claude")),
                  patch.object(accounts, "_codex_live", side_effect=AssertionError("no signed-in Codex"))):
                code, _, error = self.cli("status", *flags)
            self.assertEqual((code, error), (0, ""))
            ssh.assert_called_once_with(("role-map-read",))

    def test_status_caches_upcoming_moves_with_the_role_map_for_stored_and_offline_reads(self) -> None:
        self.seed(self.server_home, groups={"units": "claude2"})
        with (scratch_account_home(self.server_home, {}, clear=False),
              patch.object(socket, "gethostname", return_value="natedev")):
            _ = next_moves.add_next_move("showrunners", 1, "claude3", fallback_targets=("claude2",))
            expected = ["Upcoming moves:", *next_moves.list_next_moves().splitlines()]
        with patch.object(role_map, "ssh_role_map", side_effect=self.remote) as ssh:
            code, output, error = self.cli("status", "--json")
        self.assertEqual((code, error), (0, ""))
        ssh.assert_called_once_with(("role-map-read",))
        self.assertEqual(json.loads(output)["upcoming_moves"], expected)
        cache = role_map.role_map_cache_file()
        self.assertEqual(json.loads(cache.read_text())["map"]["upcoming_moves"], expected)
        before = self.files(self.home)
        with (patch.object(role_map, "ssh_role_map", side_effect=AssertionError("stored status reached ssh")) as ssh,
              patch.object(subprocess, "run", side_effect=AssertionError("stored status spawned a process")),
              patch.object(subprocess, "Popen", side_effect=AssertionError("stored status spawned Popen"))):
            for flags in ((), ("--json",)):
                with self.subTest(flags=flags):
                    code, output, error = self.cli("status", "--stored", *flags)
                    self.assertEqual((code, error), (0, ""))
                    if flags:
                        self.assertEqual(json.loads(output)["upcoming_moves"], expected)
                    else:
                        self.assertIn("\n".join(expected), output)
            ssh.assert_not_called()
        self.assertEqual(self.files(self.home), before)
        with patch.object(role_map, "ssh_role_map", side_effect=OSError("fixture offline")) as ssh:
            code, output, error = self.cli("status", "--json")
        self.assertEqual((code, error), (0, ""))
        ssh.assert_called_once_with(("role-map-read",))
        self.assertEqual(json.loads(output)["upcoming_moves"], expected)
        self.assertEqual(self.files(self.home), before)

    def test_unset_workers_role_refuses_instead_of_resolving_a_default_home(self) -> None:
        self.seed(self.server_home, groups={})
        _ = worker_names.migrated_accounts_state(self.server_home).file.write_text("{}")
        with (patch.object(role_map, "ssh_role_map", side_effect=self.remote),
              patch.object(agent_accounts, "codex_account_home",
                           side_effect=AssertionError("unset workers must not choose a home"))):
            with self.assertRaises(ValueError) as refused:
                _ = agent_accounts.workers_home()
        self.assertEqual(str(refused.exception),
                         "accounts: workers has no mapped account; run accounts.py set-role workers <codexN>")

    def test_mac_launch_reads_the_map_once_per_command_and_the_next_command_observes_a_change(self) -> None:
        program = self.home / ".local/bin/claude"
        program.parent.mkdir(parents=True)
        _ = program.write_text("#!/bin/sh\nexit 99\n")
        program.chmod(0o700)
        self.seed(self.server_home, groups={"units": "claude2"})
        self.assertEqual(accounts.setup("claude2"), [])
        self.assertEqual(accounts.setup("claude3"), [])
        for label in ("claude2", "claude3"):
            _ = (self.home / f".{label}/.claude.json").write_text(json.dumps({
                "oauthAccount": {"emailAddress": f"{label}@example.invalid"}}))
        with (patch.object(role_map, "ssh_role_map", side_effect=self.remote) as ssh,
              patch.object(os, "execvpe") as launch):
            self.assertEqual(self.cli("exec", "units", "--version"), (0, "", ""))
            self.assertEqual(ssh.call_count, 1)
            self.assertEqual(cast(dict[str, str], launch.call_args.args[2])["CLAUDE_CONFIG_DIR"],
                             str(self.home / ".claude2"))
            self.seed(self.server_home, groups={"units": "claude3"})
            self.assertEqual(self.cli("exec", "units", "--version"), (0, "", ""))
            self.assertEqual(ssh.call_count, 2)
            self.assertEqual(cast(dict[str, str], launch.call_args.args[2])["CLAUDE_CONFIG_DIR"],
                             str(self.home / ".claude3"))

    def test_mapped_workers_refuse_missing_setup_and_login_without_launching_another_home(self) -> None:
        self.seed(self.server_home, groups={})
        for is_set_up in (False, True):
            if is_set_up:
                (self.home / ".codex1").mkdir()
            with self.subTest(is_set_up=is_set_up):
                state = "not logged in" if is_set_up else "not set up"
                step = (f"CODEX_HOME={shlex.quote(str(self.home / '.codex1'))} codex login"
                        if is_set_up else "run accounts.py setup codex1")
                with (patch.object(role_map, "ssh_role_map", side_effect=self.remote),
                      patch.object(os, "execvpe") as launch):
                    code, output, error = self.cli("exec", "workers", "--version")
                self.assertEqual((code, output, error), (2, "",
                    f"accounts: workers is on codex1, which is {state} on this machine; {step}\n"))
                launch.assert_not_called()


    def test_status_keeps_its_table_and_prints_the_same_missing_setup_and_login_refusals(self) -> None:
        self.seed(self.server_home, groups={"units": "claude2", "showrunners": "claude2"})
        for is_set_up in (False, True):
            if is_set_up:
                self.assertEqual(accounts.setup("claude2"), [])
                (self.home / ".codex1").mkdir()
            with self.subTest(is_set_up=is_set_up):
                state = "not logged in" if is_set_up else "not set up"
                claude_step = (f"run CLAUDE_CONFIG_DIR={shlex.quote(str(self.home / '.claude2'))} claude and /login"
                               if is_set_up else "run accounts.py setup claude2")
                codex_step = (f"CODEX_HOME={shlex.quote(str(self.home / '.codex1'))} codex login"
                              if is_set_up else "run accounts.py setup codex1")
                with (patch.object(role_map, "ssh_role_map", side_effect=self.remote) as ssh,
                      patch.object(accounts, "_stored_usage", return_value={})):
                    code, output, error = self.cli("status")
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(ssh.call_count, 1)
                self.assertIn("| Folder", output)
                cause = (f"{self.home / '.claude2'} has no readable sign-in" if is_set_up
                         else "no folder holds this account")
                self.assertIn(("" if is_set_up else "* ") + f"claude2: {state}; {cause}; affected roles: units, showrunners; {claude_step}",
                              output.splitlines())
                expected_codex = (f"~/.codex1: not logged in; the home has no readable sign-in; affected roles: workers; sign in as codex1 at ~/.codex1; {codex_step}"
                    if is_set_up else f"* codex1: {state}; no folder holds this account; affected roles: workers; {codex_step}")
                self.assertIn(expected_codex, output.splitlines())


if __name__ == "__main__":
    _ = unittest.main()
