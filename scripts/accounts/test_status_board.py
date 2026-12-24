"""Test the accounts board columns, lines, and tones for the Hana console Accounts page."""
from __future__ import annotations

from dataclasses import astuple, replace
from collections import Counter
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Literal, cast, override
import unittest
from unittest.mock import PropertyMock, patch
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from scripts.accounts import account_colors
from scripts.accounts import accounts, next_moves, role_map, session_state
from scripts.accounts.home_test_support import scratch_account_home
from scripts.agents import pane_record, remote
from scripts.herdr import pane_reader, herdr, herdr_types, pane_launch, worker_panes
from scripts.lib import conf, models_registry, process_start
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import process_table, session_records, sessions
from scripts.message.codex_test_support import write_codex_account
from scripts.production import development_roles, session_staff, staff
from scripts.whoami import account, agent_accounts

NOW = datetime(2026, 10, 16, 18, tzinfo=timezone.utc)
ZONE = ZoneInfo("America/New_York")


def row(label: str, roles: tuple[str, ...], counts: tuple[accounts.RoleSessionCounts | accounts.NoRoleCount, ...],
        weekly: float | None, resets: str | None, credits: float | Literal["unlimited"] | None, *,
        selected: tuple[str, ...] = (), use_credits: bool = False, read: bool = True) -> accounts.StatusRow:
    unavailable = accounts.StatusUnavailable("unavailable")
    return accounts.StatusRow(
        label=label, tool="claude", folder=f"~/.{label}", login="fixture@example.invalid", roles=roles,
        weekly_left_percent=unavailable if weekly is None else weekly,
        resets_at=unavailable if resets is None else datetime.fromisoformat(resets),
        credits=unavailable if credits is None else credits, on_credits="no", use_credits=use_credits,
        read_at=NOW - timedelta(minutes=1) if read else unavailable, read_outcome=agent_accounts.UsageReadOutcome.OK,
        attempted_at=NOW, role_counts=counts, selected_roles=selected)


def counts(busy: int, idle: int, paused: int, exited: int) -> accounts.RoleSessionCounts:
    return accounts.RoleSessionCounts(busy, idle, paused, exited)


def fixture() -> accounts.StatusReading:
    """A readable status fixture for the board: deliberately unsorted and mixed case."""
    rows = (
        row("Gamma", ("workers",), (counts(1, 2, 0, 1),), 74, "2026-10-24T18:00:00+00:00", None),
        row("beta", ("workers",), (counts(7, 5, 0, 0),), 20.2, "2026-10-17T18:00:00+00:00", 13446.2, read=False),
        row("Echo", ("showrunners", "unit directors"), (counts(0, 0, 0, 0), counts(0, 0, 0, 0)), None, None, None, read=False),
        row("aLpha", ("showrunners", "unit directors"), (counts(1, 0, 0, 1), counts(2, 1, 0, 0)), 60.4,
            "2026-10-16T18:00:00+00:00", "unlimited", selected=("showrunners",), use_credits=True),
        row("Foxtrot", ("spare",), (accounts.NoRoleCount(),), 90, "2026-10-22T18:00:00+00:00", None, use_credits=True),
        row("Charlie", ("workers",), (counts(0, 1, 0, 0),), 8.4, "2026-10-18T18:00:00+00:00", None),
        row("Delta", ("spare",), (accounts.NoRoleCount(),), 25, "2026-10-23T18:00:00+00:00", None),
    )
    return accounts.StatusReading(rows, (), (), ZONE, NOW)


def text(spans: list[accounts.BoardSpan]) -> str:
    return "".join(span["text"] for span in spans)


@contextmanager
def shown_footers(footers: dict[str, tuple[bool, tuple[str, ...]]]) -> Generator[None]:
    """Give each session one pane. Each entry holds the Codex flag and the footer lines."""
    def read(pane: str, *, codex: bool) -> tuple[str, ...]:
        shown_by_codex, footer = footers[pane.removeprefix("pane-")]
        assert codex == shown_by_codex, pane
        return footer

    def panes() -> list[pane_reader.PaneIdentity]:
        return [pane_reader.PaneIdentity(pane_id=f"pane-{session}", label=None, terminal_id="", workspace_id="w1",
                                   session_id=session) for session in footers]

    with (patch.object(pane_reader, "herdr_binary", return_value="herdr"),
          patch.object(pane_reader.HerdrReader, "panes", side_effect=panes), patch.object(herdr.Herdr, "footer", side_effect=read)):
        yield


class StatusBoardTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(configuration / "accounts.conf",
                                 "move.next_percent=1\nusage_stale_minutes=10\n")
        _ = write_config_fixture(configuration / "statusline.conf")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(configuration)})))

    def test_the_table_matches_the_plugin_columns_lines_and_totals(self) -> None:
        board = accounts.status_board(fixture())
        keys = [column["key"] for column in board["columns"]]
        self.assertEqual([column["heading"] for column in board["columns"]],
                         ["", "account", "left", "role", "busy", "idle", "paused", "exited", "total", "resets", "credits", "enabled"])
        lines = [[text(line["cells"][key]) for key in keys] for line in board["rows"]]
        self.assertEqual(lines, [
            ["●", "aLpha", "60%", "showrunners ✓", "1", "0", "0", "1", "2", "14:00", "unlimited", "yes"],
            ["", "", "", "unit directors", "2", "1", "0", "0", "3", "", "", ""],
            ["●", "beta", "20%", "workers", "7", "5", "0", "0", "12", "Sat 14:00", "13,446", ""],
            ["●", "Charlie", "8%", "workers", "0", "1", "0", "0", "1", "Sun 14:00", "", ""],
            ["●", "Delta", "25%", "spare", "", "", "", "", "", "23 Oct", "", ""],
            ["●", "Echo", "—", "showrunners", "0", "0", "0", "0", "0", "", "", ""],
            ["", "", "", "unit directors", "0", "0", "0", "0", "0", "", "", ""],
            ["●", "Foxtrot", "90%", "spare", "", "", "", "", "", "Thu 14:00", "", "yes"],
            ["●", "Gamma", "74%", "workers", "1", "2", "0", "1", "4", "24 Oct", "", ""],
            ["", "total", "", "", "11", "9", "0", "2", "22", "", "", ""],
        ])
        self.assertEqual([column["align"] for column in board["columns"]],
                         ["left", "left", "right", "left", *["right"] * 5, "right", "right", "left"])

    def test_only_selected_claude_group_lines_name_their_group_for_the_move_menu(self) -> None:
        rows = (row("claude1", ("units", "showrunners", "workers"), (counts(1, 0, 0, 0),) * 3, 50, None, None,
                    selected=("units", "showrunners")),
                row("claude2", ("units",), (counts(0, 1, 0, 0),), 70, None, None),
                replace(row("codex1", ("units",), (counts(0, 0, 0, 0),), 80, None, None, selected=("units",)), tool="codex"))
        board = accounts.status_board(accounts.StatusReading(rows, (), (), ZONE, NOW))
        self.assertEqual([(text(line["cells"]["roles"]), line.get("group")) for line in board["rows"]], [
            ("units ✓", accounts.BoardGroup(account="claude1", group="units")),
            ("showrunners ✓", accounts.BoardGroup(account="claude1", group="showrunners")),
            ("workers", None), ("units", None), ("units ✓", None), ("", None)])

    def test_status_uses_one_queue_read_for_the_upcoming_list_and_first_targets(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with scratch_account_home(home, {}, clear=True), patch.object(role_map, "is_role_map_host", return_value=True):
            first = next_moves.add_next_move("units", 1, "claude2")
            later = next_moves.add_next_move("units", 2, "claude3")
            workers = next_moves.add_next_move("workers", 1, "codex2")
            entries = (first, later, workers)
            expected = next_moves.render_next_moves(entries)
            for content in (next_moves.encode_next_moves(entries), "[]", "["):
                with self.subTest(content=content):
                    _ = next_moves.next_moves_file().write_text(content)
                    with (patch.object(accounts, "_read_status", return_value=fixture()),
                          patch.object(next_moves, "read_next_moves", wraps=next_moves.read_next_moves) as read):
                        result = accounts.read_status(source=accounts.StoredUsageOnly())
                    read.assert_called_once_with()
                    if content == "[":
                        self.assertIsInstance(result.first_next_moves, accounts.NextMovesUnavailable)
                        self.assertIn("Upcoming moves: unavailable", result.upcoming_moves[0])
                    elif content == "[]":
                        self.assertEqual(result.first_next_moves, accounts.FirstNextMoveEntries())
                        self.assertEqual(result.upcoming_moves, ("Upcoming moves: none",))
                    else:
                        self.assertEqual(result.first_next_moves, accounts.FirstNextMoveEntries({"units": first, "workers": workers}))
                        self.assertEqual(result.upcoming_moves, ("Upcoming moves:", *expected.splitlines()))
            with (patch.object(accounts, "_read_status", return_value=fixture()),
                  patch.object(role_map, "is_role_map_host", return_value=False),
                  patch.object(role_map, "read_role_map", return_value=role_map.RoleMap({}, "codex1", upcoming_moves=("saved moves",))),
                  patch.object(next_moves, "read_next_moves", side_effect=AssertionError("unexpected queue read"))):
                result = accounts.read_status(source=accounts.StoredUsageOnly())
            self.assertEqual(result.upcoming_moves, ("saved moves",))
            self.assertIsInstance(result.first_next_moves, accounts.NextMovesUnavailable)

    def test_tones_mark_access_and_low_quota(self) -> None:
        _ = write_config_fixture(conf.path("review_links"),
                                 "accounts_quota_warning_percent=10\naccounts_quota_urgent_percent=5\n")
        rows = {text(line["cells"]["label"]): line for line in accounts.status_board(fixture())["rows"]}
        self.assertEqual({label: line["cells"]["dot"][0]["tone"] for label, line in rows.items() if line["cells"]["dot"]},
                         {"aLpha": "success", "beta": "error", "Charlie": "success", "Delta": "success", "Echo": "error",
                          "Foxtrot": "success", "Gamma": "success"})
        self.assertEqual({label: line["cells"]["left"][0]["tone"] for label, line in rows.items() if line["cells"]["left"]},
                         {"aLpha": "success", "beta": "warning", "Charlie": "warning", "Delta": "success", "Echo": "default",
                          "Foxtrot": "success", "Gamma": "success"})
        self.assertEqual(rows["total"]["cells"]["label"], [accounts.BoardSpan(text="total", tone="default", kind="bold")])

    def test_quota_boundaries_color_the_left_cell_and_keep_the_dot(self) -> None:
        _ = write_config_fixture(conf.path("review_links"),
                                 "accounts_quota_warning_percent=12\naccounts_quota_urgent_percent=7\n")
        rows = tuple(row(f"Level {value:02}", ("workers",), (counts(0, 0, 0, 0),), value, None, None)
                     for value in (6, 7, 12, 24, 25))
        board = accounts.status_board(accounts.StatusReading(rows, (), (), ZONE, NOW))
        cells = [line["cells"] for line in board["rows"][:-1]]
        self.assertEqual([(text(cell["left"]), cell["left"][0]["tone"]) for cell in cells],
                         [("6%", "error"), ("7%", "warning"), ("12%", "warning"), ("24%", "warning"), ("25%", "success")])
        self.assertEqual({cell["dot"][0]["tone"] for cell in cells}, {"success"})

    def test_reset_text_is_the_clock_the_weekday_or_the_date_in_the_zone(self) -> None:
        for at, expected in (("2026-10-17T02:00:00+00:00", "22:00"),  # The same New York day, the next UTC day.
                             ("2026-10-10T18:00:00+00:00", "Sat 14:00"), ("2026-10-22T18:00:00+00:00", "Thu 14:00"),
                             ("2026-10-09T18:00:00+00:00", "9 Oct"), ("2026-10-24T18:00:00+00:00", "24 Oct")):
            with self.subTest(at=at):
                board = accounts.status_board(accounts.StatusReading(
                    (row("Low", ("workers",), (counts(0, 0, 0, 0),), 50, at, None),), (), (), ZONE, NOW))
                self.assertEqual(text(board["rows"][0]["cells"]["resets"]), expected)

    def test_zero_is_a_value_and_spare_has_no_counts(self) -> None:
        reading = accounts.StatusReading((row("Zero", ("spare",), (accounts.NoRoleCount(),), 0, None, 0),), (), (), ZONE, NOW)
        cells = accounts.status_board(reading)["rows"][0]["cells"]
        self.assertEqual([text(cells[key]) for key in ("left", "roles", "busy", "total", "credits")], ["0%", "spare", "", "", "0"])

    def test_each_worker_role_keeps_its_own_counts_and_the_total_adds_them(self) -> None:
        reading = accounts.StatusReading((row("Watch", ("workers", "reviewers"), (counts(2, 3, 0, 0), counts(1, 4, 0, 0)),
                                              50, None, None),), (), (), ZONE, NOW)
        board = accounts.status_board(reading)
        keys = ("roles", "busy", "idle", "paused", "exited", "total")
        self.assertEqual([[text(line["cells"][key]) for key in keys] for line in board["rows"]],
                         [["workers", "2", "3", "0", "0", "5"], ["reviewers", "1", "4", "0", "0", "5"], ["", "3", "7", "0", "0", "10"]])

    def test_the_board_is_stale_at_the_next_local_midnight(self) -> None:
        self.assertEqual(accounts.status_board(fixture())["stale_at"], "2026-10-17T04:00:00+00:00")
        late = accounts.StatusReading((), (), (), ZONE, datetime(2026, 11, 1, 3, 30, tzinfo=timezone.utc))
        # 23:30 EDT on 31 Oct; the clocks go back at 02:00 on 1 Nov, so midnight is still EDT.
        self.assertEqual(accounts.status_board(late)["stale_at"], "2026-11-01T04:00:00+00:00")

    def test_no_accounts_is_an_empty_table_and_a_stale_read_is_red(self) -> None:
        self.assertEqual(accounts.status_board(accounts.StatusReading((), (), (), ZONE, NOW))["rows"], [])
        stale = replace(fixture().rows[0], read_at=NOW - timedelta(hours=1))
        board = accounts.status_board(accounts.StatusReading((stale,), (), (), ZONE, NOW))
        self.assertEqual(board["rows"][0]["cells"]["dot"][0]["tone"], "error")

    def test_board_omits_a_test_unit_found_through_a_saved_launch(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / ".claude1"
        test = staff.StaffRow(staff.StaffId(str(uuid4())), "test_unit", "fixture-test-owner", staff.STAFF_ROOT,
                              current_session=staff.StaffId(str(uuid4())))
        old = str(uuid4())
        session = sessions.SessionRecord(pid=42, sessionId=old, name=test.name, messagingSocketPath="",
                                         updatedAt=1, tmux="", formerNames=[])
        (root / "launch.json").touch()
        read = accounts._read_local_role_sessions  # pyright: ignore[reportPrivateUsage]
        with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((test,))),
              patch.object(sessions, "sessions_dir", return_value=root / "registry"),
              patch.object(sessions, "read_registry", return_value=session_records.RegistryRead((), ())),
              patch.object(sessions, "running_sessions", return_value=[session]),
              patch.object(accounts, "_session_counts_machine", return_value="natedev"),
              patch.object(pane_launch, "record_directory", return_value=root),
              patch.object(pane_launch, "read_valid_entries", return_value={
                  old: {"session_id": old, "staff_id": test.id, "written_at": 1}}),
              patch.object(accounts, "_session_config_dir", return_value=account.ConfiguredClaudeFolder(home)),
              patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK)):
            observed = read(accounts.GroupAccounts(units="claude1"), include_workers=False)
            retry = read(accounts.GroupAccounts(), include_workers=False, include_activity=False)
        self.assertEqual(retry.live_claude_accounts, frozenset({(old, "claude1")}))
        self.assertEqual(observed.counts, {})
        self.assertEqual(observed.members["units"], [])

    def test_local_model_counts_use_the_live_footer_of_each_staff_kind(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        claude_home, codex_home, second_codex_home = root / ".claude1", root / ".codex1", root / ".codex2"
        workspace = staff.PresentWorktree(remote.local_machine(), root / "worktree")
        def make_member(kind: staff.Kind, name: str, parent: staff.StaffRoot | staff.ReportsTo = staff.STAFF_ROOT) -> staff.StaffRow:
            identity = staff.StaffId(str(uuid4()))
            return staff.StaffRow(identity, kind, name, parent, current_session=identity)

        unit = replace(make_member("unit", "fixture-unit"), worktree=workspace,
                       ownership=staff.RecordedOwnership(2, "claude", workspace.machine, fenced=True))
        parent = staff.ReportsTo(unit.id)
        claude_roles = (unit, make_member("showrunner", "fixture-showrunner"),
                        make_member("test_producer", "i1716-fixture-claude-producer"), make_member("worker", "fixture-claude-worker", parent),
                        make_member("test_worker", "fixture-test-worker", parent))
        millisecond = int(NOW.timestamp() * 1000)
        thread_prefix = (millisecond << 80) | (7 << 76) | (2 << 62)
        codex_roles = tuple(replace(member, current_session=staff.StaffId(str(UUID(int=thread_prefix + index))))
                            for index, member in enumerate((
                                make_member("test_producer", "i1716-fixture-codex-producer"),
                                make_member("worker", "fixture-codex-worker", parent),
                                make_member("worker", "fixture-designer", parent),
                                make_member("worker", "fixture-reviewer", parent),
                                make_member("test_unit", "i1716-00e4a339-5-unit"),
                                make_member("test_showrunner", "i1716-00e4a339-5-showrunner"))))
        codex_roles = (codex_roles[0], codex_roles[1],
                       replace(codex_roles[2], role=staff.KnownWorkerRole("astra-designer")),
                       replace(codex_roles[3], role=staff.KnownWorkerRole("astra-reviewer")),
                       *(replace(member, ownership=staff.RecordedOwnership(2, "codex", workspace.machine),
                                 home=staff.SessionHome(home))
                         for member, home in zip(codex_roles[4:], (codex_home, second_codex_home))))
        open_worker = replace(make_member("worker", "fixture-open-worker", parent),
                              current_session=staff.StaffId(str(UUID(int=thread_prefix + len(codex_roles)))))
        claude_roles = (*claude_roles[:2], replace(claude_roles[2],
            ownership=staff.RecordedOwnership(1, "claude", workspace.machine)), replace(claude_roles[3],
            ownership=staff.RecordedOwnership(1, "claude", workspace.machine), role=staff.KnownWorkerRole("review")),
            replace(claude_roles[4], ownership=staff.RecordedOwnership(1, "claude", workspace.machine)))
        codex_roles = (replace(codex_roles[0], ownership=staff.RecordedOwnership(1, "codex", workspace.machine)),
                       replace(codex_roles[1], role=staff.KnownWorkerRole("review")),
                       *(replace(member, ownership=staff.RecordedOwnership(1, "codex", workspace.machine))
                         for member in codex_roles[2:4]), *codex_roles[4:])
        members = (*claude_roles, *codex_roles, open_worker)
        claude_models = ("claude-opus-5-5", "claude-opus-5-5", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5-5")
        claude_labels = ("Opus 5.5", "Opus 5.5", "Fable 5.1", "Opus 5.5", "Opus 5.5")
        efforts = ("xhigh", "max", "high", "medium")
        codex_models = ("gpt-6.2-sol", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.2-astra")
        codex_labels = ("GPT-6.2-Sol", "GPT-6.2-Sol", "GPT-6.2-Astra", "GPT-6.2-Astra", "GPT-6.2-Sol", "GPT-6.2-Astra")
        codex_home.mkdir()
        _ = (codex_home / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2-Sol"},
            {"slug": "gpt-6.2-astra", "display_name": "GPT-6.2-Astra"}]}))
        second_codex_home.mkdir()
        _ = (second_codex_home / "models_cache.json").write_bytes((codex_home / "models_cache.json").read_bytes())
        notes = root / "notes"
        write_codex_account(codex_home, notes, "codex1")
        write_codex_account(second_codex_home, notes, "codex2")
        codex_efforts = (*efforts, "low", "high")
        footers: dict[str, tuple[bool, tuple[str, ...]]] = {
            **{member.current_session: (False, (f"  fixture | {label} {effort} | 1,000 | weekly 80% left",))
               for member, label, effort in zip(claude_roles, claude_labels, (*efforts, "medium"))},
            **{member.current_session: (True, (f"  {label} {effort} | fixture/worktree",))
               for member, label, effort in zip(codex_roles, codex_labels, codex_efforts)},
            open_worker.current_session: (True, ("  gpt-6.2-sol low fast | fixture/worktree",)),
        }
        live = [sessions.SessionRecord(pid=990001 + index, sessionId=member.current_session, name=member.name,
            messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], cwd=str(workspace.path), status="busy")
            for index, member in enumerate(claude_roles)]
        def running(*, registry: session_records.RegistryRead) -> list[sessions.SessionRecord]:
            del registry
            return list(live)

        backends = {member.id: staff.CodexBackend(codex_home) for member in (*codex_roles[1:4], open_worker)}
        read = cast(Callable[..., accounts.LocalRoleSessions], getattr(accounts, "_read_local_role_sessions"))
        codex_threads = {990011 + index: member.current_session
                         for index, member in enumerate((*codex_roles, open_worker))}
        commands = {pid: process_table.Process(pid, 1, "codex", "/bin/codex --no-daemon")
                    for pid in codex_threads}
        unreadable_pid = 990015
        # A second copy of the module under test, so its patches leave the first copy unchanged (List 2984).
        previous = ModuleType("scripts.accounts.main_accounts_fixture")
        previous.__file__ = accounts.__file__
        source = Path(accounts.__file__).read_bytes()
        _ = cast(object, self.enterContext(patch.dict(sys.modules, {previous.__name__: previous})))
        exec(compile(source, accounts.__file__, "exec"), previous.__dict__)
        read_main = cast(Callable[..., accounts.LocalRoleSessions], getattr(previous, "_read_local_role_sessions"))

        def codex_account(pid: int) -> account.ProcessCodexHome:
            return account.ProcessCodexHome(second_codex_home if pid == 990016 else codex_home)

        def read_live_pair(groups: accounts.GroupAccounts, host: str) -> tuple[accounts.LocalRoleSessions, accounts.LocalRoleSessions]:
            with (patch.object(previous, "producer_settings", new=accounts.producer_settings),
                  patch.object(previous, "_session_counts_machine", return_value=host),
                  patch.object(previous, "_session_config_dir", return_value=account.ConfiguredClaudeFolder(claude_home)),
                  patch.object(agent_accounts, "observe_workers_home",
                               return_value=agent_accounts.NoWorkersHome("fixture workers home is unavailable"))):
                return read_main(groups, include_models=True), read(groups, include_models=True)

        cases: tuple[tuple[Literal["claude", "codex"], str, str], ...] = (
            ("claude", "", "natedev"), ("codex", "", "mac"),
            ("codex", "arguments", "mac"), ("codex", "identity", "mac"))
        for family, unreadable, host in cases:
            membership = staff.StaffSnapshot(tuple(
                replace(member,
                    ownership=replace(member.ownership, host=host)
                    if isinstance(member.ownership, staff.RecordedOwnership) else member.ownership,
                    worktree=replace(member.worktree, machine=host)
                    if isinstance(member.worktree, staff.PresentWorktree) else member.worktree)
                for member in members))
            closed_worker = codex_roles[2] if host == "natedev" else claude_roles[3]

            def arguments(pid: int) -> list[str]:
                if unreadable == "arguments" and pid == unreadable_pid:
                    raise PermissionError("fixture process arguments denied")
                return commands[pid].arguments.split()

            def native(pid: int, _kind: str) -> pane_reader.NativeAgentProcess:
                if unreadable == "identity" and pid == unreadable_pid:
                    raise ValueError("fixture native identity is unavailable")
                return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(codex_threads[pid]), "fixture-start", {})

            with (scratch_account_home(root, {"AGENT_NOTES_DIR": str(notes)}, clear=True),
                  patch.object(staff, "local_snapshot", return_value=membership) as staff_snapshot,
                  patch.object(staff.StaffSnapshot, "backends", new_callable=PropertyMock, return_value=backends),
                  patch.object(sessions, "running_sessions", side_effect=running),
                  patch.object(sessions, "sessions_dir", return_value=root / "registry"),
                  patch.object(pane_launch, "record_directory", return_value=root / "launches"),
                  patch.object(session_staff, "pane_parents", return_value=(unit,)),
                  patch.object(worker_panes, "observe_parents", return_value={
                      unit.id: [worker_panes.OpenWorker(open_worker, "w1:p1", "fixture", herdr.AgentStatus.IDLE)]}),
                  patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK),
                  patch.object(accounts, "producer_settings",
                               return_value=models_registry.LaunchSettings(family, "different-launch-model", "low", "")),
                  patch.object(accounts, "_session_counts_machine", return_value=host),
                  patch.object(accounts, "_session_config_dir", return_value=account.ConfiguredClaudeFolder(claude_home)),
                  patch.object(herdr.Herdr, "agents", return_value=[]),
                  patch.object(process_table, "snapshot", return_value=commands),
                  patch.object(pane_record, "process_arguments", side_effect=arguments),
                  patch.object(process_start, "process_start", return_value=process_start.Started("fixture-start")),
                  patch.object(pane_reader, "native_process", side_effect=native),
                  patch.object(pane_reader, "codex_launch_identity",
                               return_value=pane_reader.CodexLaunchIdentityUnknown("fixture native identity is unavailable")),
                  patch.object(account, "process_codex_home", side_effect=codex_account),
                  shown_footers(footers)):
                groups = accounts.GroupAccounts(units="claude1", showrunners="claude1")
                observed = read(groups, include_models=True)
                after = observed
                if not unreadable:
                    live_staff = staff.StaffSnapshot(tuple(
                        replace(member, kind=development_roles.base_kind(member.kind),
                                name=member.name.removeprefix("i1716-"),
                                ownership=staff.RecordedOwnership(2, "claude", "other-host", fenced=True)
                                if member.kind == "test_producer" else member.ownership)
                        if development_roles.is_test_kind(member.kind) else member for member in membership.rows))
                    missing = make_member("producer", "fixture-producer-without-home")
                    if family == "codex":
                        live_staff = replace(live_staff, rows=(*live_staff.rows, missing))
                    staff_snapshot.return_value = live_staff
                    legacy, read_live = read_live_pair(groups, host)
                    staff_snapshot.return_value = membership
                    self.assertEqual({key: counts for key, counts in read_live.counts.items() if key[1] == "producers"},
                                     {key: counts for key, counts in legacy.counts.items() if key[1] == "producers"})
                    self.assertEqual(read_live.session_lines, legacy.session_lines)
                    if family == "codex":
                        self.assertIn(f"producer {missing.name}: fixture workers home is unavailable", read_live.session_lines)
                    self.assertTrue(any(claude_roles[2].current_session in line for line in read_live.session_lines))
                    active_home, active_producer = ((claude_home, claude_roles[2]) if family == "claude"
                                                    else (codex_home, codex_roles[0]))
                    self.assertEqual(set(read_live.counts[active_home, "producers"]), {active_producer.current_session})
                    live_model = read_live.models[active_home, active_producer.current_session]
                    main_model = legacy.models[active_home, active_producer.current_session]
                    self.assertIsInstance(live_model, accounts.ObservedSessionModel)
                    self.assertEqual(astuple(live_model), astuple(main_model))
                    self.assertEqual(read(groups, include_models=True).counts, observed.counts)
                    designer_process = next((pid for pid, identity in codex_threads.items()
                                             if identity == closed_worker.current_session), None)
                    finished = commands.pop(designer_process) if designer_process is not None else None
                    previous_live = live[:]
                    live[:] = [entry for entry in live if entry["sessionId"] != closed_worker.current_session]
                    after = read(groups, include_models=True)
                    if designer_process is not None and finished is not None:
                        commands[designer_process] = finished
                    live[:] = previous_live

            expected = {
                (home, member.current_session): accounts.ObservedSessionModel(model, effort)
                for home, members, models, model_efforts in (
                    (claude_home, claude_roles, claude_models, (*efforts, "medium")),
                    (codex_home, codex_roles[:-1], codex_models[:-1], codex_efforts[:-1]),
                    (second_codex_home, codex_roles[-1:], codex_models[-1:], codex_efforts[-1:]),
                )
                for member, model, effort in zip(members, models, model_efforts)
                if not unreadable or member.current_session != codex_threads[unreadable_pid]
            }
            expected[codex_home, open_worker.current_session] = accounts.ObservedSessionModel("gpt-6.2-sol", "low")
            fixture_names = {member.current_session: member.name for member in membership.rows}
            self.assertEqual(set(observed.models), set(expected),
                             [fixture_names[identity] for _, identity in set(expected) - set(observed.models)])
            self.assertEqual(observed.models, expected)
            self.assertEqual({(address[0], identity) for address, members in observed.counts.items()
                              for identity in members}, set(expected))
            self.assertNotIn((codex_home, "units"), observed.counts)
            self.assertNotIn((second_codex_home, "showrunners"), observed.counts)
            self.assertNotIn((claude_home, "producers"), observed.counts)
            self.assertNotIn((codex_home, "producers"), observed.counts)
            self.assertIn(codex_roles[1].current_session, observed.counts[codex_home, "workers"])
            self.assertEqual(set(observed.counts[claude_home, "test_worker"]), {claude_roles[4].current_session})
            self.assertEqual(set(observed.counts[claude_home, "test_producer"]), {claude_roles[2].current_session})
            self.assertEqual(set(observed.counts[codex_home, "test_producer"]), {codex_roles[0].current_session})
            self.assertEqual(set(observed.counts[second_codex_home, "test_showrunner"]), {codex_roles[-1].current_session})
            if unreadable:
                continue
            closed_identity = closed_worker.current_session
            expected_counts = {key: {identity: state for identity, state in value.items() if identity != closed_identity}
                               for key, value in observed.counts.items()}
            self.assertEqual(after.counts, {key: counts for key, counts in expected_counts.items() if counts})
            self.assertEqual(after.models, {key: model for key, model in observed.models.items()
                                             if key[1] != closed_identity})
            self.assertEqual(after.model_session_names, {key: name for key, name in observed.model_session_names.items()
                                                         if key[1] != closed_identity})

            initial_rows = (replace(row("claude1", (), (), None, None, None), folder=str(claude_home)),
                            replace(row("codex1", (), (), None, None, None), folder=str(codex_home), tool="codex"),
                            replace(row("codex2", (), (), None, None, None), folder=str(second_codex_home), tool="codex"))
            project = cast(Callable[..., tuple[tuple[accounts.StatusRow, ...], tuple[str, ...]]],
                           getattr(accounts, "_count_role_sessions"))
            before_rows, _ = project(initial_rows, observed)
            after_rows, _ = project(initial_rows, after)
            before = accounts.StatusReading(before_rows, (), (), ZONE, NOW)
            completed = accounts.StatusReading(after_rows, (), (), ZONE, NOW)
            self.assertEqual(int(text(accounts.status_board(before)["rows"][-1]["cells"]["total"])),
                             int(text(accounts.status_board(completed)["rows"][-1]["cells"]["total"])) + 1)
            before_models = accounts.models_board(before, {})
            after_models = accounts.models_board(completed, {})
            self.assertEqual(int(text(before_models.rows[-1]["cells"]["total"])),
                             int(text(after_models.rows[-1]["cells"]["total"])) + 1)

    def test_directors_use_the_live_codex_thread_before_the_group_account(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        codex, claude = root / ".codex2", root / ".claude1"
        codex.mkdir()
        _ = (codex / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2-Sol"}]}))
        groups = accounts.GroupAccounts(units="claude1", showrunners="claude1", producers="claude1")
        read = cast(Callable[..., accounts.LocalRoleSessions], getattr(accounts, "_read_local_role_sessions"))
        encode = cast(Callable[[accounts.LocalRoleSessions], dict[str, object]], getattr(accounts, "_encode_page_sessions"))
        decode = cast(Callable[[object], accounts.LocalRoleSessions], getattr(accounts, "_decode_page_sessions"))
        project = cast(Callable[..., tuple[tuple[accounts.StatusRow, ...], tuple[str, ...]]],
                       getattr(accounts, "_count_role_sessions"))
        cases: tuple[tuple[staff.Kind, str, Literal["busy", "idle", "starting"], str], ...] = (
            ("producer", "producers", "busy", "busy"), ("unit", "units", "idle", "idle"),
            ("showrunner", "showrunners", "starting", "busy"))
        members = tuple(staff.StaffRow(staff.StaffId(str(uuid4())), kind, "fixture-" + kind, staff.STAFF_ROOT,
                                       current_session=staff.StaffId(str(uuid4()))) for kind, _, _, _ in cases)
        stopped = replace(members[0], name="stopped", id=staff.StaffId(str(uuid4())),
                          current_session=staff.StaffId(str(uuid4())))
        left = replace(stopped, name="left", id=staff.StaffId(str(uuid4())), current_session=staff.StaffId(str(uuid4())),
                       exited=staff.Exited("2000-01-01T00:00:00+00:00", "operator", "fixture"))
        denied = replace(members[1], name="denied", id=staff.StaffId(str(uuid4())), current_session=staff.StaffId(str(uuid4())))
        processes = accounts.CodexRoleProcesses()
        for pid, (member, (_, _, activity, _)) in enumerate(zip(members, cases, strict=True), 101):
            processes[member.current_session] = accounts.CodexRoleProcess(pid, activity)
        processes.duplicates.add(members[1].current_session)
        processes.unproved_launch_ids.add(members[1].current_session)
        processes[denied.current_session] = accounts.CodexRoleProcess(104, "idle")
        footers: dict[str, tuple[bool, tuple[str, ...]]] = {
            member.current_session: (True, ("  GPT-6.2-Sol high | fixture/worktree",)) for member in members}

        def home(pid: int) -> account.ProcessCodexHome | account.ProcessEnvironmentUnread:
            return account.ProcessEnvironmentUnread("denied") if pid == 104 else account.ProcessCodexHome(codex)

        profiles: tuple[tuple[Literal["claude", "codex"], bool], ...] = (
            ("claude", False), ("codex", False), ("claude", True))
        for family, unreadable in profiles:
            closed = claude if family == "claude" else root / ".codex1"
            closed_members = tuple(replace(member, home=staff.SessionHome(closed)) for member in (stopped, left))
            with (self.subTest(family=family, unreadable=unreadable), scratch_account_home(root, {}),
                  patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((*members, *closed_members, denied))),
                  patch.object(sessions, "read_registry", return_value=session_records.RegistryRead(
                      (), (root / "denied",) if unreadable else ())),
                  patch.object(sessions, "running_sessions", return_value=[]),
                  patch.object(pane_launch, "record_directory", return_value=root / "launches"),
                  patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK),
                  patch.object(accounts, "producer_settings", return_value=models_registry.LaunchSettings(
                      family, "other-model", "low", "")),
                  patch.object(accounts, "_local_codex_processes", return_value=processes) as scan,
                  patch.object(account, "process_codex_home", side_effect=home), shown_footers(footers)):
                _ = read(groups, include_activity=False)
                scan.assert_not_called()
                observed = read(groups, include_models=True, include_workers=False)
                scan.assert_called_once_with()
                saved = decode(cast(object, json.loads(json.dumps(encode(observed)))))
                expected = {(codex, role): {member.current_session: state}
                            for member, (_, role, _, state) in zip(members, cases, strict=True)}
                if not unreadable:
                    expected[closed, "producers"] = {
                        stopped.current_session: "exited", left.current_session: "exited"}
                self.assertEqual(saved.counts, expected)
                status = "unknown" if unreadable else "exited"
                self.assertEqual(observed.session_lines, () if family == "codex" else
                                 tuple(f"session {member.current_session} ({member.name}): claude1; {status}"
                                       for member in (stopped, left)))
                models: dict[tuple[Path, str], accounts.CountedSessionModel] = {
                    (codex, member.current_session): accounts.ObservedSessionModel("gpt-6.2-sol", "high") for member in members}
                if not unreadable:
                    models[closed, left.current_session] = accounts.SavedSessionExit()
                    closed_rows, _ = project((replace(row(family + "1", ("producers",), (), None, None, None),
                                                      folder=str(closed), tool=family),), saved)
                    closed_board = accounts.models_board(accounts.StatusReading(closed_rows, (), (), ZONE, NOW), {})
                    self.assertEqual([(line["model_name"], text(line["cells"]["producers"]), line["session_names"]["producers"])
                                      for line in closed_board.rows],
                                     [("exited", "1", ("left",)), ("unknown", "1", ("stopped",)), ("total", "2", ("left", "stopped"))])
                self.assertEqual(saved.models, models)
                initial = replace(row("codex2", ("spare",), (), None, None, None), folder=str(codex), tool="codex")
                rows, _ = project((initial,), saved)
                reading = accounts.StatusReading(rows, (), (), ZONE, NOW, claude_registry_unreadable=unreadable)
                document = cast(accounts.StatusDocument, json.loads(accounts.render_status_json(reading)))
                result, = document["accounts"]
                model = accounts.models_board(reading, {}).rows[0]
                for member, (_, role, _, state) in zip(members, cases, strict=True):
                    self.assertEqual(result["role_counts"][result["roles"].index(role)],
                                     {"busy": int(state == "busy"), "idle": int(state == "idle"),
                                      "paused": 0, "exited": 0, "total": 1})
                    self.assertEqual(model["session_names"][role], (member.name,))
                    self.assertEqual(text(model["cells"][role]), "1")

    def test_an_effort_change_with_no_new_turn_shows_the_new_effort(self) -> None:
        footers = {"fixture": (False, ("  fixture | Opus 5.5 high | 1,000 | weekly 80% left",))}
        with shown_footers(footers):
            self.assertEqual(accounts.SessionModelReader().claude("fixture"),
                             accounts.ObservedSessionModel("claude-opus-5-5", "high"))
            footers["fixture"] = (False, ("  fixture | Opus 5.5 max | 1,000 | weekly 80% left",))
            self.assertEqual(accounts.SessionModelReader().claude("fixture"),
                             accounts.ObservedSessionModel("claude-opus-5-5", "max"))
            footers["fixture"] = (False, ("  fixture | Fable 5.2 max | 1,000 | weekly 80% left",))
            self.assertEqual(accounts.SessionModelReader().claude("fixture"),
                             accounts.ObservedSessionModel("claude-fable-5-2", "max"))

    def test_a_session_with_no_readable_footer_is_unknown(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = (home / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6.2-sol", "display_name": "GPT"}, {"slug": "gpt-6.2-astra", "display_name": "GPT"}]}))
        unknown = accounts.SessionModelUnknown()
        footers: dict[str, tuple[bool, tuple[str, ...]]] = {
            "no-footer": (False, ()),
            "no-effort": (False, ("  fixture | Opus 5.5 | 1,000",)),
            "codex-no-footer": (True, ()),
            "codex-two-models": (True, ("  GPT high | fixture/worktree",)),
            "codex-two-settings": (True, ("  gpt-6.2-sol high | gpt-6.2-sol low",)),
        }
        with shown_footers(footers):
            reader = accounts.SessionModelReader()
            self.assertEqual(reader.claude("no-pane"), unknown)
            self.assertEqual(reader.claude("no-footer"), unknown)
            self.assertEqual(reader.claude("no-effort"), unknown)
            self.assertEqual(reader.codex(home, "no-pane"), unknown)
            self.assertEqual(reader.codex(home, "codex-no-footer"), unknown)
            self.assertEqual(reader.codex(home, "codex-two-models"), unknown)
            self.assertEqual(reader.codex(home, "codex-two-settings"), unknown)
        with (shown_footers({"fixture": (False, ("  fixture | Opus 5.5 high",))}),
              patch.object(herdr.Herdr, "footer", side_effect=herdr_types.HerdrFailure("no answer"))):
            self.assertEqual(accounts.SessionModelReader().claude("fixture"), unknown)
        with patch.object(pane_reader.HerdrReader, "panes", side_effect=herdr_types.HerdrFailure("no answer")):
            self.assertEqual(accounts.SessionModelReader().claude("fixture"), unknown)

    def test_model_board_does_not_use_a_host_override_as_a_model_color(self) -> None:
        model = accounts.ObservedSessionModel("gpt-6.2-sol.natedev", "high")
        entry = replace(row("codex1", ("workers",), (counts(1, 0, 0, 0),), 60, None, None),
                        models_by_role={"workers": Counter({model: 1})})
        reading = accounts.StatusReading((entry,), (), (), ZONE, NOW)
        table = accounts.models_board(reading, {f"model.{model.model}": "#123456"})
        self.assertEqual(table.rows[0]["cells"]["model"], [{"text": model.model, "tone": "default", "kind": "bold"}])

    def test_model_board_uses_a_host_color_without_a_base_setting(self) -> None:
        config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        model = accounts.ObservedSessionModel("gpt-6.2-sol", "high")
        key = f"model.{model.model}"
        colors = config / "statusline.conf"
        _ = colors.write_text(f"{key}.fixture=#123456\n{key}.peer=#abcdef\n")
        _ = (config / "machines.conf").write_text("aliases=fixture peer\n")
        entry = replace(row("codex1", ("workers",), (counts(1, 0, 0, 0),), 60, None, None),
                        models_by_role={"workers": Counter({model: 1})})
        reading = accounts.StatusReading((entry,), (), (), ZONE, NOW)
        with (patch.dict(os.environ, {"CONF_DIR": str(config)}),
              patch("socket.gethostname", return_value="fixture.example.invalid")):
            _, value = conf.effective_line(colors, key)
            table = accounts.models_board(reading, account_colors.role_colors())
        self.assertEqual(value, "#123456")
        self.assertEqual(table.rows[0]["cells"]["model"], [
            {"text": model.model, "tone": "default", "kind": "bold", "color": value, "color_key": key},
        ])

    def test_model_rows_share_the_local_account_total(self) -> None:
        local_model = accounts.ObservedSessionModel("claude-opus-5-5", "high")
        reading = accounts.StatusReading((replace(
            row("claude1", ("units",), (counts(1, 1, 0, 0),), 60, None, None),
            models_by_role={"units": Counter({local_model: 1})}),), (), (), ZONE, NOW)
        table = accounts.models_board(reading, {"model.claude-opus-5-5": "#e08a5c"})
        self.assertEqual([[text(line["cells"][key]) for key in
                           ("model", "effort", *accounts.MODEL_COUNT_COLUMNS)] for line in table.rows],
                         [["claude-opus-5-5", "high", "0", "0", "1", "0", "1"],
                          ["unknown", "-", "0", "0", "1", "0", "1"],
                          ["total", "", "0", "0", "2", "0", "2"]])
        self.assertEqual(text(table.rows[-1]["cells"]["total"]),
                         text(accounts.status_board(reading)["rows"][-1]["cells"]["total"]))

    def test_model_sorts_keep_the_rows_without_a_model_last(self) -> None:
        opus, codex = accounts.ObservedSessionModel("claude-opus-5-5", "high"), accounts.ObservedSessionModel("gpt-6.2-sol", "low")
        entry = replace(row("claude1", ("units",), (counts(2, 1, 0, 1),), 60, None, None),
                        models_by_role={"units": Counter({codex: 1, accounts.SavedSessionExit(): 1, opus: 1})})
        table = accounts.models_board(accounts.StatusReading((entry,), (), (), ZONE, NOW), {})
        self.assertEqual([line["model_name"] for line in table.rows],
                         [opus.model, codex.model, "exited", "unknown", "total"])
        for key, models in (("model", [0, 1]), ("model-reverse", [1, 0]), ("effort", [1, 0]), ("effort-reverse", [0, 1])):
            order = [placement["index"] for placement in table.orders[key]]
            self.assertEqual(order[:2], models, key)
            self.assertEqual(set(order[2:]), {2, 3}, key)

    def test_local_job_counts_models_and_names(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = root / ".claude1"
        local = accounts.ObservedSessionModel("claude-opus-5-5", "high")
        observed = accounts.LocalRoleSessions({(folder, "designer"): {"local": "busy"}}, {}, (), (), (), False,
            frozenset(), {(folder, "local"): local}, {(folder, "local"): "local designer"})
        count = cast(Callable[..., tuple[tuple[accounts.StatusRow, ...], tuple[str, ...]]],
                     getattr(accounts, "_count_role_sessions"))
        local_row = replace(row("claude1", (), (), 60, None, None), folder=str(folder))
        spare = replace(row("claude2", ("spare",), (accounts.NoRoleCount(),), 60, None, None),
                        folder=str(root / ".claude2"))
        with patch.object(accounts, "_session_counts_machine", return_value="natedev"):
            counted, _ = count((local_row, spare), observed)
        self.assertEqual(counted[0].role_counts, (counts(1, 0, 0, 0),))
        self.assertEqual(set(counted[0].role_counts_by_machine), {"natedev"})
        self.assertEqual(counted[1].role_counts, (accounts.NoRoleCount(),))
        self.assertEqual(counted[1].role_counts_by_machine, {"natedev": {}})
        reading = accounts.StatusReading(counted, (), (), ZONE, NOW)
        model, total = accounts.models_board(reading, {}).rows
        self.assertEqual(text(model["cells"]["model"]), local.model)
        self.assertEqual(total["session_names"], {"designer": ("local designer",), "total": ("local designer",)})
        self.assertEqual(text(accounts.status_board(reading)["rows"][-1]["cells"]["total"]), "1")


if __name__ == "__main__":
    _ = unittest.main()
