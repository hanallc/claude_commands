"""The console Accounts page draws the accounts board table."""
from __future__ import annotations
from scripts.accounts import account_colors
from scripts.lint.memory_test_support import write_config_fixture

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import fcntl
import html
from http.client import HTTPConnection
import io
from importlib import import_module
from io import StringIO
import json
import os
import re
import runpy
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from types import SimpleNamespace
from typing import cast, override
from unittest.mock import ANY, Mock, PropertyMock, call, patch
from urllib.parse import urlencode
from uuid import uuid4
from zoneinfo import ZoneInfo

from scripts.review_links.accounts_move_test_support import ProgramMove, program_move
from scripts.review_links.browser_test_support import assert_status_states, firefox_probe_results, newer_script_reload_results
from scripts.accounts import accounts, login_sittings, moves, next_moves, role_activity, role_map, session_state
from scripts.accounts.home_test_support import scratch_account_home
from scripts.agents import code_mode, remote, shutdown_record, stop_resume
from scripts.agents.test_support import write_machine_config
from scripts.astra import astra_work
from scripts.herdr import pane_reader, herdr, pane_launch, worker_panes
from scripts.hooks import prompt_steps
from scripts.lib import atomic_file, conf, conf_reads, live_settings, machines, main_publish, models_registry, ssh_command, tune, waiting_rows
from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import use_default_code_mode
from scripts.message import session_records, sessions
from scripts.production import document_job, staff, worker_admission
from scripts.review_links import (
    accounts_page, accounts_ready, console_theme, console_tune, new_item_dialog, page_frame, review_page, save_receipts, send_hold, serve,
    studio_cache,
)
from scripts.review_links.server_test_support import JoiningHTTPServer, started_review_server
from scripts.review_links.setting_controls_test_support import (
    assert_shared_switches, copy_console_config_fixture, write_accounts_console_config,
)
from scripts.whoami import account, agent_accounts, github_unlock, note_file, quota_alert, quota_state, run_out, usage_store
from scripts.whoami.account_test_support import create_claude_account, stored_room
from scripts.whoami.credit_accounts_test_support import CLAUDE_CREDIT_CASES, hold_credit_accounts

AT = datetime(2026, 11, 15, 15, tzinfo=timezone.utc)
ACCOUNT_SETTINGS = "move.next_percent=0\nusage_stale_minutes=10\ncodex_credit_accounts=codex2\nclaude_credit_accounts=all\n"
PAGE_STATUS_SETTINGS = (
    "status.round_trip_limit_seconds=1\nstatus.render_limit_seconds=1\n"
    + "status.reading_delay_seconds=1\nstatus.accounts.age_limit_seconds=45\n"
)
LOGIN_CARD_SETTINGS = (
    "login_sitting_machine=natedev\nlogin_sitting_first=2026-11-15T07:00:00-08:00\n"
    "# whole: 1..\nlogin_sitting_interval_days=5\n"
    "# whole: 1..\nlogin_safety_margin_days=3\n"
    "# whole: 1..\nlogin_card.error_days=2\n"
    "# whole: 1..\nlogin_card.warning_days=6\n"
)


DOCUMENT_JOB_PROFILES = (
    ("roles.{role}", "[roles]\ndesigner=codex:astra:{effort}\ndesign_reviewer=codex:astra:xhigh\n"),
)


def status_row(label: str) -> accounts.StatusRow:
    return accounts.StatusRow(
        label=label, tool="claude", folder=f"~/.{label}", login="fixture@example.invalid",
        roles=("units",), role_counts=(accounts.RoleSessionCounts(1, 0, 0, 0),), weekly_left_percent=60,
        resets_at=AT + timedelta(days=1), credits=0, on_credits="no", use_credits=False, read_at=AT,
        read_outcome=agent_accounts.UsageReadOutcome.OK, attempted_at=AT, running_since=AT - timedelta(days=2))


def move_progress_fixture() -> moves.MoveProgress:
    minute = timedelta(minutes=1)
    return moves.MoveProgress(
        "d" * 32, "units", "claude1", "", moves.HandMoveSession("brain"), AT,
        tuple(moves.MoveMemberProgress(moves.MoveMember(key, name), state) for key, name, state in (
            ("member-1", "lfo", moves.MemberMoved(AT + minute, minute, "start", "claude1")),
            ("member-2", "praxis", moves.MemberMoveFailed(AT + minute, minute, "Fixture start failed.",
                                                        "claude1", stopped=True)),
            ("member-3", "fastest", moves.MemberMoving(AT + minute, "claude1")),
            ("member-4", "report", moves.MoveQueued()),
        )),
    )


def first_moves(*entries: next_moves.NextMove) -> accounts.FirstNextMoveEntries:
    return accounts.FirstNextMoveEntries({entry.group: entry for entry in entries})


def claude_move(group: accounts.ClaudeGroup, label: str) -> next_moves.ClaudeGroupMove:
    return next_moves.ClaudeGroupMove(f"{group}-fixture", group, 1, 0, label, AT)


def sort_reading() -> accounts.StatusReading:
    """Include shared accounts, tied values, zero values, and missing values."""
    return accounts.StatusReading((
        replace(status_row("claude2"), roles=("producers", "showrunners"), weekly_left_percent=10,
                role_counts=(accounts.RoleSessionCounts(2, 2, 0, 1), accounts.RoleSessionCounts(2, 2, 1, 10)),
                resets_at=AT + timedelta(days=9), selected_roles=("showrunners",),
                claude_credits=agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED,
                                                               balance_usd=1200.2, spent_usd=40.0)),
        replace(status_row("claude1"), roles=("workers", "units"), weekly_left_percent=10,
                role_counts=(accounts.RoleSessionCounts(1, 10, 0, 5), accounts.RoleSessionCounts(2, 1, 12, 0)),
                resets_at=AT + timedelta(days=9, hours=1), selected_roles=("units",),
                claude_credits=agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED,
                                                               spent_usd=1200.1)),
        replace(status_row("claude3"), roles=(), role_counts=(), weekly_left_percent=accounts.StatusUnavailable("fixture"),
                resets_at=accounts.StatusUnavailable(), credits=accounts.StatusUnavailable()),
        replace(status_row("codex1"), tool="codex", roles=("producers",), weekly_left_percent=0,
                role_counts=(accounts.RoleSessionCounts(0, 1, 0, 0),)),
        replace(status_row("codex2"), tool="codex", roles=("spare",), role_counts=(accounts.NoRoleCount(),),
                weekly_left_percent=accounts.StatusUnavailable("fixture"), resets_at=AT + timedelta(days=2),
                credits="unlimited", use_credits=True)), (), (), timezone.utc, AT,
        first_next_moves=first_moves(claude_move("units", "claude3"), claude_move("showrunners", "claude1")))


def rendered_sort_orders(markup: str, table: str) -> dict[str, list[int]]:
    encoded = re.search(rf'data-sort-table="{re.escape(table)}" [^>]*data-sort-orders="([^"]+)"', markup)
    assert encoded is not None
    orders = cast(dict[str, list[int | accounts.AccountRowPlacement]], json.loads(html.unescape(encoded[1])))
    return {key: [place if isinstance(place, int) else place["index"] for place in places]
            for key, places in orders.items()}


def use_fixture_history(case: unittest.TestCase, scratch: Path) -> None:
    """Keep the run-out, busy-line and no-worker mode reads in the scratch folder."""
    _ = case.enterContext(patch.object(run_out, "READINGS_LOG", scratch / "readings.jsonl"))
    _ = case.enterContext(patch.object(role_activity, "history_path", return_value=scratch / "role_activity.jsonl"))
    _ = cast(object, case.enterContext(patch.dict(os.environ, {
        "HOME": str(scratch / "home"), "XDG_STATE_HOME": str(scratch / "state"),
    })))


# The fixed slot after each role total, with the warning icon when sessions are not running.
NOT_RUNNING_SLOT = re.compile(
    r'<span class="not-running-slot">(?:<span class="not-running".*?</svg>\s*</span><span id="[^"]+" hidden>[^<]*</span>)?</span>',
    re.S)


class ProducerRoleColorTests(unittest.TestCase):
    def test_the_producer_role_uses_its_color_and_account_names_keep_account_colors(self) -> None:
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory()))
        use_fixture_history(self, configuration)
        _ = write_config_fixture(configuration / "accounts.conf", ACCOUNT_SETTINGS)
        _ = write_config_fixture(configuration / "statusline.conf", "role.producer=pink\n")
        _ = write_config_fixture(configuration / "review_links.conf", f"{accounts_page.FABLE_DIM_LEFT_KEY}=0\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(configuration)})))
        reading = accounts.StatusReading((replace(status_row("plain-account"), roles=("producers",)),), (), (),
                                         timezone.utc, AT)
        body = accounts_page.board(reading)
        self.assertIn('data-color-text="role.producer"', body)
        self.assertIn('>producers</span>', body)
        self.assertNotRegex(body, r'data-color-text="role\.[^"]+"[^>]*>plain-account</span>')


class MovesBoardTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        use_fixture_history(self, scratch)
        _ = write_config_fixture(scratch / "review_links.conf", f"{accounts_page.MOVES_SHOWN_AFTER_END_KEY}=10\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(scratch)})))

    def test_group_move_shows_the_stop_and_move_back_actions(self) -> None:
        original = replace(move_progress_fixture(), target="claude5", selection_id="a" * 32, stop_allowed=True)
        end = AT + timedelta(minutes=2)
        shown_after_end = timedelta(minutes=10)
        running = accounts_page.moves_board((original,), end, timezone.utc, shown_after_end=shown_after_end)
        dialog = accounts_page.moves_dialog((original,), timezone.utc)
        self.assertIn('data-stop-move="units">Stop move</button>', running)
        self.assertIn(f'data-show-move-progress="{original.batch_id}">Show</button>', dialog)
        for view in (running, dialog):
            self.assertNotIn("data-move-back", view)

        for selection_id in ("", original.selection_id):
            with self.subTest(selection_id=selection_id):
                individual = replace(original, selection_id=selection_id, stop_allowed=False)
                self.assertNotIn("data-stop-move", accounts_page.moves_dialog((individual,), timezone.utc))
                self.assertNotIn("data-stop-move", accounts_page.moves_board(
                    (individual,), end, timezone.utc, shown_after_end=shown_after_end))

        moved = moves.MemberMoved(end, end - AT, "start", "claude5")
        skipped = moves.MemberMoveFailed(end, end - AT, "Stopped by nate", "claude5",
                                         failure_kind=moves.MoveFailureKind.USER_STOP)
        finished = replace(original,
                           members=tuple(replace(row, state=moved if index < 2 else skipped)
                                         for index, row in enumerate(original.members)),
                           stopped=moves.StoppedGroupMove("claude6", end, restored=True, restored_account="claude6"))
        stopped = accounts_page.moves_board((finished,), end, timezone.utc, shown_after_end=shown_after_end)
        dialog = accounts_page.moves_dialog((finished,), timezone.utc)
        for view in (stopped, dialog):
            self.assertNotIn("data-stop-move", view)
            self.assertIn(f'data-move-back="{original.batch_id}">Move the 2 back to claude6</button>', view)
            visible = html.unescape(re.sub(r"<[^>]*>", "", view))
            self.assertIn(f"Stopped by nate · Ended {end:%a %H:%M} UTC", visible)
            self.assertIn("2 running", visible)
            self.assertIn("2 not moved", visible)
            self.assertIn("The 2 units that did not move stay on claude6. New units start on claude6 again.", visible)
            self.assertIn("The 2 units that moved are on claude5.", visible)
            for name in ("fastest", "report"):
                self.assertIn(f'<td class="left">{name}</td><td class="left"><strong>Not moved.</strong> Runs on claude6.</td>', view)

        mixed = replace(finished, members=(*finished.members[:-1], replace(finished.members[-1], source_account="claude4")))
        for view in (accounts_page.moves_board((mixed,), end, timezone.utc, shown_after_end=shown_after_end),
                     accounts_page.moves_dialog((mixed,), timezone.utc)):
            visible = html.unescape(re.sub(r"<[^>]*>", " ", view))
            for name, account in (("fastest", "claude6"), ("report", "claude4")):
                self.assertIn(f'<td class="left">{name}</td><td class="left"><strong>Not moved.</strong> Runs on {account}.</td>', view)
            self.assertIn("One of the units that did not move stays on claude6.", visible)
            self.assertIn("One of the units that did not move stays on claude4.", visible)
            self.assertNotIn("The 2 units that did not move stay on claude6.", visible)
            self.assertIn("New units start on claude6 again.", visible)

        older = replace(finished, batch_id="b" * 32, selection_id="b" * 32, stopped=moves.StoppedGroupMove("claude4", end, restored=False))
        card = accounts_page.moves_board((finished, older), end, timezone.utc,
                                         shown_after_end=shown_after_end)
        self.assertIn(older.batch_id, card)
        dialog = accounts_page.moves_dialog((finished, older), timezone.utc)
        self.assertIn(f'data-move-back="{finished.batch_id}">Move the 2 back to claude6</button>', dialog)
        self.assertIn(f'data-move-back="{older.batch_id}">Move the 2 back to claude4</button>', dialog)

        producers = replace(finished, group="producers", stopped=moves.StoppedGroupMove(
            "claude6", end, restored=True, restored_account="claude4"))
        for view in (accounts_page.moves_board((producers,), end, timezone.utc, shown_after_end=shown_after_end),
                     accounts_page.moves_dialog((producers,), timezone.utc)):
            visible = html.unescape(re.sub(r"<[^>]*>", "", view))
            self.assertIn("The 2 producers that did not move stay on claude6. New producers start on claude4 again.", visible)
            self.assertIn("Move the 2 back to claude6", visible)

    def test_a_stopped_move_keeps_other_failure_causes(self) -> None:
        move = move_progress_fixture()
        held = moves.MemberMoveFailed(AT, timedelta(), moves.ROW_HELD_REASON, "claude1",
                                      failure_kind=moves.MoveFailureKind.ROW_HELD)
        stopped = replace(held, stopped=True, reason=moves.USER_STOP_REASON, failure_kind=moves.MoveFailureKind.USER_STOP)
        move = replace(move, stopped=moves.StoppedGroupMove("claude6", AT, restored=False),
                       members=(move.members[0], replace(move.members[1], state=held), replace(move.members[2], state=stopped)))
        board = accounts_page.moves_board((move,), AT, timezone.utc)
        self.assertIn("Not moved.</strong> Another task held its row.", board)
        self.assertNotIn("Runs on claude6.", board)
        self.assertIn("Did not start.</strong> Stopped by nate.", board)
        self.assertIn("1 needs recovery.", board)
        self.assertIn("The 1 unit that moved is on claude1.", board)
        self.assertIn("Move it back to claude6", board)

    def test_the_last_pending_resume_message_waits_for_the_writer_to_end(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=scratch / "moves.jsonl"))
        move = move_progress_fixture()
        pending = replace(move.members[0], resume_message=moves.MoveResumeMessage.PENDING)
        move = replace(move, members=(pending,))
        moves.write_move_progress(moves.TrackedMove(move, moves.ClaimOwner(21, "start"), AT))
        with patch.object(moves, "_claim_owner_is_live", return_value=True):
            live = accounts_page.moves_board(moves.read_move_progress(), AT, timezone.utc)
        self.assertIn('data-move-stage="running">1</b>', live)
        self.assertNotIn("mv-attention", live)
        with patch.object(moves, "_claim_owner_is_live", return_value=False):
            dead = accounts_page.moves_board(moves.read_move_progress(), AT, timezone.utc)
        self.assertIn("Moved and running on claude1.</strong> Resume message delivery is unknown.", dead)

    def test_interrupted_moves_show_unfinished_units_as_failures(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=scratch / "moves.jsonl"))
        move = move_progress_fixture()
        moves.write_move_progress(moves.TrackedMove(move, moves.ClaimOwner(21, "start"), AT))
        with patch.object(moves, "_claim_owner_is_live", return_value=False):
            interrupted, = moves.read_move_progress()
        self.assertFalse(interrupted.active)
        self.assertEqual(interrupted.members[:2], move.members[:2])
        failures = [(row.state.reason, row.state.failure_kind) for row in interrupted.members[2:]
                    if isinstance(row.state, moves.MemberMoveFailed)]
        self.assertEqual(failures, [(moves.MOVE_ENDED_REASON, moves.MoveFailureKind.MOVE_ENDED)] * 2)

    def test_one_producer_and_two_producers_use_the_group_name(self) -> None:
        move = move_progress_fixture()
        row = move.members[1]
        for count, words in ((1, "1 producer needs"), (2, "2 producers need")):
            rows = (row, replace(row, member=moves.MoveMember("other", "bob")))[:count]
            card = accounts_page.moves_board((replace(move, group="producers", members=rows),), AT, timezone.utc)
            self.assertIn(f"<summary>{words} attention</summary>", card)
            self.assertIn(f"<small>{words.rsplit(' ', 1)[0]} ·", card)
            self.assertIn('class="left">producer</th>', card)

    def test_selection_has_one_card_for_47_members_and_12_repeated_members(self) -> None:
        start = datetime.fromisoformat("2026-12-19T08:52:53+07:00")
        end = start + timedelta(seconds=269)
        selection = "b26c9f76e8ab5fdfbd62d854ddeb48f0"
        rows = tuple(moves.MoveMemberProgress(moves.MoveMember(str(i), f"unit-{i}"),
            moves.MemberMoved(start + timedelta(seconds=20 + i), timedelta(seconds=5), target="claude4"))
            for i in range(47))
        first = replace(move_progress_fixture(), batch_id=selection, selection_id=selection, started=start,
                        target="claude4", members=rows, ended_at=end)
        later = replace(first, batch_id="2f70d3f4679f4d279bf4dcb8a51edd25", started=start + timedelta(seconds=143),
                        ended_at=start + timedelta(seconds=207), members=tuple(replace(row, state=moves.MemberMoved(
                            start + timedelta(seconds=155), timedelta(seconds=10), target="claude4")) for row in rows[:12]))
        history = (later, first)
        card, = accounts_page.move_cards(history)
        self.assertEqual((card.started, card.ended_at, len(card.members)), (start, end, 47))
        self.assertFalse(card.active)
        board = accounts_page.moves_board(history, end, timezone.utc)
        self.assertEqual(board.count("data-move-batch="), 1)
        self.assertIn('aria-label="47 running"', board)
        self.assertIn("Started Sat 01:52 UTC", board)
        self.assertIn("Ended Sat 01:57 UTC", board)
        self.assertNotIn(" left</small>", board)
        self.assertEqual(accounts_page.moves_dialog(history, timezone.utc).count("data-move-row="), 1)
        self.assertEqual(len(accounts_page.move_cards((replace(later, selection_id=""), first))), 2)

    def test_selection_keeps_the_newest_member_result_and_the_live_batch(self) -> None:
        original = move_progress_fixture()
        moved, failed, starting, queued = original.members
        first = replace(original, selection_id="a" * 32, members=(
            replace(moved, resume_message=moves.MoveResumeMessage.DELIVERED), starting, queued))
        observed = replace(moved, state=moves.MemberAlreadyOnTarget(AT + timedelta(seconds=70), timedelta(), "claude1"))
        success = replace(starting, state=moves.MemberMoved(AT + timedelta(seconds=80), timedelta(seconds=10), target="claude1"))
        later = replace(first, batch_id="b" * 32, started=AT + timedelta(seconds=65), members=(observed, success),
                        ended_at=AT + timedelta(seconds=85))
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "accounts.conf", "move.start_default_seconds=100\n")
        now = AT + timedelta(seconds=90)
        board = accounts_page.moves_board((later, first), now, timezone.utc)
        self.assertIn('aria-label="1 waiting, 2 running"', board)
        self.assertIn("about 10 s left", board)
        self.assertIn("Taking longer than expected", accounts_page.moves_board((later, first), now + timedelta(seconds=10), timezone.utc))
        self.assertNotIn(moved.member.name, board)
        merged, = accounts_page.move_cards((later, first))
        receipt = next(row.resume_message for row in merged.members if row.member == moved.member)
        self.assertIs(receipt, moves.MoveResumeMessage.DELIVERED)
        hidden = replace(first, members=(starting,))
        card, = accounts_page.move_cards((later, hidden))
        self.assertTrue(card.active)
        self.assertIsNone(card.ended_at)
        self.assertIn("data-move-active", accounts_page.moves_board((later, hidden), now, timezone.utc))
        failure = replace(failed, member=starting.member, state=moves.MemberMoveFailed(
            now, timedelta(seconds=10), "Failed", "claude1", stopped=True))
        ended = replace(first, members=(failure,), ended_at=now)
        board = accounts_page.moves_board((later, ended), now, timezone.utc, {(first.batch_id, starting.member.reference)})
        self.assertIn(f'data-retry-move="{first.batch_id}"', board)
        self.assertIn("Did not start.", board)

    def test_units_countdown_uses_the_unfinished_share_and_elapsed_time(self) -> None:
        start = datetime.fromisoformat("2026-12-19T08:52:55+07:00")
        move = replace(move_progress_fixture(), started=start, target="claude4")
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "accounts.conf", "move.start_default_seconds=235\n")
        duration = timedelta(seconds=393.14768)
        past = replace(move, batch_id="a" * 32, started=start - duration, members=(
            replace(move.members[0], state=moves.MemberMoved(start, duration, target="claude1")),))
        for seconds, queued, starting, expected in ((17, 40, 3, "3 min 35 s"), (33, 34, 3, "3 min 5 s"),
                                                   (133, 13, 0, "65 s"), (230, 0, 1, "5 s"),
                                                   (245, 0, 0, "")):
            now = start + timedelta(seconds=seconds)
            running = moves.MemberMoved(now, timedelta(seconds=5), target="claude4")
            states = ([moves.MoveQueued()] * queued + [moves.MemberMoving(now, "claude4", stopped=True)] * starting
                      + [running] * (47 - queued - starting))
            rows = tuple(moves.MoveMemberProgress(moves.MoveMember(str(i), f"unit-{i}"), state)
                         for i, state in enumerate(states))
            card = accounts_page.moves_board((replace(move, members=rows), past), now, timezone.utc)
            if expected:
                self.assertIn(f"about {expected} left", card)
                if seconds == 17:
                    later = accounts_page.moves_board((replace(move, members=rows), past), now + timedelta(seconds=5), timezone.utc)
                    self.assertIn("about 3 min 33 s left", later)
            else:
                self.assertIn("Ended", card)
                self.assertNotIn(" left</small>", card)

    def test_move_time_left_uses_the_last_parallel_start_and_successful_durations(self) -> None:
        move = move_progress_fixture()
        row = move.members[0]
        late = AT + timedelta(seconds=12)
        now = AT + timedelta(seconds=45)
        active = replace(move, members=(replace(row, state=moves.MemberMoving(late, "claude1")),))
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "accounts.conf", "move.start_default_seconds=73\n")
        self.assertIn("about 40 s left", accounts_page.moves_board((active,), now, timezone.utc))
        success = replace(row, state=moves.MemberMoved(AT, timedelta(minutes=1), target="claude1"))
        past = replace(move, batch_id="b" * 32, started=AT - timedelta(minutes=1), members=(success,))
        self.assertIn("about 27 s left", accounts_page.moves_board((active, past), now, timezone.utc))
        waiting = replace(active, members=(replace(row, state=moves.MemberWaiting(AT, "job")),))
        starting = replace(move.members[1], state=moves.MemberMoving(late, "claude1", stopped=True))
        mixed = replace(waiting, members=(starting, *waiting.members))
        board = accounts_page.moves_board((mixed, past), now, timezone.utc)
        self.assertIn('aria-label="1 waiting, 1 starting"', board)
        self.assertIn("The start then takes about 60 s.", board)
        self.assertNotIn(" left</small>", board)

    def test_dec_20_group_estimate(self) -> None:
        start = datetime.fromisoformat("2026-12-20T05:57:32.154+07:00")
        move = replace(move_progress_fixture(), started=start, machine="natedev", cause="auto",
                       selection_id="d" * 32, initiator=moves.MoveInitiator.AUTOMATIC)
        end = start - timedelta(days=1)

        def batch(key: str, started: datetime, finished: datetime, gap: float, count: int) -> moves.MoveProgress:
            rows = tuple(moves.MoveMemberProgress(moves.MoveMember(str(i), str(i)), moves.MemberMoved(
                finished - timedelta(seconds=i * gap), timedelta(seconds=10), target="claude1")) for i in range(count))
            return replace(move, batch_id=key * 32, selection_id="a" * 32, started=started,
                           ended_at=finished, members=(*rows, replace(move.members[1], state=moves.MemberAlreadyOnTarget(
                               finished - timedelta(seconds=count * gap), timedelta(), "claude1"))))

        first = batch("a", end - timedelta(minutes=5), end - timedelta(seconds=50), 5.1134, 46)
        second = batch("b", end - timedelta(seconds=90), end, 3.0013, 11)
        other_end = start - timedelta(seconds=1)
        other = replace(batch("c", other_end - timedelta(seconds=90), other_end, 30, 2), selection_id="c" * 32)
        manual = replace(other, cause="by hand", initiator=moves.MoveInitiator.HAND,
                         started=other_end - timedelta(seconds=393),
                         members=(replace(move.members[0], state=moves.MemberMoved(other_end, timedelta(seconds=393))),))
        for clock, queued, starting, failed, expected in (
            ("05:58:30", 28, 7, 0, "3 min 44 s"), ("05:59:30", 6, 16, 0, "2 min 21 s"), ("06:00:15", 0, 1, 1, "7 s"),
        ):
            now = datetime.fromisoformat(f"2026-12-20T{clock}+07:00")
            moving = replace(move.members[2], state=moves.MemberMoving(now, "claude1", stopped=True))
            rows = ((move.members[3],) * queued + (moving,) * starting + (move.members[1],) * failed)
            active = replace(move, members=rows + (move.members[0],) * (47 - len(rows)))
            for excluded in (manual, replace(other, group="producers"), replace(other, machine="mac"),
                             replace(other, selection_id=move.selection_id), replace(other, retry_of=first.batch_id),
                             replace(other, writer_dead=True), replace(other, ended_at=now),
                             replace(other, scope=moves.MoveScope.MEMBER),
                             replace(other, stopped=moves.StoppedGroupMove("claude2", other_end, True))):
                with self.subTest(clock=clock, excluded=excluded.batch_id):
                    card = accounts_page.moves_board((active,), now, timezone.utc, saved=(excluded, first, second))
                    self.assertIn(f"about {expected} left", card)

    def test_parallel_group_estimate_includes_time_before_the_first_success(self) -> None:
        move = move_progress_fixture()
        started = AT - timedelta(minutes=5)
        members = tuple(moves.MoveMember(str(i), f"unit-{i}") for i in range(49))
        active = replace(move, members=tuple(moves.MoveMemberProgress(member, moves.MoveQueued()) for member in members))
        successes = tuple(moves.MoveMemberProgress(member, moves.MemberMoved(
            started + timedelta(seconds=100 + 50 * i / 48), timedelta(seconds=10), target="claude1"))
            for i, member in enumerate(members))
        later = replace(move.members[0], state=moves.MemberMoved(
            started + timedelta(seconds=200), timedelta(seconds=10), target="claude1", later=True))
        past = replace(move, batch_id="a" * 32, started=started, ended_at=started + timedelta(seconds=155),
                       members=successes)
        for sample in (successes, (successes[-1],), (successes[-1], later)):
            for age, expected in ((10, "2 min 20 s"), (40, "1 min 50 s")):
                with self.subTest(members=len(sample), age=age):
                    card = accounts_page.moves_board((active,), AT + timedelta(seconds=age), timezone.utc,
                                                     saved=(replace(past, members=sample),))
                    self.assertIn(f"about {expected} left", card)
                    self.assertNotIn("Taking longer than expected", card)

    def test_group_starts_do_not_reset_the_default_budget(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "accounts.conf", "move.start_default_seconds=73\n")
        move = move_progress_fixture()
        for elapsed, expected in ((0, "about 73 s left"), (30, "about 43 s left"), (73, "Taking longer than expected"),
                                  (80, "Taking longer than expected")):
            now = AT + timedelta(seconds=elapsed)
            row = replace(move.members[2], state=moves.MemberMoving(now, "claude1"))
            active = replace(move, members=(row, move.members[3]))
            self.assertIn(expected, accounts_page.moves_board((active,), now, timezone.utc))
        done = replace(move, members=move.members[:2], ended_at=AT)
        self.assertNotIn("Taking longer than expected", accounts_page.moves_board((done,), AT, timezone.utc))
        retry = replace(move.members[1], retry_batch="e" * 32, state=moves.MemberMoving(AT, "claude1"))
        joined = replace(move, started=AT - timedelta(hours=1), members=(move.members[0], retry))
        card = accounts_page.moves_board((joined,), AT + timedelta(seconds=5), timezone.utc)
        self.assertIn("about 68 s left", card)

    def test_dec_17_producer_estimate_each_second(self) -> None:
        move = replace(move_progress_fixture(), group="producers", machine="natedev")
        durations = (18.2, 37.2, 39.0, 41.0, 41.8, 42.6, 43.1, 46.7, 48.0, 76.7, 81.3)
        saved = tuple(replace(move, batch_id=f"{i:032x}", started=AT - timedelta(seconds=seconds),
                              ended_at=AT, members=(replace(move.members[0], state=moves.MemberMoved(
                                  AT, timedelta(seconds=seconds), target="claude1")),))
                      for i, seconds in enumerate(durations))
        long = replace(saved[0], members=(replace(move.members[0], state=moves.MemberMoved(
            AT, timedelta(seconds=243), target="claude1")),))
        active = replace(move, members=(replace(move.members[0], state=moves.MemberMoving(AT, "claude1")),))
        history = (active, *saved, replace(long, group="units"), replace(long, machine="mac"))
        for second in range(101):
            with self.subTest(second=second):
                card = accounts_page.moves_board(history, AT + timedelta(seconds=second), timezone.utc)
                if second <= 81:
                    self.assertIn(f"about {82 - second} s left", card)
                    self.assertNotIn("longer than usual", card)
                else:
                    self.assertNotIn(" s left", card)
                    self.assertIn(f"lfo takes {second - 81} s longer than usual.", card)
        self.assertIn("about 5 min left", accounts_page.moves_board((active, long), AT, timezone.utc))

    def test_a_retry_needs_its_own_writer_end_before_a_pending_warning(self) -> None:
        move = move_progress_fixture()
        at = AT + timedelta(minutes=2)
        old = replace(move, members=move.members[:2], ended_at=at)
        row = replace(old.members[1], state=moves.MemberMoved(at, timedelta(seconds=30), target="claude1"),
                      resume_message=moves.MoveResumeMessage.PENDING)
        retry = replace(old, batch_id="e" * 32, retry_of=old.batch_id, started=at, members=(row,),
                        ended_at=None, initiator=moves.MoveInitiator.CONSOLE)
        for attempt, warnings in ((retry, 0), (replace(retry, ended_at=at), 1), (replace(retry, writer_dead=True), 1),
                                  (replace(retry, members=(replace(row, resume_message=moves.MoveResumeMessage.SENT),)), 0)):
            history = accounts_page.join_move_retries((attempt, old))
            card = accounts_page.moves_board(history, at, timezone.utc)
            self.assertEqual(card.count("Resume message delivery is unknown."), warnings)
            self.assertIn('aria-label="2 running"', card)
        other = replace(retry, batch_id="f" * 32, started=at + timedelta(seconds=1), ended_at=at + timedelta(seconds=2),
                        members=(old.members[0],))
        joined, = accounts_page.join_move_retries((other, retry, old))
        self.assertIsNone(joined.ended_at)
        self.assertNotIn("mv-attention", accounts_page.moves_board((joined,), at, timezone.utc))

    def test_a_success_after_the_session_read_removes_the_old_failure(self) -> None:
        move = move_progress_fixture()
        identity = "c278a59b-8f28-4b73-9e28-32dbfca17648"
        failed = replace(move.members[1], member=moves.MoveMember(identity, "praxis"))
        old = replace(move, members=(move.members[0], failed))
        at = AT + timedelta(seconds=80)
        success = moves.MemberMoved(at, timedelta(seconds=10), target="claude1")
        stopped = moves.MemberAlreadyOnTarget(at, timedelta(), "claude1", kept_stopped=True)
        reading = replace(sort_reading(), checked_at=at - timedelta(seconds=1),
                          live_claude_accounts=frozenset({(identity, "claude2")}))
        for route in (moves.LocalMoveRoute(), machines.MachineAlias("mac")):
            for state, running, lines in ((success, 2, 0), (stopped, 1, 1)):
                retry = replace(old, batch_id="e" * 32, started=at, members=(replace(failed, state=state),))
                with (self.subTest(route=route, state=state),
                      patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
                      patch.object(shutdown_record, "active", return_value=False),
                      patch.object(moves, "recorded_move_routes", return_value={"": route})):
                    history, actions = accounts_page.checked_move_history((retry, old), reading)
                    board = accounts_page.moves_board(history[1:], at, timezone.utc, actions)
                    self.assertIn(f'aria-label="{running} running"', board)
                    self.assertEqual(board.count("praxis moved."), lines)
                    self.assertNotIn("mv-attention", board)
                    self.assertFalse(actions)

    def test_a_worker_that_stays_stopped_has_its_line_and_no_running_count(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=scratch / "moves.jsonl"))
        for running, stopped, head in ((3, 2, "5 workers"), (0, 1, "1 worker"), (1, 0, "1 worker")):
            with self.subTest(running=running, stopped=stopped):
                move = replace(move_progress_fixture(), group="workers", members=tuple(
                    moves.MoveMemberProgress(moves.MoveMember(str(index), f"writer-{index}"), moves.MemberMoved(
                        AT, timedelta(seconds=5), target="claude1", kept_stopped=index >= running), moves.MoveMemberKind.STAFF)
                    for index in range(running + stopped)))
                if running and stopped:
                    record = moves.TrackedMove(move, moves.own_claim_owner(), AT)
                    moves.finish_move_progress(record)
                    # A record from before this fact has no field for it, and reads as running.
                    self.assertEqual(moves.encode_move_progress(record).count('"kept_stopped"'), stopped)
                    move, = moves.read_move_progress()
                    self.assertEqual([row.state.kept_stopped for row in move.members if isinstance(row.state, moves.MemberMoved)],
                                     [False] * running + [True] * stopped)
                card = accounts_page.moves_board((move,), AT, timezone.utc)
                self.assertIn(f"{head} · ", card)
                self.assertEqual([f'aria-label="{running} running"' in card, 'style="width:100.000%"' in card, "mv-bar" in card],
                                 [running > 0] * 3)
                for page in (card, accounts_page.moves_dialog((move,), timezone.utc)):
                    self.assertEqual(re.findall(r">(writer-\d) moved\.<", page), [f"writer-{running + index}" for index in range(stopped)])
                    self.assertEqual(f'data-move-stage="running">{running}</b> running' in page, running > 0)
                    self.assertNotIn("kept stopped", page)

    def test_a_held_member_waits_for_a_named_job_then_moves(self) -> None:
        move = move_progress_fixture()
        row = replace(move.members[1], state=moves.MemberWaiting(AT, "the check of the session tabs", "claude1"))
        waiting = replace(move, members=(row,), initiator=moves.MoveInitiator.AUTOMATIC)
        card = accounts_page.moves_board((waiting,), AT, timezone.utc)
        self.assertIn("praxis waits for the check of the session tabs to end.", card)
        self.assertNotIn("failed", card)
        self.assertNotIn('class="error"', card)
        done = replace(row, state=move.members[0].state, waited_for="the check of the session tabs")
        card = accounts_page.moves_board((replace(waiting, members=(done,)),), AT, timezone.utc)
        self.assertIn("praxis moved.", card)
        self.assertNotIn("waits for", card)
        failed = replace(done, state=moves.MemberMoveFailed(AT, timedelta(), moves.ROW_HELD_REASON,
                                                            "claude1", failure_kind=moves.MoveFailureKind.ROW_HELD))
        card = accounts_page.moves_board((replace(waiting, members=(failed,)),), AT, timezone.utc)
        self.assertIn("The check of the session tabs held its row.", card)
        self.assertNotIn("Another task", card)

    def test_elsewhere_counts_a_retained_account_and_a_different_destination(self) -> None:
        move = move_progress_fixture()
        other = replace(move.members[0], state=moves.MemberMoved(AT, timedelta(), target="claude2"))
        kept = replace(move.members[1], state=moves.MemberRetainedOnAccount(
            AT, timedelta(), "Fixture refusal.", "claude1", account="claude3"))
        board = accounts_page.moves_board((replace(move, members=(other, kept)),), AT, timezone.utc)
        self.assertIn('aria-label="2 elsewhere"', board)
        self.assertIn("Runs on claude3.", board)
        self.assertNotIn('data-move-stage="running"', board)

    def test_move_again_updates_one_line_in_the_first_move(self) -> None:
        move = move_progress_fixture()
        old = replace(move, members=move.members[:2])
        at = AT + timedelta(minutes=2)
        row = replace(old.members[1], state=moves.MemberMoving(at, "claude1", stopped=True))
        retry = replace(old, batch_id="e" * 32, retry_of=old.batch_id, started=at, members=(row,),
                        initiator=moves.MoveInitiator.CONSOLE)
        unrelated = replace(retry, retry_of="")
        separate = accounts_page.join_move_retries((unrelated, old))
        self.assertEqual(len(separate), 2)
        for attempt, text, count in ((retry, 'data-move-stage="starting">starting</span><span class="mv-name">praxis</span>', "1 starting, 1 running"),
                                     (replace(retry, members=(replace(row, state=moves.MemberMoved(
                                         at, timedelta(seconds=30), target="claude1")),)), "praxis moved.", "2 running")):
            history, actions = accounts_page.checked_move_history((attempt, old), sort_reading())
            self.assertEqual([item.batch_id for item in history], [old.batch_id])
            card = accounts_page.moves_board(history, at, timezone.utc, actions)
            self.assertIn(text, card)
            self.assertIn(f'aria-label="{count}"', card)
            self.assertNotIn("mv-attention", card)

    @staticmethod
    def failed_worker_move() -> moves.MoveProgress:
        move = move_progress_fixture()
        return replace(move, group="workers", members=(replace(move.members[1], kind=moves.MoveMemberKind.STAFF),))

    def test_a_later_good_move_settles_a_failed_move_and_its_retries_on_one_card(self) -> None:
        parent = self.failed_worker_move()
        retries = tuple(replace(parent, batch_id=batch * 32, retry_of=parent.batch_id, initiator=moves.MoveInitiator.CONSOLE,
                                started=AT + timedelta(minutes=minute)) for batch, minute in (("a", 2), ("b", 3)))
        at = AT + timedelta(minutes=4)
        for attempts in (0, 1, 2):
            with self.subTest(attempts=attempts):
                for saved in (parent, *retries[:attempts]):
                    moves.finish_move_progress(moves.TrackedMove(saved, moves.own_claim_owner(), at))
                boards: list[str] = []
                for _ in range(2):
                    history, actions = accounts_page.checked_move_history(moves.read_move_progress(), sort_reading())
                    self.assertEqual([item.batch_id for item in history], [parent.batch_id])
                    boards.append(accounts_page.moves_board(history, at, timezone.utc, actions))
                    # The good move goes to another account than the failed moves.
                    moves.settle_failed_rows("member-2", "claude2")
                self.assertEqual([board.count('class="mv-current"') for board in boards], [1, 1])
                self.assertEqual(["mv-attention" in board for board in boards], [True, False])
                self.assertEqual(len(moves.read_move_progress()), attempts + 1)
                _ = moves.clear_moves(None)

    def test_a_good_move_keeps_a_running_retry_in_its_first_move(self) -> None:
        parent = self.failed_worker_move()
        at = AT + timedelta(minutes=2)
        retry = replace(parent, batch_id="a" * 32, retry_of=parent.batch_id, initiator=moves.MoveInitiator.CONSOLE, started=at,
                        members=(replace(parent.members[0], state=moves.MemberMoving(at, "claude1")),))
        moves.finish_move_progress(moves.TrackedMove(parent, moves.own_claim_owner(), at))
        moves.write_move_progress(moves.TrackedMove(retry, moves.own_claim_owner(), at))
        before = moves.read_move_progress()
        moves.settle_failed_rows("member-2", "claude2")
        self.assertEqual(moves.read_move_progress(), before)
        shown, = accounts_page.join_move_retries(before)
        self.assertTrue(shown.active)

    def test_current_move_shows_origin_counts_and_only_stopped_failures(self) -> None:
        move = move_progress_fixture()
        board = accounts_page.moves_board((move,), AT + timedelta(seconds=60), ZoneInfo("America/Los_Angeles"),
                                         {(move.batch_id, "member-2")})
        self.assertIn("units → claude1", board)
        self.assertIn("by hand · brain session · Started Sun 07:00 PST", board)
        self.assertIn('aria-label="1 waiting, 1 stopping, 1 running, 1 not moved"', board)
        self.assertIn("<summary>1 unit needs attention</summary>", board)
        self.assertIn('<td class="left">praxis</td>', board)
        self.assertIn("Did not start.</strong> The session did not become ready.", board)
        self.assertIn(f'data-retry-move="{move.batch_id}" data-move-member="member-2">Move praxis again', board)
        self.assertNotIn("The retry did not start.", board)
        self.assertNotIn("Try again", board)
        self.assertIn('data-move-stage="waiting">waiting</span><span class="mv-name">report</span>', board)
        self.assertIn('data-move-stage="stopping">stopping</span><span class="mv-name">fastest</span>', board)
        self.assertNotIn("lfo", board)
        self.assertNotIn("Earlier moves", board)

    def test_confirmed_units_show_the_move_result_separately_from_message_delivery(self) -> None:
        start = datetime.fromisoformat("2026-12-19T08:52:55+07:00")
        results = (("linus/builds/aws", 22), ("linus/sdlc/devtools", 31),
                   ("linus/builds/queue", 133), ("linus/builds/resources", 165))
        rows = tuple(moves.MoveMemberProgress(
            moves.MoveMember(name, name), moves.MemberMoved(start + timedelta(seconds=elapsed),
                                                           timedelta(seconds=5), target="claude4"),
            resume_message=moves.MoveResumeMessage.UNCONFIRMED) for name, elapsed in results)
        move = replace(move_progress_fixture(), started=start, target="claude4", members=rows)
        for view in (accounts_page.moves_board((move,), start + timedelta(minutes=4), timezone.utc),
                     accounts_page.moves_dialog((move,), timezone.utc)):
            self.assertIn('data-move-stage="running">4</b> running', view)
            for name, _ in results:
                self.assertIn(f'<td class="left">{name}</td><td class="left"><strong>Moved and running on claude4.</strong>', view)
            self.assertEqual(view.count("Resume message delivery is unknown."), 4)

    def test_normal_and_late_receipts_show_only_the_running_count(self) -> None:
        move = move_progress_fixture()
        moved = move.members[0]
        normal = replace(moved, resume_message=moves.MoveResumeMessage.SENT)
        late = replace(moved, member=moves.MoveMember("late", "linus/builds/aws"),
                       resume_message=moves.MoveResumeMessage.DELIVERED)
        history = (replace(move, members=(normal, late)),)
        for view in (accounts_page.moves_board(history, AT, timezone.utc), accounts_page.moves_dialog(history, timezone.utc)):
            self.assertIn('data-move-stage="running">2</b> running', view)
            self.assertNotIn(normal.member.name, view)
            self.assertNotIn(late.member.name, view)
            self.assertNotIn("mv-attention", view)

    def _unconfirmed_move(self) -> tuple[moves.TrackedMove, str, str]:
        start = datetime.fromisoformat("2026-12-19T08:52:55+07:00")
        session = str(uuid4())
        message = '<system-reminder source="script">\nResume the move.\n</system-reminder>'
        command = stop_resume._resume_send_command(session, message)  # pyright: ignore[reportPrivateUsage]
        row = moves.MoveMemberProgress(moves.MoveMember("staff-id", "linus/builds/aws"),
            moves.MemberMoved(start + timedelta(seconds=22), timedelta(seconds=20), target="claude4"),
            resume_command=command, resume_message=moves.MoveResumeMessage.UNCONFIRMED)
        move = replace(move_progress_fixture(), started=start, target="claude4", members=(row,))
        record = moves.TrackedMove(move, moves.ClaimOwner(21, "start"), start + timedelta(seconds=147))
        moves.finish_move_progress(record)
        return record, session, message

    def test_late_resume_receipt_updates_the_move_before_the_page_reads_it(self) -> None:
        record, session, message = self._unconfirmed_move()
        stamped = message.replace("\n", "\nSender native id: unavailable\nShown sender: shutdown\nSent: 08:54 +07\n", 1)
        prompt = f'<cross-session-message from="uds:/fixture" from-name="shutdown">\n{stamped}\n</cross-session-message>'
        hook = import_module("scripts.hooks.user-prompt-submit-conversation-pause")
        payload = json.dumps({"session_id": session, "prompt": prompt})
        with (patch("sys.stdin", StringIO(payload)), patch.object(prompt_steps, "record_activity"),
              patch("scripts.hooks.conversation_pause.session_staff", return_value=staff.StaffSnapshot(()))):
            cast(Callable[[], None], getattr(hook, "main"))()
        saved = moves.read_tracked_move(record.progress.batch_id)
        self.assertIs(saved.progress.members[0].resume_message, moves.MoveResumeMessage.DELIVERED)
        self.assertEqual(saved.progress.members[0].resume_command, "")
        self.assertEqual(saved.ended, record.updated)
        for view in (accounts_page.moves_board((saved.progress,), record.updated, timezone.utc),
                     accounts_page.moves_dialog((saved.progress,), timezone.utc)):
            self.assertIn('data-move-stage="running">1</b> running', view)
            self.assertNotIn("linus/builds/aws", view)
            self.assertNotIn("Moved and running", view)
            self.assertNotIn("delivery is unknown", view)
            self.assertNotIn("needs attention", view)

    def test_batch_writer_preserves_a_receipt_from_the_destination_session(self) -> None:
        record, session, message = self._unconfirmed_move()
        moves.record_resume_delivery(str(uuid4()), message)
        moves.record_resume_delivery(session, "A different message")
        saved = moves.read_tracked_move(record.progress.batch_id)
        self.assertIs(saved.progress.members[0].resume_message, moves.MoveResumeMessage.UNCONFIRMED)
        moves.record_resume_delivery(session, message)
        moves.finish_move_progress(record)
        saved = moves.read_tracked_move(record.progress.batch_id)
        self.assertIs(saved.progress.members[0].resume_message, moves.MoveResumeMessage.DELIVERED)
        self.assertEqual(saved.progress.members[0].resume_command, "")

    def test_no_delivery_keeps_the_warning_without_a_transcript_read(self) -> None:
        record, _, _ = self._unconfirmed_move()
        saved = moves.read_tracked_move(record.progress.batch_id)
        with patch("scripts.lib.transcripts.claude_transcript_candidates", return_value=()) as lookup:
            view = accounts_page.moves_board((saved.progress,), record.updated, timezone.utc)
            self.assertIn("Resume message delivery is unknown.", view)
            lookup.assert_not_called()

    def test_saved_unconfirmed_resume_message_keeps_the_member_in_the_running_count(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=scratch / "moves.jsonl"))
        progress = move_progress_fixture()
        ordinary = progress.members[0]
        reported = ordinary.state
        assert isinstance(reported, moves.MemberMoved)
        warning = replace(ordinary, member=moves.MoveMember("member-5", "builds/aws"),
                          resume_message=moves.MoveResumeMessage.UNCONFIRMED)
        queued = replace(ordinary, member=moves.MoveMember("member-6", "builds/queue"),
                         resume_message=moves.MoveResumeMessage.QUEUED)
        end = reported.ended
        pending = replace(ordinary, member=moves.MoveMember("member-7", "builds/pending"),
                          resume_message=moves.MoveResumeMessage.PENDING)
        active = replace(progress, members=(pending, progress.members[3]))
        self.assertNotIn("mv-attention", accounts_page.moves_board((active,), end, timezone.utc))
        progress = replace(progress, members=(ordinary, warning, queued, pending))
        moves.finish_move_progress(moves.TrackedMove(progress, moves.ClaimOwner(21, "start"), end))
        path = scratch / "move-progress" / f"{progress.batch_id}.json"
        self.assertIn('"resume_message": "unconfirmed"', path.read_text())
        saved, = moves.read_move_progress()
        for view in (accounts_page.moves_board((saved,), end, timezone.utc, shown_after_end=timedelta(minutes=10)),
                     accounts_page.moves_dialog((saved,), timezone.utc)):
            self.assertIn('data-move-stage="running">4</b> running', view)
            self.assertIn("<summary>2 units need attention</summary>", view)
            for name in ("builds/aws", "builds/pending"):
                self.assertIn(f'<td class="left">{name}</td>'
                              + '<td class="left"><strong>Moved and running on claude1.</strong> Resume message delivery is unknown.</td>'
                              + f'<td class="left">{end:%H:%M:%S}</td>', view)
            self.assertNotIn('<td class="left">lfo</td>', view)
            self.assertNotIn('<td class="left">builds/queue</td>', view)
            self.assertNotIn('data-retry-move=', view)

    def test_a_running_move_counts_each_confirmed_stop_as_starting(self) -> None:
        move = move_progress_fixture()
        stopped = replace(move.members[2], state=moves.MemberMoving(AT, "claude1", stopped=True))
        stopping = replace(move.members[3], state=moves.MemberMoving(AT, "claude1"))
        move = replace(move, members=(*move.members[:2], stopped, stopping))
        board = accounts_page.moves_board((move,), AT + timedelta(seconds=60), timezone.utc,
                                         shown_after_end=timedelta(minutes=10))
        self.assertIn('aria-label="1 stopping, 1 starting, 1 running, 1 not moved"', board)
        self.assertIn('data-move-stage="starting" style="width:25.000%"', board)
        self.assertIn('data-move-stage="stopping" style="width:25.000%"', board)
        two_starting = replace(move, members=(*move.members[:3], replace(stopping, state=stopped.state)))
        two_dialog = accounts_page.moves_dialog((two_starting,), timezone.utc)
        two_card = accounts_page.moves_board((two_starting,), AT + timedelta(seconds=60), timezone.utc,
                                            shown_after_end=timedelta(minutes=10))
        for view in (two_dialog, two_card):
            self.assertIn('aria-label="2 starting, 1 running, 1 not moved"', view)
        self.assertIn('data-move-stage="stopping">stopping</span><span class="mv-name">report</span>', board)
        self.assertIn('data-move-stage="starting">starting</span><span class="mv-name">fastest</span>', board)
        self.assertNotIn('class="mv-names"', two_dialog)
        self.assertIn('>fastest</span><span class="mv-name">report</span>', two_card)
        self.assertNotIn('>stopping</span>', two_card)
        self.assertIn('<div class="mv-current" data-move-active>', board)

    def test_an_ended_move_does_not_ask_for_the_move_refresh(self) -> None:
        move = move_progress_fixture()
        ended = replace(move, members=move.members[:2])
        board = accounts_page.moves_board((ended,), AT + timedelta(minutes=2), timezone.utc,
                                         shown_after_end=timedelta(minutes=10))
        self.assertIn('<div class="mv-current">', board)
        self.assertNotIn("data-move-active", board)

    def test_a_move_by_hand_that_waits_for_the_quota_check_says_so(self) -> None:
        row = moves.MoveMemberProgress(moves.MoveMember("producers", "producers"),
                                       moves.MemberWaiting(AT, "the quota check", "claude7"), moves.MoveMemberKind.REQUEST)
        waiting = moves.MoveProgress("d" * 32, "producers", "claude7", "", moves.MoveInitiator.CONSOLE, AT, (row,))
        board = accounts_page.moves_board((waiting,), AT + timedelta(seconds=5), timezone.utc,
                                         shown_after_end=timedelta(minutes=10))
        self.assertIn("data-move-active", board)
        self.assertIn("<strong>Waits for the quota check to end.</strong>", board)
        self.assertNotIn("Another move is in progress", board)
        self.assertNotIn('class="mv-names"', board)

    def test_every_ended_move_stays_until_a_clear_and_a_running_move_cannot_be_cleared(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=scratch / "moves.jsonl"))
        move = move_progress_fixture()
        running = moves.TrackedMove(move, moves.ClaimOwner(21, "live"), AT)
        moves.write_move_progress(running)
        finished = moves.MemberMoved(AT, timedelta(), target="claude2")
        owner = moves.ClaimOwner(22, "gone")
        for index in range(1, 6):
            at = AT + timedelta(minutes=index)
            earlier = replace(move, batch_id=f"{index:032x}", started=AT - timedelta(days=index),
                              members=(replace(move.members[0], state=finished),))
            moves.write_move_progress(moves.TrackedMove(earlier, owner, at, ended=at))
        moves.finish_move_progress(moves.read_tracked_move(f"{5:032x}"))
        def live(claim: moves.ClaimOwner) -> bool:
            return claim.start == "live"

        _ = self.enterContext(patch.object(moves, "_claim_owner_is_live", side_effect=live))
        self.assertEqual(len(moves.read_move_progress()), 6)
        self.assertEqual(moves.clear_moves(f"{2:032x}"), 1)
        self.assertEqual(moves.clear_moves(f"{2:032x}"), 0)
        with self.assertRaises(moves.ActiveMoveNotCleared):
            _ = moves.clear_moves(move.batch_id)
        self.assertEqual(moves.clear_moves(None), 4)
        self.assertEqual([item.batch_id for item in moves.read_move_progress()], [move.batch_id])

    def test_clear_moves_answers_for_the_page(self) -> None:
        self.assertEqual(accounts_page.clear_moves("../moves"), accounts_page.Refused("Choose one move or all moves."))
        with patch.object(moves, "clear_moves", side_effect=moves.ActiveMoveNotCleared("A running move cannot be cleared.")):
            self.assertEqual(accounts_page.clear_moves("a" * 32), accounts_page.Refused("A running move cannot be cleared."))
        with patch.object(moves, "clear_moves", side_effect=OSError("fixture")):
            self.assertEqual(accounts_page.clear_moves("all"), accounts_page.SaveFailed("The move could not be cleared."))
        with patch.object(moves, "clear_moves", return_value=3) as clear:
            self.assertEqual(accounts_page.clear_moves("all"), accounts_page.Saved())
        clear.assert_called_once_with(None)

    def test_member_destinations_survive_a_new_target_and_unknown_failures_have_no_retry(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=scratch / "moves.jsonl"))
        move = move_progress_fixture()
        owner = moves.own_claim_owner()
        failed = moves.MemberMoveFailed(AT, timedelta(), "Fixture target refusal.")
        changed = replace(move, target=moves.MoveDestinationUnselected(),
                          members=(*move.members[:2], replace(move.members[2], state=failed), move.members[3]))
        moves.write_move_progress(moves.TrackedMove(changed, owner, AT))
        current = moves.read_tracked_move(move.batch_id).progress
        self.assertEqual(current.members[0].state, move.members[0].state)
        self.assertEqual(current.members[2].state, failed)
        board = accounts_page.moves_board((current,), AT, ZoneInfo("America/Los_Angeles"),
                                         {(move.batch_id, "member-2")})
        self.assertIn("units → destination unavailable", board)
        self.assertIn('data-move-stage="running">1</b> running', board)
        self.assertIn('data-move-stage="not moved">2</b> not moved', board)
        self.assertIn('aria-label="1 waiting, 1 running, 2 not moved"', board)
        self.assertEqual(board.count('<td class="left">praxis</td>'), 1)
        self.assertEqual(board.count('<td class="left">fastest</td>'), 1)
        self.assertIn('<td class="left">praxis</td><td class="left"><strong>Did not start.</strong>', board)
        self.assertIn('<td class="left">fastest</td><td class="left"><strong>Not moved.</strong></td>', board)
        self.assertNotIn("Move fastest again", board)
        self.assertIn("Move praxis again", board)

    def test_count_shows_starting_when_the_destination_is_unknown(self) -> None:
        move = move_progress_fixture()
        row = replace(move.members[2], state=moves.MemberMoving(AT, stopped=True))
        move = replace(move, target=moves.MoveDestinationUnselected(), members=(row,))
        board = accounts_page.moves_board((move,), AT, timezone.utc)
        self.assertIn("<small>1 unit · by hand", board)
        self.assertIn('aria-label="1 starting"', board)
        self.assertIn('<span class="mv-name">fastest</span>', board)

    def test_group_refusal_has_no_unit_details_or_progress_count(self) -> None:
        move = move_progress_fixture()
        refusal = moves.MoveMemberProgress(moves.MoveMember("units", "units"),
            moves.MemberMoveFailed(AT, timedelta(), "Fixture target refused.", "claude1"), moves.MoveMemberKind.REQUEST)
        refused = replace(move, batch_id="e" * 32, members=(refusal,))
        self.assertEqual(accounts_page.moves_board((refused,), AT, timezone.utc, shown_after_end=timedelta()), "")
        board = accounts_page.moves_dialog((refused,), timezone.utc)
        earlier = accounts_page.moves_dialog((move, refused), timezone.utc).split("Earlier moves", 1)[1]
        shown = timedelta(minutes=10)
        card = accounts_page.moves_board((refused,), AT, timezone.utc, shown_after_end=shown)
        for view in (board, earlier, card):
            self.assertIn("units did not move to claude1.", view)
            self.assertNotIn("Try again", view)
            self.assertNotIn("Fixture target refused.", view)
            for marker in ('class="mv-count"', 'class="mv-bar"', 'data-move-stage=', 'mv-attention'):
                self.assertNotIn(marker, view)
        running = accounts_page.moves_board((move, refused), AT, timezone.utc, shown_after_end=shown)
        self.assertIn(refused.batch_id, running)

    def test_timer_cause_and_waiting_count(self) -> None:
        move = move_progress_fixture()
        move = replace(move, initiator=moves.MoveInitiator.AUTOMATIC,
                       reason=moves.move_display_reason("refusal", "claude3 refused: weekly limit until fixture@example.invalid"),
                       members=(*move.members, moves.MoveMemberProgress(moves.MoveMember("member-5", "second"), moves.MoveQueued())))
        board = accounts_page.moves_board((move,), AT, ZoneInfo("America/Los_Angeles"))
        self.assertEqual(move.reason, "claude3 refused: weekly limit")
        self.assertEqual(moves.move_display_reason("refusal", ""), "Claude reaches its weekly limit")
        self.assertIn("automatic · claude3 reached its weekly limit · Started", board)
        unknown = replace(move, reason="claude3 refused: unknown limit")
        self.assertIn("automatic · claude3 reached a limit · Started", accounts_page.moves_board((unknown,), AT, timezone.utc))
        self.assertNotIn("fixture@example.invalid", board)
        self.assertIn('data-move-stage="waiting">2</b> waiting', board)
        self.assertEqual(moves.move_display_reason("auto", "claude5 reached its weekly limit"),
                         "claude5 reached its weekly limit")
        self.assertEqual(moves.move_display_reason("auto", "auto: fixture@example.invalid"), "scheduled quota limit")
        self.assertEqual(moves.move_display_reason("auto", "claude3 at 1e-05%"), "claude3 at 1e-05%")
        fable = replace(move, reason=moves.move_display_reason("auto", "claude1 at 20% Fable"))
        board = accounts_page.moves_board((fable,), AT, ZoneInfo("America/Los_Angeles"))
        self.assertIn("automatic · claude1 at 20% Fable", board)
        for suffix in (" fable", "  Fable", " Fable ", " Fable fixture@example.invalid"):
            with self.subTest(suffix=suffix):
                self.assertEqual(moves.move_display_reason("auto", "claude1 at 20%" + suffix), "scheduled quota limit")

    def test_move_failure_text_uses_the_saved_kind_and_reads_old_records(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=scratch / "moves.jsonl"))
        move = move_progress_fixture()
        rows: list[moves.MoveMemberProgress] = []
        cases = (
            ("Fixture conflict.", moves.MoveFailureKind.MOVE_IN_PROGRESS, "Another move is in progress."),
            ("Fixture session missing.", moves.MoveFailureKind.NO_SAVED_SESSION, "fixture &lt;1&gt; has no saved session."),
            ("Another move is in progress.", moves.MoveFailureKind.OTHER, ""),
            ("Another move is in progress.", None, "Another move is in progress."),
            ("No saved session was found.", None, "fixture &lt;4&gt; has no saved session."),
            ("Another operation held this row.", None, "Another task held its row."),
            ("Another operation held this row.", moves.MoveFailureKind.OTHER, "Another task held its row."),
            ("Fixture holder.", moves.MoveFailureKind.ROW_HELD, "Another task held its row."),
            ("Fixture end.", moves.MoveFailureKind.MOVE_ENDED, "The move ended before it reached this row."),
            ("Fixture pause.", moves.MoveFailureKind.WORKER_PAUSED, "The worker is paused."),
            ("Fixture change.", moves.MoveFailureKind.PROGRAM_CHANGE_OPEN, "Its change between Claude and Codex did not finish."),
            ("Fixture usage.", moves.MoveFailureKind.NO_USAGE, "The account has no usage left."),
            ("No saved session was found.", "fixture future kind", ""),
        )
        for index, (reason, kind, _) in enumerate(cases):
            rows.append(moves.MoveMemberProgress(
                moves.MoveMember(str(index), f"fixture <{index}>"),
                moves.MemberMoveFailed(AT, timedelta(), reason, "claude1", stopped=False, failure_kind=(
                    kind if isinstance(kind, moves.MoveFailureKind) else moves.MoveFailureKind.OTHER)),
                source_account="claude2"))
        move = replace(move, members=tuple(rows))
        moves.write_move_progress(moves.TrackedMove(move, moves.ClaimOwner(21, "start"), AT))
        path = scratch / "move-progress" / f"{move.batch_id}.json"
        record = cast(dict[str, list[dict[str, object]]], json.loads(path.read_text()))
        for fields, (_, kind, _) in zip(record["members"], cases):
            if kind is None:
                del fields["failure_kind"]
            elif isinstance(kind, str):
                fields["failure_kind"] = kind
            else:
                self.assertEqual(fields["failure_kind"], kind.value)
        _ = path.write_text(json.dumps(record), encoding="utf-8")
        saved = moves.read_tracked_move(move.batch_id).progress
        with redirect_stderr(io.StringIO()) as errors:
            board = accounts_page.moves_dialog((saved,), timezone.utc)
            earlier = accounts_page.moves_dialog((move_progress_fixture(), saved), timezone.utc)
        self.assertIn("Earlier moves", earlier)
        self.assertEqual(errors.getvalue(), "")
        stopped: list[moves.MoveMemberProgress] = []
        for row, (reason, _, _) in zip(saved.members, cases):
            assert isinstance(row.state, moves.MemberMoveFailed)
            self.assertEqual(row.state.reason, reason)
            self.assertFalse(row.state.stopped)
            self.assertEqual(row.source_account, "claude2")
            stopped.append(replace(row, state=replace(row.state, stopped=True)))
        failed = accounts_page.moves_dialog((replace(saved, members=tuple(stopped)),), timezone.utc)
        for index, (_, kind, message) in enumerate(cases):
            detail = message or "The session did not become ready."
            if kind is moves.MoveFailureKind.MOVE_ENDED:
                detail = "The move ended after it stopped this session."
            self.assertIn(f'<td class="left">fixture &lt;{index}&gt;</td>'
                          + f'<td class="left"><strong class="error">Did not start.</strong> {detail}</td>', failed)
        card = accounts_page.moves_board((saved,), AT, timezone.utc, shown_after_end=timedelta(minutes=10))
        for view in (board, earlier, card):
            self.assertNotIn("Runs on claude2.", view)
            self.assertNotIn("Try again", view)
            for index, (_, _, message) in enumerate(cases):
                detail = f" {message}" if message else ""
                self.assertIn(f'<td class="left">fixture &lt;{index}&gt;</td>'
                              + f'<td class="left"><strong>Not moved.</strong>{detail}</td>', view)

    def test_a_held_row_shows_moved_once_its_row_starts_on_the_target(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=scratch / "moves.jsonl"))
        held = moves.MemberMoveFailed(AT, timedelta(milliseconds=10), moves.ROW_HELD_REASON, "claude6",
                                      failure_kind=moves.MoveFailureKind.ROW_HELD)
        live_id = staff.native_id("c278a59b-8f28-4b73-9e28-32dbfca17648")
        target_dir = scratch / ".claude6"
        pause = staff.Paused("now", "user", "Fixture pause.")
        # A saved pause does not stop the count of a session that the page finds.
        live_member = staff.StaffRow(live_id, "worker", "live-on-target", staff.StaffRoot(),
                                     current_session=live_id, home=staff.SessionHome(target_dir), paused=pause)
        ended_ids = [staff.native_id(f"0000000{index}-8f28-4b73-9e28-32dbfca17648") for index in range(4)]
        ended_members = (
            staff.StaffRow(ended_ids[0], "worker", "paused worker", staff.StaffRoot(), current_session=ended_ids[0], paused=pause),
            staff.StaffRow(ended_ids[1], "worker", "exited worker", staff.StaffRoot(), current_session=ended_ids[1],
                           exited=staff.Exited("now", "user", "Fixture exit.")),
            staff.StaffRow(ended_ids[2], "worker", "other worker", staff.StaffRoot(), current_session=ended_ids[2]),
            # A paused director holds at its prompt, so its session runs.
            staff.StaffRow(ended_ids[3], "unit", "paused unit", staff.StaffRoot(), current_session=ended_ids[3], paused=pause))
        move = replace(move_progress_fixture(), target="claude6", members=tuple(
            moves.MoveMemberProgress(moves.MoveMember(reference, reference), held, moves.MoveMemberKind.STAFF)
            for reference in ("started-on-target", "still-elsewhere", "no-home")) + tuple(
                moves.MoveMemberProgress(moves.MoveMember(row.id, row.name), held, moves.MoveMemberKind.STAFF)
                for row in (live_member, *ended_members)))
        moves.finish_move_progress(moves.TrackedMove(move, moves.ClaimOwner(21, "start"), AT))
        homes = {"started-on-target": Path("/fixture/.claude6"), "still-elsewhere": Path("/fixture/.claude4")}
        record = Mock(rows=[Mock(id=identity, home=staff.SessionHome(home)) for identity, home in homes.items()]
                      + [Mock(id="no-home", home=staff.HomeUnknown()), live_member]
                      + [replace(row, home=staff.SessionHome(target_dir)) for row in ended_members])
        session = session_records.SessionRecord(pid=456, sessionId=live_id, procStart="generation",
                                                name="", messagingSocketPath="", updatedAt=0, tmux="", formerNames=[])
        registry = session_records.RegistryRead((session_records.RegistryObservation(session, {}),), ())
        with (patch.object(staff, "initial_snapshot", return_value=record),
              patch.object(accounts, "account_dir", return_value=target_dir),
              patch.object(session_records, "read_registry", return_value=registry),
              patch.object(session_records, "running_session", return_value=True),
              patch.object(session_records, "process_start", return_value="generation"),
              patch.object(account, "process_config_dir", return_value=account.ConfiguredClaudeFolder(target_dir))):
            saved, = moves.read_move_progress()
        states = [row.state for row in saved.members]
        moved_later = moves.MemberMoved(AT, timedelta(milliseconds=10), target="claude6", later=True)
        self.assertEqual(states[0], moved_later)
        self.assertEqual(states[1:3], [held, held])
        self.assertEqual(states[3], moved_later)
        self.assertEqual(moves.read_tracked_move(move.batch_id).progress.members[3].state, moved_later)
        kept_stopped = replace(moved_later, kept_stopped=True)
        self.assertEqual(states[4:], [kept_stopped, kept_stopped, moved_later, moved_later])
        board = accounts_page.moves_dialog((saved,), timezone.utc)
        self.assertIn('data-move-stage="running">4</b> running', board)
        waiting = moves.MoveMemberProgress(moves.MoveMember("waits", "waits"), moves.MoveQueued(), moves.MoveMemberKind.STAFF)
        card = accounts_page.moves_board((replace(saved, members=(*saved.members, waiting)),), AT, timezone.utc)
        self.assertIn('aria-label="1 waiting, 4 running, 2 not moved"', card)
        for page in (board, card):
            self.assertEqual(re.findall(r'<p class="mv-line[^>]*>([^<]+) moved\.<', page), ["paused worker", "exited worker"])
        self.assertNotIn("live-on-target", card)
        self.assertNotIn("started-on-target", card)

    def test_an_ended_move_shows_each_unfinished_row_by_where_it_started_after(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=scratch / "moves.jsonl"))
        move = replace(move_progress_fixture(), target="claude6", members=(
            moves.MoveMemberProgress(moves.MoveMember("moved-later", "lfo"), moves.MemberMoving(AT, "claude6"),
                                     moves.MoveMemberKind.STAFF),
            moves.MoveMemberProgress(moves.MoveMember("still-source", "report"), moves.MoveQueued(),
                                     moves.MoveMemberKind.STAFF)))
        moves.write_move_progress(moves.TrackedMove(move, moves.ClaimOwner(21, "start"), AT + timedelta(seconds=30)))
        homes = {"moved-later": Path("/fixture/.claude6"), "still-source": Path("/fixture/.claude4")}
        record = Mock(rows=[Mock(id=identity, home=staff.SessionHome(home)) for identity, home in homes.items()])
        with (patch.object(moves, "_claim_owner_is_live", return_value=False),
              patch.object(staff, "initial_snapshot", return_value=record)):
            ended, = moves.read_move_progress()
        self.assertFalse(ended.active)
        moved, failed = (row.state for row in ended.members)
        self.assertEqual(moved, moves.MemberMoved(AT + timedelta(seconds=30), timedelta(seconds=30), target="claude6",
                                                  later=True))
        assert isinstance(failed, moves.MemberMoveFailed)
        self.assertEqual((failed.reason, failed.failure_kind), (moves.MOVE_ENDED_REASON, moves.MoveFailureKind.MOVE_ENDED))
        self.assertIn('data-move-stage="running">1</b> running', accounts_page.moves_dialog((ended,), timezone.utc))

    def test_saved_move_uses_plain_labels_for_old_name_and_holder_fallbacks(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=scratch / "moves.jsonl"))
        move = move_progress_fixture()
        identity = "c278a59b-8f28-4b73-9e28-32dbfca17648"
        row = moves.MoveMemberProgress(moves.MoveMember(identity, identity),
                                       moves.MemberMoved(AT, timedelta(), "operation", "claude1"))
        noncanonical = identity.upper()
        named = replace(row, member=moves.MoveMember(noncanonical, noncanonical))
        move = replace(move, initiator=moves.HandMoveSession(identity), members=(row, named, move.members[3]))
        moves.write_move_progress(moves.TrackedMove(move, moves.ClaimOwner(21, "start"), AT))
        saved = moves.read_tracked_move(move.batch_id).progress
        board = accounts_page.moves_board((saved,), AT, timezone.utc)
        self.assertEqual(saved.members[0].member.reference, identity)
        self.assertNotIn(identity, board)
        self.assertNotIn(noncanonical, board)
        self.assertIn("by hand · unnamed session", board)
        self.assertIn('data-move-stage="running">2</b> running', board)

    def test_an_ended_move_by_hand_or_automatic_stays_in_the_card_for_the_shown_time(self) -> None:
        move = move_progress_fixture()
        ended = tuple(row for row in move.members if isinstance(row.state, (moves.MemberMoved, moves.MemberMoveFailed)))
        automatic = replace(move, members=ended, group="producers", initiator=moves.MoveInitiator.AUTOMATIC,
                            reason="claude3 at 0%")
        by_hand = replace(automatic, batch_id="a" * 32, initiator=moves.HandMoveSession("brain"), reason="")
        end = AT + timedelta(minutes=1)
        for move in (automatic, by_hand):
            with self.subTest(move=move.batch_id):
                board = accounts_page.moves_board((move,), end + timedelta(minutes=2), timezone.utc,
                                                  shown_after_end=timedelta(minutes=3))
                self.assertIn('<section class="card mv-card" aria-label="Moves">', board)
                self.assertIn(f"Ended {end:%a %H:%M} UTC", board)
                self.assertNotIn(" left</small>", board)
                self.assertNotIn("longer than usual", board)
                self.assertIn("<summary>1 producer needs attention</summary>", board)
                self.assertEqual(accounts_page.moves_board((move,), end + timedelta(minutes=3), timezone.utc,
                                                           shown_after_end=timedelta(minutes=3)), "")
        self.assertIn("automatic · claude3 at 0%", accounts_page.moves_board(
            (automatic,), end, timezone.utc, shown_after_end=timedelta(minutes=3)))

    def test_moves_card_shows_running_moves_before_each_unexpired_result(self) -> None:
        current = replace(move_progress_fixture(), group="showrunners")
        earlier = replace(current, batch_id="a" * 32, group="units", target="claude2",
                          members=current.members[:2], ended_at=AT + timedelta(minutes=1))
        now = AT + timedelta(minutes=2)
        latest = replace(earlier, group="producers", batch_id="b" * 32, ended_at=now - timedelta(seconds=12))
        for history in ((current, earlier, latest), (latest, earlier, current)):
            card = accounts_page.moves_board(history, now, timezone.utc, shown_after_end=timedelta(minutes=2))
            self.assertIn("showrunners → claude1", card)
            self.assertLess(card.index("showrunners → claude1"), card.index("producers → claude2"))
            self.assertLess(card.index("producers → claude2"), card.index("units → claude2"))
            self.assertIn("goes away in <b>1:48</b>", card)
            self.assertIn("goes away in <b>1:00</b>", card)
            later = accounts_page.moves_board(history, now + timedelta(minutes=1), timezone.utc,
                                               shown_after_end=timedelta(minutes=2))
            self.assertIn("goes away in <b>0:48</b>", later)
            self.assertNotIn("units → claude2", later)
            self.assertNotIn("goes away", accounts_page.moves_dialog(history, timezone.utc))

    def test_completed_moves_show_the_end_and_origins_in_earlier_moves(self) -> None:
        move = move_progress_fixture()
        ended = tuple(row for row in move.members if isinstance(row.state, (moves.MemberMoved, moves.MemberMoveFailed)))
        finished = replace(move, members=ended)
        earlier = replace(finished, batch_id="a" * 32, group="producers", target="claude2",
                          initiator=moves.MoveInitiator.CONSOLE)
        automatic = replace(earlier, batch_id="b" * 32, group="units", target="claude4",
                            initiator=moves.MoveInitiator.AUTOMATIC, reason="claude3 at 0%")
        zone = ZoneInfo("America/Los_Angeles")
        self.assertEqual(accounts_page.moves_board((finished, earlier, automatic), AT + timedelta(minutes=3), zone,
                                                   shown_after_end=timedelta(minutes=1)), "")
        board = accounts_page.moves_dialog((finished, earlier, automatic), zone)
        self.assertIn('<table aria-label="Earlier moves">', board)
        self.assertIn('id="accounts-moves-dialog"', board)
        self.assertIn("units → claude1", board)
        self.assertIn('<td class="right">Sun 07:01 PST</td>', board)
        self.assertIn("producers → claude2", board)
        self.assertIn("by hand · console page", board)
        self.assertIn("automatic · claude3 at 0%", board)
        self.assertNotIn("lfo", board)
        summary = accounts_page.moves_board((finished, earlier, automatic), AT + timedelta(minutes=1), zone,
                                            shown_after_end=timedelta(minutes=10))
        self.assertIn("units → claude1", summary)
        self.assertIn("producers → claude2", summary)
        self.assertIn("units → claude4", summary)
        self.assertEqual(summary.count('class="mv-attention"'), 3)
        self.assertNotIn('class="mv-names"', summary)
        self.assertIn("Ended Sun 07:01 PST", summary)
        self.assertNotIn('class="mv-current"', board)
        self.assertIn('<button type="button" class="mv-clear" data-clear-move="all">Clear all</button>', board)
        self.assertIn(f'<tr data-move-row="{"b" * 32}">', board)
        self.assertIn(f'data-clear-move="{"b" * 32}" aria-label="Clear the move of ', board)
        self.assertIn('id="moves-clear-failure"', board)
        self.assertEqual(accounts_page.moves_board((), AT, zone), "")
        empty = accounts_page.moves_dialog((), zone)
        self.assertIn("No earlier moves.", empty)
        self.assertNotIn("Clear all", empty)


MENU_SETUP = '''<script>
let reads=0;const saves=[], reports=[];const realFetch=fetch;let freshPage=FRESH_PAGE;
// A save fault report is not a page save: it answers with no notice.
window.fetch=(path,options)=>path===''' + json.dumps(page_frame.PAGE_SAVE_REPORT_PATH) + '''
 ? (reports.push(Object.fromEntries(options.body)),Promise.resolve({ok:true,json:async()=>({})}))
 : String(path).endsWith('/confirm') ? Promise.resolve(Response.json({}))
 : options?.method==='POST' ? new Promise((resolve,reject)=>saves.push({options,resolve,reject}))
 : (reads++,Promise.resolve({ok:true,text:async()=>freshPage}));
</script>'''

MOVE_DIALOG_PROBE = '''<script>
(async()=>{
 const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>setTimeout(resolve,0))));
 const dialog=document.querySelector('[data-move-dialog]'), form=dialog.querySelector('form');
 const button=group=>document.querySelector('[data-next-button][data-move-group="'+group+'"]');
 const target=value=>form.querySelector('[name="target"][value="'+value+'"]');
 const measure=value=>form.querySelector('[name="measure"][value="'+value+'"]');
 const when=value=>form.querySelector('[name="when"][value="'+value+'"]');
 const percent=form.elements.namedItem('percent'), save=form.querySelector('[data-move-submit]');
 const cancel=form.querySelector('[data-move-cancel]'), whenSet=form.querySelector('[data-move-when]');
 const resetName=form.querySelector('[data-move-reset-name]'), resetTime=form.querySelector('[data-move-reset-time]');
 const reason=form.querySelector('[data-move-reset-reason]'), error=form.querySelector('[data-move-error]');
 const hint=()=>form.querySelector('[data-move-hint]').textContent;
 let nativeValidation=0;form.addEventListener('invalid',()=>nativeValidation++,true);
 const fields=index=>JSON.stringify(Object.fromEntries(new URLSearchParams(saves[index].options.body)));
 const reply=(index,ok,result,status=ok ? 200 : 400)=>saves[index].resolve(Response.json(result,{status}));
 const until=async done=>{for(const end=performance.now()+5000;!done() && performance.now()<end;) await flush();await flush();};
 const settled=()=>until(()=>!form.hasAttribute('aria-busy'));
 // The page waits before it repeats a request. The test ends that wait.
 const repeated=count=>until(()=>{saveOutbox.resume();return saves.length>=count;});
 const requestId=index=>new Headers(saves[index].options.headers).get(''' + json.dumps(send_hold.REQUEST_HEADER) + ''');
 const key=(name,shiftKey=false)=>document.activeElement.dispatchEvent(new KeyboardEvent('keydown',
  {key:name,bubbles:true,cancelable:true,shiftKey}));
 const starts=group=>{button(group).focus();key('Enter');};
 try{
  if(document.readyState!=='complete') await new Promise(resolve=>addEventListener('load',resolve,{once:true}));
  frameElement.style.width='800px';frameElement.style.height='560px';await flush();
  const state=()=>document.querySelector('[data-page-status]').dataset.state;
  starts('workers');
  check(dialog.open && dialog.querySelector('#move-title').textContent==='Next move of workers' &&
   button('workers').closest('tr').dataset.accountRow==='codex1','the Codex workers row opens the same dialog');
  check(!target('codex1') && target('codex2') && target('claude2').checked,
   'the workers line offers Codex and Claude targets');
  check(!target('~/.codex') && !target('codex3') && !target('claude4'),
   'the workers line excludes unnumbered accounts and accounts without a readable login note');
  check(percent.value==='2.5' && when('percent').checked,'the dialog reads the saved workers percent');
  key('Escape');
  starts('units');
  check(dialog.open && button('units').getAttribute('aria-haspopup')==='dialog','Enter opens a dialog');
  check(Boolean(target('claude4')),'the units line offers a Claude account without a readable login note');
  check(dialog.querySelector('#move-title').textContent==='Next move of units' &&
   dialog.querySelector('[data-move-current]').textContent==='The units run on claude1 now.','the form names the role and account');
  check(percent.value==='4.5' && measure('fable').checked && target('claude2').checked && when('percent').checked,
   'the form reads the units settings');
  check(target('claude2').parentElement.textContent==='claude260.0%—' &&
   target('claude2').nextElementSibling.style.color==='rgb(178, 148, 187)','a target shows both quotas and account color');
  check(resetName.textContent==='claude2' && resetTime.textContent==='Mon 11-16 15:00 UTC' && !when('reset').disabled
   && reason.hidden,'the reset choice names the target and its reset time');
  check(hint()==='Save moves the units to claude2 when claude1 has 4.5% left of Fable.','the hint names the percent choice');
  when('reset').click();check(hint()==='Save moves the units to claude2 when claude2 resets.','the hint names the reset choice');
  when('now').click();check(hint()==='Save moves the units to claude2 now.','the hint names the now choice');
  percent.value='6';percent.dispatchEvent(new Event('input',{bubbles:true}));
  check(hint()==='Save moves the units to claude2 when claude1 has 6% left of Fable.','a typed percent changes the hint');
  target('').click();check(hint()==='Save removes the next move.','No next move names the removal');
  key('Escape');starts('units');
  check(!target('claude1') && !target('codex1'),'the current and Codex accounts are excluded');
  check(document.activeElement===target('claude2') && state()==='Paused','focus enters the dialog and refresh pauses');
  key('Tab',true);check(document.activeElement===save,'Shift+Tab wraps to Save');
  key('Tab');check(document.activeElement===target('claude2'),'Tab wraps to the selected target');
  when('reset').click();target('claude3').click();
  check(when('reset').disabled && when('percent').checked && !reason.hidden &&
   reason.textContent==='claude3 has no known reset time.','a target with no reset turns off the reset choice and says why');
  when('now').click();measure('all-models').click();
  check(when('percent').checked,'a click on a measure picks the percent choice');
  when('now').click();percent.value='7.5';percent.dispatchEvent(new Event('input',{bubbles:true}));
  check(when('percent').checked,'a typed percent picks the percent choice');
  check(saves.length===0,'editing sends no request');
  key('Escape');
  check(!dialog.open && document.activeElement===button('units'),'Escape returns focus to the next cell');
  starts('showrunners');
  check(percent.value==='0' && measure('all-models').checked && target('claude1').checked && when('reset').checked
   && resetTime.textContent==='Sun 11-15 17:00 UTC','the dialog shows a saved reset entry checked with its time');
  cancel.click();
  check(!dialog.open && saves.length===0 && document.activeElement===button('showrunners'),'Cancel sends no request');
  starts('units');
  check(percent.value==='4.5' && measure('fable').checked && target('claude2').checked && when('percent').checked,
   'reopening discards local edits');
  const saveFailure='The settings were not saved. Try again.';
  target('claude3').click();
  for(const invalid of ['101','-1','']){
   percent.value=invalid;save.click();
   check(saves.length===0 && dialog.open && percent.value===invalid && document.activeElement===percent &&
    nativeValidation===0 && !error.hidden && error.textContent===saveFailure,
    'invalid percent shows the form message and keeps the edit: '+invalid);
  }
  percent.value='9.25';save.click();
  check(!dialog.open,'Save closes the dialog at the press');
  check(fields(0)===JSON.stringify({group:'units',to:'claude3',percent:'9.25',measure:'fable'}),
   'Save sends the target, percent, and measure');
  const saveReason='The queue is busy.';
  reply(0,false,{reason:saveReason});await settled();
  const moveFailure='The move did not start. Try again.';
  check(dialog.open && !error.hidden && error.textContent===saveReason && percent.value==='9.25',
   'Save failure keeps the dialog and edits and shows the server reason');
  save.click();reply(1,true,{state:'saved'});await settled();await flush();
  check(!dialog.open && document.activeElement===button('units'),'Save closes the dialog and keeps focus across a refresh');
  starts('units');
  when('reset').click();save.click();
  check(fields(2)===JSON.stringify({group:'units',to:'claude2',reset:'2026-11-16T15:00:00+00:00'}),
   'Save sends the reset time of the target');
  const passed='The reset time has passed. Reload the page.';
  reply(2,false,{reason:passed});await settled();
  check(dialog.open && error.textContent===passed && when('reset').checked,'a reset refusal shows the server reason');
  cancel.click();
  starts('units');
  target('claude3').click();percent.value='88';measure('all-models').click();when('now').click();save.click();
  check(fields(3)===JSON.stringify({group:'units',move_now:'claude3'}),'now posts only the role and target');
  reports.length=0;reply(3,false,{state:'move-in-progress',reason:'fixture details'},409);
  await settled();
  check(!reports.length,'a move in progress sends no fault report');
  check(dialog.open && error.textContent==='Another move is in progress. Try again when it ends.',
   'now shows the in-progress message');
  reports.length=0;
  const reported=(reason,label)=>{
   const sent=reports.splice(0);
   check(sent.length===1 && sent[0].outcome==='failed' && sent[0].reason===reason,label+' sends one fault report');
  };
  save.click();reply(4,false,{reason:moveFailure,fault:true},409);await settled();
  check(dialog.open && error.textContent===moveFailure,'a launch failure shows the move message');
  reported(moveFailure,'a failed Now');
  const unfinished=''' + json.dumps(accounts_page.UNFINISHED_ACTION) + ''';
  save.click();reply(5,false,{reason:unfinished,fault:true},409);await settled();
  check(dialog.open && error.textContent===unfinished,'a move that the server did not finish shows the reason');
  reported(unfinished,'an unfinished Now');
  save.click();
  saves[6].resolve(new Response('fixture bad JSON',{headers:{'Content-Type':'application/json'}}));await repeated(8);
  saves[7].reject(new TypeError('fixture network error'));await repeated(9);
  check(!dialog.open && error.hidden && saves.length===9 && [7,8].every(index=>fields(index)===fields(6) &&
   requestId(6) && requestId(index)===requestId(6)),'a lost now reply shows no failure and the page repeats the same request');
  save.click();reply(8,true,{state:'saved'});await settled();await flush();
  starts('units');
  check(percent.value==='4.5' && measure('fable').checked && when('percent').checked,'now did not save the edits');
  target('').click();check(whenSet.disabled && saves.length===9,'No next move turns off the When choices and sends no request');
  percent.value='';save.click();
  check(fields(9)===JSON.stringify({group:'units',clear:'first'}),'Save clears the first entry without percent validation');
  const clearReason='The group has no next move.';
  reports.length=0;reply(9,false,{reason:clearReason});await settled();
  check(dialog.open && !error.hidden && error.textContent===clearReason && target('').checked && whenSet.disabled,
   'Clear failure keeps the dialog and selection and shows the server reason');
  check(!reports.length,'a refused Clear sends no fault report');
  save.click();reply(10,false,{reason:saveReason,fault:true},409);await settled();
  check(dialog.open && error.textContent===saveReason,'a failed Clear shows its reason');
  reported(saveReason,'a failed Clear');
  save.click();
  saves[11].resolve(new Response('fixture bad JSON',{headers:{'Content-Type':'application/json'}}));await repeated(13);
  check(!dialog.open && error.hidden && saves.length===13 && fields(12)===fields(11) &&
   requestId(11) && requestId(12)===requestId(11),'a bad Clear reply shows no failure and the page repeats the same request');
  saves[12].reject(new TypeError('fixture network error'));await repeated(14);
  check(!dialog.open && error.hidden && saves.length===14 && fields(13)===fields(11) && requestId(13)===requestId(11),
   'a Clear network error shows no failure and the page repeats the same request');
  freshPage=CLAUDE_ROUTE_PAGE;
  reply(13,true,{state:'saved'});await settled();await flush();
  check(!dialog.open && error.hidden && saves.length===14,'the reply to the repeated Clear ends the save');
  starts('units');
  check(percent.value==='0' && measure('all-models').checked && target('').checked && whenSet.disabled,
   'an empty group uses the configured percent and all models');
  const edge=dialog.getBoundingClientRect();
  check(edge.left>=7.5 && edge.top>=7.5 && edge.right<=innerWidth-7.5 && edge.bottom<=innerHeight-7.5,
   'the dialog stays inside the viewport');
  cancel.click();
  starts('workers');
  check(button('workers').closest('tr').dataset.accountRow==='claude2' &&
   dialog.querySelector('[data-move-current]').textContent==='The workers run on claude2 now.',
   'the workers control follows the Claude account');
  check(target('codex1') && !target('claude2') && target('').checked,
   'the former Codex account is a target and the queue is empty');
  check(button('workers').closest('.next-cell').querySelector('span').textContent==='none',
   'the Claude workers row shows none for an empty queue');
  check(target('').parentElement.textContent==='No next move','the Claude workers dialog shows No next move');
  cancel.click();
  freshPage=CODEX_ROUTE_PAGE;
  document.dispatchEvent(new Event('visibilitychange'));await flush();await flush();
  starts('workers');
  check(dialog.open && button('workers').closest('tr').dataset.accountRow==='codex1',
   'the Codex workers row opens the dialog with an empty queue');
  check(button('workers').closest('.next-cell').querySelector('span').textContent==='auto',
   'the Codex workers row shows auto for an empty queue');
  check(target('codex2') && target('claude2'),'the dialog offers Codex and Claude targets');
  check(target('').checked && target('').parentElement.textContent==='auto',
   'the Codex workers dialog selects auto for an empty queue');
  cancel.click();
  freshPage=UNAVAILABLE_PAGE;
  document.dispatchEvent(new Event('visibilitychange'));await flush();await flush();
  starts('units');
  const unavailable=form.querySelector('[data-move-unavailable]');
  check(dialog.open && !unavailable.hidden && unavailable.textContent==='The next moves cannot be read now.',
   'the dialog names an unavailable queue');
  check(save.disabled && whenSet.disabled && percent.matches(':disabled') && document.activeElement===cancel,
   'an unavailable queue disables Save and the choices and focuses Cancel');
  key('Tab');check(document.activeElement===cancel,'focus stays in the unavailable dialog');
  save.click();check(saves.length===14,'an unavailable queue sends no POST');
  cancel.click();
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''

class ReadyProgramTests(unittest.TestCase):
    def page_environment(self, home: Path) -> dict[str, str]:
        config = home / "config"
        settings = write_accounts_console_config(config)
        # Use the private settings as the template so the helper skips the checkout.
        overrides = (LOGIN_CARD_SETTINGS + "# whole: 1..\nfault_bug.after_minutes=5\n"
                     + "# whole: 1..\ngithub_unlock_remote_read_minutes=5\n# whole: 1..\ngithub_unlock_days=7\n")
        _ = write_config_fixture(config / "accounts.conf", overrides, template=str(config / "accounts"))
        return {**settings, "HOME": str(home), "PATH": os.environ["PATH"], "PYTHONPATH": str(home),
                "REVIEW_LINKS_ROOT": str(home / "review-links")}

    def test_page_child_finishes_after_the_full_write_and_keeps_errors(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = Path(__file__).resolve().parents[2]
        environment = self.page_environment(home)
        registry = Path(environment["MODELS_CONFIG_FILE"])
        _ = (home / "sitecustomize.py").write_text("""
import atexit, sys
atexit.register(lambda: print('normal exit', file=sys.stderr))
""")
        command = (sys.executable, "-m", "scripts.review_links.accounts_page")
        for args, prefix in (((), b""), (("--ready",), accounts_ready.READY)):
            with self.subTest(args=args):
                result = subprocess.run((*command, *args), cwd=root, env=environment, input=b"page\n", capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.startswith(prefix + b"<!doctype html>"))
                self.assertIn(b"<title>Accounts</title>", result.stdout)
                self.assertTrue(result.stdout.endswith(page_frame.complete_detail(b"</body></html>")))
                self.assertNotIn(b"normal exit", result.stderr)
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            broken = subprocess.run(command, cwd=root, env=environment, stdout=pipe, stderr=subprocess.PIPE)
        self.assertNotEqual(broken.returncode, 0)
        _ = registry.write_text("[invalid registry")
        error = subprocess.run(command, cwd=root, env=environment, capture_output=True)
        self.assertEqual(error.returncode, 1)
        self.assertIn(b"ValueError: Cannot read max context from the model registry", error.stderr)
        self.assertIn(b"normal exit", error.stderr)

    def test_ready_child_has_all_page_modules_before_the_request(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = Path(__file__).resolve().parents[2]
        probe = """
import sys
from scripts.review_links import accounts_page as child
if child.accounts_ready.accept_request(child.LOAD_STARTED_NS):
    loaded = set(sys.modules)
    print('scripts.agents.shutdown_record' in loaded)
    child.page()
    print(sorted(name for name in sys.modules.keys() - loaded if name.startswith('scripts.')))
"""
        result = subprocess.run((sys.executable, "-c", probe), cwd=root, input=b"page\n", capture_output=True,
                                env=self.page_environment(home))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, accounts_ready.READY + b"True\n[]\n")

    def program(self) -> tuple[accounts_ready.ReadyProgram, accounts_ready.Child, Path]:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HOME": str(home)})))
        source = home / "fixture.py"
        _ = source.write_text("first")
        os.utime(source, (1, 1))
        module = home / "scripts/review_links/accounts_ready.py"
        module.parent.mkdir(parents=True)
        module.touch()
        os.utime(module, (1, 1))
        script = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.review_links import accounts_ready as ready
home = Path.home()
if '--ready' in sys.argv:
    ready.__file__ = str(home / 'scripts/review_links/accounts_ready.py')
    __file__ = str(home / 'fixture.py')
    sys.stderr.write('x' * 200000)
    if ready.accept_request(time.time_ns()):
        print((home / 'data').read_text(), end='')
else:
    print('fresh', end='')
"""
        program = accounts_ready.ReadyProgram((sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])))
        self.addCleanup(program.close)
        program.prepare()
        child = program.idle
        assert isinstance(child, accounts_ready.Child)
        self.assertIs(child.state(TEST_HANG_GUARD_SECS), accounts_ready.ProgramState.READY)
        return program, child, source

    def test_ready_child_reads_data_after_the_request_and_exits(self) -> None:
        program, child, source = self.program()
        _ = (source.parent / "data").write_text("page")
        result = program.run(time.perf_counter() + TEST_HANG_GUARD_SECS)
        self.assertEqual(result.stdout, b"page")
        self.assertEqual(child.process.returncode, 0)
        self.assertIsInstance(program.idle, accounts_ready.Child)
        self.assertIsNot(program.idle, child)

    def test_timeout_kills_and_reaps_the_child(self) -> None:
        program, child, _ = self.program()
        timeout = subprocess.TimeoutExpired(program.command, 1)
        with patch.object(child.process, "communicate", side_effect=timeout), self.assertRaises(subprocess.TimeoutExpired):
            _ = program.run(time.perf_counter() + TEST_HANG_GUARD_SECS)
        self.assertIsNotNone(child.process.returncode)

    def test_gone_child_uses_a_fresh_program(self) -> None:
        program, child, _ = self.program()
        child.process.kill()
        _ = child.process.wait(timeout=TEST_HANG_GUARD_SECS)
        program.reap()
        self.assertIs(program.idle, accounts_ready.ProgramState.GONE)
        self.assertEqual(program.run(time.perf_counter() + TEST_HANG_GUARD_SECS).stdout, b"fresh")

        with self.subTest(exit_during_load=True):
            script = """
import sys
if '--ready' in sys.argv:
    sys.stdin.buffer.readline()
    sys.exit(1)
print('fresh', end='')
"""
            loading = accounts_ready.ReadyProgram((sys.executable, "-c", script))
            self.addCleanup(loading.close)
            loading.prepare()
            failed = loading.idle
            assert isinstance(failed, accounts_ready.Child)
            self.assertIs(failed.state(), accounts_ready.ProgramState.LOADING)
            result = loading.run(time.perf_counter() + TEST_HANG_GUARD_SECS)
            self.assertEqual(failed.process.returncode, 1)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"fresh")

    def test_changed_or_missing_code_requires_a_fresh_program(self) -> None:
        for removed in (False, True):
            with self.subTest(removed=removed):
                program, child, source = self.program()
                if removed:
                    source.unlink()
                else:
                    _ = source.write_text("changed code")
                result = program.run(time.perf_counter() + TEST_HANG_GUARD_SECS)
                self.assertEqual(child.process.returncode, accounts_ready.CHANGED)
                self.assertEqual(result.stdout, b"fresh")
                program.close()

    def test_end_of_input_exits_without_a_page(self) -> None:
        _, child, _ = self.program()
        output, _ = child.process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(child.process.returncode, 0)
        self.assertEqual(output, accounts_ready.READY)


class AccountsPageTests(unittest.TestCase):
    review_root: Path = Path()
    reminder_state: Path = Path()

    @override
    def setUp(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        use_fixture_history(self, scratch)
        configuration = scratch / "config"
        self.review_root = scratch / "review"
        self.reminder_state = scratch / "login_sittings.json"
        staff_file = scratch / "staff.json"
        _ = staff_file.write_text(staff.StaffSnapshot(()).encode(), encoding="utf-8")
        _ = self.enterContext(patch.object(login_sittings, "reminder_state_path", return_value=self.reminder_state))
        _ = self.enterContext(patch.object(remote, "local_machine", return_value="natedev"))
        _ = self.enterContext(patch.object(machines, "sys", SimpleNamespace(platform="linux")))
        _ = self.enterContext(patch.object(usage_store, "store_file", return_value=scratch / "home" / "usage.json"))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=scratch / "moves.jsonl"))
        if self._testMethodName in (
            self.test_board_marks_selected_claude_group_lines_and_lists_the_claude_targets.__name__,
            self.test_workers_line_shows_the_selected_claude_target_in_the_next_cell.__name__,
            self.test_next_cells_show_first_targets_empty_groups_unselected_roles_and_unavailable_reads.__name__,
            self.test_saving_unchanged_legacy_workers_choice_keeps_the_queue_entry.__name__,
            self.test_dialog_edits_each_role_and_contains_the_keyboard_focus.__name__,
            self.test_dialog_posts_save_clear_and_hand_move_through_the_accounts_route.__name__,
            self.test_shared_move_form_previews_and_submits_accounts_and_profiles.__name__,
            self.test_live_astra_designer_appears_in_the_move_form_designer_column.__name__,
            self.test_move_form_separates_test_jobs_with_an_unreadable_claude_registry.__name__,
            self.test_accounts_move_form_keeps_a_test_worker_out_of_the_live_workers_line.__name__,
            self.test_document_jobs_show_local_counts_and_names_independently_of_the_peer.__name__,
            self.test_roles_shows_the_test_route_without_changing_live_rows.__name__,
            self.test_roles_shows_a_changed_test_route_before_sessions_move.__name__,
            self.test_codex_pair_keeps_its_test_worker_account.__name__,
            self.test_served_profile_dialog_uses_the_shared_account_frame.__name__,
            self.test_pilot_model_search_fits_the_next_dialog.__name__,
            self.test_pilot_account_selects_its_family_default.__name__,
            self.test_pilot_model_disables_incompatible_accounts.__name__,
            self.test_pilot_move_without_model_edit_keeps_the_account_request.__name__,
            self.test_queued_profile_row_shows_the_pending_reason.__name__,
            self.test_pilot_preview_lists_live_members_of_the_role.__name__,
            self.test_live_role_move_keeps_the_test_scope.__name__,
            self.test_worker_role_preview_lists_only_its_live_members.__name__,
            self.test_empty_pilot_roster_keeps_next_on_the_account_form.__name__,
            self.test_reopen_after_a_family_switch_reads_the_new_profile.__name__,
            self.test_changed_profile_submits_each_when_choice.__name__,
            self.test_a_lost_now_result_repeats_the_same_request.__name__,
            self.test_workers_next_schedules_a_test_group_profile_change.__name__,
            self.test_live_next_does_not_wait_for_pilot_data.__name__,
            self.test_default_accounts_render_includes_member_moves.__name__,
            self.test_live_member_move_on_the_normal_page.__name__,
            self.test_live_role_move_sends_the_profile_and_the_account.__name__,
        ):
            _ = write_accounts_console_config(configuration)
            _ = cast(object, self.enterContext(patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(scratch / "showrunners")})))
            _ = self.enterContext(patch.object(accounts_page, "active_faults", return_value=""))
            _ = self.enterContext(patch.object(github_unlock, "read_all", return_value=()))
            _ = self.enterContext(patch.object(login_sittings, "login_requests",
                return_value=login_sittings.LoginRequests((), login_sittings.NoLoginRequest())))
            _ = self.enterContext(patch.object(accounts, "roles_history_file", return_value=scratch / "roles.jsonl"))
        else:
            source_config = Path(__file__).resolve().parents[2] / "config"
            _ = copy_console_config_fixture(source_config, configuration)
            _ = write_config_fixture(configuration / "accounts.conf", ACCOUNT_SETTINGS + LOGIN_CARD_SETTINGS)
            _ = write_config_fixture(configuration / "console.conf", PAGE_STATUS_SETTINGS)
            _ = write_config_fixture(configuration / "review_links.conf", "page_refresh_seconds=15\naccounts_page_seconds=30\n")
        registry = configuration / "models.conf"
        _ = (configuration / "statusline.conf").write_text(
            "account.claude1=#af875f\naccount.claude2=#b294bb\naccount.codex2=#123456\nrole.unit-director=#d7af00\n"
            + "model.claude-opus-5-5=#e08a5c\n",
            encoding="utf-8")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(configuration), "REVIEW_LINKS_ROOT": str(self.review_root),
            "MODELS_CONFIG_FILE": str(registry), "STAFF_FILE": str(staff_file),
            "HOME": str(scratch / "fixture-home"), "AGENT_NOTES_DIR": str(scratch / "agents"),
        })))

    def write_login_notes(self, *labels: str) -> None:
        note_file.notes_dir().mkdir(exist_ok=True)
        for label in labels:
            _ = note_file.note_path(label).write_text(f"---\nlogin: {label}@example.invalid\n---\n", encoding="utf-8")

    def publish_rate_history(self, records: Iterable[Mapping[str, object]]) -> None:
        rows = list(records)
        path = run_out.READINGS_LOG
        _ = path.write_text("".join(json.dumps(dict(row)) + "\n" for row in rows), encoding="utf-8")
        run_out.publish_page_history(path, path.stat(), rows, AT, account_config=conf.read("accounts"))

    def test_page_reads_move_progress_above_accounts(self) -> None:
        move = move_progress_fixture()
        moves.write_move_progress(moves.TrackedMove(move, moves.own_claim_owner(), AT))
        with (patch.object(accounts, "read_status", return_value=sort_reading()),
              patch.object(shutdown_record, "active", return_value=False),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(staff, "row_activity", return_value=staff.RowAvailable())):
            page = accounts_page.page()
        self.assertLess(page.index(b'aria-label="Moves"'), page.index(b'aria-label="Accounts"'))
        self.assertIn(b"1 unit needs attention", page)
        self.assertNotIn(b"moved lfo", page)
        self.assertNotIn(b'<summary>Earlier moves</summary>', page)
        self.assertIn(b'<dialog id="accounts-moves-dialog"', page)
        self.assertLess(page.index(b'</main>'), page.index(b'<dialog id="accounts-moves-dialog"'))

    def test_moves_card_lists_ordinary_members_until_they_run(self) -> None:
        move = move_progress_fixture()
        queued = tuple(moves.MoveMemberProgress(moves.MoveMember(f"unit-{number}", f"Unit {number}"), moves.MoveQueued())
                       for number in range(1, 47))
        card = accounts_page.moves_board((replace(move, members=(move.members[1], *queued)),), AT, timezone.utc)
        self.assertIn("47 units", card)
        self.assertIn('data-move-stage="waiting">46</b> waiting', card)
        self.assertEqual(card.count("<tr>"), 2)
        self.assertIn("praxis", card)
        self.assertEqual(card.count('class="mv-name"'), 46)
        self.assertIn('<span class="mv-name">Unit 1</span>', card)
        started = replace(queued[0], state=move.members[0].state)
        special = replace(queued[1], member=moves.MoveMember("unit-2", "team/<alpha>"))
        updated = accounts_page.moves_board((replace(move, members=(started, special, *queued[2:])),), AT, timezone.utc)
        self.assertNotIn('>Unit 1</span>', updated)
        self.assertIn('>&lt;alpha&gt;</span>', updated)
        self.assertNotIn("<alpha>", updated)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required")
    def test_refresh_with_no_shown_time_shows_the_card_only_for_a_running_move_and_updates_the_dialog(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), f"{accounts_page.MOVES_SHOWN_AFTER_END_KEY}=0\n")
        move = move_progress_fixture()
        active = replace(move, members=move.members[2:])
        finished = replace(move, members=move.members[:1])
        next_move = replace(active, batch_id="e" * 32)
        histories = ((), (active,), (finished,), (next_move, finished))
        with (patch.object(accounts, "read_status", return_value=sort_reading()),
              patch.object(moves, "read_move_progress", side_effect=histories)):
            pages = [accounts_page.AccountsRender(accounts_page.page(), .1, AT.timestamp())
                     .with_recent_times((.1,)).decode() for _ in histories]
        setup = """<script>
const movePages=PAGES, realFetch=fetch;
let movePage=0;
window.fetch=(path,options)=>path===location.pathname
 ? Promise.resolve(new Response(movePages[movePage])) : realFetch(path,options);
</script>""".replace("PAGES", json.dumps(pages).replace("</", "<\\/"))
        probe = """<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const card=()=>document.querySelector('[data-accounts] .mv-card');
 const current=()=>card()?.querySelector('.mv-current');
 const earlier=()=>document.querySelector('#accounts-moves-dialog tbody[aria-label="Earlier moves"]');
 const running=()=>document.querySelector('#accounts-moves-dialog tbody[aria-label="Running moves"]');
 const refresh=index=>new Promise((resolve,reject)=>{
  movePage=index;
  const view=document.querySelector('[data-accounts]');
  const observer=new MutationObserver(()=>{
   if(view.isConnected) return;
   observer.disconnect();clearTimeout(deadline);resolve();
  });
  const deadline=setTimeout(()=>{observer.disconnect();reject(new Error('The page did not refresh.'));},4000);
  observer.observe(view.parentElement,{childList:true});
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 });
 try{
  check(!card() && !earlier(),'hide the Moves card when there are no moves');
  await refresh(1);
  check(card() && current() && !earlier(),'show progress for the first move');
  await refresh(2);
  check(!card() && earlier()?.rows.length===1,
   'remove the card and show the completed move in the Moves dialog');
  await refresh(3);
  check(current() && running()?.rows.length===1 && earlier()?.rows.length===1 &&
   running().closest('table')===earlier().closest('table'),'show the next move and keep the earlier one in the same table');
  await refresh(1);
  check(current() && !earlier(),'remove Earlier moves when its records are gone');
  await refresh(0);
  check(!card() && document.querySelector('.accounts-table [data-credit-account]'),'remove the empty card');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        page = pages[0].replace("</head>", setup + "</head>").replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required")
    def test_running_move_can_be_closed_and_reopened_from_the_live_dialog(self) -> None:
        move = replace(move_progress_fixture(), stop_allowed=True)
        request = moves.MoveMemberProgress(moves.MoveMember("units", "units"),
                                           moves.MemberWaiting(AT, "the quota check", "claude1"),
                                           moves.MoveMemberKind.REQUEST)
        waiting = replace(move, batch_id="e" * 32, members=(request,))
        reading = sort_reading()
        reading = replace(reading, rows=tuple(replace(row, login="") for row in reading.rows),
                          checked_at=AT + timedelta(minutes=2))
        second_moved = replace(move.members[3], state=move.members[0].state)
        running = replace(move, members=(*move.members[:3], second_moved))
        finished = replace(running, members=(*running.members[:2],
                                             replace(running.members[2], state=move.members[0].state), second_moved))
        _ = write_config_fixture(conf.path("review_links"), f"{accounts_page.MOVES_SHOWN_AFTER_END_KEY}=1\n")
        older = replace(finished, batch_id="f" * 32, ended_at=reading.checked_at - timedelta(seconds=57))
        newest = replace(finished, ended_at=reading.checked_at - timedelta(seconds=55))
        pages: list[bytes] = []
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(()))):
            for history in ((move,), (running,), (finished,), (waiting,), (older, newest)):
                with patch.object(moves, "read_move_progress", return_value=history):
                    pages.append(accounts_page.AccountsRender(accounts_page.page(), .1, reading.checked_at.timestamp())
                                 .with_recent_times((.1,)))
        initial = page_frame.with_owner(pages[0], "accounts", page_frame.NoShownOwner(), staff.StaffSnapshot(()),
                                        lambda: "", recipient=page_frame.OwnerNewItem.UNAVAILABLE,
                                        actions=accounts_page.page_actions()).decode()
        # Give only the countdown a local clock. The refresh still uses the browser timers.
        countdown = "function countDownMoves(card){"
        self.assertIn(countdown, initial)
        initial = initial.replace(countdown, countdown + "const {Date,setTimeout,clearTimeout}=moveClock;", 1)
        setup = r"""<script>
let moveClock=window;
const movePages=PAGES, realFetch=fetch;
let movePage=0, posts=0, reads=0;
window.fetch=(path,options)=>{
 if(path!==location.pathname) return realFetch(path,options);
 if(options?.method==='POST') posts++; else reads++;
 return Promise.resolve(new Response(movePages[movePage]));
};
</script>""".replace("PAGES", json.dumps([page.decode() for page in pages]).replace("</", "<\\/"))
        probe = """<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const card=()=>document.querySelector('[data-accounts] .mv-card');
 const icon=document.querySelector('[data-page-action="accounts-moves"]');
 const dialog=document.querySelector('#accounts-moves-dialog');
 const show=()=>dialog.querySelector('[data-show-move-progress]');
 const row=()=>show()?.closest('tr');
 const bar=()=>row()?.cells[3].querySelector('.mv-bar');
 const dot=()=>icon.hasAttribute('data-moves-running') && getComputedStyle(icon,'::after').width==='6px';
 const refresh=index=>new Promise((resolve,reject)=>{
  movePage=index;
  const view=document.querySelector('[data-accounts]');
  const observer=new MutationObserver(()=>{
   if(view.isConnected) return;
   observer.disconnect();clearTimeout(deadline);resolve();
  });
  const deadline=setTimeout(()=>{observer.disconnect();reject(new Error('The page did not refresh.'));},4000);
  observer.observe(view.parentElement,{childList:true});
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 });
 try{
  check(dot() && icon.title==='Moves: 1 running','Show the dot and the running count.');
  const close=card()?.querySelector('[data-close-move-progress]');
  check(close?.title==='Close','Show Close on the running card.');
  close?.click();
  check(card()?.hidden && dot(),'Hide the card and keep the move running.');
  icon.click();
  check(dialog.open && bar()?.getAttribute('aria-label')==='1 waiting, 1 stopping, 1 running, 1 not moved','Show the bar in the result cell.');
  check(row()?.cells[3].textContent?.includes('1 running'),'Show the count in the result cell.');
  check(row() && !row().querySelector('[data-clear-move]'),'Keep Clear off the running row.');
  check(row() && !row().querySelector('[data-stop-move]'),'Keep Stop move off the compact row.');
  await refresh(1);
  check(card()?.hidden && dot(),'Keep the card closed during a refresh.');
  check(bar()?.getAttribute('aria-label')==='1 stopping, 2 running, 1 not moved','Update the bar while the card is closed.');
  show()?.click();
  check(!dialog.open && card()?.hidden===false,'Show opens the full card.');
  check(card()?.querySelector('[data-stop-move="units"]')?.textContent==='Stop move','Show Stop move on the full card.');
  check(card()?.querySelector('.mv-bar')?.getAttribute('aria-label')==='1 stopping, 2 running, 1 not moved','Show the same progress in the card.');
  icon.click();
  await refresh(2);
  check(dialog.open && !dot() && icon.title==='Moves','Remove the dot when the move ends.');
  const result=dialog.querySelector('tr[data-move-row]');
  check(!show() && !result?.querySelector('.mv-bar') && result?.querySelector('[data-clear-move]'),
   'Show the normal result and Clear when the move ends.');
  check(result?.cells[3].textContent?.includes('3 running'),'Show the completed move count.');
  await refresh(3);
  const waitText='Waits for the quota check to end.';
  check(row()?.cells[3].textContent?.includes(waitText),'Show the wait in the running row.');
  check(row() && !bar() && !row().cells[3].querySelector('.mv-count,[data-move-stage]'),'Omit the count while the move waits.');
  check(show()?.textContent==='Show','Keep Show available while the move waits.');
  show()?.click();
  check(!dialog.open && card()?.hidden===false && card().textContent.includes(waitText),'Show opens the waiting card.');
  check(posts===0,'Close and Show send no move command.');
  let now=CHECKED,timer;
  moveClock={
   Date:{now:()=>now},
   setTimeout(run,delay){
    timer={run,due:now+delay};
    return timer;
   },
   clearTimeout(id){if(id===timer) timer=undefined;}
  };
  function advance(ms){
   now+=ms;
   if(!timer || timer.due>now) throw new Error('No countdown update was due.');
   const {run}=timer;
   timer=undefined;
   run();
  }
  await refresh(4);
  const clocks=()=>[...document.querySelectorAll('[data-accounts] .mv-away b')].map(b=>b.textContent);
  const before=reads;
  check(clocks().join()==='0:05,0:03','Use the two end times.');
  advance(1000);
  check(clocks().join()==='0:04,0:02','Update both clocks after one second.');
  // A stalled browser runs one late callback for the two seconds.
  advance(2000);
  check(clocks().length===1 && clocks()[0]==='0:02','Remove only the earlier result.');
  advance(1000);
  check(clocks().join()==='0:01','Keep the last result until its end time.');
  advance(1000);
  check(!card(),'Remove the card when the last move expires.');
  check(reads===before,'Count down and remove both results without a page read.');
  await refresh(4);
  check(!card(),'Ignore expired results from an old render.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>""".replace("CHECKED", str(int(reading.checked_at.timestamp() * 1000)))
        page = initial.replace("</head>", setup + "</head>").replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def test_moves_page_hides_retry_on_the_target_or_while_an_operation_holds_the_member(self) -> None:
        from scripts.agents import inventory

        write_machine_config(Path(os.environ["CONF_DIR"]))
        move = move_progress_fixture()
        identity = "c278a59b-8f28-4b73-9e28-32dbfca17648"
        failed = replace(move.members[1], member=moves.MoveMember(identity, "praxis"))
        move = replace(move, members=(move.members[0], failed, *move.members[2:]))
        retried_at = AT + timedelta(minutes=2)
        moved = replace(failed, state=moves.MemberMoved(retried_at, timedelta(seconds=1), target="claude1"))
        retry = moves.MoveProgress("e" * 32, "sessions", "claude1", "", moves.MoveInitiator.CONSOLE, retried_at, (moved,))
        no_sessions: frozenset[tuple[str, str]] = frozenset()
        eligible = (no_sessions, staff.RowAvailable(), False, False, True)
        succeeded = (no_sessions, staff.RowAvailable(), False, True, False)
        source_session = frozenset({(identity, "claude2")})
        cases: tuple[tuple[frozenset[tuple[str, str]], staff.RowAvailable | staff.RowBusy, bool, bool, bool], ...] = (
            eligible,
            (source_session, staff.RowAvailable(), False, False, True),
            (source_session, staff.RowBusy(), False, False, False),
            (frozenset({(identity, "claude1")}), staff.RowAvailable(), False, False, False),
            (frozenset(), staff.RowBusy(), False, False, False),
            (frozenset(), staff.RowAvailable(), True, False, False),
            succeeded,
        )
        for machine, machine_cases in (("", cases), ("Nates-MacBook-Pro-2023", (eligible, succeeded))):
            progress = replace(move, machine=machine)
            for sessions, activity, claimed, retried, visible in machine_cases:
                history = (replace(retry, machine=machine), progress) if retried else (progress,)
                reading = replace(sort_reading(), checked_at=retried_at, live_claude_accounts=sessions)
                with (self.subTest(machine=machine, sessions=sessions, activity=activity, claimed=claimed,
                                   retried=retried),
                      patch.object(accounts, "read_status", return_value=reading),
                      patch.object(role_map, "ssh_role_map", side_effect=AssertionError("The page used SSH.")) as ssh,
                      patch.object(inventory, "listing", side_effect=AssertionError("second session scan")),
                      patch.object(shutdown_record, "active", return_value=False),
                      patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
                      patch.object(staff, "row_activity", return_value=activity),
                      patch.object(moves, "move_holds_session", return_value=claimed),
                      patch.object(moves, "read_move_progress", return_value=history)):
                    page = accounts_page.page()
                    ssh.assert_not_called()
                    rows = [match.group() for match in re.finditer(rb'<tr><td class="left">praxis</td>.*?</tr>', page)]
                    for row in rows:
                        self.assertNotIn(b"The retry did not start.", row)
                        self.assertNotIn(b"Try again", row)
                    self.assertEqual(b"Move praxis again</button>" in page, visible)
                    attention = (not sessions or sessions == source_session) and not retried
                    self.assertEqual(bool(rows), attention)
                    if sessions == source_session:
                        self.assertIn(b"Not moved.</strong> Runs on claude2.", page)
                    elif attention:
                        self.assertIn(b"Did not start.</strong> The session did not become ready.", page)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required")
    def test_stop_posts_the_group_and_waits_for_the_drain(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "group_stop_drain_seconds=63\n")
        _ = write_config_fixture(conf.path("review_links"), "page_request_timeout_seconds=17\n")
        batches = ("a" * 32, "b" * 32)
        original = move_progress_fixture()
        for batch in batches:
            progress = replace(original, batch_id=batch, selection_id=batch, stop_allowed=True)
            moves.write_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), AT))
        with (patch.object(accounts, "read_status", return_value=sort_reading()),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(staff, "row_activity", return_value=staff.RowAvailable())):
            page = accounts_page.page().decode()
        setup = """<script>
const realFetch=fetch, realTimeout=AbortSignal.timeout, realAny=AbortSignal.any, deadlines=new WeakMap();
const posts=[];
// The page joins the time limit and its close signal. The shortest limit ends the request.
AbortSignal.any=signals=>{
 const joined=realAny.call(AbortSignal,signals);
 deadlines.set(joined,Math.min(...signals.map(signal=>deadlines.get(signal) ?? Infinity)));
 return joined;
};
AbortSignal.timeout=milliseconds=>{
 const signal=realTimeout.call(AbortSignal,milliseconds);
 deadlines.set(signal,milliseconds);
 return signal;
};
window.fetch=(path,options)=>{
 const response=realFetch(path,options);
 if(path===location.pathname && options?.method==='POST'){
  posts.push([Object.fromEntries(new URLSearchParams(options.body)),deadlines.get(options.signal),response]);
 }
 return response;
};
</script>"""
        probe = """<script>
(async()=>{
 const failures=[];
 try{
  const stop=document.querySelector('[data-stop-move]');
  stop.click();
  if(!stop.hidden) failures.push('Stop must leave at the press.');
  const [form,deadline,response]=posts[0];
  if(posts.length!==1 || JSON.stringify(form)!=='{"clear_moves":"stop/units"}') failures.push(form);
  if(deadline!==80000) failures.push(['Stop timeout',deadline]);
  if(!(await response).ok) failures.push('The server refused Stop.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        page = page.replace("</head>", setup + "</head>").replace("</body>", probe + "</body>")
        self.review_root.mkdir()
        staff_file = self.review_root.parent / "staff.json"
        _ = staff_file.write_text('{"schema":2,"rows":[]}', encoding="utf-8")
        with (patch.dict(os.environ, {"STAFF_FILE": str(staff_file)}),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(moves, "group_batch_live", return_value=False),
              patch.object(accounts, "stop_group_move", wraps=accounts.stop_group_move) as stop,
              started_review_server(("127.0.0.1", 0), self.review_root) as server):
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            worker.start()

            def post_page(body: bytes) -> tuple[int, bytes]:
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
                try:
                    connection.request("POST", accounts_page.PAGE_PATH, body, {
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Origin": f"http://127.0.0.1:{server.server_port}",
                    })
                    response = connection.getresponse()
                    return response.status, response.read()
                finally:
                    connection.close()

            try:
                self.assertEqual(firefox_probe_results(page.encode(), post_page=post_page), [[]])
            finally:
                server.shutdown()
                worker.join(TEST_HANG_GUARD_SECS)

        stop.assert_called_once_with("units")
        for batch in batches:
            self.assertIsInstance(moves.read_tracked_move(batch).progress.stopped, moves.StoppedGroupMove)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required")
    def test_the_next_page_shows_the_refusal_of_a_session_action_one_time(self) -> None:
        with (patch.object(accounts, "read_status", return_value=sort_reading()),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(()))):
            page = accounts_page.page().decode()
        cases = (("group=units&move_now=claude2", accounts_page.MOVE_NOT_STARTED),
                 ("clear_moves=stop%2Funits", accounts_page.UNFINISHED_ACTION),
                 ("clear_moves=back%2F" + "b" * 32, accounts_page.UNFINISHED_ACTION),
                 ("retry_move=" + "b" * 32 + "&member=fixture", accounts_page.UNFINISHED_ACTION))
        for body, reason in cases:
            with self.subTest(body=body):
                setup = """<script>
const realFetch=fetch, reports=[];
window.fetch=(path,options)=>{if(path===REPORT_PATH) reports.push(options.body.get('reason'));return new Promise(()=>{});};
localStorage.setItem('console-refused:'+'a'.repeat(24),JSON.stringify({path:location.pathname,body:BODY,
 reply:{status:409,headers:{'Content-Type':'application/json'},body:JSON.stringify({reason:REASON,fault:true})}}));
</script>""".replace("BODY", json.dumps(body)).replace("REASON", json.dumps(reason)).replace(
                    "REPORT_PATH", json.dumps(page_frame.PAGE_SAVE_REPORT_PATH))
                probe = """<script>
(async()=>{
 const line=document.querySelector('[data-color-save-error]');
 for(const end=performance.now()+5000;line.hidden && performance.now()<end;) await new Promise(resolve=>setTimeout(resolve,20));
 const kept=Object.keys(localStorage).filter(key=>key.startsWith('console-refused:'));
 await realFetch('/results',{method:'POST',body:JSON.stringify([line.textContent,kept,reports])});
})();</script>"""
                shown = page.replace("</head>", setup + "</head>").replace("</body>", probe + "</body>")
                self.assertEqual(firefox_probe_results(shown.encode()), [[reason, [], [reason]]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required")
    def test_a_refused_stop_or_clear_brings_the_action_back(self) -> None:
        running = replace(move_progress_fixture(), batch_id="a" * 32, selection_id="a" * 32, stop_allowed=True)
        ended = replace(running, batch_id="c" * 32, selection_id="c" * 32, members=(running.members[1],))
        setup = """<script>
const realFetch=fetch, answers=[], posts=[], reports=[];
window.fetch=(path,options)=>String(path).endsWith('/confirm') ? Promise.resolve(Response.json({}))
 : path===REPORT_PATH ? (reports.push(Object.fromEntries(options.body)),Promise.resolve(Response.json({})))
 : options?.method==='POST' ? new Promise((resolve,reject)=>{
  posts.push([String(options.body),new Headers(options.headers).get(REQUEST_HEADER)]);
  answers.push({resolve,reject});
 }) : new Promise(()=>{});
</script>""".replace("REQUEST_HEADER", json.dumps(send_hold.REQUEST_HEADER)).replace(
            "REPORT_PATH", json.dumps(page_frame.PAGE_SAVE_REPORT_PATH))
        start = """<script>
(async()=>{
 const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>setTimeout(resolve,0))));
 const until=async done=>{for(const end=performance.now()+5000;!done() && performance.now()<end;) await paint();await paint();};
 const answer=(reply,status=200)=>answers.shift().resolve(Response.json(reply,{status}));
 const reported=(outcome,reason,name)=>{
  const sent=reports.splice(0);
  check(sent.length===1 && sent[0].outcome===outcome && sent[0].reason===reason,name+' sends one report: '+JSON.stringify(sent));
 };
 const fault=()=>JSON.parse(localStorage.getItem('console-account-command-fault'));
 // The page waits before it repeats a request. The test ends that wait.
 const repeated=()=>until(()=>{saveOutbox.resume();return answers.length;});
 const lostTwice=async(button,line,name)=>{
  posts.length=0;button.click();await until(()=>answers.length);
  answers.shift().resolve(new Response('fixture bad JSON',{headers:{'Content-Type':'application/json'}}));await repeated();
  answers.shift().reject(new TypeError('fixture network error'));await repeated();
  check(button.hidden && line.hidden && posts.length===3 && posts[0][1] &&
   posts.every(post=>JSON.stringify(post)===JSON.stringify(posts[0])),name+' repeats the same request and shows no failure');
 };
 try{"""
        end = """
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        stop = """
  const stop=document.querySelector('[data-stop-move]');
  stop.click();
  check(stop.hidden,'Stop leaves at the press');
  const line=document.querySelector('[data-color-save-error]');
  answer({reason:'Fixture refusal.'},400);await until(()=>!stop.hidden);
  check(!stop.hidden,'a refused Stop brings the button back');
  check(line.textContent==='Fixture refusal.','a refused Stop shows the reason');
  check(!reports.length && !fault(),'a refused Stop sends no report');
  stop.click();
  answer({reason:'Stop failed.',fault:true},409);await until(()=>!stop.hidden);
  check(line.textContent==='Stop failed.','a failed Stop shows its reason');
  reported('failed','Stop failed.','a failed Stop');
  check(fault()?.reason==='Stop failed.' && fault()?.sent,'Stop keeps the fault until a Stop works');
  await lostTwice(stop,line,'Stop');
  check(!reports.length,'a lost Stop sends no report');
  answer({reason:'UNFINISHED',fault:true},409);await until(()=>!stop.hidden);
  check(line.textContent==='UNFINISHED' && !line.hidden,'a Stop that the server did not finish shows the reason');
  reported('failed','UNFINISHED','an unfinished Stop');
  stop.click();answer({state:'saved'});await until(()=>reports.length);
  reported('saved','','a good Stop');
  check(!fault(),'a good Stop clears the fault');""".replace(
            "UNFINISHED", accounts_page.UNFINISHED_ACTION)
        clear = """
  const row=()=>document.querySelector('[data-moves-history] [data-move-row="BATCH"]');
  row().querySelector('[data-clear-move]').click();
  check(!row(),'Clear removes the move at the press');
  answer({reason:'Fixture refusal.'},400);await until(row);
  check(row(),'a refused Clear puts the move back');
  check(document.getElementById('moves-clear-failure').textContent==='Fixture refusal.',
   'a refused Clear shows the reason');""".replace("BATCH", ended.batch_id)
        stopped = replace(running, batch_id="b" * 32, selection_id="b" * 32, stop_allowed=False,
                          members=tuple(replace(row, state=moves.MemberMoved(AT, timedelta(), "start", "claude5"))
                                        for row in running.members),
                          stopped=moves.StoppedGroupMove("claude6", AT, restored=True, restored_account="claude6"))
        move_back = """
  const button=document.querySelector('#accounts-moves-dialog [data-move-back]');
  const line=document.getElementById('moves-clear-failure');
  await lostTwice(button,line,'Move back');
  answer({reason:'Move back failed.',fault:true},409);await until(()=>!button.hidden);
  check(line.textContent==='Move back failed.','a failed Move back shows its reason');
  reported('failed','Move back failed.','a failed Move back');"""
        for tracked, steps in ((moves.TrackedMove(running, moves.own_claim_owner(), AT), stop),
                               (moves.TrackedMove(stopped, moves.own_claim_owner(), AT, ended=AT), move_back),
                               (moves.TrackedMove(ended, moves.own_claim_owner(), AT, ended=AT), clear)):
            moves.write_move_progress(tracked)
            with (patch.object(accounts, "read_status", return_value=sort_reading()),
                  patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
                  patch.object(staff, "row_activity", return_value=staff.RowAvailable())):
                page = accounts_page.page().decode()
            _ = moves.clear_moves(None)
            page = page.replace("</head>", setup + "</head>").replace("</body>", start + steps + end + "</body>")
            self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def test_move_again_uses_the_batch_machine(self) -> None:
        write_machine_config(Path(os.environ["CONF_DIR"]))
        move = move_progress_fixture()
        member = "c278a59b-8f28-4b73-9e28-32dbfca17648"
        failed = replace(move.members[1], member=moves.MoveMember(member, "praxis"))
        move = replace(move, members=(move.members[0], failed, *move.members[2:]))
        arguments = ["batch", "--target", "claude1", "--user-command", "--why", "retry account move", "--", member]
        peer = accounts.LocalRoleSessions({}, {}, (), (), (), False, frozenset())
        for machine in ("", "Nates-MacBook-Pro-2023"):
            with self.subTest(machine=machine):
                progress = replace(move, machine=machine)
                moves.write_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), AT, ended=AT))
                with (patch.object(role_map, "ssh_role_map", return_value="") as ssh,
                      patch.object(accounts, "_move_machine", return_value=role_map.ROLE_MAP_HOST),
                      patch.object(accounts, "_read_local_role_sessions", return_value=peer),
                      patch.object(machines, "this_machine", return_value=role_map.ROLE_MAP_HOST) as this_machine,
                      patch.object(shutdown_record, "active", return_value=False),
                      patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
                      patch.object(staff, "row_activity", return_value=staff.RowAvailable()),
                      patch.object(stop_resume, "_detach") as detach):
                    self.assertEqual(serve.retry_account_move(move.batch_id, member), accounts_page.Saved())
                    if machine:
                        command = ("group-move-retry-start", move.batch_id, member)
                        ssh.assert_called_once_with(command, machine="mac")
                        detach.assert_not_called()
                        this_machine.return_value = "mac"
                        self.assertEqual(accounts.main(list(command)), 0)
                        ssh.assert_called_once_with(command, machine="mac")
                    else:
                        ssh.assert_not_called()
                    detach.assert_called_once_with(arguments, "move", initiator=moves.MoveInitiator.CONSOLE)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required")
    def test_retry_posts_one_batch_member_and_refresh_keeps_move_details_open(self) -> None:
        write_machine_config(Path(os.environ["CONF_DIR"]))
        move = move_progress_fixture()
        identity = "c278a59b-8f28-4b73-9e28-32dbfca17648"
        failed = replace(move.members[1], member=moves.MoveMember(identity, "praxis"))
        move = replace(move, members=(move.members[0], failed, *move.members[2:]))
        moves.write_move_progress(moves.TrackedMove(move, moves.own_claim_owner(), AT))
        mac_identity = "1896cb3a-2269-4f97-86b0-ce85ff82a92a"
        mac_failed = replace(failed, member=moves.MoveMember(mac_identity, "Mac fixture"))
        mac_move = replace(move, batch_id="c" * 32, machine="Nates-MacBook-Pro-2023", members=(mac_failed,),
                           started=AT - timedelta(minutes=1))
        moves.write_move_progress(moves.TrackedMove(mac_move, moves.own_claim_owner(), AT, ended=AT))
        with (patch.object(accounts, "read_status", return_value=sort_reading()),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("The page used SSH.")),
              patch.object(shutdown_record, "active", return_value=False),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(staff, "row_activity", return_value=staff.RowAvailable())):
            page = accounts_page.page().decode()
        setup = """<script>
const realMoveFetch=fetch, retryPosts=[], reports=[];
let completeRetry, retryError;
window.fetch=(path,options)=>{
 if(String(path).endsWith('/confirm')) return Promise.resolve(Response.json({}));
 if(path===REPORT_PATH){reports.push(options.body.get('reason'));return Promise.resolve(Response.json({}));}
 if(options?.method==='POST' && path===location.pathname){
  if(retryError) return retryError(options);
  retryPosts.push(Object.fromEntries(new URLSearchParams(options.body)));
  const response=realMoveFetch(path,options);
  return new Promise(resolve=>{completeRetry=()=>resolve(response);});
 }
 return realMoveFetch(path,options);
};
</script>""".replace("REPORT_PATH", json.dumps(page_frame.PAGE_SAVE_REPORT_PATH))
        probe = """<script>
(async()=>{
 const failures=[];
 const check=(good,meaning)=>{if(!good) failures.push(meaning);};
 const details=()=>document.querySelector('.mv-attention');
 const before=details();
 const dialog=document.querySelector('#accounts-moves-dialog');
 before.open=true;
 const button=document.querySelector('[data-retry-move]');
 button.click();
 button.click();
 check(button.hidden && retryPosts.length===1,'the retry leaves at the press and sends one request');
 check(retryPosts[0]?.retry_move===before.dataset.moveDetails &&
       retryPosts[0]?.member===button.dataset.moveMember,'post the batch and the failed member');
 const refreshed=new Promise((resolve,reject)=>{
  const observer=new MutationObserver(()=>{if(details()!==before){observer.disconnect();resolve();}});
  observer.observe(document.querySelector('main'),{childList:true});
  setTimeout(()=>{observer.disconnect();reject(new Error('The page did not refresh.'));},4000);
 });
 completeRetry?.();
 try{
  await refreshed;
  check(details().open,'keep the units that need attention open');
  const notice=document.querySelector('[data-color-save-error]');
  check(notice.hidden,'the server accepts the retry');
  const retryMessage=(retry=document.querySelector('[data-retry-move]'))=>new Promise(resolve=>{
   const observer=new MutationObserver(()=>{
    if(!retry.hidden){observer.disconnect();resolve(notice.textContent);}
   });
   observer.observe(retry,{attributes:true,attributeFilter:['hidden']});
   retry.click();
  });
  dialog.showModal();
  const macRetry=dialog.querySelector('[data-retry-move="MAC_BATCH"]');
  const macMessage=new Promise(resolve=>{
   const observer=new MutationObserver(()=>{
    if(!macRetry.hidden){
     observer.disconnect();resolve(dialog.querySelector('#moves-clear-failure').textContent);
    }
   });
   observer.observe(macRetry,{attributes:true,attributeFilter:['hidden']});
   macRetry.click();
  });
  completeRetry?.();
  check(await macMessage==='The member is already on the destination account.','show the Mac refusal');
  dialog.close();
  const refusal='The retry did not start. Try again.';
  check(!reports.length,'a refused retry sends no fault report');
  retryError=()=>Promise.resolve(Response.json({reason:refusal,fault:true},{status:409}));
  check(await retryMessage()===refusal,'show the retry failure text');
  check(JSON.stringify(reports.splice(0))===JSON.stringify([refusal]),'a failed retry sends one fault report');
  retryError=()=>Promise.resolve(Response.json({reason:'Fixture private diagnostic.'},{status:400}));
  check(await retryMessage()===refusal,'use the same text for an unexpected JSON reason');
  check(!reports.length,'an unexpected refusal sends no fault report');
  retryError=()=>Promise.resolve(Response.json({reason:'Fixture private diagnostic.'}));
  check(await retryMessage()===refusal,'show the failure when a successful HTTP response lacks a state');
  retryError=()=>Promise.resolve(Response.json({state:'queued'}));
  check(await retryMessage()===refusal,'show the failure when the state is not saved');
  const sent=[], shown=[];
  retryError=options=>{
   sent.push(String(options.body)+new Headers(options.headers).get(REQUEST_HEADER));
   shown.push(!notice.hidden);
   return sent.length===1 ? Promise.resolve(new Response('fixture bad JSON',{headers:{'Content-Type':'application/json'}}))
    : sent.length===2 ? Promise.reject(new TypeError('fixture network failure'))
    : Promise.resolve(Response.json({reason:UNFINISHED,fault:true},{status:409}));
  };
  reports.length=0;
  // The page waits before it repeats a request. The test ends that wait.
  const resume=setInterval(()=>saveOutbox.resume(),20);
  check(await retryMessage()===UNFINISHED,'show that the server did not finish the retry');
  clearInterval(resume);
  check(sent.length===3 && new Set(sent).size===1 && !sent[0].endsWith('null') && !shown.includes(true),
   'a lost retry reply shows no failure and the page repeats the same request');
  check(JSON.stringify(reports)===JSON.stringify([UNFINISHED]),'an unfinished retry sends one fault report');
 }catch(error){failures.push(String(error));}
 await realMoveFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""".replace("MAC_BATCH", mac_move.batch_id).replace(
            "REQUEST_HEADER", json.dumps(send_hold.REQUEST_HEADER)).replace(
            "UNFINISHED", json.dumps(accounts_page.UNFINISHED_ACTION))
        page = page.replace("</head>", setup + "</head>").replace("</body>", probe + "</body>")
        self.review_root.mkdir()
        fixture = self.review_root.parent
        staff_file = fixture / "staff.json"
        _ = staff_file.write_text('{"schema":2,"rows":[]}', encoding="utf-8")

        def mac_retry(arguments: tuple[str, ...], *, machine: str) -> str:
            self.assertEqual(machine, "mac")
            self.assertEqual(arguments, ("group-move-retry-start", mac_move.batch_id, mac_identity))
            observed = accounts.LocalRoleSessions({}, {}, (), (), (), False, frozenset(),
                                                  live_claude_accounts=frozenset({(mac_identity, "claude1")}))
            output, errors = StringIO(), StringIO()
            with (patch.object(machines, "this_machine", return_value="mac"),
                  patch.object(accounts, "_read_local_role_sessions", return_value=observed),
                  redirect_stdout(output), redirect_stderr(errors)):
                code = accounts.main(list(arguments))
            if code:
                raise role_map.RemoteCommandRefused(errors.getvalue().splitlines()[-1])
            return output.getvalue()

        with (patch.dict(os.environ, {"STAFF_FILE": str(staff_file)}),
              patch.object(role_map, "ssh_role_map", side_effect=mac_retry) as ssh,
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(stop_resume, "shutdown_state_root", return_value=fixture / "shutdown"),
              patch.object(stop_resume, "_detach", return_value=fixture / "move.log") as detach,
              started_review_server(("127.0.0.1", 0), self.review_root) as server):
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            worker.start()

            def post_page(body: bytes) -> tuple[int, bytes]:
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
                try:
                    connection.request("POST", accounts_page.PAGE_PATH, body, {
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Origin": f"http://127.0.0.1:{server.server_port}",
                    })
                    response = connection.getresponse()
                    return response.status, response.read()
                finally:
                    connection.close()

            try:
                self.assertEqual(firefox_probe_results(page.encode(), post_page=post_page), [[]])
            finally:
                server.shutdown()
                worker.join(TEST_HANG_GUARD_SECS)
            ssh.assert_called_once_with(("group-move-retry-start", mac_move.batch_id, mac_identity), machine="mac")
            detach.assert_called_once_with(
                ["batch", "--target", "claude1", "--user-command", "--why", "retry account move", "--", identity],
                "move", initiator=moves.MoveInitiator.CONSOLE)

    def login_card_reading(self) -> accounts.StatusReading:
        urgent = login_sittings.LoginEnd("natedev", "claude2", AT + timedelta(days=1, hours=2))
        warning = login_sittings.LoginEnd("natedev", "claude1", AT + timedelta(days=2))
        default = login_sittings.LoginEnd("natedev", "claude5", AT + timedelta(days=6))
        legacy = {"machine": "mac", "label": "claude3", "login_ends_at": (AT + timedelta(days=9)).isoformat()}
        login_sittings.save_state(self.reminder_state, login_sittings.ReminderState(
            sitting=AT, named={default, warning, urgent}))
        saved = cast(dict[str, object], json.loads(self.reminder_state.read_text(encoding="utf-8")))
        cast(list[object], saved["named"]).append(legacy)
        saved["peer"] = [legacy]
        _ = self.reminder_state.write_text(json.dumps(saved), encoding="utf-8")
        rows = (
            replace(status_row("claude3"), login_ends_at=agent_accounts.LoginEndKnown(AT + timedelta(days=10))),
            *(replace(status_row(end.account), login_ends_at=agent_accounts.LoginEndKnown(end.at))
              for end in (warning, urgent, default)),
        )
        return accounts.StatusReading(rows, (), (), ZoneInfo("America/Los_Angeles"), AT)

    def test_login_card_shows_reported_dates_in_end_order_and_the_following_request(self) -> None:
        reading = self.login_card_reading()
        with (patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(accounts, "read_status", return_value=reading) as status):
            page = accounts_page.page().decode()
        start = page.index('<h2>Logins</h2>')
        card = page[start:page.index("</section>", start)]
        self.assertLess(start, page.index('<h2>Accounts</h2>'))
        self.assertEqual(re.findall(r'<th class="left" scope="col">(.*?)</th>', card),
                         ["account", "machine", "login ends", "action"])
        self.assertEqual(re.findall(r'</span></td><td class="left">([^<]+)</td><td class="left"><time ', card),
                         ["natedev", "natedev", "natedev"])
        self.assertEqual(re.findall(r'/login in a [^<]+', card), [
            "/login in a claude2 session",
            "/login in a claude1 session",
            "/login in a claude5 session",
        ])
        self.assertIn('style="color:#b294bb" data-color-text="account.claude2">claude2</span>', card)
        self.assertIn('Next request: claude3, Fri 11-20', card)
        self.assertNotIn("fixture@example.invalid", card)
        self.assertIn('<button type="button" data-read-logins data-login-read-timeout-ms="30000">Read now</button>', card)
        status.assert_called_once_with(source=accounts.AccountsPageUsage(), include_models=True,
                                       include_upcoming_move_lines=False, account_config=ANY)

    def test_login_card_uses_configured_tones_and_the_user_zone(self) -> None:
        reading = self.login_card_reading()
        with patch.object(remote, "local_machine", return_value="natedev"):
            card = accounts_page.logins_board(reading)
        self.assertEqual(re.findall(r'<time datetime="[^"]+"><span class="([^"]+)">([^<]+)</span>', card), [
            ("error", "Mon 11-16 09:00 PST"),
            ("warning", "Tue 11-17 07:00 PST"),
            ("default", "Sat 11-21 07:00 PST"),
        ])

    def test_login_card_removes_only_the_account_date_that_changes(self) -> None:
        reading = self.login_card_reading()
        original = self.reminder_state.read_bytes()
        for days in (1, 30):
            with self.subTest(days=days):
                changed = replace(reading.rows[1], login_ends_at=agent_accounts.LoginEndKnown(AT + timedelta(days=days)))
                card = accounts_page.logins_board(replace(reading, rows=(reading.rows[0], changed, *reading.rows[2:])))
                self.assertNotIn("/login in a claude1 session", card)
                self.assertIn("/login in a claude2 session", card)
                self.assertIn("/login in a claude5 session", card)
        self.assertEqual(self.reminder_state.read_bytes(), original)

    def test_login_card_is_hidden_when_no_login_is_due(self) -> None:
        reading = accounts.StatusReading((), (), (), timezone.utc, AT)
        self.assertEqual(accounts_page.logins_board(reading), "")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required")
    def test_read_now_leaves_at_the_press_shows_failures_and_removes_the_empty_card(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "page_refresh_seconds=15\naccounts_page_seconds=2.5\n")
        reading = self.login_card_reading()
        with patch.object(accounts, "read_status", return_value=reading):
            page = accounts_page.page().decode()
            login_sittings.save_state(self.reminder_state, login_sittings.ReminderState(sitting=AT))
            after = accounts_page.page().decode()
        setup = f"""<script>
const realFetch=window.fetch.bind(window), requests=[];
const after={json.dumps(after).replace("<", "\\u003c")};
window.fetch=(url,options)=>{{
 if(url!==location.pathname) return realFetch(url,options);
 if(options?.method==='POST') return new Promise(reply=>{{
  requests.push({{reply,signal:options.signal,body:new URLSearchParams(options.body).toString()}});
 }});
 return Promise.resolve({{ok:true,text:async()=>after}});
}};
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 try{
  const button=document.querySelector('[data-read-logins]');
  const message=document.querySelector('[data-login-read-error]');
  const rows=document.querySelector('.lg-card tbody').textContent;
  button.focus();button.click();button.dispatchEvent(new MouseEvent('click',{bubbles:true}));
  check(button.hidden && requests.length===1,'Read now leaves at the press and starts one read.');
  check(requests[0].body==='read_logins=now','The read uses the Accounts POST.');
  requests[0].reply({ok:false,json:async()=>({reason:'The login dates could not be read.'})});
  await paint();
  check(!button.hidden && !message.hidden,'A failed read brings the button back and shows a message.');
  check(message.textContent==='The login dates could not be read.','The card shows one short message.');
  check(document.querySelector('.lg-card tbody').textContent===rows,'A failed read keeps the rows.');
  const timeout=AbortSignal.timeout, deadline=new AbortController();
  let timeoutMs;
  AbortSignal.timeout=ms=>{timeoutMs=ms;return deadline.signal;};
  try{button.click();}finally{AbortSignal.timeout=timeout;}
  check(timeoutMs===2500,'The deadline uses the configured Accounts page limit.');
  const pending=requests[1];
  check(pending.signal===deadline.signal,'The POST uses the deadline signal.');
  pending.reply({ok:true,json:()=>new Promise((resolve,reject)=>{
   pending.signal.addEventListener('abort',()=>reject(pending.signal.reason),{once:true});
  })});
  await paint();
  check(button.hidden && message.hidden,'The button stays away while the body is pending.');
  deadline.abort(new DOMException('Deadline','TimeoutError'));
  await paint();
  check(!button.hidden && !message.hidden,'The deadline brings the button back and shows a message.');
  check(message.textContent==='The read timed out. Try again.','The deadline shows one retry message.');
  button.click();
  requests[2].reply({ok:true,json:async()=>({state:'saved'})});
  await paint();
  check(!document.querySelector('.lg-card'),'A successful read removes the empty card.');
  check(document.querySelector('.accounts-table'),'The Accounts table stays on the page.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        page = page.replace("</head>", setup + "</head>").replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def test_login_card_shows_safety_before_the_next_sitting(self) -> None:
        reading = self.login_card_reading()
        for ends_in, requests_on in ((2, "Sun 11-15"), (5, "Tue 11-17")):
            with self.subTest(ends_in=ends_in):
                row = replace(status_row("claude4"), login_ends_at=agent_accounts.LoginEndKnown(AT + timedelta(days=ends_in)))
                card = accounts_page.logins_board(replace(reading, rows=(*reading.rows, row)))
                self.assertIn(f"Next request: claude4, {requests_on}", card)

    def test_login_card_uses_account_label_fallback_for_missing_and_invalid_colors(self) -> None:
        reading = self.login_card_reading()
        with patch.object(account_colors, "role_colors", return_value={"account.claude2": "invalid"}):
            card = accounts_page.logins_board(reading)
        self.assertIn('<span class="default bold">claude1</span>', card)
        self.assertIn('<span class="default bold">claude2</span>', card)
        self.assertNotIn("data-color-text", card)

    def test_mac_login_card_is_hidden_without_reading_reminder_state(self) -> None:
        reading = self.login_card_reading()
        with (patch.object(remote, "local_machine", return_value="fixture-mac-host"),
              patch.object(machines, "sys", SimpleNamespace(platform="darwin")),
              patch.object(login_sittings, "load_state") as load):
            self.assertEqual(accounts_page.logins_board(reading), "")
        load.assert_not_called()

    def test_page_reads_quota_clear_state_from_the_fixture_root(self) -> None:
        reading = accounts.StatusReading((replace(status_row("claude1"), weekly_left_percent=4),),
                                         (), (), timezone.utc, AT)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts_page, "cleared_quotas", return_value={}) as cleared):
            _ = accounts_page.page()
        cleared.assert_called_once_with(accounts_page.quota_state(self.review_root))

    def test_page_shows_both_github_unlocks_above_accounts_in_the_page_zone(self) -> None:
        reading = replace(sort_reading(), zone=ZoneInfo("America/Los_Angeles"))
        observations = (
            github_unlock.MachineUnlock("mac", github_unlock.Warm(AT + timedelta(days=1)), AT),
            github_unlock.MachineUnlock("natedev", github_unlock.Warm(AT + timedelta(days=3)), AT),
        )
        settings = Path(os.environ["CONF_DIR"]) / "accounts.conf"
        _ = write_config_fixture(settings, "github_unlock_notice_days=3\n")
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(github_unlock, "read_all", return_value=observations) as unlocks):
            page = accounts_page.page().decode()
            _ = write_config_fixture(settings, "github_unlock_notice_days=1\n")
            shorter = accounts_page.page().decode()
        start = page.index('<h2>GitHub access</h2>')
        card = page[start:page.index("</section>", start)]
        self.assertLess(start, page.index('<h2>Accounts</h2>'))
        self.assertNotIn("<table", card)
        self.assertEqual(re.findall(r'<p class="([^"]+)"[^>]*>([^:]+):', card),
                         [("warning", "mac"), ("default", "natedev")])
        self.assertIn('>Mon 11-16 07:00 PST</time>, in 1 day.', card)
        self.assertIn('>Wed 11-18 07:00 PST</time>, in 3 days.', card)
        short_card = shorter.split('<h2>GitHub access</h2>', 1)[1].split("</section>", 1)[0]
        self.assertEqual(re.findall(r'<p[^>]*>([^:]+):', short_card), ["mac"])
        self.assertEqual(unlocks.call_args_list, [call(AT, include_stale=True), call(AT, include_stale=True)])

    def test_github_access_shows_a_locked_machine_and_omits_unknown_machines(self) -> None:
        observations = (
            github_unlock.MachineUnlock("mac", github_unlock.Locked(), AT),
            github_unlock.MachineUnlock("natedev", github_unlock.Unknown(), AT),
            github_unlock.MachineUnlock("later", github_unlock.Warm(AT + timedelta(days=2)), AT),
        )
        with patch.object(github_unlock, "read_all", return_value=observations):
            card = accounts_page.github_unlock_board(sort_reading(), notice_days=1)
        self.assertEqual(re.findall(r'<p class="([^"]+)"[^>]*>([^:]+):', card), [("error", "mac")])
        self.assertIn("git and gh cannot reach GitHub. Run <code>github-warmup</code> "
                      + "at a terminal on mac to enter the passphrase.", card)

    def test_github_access_hides_the_card_when_no_machine_has_a_line(self) -> None:
        later = github_unlock.MachineUnlock("natedev", github_unlock.Warm(AT + timedelta(days=8)),
                                          AT - timedelta(hours=13), late=True)
        for observations in ((), (later,)):
            with self.subTest(observations=observations), patch.object(github_unlock, "read_all", return_value=observations):
                self.assertEqual(accounts_page.github_unlock_board(sort_reading(), notice_days=7), "")

    def test_github_unlock_omits_a_peer_with_no_saved_reading(self) -> None:
        state = Path.home() / ".local/state/github-unlock"
        state.mkdir(parents=True)
        observation = github_unlock.UnlockObservation(
            github_unlock.UnavailableUnlockTime.MISSING, 600, github_unlock.SshCache.COLD, AT)
        _ = (state / "natedev.json").write_text(observation.json_line())
        _ = (state / "old-mac-host.json").write_text(observation.json_line())
        settings = Path(os.environ["CONF_DIR"]) / "accounts.conf"
        _ = write_config_fixture(settings, "github_unlock_remote_read_minutes=5\n")
        card = accounts_page.github_unlock_board(sort_reading(), notice_days=7)
        self.assertEqual(re.findall(r'<p[^>]*>([^:]+):', card), ["natedev"])
        self.assertIn('Run <code>github-warmup</code> at a terminal on natedev', card)

    def test_github_access_uses_the_readers_age_limit_for_each_machine(self) -> None:
        _ = write_config_fixture(conf.path("console"), "status.accounts.age_limit_seconds=24\n")
        _ = write_config_fixture(conf.path("accounts"), "github_unlock_remote_read_minutes=4\n")
        state = Path.home() / ".local/state/github-unlock"
        state.mkdir(parents=True)
        local = github_unlock.UnlockObservation(
            github_unlock.UnavailableUnlockTime.MISSING, None, github_unlock.SshCache.COLD,
            AT - timedelta(minutes=15))
        peer = replace(local, checked_at=AT - timedelta(minutes=817))
        _ = (state / "natedev.json").write_text(local.json_line())
        _ = (state / "mac.json").write_text(peer.json_line())

        card = accounts_page.github_unlock_board(sort_reading(), notice_days=7)
        local_line, peer_line = cast(list[str], re.findall(r"<p[^>]*>(.*?)</p>", card))
        self.assertIn('Run <code>github-warmup</code> at a terminal on natedev', local_line)
        self.assertEqual(peer_line, 'mac: not known. The last check was 13 h ago.')
        self.assertIn('<p class="muted">' + peer_line + '</p>', card)

        later = replace(sort_reading(), checked_at=AT + timedelta(microseconds=1))
        card = accounts_page.github_unlock_board(later, notice_days=7)
        self.assertIn('<p class="muted">natedev: not known. The last check was 15 min ago.</p>', card)
        self.assertNotIn('github-warmup', card)

    def test_fable_left_dims_when_the_weekly_quota_reaches_the_config_limit(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), f"{accounts_page.FABLE_DIM_LEFT_KEY}=3\n")
        reading = replace(sort_reading(), rows=(
            replace(status_row("claude1"), weekly_left_percent=3, fable_left_percent=40),
            replace(status_row("claude2"), weekly_left_percent=4, fable_left_percent=40),
            replace(status_row("claude3"), weekly_left_percent=0),
        ))
        page = accounts_page.board(reading)
        cells = {label: re.findall(r"<td[^>]*>(.*?)</td>", page.split(f'data-account-row="{label}">', 1)[1].split("</tr>", 1)[0])[4]
                 for label in ("claude1", "claude2", "claude3")}
        title = accounts_page.FABLE_DIM_TITLE.format(limit=3)
        self.assertEqual(cells["claude1"], f'<span class="success fable-dim" title="{title}"'
                         + ' style="color:var(--quota-green)">40.0%</span>')
        self.assertEqual(cells["claude2"], '<span class="success" style="color:var(--quota-green)">40.0%</span>')
        self.assertEqual(cells["claude3"], '<span class="next-muted">—</span>')

    def test_quota_columns_use_the_configured_color_bands(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        reset = AT + timedelta(days=2)
        records = [
            ("claude1", age, left)
            for age, left in ((60, 12), (50, 12), (40, 11), (30, 11), (20, 11), (15, 10), (5, 10))
        ] + [("claude2", age, 6) for age in range(60, 0, -5)]
        self.publish_rate_history({
            "account": label, "at": (AT - timedelta(minutes=age)).isoformat(),
            "fable_remaining": left, "fable_reset": reset.isoformat(),
        } for label, age, left in records)
        reading = replace(sort_reading(), rows=(
            replace(status_row("claude1"), weekly_left_percent=9.5, fable_left_percent=10,
                    fable_observation_time=accounts.FableObservationTime(AT, reset)),
            replace(status_row("claude2"), weekly_left_percent=5, fable_left_percent=5,
                    fable_observation_time=accounts.FableObservationTime(AT, reset)),
            replace(status_row("claude3"), weekly_left_percent=3, fable_left_percent=3),
            replace(status_row("claude4"), weekly_left_percent=40, fable_left_percent=40),
            replace(status_row("claude5"), weekly_left_percent=12, fable_left_percent=12),
            replace(status_row("claude6"), weekly_left_percent=10, fable_left_percent=10),
            replace(status_row("claude7"), fable_left_percent=0),
            status_row("claude8"),
        ))
        yellow, red, green = "var(--warning)", "var(--error)", "var(--quota-green)"
        class_colors = {"warning": yellow, "error": red, "success": "var(--room)"}
        for warning, urgent, colors in (
            (10, 5, (yellow, yellow, red, green,
                     "color-mix(in srgb,var(--quota-green) 13.333333%,var(--warning))", yellow)),
            (9, 2, ("color-mix(in srgb,var(--quota-green) 3.125%,var(--warning))", yellow, yellow, green,
                    "color-mix(in srgb,var(--quota-green) 18.75%,var(--warning))",
                    "color-mix(in srgb,var(--quota-green) 6.25%,var(--warning))")),
        ):
            _ = write_config_fixture(conf.path("review_links"),
                f"accounts_quota_warning_percent={warning}\naccounts_quota_urgent_percent={urgent}\n")
            page = accounts_page.board(reading)
            encoded = re.search(r'data-move-targets="([^"]+)"', page)
            assert encoded is not None
            targets = {target[0]: target for target in cast(
                list[accounts_page.MoveTarget], json.loads(html.unescape(encoded[1])))}
            for index, (percent_texts, color) in enumerate(zip((
                ("9.5%", "9.5%"), ("5.0%", "5.0%"), ("3.0%", "3.0%"), ("40.0%", "40.0%"),
                ("12.0%", "12.0%"), ("10.0%", "10.0%"),
            ), colors, strict=True), start=1):
                row = page.split(f'data-account-row="claude{index}">', 1)[1].split("</tr>", 1)[0]
                cells = [match[1] for match in re.finditer(r"<td[^>]*>(.*?)</td>", row)][3:5]
                for column, (cell, text) in enumerate(zip(cells, percent_texts, strict=True)):
                    with self.subTest(warning=warning, urgent=urgent, label=index, column=column):
                        span = re.fullmatch(r'<span class="([^"]+)"(?: style="color:([^"]+)")?>([^<]+)</span>', cell)
                        assert span is not None, cell
                        self.assertEqual(span[3], text)
                        self.assertEqual(span[2] or class_colors[span[1]], color)
                tone = "error" if color == red else "success" if color == green else "warning"
                target = targets[f"claude{index}"]
                self.assertEqual((target[3], target[5]), (tone, tone))
            for label, expected in (("claude7", '<span class="error">0.0%</span>'),
                                    ("claude8", '<span class="next-muted">—</span>')):
                row = page.split(f'data-account-row="{label}">', 1)[1].split("</tr>", 1)[0]
                self.assertEqual(re.findall(r"<td[^>]*>(.*?)</td>", row)[4], expected)

    def test_quota_columns_blend_above_a_high_warning_threshold(self) -> None:
        yellow, green = "var(--warning)", "var(--quota-green)"
        for warning, cases in (
            (24, ((24, yellow), (24.5, "50"), (25, green))),
            (25, ((25, yellow), (25.5, "50"), (26, green))),
            (98, ((98, yellow), (98.5, "50"), (99, green))),
            (99, ((99, yellow), (99.5, "50"), (100, green))),
            (100, ((100, yellow),)),
        ):
            _ = write_config_fixture(conf.path("review_links"), f"accounts_quota_warning_percent={warning}\n")
            for left, color in cases:
                with self.subTest(warning=warning, left=left):
                    row = replace(status_row("claude1"), weekly_left_percent=left, fable_left_percent=left)
                    with patch.object(accounts_page, "_shown_fable_left", return_value=left):
                        page = accounts_page.board(replace(sort_reading(), rows=(row,)))
                    markup = page.split('data-account-row="claude1">', 1)[1].split("</tr>", 1)[0]
                    cells = [match[1] for match in re.finditer(r"<td[^>]*>(.*?)</td>", markup)][3:5]
                    if color == yellow:
                        attributes = 'class="warning"'
                    elif color == green:
                        attributes = 'class="success" style="color:var(--quota-green)"'
                    else:
                        attributes = ('class="warning" style="color:color-mix(in srgb,'
                                      f'var(--quota-green) {color}%,var(--warning))"')
                    self.assertEqual(len(cells), 2)
                    for cell in cells:
                        self.assertTrue(cell.startswith(f"<span {attributes}>"), cell)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser contrast")
    def test_light_quota_gradient_colors_contrast_with_the_card(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "accounts_quota_warning_percent=10\n")
        rows = tuple(replace(status_row(f"claude{left}"), weekly_left_percent=left, fable_left_percent=left)
                     for left in range(10, 26))
        reading = replace(sort_reading(), rows=rows)
        probe = """<script>
const failures=[];
try{
 const table=document.querySelector('.accounts-table');
 const context=document.createElement('canvas').getContext('2d',{willReadFrequently:true});
 const luminance=color=>{
  context.fillStyle=color;
  context.fillRect(0,0,1,1);
  const channels=[...context.getImageData(0,0,1,1).data].slice(0,3).map(value=>value/255);
  const linear=channels.map(value=>value<=0.04045 ? value/12.92 : ((value+0.055)/1.055)**2.4);
  return linear[0]*0.2126+linear[1]*0.7152+linear[2]*0.0722;
 };
 const base=luminance(getComputedStyle(table.closest('.card')).backgroundColor);
 const columns=['left','Fable left'].map(name=>table.querySelector('[data-account-sort="'+name+'"]').cellIndex);
 for(const row of table.querySelectorAll('[data-account-row]')){
  for(const column of columns){
   const cell=row.cells[column].lastElementChild;
   const ink=luminance(getComputedStyle(cell).color);
   const contrast=(Math.max(base,ink)+0.05)/(Math.min(base,ink)+0.05);
   if(contrast<4.5) failures.push(column+' '+cell.textContent+' '+contrast.toFixed(2));
  }
 }
}catch(error){failures.push(String(error));}
fetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>"""
        page = ('<!doctype html><html data-theme="light"><head>' + accounts_page.STYLE + '</head><body>'
                + accounts_page.board(reading) + probe + '</body></html>').encode()
        self.assertEqual(firefox_probe_results(page), [[]])

    def test_page_shows_token_states_and_renewal_steps_below_models(self) -> None:
        config = Path(os.environ["CONF_DIR"]) / "showrunners.conf"
        dates = ("token_expiry.lead_days=30 7\n"
                 + "token_expiry.hana_linux_runners.ends=2026-11-22\n"
                 + "token_expiry.hana_macos_runner_query.ends=2026-11-14\n")
        _ = config.write_text(dates, encoding="utf-8")
        with patch.object(accounts, "read_status", return_value=sort_reading()):
            page = accounts_page.page()
        self.assertLess(page.index(b'aria-label="Models"'), page.index(b'aria-label="Tokens"'))
        table = page.split(b'aria-label="Tokens"', 1)[1].split(b"</table>", 1)[0]
        rows = [match[1] for match in re.finditer(rb"<tr>(<td.*?)</tr>", table)]
        self.assertEqual(len(rows), 2)
        for row, expected in zip(rows, (
            (b"hana-linux-runners", b"Registers the Hana Linux CI runners.", b">2026-11-22</time>", b">7</td>",
             b'<span class="warning">Renew soon</span>'),
            (b"hana-macos-runner-query", b"Checks runner availability", b">2026-11-14</time>", b">0</td>",
             b'<span class="error">Expired</span>'),
        )):
            for value in expected:
                self.assertIn(value, row)
        sections = [section.split(b"</details>", 1)[0].decode()
                    for section in page.split(b'<details class="token-steps" ')[1:]]
        self.assertEqual([section.split("<ol>", 1)[0] for section in sections], [
            'data-token="token_expiry.hana_linux_runners.ends"><summary>Renew hana-linux-runners</summary>',
            'data-token="token_expiry.hana_macos_runner_query.ends"><summary>Renew hana-macos-runner-query</summary>',
        ])
        linux, macos = sections
        self.assertEqual(linux.count("<li>"), 5)
        self.assertIn("Keep Administration read and write. Set 366 days.", linux)
        self.assertIn(
            'Run this command in a plain natedev terminal.<code class="token-command" tabindex="0">'
            + "~/.claude/scripts/lib/py ~/.claude/scripts/whoami/hana_runner_token.py reseal</code>", linux)
        self.assertNotIn("systemd-creds", linux)
        self.assertIn("/tune showrunners token_expiry.hana_linux_runners.ends &lt;YYYY-MM-DD&gt;</code>", linux)
        self.assertEqual(macos.count("<li>"), 3)
        self.assertIn("Keep Administration read only.", macos)
        self.assertIn('class="token-command" tabindex="0">gh secret set MACOS_RUNNER_QUERY_TOKEN --repo hanallc/hana</code>', macos)
        self.assertIn("/tune showrunners token_expiry.hana_macos_runner_query.ends &lt;YYYY-MM-DD&gt;</code>", macos)
        self.assertIn(b".token-command{display:block;white-space:pre;overflow-x:auto;", page)
        self.assertIn(b"tbody tr td{border-top:1px solid var(--line)}", page)
        self.assertIn(b".roles-table tbody tr[data-summary] td{border-top:1px solid var(--ink-3)}", page)
        self.assertNotIn(b"tbody tr:last-child td{border-top:", page)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_open_renewal_steps_stay_open_through_refresh(self) -> None:
        config = Path(os.environ["CONF_DIR"]) / "showrunners.conf"
        _ = config.write_text("token_expiry.lead_days=30 7\n"
                              + "token_expiry.hana_linux_runners.ends=2026-11-22\n"
                              + "token_expiry.hana_macos_runner_query.ends=2026-11-14\n", encoding="utf-8")
        with (patch.dict(os.environ, {"AGENT_NOTES_DIR": str(self.review_root.parent / "agents")}),
              patch.object(accounts, "read_status", return_value=sort_reading())):
            content = accounts_page.page()
        rendered = accounts_page.AccountsRender(content, .1, 200).with_recent_times((.1,)).decode()
        setup = '''<script>
Date.now=()=>200000;
const realFetch=fetch;let reads=0;
window.fetch=()=>{reads++;return Promise.resolve({ok:true,text:async()=>FRESH_PAGE});};
</script>'''.replace("FRESH_PAGE", json.dumps(rendered).replace("</", "<\\/"))
        probe = '''<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const steps=()=>[...document.querySelectorAll('.tokens-card details.token-steps')];
 const opened=()=>steps().filter(node=>node.open).map(node=>node.dataset.token).join(',');
 try{
  check(steps().length===2 && opened()==='','each token has closed renewal steps');
  const linux=steps().find(node=>node.dataset.token==='token_expiry.hana_linux_runners.ends');
  const summary=linux.querySelector('summary');
  check(getComputedStyle(summary).cursor==='pointer','the summary shows a pointer');
  check(!linux.querySelector('ol').checkVisibility(),'closed steps are hidden');
  summary.click();await flush();
  check(opened()==='token_expiry.hana_linux_runners.ends' && linux.querySelector('ol').checkVisibility(),
   'a click opens one token');
  document.dispatchEvent(new Event('visibilitychange'));await flush();await flush();
  check(reads>0 && !linux.isConnected,'refresh replaces the steps');
  check(opened()==='token_expiry.hana_linux_runners.ends','refresh keeps the open steps open and the others closed');
  const fresh=()=>steps().find(node=>node.dataset.token==='token_expiry.hana_linux_runners.ends');
  const oldSummary=fresh().querySelector('summary');oldSummary.focus();
  document.dispatchEvent(new Event('visibilitychange'));await flush();await flush();
  check(!oldSummary.isConnected && document.activeElement===fresh().querySelector('summary'),
   'refresh keeps focus on the summary');
  const oldCommand=fresh().querySelector('.token-command');oldCommand.focus();
  document.dispatchEvent(new Event('visibilitychange'));await flush();await flush();
  check(!oldCommand.isConnected && document.activeElement===fresh().querySelector('.token-command'),
   'refresh keeps focus on the command');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        page = rendered.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def test_next_accounts_response_shows_nav_quota_from_the_same_store(self) -> None:
        home = self.review_root.parent / "home"
        home.mkdir()
        (home / ".claude").mkdir()
        _ = (home / ".claude.json").write_text("{}")
        configuration = Path(os.environ["CONF_DIR"])
        write_machine_config(configuration)
        cache = serve.AccountsPageCache()
        login = "warning-fixture@example.invalid"
        marker = b'data-quota-level="warning" data-quota-account="claude4"'
        resets_at = datetime.now(timezone.utc) + timedelta(days=1)
        warning = accounts_page.quota_alert_settings().warning

        def render_fixture() -> accounts_page.AccountsRender:
            return accounts_page.AccountsRender(accounts_page.page(), .5, time.time())

        with (scratch_account_home(home, {"REVIEW_LINKS_ROOT": str(self.review_root),
                  "AGENT_NOTES_DIR": str(home / "notes"), "USER_ZONE": "UTC"}),
              patch.dict(os.environ, {"CONF_DIR": str(configuration)}),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("unexpected SSH")),
              patch.object(accounts, "_read_local_role_sessions",
                           return_value=accounts.LocalRoleSessions({}, {}, (), (), (), False, frozenset())),
              patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected process")),
              patch.object(time, "monotonic", return_value=100),
              patch.object(accounts_page, "render_with_facts", side_effect=render_fixture)):
            create_claude_account("claude4", login)
            accounts.record_accounts_page_observation()
            self.assertTrue(usage_store.store_file().is_relative_to(home))
            stored_room(login, warning + 1, resets_at)
            self.assertFalse(marker in cache.get())
            self.assertEqual(accounts_page.nav_quota(self.review_root)["level"], accounts_page.QuotaLevel.NONE)

            stored_room(login, warning, resets_at)
            self.assertEqual(accounts_page.nav_quota(self.review_root),
                             {"level": accounts_page.QuotaLevel.WARNING, "name": f"Warning: {warning}% left"})
            reply = cache.get()
            with cache.condition:
                self.assertTrue(cache.condition.wait_for(lambda: not cache.rendering, TEST_HANG_GUARD_SECS))
            self.assertTrue(marker in reply)

    def test_quota_clear_survives_reset_time_drift_until_the_next_week(self) -> None:
        reset = AT + timedelta(days=1, microseconds=299911)
        path = accounts_page.quota_state(self.review_root)
        path.parent.mkdir(parents=True)
        _ = path.write_text(json.dumps({"claude1": {"level": "urgent", "reset": reset.isoformat()}}), encoding="utf-8")
        settings = conf.read(Path(os.environ["CONF_DIR"]) / "review_links.conf")
        urgent = settings.whole("accounts_quota_urgent_percent")
        window = timedelta(seconds=settings.whole("accounts_quota_same_window_seconds"))
        cases = ((reset - timedelta(microseconds=526917), urgent, False),
                 (reset + window - timedelta(seconds=1), urgent, False),
                 (reset + window, urgent, True),
                 (reset + timedelta(days=7), 100, False),
                 (reset + timedelta(days=7), urgent, True))
        for observed_reset, left, shows_icon in cases:
            with self.subTest(reset=observed_reset, left=left):
                row = replace(status_row("claude1"), resets_at=observed_reset, weekly_left_percent=left)
                reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
                with patch.object(accounts, "read_status", return_value=reading):
                    content = accounts_page.page().decode()
                self.assertEqual('data-quota-account="claude1"' in content, shows_icon)

    def test_page_keeps_account_values_when_quota_settings_or_state_are_invalid(self) -> None:
        reading = accounts.StatusReading((replace(status_row("claude1"), weekly_left_percent=4),),
                                         (), (), timezone.utc, AT)
        path = accounts_page.quota_state(self.review_root)
        path.parent.mkdir(parents=True)
        threshold_error = "accounts_quota_warning_percent must be greater than accounts_quota_urgent_percent."
        cases = ((10, 5, "{", f"Invalid quota clear state in {path}."),
                 (5, 5, "{}", threshold_error),
                 (5, 10, "{}", threshold_error))
        with patch.object(accounts, "read_status", return_value=reading):
            for warning, urgent, state, error in cases:
                with self.subTest(warning=warning, urgent=urgent, state=state):
                    _ = path.write_text(state, encoding="utf-8")
                    _ = write_config_fixture(conf.path("review_links"),
                        f"accounts_quota_warning_percent={warning}\naccounts_quota_urgent_percent={urgent}\n")
                    content = accounts_page.page().decode()
                    self.assertIn(">4.0%</span>", content)
                    self.assertEqual(content.count(f"<li>{html.escape(error)}</li>"), 1)
                    self.assertNotIn('data-quota-account="claude1"', content)

    def test_weekly_quota_icons_follow_the_config_and_skip_missing_readings(self) -> None:
        settings = accounts_page.quota_alert_settings()
        warning, urgent = settings.warning, settings.urgent
        cases = ((warning + 1, ""), (warning, f"Warning: {warning}% left"), (urgent + 1, f"Warning: {urgent + 1}% left"),
                 (urgent, f"Urgent: {urgent}% left"), (0, "Urgent: 0% left"), (accounts.StatusUnavailable(), ""))
        quota_rows = tuple(replace(status_row(label), tool="codex" if label.startswith("codex") else "claude",
                                   weekly_left_percent=left)
                           for label, (left, _) in zip(("claude1", "claude2", "codex1", "claude3", "codex2", "claude4"),
                                                         cases, strict=True))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        reading = accounts.StatusReading(quota_rows, (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading), patch.dict(
                os.environ, {"REVIEW_LINKS_ROOT": str(root)}):
            content = accounts_page.page().decode()
            for row, (_, name) in zip(quota_rows, cases, strict=True):
                with self.subTest(account=row.label):
                    button = re.search(rf'<button[^>]*data-quota-account="{row.label}"[^>]*>', content)
                    if name:
                        assert button is not None
                        self.assertIn(f'aria-label="{name}"', button[0])
                    else:
                        self.assertIsNone(button)
            _ = write_config_fixture(conf.path("review_links"),
                                     f"accounts_quota_warning_percent={warning + 1}\n"
                                     + f"accounts_quota_urgent_percent={urgent + 1}\n")
            changed = accounts_page.page().decode()
            self.assertIn(f'aria-label="Warning: {warning + 1}% left"', changed)
            self.assertIn(f'aria-label="Urgent: {urgent + 1}% left"', changed)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_quota_panel_closes_and_clear_preserves_the_percentage_color(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        reading = accounts.StatusReading((replace(status_row("claude1"), weekly_left_percent=4),),
                                         (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading), patch.dict(
                os.environ, {"REVIEW_LINKS_ROOT": str(root)}):
            source = accounts_page.page().decode()
        setup = """<script>
const realFetch=window.fetch.bind(window);let clearForm,holdRefresh=false,heldRefresh=null;
// After holdRefresh, the first refresh waits for the probe, and later refreshes never answer.
window.fetch=(url,options)=>url.endsWith('/confirm') ? Promise.resolve(Response.json({}))
 : options?.method==='POST'
 ? (clearForm=new URLSearchParams(options.body),Promise.resolve(Response.json({state:'saved'})))
 : holdRefresh ? new Promise(resolve=>{if(!heldRefresh) heldRefresh=resolve;})
 : realFetch(url,options);
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 try{
  const button=document.querySelector('[data-quota-account=claude1]');
  const panel=document.getElementById('quota-panel'),clear=panel.querySelector('button');
  const percent=button.nextElementSibling,color=getComputedStyle(percent).color;
  button.click();
  check(!panel.hidden && document.activeElement===clear,'the panel opens and focuses Clear');
  check(panel.textContent.includes('claude1 has 4% left') && panel.textContent.includes('Urgent'),
   'the panel names the account, percentage and level');
  clear.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
  check(panel.hidden && document.activeElement===button,'Escape closes the panel and restores focus');
  button.click();document.body.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true}));
  check(panel.hidden,'an outside click closes the panel');
  // A refresh that starts while the panel is open must not bring the alert back after the clear.
  const old='<!doctype html>'+document.documentElement.outerHTML+studioDetailEnd;
  button.click();holdRefresh=true;document.dispatchEvent(new Event('visibilitychange'));
  // The fetch stub runs during dispatch. Click Clear before Firefox can resize the frame and close the panel.
  check(heldRefresh,'a refresh is in flight while the panel is open');
  clear.click();
  check(panel.hidden && button.hidden,'Clear closes the panel and the alert leaves at the press');
  const stored=Object.keys(localStorage).filter(key=>key.startsWith('console-save:'))
   .map(key=>JSON.parse(localStorage.getItem(key)));
  check(stored.some(entry=>entry.button==='Clear' && entry.item==='claude1'),'Clear stores the account and action');
  check(clearForm?.get('quota_account')==='claude1' && clearForm.get('quota_level')==='urgent',
   'Clear posts the account and level');
  await paint();
  heldRefresh?.({ok:true,text:async()=>old});
  for(let wait=0;wait<5;wait++) await paint();
  check(panel.hidden && !button.isConnected,'Clear closes the panel and removes the button');
  check(!document.querySelector('[data-quota-account=claude1]'),'a refresh from before the clear does not bring the alert back');
  check(percent.isConnected && percent.textContent==='4.0%' && getComputedStyle(percent).color===color,
   'the percentage keeps its color');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        page = source.replace("</head>", setup + "</head>").replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_a_refused_quota_clear_brings_the_alert_back(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        reading = accounts.StatusReading((replace(status_row("claude1"), weekly_left_percent=4),),
                                         (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading), patch.dict(
                os.environ, {"REVIEW_LINKS_ROOT": str(root)}):
            source = accounts_page.page().decode()
        setup = """<script>
const realFetch=window.fetch.bind(window);let answer;
window.fetch=(url,options)=>url.endsWith('/confirm') ? Promise.resolve(Response.json({}))
 : options?.method==='POST' ? new Promise(resolve=>{answer=resolve;})
 : new Promise(()=>{});
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 try{
  const button=document.querySelector('[data-quota-account=claude1]');
  const clear=document.querySelector('#quota-panel [data-quota-clear]');
  button.click();clear.click();
  check(button.hidden,'the alert leaves at the press');
  answer(Response.json({reason:'Fixture refusal.'},{status:400}));
  for(let wait=0;wait<3;wait++) await paint();
  check(button.isConnected && !button.hidden,'a refused clear brings the alert back');
  check(document.querySelector('[data-color-save-error]').textContent==='Fixture refusal.',
   'a refused clear shows the reason');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        page = source.replace("</head>", setup + "</head>").replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def test_board_draws_the_table_and_only_hand_steps_without_the_upcoming_list(self) -> None:
        config = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='accounts-board-config-')))
        _ = write_config_fixture(config / "accounts.conf", ACCOUNT_SETTINGS)
        _ = write_config_fixture(config / "review_links.conf", f"{accounts_page.FABLE_DIM_LEFT_KEY}=0\n")
        _ = (config / 'statusline.conf').write_text('account.claude1=brown\nrole.unit-director=yellow\nrole.worker=#c0c0c0\n')
        _ = cast(object, self.enterContext(patch.dict(os.environ, {'CONF_DIR': str(config)})))
        reading = accounts.StatusReading((status_row("claude1"),), ("* <stale>", "* <login>"), (), timezone.utc, AT,
                                         upcoming_moves=("Upcoming moves:", "units → claude1"), hand_steps=("* <login>",))
        markup = accounts_page.board(reading)
        account_table, roles_table = markup.split('<h2>Roles</h2>')
        self.assertIn('<h2>Accounts</h2>', account_table)
        self.assertIn('aria-label="Accounts"', account_table)
        self.assertIn('aria-label="Roles"', roles_table)
        self.assertIn('data-account-sort="account" tabindex="0" aria-sort="ascending"', account_table)
        self.assertIn('data-role-sort="role" tabindex="0" aria-sort="ascending"', roles_table)
        self.assertIn('style="color:#af875f" data-color-text="account.claude1">claude1</span>', account_table)
        self.assertIn('data-color-key="account.claude1"', account_table)
        self.assertIn('<td class="right"><span class="success" style="color:var(--quota-green)">60.0%</span></td>',
                      account_table)
        self.assertIn('data-color-text="role.unit-director">units</span>', roles_table)
        self.assertIn('data-color-key="role.unit-director"', roles_table)
        self.assertIn('title="Not the selected account for a role"', account_table)
        self.assertIn(page_frame.icon_svg("minus"), account_table)
        self.assertIn('<span class="inactive">no account</span>', roles_table)
        self.assertIn('<tr data-summary><td class="left"><span class="default bold">total</span>', roles_table)
        self.assertIn('<h2>Steps for you</h2><ul class="hand-steps"><li>&lt;login&gt;</li></ul>', account_table)
        self.assertNotIn('Problems', markup)
        self.assertNotIn('&lt;stale&gt;', markup)
        self.assertNotIn('Upcoming moves:', markup)
        self.assertNotIn('units → claude1', markup)

    def test_board_has_no_steps_part_when_only_faults_wait(self) -> None:
        markup = accounts_page.board(accounts.StatusReading((status_row("claude1"),), ("* fixture read warning",),
                                                            (), timezone.utc, AT))
        self.assertNotIn("Steps for you", markup)
        self.assertNotIn("fixture read warning", markup)

    def test_faults_dialog_shows_the_alert_time_or_the_hold(self) -> None:
        from scripts.accounts import account_faults
        from scripts.production.staff_test_support import duty_holder_fixture

        zone = timezone.utc
        sent = account_faults.ActiveFault("read warning: <pane>", "natedev", AT - timedelta(days=2), AT, 214,
                                          AT - timedelta(minutes=2), AT - timedelta(days=2) + timedelta(minutes=10))
        held = account_faults.ActiveFault("usage read failed: claude5", "natedev", AT - timedelta(minutes=5), AT, 3, None,
                                          AT + timedelta(minutes=5))
        pending = account_faults.ActiveFault("Mac status read timed out", "Mac", AT - timedelta(minutes=10), AT, 6, None, AT)

        holder = duty_holder_fixture(staff.Duty.ACCOUNT_FAULTS, "fixture <holder>")
        with staff.supplied_snapshot(staff.StaffSnapshot((holder,))):
            markup = accounts_page.faults_dialog((sent, held, pending), AT, zone, timedelta(minutes=10))
        self.assertIn('<dialog id="accounts-faults-dialog"', markup)
        self.assertIn('<table aria-label="Active faults">', markup)
        self.assertIn("read warning: &lt;pane&gt;", markup)
        self.assertIn('<td class="right">214</td>', markup)
        self.assertIn(f">{(AT - timedelta(days=2)):%a %H:%M}<", markup)
        self.assertIn(f"alert sent {(AT - timedelta(minutes=2)):%H:%M}", markup)
        self.assertIn(f"Alert at {(AT + timedelta(minutes=5)):%H:%M} if it stays", markup)
        self.assertIn("Alert pending", markup)
        self.assertIn("A fault that stays 10 minutes sends an alert to fixture &lt;holder&gt;.", markup)
        renamed = replace(holder, name="new fixture holder")
        with staff.supplied_snapshot(staff.StaffSnapshot((renamed,))):
            markup = accounts_page.faults_dialog((sent, held, pending), AT, zone, timedelta(minutes=10))
        self.assertIn("A fault that stays 10 minutes sends an alert to new fixture holder.", markup)

    def test_faults_dialog_without_a_fault_says_so(self) -> None:
        with staff.supplied_snapshot(staff.StaffSnapshot(())):
            markup = accounts_page.faults_dialog((), AT, timezone.utc, timedelta(minutes=7))
        self.assertIn("<p>No active faults.</p>", markup)
        self.assertNotIn("<table", markup)
        self.assertIn("A fault that stays 7 minutes", markup)
        self.assertIn("No one holds the account-faults duty.", markup)

    def test_account_tooltips_use_disk_logins_for_all_seven_accounts(self) -> None:
        labels = ("claude1", "claude2", "claude3", "claude4", "claude5", "codex1", "codex2")
        logins = {**{label: f"{label}@example.invalid" for label in labels},
                  "claude1": 'alex&"<test>@example.invalid', "codex2": ""}
        rows = tuple(replace(status_row(label), tool="claude" if label.startswith("claude") else "codex",
                             login=logins[label], roles=(), role_counts=()) for label in labels)
        markup = accounts_page.board(accounts.StatusReading(rows, (), (), timezone.utc, AT))
        for row in rows:
            with self.subTest(account=row.label):
                target = f"account-login-{row.label}"
                description = f"{target}-text"
                text = html.escape(row.login or "No email in the login record", quote=True)
                self.assertIn(f'id="{target}" data-login-trigger tabindex="0" aria-description="{text}"', markup)
                self.assertIn(f'<template><span class="tooltip account-login-tooltip" hidden><span id="{description}">{text}</span>', markup)
                self.assertEqual(f'data-copy-text="{description}"' in markup, bool(row.login))
                self.assertNotIn(f'title="{text}"', markup)
        self.assertNotIn(rows[0].login, markup)

    def test_malformed_disk_login_shows_the_fallback_in_the_page(self) -> None:
        directory = self.review_root.parent / ".claude1"
        directory.mkdir()
        _ = (directory / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "alex\ud800@example.com"},
        }))
        login = agent_accounts.claude_on_disk(directory).email
        self.assertTrue(login and "\ud800" in login)
        row = replace(status_row("claude1"), login=login or "")
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            page = accounts_page.page()
        self.assertIn(b'<span id="account-login-claude1-text">No email in the login record</span>', page)
        self.assertNotIn(b'data-copy-text="account-login-claude1-text"', page)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_account_tooltip_stays_open_for_copy_and_shows_the_result(self) -> None:
        row = replace(status_row("claude1"), login='alex&"<test>@example.invalid')
        other = replace(status_row("claude2"), login="claude2@example.invalid")
        reading = accounts.StatusReading((row, other), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            page = accounts_page.page()
        probe = r"""<script>
(async()=>{
 const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
 try{
  frameElement.style.width='1100px';frameElement.style.height='700px';
  await new Promise(resolve=>requestAnimationFrame(resolve));
  const trigger=document.getElementById('account-login-claude1');
  const cell=trigger.closest('td'), tooltip=()=>cell.querySelector('.account-login-tooltip');
  let copied='';
  navigator.clipboard.writeText=async text=>{copied=text;};
  document.documentElement.dataset.theme='dark';
  check(!tooltip() && cell.textContent==='claude1','The closed tooltip leaves only the account name in the cell.');
  trigger.dispatchEvent(new PointerEvent('pointerover',{bubbles:true}));
  const hovered=tooltip(), hoveredCopy=hovered.querySelector('button');
  check(!hovered.hidden && getComputedStyle(hovered).backgroundColor==='rgb(228, 234, 244)',
   'Hover shows the shared dark tooltip.');
  trigger.dispatchEvent(new PointerEvent('pointerout',{bubbles:true,relatedTarget:hoveredCopy}));
  check(tooltip()===hovered && !hovered.hidden,'The pointer can move to Copy.');
  hoveredCopy.dispatchEvent(new PointerEvent('pointerout',{bubbles:true,relatedTarget:document.body}));
  check(!tooltip(),'The tooltip closes when the pointer leaves.');
  trigger.focus();
  const tip=tooltip(), button=tip.querySelector('button'), label=button.querySelector('[data-copy-label]');
  const copyIcon=button.querySelector('[data-copy-icon]'), checkIcon=button.querySelector('[data-copied-icon]');
  check(!tip.hidden && label.textContent==='Copy' && !copyIcon.hasAttribute('hidden') && checkIcon.hasAttribute('hidden'),
   'Keyboard focus shows Copy with the copy icon.');
  button.focus();
  check(!tip.hidden && document.activeElement===button,'Copy takes keyboard focus.');
  const other=document.getElementById('account-login-claude2');
  other.dispatchEvent(new PointerEvent('pointerover',{bubbles:true}));
  check(tooltip()===tip && document.activeElement===button && !other.parentElement.querySelector('.account-login-tooltip'),
   'Hover on another account keeps the focused tooltip open.');
  other.dispatchEvent(new PointerEvent('pointerout',{bubbles:true}));
  button.click();await Promise.resolve();
  check(copied==='alex&"<test>@example.invalid','Copy writes the original login.');
  check(trigger.getAttribute('aria-description')===copied &&
   document.getElementById(button.dataset.copyText).textContent===copied && !tip.querySelector('test'),
   'The tooltip shows the login as text.');
  check(label.textContent==='Copied' && copyIcon.hasAttribute('hidden') && !checkIcon.hasAttribute('hidden'),
   'Copy shows Copied with a check.');
  navigator.clipboard.writeText=async()=>{throw new Error('Denied');};
  button.click();await Promise.resolve();
  check(label.textContent==='Copy failed' && checkIcon.hasAttribute('hidden'),'A failed copy shows a failure.');
  other.dispatchEvent(new PointerEvent('pointerover',{bubbles:true}));
  button.blur();await Promise.resolve();
  check(!tooltip() && other.parentElement.querySelector('.account-login-tooltip'),'Focus leaves Copy and shows the hovered account.');
  trigger.focus();tooltip().querySelector('button').focus();
  const focusedCopy=document.activeElement;
  focusedCopy.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
  check(!tooltip() && document.activeElement===trigger,'Escape closes the tooltip and returns focus.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        self.assertEqual(firefox_probe_results(page.replace(b"</body>", probe.encode() + b"</body>"),
                                               window_size=(1100, 700)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser colors")
    def test_account_tooltip_copy_contrast_in_each_theme(self) -> None:
        reading = accounts.StatusReading((status_row("claude1"),), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            page = accounts_page.page()
        probe = r"""<script>
(async()=>{
 const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
 try{
  frameElement.style.width='1100px';frameElement.style.height='700px';
  await new Promise(resolve=>requestAnimationFrame(resolve));
  const trigger=document.getElementById('account-login-claude1');
  trigger.focus();
  const tip=trigger.parentElement.querySelector('.account-login-tooltip');
  const button=tip.querySelector('button');button.focus();
  const canvas=document.createElement('canvas'), context=canvas.getContext('2d');
  function luminance(value){
   context.clearRect(0,0,1,1);context.fillStyle=value;context.fillRect(0,0,1,1);
   const channels=[...context.getImageData(0,0,1,1).data].slice(0,3).map(value=>value/255);
   const [r,g,b]=channels.map(value=>value<=.04045 ? value/12.92 : ((value+.055)/1.055)**2.4);
   return .2126*r+.7152*g+.0722*b;
  }
  function contrast(a,b){
   const first=luminance(a), second=luminance(b);
   return (Math.max(first,second)+.05)/(Math.min(first,second)+.05);
  }
  for(const theme of ['light','dark','contrast']){
   document.documentElement.dataset.theme=theme;
   const style=getComputedStyle(button), surface=getComputedStyle(tip).backgroundColor;
   check(contrast(style.color,style.backgroundColor)>=4.5,theme+' Copy text meets 4.5:1.');
   check(contrast(style.borderTopColor,surface)>=3,theme+' Copy border meets 3:1.');
   check(style.outlineStyle==='solid' && contrast(style.outlineColor,surface)>=3,
    theme+' Copy focus outline meets 3:1.');
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        self.assertEqual(firefox_probe_results(page.replace(b"</body>", probe.encode() + b"</body>"),
                                               window_size=(1100, 700)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_account_tooltip_keeps_a_pending_copy_across_refresh(self) -> None:
        row = replace(status_row("claude1"), login="alex@example.invalid")
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            page = accounts_page.page().decode()
            fresh = accounts_page.AccountsRender(accounts_page.page(), .1, 200).with_recent_times((.1,)).decode()
        setup = MENU_SETUP.replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/"))
        probe = r"""<script>
(async()=>{
 const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const trigger=()=>document.getElementById('account-login-claude1');
 const tooltip=()=>trigger().parentElement.querySelector('.account-login-tooltip');
 async function refreshPage(){
  const old=trigger();document.dispatchEvent(new Event('visibilitychange'));await flush();
  check(!old.isConnected && trigger()!==old,'The live refresh replaces the account row.');
 }
 try{
  frameElement.style.width='1100px';frameElement.style.height='700px';await flush();
  trigger().dispatchEvent(new PointerEvent('pointerover',{bubbles:true}));
  const tip=tooltip(), button=tip.querySelector('button'), label=button.querySelector('[data-copy-label]');
  trigger().dispatchEvent(new PointerEvent('pointerout',{bubbles:true,relatedTarget:button}));
  button.dispatchEvent(new PointerEvent('pointerover',{bubbles:true,relatedTarget:trigger()}));
  let finishCopy;
  navigator.clipboard.writeText=()=>new Promise(resolve=>{finishCopy=resolve;});
  button.click();
  await refreshPage();
  check(tooltip()===tip && !tip.hidden && label.textContent==='Copy',
   'Refresh keeps the hovered tooltip while Copy is pending.');
  button.focus();await refreshPage();
  check(tooltip()===tip && document.activeElement===button,'Refresh restores focus to the same Copy button.');
  finishCopy();await Promise.resolve();
  check(label.textContent==='Copied' && !button.querySelector('[data-copied-icon]').hasAttribute('hidden'),
   'The pending Copy updates the visible button.');

  button.click();
  freshPage=freshPage.replaceAll('alex@example.invalid','new@example.invalid');
  await refreshPage();
  const newButton=tooltip().querySelector('button');
  finishCopy();await Promise.resolve();
  check(!button.isConnected && newButton!==button && document.activeElement===newButton,
   'A changed login gets a new Copy button.');
  check(newButton.querySelector('[data-copy-label]').textContent==='Copy' &&
   document.getElementById(newButton.dataset.copyText).textContent==='new@example.invalid',
   'The new login has its own text and Copy result.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        page = page.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode(), window_size=(1100, 700)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser colors")
    def test_model_role_headings_use_the_accounts_role_colors(self) -> None:
        config = Path(os.environ["CONF_DIR"]) / "statusline.conf"
        colors = {"role.producer": "#112233", "role.showrunner": "#223344",
                  "role.unit-director": "#334455", "role.worker": "#445566"}
        _ = config.write_text("".join(f"{key}={value}\n" for key, value in colors.items()))
        reading = sort_reading()
        markup = accounts_page.models_board(reading)
        for role, key in account_colors.ROLE_COLOR_KEYS.items():
            with self.subTest(role=role):
                heading = markup.split(f'data-model-sort="{role}"', 1)[1].split("</th>", 1)[0]
                self.assertIn(f'style="color:{colors[key]}" data-color-text="{key}">{role}</span>', heading)
        probe = """<script>
const failures=[];
for(const theme of ['light','dark']){
 document.documentElement.dataset.theme=theme;
 for(const heading of document.querySelectorAll('[data-model-sort] [data-color-text^="role."]')){
  const key=heading.dataset.colorText;
  const cell=document.querySelector('.accounts-table [data-color-text="'+key+'"]');
  if(!cell || getComputedStyle(cell).color!==getComputedStyle(heading).color)
   failures.push(theme+' '+key+' has a different color.');
 }
}
fetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>"""
        page = ('<!doctype html><html><head>' + accounts_page.STYLE + '</head><body>'
                + accounts_page.board(reading) + markup + probe + '</body></html>').encode()
        self.assertEqual(firefox_probe_results(page), [[]])

    def test_fable_left_and_both_reset_counts_use_stored_values_and_sort_numerically(self) -> None:
        make_row = cast(Callable[..., accounts.StatusRow], getattr(accounts, "_status_row"))
        reset_count = cast(Callable[[str], int | accounts.StatusUnavailable], getattr(accounts, "_codex_limit_reset_count"))
        folder = self.review_root.parent
        claude = accounts.AccountStatus("~/.claude1", folder / ".claude1", True, True, True,
                                        "claude1", "claude1@example.invalid", "", (), (), accounts.McpServerDifferences())
        weekly = usage_store.StoredWindow(left=60, at=AT.isoformat(), resets=(AT + timedelta(days=4)).isoformat())
        fable = usage_store.StoredWindow(left=9, at=AT.isoformat(), resets=(AT + timedelta(days=2)).isoformat())
        rows = [
            make_row(claude, usage_store.StoredUsage(weekly=weekly, weekly_fable=fable,
                                                    weekly_reset_count=2, fable_reset_count=12), AT, ()),
            make_row(replace(claude, label="claude2"),
                     usage_store.StoredUsage(weekly=weekly, weekly_fable={**fable, "left": 100},
                                             fable_reset_count=3), AT, ()),
            make_row(replace(claude, label="claude3"),
                     usage_store.StoredUsage(weekly=weekly, weekly_fable={**fable, "resets": AT.isoformat()},
                                             fable_reset_count=0), AT, ()),
        ]
        with patch.object(note_file, "notes_dir", return_value=folder):
            for label, value in (("codex1", "12"), ("codex2", "0"), ("codex3", "-1")):
                _ = (folder / note_file.note_name(label)).write_text(f"---\nlimit_reset_count: {value}\n---\n")
                rows.append(replace(status_row(label), tool="codex", fable_left_percent=25,
                                    limit_reset_count=reset_count(label), fable_reset_count=7))

        markup = accounts_page.board(accounts.StatusReading(tuple(rows), (), (), timezone.utc, AT))
        table = markup.split('aria-label="Accounts"', 1)[1].split("</table>", 1)[0]
        lines = cast(list[str], re.findall(r'<tr[^>]+data-account-row="[^"]+">(.*?)</tr>', table, re.S))
        cells = [cast(list[str], re.findall(r'<td[^>]*>(.*?)</td>', line, re.S)) for line in lines]
        self.assertEqual([row[4] for row in cells[2:]], [accounts_page.DASH, "", "", ""])
        self.assertEqual([re.sub("<[^>]+>", "", row[4]) for row in cells[:2]], ["9.0%", "100.0%"])
        self.assertEqual([re.sub("<[^>]+>", "", row[11]) for row in cells], ["2", "—", "—", "12", "0", "—"])
        self.assertEqual(cells[1][11], accounts_page.DASH)
        self.assertEqual([re.sub("<[^>]+>", "", row[12]) for row in cells], ["12", "3", "0", "—", "—", "—"])
        orders = rendered_sort_orders(markup, "accounts")
        self.assertEqual(orders["Fable left"], [0, 1, 2, 3, 4, 5])
        self.assertEqual(orders["Fable left-reverse"], [1, 0, 2, 3, 4, 5])
        self.assertEqual(orders["reset count"], [4, 0, 3, 1, 2, 5])
        self.assertEqual(orders["reset count-reverse"], [3, 0, 4, 1, 2, 5])
        self.assertEqual(orders["Fable resets"], [2, 1, 0, 3, 4, 5])
        self.assertEqual(orders["Fable resets-reverse"], [0, 1, 2, 3, 4, 5])

    def test_invalid_stored_reset_counts_show_a_dash_only_in_their_column(self) -> None:
        make_row = cast(Callable[..., accounts.StatusRow], getattr(accounts, "_status_row"))
        folder = self.review_root.parent
        claude = accounts.AccountStatus("~/.claude1", folder / ".claude1", True, True, True,
                                        "claude1", "claude1@example.invalid", "", (), (), accounts.McpServerDifferences())
        file = usage_store.store_file()
        file.parent.mkdir(parents=True, exist_ok=True)
        for weekly, fable, expected in ((-1, 3, [accounts_page.DASH, "3"]), (2, -1, ["2", accounts_page.DASH])):
            with self.subTest(weekly=weekly, fable=fable):
                _ = file.write_text(json.dumps({
                    claude.login: {"weekly_reset_count": weekly, "fable_reset_count": fable},
                }), encoding="utf-8")
                row = make_row(claude, usage_store.load()[claude.login], AT, ())
                markup = accounts_page.board(accounts.StatusReading((row,), (), (), timezone.utc, AT))
                line = markup.split('data-account-row="claude1"', 1)[1].split("</tr>", 1)[0]
                cells = cast(list[str], re.findall(r'<td[^>]*>(.*?)</td>', line, re.S))
                self.assertEqual(cells[11:13], expected)

    def test_weekly_reset_orange_weight(self) -> None:
        for position, expected in ((0, 0), (0.125, 0.25), (0.25, 0.5), (0.5, 2 / 3), (1, 1)):
            with self.subTest(position=position):
                self.assertAlmostEqual(accounts_page.weekly_reset_orange_weight(position), expected)

    def test_weekly_reset_colors_use_the_stored_codex_work_rule(self) -> None:
        make_row = cast(Callable[..., accounts.StatusRow], getattr(accounts, "_status_row"))
        folder = self.review_root.parent / ".codex1"
        status = accounts.CodexStatus("~/.codex1", folder, True, True, "codex1", "fixture@example.invalid", "", (), ())
        reset = (AT + timedelta(hours=3)).isoformat()
        weekly = usage_store.StoredWindow(left=0, at=AT.isoformat(), resets=reset)
        for weekly_left, five, balance, credits, expected in (
            (0, None, "10", agent_accounts.CreditsOn(), "ready"),
            (0, None, "10", agent_accounts.CreditsOff(), "exhausted"),
            (20, None, "0", agent_accounts.CreditsOff(), "ready"),
            (20, 0, "0", agent_accounts.CreditsOff(), "exhausted"),
            (20, 0, "unlimited", agent_accounts.CreditsOn(), "ready"),
        ):
            with self.subTest(weekly=weekly_left, five=five, credits=credits, expected=expected):
                held = usage_store.StoredUsage(weekly={**weekly, "left": weekly_left},
                                               credits=usage_store.StoredCredits(balance=balance, at=AT.isoformat()))
                if five is not None:
                    held["five_hour"] = {**weekly, "left": five}
                with patch.object(agent_accounts, "codex_credits_setting", return_value=credits):
                    row = make_row(status, held, AT, ())
                reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
                markup = accounts_page.board(reading)
                self.assertIn(f'class="weekly-reset-{expected}"', markup)
                if expected == "exhausted":
                    self.assertIn('style="--reset-orange-weight:100%"', markup)

    def test_weekly_reset_colors_reject_future_codex_readings(self) -> None:
        make_row = cast(Callable[..., accounts.StatusRow], getattr(accounts, "_status_row"))
        folder = self.review_root.parent / ".codex1"
        status = accounts.CodexStatus("~/.codex1", folder, True, True, "codex1", "fixture@example.invalid", "", (), ())
        at = AT.isoformat()
        future = (AT + timedelta(minutes=30)).isoformat()
        reset = (AT + timedelta(hours=3)).isoformat()
        weekly = usage_store.StoredWindow(left=20, at=at, resets=reset)
        for name, usage in (
            ("weekly", usage_store.StoredUsage(weekly={**weekly, "at": future})),
            ("five-hour", usage_store.StoredUsage(weekly=weekly, five_hour={**weekly, "at": future})),
            ("credits", usage_store.StoredUsage(weekly={**weekly, "left": 0},
                credits=usage_store.StoredCredits(balance="10", at=future))),
        ):
            with (self.subTest(reading=name),
                  patch.object(agent_accounts, "codex_credits_setting", return_value=agent_accounts.CreditsOn())):
                row = make_row(status, usage, AT, ())
                reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
                self.assertIsInstance(row.codex_work_readiness, agent_accounts.CodexWorkUnknown)
                self.assertIn('class="weekly-reset-unknown"', accounts_page.board(reading))

    def test_unassigned_running_claude_session_keeps_its_weekly_reset_green(self) -> None:
        from scripts.herdr import pane_launch
        from scripts.message import sessions

        root = self.review_root.parent
        directory = root / ".claude1"
        scan = cast(Callable[..., accounts.LocalRoleSessions], getattr(accounts, "_observed_role_sessions"))
        count = cast(Callable[..., tuple[tuple[accounts.StatusRow, ...], tuple[str, ...]]],
                     getattr(accounts, "_count_role_sessions"))
        live = sessions.SessionRecord(pid=100, sessionId="fixture-session", name="Unassigned",
                                      messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], status="idle")
        with (patch.object(sessions, "sessions_dir", return_value=root / "sessions"),
              patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())),
              patch.object(sessions, "running_sessions", return_value=[live]),
              patch.object(pane_launch, "record_directory", return_value=root / "launches"),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(accounts, "_session_config_dir", return_value=account.ConfiguredClaudeFolder(directory))):
            observed = scan(accounts.GroupAccounts(), include_workers=False, include_models=False,
                            model_reader=accounts.SessionModelReader())
        row = replace(status_row("claude1"), folder=str(directory), roles=(), role_counts=(), weekly_left_percent=0)
        rows, _ = count((row,), observed)
        self.assertEqual((rows[0].roles, rows[0].role_counts, rows[0].sessions), ((), (), ()))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT)
        self.assertIn('class="weekly-reset-ready"', accounts_page.board(reading))

    def test_weekly_reset_scale_excludes_accounts_with_a_role_or_weekly_quota_left(self) -> None:
        exhausted = replace(status_row("claude1"), weekly_left_percent=0, roles=(), role_counts=())
        later = AT + timedelta(days=4)
        for excluded in (
            replace(exhausted, label="claude2", roles=("units",), selected_roles=("units",),
                    role_counts=(accounts.RoleSessionCounts(0, 0, 0, 0),), resets_at=later),
            replace(exhausted, label="codex1", tool="codex", roles=("spare",), weekly_left_percent=20,
                    role_counts=(accounts.NoRoleCount(),), resets_at=later,
                    codex_work_readiness=agent_accounts.CodexWorkExhausted(),
                    codex_weekly_freshness=accounts.CodexWeeklyFreshness.FRESH),
        ):
            with self.subTest(account=excluded.label):
                reading = accounts.StatusReading((exhausted, excluded), (), (), timezone.utc, AT)
                markup = accounts_page.board(reading)
                self.assertEqual(re.findall(r'<span (class="weekly-reset-[^"]+"[^>]*)>', markup),
                                 ['class="weekly-reset-exhausted" style="--reset-orange-weight:100%"'] * 2)

    def test_weekly_reset_scale_end_is_independent_of_codex_work_readiness(self) -> None:
        make_row = cast(Callable[..., accounts.StatusRow], getattr(accounts, "_status_row"))
        folder = self.review_root.parent / ".codex1"
        status = accounts.CodexStatus("~/.codex1", folder, True, True, "codex1", "fixture@example.invalid", "", (), ())
        exhausted = replace(status_row("claude1"), weekly_left_percent=0, roles=(), role_counts=())
        at = AT.isoformat()
        weekly = usage_store.StoredWindow(left=0, at=at, resets=(AT + timedelta(days=4)).isoformat())
        for usage, color in (
            (usage_store.StoredUsage(weekly=weekly), "unknown"),
            (usage_store.StoredUsage(weekly=weekly, credits=usage_store.StoredCredits(balance="10", at=at)), "ready"),
        ):
            with (self.subTest(color=color),
                  patch.object(agent_accounts, "codex_credits_setting", return_value=agent_accounts.CreditsOn())):
                codex = make_row(status, usage, AT, ("spare",))
                reading = accounts.StatusReading((exhausted, codex), (), (), timezone.utc, AT)
                markup = accounts_page.board(reading)
                self.assertEqual(re.findall(r'<span (class="weekly-reset-[^"]+"[^>]*)>', markup), [
                    'class="weekly-reset-exhausted" style="--reset-orange-weight:50%"',
                    f'class="weekly-reset-{color}"',
                ])

    def test_weekly_reset_scale_end_requires_a_fresh_codex_weekly_reading(self) -> None:
        age_limit = timedelta(minutes=7)
        _ = write_config_fixture(conf.path("accounts"), "usage_stale_minutes=7\n")
        make_row = cast(Callable[..., accounts.StatusRow], getattr(accounts, "_status_row"))
        folder = self.review_root.parent / ".codex1"
        status = accounts.CodexStatus("~/.codex1", folder, True, True, "codex1", "fixture@example.invalid", "", (), ())
        exhausted = replace(status_row("claude1"), weekly_left_percent=0, roles=(), role_counts=())
        five = usage_store.StoredWindow(left=40, at=(AT - timedelta(minutes=8)).isoformat(),
                                       resets=(AT + timedelta(hours=2)).isoformat())
        for observed, weight in (
            (AT - age_limit, 50),
            (AT - age_limit - timedelta(seconds=1), 100),
            (AT + timedelta(seconds=1), 100),
        ):
            with (self.subTest(observed=observed),
                  patch.object(agent_accounts, "codex_credits_setting", return_value=agent_accounts.CreditsOff())):
                weekly = usage_store.StoredWindow(left=0, at=observed.isoformat(),
                                                 resets=(AT + timedelta(days=4)).isoformat())
                usage = usage_store.StoredUsage(weekly=weekly, five_hour=five)
                codex = make_row(status, usage, AT, ("spare",))
                reading = accounts.StatusReading((exhausted, codex), (), (), timezone.utc, AT)
                markup = accounts_page.board(reading)
                self.assertEqual(re.findall(r'<span (class="weekly-reset-[^"]+"[^>]*)>', markup), [
                    f'class="weekly-reset-exhausted" style="--reset-orange-weight:{weight}%"',
                    'class="weekly-reset-unknown"',
                ])

    def test_weekly_reset_scale_uses_status_after_usage_store_refresh(self) -> None:
        home = self.review_root.parent / "home"
        configuration = Path(os.environ["CONF_DIR"])
        write_machine_config(configuration)
        claude = accounts.AccountStatus("~/.claude1", home / ".claude1", True, True, True,
                                       "claude1", "fixture-claude@example.invalid", "", (), (),
                                       accounts.McpServerDifferences())
        codex = accounts.CodexStatus("~/.codex2", home / ".codex2", True, True, "codex2",
                                    "fixture-codex@example.invalid", "spare", (), ())
        at = datetime.now(timezone.utc)
        weekly_claude = usage_store.StoredWindow(left=0, at=at.isoformat(),
                                                  resets=(at + timedelta(days=1)).isoformat())
        weekly_codex = usage_store.StoredWindow(left=0, at=at.isoformat(),
                                                 resets=(at + timedelta(days=4)).isoformat())
        claude_key = usage_store.key("Claude", claude.login)
        codex_key = usage_store.key("Codex", codex.login)
        stored = {claude_key: usage_store.StoredUsage(weekly=weekly_claude),
                  codex_key: usage_store.StoredUsage(weekly=weekly_codex)}

        def refresh_store(reading: accounts.StatusReading, **_settings: object) -> str:
            refreshed_at = (reading.checked_at + timedelta(seconds=1)).isoformat()
            updated = usage_store.StoredUsage(weekly={**weekly_codex, "at": refreshed_at})
            with usage_store.read_lock():
                usage_store.write({**stored, codex_key: updated})
            return ""

        with (scratch_account_home(home, {"USER_ZONE": "UTC"}, clear=False),
              patch.dict(os.environ, {"CONF_DIR": str(configuration)}),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(accounts, "account_statuses", return_value=[claude]),
              patch.object(accounts, "codex_statuses", return_value=[codex]),
              patch.object(accounts, "_status_workers_account",
                           return_value=accounts.CodexWorkersAccount("codex1", home / ".codex1")),
              patch.object(accounts, "group_accounts", return_value=accounts.GroupAccounts()),
              patch.object(accounts, "_read_local_role_sessions",
                           return_value=accounts.LocalRoleSessions({}, {}, (), (), (), False, frozenset())),
              patch.object(agent_accounts, "codex_credits_setting", return_value=agent_accounts.CreditsOff()),
              patch.object(usage_store, "load", wraps=usage_store.load) as load,
              patch.object(accounts_page, "logins_board", side_effect=refresh_store) as refresh):
            with usage_store.read_lock():
                usage_store.write(stored)
            accounts.record_accounts_page_observation()
            page = accounts_page.page()
        refresh.assert_called_once()
        load.assert_called_once_with()
        weights = cast(list[bytes],
                       re.findall(rb'class="weekly-reset-exhausted" style="--reset-orange-weight:([0-9.]+)%"', page))
        self.assertEqual(len(weights), 2)
        self.assertAlmostEqual(float(weights[0]), 50, delta=0.01)
        self.assertEqual(float(weights[1]), 100)

    def test_weekly_reset_colors_when_resets_tie_or_expire(self) -> None:
        exhausted = replace(status_row("claude1"), weekly_left_percent=0, roles=(), role_counts=())
        for days, expected in (
            (1, 'class="weekly-reset-exhausted" style="--reset-orange-weight:100%"'),
            (0, 'class="weekly-reset-unknown"'),
            (-1, 'class="weekly-reset-unknown"'),
        ):
            with self.subTest(days=days):
                first = replace(exhausted, resets_at=AT + timedelta(days=days))
                second = replace(first, label="claude2")
                reading = accounts.StatusReading((first, second), (), (), timezone.utc, AT)
                markup = accounts_page.board(reading)
                self.assertEqual(re.findall(r'<span (class="weekly-reset-[^"]+"[^>]*)>', markup), [expected] * 2)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser contrast")
    def test_weekly_reset_colors_show_room_running_sessions_and_time_until_reset(self) -> None:
        statusline = Path(os.environ["CONF_DIR"]) / "statusline.conf"
        _ = statusline.write_text(statusline.read_text(encoding="utf-8") + "background.codex-pair=#7896ff\n",
                                  encoding="utf-8")
        exhausted = replace(status_row("claude1"), weekly_left_percent=0, roles=(), role_counts=())
        rows = (
            replace(exhausted, weekly_left_percent=1, resets_at=AT + timedelta(days=30)),
            replace(exhausted, label="claude2", roles=("units",), role_counts=(accounts.RoleSessionCounts(0, 1, 0, 0),)),
            replace(exhausted, label="claude3", resets_at=AT + timedelta(days=1)),
            replace(exhausted, label="claude4", resets_at=AT + timedelta(days=4)),
            replace(exhausted, label="claude5", resets_at=AT + timedelta(days=8)),
            replace(exhausted, label="claude6", resets_at=AT + timedelta(days=13)),
            replace(exhausted, label="codex1", tool="codex", roles=("workers",), selected_roles=("workers",),
                    weekly_left_percent=1, codex_work_readiness=agent_accounts.CodexWorkAvailable()),
            replace(exhausted, label="codex2", tool="codex", roles=("spare",), resets_at=AT + timedelta(days=20),
                    codex_work_readiness=agent_accounts.CodexWorkExhausted(),
                    codex_weekly_freshness=accounts.CodexWeeklyFreshness.FRESH),
            replace(exhausted, label="codex3", tool="codex", weekly_left_percent=accounts.StatusUnavailable()),
        )
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT, first_next_moves=accounts.FirstNextMoveEntries())
        probe = """<script>
const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
const canvas=document.createElement('canvas').getContext('2d',{willReadFrequently:true});
const pixel=(...colors)=>{
 canvas.clearRect(0,0,1,1);
 for(const color of colors){canvas.fillStyle=color;canvas.fillRect(0,0,1,1);}
 return [...canvas.getImageData(0,0,1,1).data].slice(0,3);
};
const luminance=pixel=>{
 const channels=pixel.map(value=>value/255);
 const linear=channels.map(value=>value<=0.04045 ? value/12.92 : ((value+0.055)/1.055)**2.4);
 return linear.reduce((sum,value,index)=>sum+value*[0.2126,0.7152,0.0722][index],0);
};
const contrast=(base,ink)=>(Math.max(base,ink)+0.05)/(Math.min(base,ink)+0.05);
const background=node=>getComputedStyle(node).backgroundColor;
const fill=cell=>pixel(background(cell.closest('.card')),background(cell.closest('tr')),background(cell.parentElement));
try{
 const cells=[...document.querySelectorAll('.accounts-table td > [class^=weekly-reset-]')];
 const ready=cells.filter(cell=>cell.matches('.weekly-reset-ready'));
 const exhausted=cells.filter(cell=>cell.matches('.weekly-reset-exhausted'));
 const labels=spans=>spans.map(cell=>cell.closest('tr').dataset.accountRow).join(',');
 check(labels(ready)==='claude1,claude2,codex1','Accounts with room or a running session use green.');
 check(labels(exhausted)==='claude3,claude4,claude5,claude6,codex2','Exhausted accounts use the gradient.');
 check(labels(cells.filter(cell=>cell.matches('.weekly-reset-unknown')))==='codex3','Unknown keeps the default color.');
 const weightProperty='--reset-orange-weight';
 const weights=exhausted.map(cell=>cell.style.getPropertyValue(weightProperty));
 check(weights.join(',')==='10%,40%,60%,76.666667%,100%',
  'The orange weight follows the time from the reading to the furthest exhausted reset.');
 const paired=cells.filter(cell=>cell.closest('tr').matches('.auto-pair'));
 check(labels(paired)==='codex1,codex2','The pair includes an available account and an exhausted account.');
 for(const theme of ['light','dark']){
  document.documentElement.dataset.theme=theme;
  const inks=cells.map(cell=>getComputedStyle(cell.firstElementChild || cell).color);
  const readyInks=ready.map(cell=>inks[cells.indexOf(cell)]);
  check(new Set(readyInks).size===1 && new Set(inks).size===7,theme+' has green and five distinct gradient colors.');
  check(fill(paired[0]).join(',')!==fill(cells[0]).join(','),theme+' has a tinted pair background.');
  for(const state of ['default','hover','limit']){
   for(const [index,cell] of cells.entries()){
    const row=cell.closest('tr');
    const tint=row.style.backgroundColor;
    if(state==='hover') cell.parentElement.style.backgroundColor='var(--hover)';
    if(state==='limit' && paired.includes(cell)){
     const color=theme==='dark' ? 'white' : 'black';
     row.style.backgroundColor='color-mix(in srgb,'+color+' TINT_PERCENT%,transparent)';
    }
    const base=luminance(fill(cell));
    const ink=luminance(pixel(inks[index]));
    const ratio=contrast(base,ink);
    check(ratio>=4.5,[theme,row.dataset.accountRow,state,ratio.toFixed(2)].join(' '));
    if(cell===paired[1]){
     const savedWeight=cell.style.getPropertyValue(weightProperty);
     for(let weight=0;weight<=100;weight++){
      cell.style.setProperty(weightProperty,weight+'%');
      const gradientInk=luminance(pixel(getComputedStyle(cell.firstElementChild || cell).color));
      const gradientRatio=contrast(base,gradientInk);
      check(gradientRatio>=4.5,[theme,state,weight+'%',gradientRatio.toFixed(2)].join(' '));
     }
     cell.style.setProperty(weightProperty,savedWeight);
    }
    cell.parentElement.style.removeProperty('background-color');
    row.style.backgroundColor=tint;
   }
  }
 }
}catch(error){failures.push(String(error));}
fetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>""".replace("TINT_PERCENT", str(accounts_page.PAIR_TINT_PERCENT))
        page = ('<!doctype html><html><head>' + accounts_page.STYLE + '</head><body>'
                + accounts_page.board(reading) + probe + '</body></html>').encode()
        self.assertEqual(firefox_probe_results(page), [[]])

    def test_account_and_role_sort_orders_use_full_values_and_keep_missing_values_last(self) -> None:
        reading = sort_reading()
        reading = replace(reading, rows=tuple(
            replace(row, weekly_left_percent=10.1 if row.label == "claude2" else 10.2)
            if row.label in ("claude1", "claude2") else row for row in reading.rows))
        markup = accounts_page.board(reading)
        accounts_order = rendered_sort_orders(markup, "accounts")
        roles_order = rendered_sort_orders(markup, "roles")
        for key, order in {
            "account": [0, 1, 2, 3, 4, 5, 6], "account-reverse": [6, 5, 4, 2, 3, 0, 1],
            "left": [5, 2, 3, 0, 1, 4, 6], "left-reverse": [0, 1, 2, 3, 5, 4, 6],
            "credits": [6, 2, 3, 0, 1, 5, 4], "credits-reverse": [5, 0, 1, 2, 3, 6, 4],
            "resets": [5, 6, 2, 3, 0, 1, 4], "resets-reverse": [0, 1, 2, 3, 6, 5, 4],
            "enabled": [6, 0, 1, 2, 3, 4, 5], "enabled-reverse": [6, 0, 1, 2, 3, 4, 5],
        }.items():
            with self.subTest(key=key):
                self.assertEqual(accounts_order[key], order)
        for key, order in {
            "role": [0, 1, 2, 3, 4, 5], "role-reverse": [5, 4, 3, 0, 1, 2],
            "busy": [0, 1, 2, 3, 4, 5], "busy-reverse": [5, 0, 1, 2, 3, 4],
            "idle": [5, 0, 1, 2, 3, 4], "idle-reverse": [4, 3, 0, 1, 2, 5],
        }.items():
            with self.subTest(key=key):
                self.assertEqual(roles_order[key], order)

    def test_the_enabled_column_shows_claude_and_codex_credit_switches(self) -> None:
        readings = (replace(status_row("claude1"), claude_credit_use=agent_accounts.CreditsOn()),
                    replace(status_row("codex1"), tool="codex"),
                    replace(status_row("codex2"), tool="codex", use_credits=True),
                    replace(status_row("~/.codex4"), tool="codex"), status_row("claude2"),
                    replace(status_row("codex 3"), tool="codex"), status_row("codex4"))
        markup = accounts_page.board(accounts.StatusReading(readings, (), (), timezone.utc, AT))
        for label, state in (("claude1", "true"), ("claude2", "false"), ("codex1", "false"), ("codex2", "true")):
            with self.subTest(label=label):
                row = re.search(rf'<tr[^>]*data-account-row="{label}">(.+?)</tr>', markup, re.S)
                assert row is not None
                self.assertTrue(row[1].endswith(
                    f'<td class="left"><button type="button" class="setting-switch" role="switch" aria-checked="{state}" '
                    + f'aria-label="Credit use for {label}" data-credit-account="{label}"></button></td>'))
        unnamed = re.search(r'<tr[^>]*data-account-row="~/\.codex4">(.+?)</tr>', markup, re.S)
        assert unnamed is not None
        self.assertTrue(unnamed[1].endswith('<td class="left"><span class="default"></span></td>'))
        for label in ("codex 3", "codex4"):
            self.assertNotIn(f'data-credit-account="{label}"', markup)
        order = rendered_sort_orders(markup, "accounts")["enabled"]
        labels = re.findall(r'data-account-row="([^"]+)"', markup)
        for enabled, disabled in (("claude1", "claude2"), ("codex2", "codex1")):
            self.assertLess(order.index(labels.index(enabled)), order.index(labels.index(disabled)))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required to check the Accounts table width.")
    def test_the_accounts_table_shows_the_credit_switches_at_desktop_width(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        _ = write_config_fixture(conf.path("review_links"), "accounts_quota_warning_percent=10\n")
        reading = sort_reading()
        claude2, claude1, claude3, codex1, codex2 = reading.rows
        credits = agent_accounts.ClaudeCreditUsage(agent_accounts.ClaudeProviderCreditUse.ENABLED,
                                                 balance_usd=1200.2, spent_usd=40, limit_usd=2000)
        rows = (replace(claude2, fable_left_percent=100, claude_credit_use=agent_accounts.CreditsOn(),
                        claude_credits=credits),
                claude1, claude3, codex1,
                replace(codex2, weekly_left_percent=0, credit_read_at=AT, credits=1100))
        history = run_out.AccountReadingHistory({}, {
            "codex2": [run_out.CreditReading(AT - timedelta(minutes=age), 1200)
                       for age in range(60, 0, -10)],
        })
        with (patch.object(accounts, "read_status",
                           return_value=replace(reading, rows=rows, zone=ZoneInfo("America/New_York"))),
              patch.object(run_out, "read_page_history", return_value=history)):
            page = accounts_page.page()
        self.assertIn(b">100.0 credits</td>", page)
        probe = b"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const table=document.querySelector('.accounts-table'),scroll=table.parentElement;
 const switches=[...table.querySelectorAll('[data-credit-account]')];
 const enabled=table.querySelector('[data-account-sort=enabled]');
 const resize=async width=>{
  frameElement.style.width=width+'px';
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 };
 try{
  enabled.click();
  for(const font of ['', '"DejaVu Sans", sans-serif']){
   table.style.fontFamily=font;
   for(const width of [1196,1440,1920]){
    await resize(width);
    const label=(font || 'console font stack')+' at '+width;
    const bounds=scroll.getBoundingClientRect();
    const arrow=enabled.querySelector('.sort-arrow');
    check(scroll.scrollWidth===scroll.clientWidth,label+': the Accounts table fits');
    check(document.documentElement.scrollWidth<=innerWidth,label+': the page fits');
    check(switches.length===5 && switches.every(button=>button.getBoundingClientRect().right<=bounds.right),
     label+': each account switch is visible');
    check(getComputedStyle(arrow).visibility==='visible' && arrow.getBoundingClientRect().right<=bounds.right-4,
     label+': the enabled sort arrow is visible with room to its right');
   }
  }
  table.style.fontFamily='';
  await resize(390);
  check(scroll.scrollWidth>scroll.clientWidth && getComputedStyle(scroll).overflowX==='auto',
   'the Accounts table scrolls inside its card on a phone');
  check(document.documentElement.scrollWidth<=innerWidth,'the page fits the phone');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        self.assertEqual(firefox_probe_results(page.replace(b"</body>", probe + b"</body>")), [[]])

    def test_claude_credit_cells_show_the_provider_state_amounts_and_read_time(self) -> None:
        stale_after = timedelta(minutes=17)
        _ = write_config_fixture(conf.path("accounts"), f"usage_stale_minutes={stale_after // timedelta(minutes=1)}\n")
        make_row = cast(Callable[..., accounts.StatusRow], getattr(accounts, "_status_row"))
        login = "fixture@example.invalid"
        status = accounts.AccountStatus("~/.claude1", self.review_root / ".claude1", True, True, True,
                                        "claude1", login, "", (), (), accounts.McpServerDifferences())
        zone = ZoneInfo("America/New_York")
        now = AT + timedelta(minutes=1)
        for case in CLAUDE_CREDIT_CASES:
            with self.subTest(case=case.name):
                credits = agent_accounts.claude_credit_usage(case.response)
                weekly = agent_accounts.Quota("Weekly", 100, AT + timedelta(days=1))
                usage_store.save([agent_accounts.Report("Claude", email=login, quotas=[weekly], claude_credits=credits)], AT)
                recorded = usage_store.load()[usage_store.key("Claude", login)]
                row = make_row(status, recorded, now, ())
                self.assertEqual(row.claude_credit_use, agent_accounts.CreditsOn())
                markup = accounts_page.board(accounts.StatusReading((row,), (), (), zone, now))
                line = markup.split('data-account-row="claude1"', 1)[1].split("</tr>", 1)[0]
                cells = cast(list[str], re.findall(r'<td[^>]*>.*?</td>', line, re.S))
                self.assertEqual(cells[13], f'<td class="right" title="Read Sun 11-15 10:00 EST">{case.cell}</td>')
                self.assertIn("The weekly quota is used up.", cells[6])
                later = AT + stale_after + timedelta(seconds=1)
                stale = make_row(status, recorded, later, ())
                self.assertEqual(stale.claude_credits, agent_accounts.NoClaudeCreditReading())
                markup = accounts_page.board(accounts.StatusReading((stale,), (), (), zone, later))
                line = markup.split('data-account-row="claude1"', 1)[1].split("</tr>", 1)[0]
                cells = cast(list[str], re.findall(r'<td[^>]*>.*?</td>', line, re.S))
                self.assertEqual(cells[13], '<td class="right">—</td>')

    def test_the_credit_switch_shows_pending_success_and_failure(self) -> None:
        reading = sort_reading()
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.dict(os.environ, {"AGENT_NOTES_DIR": str(self.review_root.parent / "agents")})):
            page = accounts_page.page()
        assert_shared_switches(self, page)
        source = page.decode()
        setup = r"""<script>
const realFetch=window.fetch.bind(window), requests=[];
window.fetch=(url,options)=>{
 if(url.endsWith('/confirm')) return Promise.resolve(Response.json({}));
 if(url!==location.pathname) return realFetch(url,options);
 if(options?.method==='POST') return new Promise(reply=>{
  requests.push({reply,form:Object.fromEntries(new URLSearchParams(options.body))});
 });
 return new Promise(()=>{});
};
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 // The page reads each reply in its own time. Wait for the result, not for a number of frames.
 const until=async(test,label)=>{
  for(const end=performance.now()+300000;performance.now()<end;await paint()) if(test()) return;
  throw Error(label);
 };
 try{
  const off=document.querySelector('[data-credit-account=codex1]');
  const on=document.querySelector('[data-credit-account=codex2]');
  const status=document.querySelector('[data-color-save-error]');
  off.click();
  check(!off.disabled && off.getAttribute('aria-checked')==='true','the switch shows on and stays usable');
  off.click();
  check(off.getAttribute('aria-checked')==='false','a second press shows off during the first save');
  off.click();
  check(requests.length===1 && off.getAttribute('aria-checked')==='true','the later presses wait for the first save');
  check(JSON.stringify(requests[0].form)===JSON.stringify({credit_account:'codex1',credit_use:'on'}),
   'the request names the account and on');
  on.click();
  check(on.getAttribute('aria-checked')==='false','another switch shows off');
  check(JSON.stringify(requests[1].form)===JSON.stringify({credit_account:'codex2',credit_use:'off'}),
   'the second request names the account and off');
  requests[1].reply(Response.json({state:'saved'}));await paint();
  check(on.getAttribute('aria-checked')==='false','success keeps the requested state');
  requests[0].reply(Response.json({reason:'first failure',credit_use:false},{status:400}));
  await until(()=>requests.length===3,'the last press follows the first save');await paint();
  check(status.hidden && off.getAttribute('aria-checked')==='true','the result of an older press changes nothing');
  check(requests[2].form.credit_use==='on','the last press follows and the press between is replaced');
  requests[2].reply(Response.json({reason:'fixture failure',credit_use:false},{status:400}));
  await until(()=>!status.hidden,'the page shows the second failure');
  check(off.getAttribute('aria-checked')==='false','failure shows the live state');
  check(status.textContent.startsWith('codex1: fixture failure'),'the page shows the save error');
  off.click();
  await until(()=>requests.length===4,'the press after a failure sends a request');
  requests[3].reply(Response.json({reason:'no live state'},{status:400}));
  await until(()=>!status.hidden,'the page shows the last failure');
  check(off.getAttribute('aria-checked')==='false','the switch keeps the previous state without a live state');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        page = source.replace("</head>", setup + "</head>").replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def test_shared_account_renders_one_details_row_and_one_added_role_row(self) -> None:
        rows = (
            replace(status_row("claude1"), roles=("units", "producers"), selected_roles=("units", "producers")),
            replace(status_row("codex1"), tool="codex", roles=("spare",)),
        )
        markup = accounts_page.board(accounts.StatusReading(rows, (), (), timezone.utc, AT))
        table = markup.split('aria-label="Accounts"', 1)[1].split("</table>", 1)[0]
        lines = cast(list[str], re.findall(r'<tr data-account-row="[^"]+">(.*?)</tr>', table, re.S))
        first, added, spare = (cast(list[str], re.findall(r'<td[^>]*>(.*?)</td>', line, re.S)) for line in lines)
        self.assertIn(">claude1</span>", first[1])
        self.assertIn('data-color-text="role.unit-director">units</span>', first[7])
        self.assertIn(">producers</span>", added[7])
        self.assertIn('data-move-account="claude1" data-move-group="producers"', added[9])
        self.assertEqual(added[:7] + added[10:], [""] * 12)
        self.assertIn(">codex1</span>", spare[1])
        self.assertEqual(spare[7:9], ["", ""])
        self.assertNotIn("spare", markup)
        self.assertNotIn("✓", markup)
        orders = rendered_sort_orders(markup, "accounts")
        self.assertEqual(orders["role"], [1, 0, 2])
        self.assertEqual(orders["role-reverse"], [0, 1, 2])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_max_context_rounds_labels_and_keeps_the_last_saved_value(self) -> None:
        registry = Path(os.environ["CONF_DIR"]) / "models.conf"
        _ = registry.write_text("[compact_windows]\nproducer=300000\nunit=283800\n", encoding="utf-8")
        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(accounts, "read_status", return_value=sort_reading())):
            markup = accounts_page.page()
        posts: list[bytes] = []

        def post(payload: bytes) -> tuple[int, bytes]:
            posts.append(payload)
            if len(posts) == 1:
                return 400, b'{"reason":"Fixture write failed."}'
            return 200, b'{"state":"saved","window":284000,"notice":""}'

        probe = b"""<script>
(async()=>{
 const errors=[];
 const check=(ok,label)=>{if(!ok) throw Error(label);};
 const until=async(test,label)=>{
  for(let frame=0;frame<300;frame++){if(test()) return;await new Promise(requestAnimationFrame);}
  throw Error(label);
 };
 try{
  const pencil=document.querySelector('[data-context-edit]');
  const saved=document.querySelector('#context-value-units');
  const draft=document.querySelector('#context-draft-units');
  check(pencil?.getAttribute('aria-pressed')==='false','Edit mode starts closed.');
  check(saved.textContent==='251k','Round the saved value.');
  check(saved.nextElementSibling.textContent==='Saves 283,800 so the session compacts at 250,800','Keep the exact tooltip.');
  pencil.click();
  check(draft.textContent==='251k','Round the draft value.');
  const editor=draft.closest('[data-context-editor]');
  const minus=editor.querySelector('[data-context-step="-1"]');
  const plus=editor.querySelector('[data-context-step="1"]');
  const button=editor.querySelector('[data-context-save]');
  for(let step=0;step<40;step++) minus.click();
  check(draft.textContent==='200k' && minus.disabled,'Stop at 200k.');
  plus.click();
  check(draft.textContent==='225k','Increase by 25k.');
  for(let step=0;step<40;step++) plus.click();
  check(draft.textContent==='950k' && plus.disabled,'Stop at 950k.');
  const failure=document.querySelector('[data-color-save-error]');
  button.click();
  check(saved.textContent==='950k' && saved.dataset.contextValue==='983000','Show the pressed value at the press.');
  await until(()=>failure.textContent.startsWith('Fixture write failed.'),'Show the write error.');
  check(draft.textContent==='251k' && saved.dataset.contextValue==='283800','Restore the last value after a failure.');
  button.click();
  check(saved.textContent==='251k' && saved.dataset.contextValue==='284000','Show the second value at the press.');
  await until(()=>failure.hidden,'Clear the write error when the save succeeds.');
  check(saved.isConnected && saved.dataset.contextValue==='284000','Update the same page after Save.');
  check(draft.nextElementSibling.textContent==='Saves 284,000 so the session compacts at 251,000','Show the saved window.');
 }catch(error){errors.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(errors)});
})();</script>"""
        self.assertEqual(firefox_probe_results(markup.replace(b"</body>", probe + b"</body>"), post_page=post), [[]])
        self.assertEqual(posts, [b"context_role=unit&context_tokens=950000", b"context_role=unit&context_tokens=251000"])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_max_context_default_changes_the_draft_until_save(self) -> None:
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        _ = registry.write_text("[compact_windows]\nproducer=400000\nunit=auto\n", encoding="utf-8")
        with patch.object(accounts, "read_status", return_value=sort_reading()):
            markup = accounts_page.page()
        posts: list[bytes] = []

        def post(payload: bytes) -> tuple[int, bytes]:
            posts.append(payload)
            return 200, b'{"state":"saved","window":0,"notice":""}'

        probe = b"""<script>
(async()=>{
 const errors=[];
 const check=(ok,label)=>{if(!ok) throw Error(label);};
 try{
  const pencil=document.querySelector('[data-context-edit]');
  const units=document.querySelector('[data-context-editor="unit"]');
  const producers=document.querySelector('[data-context-editor="producer"]');
  const unitDefault=units.querySelector('[data-context-default]');
  const useDefault=producers.querySelector('[data-context-default]');
  const draft=producers.querySelector('[data-context-draft]');
  const saved=document.querySelector('#context-value-producers');
  const save=producers.querySelector('[data-context-save]');
  check(unitDefault.textContent==='Default (367k)' && unitDefault.disabled,'The inherited value disables Default.');
  check(!useDefault.disabled && draft.textContent==='367k','The explicit 400k window enables Default on load.');
  check(useDefault.nextElementSibling===save,'Default sits beside Save.');
  pencil.click();
  useDefault.click();
  check(draft.textContent==='367k' && useDefault.disabled,'Default sets the draft and disables its button.');
  check(saved.dataset.contextValue==='400000' && !save.disabled,'Default leaves the saved window until Save.');
  pencil.click();
  pencil.click();
  check(!useDefault.disabled && draft.dataset.contextDraft==='367000','Reopening restores the explicit draft and enables Default.');
  useDefault.click();
  producers.querySelector('[data-context-step="1"]').click();
  check(draft.textContent==='375k' && !useDefault.disabled,'A step away from Default enables it.');
  useDefault.click();
  const finished=new Promise(resolve=>{
   const observer=new MutationObserver(()=>{observer.disconnect();resolve();});
   observer.observe(saved,{attributes:true,attributeFilter:['data-context-value']});
  });
  save.click();
  await finished;
  check(saved.dataset.contextValue==='' && saved.textContent==='367k','Save shows the inherited value.');
  check(saved.nextElementSibling.textContent.startsWith('Claude default:'),'Save shows the default tooltip.');
  check(useDefault.disabled,'Default stays disabled after Save.');
 }catch(error){errors.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(errors)});
})();</script>"""
        self.assertEqual(firefox_probe_results(markup.replace(b"</body>", probe + b"</body>"), post_page=post), [[]])
        self.assertEqual(posts, [b"context_role=producer&context_tokens=auto"])

    def test_max_context_default_saves_auto_and_updates_the_cache(self) -> None:
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        _ = registry.write_text("[compact_windows]\nproducer=383000\nunit=283800\n", encoding="utf-8")
        cache = serve.AccountsPageCache()
        with patch.object(accounts, "read_status", return_value=sort_reading()):
            cache.page = accounts_page.page()
            saved = cache.save_context("producer", "auto")
            assert isinstance(saved, accounts_page.ContextWindowSaved)
            self.assertIs(saved.window, models_registry.AutomaticWindow.AUTO)
            fresh = accounts_page.page()

        self.assertEqual(models_registry.checked_compact_windows(registry.read_text(encoding="utf-8")),
                         {"producer": "auto", "unit": "283800"})
        self.assertEqual(models_registry.compact_window_arguments("producer"), [])
        for page in (cache.page, fresh):
            self.assertIn(b'id="context-value-producers" data-context-value="" tabindex="0"', page)
            self.assertIn(b'data-context-value="283800"', page)
            self.assertIn(b'data-context-default disabled>Default (367k)</button>', page)
            self.assertNotIn(b'data-context-value="383000"', page)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_failed_refresh_keeps_the_servers_confirmed_default(self) -> None:
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        _ = registry.write_text("[compact_windows]\nproducer=400000\n", encoding="utf-8")
        with patch.object(accounts, "read_status", return_value=sort_reading()):
            stale = accounts_page.page()
        failed = accounts_page.with_saved_context(stale, "producer", models_registry.AutomaticWindow.AUTO)
        failed = failed.replace(b'data-page-facts', b'data-page-facts data-read-error="The Accounts render failed."', 1)
        setup = """<script>
const realFetch=fetch;
window.fetch=(url,options)=>url===location.pathname && options?.cache==='no-store'
 ? Promise.resolve(new Response(FAILED_PAGE)) : realFetch(url,options);
</script>""".replace("FAILED_PAGE", json.dumps(failed.decode()).replace("</", "<\\/")).encode()
        probe = b"""<script>
(async()=>{
 const failures=[];
 const view=document.querySelector('[data-accounts]');
 const value=()=>document.querySelector('#context-value-producers');
 try{
  if(value().dataset.contextValue!=='400000') throw Error('The tab must start with the explicit window.');
  const refresh=new Promise((resolve,reject)=>{
   const observer=new MutationObserver(()=>{
    if(view.isConnected) return;
    observer.disconnect();clearTimeout(deadline);resolve();
   });
   const deadline=setTimeout(()=>{observer.disconnect();reject(Error('Accounts did not refresh.'));},5000);
   observer.observe(view.parentElement,{childList:true});
  });
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await refresh;
  if(value().dataset.contextValue!=='' || !value().nextElementSibling.textContent.startsWith('Claude default:')){
   throw Error('The refresh must keep the server default.');
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = stale.replace(b"</head>", setup + b"</head>").replace(b"</body>", probe + b"</body>")
        self.assertEqual(firefox_probe_results(markup), [[]])

    def test_max_context_keeps_the_last_render_when_the_registry_is_unreadable(self) -> None:
        registry = Path(os.environ["CONF_DIR"]) / "models.conf"
        _ = registry.write_text("[compact_windows]\nunit=283800\n", encoding="utf-8")
        cache = serve.AccountsPageCache()

        def render() -> accounts_page.AccountsRender:
            return accounts_page.AccountsRender(accounts_page.page(), .1, time.time())

        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(accounts, "read_status", return_value=sort_reading()),
              patch.object(accounts_page, "render_with_facts", new=render), redirect_stderr(StringIO())):
            good = cache.get()
            self.assertIn(b'data-context-value="283800"', good)
            registry.unlink()
            unavailable = cache.get()
            self.assertIn(b'data-context-value="283800"', unavailable)
            self.assertIn(b'data-read-error="The Accounts render failed."', unavailable)
            _ = registry.write_text("[compact_windows]\nunit=308000\n", encoding="utf-8")
            recovered = cache.get()
            self.assertIn(b'data-context-value="308000"', recovered)
            self.assertNotIn(b"data-read-error=", recovered)

    def test_max_context_keeps_the_last_windows_when_a_section_header_is_malformed(self) -> None:
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        _ = registry.write_text("[compact_windows]\nunit=283800\n", encoding="utf-8")
        cache = serve.AccountsPageCache()

        def render() -> accounts_page.AccountsRender:
            return accounts_page.AccountsRender(accounts_page.page(), .1, time.time())

        with (patch.object(accounts, "read_status", return_value=sort_reading()),
              patch.object(accounts_page, "render_with_facts", side_effect=render), redirect_stderr(StringIO()) as errors):
            self.assertIn(b'data-context-value="283800"', cache.get())
            _ = registry.write_text("[compact_windows\nunit=308000\n", encoding="utf-8")
            failed = cache.get()
        self.assertIn(b'data-read-error="The Accounts render failed."', failed)
        self.assertIn(b'data-context-value="283800"', failed)
        self.assertIn("Invalid model registry section header", errors.getvalue())

    def test_accounts_refresh_gives_the_context_snapshot_to_each_registry_reader(self) -> None:
        families = "[claude.families]\nfable=fable\nopus=claude-opus-5-5\n"
        first = "[compact_windows]\nunit=283800\n[roles]\nunit=claude:fable:high\n" + families
        newer = "[compact_windows]\nunit=308000\n[roles]\nunit=claude:opus:high\n" + families
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        physical_reads = iter((first, newer))
        read_paths: list[Path] = []
        read_file = conf_reads.read_text
        reading = accounts.StatusReading(
            (replace(status_row("claude1"), selected_roles=("units",)),), (), (), timezone.utc, AT,
            first_next_moves=accounts.FirstNextMoveEntries())

        def read_text(path: str | os.PathLike[str]) -> str:
            if Path(path) == registry:
                read_paths.append(registry)
                return next(physical_reads)
            return read_file(path)

        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(conf_reads, "read_text", side_effect=read_text)):
            page = accounts_page.page()
        self.assertIn(b'data-context-value="283800"', page)
        self.assertIn(b'data-move-group="units" data-move-default-measure="fable"', page)
        self.assertEqual(read_paths, [registry])

    def test_max_context_tooltips_distinguish_the_saved_window_from_the_next_save(self) -> None:
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        _ = registry.write_text("[compact_windows]\nunit=283800\n", encoding="utf-8")
        with patch.object(accounts, "read_status", return_value=sort_reading()):
            page = accounts_page.page()
        self.assertIn(b'id="context-value-units-tip" hidden>Saves 283,800 so the session compacts at 250,800</span>', page)
        self.assertIn(b'id="context-draft-units-tip" hidden>Saves 284,000 so the session compacts at 251,000</span>', page)

    def test_max_context_save_uses_the_registry_format(self) -> None:
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        installed = "[compact_windows]\nunit=283800\nproducer=300000\n"
        for source, expected in (
            (installed, {"compact_windows": {"unit": "284000", "producer": "300000"}}),
            (installed + "[roles]\nunit=claude:opus:high\n", {
                'compact_windows': {'unit': '284000', 'producer': '300000'},
                'roles': {'unit': 'claude:opus:high'},
            }),
        ):
            with self.subTest(source=source), patch.dict(os.environ, {"MODELS_CONFIG_PUBLISH": "0"}):
                _ = registry.write_text(source, encoding="utf-8")
                saved = accounts_page.save_context("unit", "251000")
                self.assertEqual(saved, accounts_page.ContextWindowSaved("unit", 284000))
                self.assertEqual(models_registry.parse_registry(registry.read_text(encoding="utf-8")), expected)

    def test_context_recovery_keeps_the_publication_warning(self) -> None:
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        _ = registry.write_text("[compact_windows]\nunit=283800\n")
        self.review_root.mkdir(exist_ok=True)
        save = models_registry.save_compact_window

        def offline(role: models_registry.CompactRole, window: models_registry.CompactWindow) -> models_registry.SavedRegistry:
            return save(role, window)._replace(publication=models_registry.RegistryPublication.UNCONFIRMED, detail="Offline.")

        with patch.dict(os.environ, MODELS_CONFIG_PUBLISH="0"):
            with patch.object(models_registry, "save_compact_window", offline):
                result = accounts_page.save_context("unit", "251000")
            assert isinstance(result, accounts_page.ContextWindowSaved)
            self.assertIn("Offline.", result.notice)
            request = b"context_role=unit&context_tokens=251000"
            receipt = save_receipts.check(accounts_page.PAGE_PATH, {}, request, send_hold.new_hold_id())
            self.assertEqual(receipt, save_receipts.Done({"state": "saved", "window": 284000, "notice": result.notice}))
            self.assertEqual(accounts_page.save_context("unit", "251000"), result)
            _ = accounts_page.save_context("unit", "252000")
            self.assertEqual(accounts_page.context_notice("unit", 284000), "")

    def test_roles_shows_the_test_route_without_changing_live_rows(self) -> None:
        live = replace(status_row("claude1"), roles=("producers",), selected_roles=("producers",))
        test = replace(status_row("claude3"), roles=("test_producer",),
                       named_sessions_by_role={"test_producer": (accounts.NamedSession("fixture-producer", "busy"),)})
        reading = accounts.StatusReading((live, test), (), (), timezone.utc, AT,
                                         first_next_moves=first_moves(claude_move("producers", "claude2")))
        routes = role_map.test_accounts({"test": {"claude": "claude3", "codex": "codex1"}})

        def role_row(reading: accounts.StatusReading, role: str) -> str:
            table = accounts_page.board(reading).split('<h2>Roles</h2>', 1)[1]
            return table.split(f">{role}</span>", 1)[1].split("</tr>", 1)[0]

        routed = replace(reading, test_routes=routes)
        test_row = role_row(routed, "test_producer")
        self.assertIn('<td class="left"><span class="default bold">claude3</span></td>', test_row)
        self.assertNotIn("no account", test_row)
        for role in ("producers", "showrunners", "units", "workers"):
            with self.subTest(role=role):
                self.assertEqual(role_row(routed, role), role_row(reading, role))

    def test_roles_shows_a_changed_test_route_before_sessions_move(self) -> None:
        claude = replace(status_row("claude3"), roles=("test_producer",),
                         named_sessions_by_role={"test_producer": (accounts.NamedSession("claude-producer", "busy"),)})
        codex = replace(status_row("codex1"), tool="codex", roles=("test_producer", "test_unit"),
                        role_counts=(accounts.RoleSessionCounts(1, 0, 0, 0), accounts.RoleSessionCounts(1, 0, 0, 0)))
        reading = accounts.StatusReading((claude, codex), (), (), timezone.utc, AT)

        def row(role: str, route: role_map.TestAccounts) -> str:
            table = accounts_page.board(replace(reading, test_routes=route)).split('<h2>Roles</h2>', 1)[1]
            return table.split(f">{role}</span>", 1)[1].split("</tr>", 1)[0]

        def account_cell(*labels: str) -> str:
            spans = ", ".join(rf'<span class="default bold"[^>]*>{re.escape(label)}</span>' for label in labels)
            return f'<td class="left">{spans}</td>'

        self.assertRegex(row("test_producer", role_map.TestAccounts("claude3", "codex1")), account_cell("claude3", "codex1"))
        changed = role_map.TestAccounts("claude4", "codex2")
        producer = row("test_producer", changed)
        self.assertRegex(producer, account_cell("claude4", "codex2"))
        self.assertNotIn("no account", producer)
        self.assertRegex(row("test_unit", changed), account_cell("codex2"))
        self.assertIn('<td class="left"><span class="inactive">no account</span></td>',
                      row("test_unit", role_map.TestAccounts(claude="claude4")))

    def test_roles_shows_each_account_and_keeps_the_total(self) -> None:
        rows = (
            replace(status_row("claude1"), roles=("units", "producers"),
                    role_counts=(accounts.RoleSessionCounts(7, 0, 2, 1), accounts.RoleSessionCounts(0, 0, 0, 0)),
                    named_sessions_by_role={"units": (accounts.NamedSession("tile", "paused"),)}),
            replace(status_row("claude2"), selected_roles=("units",),
                    role_counts=(accounts.RoleSessionCounts(2, 3, 0, 4),),
                    named_sessions_by_role={"units": (accounts.NamedSession("report", "exited"),)}),
            replace(status_row("claude3"), roles=("producers",), selected_roles=("producers",),
                    role_counts=(accounts.RoleSessionCounts(8, 0, 0, 0),)),
        )
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT,
                                         first_next_moves=first_moves(claude_move("units", "claude1")))
        markup = accounts_page.board(reading)
        roles_table = markup.split('<h2>Roles</h2>', 1)[1]
        units, other, _ = roles_table.split(">units</span>", 1)[1].split("</tr>", 2)
        self.assertIn('data-color-text="account.claude2">claude2</span></td>', units)
        self.assertNotIn("next-cell", units + other)
        self.assertTrue(other.startswith('<tr>' + '<td class="left"></td>' * 3))
        self.assertIn('<span class="default bold" style="color:#af875f">claude1</span>', other)
        self.assertNotIn("data-color-text", other)
        self.assertNotIn("data-role-counts", units + other)
        self.assertIn("4 not running: 4 exited (report, 3 names unknown)", units)
        self.assertIn("3 not running: 2 paused (tile, 1 name unknown), 1 exited (names unknown)", other)
        for row, expected in ((units, ["2", "3", "9", "0"]), (other, ["7", "0", "10", ""])):
            self.assertEqual(re.findall(r'<td class="right">(.*?)</td>', NOT_RUNNING_SLOT.sub("", row)), expected)
        total = roles_table.split("<tr data-summary>", 1)[1].split("</tr>", 1)[0]
        self.assertEqual(re.findall(r'<td class="right">(.*?)</td>', NOT_RUNNING_SLOT.sub("", total)),
                         [f'<span class="default">{value}</span>' for value in (17, 3, 27)] + ["0"])
        orders = rendered_sort_orders(markup, "roles")
        self.assertEqual(orders["busy"][:3], [2, 3, 0])
        self.assertEqual(orders["busy-reverse"][:3], [0, 2, 3])
        producers = roles_table.split(">producers</span>", 1)[1].split("</tr>", 1)[0]
        self.assertNotIn("data-role-counts", producers)

    def test_workers_row_keeps_a_running_claude_worker_with_codex_selected(self) -> None:
        rows = (replace(status_row("claude1"), roles=("workers",)),
                replace(status_row("codex1"), tool="codex", roles=("workers",), selected_roles=("workers",),
                        role_counts=(accounts.RoleSessionCounts(0, 0, 0, 0),)))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT, first_next_moves=accounts.FirstNextMoveEntries())
        with patch.object(quota_state, "no_worker_mode", return_value=False):
            roles = accounts_page.board(reading).split('<h2>Roles</h2>', 1)[1]
        workers, other, _ = roles.split(">workers</span>", 1)[1].split("</tr>", 2)
        self.assertIn("codex1", workers)
        self.assertIn("claude1", other)
        self.assertEqual(re.findall(r'<td class="right">(.*?)</td>', NOT_RUNNING_SLOT.sub("", other)), ["1", "0", "1", ""])

    def test_roles_count_no_workers_when_workers_have_no_capacity(self) -> None:
        rows = (replace(status_row("claude1"), selected_roles=("units",),
                        role_counts=(accounts.RoleSessionCounts(2, 3, 0, 0),)),
                replace(status_row("codex1"), tool="codex", roles=("workers",), selected_roles=("workers",),
                        role_counts=(accounts.RoleSessionCounts(0, 17, 0, 0),)))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT, first_next_moves=accounts.FirstNextMoveEntries())

        def table(no_workers: bool) -> tuple[str, list[str], list[str]]:
            with patch.object(quota_state, "no_worker_mode", return_value=no_workers):
                roles_table = accounts_page.board(reading).split('<h2>Roles</h2>', 1)[1]
            workers = roles_table.split(">workers</span>", 1)[1].split("</tr>", 1)[0]
            total = roles_table.split("<tr data-summary>", 1)[1].split("</tr>", 1)[0]
            counts = [re.findall(r'<td class="right">(.*?)</td>', NOT_RUNNING_SLOT.sub("", row)) for row in (workers, total)]
            return workers, counts[0], counts[1]

        workers, counts, total = table(False)
        self.assertIn("codex1", workers)
        self.assertEqual((counts, total), (["0", "17", "17", "0"],
                         [f'<span class="default">{n}</span>' for n in (2, 20, 22)] + ["0"]))
        # The 17 leftover Codex processes are not workers when workers have no capacity.
        workers, counts, total = table(True)
        self.assertIn('<td class="left"><span class="next-muted">no capacity</span></td>', workers)
        self.assertNotIn("next-cell", workers)
        self.assertNotIn("codex1", workers)
        self.assertEqual((counts, total), (["0", "0", "0", "0"],
                         [f'<span class="default">{n}</span>' for n in (2, 3, 5)] + ["0"]))

    def test_roles_count_live_code_mode_sessions_by_role_and_in_total(self) -> None:
        from scripts.herdr import pane_reader, pane_launch
        from scripts.lib import transcripts
        from scripts.message import sessions

        def member(index: int, name: str, kind: staff.Kind) -> staff.StaffRow:
            identity = staff.native_id(f"00000000-0000-0000-0000-{index:012d}")
            return staff.StaffRow(identity, kind, name, staff.StaffRoot(), current_session=identity)

        use_default_code_mode()
        configured = replace(member(1, "staff-mode", "unit"), code_mode=staff.CodeMode())
        launched = member(2, "launch-mode", "showrunner")
        ordinary = member(3, "ordinary-mode", "unit")
        marked = replace(member(5, "marked-ordinary-mode", "unit"), code_mode=staff.CodeMode())
        for row in (ordinary, marked):
            self.assertIsInstance(code_mode.role_mode(row), staff.CodeMode)
        paused = replace(member(4, "paused-mode", "unit"), code_mode=staff.CodeMode(),
                         paused=staff.Paused("now", "user", "fixture"))
        live = [sessions.SessionRecord(pid=pid, sessionId=row.current_session, name=row.name,
                                      messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], status="idle")
                for pid, row in enumerate((configured, launched, ordinary, marked), 100)]
        root = self.review_root.parent
        directory = root / ".claude1"
        scan = cast(Callable[..., accounts.LocalRoleSessions], getattr(accounts, "_observed_role_sessions"))
        count = cast(Callable[..., tuple[tuple[accounts.StatusRow, ...], tuple[str, ...]]],
                     getattr(accounts, "_count_role_sessions"))
        with (patch.object(sessions, "sessions_dir", return_value=root / "sessions"),
              patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())),
              patch.object(sessions, "running_sessions", return_value=live),
              patch.object(pane_launch, "record_directory", return_value=root / "launches"),
              patch.object(staff, "local_snapshot",
                           return_value=staff.StaffSnapshot((configured, launched, ordinary, marked, paused))),
              patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK),
              patch.object(accounts, "_local_codex_processes", return_value={}),
              patch.object(accounts, "account_dir", return_value=directory),
              patch.object(accounts, "_session_config_dir", return_value=account.ConfiguredClaudeFolder(directory)),
              patch.object(pane_reader, "process_environment",
                           side_effect=[{code_mode.CODE_MODE_ENV: "1"}, {code_mode.CODE_MODE_ENV: "1"}, {}, {}]),
              patch.object(accounts.SessionModelReader, "claude", return_value=accounts.SessionModelUnknown()),
              patch.object(transcripts, "open_transcript", side_effect=AssertionError("status opened a transcript")),
              patch.object(transcripts, "transcript_paths", side_effect=AssertionError("status searched transcripts")),
              patch.object(code_mode, "transcript_paths", side_effect=AssertionError("Code Mode searched transcripts"))):
            observed = scan(accounts.GroupAccounts(units="claude1", showrunners="claude1"),
                            include_workers=False, include_models=True, model_reader=accounts.SessionModelReader())
        rows, _ = count((replace(status_row("claude1"), folder=str(directory)),), observed)
        markup = accounts_page.board(accounts.StatusReading(rows, (), (), timezone.utc, AT))
        roles = markup.split('aria-label="Roles"', 1)[1].split("<tbody>", 1)[1].split("</tbody>", 1)[0]
        for role, expected in (("producers", "0"), ("showrunners", "1"), ("units", "1"),
                               ("workers", "0"), ("total", "2")):
            with self.subTest(role=role):
                row = roles.split(f">{role}</span>", 1)[1].split("</tr>", 1)[0]
                last_cell = row.rsplit('<td class="right">', 1)[1]
                self.assertRegex(last_cell, rf"(?:^|>){expected}(?:</span>|</td>)")
        self.assertIn("1 in code mode (staff-mode)", roles)
        self.assertIn("1 not running: 1 paused (paused-mode)", roles)

    def test_code_mode_count_names_sessions_in_the_not_running_tooltip_form(self) -> None:
        row = replace(status_row("claude1"), selected_roles=("units",),
                      role_counts=(accounts.RoleSessionCounts(1, 2, 0, 0),),
                      named_sessions_by_role={"units": (accounts.NamedSession("Zulu", "idle", in_code_mode=True),
                                                       accounts.NamedSession("Ada & Co", "busy", in_code_mode=True),
                                                       accounts.NamedSession("Standard", "idle"))})
        markup = accounts_page.board(accounts.StatusReading((row,), (), (), timezone.utc, AT))
        for role in ("units", "total"):
            target = f"role-count-{role}-code-mode"
            self.assertIn(f'<span class="" id="{target}" tabindex="0" aria-describedby="{target}-tip" data-tip>2</span>'
                          + f'<span id="{target}-tip" hidden>2 in code mode (Ada &amp; Co, Zulu)</span>', markup)

    def test_roles_count_sorts_rank_the_whole_role(self) -> None:
        rows = (
            replace(status_row("claude1"), selected_roles=("units",),
                    role_counts=(accounts.RoleSessionCounts(3, 2, 0, 0),)),
            replace(status_row("claude2"), role_counts=(accounts.RoleSessionCounts(20, 12, 0, 0),)),
            replace(status_row("codex1"), tool="codex", roles=("workers",), selected_roles=("workers",),
                    role_counts=(accounts.RoleSessionCounts(18, 10, 0, 0),)),
        )
        markup = accounts_page.board(accounts.StatusReading(rows, (), (), timezone.utc, AT))
        orders = rendered_sort_orders(markup, "roles")
        for column in ("busy", "idle", "total"):
            with self.subTest(column=column):
                self.assertEqual(orders[column], [2, 3, 4, 0, 1])
                self.assertEqual(orders[column + "-reverse"], [4, 2, 3, 0, 1])

    def test_roles_orders_other_accounts_by_count_then_label(self) -> None:
        rows = tuple(replace(status_row(label), selected_roles=("units",) if label == "claude4" else (),
                             role_counts=(accounts.RoleSessionCounts(count, 0, 0, 0),))
                     for label, count in (("claude1", 6), ("claude2", 11), ("claude3", 6),
                                          ("claude4", 0), ("claude5", 0)))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT)
        roles = accounts_page.board(reading).split('aria-label="Roles"', 1)[1].split("</table>", 1)[0]
        self.assertEqual(re.findall(r">(claude\d+)</span>", roles), ["claude4", "claude2", "claude1", "claude3"])
        self.assertNotIn("role-count-units-", roles)

    def test_a_role_with_one_account_keeps_its_row(self) -> None:
        reading = accounts.StatusReading((replace(status_row("claude1"), selected_roles=("units",)),), (),
                                         (), timezone.utc, AT, first_next_moves=accounts.FirstNextMoveEntries())
        roles = accounts_page.board(reading).split('aria-label="Roles"', 1)[1].split("</table>", 1)[0]
        units = roles.split(">units</span>", 1)[1].split("</tr>", 1)[0]
        self.assertEqual(roles.count("<tr>"), 5)
        self.assertIn('data-color-text="account.claude1">claude1</span>', units)
        self.assertIn('data-color-key="role.unit-director"', units)
        self.assertIn('aria-label="units busy sessions, last 24 hours"', units)
        self.assertEqual(re.findall(r'<td class="right">(.*?)</td>', NOT_RUNNING_SLOT.sub("", units)),
                         ["1", "0", "1", "0"])
        self.assertNotIn("data-role-counts", units)

    def test_unassigned_role_keeps_observed_counts(self) -> None:
        reading = accounts.StatusReading((status_row("claude1"),), (), (), timezone.utc, AT)
        roles_table = accounts_page.board(reading).split('aria-label="Roles"', 1)[1]
        units = roles_table.split(">units</span>", 1)[1].split("</tr>", 1)[0]
        cells = re.findall(r'<td class="right" [^>]*data-role-counts="([^"]+)">([0-9]+)</td>', NOT_RUNNING_SLOT.sub("", units))
        self.assertIn('<td class="left"><span class="inactive">no account</span></td>', units)
        self.assertEqual(cells, [(f"claude1: {count}", str(count)) for count in (1, 0, 1)])

    def test_roles_tooltip_names_accounts_with_unknown_counts(self) -> None:
        rows = (
            replace(status_row("claude1"), role_counts=(accounts.UnknownRoleCounts(),)),
            replace(status_row("claude2"), selected_roles=("units",),
                    role_counts=(accounts.RoleSessionCounts(2, 0, 1, 0),)),
        )
        markup = accounts_page.board(accounts.StatusReading(rows, (), (), timezone.utc, AT))
        roles_table = markup.split('aria-label="Roles"', 1)[1]
        primary, other, _ = roles_table.split(">units</span>", 1)[1].split("</tr>", 2)
        self.assertEqual(re.findall(r'<td class="right">(.*?)</td>', NOT_RUNNING_SLOT.sub("", primary)),
                         ["2", "0", "3", "0"])
        cells = re.findall(r'<td class="right" [^>]*data-role-counts="([^"]+)">([^<]*)</td>',
                           NOT_RUNNING_SLOT.sub("", other))
        self.assertEqual(cells, [("claude1: unknown", ""), ("claude1: unknown", ""), ("claude1: unknown", "unknown")])

    def test_only_accounts_has_the_next_column(self) -> None:
        markup = accounts_page.board(sort_reading())
        account_table, roles_table = markup.split('aria-label="Roles"', 1)
        self.assertIn('data-next-button', account_table)
        self.assertNotIn('data-next-button', roles_table)
        self.assertNotIn('next-cell', roles_table)
        self.assertNotIn("next", rendered_sort_orders(markup, "roles"))

    def test_roles_shows_a_total_without_accounts(self) -> None:
        reading = accounts.StatusReading((), (), (), timezone.utc, AT)
        roles_table = accounts_page.board(reading).split('aria-label="Roles"', 1)[1]
        self.assertEqual(roles_table.count('<span class="inactive">no account</span>'), 4)
        total = roles_table.split('<tr data-summary>', 1)[1].split("</tr>", 1)[0]
        self.assertIn('<span class="default bold">total</span>', total)
        self.assertEqual(re.findall(r'<td class="right">(.*?)</td>', total),
                         ['<span class="default">0</span>'] * 2
                         + ['<span class="default">0</span><span class="not-running-slot"></span>', "0"])

    def busy_lines(self, samples: list[role_activity.RoleBusySample], zone: ZoneInfo | None = None,
                   now: datetime = AT) -> dict[str, str]:
        """Render the board with the samples in the zone (New York when none) and return each role's busy line SVG."""
        zone = zone or ZoneInfo("America/New_York")
        reading = accounts.StatusReading((status_row("claude1"),), (), (), zone, now)
        with patch.object(role_activity, "read", return_value=samples) as read:
            roles_table = accounts_page.board(reading).split('aria-label="Roles"', 1)[1]
        read.assert_called_once_with(now)
        return {role: line for line, role in cast(list[tuple[str, str]], re.findall(
            r'(<svg class="busy-line" [^>]*aria-label="([a-z]+) busy sessions, last 24 hours">.*?</svg>)', roles_table))}

    def test_roles_table_shows_the_busy_line_column_and_no_paused_or_exited_column(self) -> None:
        roles_table = accounts_page.board(sort_reading()).split('aria-label="Roles"', 1)[1]
        heads = cast(list[str], re.findall(r'<th class="[a-z]+"[^>]*>(.*?)</th>', roles_table.split("</thead>", 1)[0]))
        self.assertEqual([re.sub(r"<[^>]+>|▲", "", head) for head in heads],
                         ["role", "", "busy, last 24 h", "account", "busy", "idle", "total", "code mode"])
        self.assertNotIn("paused", roles_table.split("</thead>", 1)[0])
        self.assertNotIn("exited", roles_table.split("</thead>", 1)[0])
        rows = cast(list[str], re.findall(r"<tr(?: data-summary)?>(.*?)</tr>", roles_table.split("<tbody>", 1)[1], re.S))
        for row in rows[:-1]:
            cells = cast(list[str], re.findall(r"<td[^>]*>(.*?)</td>", row, re.S))
            self.assertEqual(len(cells), 8)
            if cells[0]:
                self.assertTrue(cells[2].startswith('<svg class="busy-line" width="288" height="35" viewBox="-4 0 296 35" role="img"'))
            else:
                self.assertEqual(cells[:3], ["", "", ""])
        summary = cast(list[str], re.findall(r'<td class="[^"]+">(.*?)</td>', rows[-1], re.S))
        self.assertEqual(len(summary), 8)
        self.assertEqual(summary[1:4], [""] * 3)

    def test_busy_line_joins_close_samples_and_breaks_at_a_missing_role_or_a_time_gap(self) -> None:
        def sample(minutes_ago: int, **busy: int) -> role_activity.RoleBusySample:
            return role_activity.RoleBusySample(AT - timedelta(minutes=minutes_ago), busy)

        def points(line: str) -> list[str]:
            return cast(list[str], re.findall(r'<polyline points="([^"]+)"/>', line))

        # A pixel column is 5 minutes, and a point sits at the end of its column.
        lines = self.busy_lines([sample(6, units=2), sample(0, units=4, workers=1)])
        self.assertEqual(points(lines["units"]), ["287.0,11.0 288.0,1.0"])
        self.assertIn('stroke="#d7af00"', lines["units"])
        # One sample has no line to draw, so the round cap shows it as a dot; the scale is at least 1.
        self.assertEqual(points(lines["workers"]), ["288.0,1.0 288.0,1.0"])
        self.assertNotIn("<polyline", lines["producers"])
        missing = self.busy_lines([sample(25, units=1), sample(17, workers=1), sample(9, units=2), sample(0, units=2)])
        self.assertEqual(points(missing["units"]), ["283.0,11.0 283.0,11.0", "287.0,1.0 288.0,1.0"])
        # Samples at the SAMPLE_GAP limit join; a longer gap breaks the line.
        self.assertEqual(role_activity.SAMPLE_GAP, timedelta(minutes=10))
        late = self.busy_lines([sample(40, units=1), sample(30, units=1), sample(15, units=2)])
        self.assertEqual(points(late["units"]), ["280.0,11.0 282.0,11.0", "285.0,1.0 285.0,1.0"])

    def test_busy_line_keeps_the_largest_count_of_each_pixel_column(self) -> None:
        def sample(minutes_ago: int, units: int) -> role_activity.RoleBusySample:
            return role_activity.RoleBusySample(AT - timedelta(minutes=minutes_ago), {"units": units})

        peak = self.busy_lines([sample(8, 1), sample(6, 0), sample(4, 3), sample(2, 1), sample(0, 2)])
        self.assertEqual(re.findall(r'<polyline points="([^"]+)"/>', peak["units"]), ["287.0,14.3 288.0,1.0"])
        # A sample every two minutes for a full day gives one point for each of the 288 columns.
        day = self.busy_lines([sample(minutes, minutes % 7) for minutes in range(24 * 60, -1, -2)])["units"]
        line = cast(list[str], re.findall(r'<polyline points="([^"]+)"/>', day))
        self.assertEqual(len(line), 1)
        columns = [float(point.split(",")[0]) for point in line[0].split()]
        self.assertEqual(columns, [float(column) for column in range(1, 289)])

    def hour_marks(self, line: str) -> list[tuple[float, str]]:
        """Each hour mark as its x and its label; a tick has no label."""
        return [(float(x), label) for x, label in cast(list[tuple[str, str]], re.findall(
            r'<(?:text|line class="busy-tick") x1?="([0-9.]+)"[^>]*?(?:/>|>([0-9]+)</text>)', line))]

    def test_busy_line_labels_every_third_hour_of_the_zone_and_ticks_the_others(self) -> None:
        for zone, labels in ((ZoneInfo("America/New_York"), ["12", "15", "18", "21", "0", "3", "6", "9"]),
                             (ZoneInfo("UTC"), ["18", "21", "0", "3", "6", "9", "12", "15"])):
            with self.subTest(zone=zone):
                line = self.busy_lines([], zone)["units"]
                self.assertEqual(re.findall(r"<text [^>]*>([0-9]+)</text>", line), labels)
                self.assertEqual(len(re.findall(r'<line class="busy-tick"', line)), 16)
                self.assertIn('<line class="busy-base" x1="0" x2="288" y1="21.5" y2="21.5"/>', line)
                self.assertNotIn("<polyline", line)
        first = self.busy_lines([], ZoneInfo("America/New_York"))["units"]
        # 12:00 EST is two hours after the window start at 10:00 EST.
        self.assertIn('<text x="24.0" y="32">12</text>', first)
        self.assertIn('<line class="busy-tick" x1="12.0" x2="12.0" y1="24" y2="28"/>', first)

    def test_busy_line_marks_follow_the_hour_when_now_is_not_on_the_hour(self) -> None:
        # The window starts at 10:20 EST, so 11:00 is 40 minutes (8 px) in and 12:00 is 20 px in.
        marks = self.hour_marks(self.busy_lines([], ZoneInfo("America/New_York"), AT + timedelta(minutes=20))["units"])
        self.assertEqual(marks[:2], [(8.0, ""), (20.0, "12")])
        self.assertEqual([x for x, _ in marks], [8.0 + 12 * index for index in range(24)])
        self.assertEqual([label for _, label in marks if label], ["12", "15", "18", "21", "0", "3", "6", "9"])

    def test_busy_line_marks_stay_one_hour_apart_on_a_daylight_saving_day(self) -> None:
        zone = ZoneInfo("America/New_York")
        # Each window ends at 12:00 local time on the day the clock changes.
        for now, labels in ((datetime(2026, 11, 1, 12, tzinfo=zone), ["15", "18", "21", "0", "3", "6", "9", "12"]),
                            (datetime(2026, 3, 8, 12, tzinfo=zone), ["12", "15", "18", "21", "0", "3", "6", "9", "12"])):
            with self.subTest(now=now):
                marks = self.hour_marks(self.busy_lines([], zone, now.astimezone(timezone.utc))["units"])
                self.assertEqual([x for x, _ in marks], [12.0 * index for index in range(1, 25)])
                self.assertEqual([label for _, label in marks if label], labels)

    def test_warning_icon_names_paused_and_exited_sessions_and_the_total_sums_them(self) -> None:
        rows = (
            replace(status_row("claude1"), selected_roles=("units",), role_counts=(accounts.RoleSessionCounts(2, 1, 1, 1),),
                    named_sessions_by_role={"units": (accounts.NamedSession("tile", "paused"),
                                                      accounts.NamedSession("fix2", "exited"),
                                                      accounts.NamedSession("busy-unit", "busy"))}),
            replace(status_row("claude2"), roles=("showrunners",), selected_roles=("showrunners",)),
            # The local worker count has no session names.
            replace(status_row("codex1"), tool="codex", roles=("workers",), selected_roles=("workers",),
                    role_counts=(accounts.RoleSessionCounts(0, 0, 2, 0),)),
        )
        roles_table = accounts_page.board(accounts.StatusReading(rows, (), (), timezone.utc, AT)).split('aria-label="Roles"', 1)[1]

        def warning(row: str) -> str:
            match = re.search(r'<span class="not-running" id="([^"]+)" role="img" aria-label="not running" tabindex="0" '
                              + r'aria-describedby="\1-tip" data-tip><svg[^>]*lucide-triangle-alert.*?</svg>\s*</span>'
                              + r'<span id="\1-tip" hidden>([^<]+)</span>', row, re.S)
            assert match is not None
            return html.unescape(match[2])

        def row(role: str) -> str:
            return roles_table.split(f">{role}</span>", 1)[1].split("</tr>", 1)[0]

        self.assertEqual(warning(row("units")), "2 not running: 1 paused (tile), 1 exited (fix2)")
        self.assertEqual(warning(row("workers")), "2 not running: 2 paused (names unknown)")
        for role in ("showrunners", "producers"):
            self.assertNotIn('class="not-running"', row(role))
            self.assertIn('<span class="not-running-slot"></span></td>', row(role))
        total = roles_table.split("<tr data-summary>", 1)[1].split("</tr>", 1)[0]
        self.assertEqual(warning(total), "4 not running: 3 paused (tile, 2 names unknown), 1 exited (fix2)")
        self.assertEqual(roles_table.count('<span class="not-running" id="role-not-running-'), 3)

    def test_codex_pair_keeps_its_test_worker_account(self) -> None:
        home = self.review_root.parent / ".codex1"
        observed = accounts.LocalRoleSessions({(home, "test_worker"): {"fixture-worker": "busy"}},
                                              {}, (), (), (), False, frozenset())
        for working in ("codex1", "codex2"):
            with self.subTest(working=working):
                rows = tuple(replace(status_row(label), tool="codex", folder=str(home.with_name(f".{label}")),
                                     roles=("workers" if label == working else "spare",))
                             for label in ("codex1", "codex2"))
                counted, _ = accounts._count_role_sessions(rows, observed, include_test=True)  # pyright: ignore[reportPrivateUsage]
                reading = accounts.StatusReading(counted, (), (), timezone.utc, AT, test_routes=role_map.TestAccounts(codex="codex1"),
                                                 first_next_moves=accounts.FirstNextMoveEntries())
                with patch.object(quota_state, "no_worker_mode", return_value=False):
                    table = accounts_page.board(reading).split('<h2>Roles</h2>', 1)[0]
                tip = f"codex1 and codex2 alternate when available. {working} is working right now."
                self.assertEqual(table.count(tip), 2)
                self.assertIn('id="pair-auto-codex1-tip"', table)
                self.assertIn('id="pair-auto-codex2-tip"', table)
                test_row, = [row for row in table.split("</tr>") if ">test_worker</span>" in row]
                self.assertIn('data-account-row="codex1"', test_row)
                self.assertNotIn("pair-auto-", test_row)

    def test_codex_pair_rows_carry_the_tint_and_the_hover_text(self) -> None:
        statusline = Path(os.environ["CONF_DIR"]) / "statusline.conf"
        base = statusline.read_text(encoding="utf-8")
        rows = (replace(status_row("claude1"), selected_roles=("units",)),
                replace(status_row("codex1"), tool="codex", roles=("spare",), role_counts=(accounts.NoRoleCount(),),
                        weekly_left_percent=30),
                replace(status_row("codex2"), tool="codex", roles=("workers",), selected_roles=("workers",),
                        weekly_left_percent=20))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT, first_next_moves=accounts.FirstNextMoveEntries())

        def left(*percents: float | accounts.StatusUnavailable) -> accounts.StatusReading:
            return replace(reading, rows=(rows[0], *(replace(row, weekly_left_percent=percent)
                                                     for row, percent in zip(rows[1:], percents, strict=True))))

        def pair(reading: accounts.StatusReading, color: str = "#7896ff", *,
                 no_workers: bool = False) -> list[tuple[str, str, str]]:
            _ = statusline.write_text(base + f"background.codex-pair={color}\n", encoding="utf-8")
            with patch.object(quota_state, "no_worker_mode", return_value=no_workers):
                table = accounts_page.board(reading).split('aria-label="Roles"', 1)[0]
            return [(style, label, html.unescape(tip)) for style, label, tip in cast(list[tuple[str, str, str]], re.findall(
                r'<tr class="auto-pair"((?: style="[^"]+")?) data-account-row="([^"]+)">.*?'
                + r'<td class="left next-cell"><span class="next-muted" id="pair-auto-\2" tabindex="0" '
                + r'aria-describedby="pair-auto-\2-tip" data-tip>(?:auto|none)</span><span id="pair-auto-\2-tip" hidden>([^<]+)</span>',
                table, re.S))]

        def words(now: str, mode: str) -> str:
            return f"codex1 and codex2 alternate when available. {now}We are in {mode} mode."

        tint = ' style="background:color-mix(in srgb,#7896ff 12%,transparent)"'
        working = words("codex2 is working right now. ", "working workers")
        self.assertEqual(pair(reading), [(tint, "codex1", working), (tint, "codex2", working)])
        # The mode and the quota are separate facts: quota left with no-worker mode on, then no quota with it off.
        self.assertEqual({tip for _, _, tip in pair(reading, no_workers=True)},
                         {words("codex2 is working right now. ", "self-actualizing")})
        self.assertEqual({tip for _, _, tip in pair(left(0, 0))},
                         {words("No account has availability. ", "working workers")})
        # An unknown value makes no claim, so the workers account stays the working account.
        self.assertEqual({tip for _, _, tip in pair(left(accounts.StatusUnavailable("fixture"), 0))}, {working})
        # With no selected workers account, the text leaves out the working sentence and does not fail.
        self.assertEqual(accounts_page._pair_text([replace(row, selected_roles=()) for row in rows[1:]]),  # pyright: ignore[reportPrivateUsage]
                         words("", "working workers"))
        named = ' style="background:color-mix(in srgb,#af87ff 12%,transparent)"'
        self.assertEqual([style for style, _, _ in pair(reading, "purple")], [named, named])
        for invalid in ("#12345", "not-a-color", ""):
            with self.subTest(color=invalid):
                self.assertEqual([style for style, _, _ in pair(reading, invalid)], ["", ""])
        worker_target = next_moves.WorkersToClaude(next_moves.ClaudeWorkersTarget("claude1"))
        targeted = replace(reading, first_next_moves=first_moves(next_moves.WorkersMove("fixture", 1, worker_target, AT)))
        self.assertNotIn("auto-pair", accounts_page.board(targeted))
        self.assertIn("tr.auto-pair+tr.auto-pair td{border-top-color:transparent}", accounts_page.STYLE)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_warning_icon_and_pair_auto_show_their_text_on_hover_and_focus(self) -> None:
        statusline = Path(os.environ["CONF_DIR"]) / "statusline.conf"
        _ = statusline.write_text(statusline.read_text(encoding="utf-8") + "background.codex-pair=#7896ff\n", encoding="utf-8")
        rows = (replace(status_row("claude1"), selected_roles=("units",), role_counts=(accounts.RoleSessionCounts(3, 0, 1, 0),),
                        named_sessions_by_role={"units": (accounts.NamedSession("tile", "paused"),)}),
                replace(status_row("codex1"), tool="codex", roles=("spare",), role_counts=(accounts.NoRoleCount(),)),
                replace(status_row("codex2"), tool="codex", roles=("workers",), selected_roles=("workers",)))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT, first_next_moves=accounts.FirstNextMoveEntries())
        with patch.object(accounts, "read_status", return_value=reading):
            page = accounts_page.page().decode()
        # The refreshed reading drains both Codex accounts, so the pair text changes.
        drained = replace(reading, rows=(rows[0], *(replace(row, weekly_left_percent=0) for row in rows[1:])))
        with patch.object(accounts, "read_status", return_value=drained):
            fresh = accounts_page.AccountsRender(accounts_page.page(), .1, 200).with_recent_times((.1,)).decode()
        setup = MENU_SETUP.replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/"))
        probe = r"""<script>
(async()=>{
const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
try{
 if(document.readyState!=='complete') await new Promise(resolve=>addEventListener('load',resolve,{once:true}));
 frameElement.style.width='1100px';frameElement.style.height='700px';await flush();
 const tooltip=document.querySelector('.model-tooltip'), icon=document.querySelector('#role-not-running-units');
 icon.scrollIntoView({block:'center'});
 icon.dispatchEvent(new PointerEvent('pointerover',{bubbles:true}));
 check(!tooltip.hidden && tooltip.textContent==='1 not running: 1 paused (tile)','hover on the icon shows the names');
 icon.dispatchEvent(new PointerEvent('pointerout',{bubbles:true}));
 check(tooltip.hidden,'leaving the icon hides its tooltip');
 icon.focus({preventScroll:true});icon.dispatchEvent(new FocusEvent('focusin',{bubbles:true}));
 check(document.activeElement===icon && !tooltip.hidden && tooltip.textContent==='1 not running: 1 paused (tile)',
  'focus on the icon shows the same text');
 const description=target=>document.getElementById(target.getAttribute('aria-describedby'));
 check(icon.getAttribute('role')==='img' && icon.getAttribute('aria-label')==='not running' &&
  description(icon)?.hidden && description(icon)?.textContent==='1 not running: 1 paused (tile)',
  'the icon is a named image with the tooltip text as its description');
 const slots=[...document.querySelectorAll('.roles-table .not-running-slot')].map(slot=>slot.getBoundingClientRect().width);
 check(slots.length===5 && slots.every(width=>width===slots[0]),'every total keeps the same slot width');
 const auto=document.querySelector('#pair-auto-codex2');
 auto.scrollIntoView({block:'center'});
 auto.focus({preventScroll:true});auto.dispatchEvent(new FocusEvent('focusin',{bubbles:true}));
 const words='codex1 and codex2 alternate when available. codex2 is working right now. We are in working workers mode.';
 check(!tooltip.hidden && tooltip.textContent===words,'focus on auto shows the pair text');
 check(!auto.hasAttribute('role') && !auto.hasAttribute('aria-label') && description(auto)?.textContent===words,
  'auto keeps its own text and takes the pair text as its description');
 check(getComputedStyle(tooltip).whiteSpace==='normal','the pair text can wrap in the tooltip');
 const pairRows=[...document.querySelectorAll('tr.auto-pair')];
 check(pairRows.length===2 && pairRows.every(row=>getComputedStyle(row).backgroundColor!=='rgba(0, 0, 0, 0)'),
  'both pair rows are tinted');
 const between=()=>getComputedStyle(document.querySelector('tr.auto-pair+tr.auto-pair').cells[0]).borderTopColor;
 check(between()==='rgba(0, 0, 0, 0)','no line between the pair rows');
 document.querySelector('[data-account-sort="account"]').click();await flush();
 check(document.querySelectorAll('tr.auto-pair').length===2 && between()==='rgba(0, 0, 0, 0)',
  'the reverse sort keeps the tint and no line between the pair rows');
 const focused=document.querySelector('#pair-auto-codex1');
 focused.scrollIntoView({block:'center'});
 focused.focus({preventScroll:true});focused.dispatchEvent(new FocusEvent('focusin',{bubbles:true}));
 document.dispatchEvent(new Event('visibilitychange'));await flush();
 const restored=document.querySelector('#pair-auto-codex1');
 const drained='codex1 and codex2 alternate when available. No account has availability. We are in working workers mode.';
 check(!focused.isConnected && document.activeElement===restored && !tooltip.hidden && tooltip.textContent===drained,
  'a refresh keeps focus on auto and shows the new pair text');
}catch(error){failures.push(String(error));}
realFetch('/probe',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = page.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def test_each_table_has_its_own_default_and_focusable_sort_headers(self) -> None:
        markup = accounts_page.board(sort_reading())
        self.assertEqual(re.findall(r'data-account-sort="([^"]+)"', markup),
                         ["account", "left", "Fable left", "used / hour", "empty at", "role", "next",
                          "resets", "reset count", "Fable resets", "credits", "enabled"])
        self.assertEqual(re.findall(r'data-role-sort="([^"]+)"', markup),
                         ["role", "account", "busy", "idle", "total", "code mode"])
        self.assertEqual(len(re.findall(r'<th [^>]*tabindex="0"', markup)), 18)
        self.assertEqual(markup.count('class="sort-arrow"'), 18)
        self.assertIn('<th class="left">busy, last 24 h</th>', markup)
        self.assertIn('data-account-sort="account" tabindex="0" aria-sort="ascending"', markup)
        self.assertIn('data-role-sort="role" tabindex="0" aria-sort="ascending"', markup)

    def test_next_sort_uses_the_displayed_values_in_both_directions(self) -> None:
        rows = (
            replace(status_row("claude1"), roles=("showrunners",), selected_roles=("showrunners",)),
            replace(status_row("claude2"), selected_roles=("units",)),
            replace(status_row("claude3"), roles=("spare",)),
            replace(status_row("codex1"), tool="codex", roles=("workers",), selected_roles=("workers",)),
        )
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT,
                                         first_next_moves=first_moves(claude_move("units", "claude3")))
        orders = rendered_sort_orders(accounts_page.board(reading), "accounts")

        self.assertEqual(orders["next"], [3, 1, 0, 2])
        self.assertEqual(orders["next-reverse"], [0, 1, 3, 2])

    def test_last_rise_rate_names_its_longer_span(self) -> None:
        usage = run_out.ObservedUsage(1, timedelta(minutes=90), AT - timedelta(minutes=90), AT)
        title = accounts_page._usage_rate_title(run_out.LastStepRate(usage), ZoneInfo("America/New_York"))  # pyright: ignore[reportPrivateUsage]
        span = "readings from Sun 11-15 08:30 EST to Sun 11-15 10:00 EST."
        self.assertEqual(title, f"No rise in the last hour. Since the last rise: {span}")

    def test_weekly_forecast_columns_use_recent_history_for_both_tools(self) -> None:
        lookback = 50
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")

        def history(used: float, rate: float, age_minutes: int = 0) -> list[run_out.Reading]:
            ages = (*range(age_minutes, lookback, 10), lookback, lookback + 10)
            return [run_out.Reading(AT - timedelta(minutes=age),
                                    used - rate * (age - age_minutes) / 60 - max(0, age - lookback) / 10)
                    for age in reversed(ages)]

        rows = (
            status_row("claude1"),
            replace(status_row("claude2"), resets_at=AT + timedelta(hours=3)),
            status_row("claude3"),
            replace(status_row("claude4"), read_at=AT - timedelta(minutes=16)),
            replace(status_row("codex1"), tool="codex"),
            replace(status_row("codex2"), tool="codex", resets_at=accounts.StatusUnavailable()),
        )
        histories = {"claude1": history(40, 10), "claude2": history(40, 10),
                     "claude4": history(40, 10, 16),
                     "codex1": history(40, 15), "codex2": history(40, 5)}
        reading = accounts.StatusReading(rows, (), (), ZoneInfo("America/New_York"), AT)
        with (patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory(histories, {})) as read,
              patch.object(accounts, "read_status", return_value=reading)):
            markup = accounts_page.page().decode()
        read.assert_called_once_with(run_out.READINGS_LOG, ANY)

        table = markup.split('aria-label="Accounts"', 1)[1].split("</table>", 1)[0]
        lines = table.split("<tbody>", 1)[1].split("</tr>")[:-1]
        expected = (("10.0%", "16:00"), ("10.0%", "16:00"), ("—", "—"), ("—", "—"),
                    ("15.0%", "14:00"), ("5.0%", "22:00"))
        for row, line, (rate, empty) in zip(rows, lines, expected, strict=True):
            with self.subTest(account=row.label):
                cells = cast(list[str], re.findall(r'<td[^>]*>(.*?)</td>', line, re.S))
                self.assertIn(f">{row.label}</span>", cells[1])
                self.assertEqual(re.sub(r"<[^>]+>", "", cells[5]), rate)
                self.assertEqual(re.sub(r"<[^>]+>", "", cells[6]), empty)
                if row.label == "claude1":
                    self.assertIn('title="Whole last hour: readings from Sun 11-15 09:10 EST to Sun 11-15 10:00 EST."', line)
                if row.label == "claude2":
                    self.assertIn('title="At this rate, quota lasts until the weekly reset."', cells[6])
                if row.label == "codex2":
                    self.assertIn('title="The weekly reset time is unavailable."', cells[6])
                if rate == "—":
                    for cell in cells[5:7]:
                        self.assertIn('title="No usage rate is available."', cell)
        order = rendered_sort_orders(markup, "accounts")
        self.assertEqual(order["used / hour"], [5, 0, 1, 4, 2, 3])
        self.assertEqual(order["empty at"], [4, 0, 1, 5, 2, 3])

    def test_rate_and_empty_at_wait_for_the_first_reading_after_session_start(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        previous = AT - timedelta(minutes=5)
        start = AT - timedelta(minutes=4)
        earlier = [run_out.Reading(AT - timedelta(minutes=age), 40 - age / 5) for age in range(60, 0, -10)]
        earlier.append(run_out.Reading(previous, 39))
        row = replace(status_row("claude6"), roles=("spare",), role_counts=(accounts.NoRoleCount(),),
                      weekly_left_percent=59, has_running_claude_session=True)
        idle = replace(row, running_since=accounts.NoRunningSessionStart(), has_running_claude_session=False)
        running = replace(row, running_since=start)
        scenarios = (
            ("idle despite a recent rise", idle, earlier, "—", "—"),
            ("first reading after the start", running, earlier, "13.0%", "19:32"),
            ("last reading before the start", replace(running, read_at=previous, weekly_left_percent=61),
             earlier, "—", "—"),
        )
        for name, state, stored, rate, empty in scenarios:
            history = run_out.AccountReadingHistory({"claude6": stored}, {})
            with self.subTest(name=name), patch.object(run_out, "read_page_history", return_value=history):
                reading = accounts.StatusReading((state,), (), (), timezone.utc, AT)
                markup = accounts_page.board(reading)
                line = markup.split('data-account-row="claude6"', 1)[1].split("</tr>", 1)[0]
                cells = cast(list[str], re.findall(r'<td[^>]*>(.*?)</td>', line, re.S))
                self.assertEqual([re.sub(r"<[^>]+>", "", cell) for cell in cells[5:7]], [rate, empty])
                if rate == "—":
                    self.assertTrue(all('<span class="next-muted">—</span>' in cell for cell in cells[5:7]))

    def test_reading_in_the_same_second_as_a_session_start_shows_the_rate(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        row = replace(status_row("claude6"), running_since=AT + timedelta(milliseconds=200))
        history = run_out.AccountReadingHistory({row.label: [
            run_out.Reading(AT - timedelta(minutes=age), 40 - age / 5) for age in range(60, 0, -10)]}, {})
        with patch.object(run_out, "read_page_history", return_value=history):
            reading = accounts.StatusReading((row,), (), (), timezone.utc, AT + timedelta(milliseconds=800))
            markup = accounts_page.board(reading)
        line = markup.split('data-account-row="claude6"', 1)[1].split("</tr>", 1)[0]
        self.assertIn(">12.0%</td>", line)
        self.assertIn('<time datetime="2026-11-15T20:00:', line)

    def test_page_uses_only_the_recent_history_snapshot(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        row = status_row("claude1")
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        old = {"account": row.label, "at": (AT - timedelta(days=2)).isoformat(), "remaining": 85}
        recent = [{"account": row.label, "at": (AT - timedelta(minutes=age)).isoformat(),
                   "remaining": 60 + age / 6} for age in range(60, 0, -10)]
        path = run_out.READINGS_LOG
        snapshot = path.with_suffix(".page-history-v1")
        full_cache = path.with_suffix(".history-v1.json")
        self.publish_rate_history([*([old] * 34_000), *recent])
        _ = run_out.read_account_history(path)
        self.assertGreater(path.stat().st_size, 2_000_000)
        self.assertGreater(full_cache.stat().st_size, 1_000_000)
        saved = snapshot.read_bytes()
        self.assertLess(len(saved), 4096)

        for state in ("current", "missing", "damaged", "stale"):
            with self.subTest(state=state):
                if state == "missing":
                    snapshot.unlink()
                elif state == "damaged":
                    _ = snapshot.write_bytes(b"{")
                elif state == "stale":
                    _ = snapshot.write_bytes(saved)
                    with path.open("a", encoding="utf-8") as log:
                        _ = log.write(json.dumps(recent[-1]) + "\n")
                with (patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened,
                      patch.object(accounts, "read_status", return_value=reading)):
                    markup = accounts_page.page().decode()
                opened_paths = [entry.args[0] for entry in opened.call_args_list]
                self.assertNotIn(path, opened_paths)
                self.assertNotIn(full_cache, opened_paths)
                cell = markup.split('data-account-row="claude1"', 1)[1].split("</tr>", 1)[0]
                if state == "current":
                    self.assertIn(">10.0%</td>", cell)
                else:
                    self.assertIn('title="No usage rate is available."', cell)
                if state == "missing":
                    self.assertFalse(snapshot.exists())

    def test_claude_account_shows_a_projection_past_its_reset(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        row = replace(status_row("claude1"), login="someone@example.com", weekly_left_percent=30,
                      resets_at=AT + timedelta(hours=9))
        records = ({"account": row.label, "at": (AT - timedelta(minutes=age)).isoformat(),
                    "remaining": 30 + age // 30}
                   for age in range(60, -1, -10))
        self.publish_rate_history(records)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            markup = accounts_page.page().decode()

        claude1 = markup.split('data-account-row="claude1"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("2.0%</td>", claude1)
        self.assertIn(f'<time datetime="{(AT + timedelta(hours=15)).isoformat()}" class="success" '
                      + 'title="At this rate, quota lasts until the weekly reset.">Mon 06:00</time>', claude1)

    def test_empty_at_uses_the_weekly_reset_format_and_left_color(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        _ = write_config_fixture(conf.path("review_links"),
                                 "accounts_quota_warning_percent=18\naccounts_quota_urgent_percent=3\n")
        for after, expected, left, tone in ((timedelta(hours=12), "22:00", 2, "error"),
                                            (timedelta(days=6), "Sat 10:00", 8, "warning"),
                                            (timedelta(days=7), "22 Nov", 60, "success")):
            with self.subTest(after=after, left=left):
                at = AT + after
                row = replace(status_row("codex1"), tool="codex", resets_at=at, weekly_left_percent=left)
                reading = accounts.StatusReading((row,), (), (), ZoneInfo("America/New_York"), AT)
                with patch.object(run_out, "weekly_run_out", return_value=run_out.RunOutAt(at)):
                    markup = accounts_page.board(reading)
                line = markup.split('data-account-row="codex1"', 1)[1].split("</tr>", 1)[0]
                self.assertRegex(line, fr'<span class="{tone}"(?: style="[^"]+")?>{left}\.0%</span>')
                self.assertIn(f'<td class="right"><time datetime="{at.isoformat()}" class="{tone}" '
                              + f'title="At this rate, quota lasts until the weekly reset.">{expected}</time></td>', line)
                self.assertIn(f">{expected}</span></span></td>", line)

    def test_claude_empty_time_uses_credit_spend_with_both_switches_on(self) -> None:
        lookback = timedelta(minutes=48)
        hour = timedelta(hours=1)
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback // timedelta(minutes=1)}\n")
        row = replace(status_row("claude3"), weekly_left_percent=10,
            resets_at=AT + timedelta(days=1), claude_credit_read_at=AT,
            claude_credit_use=agent_accounts.CreditsOn(),
            claude_credits=agent_accounts.ClaudeCreditUsage(
                agent_accounts.ClaudeProviderCreditUse.ENABLED, spent_usd=70, limit_usd=100))
        records = [
            {"account": row.label, "at": (AT - age).isoformat(),
             "remaining": 10 + 10 * age / hour,
             "claude_spend": {"limit_usd": 100, "spent_usd": 70 - 10 * age / hour}}
            for age in (lookback * step / 6 for step in range(6, -1, -1))
        ]
        for scenario in ("spend history", "weekly only", "local switch off", "Claude switch off",
                         "balance empty", "balance below cap", "balance above cap", "weekly lasts until reset"):
            with self.subTest(scenario=scenario):
                found = [dict(record) for record in records]
                if scenario == "weekly only":
                    for record in found:
                        del record["claude_spend"]
                self.publish_rate_history(found)
                view = row
                if scenario == "local switch off":
                    view = replace(row, claude_credit_use=agent_accounts.CreditsOff())
                elif scenario == "Claude switch off":
                    view = replace(row, claude_credits=agent_accounts.ClaudeCreditUsage(
                        agent_accounts.ClaudeProviderCreditUse.DISABLED, spent_usd=70, limit_usd=100))
                elif scenario in ("balance empty", "balance below cap", "balance above cap"):
                    assert isinstance(row.claude_credits, agent_accounts.ClaudeCreditUsage)
                    balances = {"balance empty": 0, "balance below cap": 5, "balance above cap": 60}
                    view = replace(row, claude_credits=replace(row.claude_credits, balance_usd=balances[scenario]))
                elif scenario == "weekly lasts until reset":
                    view = replace(row, resets_at=AT + hour)
                markup = accounts_page.board(accounts.StatusReading((view,), (), (), timezone.utc, AT))
                hours = {"spend history": 4, "balance below cap": 1.5, "balance above cap": 4}.get(scenario, 1)
                self.assertIn(f'<time datetime="{(AT + hours * hour).isoformat()}"', markup)
                continuation = "Credits pay for work after the weekly allowance runs out."
                self.assertEqual(continuation in markup,
                                 scenario in ("spend history", "weekly only", "balance below cap", "balance above cap"))
                self.assertEqual("At this rate, quota lasts until the weekly reset." in markup,
                                 scenario == "weekly lasts until reset")

    def test_empty_codex_account_projects_its_paid_credits(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\ncodex_credit_accounts=codex2\n")
        rows = tuple(replace(status_row(label), tool="codex", login="someone@example.com", weekly_left_percent=0,
                             credits=1200, credit_read_at=AT,
                             use_credits=isinstance(agent_accounts.codex_credits_setting(label),
                                                                 agent_accounts.CreditsOn))
                     for label in ("codex1", "codex2"))
        records = ({"account": row.label, "at": (AT - timedelta(minutes=age)).isoformat(),
                    "remaining": 0, "credits": 1200 + age * 10}
                   for row in rows for age in range(60, -1, -10))
        self.publish_rate_history(records)
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            markup = accounts_page.page().decode()

        codex1 = markup.split('data-account-row="codex1"', 1)[1].split("</tr>", 1)[0]
        codex2 = markup.split('data-account-row="codex2"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('title="The weekly quota is used up."', codex1)
        self.assertNotIn("<time", codex1)
        self.assertIn("600.0 credits</td>", codex2)
        self.assertIn(f'<time datetime="{(AT + timedelta(hours=2)).isoformat()}" class="error">17:00</time>', codex2)
        self.assertEqual(rendered_sort_orders(markup, "accounts")["empty at"], [1, 0])

    def test_codex_credits_show_the_existing_rate_after_a_new_credit_reading(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        start = AT - timedelta(minutes=6)
        credit_history = [run_out.CreditReading(AT - timedelta(minutes=age), 1200)
                          for age in range(60, 0, -10)]
        row = replace(status_row("codex2"), tool="codex", weekly_left_percent=0, use_credits=True,
                      credits=1100, read_at=AT - timedelta(minutes=10), running_since=start)
        histories = run_out.AccountReadingHistory({}, {"codex2": credit_history})
        for age in (10, 5):
            with self.subTest(age=age), patch.object(run_out, "read_page_history", return_value=histories):
                current = replace(row, credit_read_at=AT - timedelta(minutes=age))
                reading = accounts.StatusReading((current,), (), (), timezone.utc, AT)
                markup = accounts_page.board(reading)
                line = markup.split('data-account-row="codex2"', 1)[1].split("</tr>", 1)[0]
                if age == 10:
                    self.assertIn('title="No usage rate is available."><span class="next-muted">—</span>', line)
                    self.assertIn('title="The weekly quota is used up."', line)
                    self.assertNotIn("<time", line)
                else:
                    self.assertIn(">109.1 credits</td>", line)
                    self.assertIn('<time datetime="2026-11-16T01:05:00+00:00"', line)

    def test_weekly_left_shows_one_decimal_estimated_from_the_last_change(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        row = replace(status_row("claude1"), weekly_left_percent=60)
        records = ({"account": "claude1", "at": (AT - timedelta(minutes=age)).isoformat(), "remaining": remaining}
                   for age, remaining in ((60, 62), (50, 62), (40, 61), (30, 61), (20, 60), (10, 60)))
        self.publish_rate_history(records)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            markup = accounts_page.page().decode()

        claude1 = markup.split('data-account-row="claude1"', 1)[1].split("</tr>", 1)[0]
        # Two points in the last hour; the value last changed 20 minutes ago, so 0.7 points are gone.
        self.assertIn("2.0%</td>", claude1)
        self.assertIn('<span class="success" style="color:var(--quota-green)">59.3%</span>', claude1)
        self.assertEqual(rendered_sort_orders(markup, "accounts")["left"], [0])

    def _fable_status_row(self, label: str, *, observed: datetime, reset: datetime | note_file.NoResetKnown,
                          left: int = 42) -> accounts.StatusRow:
        home = self.review_root.parent / "home" / f".{label}"
        status = accounts.AccountStatus(f"~/.{label}", home, True, True, True, label,
                                        f"{label}@example.invalid", "", (), (), accounts.McpServerDifferences())
        stored = usage_store.StoredUsage(
            weekly=usage_store.StoredWindow(left=60, resets=(AT + timedelta(days=1)).isoformat(), at=AT.isoformat()),
            weekly_fable=usage_store.StoredWindow(left=left, at=observed.isoformat(),
                                                  resets=reset.isoformat() if isinstance(reset, datetime) else ""),
        )
        make_row = cast(Callable[..., accounts.StatusRow], getattr(accounts, "_status_row"))
        return make_row(status, stored, AT, ("units",))

    def _fable_rate_fixture(self, earlier_left: int = 43) -> accounts.StatusReading:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=39\nrate.last_rise_reach_minutes=81\n")
        reset = AT + timedelta(days=2)
        records = ({"account": label, "at": (AT - timedelta(minutes=age)).isoformat(),
                    "fable_remaining": left, "fable_reset": reset.isoformat()}
                   for age in (39, 30, 21, 12, 3)
                   for label, left in (("claude1", earlier_left if age > 12 else 42), ("claude2", 42)))
        self.publish_rate_history(records)
        return accounts.StatusReading(tuple(
            self._fable_status_row(label, observed=AT, reset=reset) for label in ("claude1", "claude2")
        ), (), (), timezone.utc, AT)

    def test_fable_left_estimates_and_shares_the_text_with_move_targets(self) -> None:
        self.write_login_notes("claude1", "claude2")
        for earlier_left, expected in ((43, "41.7%"), (47, "41.1%")):
            with self.subTest(earlier_left=earlier_left):
                markup = accounts_page.board(self._fable_rate_fixture(earlier_left))
                encoded = re.search(r'data-move-targets="([^"]+)"', markup)
                assert encoded is not None
                targets = cast(list[accounts_page.MoveTarget], json.loads(html.unescape(encoded[1])))
                for label, text in (("claude1", expected), ("claude2", "42.0%")):
                    row = markup.split(f'data-account-row="{label}"', 1)[1].split("</tr>", 1)[0]
                    self.assertIn(f'<span class="success" style="color:var(--quota-green)">{text}</span>', row)
                    self.assertEqual(next(target[4] for target in targets if target[0] == label), text)
                orders = rendered_sort_orders(markup, "accounts")
                self.assertEqual(orders["Fable left"], [0, 1])
                self.assertEqual(orders["Fable left-reverse"], [1, 0])

    def test_fable_left_shows_one_decimal_without_a_usage_rate(self) -> None:
        for left, expected in ((37, "37.0%"), (37.46, "37.5%")):
            with self.subTest(left=left):
                row = replace(status_row("claude1"), fable_left_percent=left)
                markup = accounts_page.board(replace(sort_reading(), rows=(row,)))
                cells: list[str] = re.findall(r"<td[^>]*>(.*?)</td>", markup.split('data-account-row="claude1"', 1)[1])
                self.assertEqual(re.sub("<[^>]+>", "", cells[4]), expected)

    def test_fable_left_shows_one_decimal_without_current_window_history(self) -> None:
        fixture = self._fable_rate_fixture()
        for observed, reset, expected in (
            (AT - run_out.MAX_GAP - timedelta(seconds=1), AT + timedelta(days=2), "42.0%"),
            (AT - timedelta(minutes=2), AT + run_out.WEEK - timedelta(minutes=1), "42.0%"),
            (AT, AT + run_out.WEEK - timedelta(minutes=1), "42.0%"),
            (AT - timedelta(minutes=2), AT, "—"),
        ):
            with self.subTest(observed=observed, reset=reset):
                row = self._fable_status_row("claude1", observed=observed, reset=reset)
                markup = accounts_page.board(replace(fixture, rows=(row,)))
                cell = markup.split('data-account-row="claude1"', 1)[1].split("</tr>", 1)[0]
                self.assertIn(f">{expected}</span></td>", cell)
                self.assertNotIn(">41.", cell)

    def test_fable_left_shows_one_decimal_when_the_reset_cannot_be_verified(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=39\nrate.last_rise_reach_minutes=81\n")
        reset = AT + timedelta(days=2)
        previous_reset = AT - timedelta(minutes=23)
        unknown = note_file.NoResetKnown()
        for current_reset, earlier_reset in ((unknown, previous_reset), (reset, previous_reset), (reset, unknown)):
            with self.subTest(current_reset=current_reset, earlier_reset=earlier_reset):
                records: list[dict[str, str | int]] = []
                for age, left in ((39, 60), (28, 58), (18, 100), (8, 100)):
                    record: dict[str, str | int] = {"account": "claude1", "fable_remaining": left,
                                                   "at": (AT - timedelta(minutes=age)).isoformat()}
                    sample_reset = earlier_reset if age > 23 else reset
                    if isinstance(sample_reset, datetime):
                        record["fable_reset"] = sample_reset.isoformat()
                    records.append(record)
                self.publish_rate_history(records)
                row = self._fable_status_row("claude1", observed=AT, reset=current_reset, left=100)
                reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
                markup = accounts_page.board(reading)
                cell = markup.split('data-account-row="claude1"', 1)[1].split("</tr>", 1)[0]
                self.assertIn('<span class="success" style="color:var(--quota-green)">100.0%</span>', cell)

    def test_credit_rate_uses_the_store_time_and_shows_a_forecast_past_reset(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        row = replace(status_row("codex2"), tool="codex", weekly_left_percent=0, use_credits=True,
                      credits=1100, credit_read_at=AT - timedelta(minutes=5), resets_at=AT + timedelta(hours=1))
        records = ({"account": row.label, "at": (AT - timedelta(minutes=age)).isoformat(),
                    "remaining": 0, "credits": 1200} for age in range(60, 0, -10))
        self.publish_rate_history(records)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(run_out, "read_page_history", wraps=run_out.read_page_history) as read):
            markup = accounts_page.page().decode()

        read.assert_called_once_with(run_out.READINGS_LOG, ANY)
        codex2 = markup.split('data-account-row="codex2"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('to Sun 11-15 14:55 UTC.">109.1 credits</td>', codex2)
        empty_at = AT + timedelta(hours=10, minutes=5)
        self.assertIn(f'<time datetime="{empty_at.isoformat()}" class="error" '
                      + 'title="At this rate, paid credits last until the weekly reset.">Mon 01:05</time>', codex2)

    def test_zero_paid_credits_show_an_empty_balance_tooltip(self) -> None:
        row = replace(status_row("codex2"), tool="codex", weekly_left_percent=0, use_credits=True,
                      credits=0, credit_read_at=AT)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            markup = accounts_page.page().decode()

        codex2 = markup.split('data-account-row="codex2"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('title="The paid credits are used up."><span class="next-muted">—</span>', codex2)
        self.assertNotIn("<time", codex2)

    def _write_rate_role_selections(self, *selections: tuple[str, str, datetime],
                                    cause: moves.MoveCause = "by hand") -> None:
        path = accounts.roles_history_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("".join(json.dumps({"group": group, "label": label, "at": at.isoformat(), "cause": cause})
                                    + "\n" for group, label, at in selections), encoding="utf-8")

    def _rate_after_units_move(self, *, partial: bool, read_at: datetime = AT,
                               history: tuple[moves.MoveProgress, ...] = ()) -> str:
        lookback = 40
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")
        moved_at = AT - timedelta(minutes=10)
        source, destination = "claude1", "claude2"
        previous_at = moved_at - timedelta(minutes=lookback)
        self._write_rate_role_selections(("units", source, previous_at), ("units", destination, moved_at))
        readings = {source: [run_out.Reading(moved_at - timedelta(minutes=age), 20 - age / 5)
                             for age in range(lookback, -1, -10)]}
        if partial:
            readings[destination] = [run_out.Reading(moved_at, 0)]
        member_count = sum(len(move.members) for move in history)
        row = replace(status_row(destination), weekly_left_percent=96 if partial else 100, selected_roles=("units",),
                      login="", read_at=read_at, role_counts=(accounts.RoleSessionCounts(member_count, 0, 0, 0),))
        reading = accounts.StatusReading((row,), (), (), ZoneInfo("America/New_York"), AT)
        with (patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory(readings, {})),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(moves, "read_move_progress", return_value=history) as read_moves):
            markup = accounts_page.page().decode()
        read_moves.assert_called_once_with()
        return markup.split('data-account-row="claude2"', 1)[1].split("</tr>", 1)[0]

    def test_rate_excludes_the_restart_cost_of_a_role_move(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\nrate.restart_usage_report_delay_minutes=5\n")
        start = AT - timedelta(minutes=38)
        move_id = "a" * 32
        path = accounts.roles_history_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"group": "units", "label": "claude4", "at": start.isoformat(),
                                        "move_id": move_id}), encoding="utf-8")
        duration = timedelta(minutes=4)
        member = moves.MoveMember("fixture-unit", "fixture-unit")
        progress = moves.MoveMemberProgress(member, moves.MemberMoved(start + duration, duration, target="claude4"))
        move = moves.MoveProgress(move_id, "units", "claude4", "", moves.MoveInitiator.HAND, start, (progress,))
        stored = [run_out.Reading(start + timedelta(minutes=minute), 100 - left) for minute, left in
                  ((0, 42), (2, 41), (5, 40), (7, 40), (9, 39), (19, 39), (29, 39), (31, 38))]
        history = run_out.AccountReadingHistory({"claude4": stored}, {})
        row = replace(status_row("claude4"), weekly_left_percent=38, read_at=AT, selected_roles=("units",),
                      resets_at=AT + timedelta(days=1), running_since=start)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with patch.object(run_out, "read_page_history", return_value=history):
            arrivals = accounts.read_role_arrivals((move,), AT, account_config=conf.read("accounts"))
            markup = accounts_page.board(reading, role_arrivals=arrivals)
        self.assertIn(">2.1%</td>", markup.split('data-account-row="claude4"', 1)[1].split("</tr>", 1)[0])

        _ = write_config_fixture(conf.path("accounts"), "rate.restart_usage_report_delay_minutes=12\n")
        arrivals = accounts.read_role_arrivals((move,), AT, account_config=conf.read("accounts"))
        self.assertEqual(arrivals[0].restart_until, start + duration + timedelta(minutes=12))

    def test_rate_excludes_the_december_16_pair_across_a_departure(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        now = datetime.fromisoformat("2026-12-16T06:15:05.942237+00:00")
        departure = now.replace(minute=13, second=34, microsecond=133519)
        before = now.replace(minute=11, second=55, microsecond=0)
        stored = [run_out.Reading(before - timedelta(minutes=age), 0) for age in range(60, -1, -10)]
        history = run_out.AccountReadingHistory({"claude1": stored}, {})
        row = replace(status_row("claude1"), weekly_left_percent=98, read_at=now,
                      resets_at=now + timedelta(days=1), running_since=before)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, now)
        with patch.object(run_out, "read_page_history", return_value=history):
            self.assertIn(">37.7%</td>", accounts_page.board(reading))
            self._write_rate_role_selections(("units", "claude1", before - timedelta(minutes=1)),
                                             ("units", "claude2", departure),
                                             ("units", "claude3", departure + timedelta(minutes=1)))
            arrivals = accounts.read_role_arrivals((), now, account_config=conf.read("accounts"))
            markup = accounts_page.board(reading, role_arrivals=arrivals)
        self.assertNotIn(">37.7%</td>", markup)
        self.assertIn('title="No usage rate is available."><span class="next-muted">—</span>', markup)

    def test_unread_weekly_usage_explains_the_red_dot_across_four_cells(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "login_renewal_interval_minutes=60\n")
        read = AT.replace(hour=11, minute=6)
        reset = AT.replace(hour=12)
        now = reset + timedelta(minutes=5)
        row = replace(status_row("claude1"), roles=("units", "workers"), read_at=read,
                      weekly_left_percent=accounts.WeeklyNotReadSince(read, agent_accounts.StaleTokenSkip()),
                      stored_weekly_reset=reset, resets_at=accounts.StatusUnavailable(), fable_left_percent=45,
                      read_outcome=agent_accounts.UsageReadOutcome.STALE_TOKEN)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, now)
        attempt = accounts.LoginRenewalAttempt(reset + timedelta(minutes=1), accounts.LoginRenewalFailed("refused"))
        with patch.object(accounts, "login_renewal_attempts", return_value={row.label: attempt}):
            markup = accounts_page.board(reading)
        first, second = [part.split("</tr>", 1)[0] for part in markup.split('data-account-row="claude1"')[1:]]
        message = "not read since 11:06: login failed, next try 13:01"
        self.assertIn(f'title="{message}" aria-label="{message}"><span class="error">●</span>', first)
        self.assertIn(f'<span class="weekly-unread">{message}</span></td>' + '<td class="right"></td>' * 3, first)
        self.assertNotIn(message, second)
        for line in (first, second):
            self.assertEqual(line.count("<td"), 15)
            self.assertNotIn("colspan", line)

    def test_partial_page_rate_tooltip_and_empty_at_use_the_mixed_rate(self) -> None:
        line = self._rate_after_units_move(partial=True)
        self.assertIn('title="Partial data: 10 min of readings since Sun 11-15 09:50 EST, '
                      + 'mixed with last known good 12.0%/hour from units on claude1.">15.0%</td>', line)
        self.assertIn(">16:24</time>", line)

    def test_rate_counts_the_final_pair_when_weekly_quota_reaches_zero(self) -> None:
        lookback = 40
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")
        moved_at = AT - timedelta(minutes=10)
        exhausted_at = moved_at + timedelta(minutes=5)
        self._write_rate_role_selections(("units", "claude2", moved_at))
        histories = {"claude2": [run_out.Reading(moved_at, 98), run_out.Reading(exhausted_at, 100)]}
        with patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory(histories, {})):
            for checked_at in (exhausted_at, AT):
                with self.subTest(checked_at=checked_at):
                    row = replace(status_row("claude2"), selected_roles=("units",), weekly_left_percent=0,
                                  read_at=checked_at)
                    reading = accounts.StatusReading((row,), (), (), timezone.utc, checked_at)
                    with patch.object(accounts, "read_status", return_value=reading):
                        markup = accounts_page.page().decode()
                    line = markup.split('data-account-row="claude2"', 1)[1].split("</tr>", 1)[0]
                    self.assertIn('title="Partial data: 5 min of readings since Sun 11-15 14:50 UTC.">24.0%</td>', line)
                    self.assertIn('title="The weekly quota is used up."><span class="next-muted">—</span>',
                                  line)
                    self.assertNotIn("<time", line)

    def test_last_known_page_rate_tooltip_and_empty_at_use_the_prior_rate(self) -> None:
        started = AT - timedelta(minutes=10)
        member = moves.MoveMember("fixture-unit", "fixture-unit")
        progress = moves.MoveMemberProgress(member, moves.MemberMoving(started, "claude2"))
        move = moves.MoveProgress("a" * 32, "units", "claude2", "", moves.MoveInitiator.HAND, started, (progress,))
        line = self._rate_after_units_move(partial=False, history=(move,))
        self.assertIn('title="Last known good: units used 12.0%/hour on claude1 until Sun 11-15 09:50 EST.">12.0%</td>',
                      line)
        self.assertIn(">18:20</time>", line)

    def test_first_automatic_move_can_name_its_source_in_the_rate_tooltip(self) -> None:
        lookback = 43
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")
        moved_at = AT - timedelta(minutes=10)
        member = moves.MoveMember("fixture-unit", "fixture-unit")
        progress = moves.MoveMemberProgress(member, moves.MemberMoved(AT, AT - moved_at, target="claude2"))
        move = moves.MoveProgress("a" * 32, "units", "claude2", "claude1 at 2%", moves.MoveInitiator.AUTOMATIC,
                                  moved_at, (progress,), "auto")
        self._write_rate_role_selections(("units", "claude3", moved_at - timedelta(days=1)),
                                         ("units", "claude2", moved_at), cause="auto")
        row = replace(status_row("claude2"), selected_roles=("units",), weekly_left_percent=100)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        ages = (*range(0, lookback, 10), lookback)
        history = [run_out.Reading(moved_at - timedelta(minutes=age), 98 - age / 5) for age in reversed(ages)]
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(moves, "read_move_progress", return_value=(move,)),
              patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory({"claude1": history}, {}))):
            markup = accounts_page.page().decode()
        self.assertIn('title="Last known good: units used 12.0%/hour on claude1 until Sun 11-15 14:50 UTC."', markup)
        self.assertIn(">23:20</time>", markup)

    def test_console_refusal_does_not_hide_the_automatic_move_source(self) -> None:
        lookback = 40
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")
        selected_at = AT - timedelta(minutes=10)
        self._write_rate_role_selections(("units", "claude3", selected_at - timedelta(days=1)),
                                         ("units", "claude2", selected_at), cause="auto")
        refused_at = selected_at + timedelta(seconds=1)
        refused = moves.MoveMemberProgress(moves.MoveMember("units", "units"),
            moves.MemberMoveFailed(refused_at, timedelta(), "another operation holds this row", "claude2"),
            moves.MoveMemberKind.REQUEST)
        console = moves.MoveProgress("a" * 32, "units", "claude2", "", moves.MoveInitiator.CONSOLE,
                                     refused_at, (refused,))
        started = selected_at + timedelta(seconds=2)
        moved = moves.MoveMemberProgress(moves.MoveMember("fixture-unit", "fixture-unit"),
                                        moves.MemberMoved(AT, AT - started, target="claude2"))
        automatic = moves.MoveProgress("b" * 32, "units", "claude2", "claude1 at 2%", moves.MoveInitiator.AUTOMATIC,
                                       started, (moved,), "auto")
        histories = {"claude1": [run_out.Reading(selected_at - timedelta(minutes=age), 98 - age / 5)
                                 for age in range(lookback, -1, -10)]}
        row = replace(status_row("claude2"), selected_roles=("units",), weekly_left_percent=100)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(moves, "read_move_progress", return_value=(automatic, console)),
              patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory(histories, {}))):
            markup = accounts_page.page().decode()
        line = markup.split('data-account-row="claude2"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('title="Last known good: units used 12.0%/hour on claude1 until Sun 11-15 14:50 UTC.">12.0%</td>',
                      line)

    def test_legacy_refusal_journal_names_the_source_without_move_progress(self) -> None:
        moved_at = AT - timedelta(minutes=10)
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=40\n")
        path = accounts.roles_history_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        entries = (
            {"group": "units", "label": "claude3", "at": (moved_at - timedelta(days=1)).isoformat()},
            {"group": "units", "label": "claude2", "at": moved_at.isoformat(),
             "cause": "refusal", "why": "claude1 refused: weekly limit"},
        )
        _ = path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
        histories = {label: [run_out.Reading(moved_at - timedelta(minutes=age), 60 - rate * age / 60)
                             for age in range(40, -1, -10)]
                     for label, rate in (("claude1", 12), ("claude3", 30))}
        row = replace(status_row("claude2"), selected_roles=("units",), weekly_left_percent=100)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        self.assertEqual(moves.read_move_progress(), ())
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory(histories, {}))):
            markup = accounts_page.page().decode()
        self.assertIn('title="Last known good: units used 12.0%/hour on claude1 until Sun 11-15 14:50 UTC.">12.0%</td>',
                      markup)

    def test_first_manual_move_uses_the_source_rate_from_role_history(self) -> None:
        lookback = 40
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")
        moved_at = AT - timedelta(minutes=10)
        member = moves.MoveMember("fixture-unit", "fixture-unit")
        progress = moves.MoveMemberProgress(member, moves.MemberMoved(AT, AT - moved_at, target="claude2"))
        move = moves.MoveProgress("a" * 32, "units", "claude2", "units moved by hand",
                                  moves.MoveInitiator.HAND, moved_at + timedelta(seconds=1), (progress,))
        path = accounts.roles_history_file()
        self._write_rate_role_selections(
            ("units", "claude1", moved_at - timedelta(days=1)),
            ("showrunners", "claude3", moved_at - timedelta(minutes=2)),
            ("units", "claude2", moved_at),
            ("units", "claude4", AT + timedelta(minutes=1)),
        )
        readings = [run_out.Reading(moved_at - timedelta(minutes=age), 20 - age / 5)
                    for age in range(lookback, -1, -10)]
        row = replace(status_row("claude2"), selected_roles=("units",), weekly_left_percent=100)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(moves, "read_move_progress", return_value=(move,)) as read_moves,
              patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory({"claude1": readings}, {})),
              patch.object(accounts, "roles_history_file", return_value=path) as history_path):
            markup = accounts_page.page().decode()
        read_moves.assert_called_once_with()
        history_path.assert_called_once_with()
        self.assertIn('title="Last known good: units used 12.0%/hour on claude1 until Sun 11-15 14:50 UTC.">12.0%</td>',
                      markup)
        self.assertIn(">23:20</time>", markup)

    def test_role_move_with_no_members_carries_the_source_rate(self) -> None:
        line = self._rate_after_units_move(partial=False)
        self.assertIn('title="Last known good: units used 12.0%/hour on claude1 until Sun 11-15 09:50 EST.">12.0%</td>',
                      line)

    def test_later_member_move_does_not_restart_the_rate_lookback(self) -> None:
        started = AT - timedelta(minutes=3)
        member = moves.MoveMember("fixture-unit", "fixture-unit")
        progress = moves.MoveMemberProgress(member, moves.MemberMoved(AT, AT - started, target="claude2"))
        move = moves.MoveProgress("a" * 32, "units", "claude2", "", moves.MoveInitiator.HAND, started, (progress,))
        line = self._rate_after_units_move(partial=True, history=(move,))
        self.assertIn('title="Partial data: 10 min of readings since Sun 11-15 09:50 EST, '
                      + 'mixed with last known good 12.0%/hour from units on claude1.">15.0%</td>', line)

    def test_repeated_role_selection_keeps_later_move_source_out_of_the_prior_rate(self) -> None:
        lookback = 40
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")
        selected_at = AT - timedelta(minutes=10)
        repeated_at = AT - timedelta(minutes=3)
        self._write_rate_role_selections(
            ("units", "claude1", selected_at - timedelta(days=1)),
            ("units", "claude2", selected_at),
            ("units", "claude2", repeated_at),
            cause="refusal",
        )
        member = moves.MoveMember("fixture-unit", "fixture-unit")
        progress = moves.MoveMemberProgress(member, moves.MemberMoved(AT, AT - repeated_at, target="claude2"))
        later = moves.MoveProgress("a" * 32, "units", "claude2", "claude3 refused: weekly limit",
                                   moves.MoveInitiator.AUTOMATIC, repeated_at, (progress,), "refusal")
        histories = {
            label: [run_out.Reading(selected_at - timedelta(minutes=age), 60 - rate * age / 60)
                    for age in range(lookback, -1, -10)]
            for label, rate in (("claude1", 12), ("claude3", 30))
        }
        row = replace(status_row("claude2"), login="", selected_roles=("units",), weekly_left_percent=100)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(moves, "read_move_progress", return_value=(later,)),
              patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory(histories, {}))):
            markup = accounts_page.page().decode()
        line = markup.split('data-account-row="claude2"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('title="Last known good: units used 12.0%/hour on claude1 until Sun 11-15 14:50 UTC.">12.0%</td>',
                      line)

    def test_stale_destination_shows_the_source_rate_without_an_empty_time(self) -> None:
        line = self._rate_after_units_move(partial=False, read_at=AT - timedelta(minutes=16))
        self.assertIn('title="Last known good: units used 12.0%/hour on claude1 until Sun 11-15 09:50 EST.">12.0%</td>',
                      line)
        self.assertIn('title="No current weekly reading is available."><span class="next-muted">—</span>', line)
        self.assertNotIn("<time", line)

    def test_stale_destination_keeps_the_rate_from_saved_partial_readings(self) -> None:
        lookback = 40
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")
        moved_at = AT - timedelta(minutes=26)
        read_at = moved_at + timedelta(minutes=5)
        self._write_rate_role_selections(("units", "claude1", moved_at - timedelta(days=1)),
                                         ("units", "claude2", moved_at))
        histories = {
            "claude1": [run_out.Reading(moved_at - timedelta(minutes=age), 20 - age / 5)
                        for age in range(lookback, -1, -10)],
            "claude2": [run_out.Reading(moved_at, 40), run_out.Reading(read_at, 42)],
        }
        row = replace(status_row("claude2"), selected_roles=("units",), weekly_left_percent=58, read_at=read_at)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory(histories, {}))):
            markup = accounts_page.page().decode()
        line = markup.split('data-account-row="claude2"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('title="Partial data: 5 min of readings since Sun 11-15 14:34 UTC, '
                      + 'mixed with last known good 12.0%/hour from units on claude1.">13.5%</td>', line)
        self.assertIn('title="No current weekly reading is available."><span class="next-muted">—</span>', line)
        self.assertNotIn("<time", line)

    def test_move_uses_valid_source_spans_across_a_weekly_reset(self) -> None:
        lookback = 40
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")
        reset = AT - timedelta(minutes=7)
        history = [run_out.Reading(reset - timedelta(minutes=age), 40 - age / 5)
                   for age in range(lookback + 10, 0, -10)]
        status = accounts.AccountStatus("~/.claude1", self.review_root.parent / ".claude1", True, True, True,
                                        "claude1", "fixture-source", "", (), (), accounts.McpServerDifferences())
        weekly = usage_store.StoredWindow(left=62, at=history[-1].at.isoformat(), resets=reset.isoformat())
        history.extend((run_out.Reading(reset, 0), run_out.Reading(reset + timedelta(minutes=2), 1)))
        make_row = cast(Callable[..., accounts.StatusRow], getattr(accounts, "_status_row"))
        source = replace(make_row(status, usage_store.StoredUsage(weekly=weekly), AT, ()), login="")
        self.assertIsInstance(source.resets_at, accounts.StatusUnavailable)
        destination = replace(status_row("claude2"), login="", selected_roles=("units",), weekly_left_percent=100)
        reading = accounts.StatusReading((source, destination), (), (), timezone.utc, AT)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory({"claude1": history}, {}))):
            for offset, expected_time, expected_rate in ((-2, "14:51", 12.0), (2, "14:55", 13.2)):
                with self.subTest(offset=offset):
                    moved_at = reset + timedelta(minutes=offset)
                    self._write_rate_role_selections(("units", "claude1", reset - timedelta(days=1)),
                                                     ("units", "claude2", moved_at))
                    markup = accounts_page.page().decode()
                    line = markup.split('data-account-row="claude2"', 1)[1].split("</tr>", 1)[0]
                    self.assertIn(f'title="Last known good: units used {expected_rate:.1f}%/hour on claude1 until '
                                  + f'Sun 11-15 {expected_time} UTC.">{expected_rate:.1f}%</td>', line)

    def test_first_producers_move_uses_the_inherited_account_at_selection_time(self) -> None:
        lookback = 40
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")
        moved_at = AT - timedelta(minutes=10)
        self._write_rate_role_selections(
            ("showrunners", "claude1", moved_at - timedelta(days=1)),
            ("producers", "claude2", moved_at),
            ("showrunners", "claude3", moved_at + timedelta(minutes=5)),
        )
        history = [run_out.Reading(moved_at - timedelta(minutes=age), 20 - age / 5)
                   for age in range(lookback, -1, -10)]
        destination = replace(status_row("claude2"), login="", roles=("producers",),
                              selected_roles=("producers",), weekly_left_percent=100)
        reading = accounts.StatusReading((destination,), (), (), timezone.utc, AT)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(moves, "read_move_progress", return_value=()),
              patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory({"claude1": history}, {}))):
            markup = accounts_page.page().decode()
        line = markup.split('data-account-row="claude2"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('title="Last known good: producers used 12.0%/hour on claude1 until Sun 11-15 14:50 UTC.">12.0%</td>',
                      line)

    def test_first_producers_move_ignores_a_later_selection_with_the_same_time(self) -> None:
        lookback = 40
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")
        moved_at = AT - timedelta(minutes=10)
        self._write_rate_role_selections(
            ("showrunners", "claude1", moved_at - timedelta(days=1)),
            ("producers", "claude2", moved_at),
            ("showrunners", "claude3", moved_at),
        )
        histories = {
            label: [run_out.Reading(moved_at - timedelta(minutes=age), 60 - rate * age / 60)
                    for age in range(lookback, -1, -10)]
            for label, rate in (("claude1", 12), ("claude3", 30))
        }
        row = replace(status_row("claude2"), login="", roles=("producers",),
                      selected_roles=("producers",), weekly_left_percent=100)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(moves, "read_move_progress", return_value=()),
              patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory(histories, {}))):
            markup = accounts_page.page().decode()
        line = markup.split('data-account-row="claude2"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('title="Last known good: producers used 12.0%/hour on claude1 until Sun 11-15 14:50 UTC.">12.0%</td>',
                      line)

    def test_role_selection_keeps_the_source_rate_after_its_move_progress_is_pruned(self) -> None:
        lookback = 40
        _ = write_config_fixture(conf.path("accounts"), f"rate.lookback_minutes={lookback}\n")
        moved_at = AT - timedelta(minutes=10)
        map_path = checked_groups_file(accounts.groups_file())
        map_path.parent.mkdir(parents=True, exist_ok=True)
        _ = map_path.write_text(json.dumps({"showrunners": "claude1"}))
        with patch.object(role_map, "is_role_map_host", return_value=True):
            role_map.write_role_map(role_map.RoleMapChange("producers", "claude2", "fixture move",
                                                         moved_at.isoformat(), "fixture-selection"))
        history = [run_out.Reading(moved_at - timedelta(minutes=age), 20 - age / 5)
                   for age in range(lookback, -1, -10)]
        row = replace(status_row("claude2"), login="", roles=("producers",),
                      selected_roles=("producers",), weekly_left_percent=100)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        newer = moves.MoveProgress("a" * 32, "producers", "claude2", "claude3 refused: weekly limit",
                                   moves.MoveInitiator.AUTOMATIC, AT, (), "refusal")
        role_history = accounts.roles_history_file()
        previous_history = role_history.read_text(encoding="utf-8")
        stopped_entry = json.dumps({
            "group": "producers", "label": "claude3", "source_account": "claude2",
            "at": (AT - timedelta(minutes=2)).isoformat(), "move_id": "b" * 32, "stopped": True,
        }) + "\n"
        rates = run_out.AccountReadingHistory({"claude1": history}, {})
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(run_out, "read_page_history", return_value=rates),
              patch.object(run_out, "read_account_history", return_value=rates),
              patch.object(accounts, "_stored_claude_rate_rows", return_value=(row,))):
            for batches, stopped in (((), ""), ((newer,), ""), ((), stopped_entry)):
                with (self.subTest(batches=batches, stopped=bool(stopped)),
                      patch.object(moves, "read_move_progress", return_value=batches)):
                    _ = role_history.write_text(previous_history + stopped, encoding="utf-8")
                    markup = accounts_page.page().decode()
                    line = markup.split('data-account-row="claude2"', 1)[1].split("</tr>", 1)[0]
                    self.assertIn('title="Last known good: producers used 12.0%/hour on claude1 until '
                                  + 'Sun 11-15 14:50 UTC.">12.0%</td>', line)
                    self.assertIn(">23:20</time>", line)
                    rate = accounts.account_usage_rate("claude2", AT, account_config=conf.read("accounts"))
                    assert isinstance(rate, run_out.LastKnownRate)
                    source, = rate.sources
                    self.assertEqual((source.account.label, source.until, rate.points_per_hour),
                                     ("claude1", moved_at, 12.0))

    def test_weekly_forecast_keeps_spans_across_a_reset_and_skips_the_refill(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=50\n")
        reset = AT - timedelta(minutes=1)
        rows = (
            replace(status_row("claude1"), weekly_left_percent=98, resets_at=reset + run_out.WEEK),
            replace(status_row("claude2"), weekly_left_percent=98),
        )
        history = [run_out.Reading(AT - timedelta(minutes=2 + 10 * step), 99 - step)
                   for step in range(12, -1, -1)]
        histories = {"claude1": [*history, run_out.Reading(reset, 1)], "claude2": history}
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT)
        with patch.object(run_out, "read_page_history", return_value=run_out.AccountReadingHistory(histories, {})):
            markup = accounts_page.board(reading)

        table = markup.split('aria-label="Accounts"', 1)[1].split("</table>", 1)[0]
        lines = table.split("<tbody>", 1)[1].split("</tr>")[:-1]
        self.assertIn(">7.1%</td>", lines[0])
        self.assertIn(">Mon 04:47</time>", lines[0])
        self.assertIn(">6.0%</td>", lines[1])
        self.assertIn(">Mon 07:20</time>", lines[1])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_an_open_page_reloads_for_a_newer_script_after_a_visible_edit_or_save_ends(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "review_links.conf",
                                 "page_refresh_seconds=15\naccounts_page_seconds=30\npage_request_timeout_seconds=5\n")
        with patch.object(accounts, "read_status", return_value=sort_reading()):
            content = accounts_page.page()
        rendered = accounts_page.AccountsRender(content, .1, 200).with_recent_times((.1,)).decode()
        self.assertEqual(rendered.count(f'data-script-version="{accounts_page.SCRIPT_VERSION}"'), 1)
        # A newer server's layout that this script cannot sort: the same entries made the old script throw
        # "insertBefore: parameter 1 is not of type 'Node'" on every update.
        newer = re.sub(r'(data-sort-table="roles" data-sort-default="role" data-sort-orders=")[^"]*"',
                       lambda match: match.group(1) + html.escape(json.dumps({"role": [{"index": 0, "details": True}]})) + '"',
                       rendered.replace(accounts_page.SCRIPT_VERSION, "newer-script"), count=1)
        self.assertNotEqual(newer, rendered.replace(accounts_page.SCRIPT_VERSION, "newer-script"))
        setup = "<script>localStorage.removeItem('roles-sort');Date.now=()=>200000;</script>"
        newer_reply = "()=>Promise.resolve({ok:true,text:async()=>NEWER_PAGE})".replace(
            "NEWER_PAGE", json.dumps(newer).replace("</", "<\\/"))
        # The page has no text field of its own, so the probe adds one.
        place = ("document.querySelector('[data-accounts]').before(document.createElement('textarea'));"
                 + "scrollTo({top:120,behavior:'instant'});")
        page = rendered.replace("<script>", setup + "<script>", 1)
        draft = "type(document.querySelector('textarea'),'typed words');"
        with self.subTest(hold="a visible draft"):
            self.assertEqual(newer_script_reload_results(
                page, newer=newer_reply, place=place, start=draft,
                end="type(document.querySelector('textarea'),'');"), [[]])
        with self.subTest(hold="none, for a hidden draft"):
            self.assertEqual(newer_script_reload_results(
                page, newer=newer_reply, place=place, holds=False,
                start=draft + "document.querySelector('textarea').hidden=true;"), [[]])
        with self.subTest(hold="a color save that never answers"):
            save = """
  const timeout=AbortSignal.timeout, saveDeadline=new AbortController();
  AbortSignal.timeout=()=>saveDeadline.signal;
  try{
   document.querySelector('[data-color-key="account.claude1"]').click();
   type(document.querySelector('#account-color-value'),'#123456');
   document.querySelector('[data-color-picker] [data-color-save]').click();
  }finally{AbortSignal.timeout=timeout;}
  check(!document.querySelector('[data-color-picker]').open,'the save closes the color dialog');
"""
            # Report failures before navigation clears the probe state.
            release = """
  if(failures.length) throw new Error('The save hold checks failed.');
  saveDeadline.abort(new DOMException('The save timed out.','TimeoutError'));
"""
            self.assertEqual(newer_script_reload_results(
                page, newer=newer_reply, place=place, start=save, saves=True, end=release), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_sort_controls_reverse_and_persist_through_refresh(self) -> None:
        reading = sort_reading()
        reading = replace(reading, rows=tuple(replace(row, roles=(*row.roles, "units"),
            role_counts=(*row.role_counts, accounts.RoleSessionCounts(9, 0, 0, 0))) if row.label == "claude2"
            else row for row in reading.rows))
        with patch.object(accounts, "read_status", return_value=reading):
            content = accounts_page.page()
        rendered = accounts_page.AccountsRender(content, .1, 200).with_recent_times((.1,)).decode()
        setup = '''<script>
localStorage.removeItem('accounts-sort');Date.now=()=>200000;
const realFetch=fetch;let reads=0;
window.fetch=()=>{reads++;return Promise.resolve({ok:true,text:async()=>FRESH_PAGE});};
</script>'''.replace("FRESH_PAGE", json.dumps(rendered).replace("</", "<\\/"))
        probe = '''<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const table=name=>document.querySelector('[data-sort-table="'+name+'"] table');
 const header=(name,key)=>[...table(name).querySelectorAll('th[aria-sort]')]
  .find(node=>node.querySelector('.sort-label').textContent.replace(/[▲▼]/g,'')===key);
 const rows=name=>[...table(name).tBodies[0].rows];
 const labels=(name,index)=>rows(name).filter(row=>!row.hasAttribute('data-summary'))
  .map(row=>row.cells[index].textContent).filter(Boolean).join(',');
 const direction=node=>node.getAttribute('aria-sort');
 const activate=(node,key)=>node.dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
 const checkUnits=()=>{
  const units=rows('roles').find(row=>row.cells[0].textContent==='units');
  const other=units?.nextElementSibling;
  check(units?.cells[4].textContent==='claude1' && units.cells[5].textContent==='2' &&
   other?.cells[4].textContent==='claude2' && other.cells[5].textContent==='9' &&
   [...other.cells].slice(0,4).every(cell=>!cell.firstChild),
   'the second units account stays under the selected row');
  check(rows('roles').every(row=>row.cells.length===table('roles').tHead.rows[0].cells.length),
   'each role row matches the headings with max context');
  check(rows('roles').at(-1).hasAttribute('data-summary'),'the roles summary remains last');
 };
 try{
  frameElement.style.width='1280px';frameElement.style.height='520px';await flush();
  const cards=['accounts','roles','models'];
  for(const name of cards){
   const headings=[...table(name).querySelectorAll('th[aria-sort]')];
   check(headings.every(node=>node.tabIndex===0 && getComputedStyle(node).cursor==='pointer'),
    name+' headers support focus and display a pointer');
   check(headings.filter(node=>direction(node)!=='none').length===1,name+' has one active sort');
  }
  const defaultAccounts='claude1,claude2,claude3,codex1,codex2';
  check(labels('accounts',1)===defaultAccounts,'the default shows each account label once');
  checkUnits();
  const account=header('accounts','account');
  account.click();
  check(direction(account)==='descending' && labels('accounts',1)==='codex2,codex1,claude3,claude2,claude1',
   'the account header reverses the label order');
  account.click();
  check(labels('accounts',1)===defaultAccounts,'the account header restores the label order');
  const left=header('accounts','left');
  left.focus();activate(left,'Enter');
  check(direction(left)==='ascending' && labels('accounts',1)==='codex1,claude1,claude2,claude3,codex2',
   'Enter sorts by remaining quota and keeps missing readings last');
  check(!activate(left,' '),'Space prevents scrolling while sorting');
  const sortedAccounts='claude1,claude2,codex1,claude3,codex2';
  check(direction(left)==='descending' && labels('accounts',1)===sortedAccounts,'Space reverses the sort and keeps missing quota last');
  const busy=header('roles','busy'), total=rows('roles').at(-1);
  busy.click();
  check(direction(busy)==='descending' && busy.querySelector('.sort-arrow').textContent==='▼',
   'busy starts with a descending arrow');
  busy.click();
  check(direction(busy)==='ascending' && rows('roles').at(-1)===total,'the roles summary remains last');
  const saved=name=>JSON.parse(localStorage.getItem(name+'-sort'));
  check(saved('accounts').column==='left' && saved('roles').column==='busy','the tables store independent choices');
  const oldTable=table('accounts');
  document.dispatchEvent(new Event('visibilitychange'));await flush();await flush();
  check(reads>0 && table('accounts')!==oldTable,'refresh replaces the tables');
  check(labels('accounts',1)===sortedAccounts && direction(header('roles','busy'))==='ascending',
   'refresh preserves the sort in both tables');
  checkUnits();
  for(const name of ['accounts','roles']){
   for(const node of table(name).querySelectorAll('th[aria-sort]')){
    node.click();
    checkUnits();
    const first=direction(node);
    node.click();
    checkUnits();
    check(first!=='none' && first!==direction(node),name+' header reverses');
    const tables=[...table(name).querySelectorAll('th[aria-sort]')];
    check(tables.filter(other=>direction(other)!=='none').length===1,name+' keeps one active sort');
   }
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        page = rendered.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def test_models_table_counts_launch_arguments_in_the_usual_effort_row(self) -> None:
        home = self.review_root.parent / ".codex1"
        reader = accounts.SessionModelReader()
        model = "gpt-6.2-sol"
        arguments = ["codex", f"--model={model}", "--config=model_reasoning_effort=high"]
        with (patch.object(reader, "_footer", side_effect=[(f"{model} high | fixture",), ()]),
              patch.object(reader, "_worker_launch", return_value=accounts.WorkerModelLaunch(arguments, 42, "start"))):
            footer = reader.worker(home, "fixture-footer", "codex", staff_pane="fixture:footer")
            launch = reader.worker(home, "fixture-launch", "codex", staff_pane="fixture:launch")
        assert isinstance(footer, accounts.ObservedSessionModel)
        assert isinstance(launch, accounts.ObservedSessionModel)
        workers = Counter((footer, launch))
        names: dict[accounts.SessionModel, accounts.ModelSessionNames] = {}
        for pair, name in ((footer, "footer-worker"), (launch, "launch-worker")):
            names.setdefault(pair, accounts.ModelSessionNames()).names.append(name)
        row = replace(status_row("codex1"), tool="codex", folder=str(home), roles=("workers", "designer"),
                      role_counts=(accounts.RoleSessionCounts(0, 2, 0, 0), accounts.RoleSessionCounts(1, 0, 0, 0)),
                      models_by_role={"workers": workers, "designer": Counter({launch: 1})},
                      model_names_by_role={"workers": names, "designer": {launch: accounts.ModelSessionNames(["design-job"])}})
        markup = accounts_page.models_board(accounts.StatusReading((row,), (), (), timezone.utc, AT))
        self.assertNotIn("(launch settings)", markup)
        model_row, summary = markup.split("<tbody>", 1)[1].split("<tr data-summary>", 1)
        self.assertEqual(model_row.count("</tr>"), 1)
        self.assertIn(f">{model}</span>", model_row)
        self.assertIn(">high</span>", model_row)
        self.assertIn(f'id="model-count-{model}-high-workers" tabindex="0" aria-label="2: footer-worker, launch-worker"',
                      model_row)
        self.assertIn(f'id="model-count-{model}-high-designer" tabindex="0" aria-label="1: design-job"', model_row)
        self.assertIn(">total</span>", summary)

    def test_page_uses_the_saved_worker_model_with_a_hidden_footer(self) -> None:
        from scripts.lib import transcripts

        configuration = Path(os.environ["CONF_DIR"])
        write_machine_config(configuration)
        home = self.review_root.parent / "home"
        codex = home / ".codex1"
        director_id, worker_id = staff.StaffId(str(uuid4())), staff.StaffId(str(uuid4()))
        director = staff.StaffRow(director_id, "unit", "fixture-unit", staff.StaffRoot(),
                                  current_session=director_id, worktree=staff.PresentWorktree("natedev", home))
        worker = staff.StaffRow(worker_id, "worker", "fixture-worker", staff.ReportsTo(director_id),
                                current_session=worker_id, home=staff.SessionHome(codex),
                                ownership=staff.RecordedOwnership(1, "codex", "natedev"))
        source = codex / "sessions" / f"rollout-{worker.current_session}.jsonl"
        source.parent.mkdir(parents=True)
        _ = source.write_text(json.dumps({"type": "turn_context", "timestamp": AT.isoformat(),
            "payload": {"model": "gpt-6.2-astra", "effort": "xhigh"}}) + "\n", encoding="utf-8")
        snapshot = staff.StaffSnapshot((director, worker))
        opened = worker_panes.OpenWorker(worker, "fixture:worker", "fixture:terminal", herdr.AgentStatus.IDLE)
        launch = accounts.WorkerModelLaunch(["codex"], 42, "start")
        account_row = accounts.CodexStatus("~/.codex1", codex, True, True, "codex1",
                                           "fixture@example.invalid", "workers", (), ())
        with (scratch_account_home(home, {"USER_ZONE": "UTC"}, clear=False),
              patch.dict(os.environ, {"CONF_DIR": str(configuration)}),
              patch.object(staff, "local_snapshot", return_value=snapshot),
              patch.object(worker_panes, "observe_parents", return_value={director.id: [opened]}),
              patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK),
              patch.object(accounts.SessionModelReader, "_footer", return_value=()),
              patch.object(accounts.SessionModelReader, "_worker_launch", return_value=launch) as launched,
              patch.object(accounts, "session_started_at", return_value=AT - timedelta(minutes=1)),
              patch.object(accounts, "_local_codex_processes", return_value={}),
              patch.object(accounts._codex_loaded_starts, "read", return_value={}),  # pyright: ignore[reportPrivateUsage]
              patch.object(accounts, "account_statuses", return_value=[]),
              patch.object(accounts, "codex_statuses", return_value=[account_row]),
              patch.object(accounts, "_status_workers_account",
                           return_value=accounts.CodexWorkersAccount("codex1", codex)),
              patch.object(accounts, "group_accounts", return_value=accounts.GroupAccounts()),
              patch.object(accounts, "_codex_home_login", return_value=""),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("unexpected SSH"))):
            accounts.record_accounts_page_observation()
            with ExitStack() as render:
                _ = render.enter_context(patch.object(transcripts, "open_transcript",
                                        side_effect=AssertionError("render opened a transcript")))
                for name in ("_read_local_role_sessions", "account_statuses", "codex_statuses", "_codex_home_login",
                             "_default_claude_login"):
                    _ = render.enter_context(patch.object(accounts, name, side_effect=AssertionError(f"render called {name}")))
                page = accounts_page.page()
            launched.return_value = replace(launch, started="new launch")
            source.unlink()
            accounts.record_accounts_page_observation()
            restarted = accounts_page.page()

        self.assertIn(b'id="model-count-gpt-6.2-astra-xhigh-workers" tabindex="0" aria-label="1: fixture-unit/fixture-worker"', page)
        self.assertIn(b'id="model-count-unknown---workers" tabindex="0" aria-label="1: fixture-unit/fixture-worker"', restarted)
        self.assertNotIn(b'id="model-count-gpt-6.2-astra-xhigh-workers"', restarted)

    def test_models_table_total_tooltips_use_each_session_name_once(self) -> None:
        model = accounts.ObservedSessionModel("gpt-6.2-sol", "high")
        roles = ("workers", "designer", "reviewer")
        row = replace(status_row("codex1"), tool="codex", roles=roles,
                      role_counts=(accounts.RoleSessionCounts(1, 0, 0, 0),) * len(roles),
                      models_by_role={role: Counter({model: 1}) for role in roles},
                      model_names_by_role={
                          role: {model: accounts.ModelSessionNames([name])}
                          for role, name in zip(roles, ("worker", "design-job", "review-job"), strict=True)
                      })
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        markup = accounts_page.models_board(reading)
        for cell_id in ("model-count-gpt-6.2-sol-high-total", "model-count-total--total"):
            with self.subTest(cell_id=cell_id):
                self.assertIn(f'id="{cell_id}" tabindex="0" aria-label="3: design-job, review-job, worker"'
                              + ' data-model-sessions="design-job\nreview-job\nworker"', markup)

    def test_models_table_total_tooltips_list_distinct_sessions_with_the_same_name(self) -> None:
        model = accounts.ObservedSessionModel("gpt-6.2-sol", "high")
        row = replace(status_row("codex1"), tool="codex", roles=("workers",),
                      role_counts=(accounts.RoleSessionCounts(2, 0, 0, 0),),
                      models_by_role={"workers": Counter({model: 2})},
                      model_names_by_role={"workers": {model: accounts.ModelSessionNames(["worker", "worker"])}})
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        markup = accounts_page.models_board(reading)
        for cell_id in ("model-count-gpt-6.2-sol-high-total", "model-count-total--total"):
            with self.subTest(cell_id=cell_id):
                self.assertIn(f'id="{cell_id}" tabindex="0" aria-label="2: worker, worker"'
                              + ' data-model-sessions="worker\nworker"', markup)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_model_counts_show_session_names_on_hover_and_focus(self) -> None:
        model = accounts.ObservedSessionModel("claude-opus-5-5", "low")
        high = accounts.ObservedSessionModel(model.model, "high")
        earlier = accounts.ObservedSessionModel("claude-fable-5-1", "low")
        names = ['alpha & "beta"', "hana-unit (mac)", "zeta"]
        fixture = replace(status_row("claude1"), roles=("units", "workers"),
                          role_counts=(accounts.RoleSessionCounts(4, 0, 0, 0), accounts.UnknownRoleCounts()),
                          models_by_role={"units": Counter({model: 3, high: 1})},
                          model_names_by_role={"units": {model: accounts.ModelSessionNames(names[::-1]),
                                                         high: accounts.ModelSessionNames(["high-unit"])}})
        observed = replace(status_row("claude2"), role_counts=(accounts.RoleSessionCounts(7, 0, 0, 0),))
        reading = accounts.StatusReading((fixture, observed), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            page = accounts_page.page().decode()
        refreshed = replace(fixture,
                            role_counts=(accounts.RoleSessionCounts(6, 0, 0, 0), accounts.UnknownRoleCounts()),
                            models_by_role={"units": Counter({earlier: 1, model: 3, high: 2})},
                            model_names_by_role={"units": {**fixture.model_names_by_role["units"],
                                earlier: accounts.ModelSessionNames(["fable-unit"]),
                                high: accounts.ModelSessionNames(["high-unit", "new-unit"])}})
        with patch.object(accounts, "read_status", return_value=replace(reading, rows=(refreshed, observed))):
            fresh = accounts_page.AccountsRender(accounts_page.page(), .1, 200).with_recent_times((.1,)).decode()
        setup = MENU_SETUP.replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/"))
        probe = r"""<script>
(async()=>{
const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
try{
 frameElement.style.width='800px';frameElement.style.height='520px';await flush();
 const table=document.querySelector('table[aria-label="Models"]');
 const [model,high,total]=table.tBodies[0].rows;
 const count=model.cells[7], tooltip=document.querySelector('.model-tooltip');
 const names=['alpha & "beta"','hana-unit (mac)','zeta'];
 check(tooltip.matches('.tooltip'),'the model tooltip uses the shared Console style');
 count.scrollIntoView({block:'center'});
 check(count.textContent==='3','the cell contains only the count');
 check(count.tabIndex===0 && !count.hasAttribute('title'),'the tooltip cell supports focus');
 check(names.every(name=>count.getAttribute('aria-label')?.includes(name)),'the accessible name includes every session');
 check(model.cells[3].tabIndex<0 && !model.cells[3].dataset.modelSessions,'zero has no tooltip');
 check(total.cells[7].tabIndex<0 && !total.cells[7].dataset.modelSessions,'unknown has no tooltip');
 count.dispatchEvent(new PointerEvent('pointerover',{bubbles:true}));
 check(!tooltip.hidden && tooltip.textContent===names.join('\n'),'hover shows one line per name in order');
 count.dispatchEvent(new PointerEvent('pointerout',{bubbles:true}));
 check(tooltip.hidden,'leaving the count hides its tooltip');
 count.focus({preventScroll:true});
 check(document.activeElement===count,'keyboard focus reaches the count');
 // The screenshot frame sets the active element without sending a focus event.
 count.dispatchEvent(new FocusEvent('focusin',{bubbles:true}));
 check(!tooltip.hidden && tooltip.textContent===names.join('\n'),'focus shows the same tooltip');
 const tip=tooltip.getBoundingClientRect(), bounds=table.getBoundingClientRect();
 check(tip.left>=Math.max(0,bounds.left) && tip.right<=Math.min(innerWidth,bounds.right)+1 &&
   tip.top>=Math.max(0,bounds.top) && tip.bottom<=Math.min(innerHeight,bounds.bottom)+1,
   'the tooltip stays inside the visible table');
 document.documentElement.dataset.theme='light';
 check(getComputedStyle(tooltip).backgroundColor==='rgb(25, 35, 57)','the light tooltip uses the console color');
 document.documentElement.dataset.theme='dark';
 check(getComputedStyle(tooltip).backgroundColor==='rgb(228, 234, 244)','the dark tooltip uses the console color');
 const other=high.cells[5];
 count.dispatchEvent(new PointerEvent('pointerover',{bubbles:true}));
 other.focus({preventScroll:true});
 other.dispatchEvent(new FocusEvent('focusin',{bubbles:true}));
 check(document.activeElement===other && !tooltip.hidden && tooltip.textContent==='high-unit',
   'focus on a second cell takes priority over the earlier hover');
 document.dispatchEvent(new Event('visibilitychange'));await flush();
 const rows=document.querySelector('table[aria-label="Models"]').tBodies[0].rows;
 const restored=rows[2].cells[5];
 check(!other.isConnected && restored.textContent==='2' && document.activeElement===restored &&
   !tooltip.hidden && tooltip.textContent==='high-unit\nnew-unit',
   'refresh restores focus and the tooltip for the same model, effort and column');
 const busy=document.querySelector('#role-count-workers-busy');
 busy.scrollIntoView({block:'center'});
 busy.focus({preventScroll:true});
 busy.dispatchEvent(new FocusEvent('focusin',{bubbles:true}));
 check(!busy.textContent && !tooltip.hidden && tooltip.textContent==='claude1: unknown',
   'focus explains the missing count on the unassigned role');
 check(getComputedStyle(tooltip).textAlign==='right','account counts align to the right');
}catch(error){failures.push(String(error));}
realFetch('/probe',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = page.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_models_table_sorts_and_previews_and_saves_a_model_color(self) -> None:
        opus = "claude-opus-5-5"
        models = (accounts.ObservedSessionModel(opus, "low"),
                  accounts.ObservedSessionModel("gpt-6.2-sol", "medium"),
                  accounts.ObservedSessionModel(opus, "high"),
                  accounts.ObservedSessionModel("claude-fable-5-1", "max"))
        role_counts = {
            "producers": (5, 0, 2, 4, 1),
            "showrunners": (2, 6, 4, 0, 3),
            "units": (3, 2, 0, 7, 1),
            "workers": (0, 8, 3, 1, 2),
        }
        fixture = replace(status_row("claude1"), roles=tuple(role_counts),
                          role_counts=tuple(accounts.RoleSessionCounts(sum(values), 0, 0, 0)
                                            for values in role_counts.values()),
                          models_by_role={role: Counter({model: count for model, count in zip(models, values) if count})
                                          for role, values in role_counts.items()})
        reading = accounts.StatusReading((fixture,), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            content = accounts_page.page()
        rendered = accounts_page.AccountsRender(content, .1, 200).with_recent_times((.1,)).decode()
        setup = MENU_SETUP.replace("FRESH_PAGE", json.dumps(rendered).replace("</", "<\\/"))
        probe = """<script>
(async()=>{
 const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const table=()=>document.querySelector('table[aria-label="Models"]');
 const headings=()=>[...table().tHead.rows[0].cells];
 const header=key=>table().querySelector('[data-model-sort="'+key+'"]');
 const account=key=>document.querySelector('[data-account-sort="'+key+'"]');
 const rows=()=>[...table().tBodies[0].rows];
 const cellText=row=>[...row.cells].map(cell=>cell.textContent);
 const swatch=()=>table().querySelector('[data-color-key="model.claude-opus-5-5"]');
 const word=()=>table().querySelector('[data-color-text="model.claude-opus-5-5"]');
 const picker=document.querySelector('#account-color-value');
 const action=name=>document.querySelector('[data-color-'+name+']');
 const box=node=>{
  const range=document.createRange();range.selectNodeContents(node);
  return range.getBoundingClientRect();
 };
 try{
  frameElement.style.width='1280px';frameElement.style.height='520px';await flush();
  check(headings().map(cell=>cell.dataset.modelSort || '').join(',')===
   'model,,effort,producers,showrunners,units,workers,total','the Models columns are in order');
  check(rows().map(row=>cellText(row).slice(0,3).join(':')).join(',')===
   'claude-fable-5-1::max,claude-opus-5-5::low,::high,gpt-6.2-sol::medium,unknown::-,total::',
   'model IDs and efforts are grouped');
  check(rows().at(-1).cells[7].textContent===document.querySelector('[data-sort-table=roles] tbody')
   .lastElementChild.cells[7].textContent,'both tables show the same total');
  check(rows()[0].cells[4].querySelector('.inactive').textContent==='0','zero has a muted tone');
  check(table().querySelectorAll('[data-color-key="model.claude-opus-5-5"]').length===1,'each model has one swatch');
  check(header('model').getAttribute('aria-sort')==='ascending','model ascending is the default');
  const labelBox=span=>box(span.querySelector('span:not(.sort-arrow)') ??
   [...span.childNodes].find(node=>node.nodeType===Node.TEXT_NODE));
  const layout=key=>{
   const cell=header(key), right=cell.classList.contains('right');
   const label=labelBox(cell.querySelector('.sort-label'));
   const value=box(rows().map(row=>row.cells[cell.cellIndex]).find(item=>item.textContent));
   const arrow=cell.querySelector('.sort-arrow').getBoundingClientRect();
   const edge=right ? 'right' : 'left';
   check(Math.abs(label[edge]-value[edge])<=1,key+' header aligns with the values');
   check(right ? arrow.right<label.left : arrow.left>label.right,key+' arrow is on the correct side');
   const labels=[...table().querySelectorAll('.sort-label')].map(labelBox);
   check(labels.every(other=>arrow.right<=other.left || arrow.left>=other.right),key+' arrow clears the labels');
   const scroll=table().parentElement;
   check(scroll.scrollWidth===scroll.clientWidth,key+' fits at 1280px');
  };
  layout('model');
  const total=rows().at(-1).outerHTML;
  const names={low:'claude-opus-5-5', medium:'gpt-6.2-sol', high:'claude-opus-5-5',
   max:'claude-fable-5-1','-':'unknown'};
  const expectedOrders={
   model:['max,low,high,medium,-','medium,low,high,max,-'],
   effort:['low,medium,high,max,-','max,high,medium,low,-'],
   producers:['low,max,high,-,medium','medium,-,high,max,low'],
   showrunners:['medium,high,-,low,max','max,low,-,high,medium'],
   units:['max,low,medium,-,high','high,-,medium,low,max'],
   workers:['medium,high,-,max,low','low,max,-,high,medium'],
   total:['medium,max,low,high,-','-,high,low,max,medium'],
  };
  const checkOrder=(key,reverse)=>{
   const ordered=rows().slice(0,-1);
   check(ordered.map(row=>row.cells[2].textContent).join(',')===expectedOrders[key][Number(reverse)],
    key+' shows the expected order');
   let previous='';
   for(const row of ordered){
    const model=names[row.cells[2].textContent], start=model!==previous;
    check(row.cells[0].textContent===(start ? model : ''),key+' labels each consecutive model group');
    check((row.cells[1].querySelector('button')?.dataset.colorKey || '')===
     (start && model!=='unknown' ? 'model.'+model : ''),key+' shows a swatch for each consecutive model group');
    previous=model;
   }
  };
  checkOrder('model',false);
  header('model').click();checkOrder('model',true);
  header('model').click();
  for(const key of ['effort','producers','showrunners','units','workers','total']){
   const cell=header(key), direction=key==='effort' ? 'ascending' : 'descending';
   check(cell.tabIndex===0,key+' supports focus');
   cell.focus();
   cell.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
   check(cell.getAttribute('aria-sort')===direction,key+' sorts on Enter');
   checkOrder(key,false);
   layout(key);
   cell.click();
   check(cell.getAttribute('aria-sort')===(direction==='ascending' ? 'descending' : 'ascending'),key+' reverses on click');
   checkOrder(key,true);
   layout(key);
   check(rows().at(-1).outerHTML===total,key+' keeps the total at the end');
  }
  header('workers').click();
  check(rows()[0].cells[0].textContent==='gpt-6.2-sol','worker count sorts numerically');
  account('left').click();
  check(JSON.parse(localStorage.getItem('accounts-sort')).column==='left' &&
   JSON.parse(localStorage.getItem('models-sort')).column==='workers','each table stores its own choice');
  const prior=table();
  document.dispatchEvent(new Event('visibilitychange'));await flush();await flush();
  check(table()!==prior && header('workers').getAttribute('aria-sort')==='descending' &&
   rows()[0].cells[0].textContent==='gpt-6.2-sol','refresh retains the Models sort');
  swatch().click();
  picker.value='#102030';action('try').click();
  check(word().style.color==='rgb(16, 32, 48)' && swatch().style.background==='rgb(16, 32, 48)',
   'Try previews the model name and swatch');
  action('cancel').click();
  check(word().style.color==='rgb(224, 138, 92)' && saves.length===0,'Cancel restores the configured color');
  swatch().click();picker.value='#203040';action('save').click();
  const form=new URLSearchParams(saves[0].options.body);
  check(form.get('key')==='model.claude-opus-5-5' && form.get('value')==='#203040','Save sends the model color key');
  saves[0].resolve({ok:true,json:async()=>({state:'saved'})});await flush();
  const defaultSwatch=table().querySelector('[data-color-key="model.gpt-6.2-sol"]');
  const defaultWord=table().querySelector('[data-color-text="model.gpt-6.2-sol"]');
  const popup=document.querySelector('[data-color-picker]');
  for(const [theme,ink] of [['light','#0b0b0b'],['dark','#f0efec']]){
   document.documentElement.dataset.theme=theme;
   check(defaultSwatch.dataset.savedColor==='' &&
    getComputedStyle(defaultSwatch).backgroundColor===getComputedStyle(defaultWord).color,
    'a model without a color uses the theme ink for its name and swatch');
   defaultSwatch.click();
   check(popup.open && picker.value===ink,'the unconfigured swatch opens the picker with the theme ink');
   picker.value='#123456';action('try').click();action('cancel').click();
   check(defaultWord.style.color==='' && defaultSwatch.style.background==='',
    'Cancel restores the theme ink');
  }
  defaultSwatch.click();picker.value='#304050';action('save').click();
  const newColor=new URLSearchParams(saves[1].options.body);
  check(newColor.get('key')==='model.gpt-6.2-sol' && newColor.get('value')==='#304050',
   'Save sends the missing model color key');
  saves[1].resolve({ok:true,json:async()=>({state:'saved'})});await flush();
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        page = rendered.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_role_sort_preserves_the_empty_at_color(self) -> None:
        row = replace(status_row("claude1"), roles=("units", "showrunners"), weekly_left_percent=8)
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT)
        forecast = run_out.RunOutAt(AT + timedelta(hours=3))
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(run_out, "weekly_run_out", return_value=forecast)):
            rendered = accounts_page.page().decode()
        probe = '''<script>
const failures=[];
try{
 const table=document.querySelector('[data-sort-table="accounts"] table');
 const [units,showrunners]=table.tBodies[0].rows;
 const forecast=row=>row.cells[6].querySelector('time');
 const color=node=>getComputedStyle(node).color;
 const orange=color(units.cells[3].querySelector('.warning'));
 if(color(forecast(units))!==orange) failures.push('The initial forecast must match the left color.');
 table.querySelector('[data-account-sort="role"]').click();
 if(table.tBodies[0].rows[0]!==showrunners || forecast(units) || forecast(showrunners)?.textContent!=='18:00'){
  failures.push('The forecast must move to the showrunners row.');
 }else if(color(forecast(showrunners))!==orange){
  failures.push('The forecast must keep the left color after the sort.');
 }
}catch(error){failures.push(String(error));}
fetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>'''
        page = rendered.replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_each_sort_keeps_the_next_cell_with_its_role_row(self) -> None:
        reading = sort_reading()
        rows = tuple(replace(row, roles=("showrunners", "units"), selected_roles=("units", "showrunners"),
                             credits=123, use_credits=True)
                     if row.label == "claude1" else replace(row, selected_roles=()) for row in reading.rows)
        reading = replace(reading, rows=rows,
                          first_next_moves=first_moves(claude_move("units", "claude2"),
                                                      claude_move("showrunners", "claude3")))
        with patch.object(accounts, "read_status", return_value=reading):
            rendered = accounts_page.AccountsRender(accounts_page.page(), .1, 200).with_recent_times((.1,)).decode()
        fresh = replace(reading, first_next_moves=first_moves(claude_move("units", "claude3")))
        with patch.object(accounts, "read_status", return_value=fresh):
            refreshed = accounts_page.AccountsRender(accounts_page.page(), .1, 200).with_recent_times((.1,)).decode()
        setup = '''<script>
localStorage.removeItem('accounts-sort');Date.now=()=>200000;
const realFetch=fetch;
window.fetch=async()=>({ok:true,text:async()=>FRESH_PAGE});
</script>'''.replace("FRESH_PAGE", json.dumps(refreshed).replace("</", "<\\/"))
        probe = '''<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const table=()=>document.querySelector('[data-sort-table=accounts] table');
 const rows=()=>[...table().tBodies[0].rows];
 const next=row=>row.querySelector('.next-cell');
 const target=row=>next(row).textContent.trim();
 const group=name=>table().querySelector('[data-move-account="claude1"][data-move-group="'+name+'"]').closest('tr');
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 try{
  const original=rows(), cells=new Map(original.map(row=>[row,next(row)]));
  const units=group('units'), showrunners=group('showrunners');
  check(target(units)==='claude2' && target(showrunners)==='claude3','the two roles have distinct next targets');
  const nextHeader=table().querySelector('[data-account-sort="next"]');
  const details=row=>[...row.cells].filter(cell=>cell.cellIndex<7 || cell.cellIndex>9).map(cell=>cell.innerHTML);
  const shown=details(units);
  const empty=Array(shown.length).fill('');
  check(JSON.stringify(details(showrunners))===JSON.stringify(empty),'the added row starts with no account data');
  const button=next(units).querySelector('[data-next-button]');
  button.click();
  const menu=document.querySelector('[data-move-dialog]');
  check(menu.open && nextHeader.getAttribute('aria-sort')==='none'
   && rows().every((row,index)=>row===original[index]),'the next button preserves the sort');
  menu.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
  nextHeader.click();
  check(nextHeader.tabIndex===0 && nextHeader.getAttribute('aria-sort')==='ascending'
   && rows()[0]===units && rows()[1]===showrunners,'the next header sorts targets ascending');
  nextHeader.click();
  check(nextHeader.getAttribute('aria-sort')==='descending' && rows()[0]===showrunners && rows()[1]===units,
   'the next header reverses the target order');
  check(JSON.stringify(details(showrunners))===JSON.stringify(shown) &&
   JSON.stringify(details(units))===JSON.stringify(empty),'the account data moves to the first row of the group');
  const markup=new Map(original.map(row=>[row,next(row)?.innerHTML]));
  for(const column of ['account','role','next','left','Fable left','used / hour','empty at','resets','reset count',
    'Fable resets','credits','enabled']){
   const header=table().querySelector('[data-account-sort="'+column+'"]');
   for(let direction=0;direction<2;direction++){
    header.click();
    check(rows().every(row=>next(row)===cells.get(row) && next(row)?.innerHTML===markup.get(row)),
     column+' keeps the next cells on their rows in direction '+direction);
   }
  }
  table().querySelector('[data-account-sort="role"]').click();
  check(Math.abs(rows().indexOf(units)-rows().indexOf(showrunners))>1 &&
   [units,showrunners].every(row=>JSON.stringify(details(row))===JSON.stringify(shown)),
   'separated groups each show the account details');
  const before=rows();
  document.dispatchEvent(new Event('visibilitychange'));await flush();await flush();
  check(rows()[0]!==before[0] && table().querySelector('[data-account-sort="role"]').getAttribute('aria-sort')==='ascending',
   'refresh replaces the rows and keeps the role sort');
  check(target(group('units'))==='claude3' && target(group('showrunners'))==='none',
   'refresh shows the new targets on their role rows');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        page = rendered.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_sort_reads_saved_choices_and_handles_unavailable_storage(self) -> None:
        with patch.object(accounts, "read_status", return_value=sort_reading()):
            content = accounts_page.AccountsRender(accounts_page.page(), .1, 200).with_recent_times((.1,)).decode()
        for saved, denied in (("left", False), ("resets", False), ("unknown", False), ("left", True)):
            with self.subTest(saved=saved, denied=denied):
                setup = '''<script>
Date.now=()=>200000;const realFetch=fetch;
localStorage.setItem('roles-sort',JSON.stringify({column:'next',reverse:true}));
localStorage.setItem('accounts-sort',JSON.stringify({column:SAVED_COLUMN,reverse:false}));
if(DENIED) Object.defineProperty(window,'localStorage',{get:()=>{throw new Error('Storage denied');}});
</script>'''.replace("SAVED_COLUMN", json.dumps(saved)).replace("DENIED", str(denied).lower())
                probe = '''<script>
const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
try{
 const selected=document.querySelector('th[aria-sort="ascending"]');
 const key=EXPECTED_COLUMN;
 check(document.querySelector('[data-role-sort="role"]').getAttribute('aria-sort')==='ascending',
  'the default role sort replaces a saved next sort');
 check(selected?.dataset.accountSort===key,'the stored choice or default renders');
 if(key==='resets') check(selected.textContent.includes('weekly reset'),'the saved reset sort still uses the date');
 document.querySelector('[data-role-sort="busy"]').click();
 check(document.querySelector('[data-role-sort="busy"]').getAttribute('aria-sort')==='descending',
  'sorting works when the storage write fails');
}catch(error){failures.push(String(error));}
realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>'''.replace("EXPECTED_COLUMN", json.dumps(saved if saved in ("left", "resets") and not denied else "account"))
                page = content.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>")
                self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def test_producer_rows_follow_existing_roles_and_show_details_once(self) -> None:
        rows = tuple(replace(status_row(label), tool=tool, roles=("producers", role), selected_roles=(role,),
            role_counts=(accounts.RoleSessionCounts(1, 2, 0, 0), accounts.RoleSessionCounts(4, 0, 0, 0)))
            for label, tool, role in (("claude1", "claude", "showrunners"), ("codex1", "codex", "workers")))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT)
        table = accounts.status_board(reading)
        def text(spans: list[accounts.BoardSpan]) -> str:
            return "".join(span["text"] for span in spans)
        self.assertEqual([(text(line["cells"]["label"]), text(line["cells"]["roles"]), text(line["cells"]["busy"]))
                          for line in table["rows"]],
                         [("claude1", "showrunners ✓", "4"), ("", "producers", "1"),
                          ("codex1", "workers ✓", "4"), ("", "producers", "1"), ("total", "", "10")])
        for index in (1, 3):
            for key in ("dot", "label", "left", "resets", "credits", "enabled"):
                self.assertEqual(table["rows"][index]["cells"][key], [])
        markup = accounts_page.board(reading)
        self.assertEqual(markup.count('data-color-key="account.claude1"'), 1)
        self.assertEqual(markup.count("data-account-name"), 4)
        self.assertEqual(markup.count(">producers</span>"), 3)

    def test_account_details_follow_supplied_row_order(self) -> None:
        reading = accounts.StatusReading((replace(status_row("claude1"), roles=("units", "producers")),
                                          status_row("claude2")), (), (), timezone.utc, AT)
        with patch.object(accounts, "account_details_in_row_order", side_effect=list):
            first, producer, other, _total = accounts.status_board(reading)["rows"]
        ordered = accounts.account_details_in_row_order([producer, first, other, first])
        self.assertEqual([line["cells"]["label"] for line in ordered],
                         [producer["cells"]["label"], [], other["cells"]["label"], first["cells"]["label"]])
        self.assertTrue(all(ordered[0]["cells"][key] for key in ("dot", "label", "left", "resets", "credits", "enabled")))
        self.assertTrue(first["cells"]["label"])
        self.assertEqual(accounts.account_details_in_row_order([producer])[0], producer)

    def test_lone_producer_row_has_full_details_and_fixture_swatch(self) -> None:
        config = Path(os.environ["CONF_DIR"]) / "statusline.conf"
        _ = config.write_text(config.read_text() + "role.producer=#123abc\n")
        reading = accounts.StatusReading((replace(status_row("claude1"), roles=("producers",), use_credits=True),),
                                         (), (), timezone.utc, AT)
        cells = accounts.status_board(reading)["rows"][0]["cells"]
        self.assertTrue(all(cells[key] for key in ("dot", "label", "left", "resets", "credits", "enabled")))
        self.assertEqual(cells["roles"][0].get("color_key"), "role.producer")
        markup = accounts_page.board(reading)
        self.assertIn('data-color-key="role.producer" data-color-name="producers" data-saved-color="#123abc"', markup)
        self.assertIn('style="background:#123abc"', markup)
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess((), 0, "", "")) as run:
            self.assertEqual(accounts_page.save_color("role.producer", "#123abc"), accounts_page.Saved())
            self.assertEqual(cast(tuple[str, ...], run.call_args.args[0])[2:5], ("statusline", "role.producer", "#123abc"))

    def test_account_labels_use_terminal_colors_and_hex_without_css_injection(self) -> None:
        reading = accounts.StatusReading((status_row("claude1"),), (), (), timezone.utc, AT)
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "statusline.conf"
            _ = write_config_fixture(config.parent / "accounts.conf", ACCOUNT_SETTINGS)
            _ = write_config_fixture(config.parent / "review_links.conf", f"{accounts_page.FABLE_DIM_LEFT_KEY}=0\n")
            for value, expected in (("brown", "#af875f"), ("magenta", "#800080"),
                                    ("#A0522D", "#A0522D"), ("#af875f", "#af875f"), ("", ""),
                                    ('red;position:fixed', ""), ('\"><script>alert(1)</script>', "")):
                with self.subTest(value=value), patch.dict(os.environ, {"CONF_DIR": temporary}):
                    _ = config.write_text(f"account.claude1={value}\n" if value else "# no account key\n")
                    markup = accounts_page.board(reading)
                    style = f' style="color:{expected}" data-color-text="account.claude1"' if expected else ""
                    self.assertIn(f' class="default bold"{style}>claude1</span>', markup)
                    self.assertNotIn("position:fixed", markup)
                    self.assertNotIn("<script>", markup)
                    self.assertEqual('aria-label="Change claude1 color"' in markup, bool(expected))
                    if value == "#af875f":
                        self.assertEqual(conf.read("statusline").values()["account.claude1"], value)
                        self.assertEqual(account_colors.account_color(value), account_colors.AccountColor("\x1b[38;2;175;135;95m", value))
                        shell = subprocess.run(["bash", "-c", 'source "$1"; conf_value statusline account.claude1',
                            "hex-reader", str(Path(__file__).resolve().parents[1] / "lib/conf.sh")],
                            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                        self.assertEqual((shell.returncode, shell.stdout), (0, value + "\n"), shell.stderr)
                        from scripts.statusline.test_statusline import status_lines
                        self.assertEqual(status_lines({}, colors=config)[1].split(" | ")[0],
                                         "\x1b[38;2;175;135;95mclaude1\x1b[0m")

    def test_color_save_validates_the_request_and_uses_this_checkouts_tune(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"CONF_DIR": temporary}):
            _ = (Path(temporary) / "statusline.conf").write_text(
                "account.claude1=brown\nrole.units=teal\nrole.worker=white\nlevel.ok=green\nmodel.claude-opus-5-5=#e08a5c\n")
            for key, value in (("account.unknown", "#af875f"), ("claude1", "#af875f"), ("role.units", "#af875f"),
                               ("role.showrunner", "#af875f"), ("level.ok", "#af875f"), ("account.claude1", "brown"),
                               ("account.claude1", "#AF875F"), ("account.claude1", "#fff"), ("account.claude1", "#af875f\n"),
                               ("model.sol", "#af875f"), ("model.unknown", "#af875f")):
                with self.subTest(key=key, value=value), patch.object(subprocess, "run") as run:
                    self.assertIsInstance(accounts_page.save_color(key, value), accounts_page.Refused)
                    run.assert_not_called()
            for status, errors, expected in ((0, "", accounts_page.Saved()),
                    (2, "first line\ntune:   cannot publish\n", accounts_page.SaveFailed("tune: cannot publish")),
                    (1, "", accounts_page.SaveFailed("Tune exited 1."))):
                with self.subTest(status=status), patch.object(subprocess, "run",
                        return_value=subprocess.CompletedProcess((), status, "", errors)) as run:
                    self.assertEqual(accounts_page.save_color("account.claude1", "#af875f"), expected)
                    root = Path(accounts_page.__file__).resolve().parents[1]
                    run.assert_called_once_with((str(root / "lib/py"), str(root / "lib/tune.py"),
                        "statusline", "account.claude1", "#af875f", "--why",
                        "The user chose this color with the Accounts page color chooser.", "--user-words",
                        "account.claude1 set to #af875f with Save on the console Accounts page",
                        "--changed-by", tune.ON_THE_CONSOLE),
                        capture_output=True, text=True, check=False)
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess((), 0, "", "")) as run:
                self.assertEqual(accounts_page.save_color("role.worker", "#123456"), accounts_page.Saved())
                self.assertEqual(cast(tuple[str, ...], run.call_args.args[0])[2:5], ("statusline", "role.worker", "#123456"))
            for key in ("model.claude-opus-5-5", "model.gpt-6.2-sol"):
                with (self.subTest(model_key=key),
                      patch.object(subprocess, "run", return_value=subprocess.CompletedProcess((), 0, "", "")) as run):
                    self.assertEqual(accounts_page.save_color(key, "#123456"), accounts_page.Saved())
                    self.assertEqual(cast(tuple[str, ...], run.call_args.args[0])[2:5], ("statusline", key, "#123456"))
            with patch.object(subprocess, "run", side_effect=OSError("runner unavailable")):
                self.assertEqual(accounts_page.save_color("account.claude1", "#af875f"),
                                 accounts_page.SaveFailed("runner unavailable"))

    def test_credit_use_save_sends_one_account_change_to_tune(self) -> None:
        with (patch.object(accounts, "codex_status_labels", return_value=frozenset(("codex1", "codex2"))),
              patch.object(accounts, "claude_status_labels", return_value=frozenset(("claude1", "claude2"))),
              patch.object(subprocess, "run", return_value=subprocess.CompletedProcess((), 0, "", "")) as run):
            for label, on in (("codex1", "on"), ("codex2", "off"), ("claude1", "off"), ("claude2", "on")):
                with self.subTest(label=label, state=on):
                    self.assertEqual(accounts_page.save_credit_use(label, on), accounts_page.Saved())
                    run.assert_called_once_with((*console_tune.CREDIT_USE, label, on,
                        "--why", "The user switched credit use on the console Accounts page.",
                        "--user-words", f"{label} credit use {on} with the switch on the console Accounts page",
                        "--changed-by", tune.ON_THE_CONSOLE),
                        capture_output=True, text=True, check=False)
                    run.reset_mock()

    def test_credit_use_stage_holds_the_journal_lock_from_read_to_write(self) -> None:
        stem, key = "accounts", "codex_credit_accounts"
        config = Path(os.environ["CONF_DIR"]) / "accounts.conf"
        _ = config.write_text(f"{key}=codex2\n")
        journal = live_settings.journal_path()
        editable_line = conf.editable_line
        calls: list[str] = []

        def check_lock(action: str) -> None:
            with journal.with_suffix(".lock").open("a") as probe:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            calls.append(action)

        def read_locked(file: str | Path, field: str) -> tuple[int, str]:
            check_lock("read")
            return editable_line(file, field)

        def write_locked(path: Path, value: str) -> None:
            self.assertEqual(path, config)
            check_lock("write")
            atomic_file.write_text_atomic(path, value)

        def describe(old: str, new: str) -> str:
            return f"Change {old} to {new}."

        with (patch.object(main_publish, "checkout_of", return_value=config.parent),
              patch.object(waiting_rows.LockedJournal, "restore", autospec=True),
              patch.object(conf, "editable_line", side_effect=read_locked),
              patch.object(live_settings, "write_text_atomic", side_effect=write_locked),
              patch.object(subprocess, "run", side_effect=AssertionError("Unexpected subprocess."))):
            with self.assertRaisesRegex(conf.Unusable, "Use a codexN label"):
                _ = live_settings.stage_credit_use("~/.codex4", True, describe=describe)
            _ = live_settings.stage_save(live_settings.WaitingChange(stem, key, "codex3 codex2", "Session change."))
            for order, label, enabled, expected in ((2, "codex1", True, "codex1 codex2 codex3"),
                    (3, "codex2", False, "codex1 codex3"), (4, "codex3", False, "codex1"), (5, "codex1", False, "none")):
                with self.subTest(label=label, enabled=enabled):
                    self.assertEqual(live_settings.stage_credit_use(label, enabled, describe=describe),
                                     live_settings.StagedCreditUse(expected, order))
                    self.assertEqual(config.read_text(), f"{key}={expected}\n")
            before = journal.read_bytes()
            self.assertEqual(live_settings.stage_credit_use("codex1", False, describe=describe),
                             live_settings.UnchangedSave())
            self.assertEqual(journal.read_bytes(), before)
        self.assertEqual(calls, ["read", "write"] * 5 + ["read"])

    def test_claude_credit_switch_saves_all_and_explicit_lists(self) -> None:
        config = conf.path("accounts")
        journal = live_settings.journal_path()
        arguments = ["--why", "Fixture reason.", "--user-words", "Fixture approval."]
        with (patch.object(main_publish, "checkout_of", return_value=config.parent),
              patch.object(waiting_rows.LockedJournal, "restore", autospec=True),
              patch.object(accounts, "claude_status_labels", return_value=frozenset(("claude1", "claude2"))),
              patch.object(role_map, "ssh_role_map", side_effect=AssertionError("unexpected inventory read")) as peer,
              patch.object(platform, "system", return_value="Linux"),
              patch.object(live_settings, "start_readers", return_value=[]),
              patch.object(live_settings, "write_mac", return_value="Mac saved.") as mac,
              patch.object(live_settings, "publish", return_value=[]) as publish,
              patch.object(subprocess, "run", side_effect=AssertionError("Unexpected subprocess.")),
              redirect_stdout(StringIO())):
            for label in ("claude1", "claude2", "claude3"):
                self.assertEqual(agent_accounts.claude_credits_setting(label), agent_accounts.CreditsOn())
            self.assertEqual(console_tune.main(["claude1", "on", *arguments]), 0)
            self.assertFalse(journal.exists())
            for order, label, state, expected in ((1, "claude1", "off", "claude2"),
                    (2, "claude2", "off", "none"), (3, "claude1", "on", "claude1")):
                with self.subTest(label=label, state=state):
                    self.assertEqual(console_tune.main([label, state, *arguments]), 0)
                    self.assertEqual(conf.read("accounts").text("claude_credit_accounts"), expected)
                    self.assertEqual(agent_accounts.claude_credits_setting(label),
                                     agent_accounts.CreditsOn() if state == "on" else agent_accounts.CreditsOff())
                    mac.assert_called_with("accounts", "claude_credit_accounts", expected, order=order)
            peer.assert_not_called()
            self.assertEqual(mac.call_count, 3)
            publish.assert_not_called()
        self.assertEqual(conf.read("accounts").text("codex_credit_accounts"), "codex2")

    def test_claude_credit_saves_refuse_mixed_and_invalid_values(self) -> None:
        config = conf.path("accounts")
        key = agent_accounts.CLAUDE_CREDIT_USE_KEY
        invalid = ("all claude2", "none claude2", "all none", "codex2", "claude02", "")
        with (patch.object(main_publish, "checkout_of", return_value=config.parent),
              patch.object(waiting_rows.LockedJournal, "restore", autospec=True),
              patch.object(accounts, "claude_status_labels") as labels):
            for value in invalid:
                with self.subTest(value=value):
                    _ = write_config_fixture(config, f"{key}=all\n")
                    before = config.read_bytes()
                    with self.assertRaisesRegex(conf.Unusable, "Use all, none"):
                        _ = live_settings.stage_save(live_settings.WaitingChange("accounts", key, value, "Fixture."))
                    self.assertEqual(config.read_bytes(), before)
                    self.assertFalse(live_settings.journal_path().exists())
            _ = write_config_fixture(config, f"{key}=all claude2\n")
            before = config.read_bytes()
            for enabled in (False, True):
                with self.assertRaisesRegex(conf.Unusable, "Use all, none"):
                    _ = live_settings.stage_credit_use("claude2", enabled, describe=lambda old, new: f"{old} to {new}")
            self.assertEqual(config.read_bytes(), before)
            self.assertFalse(live_settings.journal_path().exists())
        labels.assert_not_called()

    def test_claude_credit_switch_forwards_the_action_from_the_mac(self) -> None:
        args = ["claude1", "off", "--why", "Fixture reason.", "--user-words", "Fixture approval."]
        with (patch.object(platform, "system", return_value="Darwin"),
              patch.object(ssh_command, "forward", return_value=0) as forward,
              patch.object(tune, "change", side_effect=AssertionError("The Mac must forward the Save.")),
              patch.dict(os.environ, {"ZONE_SSH": "fixture-ssh", "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": ""})):
            self.assertEqual(console_tune.main(args), 0)
            self.assertEqual(console_tune.main([*args, "--changed-by", tune.ON_THE_CONSOLE]), 0)
        self.assertEqual(forward.call_args_list, [
            call("review_links/console_tune.py", [*args, "--changed-by", changer], label="tune", ssh_program="fixture-ssh")
            for changer in (tune.AT_A_TERMINAL, tune.ON_THE_CONSOLE)])

    def test_tune_leaves_the_staged_credit_list_to_main_and_skips_an_unchanged_list(self) -> None:
        args = tune.RequestedValueChange(file="accounts", key="codex_credit_accounts", value="on",
                                         credit_use_for="codex1", why="Fixture reason.", user_words="Fixture approval.")
        with (patch.object(main_publish, "checkout_of", return_value=self.review_root.parent),
              patch.object(live_settings, "stage_credit_use",
                  side_effect=(live_settings.StagedCreditUse("codex1 codex2", 3), live_settings.UnchangedSave())) as stage,
              patch.object(live_settings, "start_readers", return_value=[]),
              patch.object(live_settings, "write_mac", return_value="Mac saved.") as mac,
              patch.object(live_settings, "publish", return_value=[]) as publish,
              patch.object(subprocess, "run", side_effect=AssertionError("Unexpected subprocess."))):
            self.assertEqual(tune.change(args), 0)
            self.assertEqual(tune.change(args), 0)
        self.assertEqual([call.args for call in stage.call_args_list], [("codex1", True)] * 2)
        mac.assert_called_once_with("accounts", "codex_credit_accounts", "codex1 codex2", order=3)
        publish.assert_not_called()

    def test_credit_use_save_refuses_unnamed_and_other_invalid_accounts(self) -> None:
        with (patch.object(accounts, "codex_status_labels", return_value=frozenset(("codex2", "~/.codex4"))),
              patch.object(accounts, "claude_status_labels", return_value=frozenset(("claude2",))),
              patch.object(subprocess, "run") as run):
            for label, on in (("~/.codex4", "on"), ("codex99", "on"), ("claude1", "on"), ("codex2", "yes"),
                              ("codex 2", "on"), ("codex2 codex1", "on")):
                with self.subTest(label=label, state=on):
                    self.assertIsInstance(accounts_page.save_credit_use(label, on), accounts_page.Refused)
            run.assert_not_called()

    def test_credit_use_save_reports_on_when_tune_fails_after_the_live_write(self) -> None:
        held = hold_credit_accounts(self, ())

        def fail_after_change(*_args: object, **_options: object) -> subprocess.CompletedProcess[str]:
            held.add("codex2")
            return subprocess.CompletedProcess((), 2, "", "detail\ntune: fixture failure\n")

        with (patch.object(accounts, "codex_status_labels", return_value=frozenset(("codex2",))),
              patch.object(subprocess, "run", side_effect=fail_after_change)):
            self.assertEqual(accounts_page.save_credit_use("codex2", "on"),
                             accounts_page.CreditUseSaveFailed("tune: fixture failure", agent_accounts.CreditsOn()))

    def test_claude_credit_save_reports_the_live_list_after_tune_fails(self) -> None:
        config = conf.path("accounts")

        def fail_after_change(*_args: object, **_options: object) -> subprocess.CompletedProcess[str]:
            _ = write_config_fixture(config, "claude_credit_accounts=claude2\n")
            return subprocess.CompletedProcess((), 2, "", "tune: fixture failure\n")

        with (patch.object(accounts, "claude_status_labels", return_value=frozenset(("claude1", "claude2"))),
              patch.object(subprocess, "run", side_effect=fail_after_change)):
            self.assertEqual(accounts_page.save_credit_use("claude1", "off"),
                             accounts_page.CreditUseSaveFailed("tune: fixture failure", agent_accounts.CreditsOff()))

    def test_color_save_refuses_a_catalog_model_with_a_known_host_suffix(self) -> None:
        config = Path(os.environ["CONF_DIR"])
        key = "model.gpt-6.2-sol.natedev"
        models = config / "models.conf"
        _ = models.write_text("[codex.agents]\ngpt-6.2-sol.natedev=high\n")
        with (patch.dict(os.environ, {"CONF_DIR": str(models.parent)}),
              patch.object(subprocess, "run") as run):
            self.assertEqual(accounts_page.save_color(key, "#123456"),
                             accounts_page.Refused(".natedev is a host override, not a model color."))
            run.assert_not_called()

    def test_board_marks_selected_claude_group_lines_and_lists_the_claude_targets(self) -> None:
        self.write_login_notes("claude1", "claude2", "codex1")
        _ = note_file.note_path("claude4").write_text("---\nlogin: null\n---\n", encoding="utf-8")
        rows = (replace(status_row("claude1"), selected_roles=("units",)),
                replace(status_row("claude2"), weekly_left_percent=12.4, fable_left_percent=8.4, resets_at=AT),
                replace(status_row("codex1"), tool="codex", selected_roles=("units",)),
                replace(status_row("codex3"), tool="codex", roles=()),
                replace(status_row("~/.codex"), tool="codex", folder="~/.codex", roles=()),
                replace(status_row("claude4"), roles=()))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT)
        with patch.object(accounts, "has_move_target", wraps=accounts.has_move_target) as check_note:
            markup = accounts_page.board(reading)
        check_note.assert_not_called()
        self.assertIn('data-move-account="claude1" data-move-group="units"', markup)
        self.assertEqual(markup.count("data-move-group="), 1)
        # A reset at the reading time has passed, so claude2 offers no reset.
        targets = json.dumps([["claude1", "60.0%", "#af875f", "success", "—", "default",
                               "2026-11-16T15:00:00+00:00", "Mon 11-16 15:00 UTC"],
                              ["claude2", "12.4%", "#b294bb", "warning", "8.4%", "warning", "", ""],
                              ["claude4", "60.0%", "", "success", "—", "default",
                               "2026-11-16T15:00:00+00:00", "Mon 11-16 15:00 UTC"]])
        self.assertIn('data-move-percent="0"', markup)
        self.assertIn(f'data-move-targets="{html.escape(targets, quote=True)}"', markup)
        self.assertIn('data-workers-targets="[]"', markup)
        workers = replace(rows[2], roles=("workers",), selected_roles=("workers",))
        with_picker = replace(reading, rows=(*rows[:2], workers, *rows[3:]),
                              first_next_moves=accounts.FirstNextMoveEntries())
        workers_markup = accounts_page.board(with_picker)
        self.assertNotIn('data-workers-targets="[]"', workers_markup)
        for picker, board in ((False, markup), (True, workers_markup)):
            with self.subTest(workers_picker=picker):
                self.assertIn('data-scheduled-targets="[]"', board)
        settings = Path(os.environ["CONF_DIR"]) / "accounts.conf"
        _ = settings.write_text(settings.read_text().replace("move.next_percent=0", "move.next_percent=2.5"),
                                encoding="utf-8")
        self.assertIn('data-move-percent="2.5"', accounts_page.board(reading))

    def test_table_and_dialog_round_a_weekly_reset_to_the_same_minute(self) -> None:
        self.write_login_notes("claude1", "claude2")
        reset = AT + timedelta(days=1, microseconds=-400_000)
        rows = (replace(status_row("claude1"), selected_roles=("units",)),
                replace(status_row("claude2"), resets_at=reset))
        markup = accounts_page.board(accounts.StatusReading(rows, (), (), timezone.utc, AT))
        # The table and the move dialog show one time for the reset, a day after the reading.
        self.assertIn('<span class="default">Mon 15:00</span>', markup)
        self.assertIn("Mon 11-16 15:00 UTC", markup)
        self.assertNotIn("Mon 14:59", markup)
        self.assertNotIn("11-16 14:59", markup)

    def test_workers_line_shows_the_selected_claude_target_in_the_next_cell(self) -> None:
        rows = (
            replace(status_row("claude1"), selected_roles=("units",)),
            status_row("claude2"),
            replace(status_row("codex1"), tool="codex", roles=("workers",), selected_roles=("workers",)),
            replace(status_row("codex2"), tool="codex"),
        )
        worker_move = next_moves.WorkersMove("workers-fixture", 1,
            next_moves.WorkersToClaude(next_moves.ClaudeWorkersTarget("claude2")), AT)
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT,
            first_next_moves=first_moves(worker_move))
        markup = accounts_page.board(reading)
        self.assertEqual(markup.count('aria-label="Choose the next account for workers"'), 1)
        self.assertIn('data-next-target="claude2" data-move-account="codex1" data-move-group="workers"', markup)
        self.assertIn('data-next-target="" data-move-account="claude1" data-move-group="units"', markup)

        consumed = accounts_page.board(replace(reading, first_next_moves=accounts.FirstNextMoveEntries()))
        self.assertIn('data-next-target="" data-move-account="codex1" data-move-group="workers"', consumed)
        self.assertNotIn('data-next-target="claude2" data-move-account="codex1" data-move-group="workers"', consumed)

    def test_selected_claude_producers_have_an_editable_next_cell(self) -> None:
        rows = (replace(status_row("claude1"), roles=("producers",), selected_roles=("producers",)),
                status_row("claude2"),
                replace(status_row("codex1"), tool="codex", roles=("producers",)))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT,
            first_next_moves=first_moves(claude_move("producers", "claude2")))
        markup = accounts_page.board(reading)
        self.assertIn('data-move-account="claude1" data-move-group="producers"', markup)
        self.assertIn('data-next-target="claude2" data-move-account="claude1" data-move-group="producers"', markup)
        self.assertEqual(markup.count("data-move-group="), 1)

    def test_inherited_claude_producers_have_an_editable_next_cell(self) -> None:
        row = replace(status_row("claude1"), roles=("showrunners", "producers"),
                      selected_roles=("showrunners", "producers"), inherited_roles=("producers",))
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT,
                                         first_next_moves=accounts.FirstNextMoveEntries())
        markup = accounts_page.board(reading)
        self.assertIn('data-move-account="claude1" data-move-group="producers"', markup)
        self.assertIn('> (inherited)</span>', markup)
        self.assertIn('data-next-target="" data-move-account="claude1" data-move-group="producers"', markup)

    def test_next_cells_show_first_targets_empty_groups_unselected_roles_and_unavailable_reads(self) -> None:
        rows = (replace(status_row("claude1"), roles=("units", "showrunners"), selected_roles=("units", "showrunners")),
                status_row("claude2"), replace(status_row("claude3"), roles=("spare",)),
                replace(status_row("codex1"), tool="codex", roles=("workers",), selected_roles=("workers",)),
                replace(status_row("codex2"), tool="codex", roles=("spare",)))
        worker_move = next_moves.WorkersMove("workers-fixture", 1, next_moves.CodexWorkersTarget("codex2"), AT)
        for first in (first_moves(claude_move("units", "claude2"), worker_move),
                      accounts.FirstNextMoveEntries(), accounts.NextMovesUnavailable("fixture damaged log")):
            with self.subTest(first=first):
                markup = accounts_page.board(accounts.StatusReading(rows, (), (), timezone.utc, AT, first_next_moves=first))
                account_table, roles_table = markup.split('aria-label="Roles"', 1)
                self.assertNotIn("next-cell", roles_table)
                cells = cast(list[str], re.findall(r'<td class="left next-cell">(.*?)</td>', account_table, re.S))
                self.assertEqual(len(cells), 6)
                units, showrunners, unselected, spare, workers, codex_spare = cells
                spare_auto = isinstance(first, accounts.FirstNextMoveEntries) and "workers" not in first.entries
                for cell in (unselected, spare, *(() if spare_auto else (codex_spare,))):
                    self.assertIn('title="Not the selected account for a role"', cell)
                    self.assertIn('lucide-minus', cell)
                for cell, group in ((units, "units"), (showrunners, "showrunners")):
                    self.assertIn(f'aria-label="Choose the next account for {group}"', cell)
                    self.assertIn('aria-haspopup="dialog" aria-expanded="false"', cell)
                    self.assertIn('lucide-chevron-down', cell)
                self.assertIn('aria-label="Choose the next account for workers"', workers)
                if isinstance(first, accounts.NextMovesUnavailable):
                    for cell in (showrunners, units, workers):
                        self.assertIn('>unavailable</span>', cell)
                        self.assertIn('fixture damaged log', cell)
                else:
                    self.assertIn('>none</span>', showrunners)
                    if first.entries:
                        self.assertIn('data-color-text="account.claude2">claude2</span>', units)
                        self.assertIn('style="color:#123456" data-color-text="account.codex2">codex2</span>', workers)
                    else:
                        self.assertIn('>none</span>', units)
                        for cell in (workers, codex_spare):
                            self.assertIn('>auto</span>', cell)
                            self.assertIn('hidden>codex1 and codex2 alternate when available.', cell)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser contrast")
    def test_muted_next_cells_meet_the_contrast_floors_in_both_themes(self) -> None:
        rows = (replace(status_row("claude1"), selected_roles=("units",)), status_row("claude2"),
                replace(status_row("codex1"), tool="codex", roles=("workers",), selected_roles=("workers",)),
                replace(status_row("codex2"), tool="codex", roles=("spare",), role_counts=(accounts.NoRoleCount(),)))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT, first_next_moves=accounts.FirstNextMoveEntries())
        boards = accounts_page.board(reading) + accounts_page.board(replace(
            reading, first_next_moves=accounts.NextMovesUnavailable("fixture unavailable")))
        probe = '''<script>
(async()=>{
 const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
 const luminance=color=>{
  const channels=color.match(/[0-9.]+/g).slice(0,3).map(value=>Number(value)/255);
  const linear=channels.map(value=>value<=0.04045 ? value/12.92 : ((value+0.055)/1.055)**2.4);
  return linear.reduce((sum,value,index)=>sum+value*[0.2126,0.7152,0.0722][index],0);
 };
 const contrast=(first,second)=>{
  const high=Math.max(first,second),low=Math.min(first,second);
  return (high+0.05)/(low+0.05);
 };
 try{
  const cells=[...document.querySelectorAll('.next-muted')];
  check(cells.some(cell=>cell.textContent==='none') && cells.some(cell=>cell.textContent==='auto') &&
   cells.some(cell=>cell.textContent==='unavailable') && cells.some(cell=>cell.querySelector('svg')),
   'the contrast rows include every muted cell');
  for(const theme of ['light','dark']){
   document.documentElement.dataset.theme=theme;
   const colors=new Set(cells.map(cell=>getComputedStyle(cell).color));
   check(colors.size===1,theme+': every muted cell uses one gray');
   for(const background of ['card','hover']){
    for(const card of document.querySelectorAll('.card')) card.style.background='var(--'+background+')';
    for(const cell of cells){
     const fill=luminance(getComputedStyle(cell.closest('.card')).backgroundColor);
     const icon=cell.querySelector('svg');
     const ink=luminance(getComputedStyle(icon || cell).color);
     check(contrast(ink,fill)>=(icon ? 3 : 4.5),theme+' '+background+': '+(icon ? 'minus' : cell.textContent));
     if(icon) check(getComputedStyle(icon).stroke===getComputedStyle(cell).color,theme+': the minus uses the muted gray');
    }
   }
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        page = ('<!doctype html><html><head>' + accounts_page.STYLE + '</head><body>' + boards + probe + '</body></html>').encode()
        self.assertEqual(firefox_probe_results(page), [[]])

    def test_clear_removes_only_the_first_group_entry_and_refuses_an_empty_group(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (scratch_account_home(home, {}, clear=True), patch.object(role_map, "is_role_map_host", return_value=True)):
            for group in ("units", "showrunners", "producers"):
                with self.subTest(group=group):
                    _ = next_moves.add_next_move(group, 1, "claude2")
                    later = next_moves.add_next_move(group, 2, "claude3")
                    other = next_moves.add_next_move("workers", 3, "codex2")
                    self.assertEqual(accounts_page.clear_next_move(group), accounts_page.Saved())
                    self.assertEqual(next_moves.read_next_moves(), (later, other))
                    self.assertEqual(accounts_page.clear_next_move(group), accounts_page.Saved())
                    before = next_moves.next_moves_file().read_bytes()
                    self.assertEqual(accounts_page.clear_next_move(group), accounts_page.Refused("The group has no next move."))
                    self.assertEqual(next_moves.next_moves_file().read_bytes(), before)
                    self.assertEqual(accounts_page.clear_next_move("workers"), accounts_page.Saved())
                    self.assertEqual(next_moves.read_next_moves(), ())
            with patch.object(next_moves, "read_next_moves", side_effect=next_moves.NextMoveError("fixture damaged log")):
                self.assertEqual(accounts_page.clear_next_move("units"), accounts_page.SaveFailed("fixture damaged log"))

    def test_next_move_save_checks_the_group_and_account_then_sets_the_submitted_threshold(self) -> None:
        with patch.object(next_moves, "set_first_next_move") as setter:
            with patch.object(accounts, "claude_account_dir", side_effect=accounts.AccountsError("accounts: claude9 has no note")):
                self.assertEqual(accounts_page.save_next_move_settings("units", "claude9", "2.5", "fable"),
                                 accounts_page.Refused("accounts: claude9 has no note"))
            setter.assert_not_called()
        with patch.object(accounts, "claude_account_dir", return_value=Path("/nonexistent/claude2")):
            with patch.object(next_moves, "set_first_next_move") as setter:
                self.assertEqual(accounts_page.save_next_move_settings("showrunners", "claude2", "2.5", "fable"),
                                 accounts_page.Saved())
                setter.assert_called_once_with("showrunners", 2.5, "claude2", measure=next_moves.QuotaMeasure.FABLE)
            with patch.object(next_moves, "set_first_next_move", side_effect=next_moves.NextMoveError("next: cannot set entry: busy")):
                self.assertEqual(accounts_page.save_next_move_settings("units", "claude2", "2.5", "fable"),
                                 accounts_page.SaveFailed("next: cannot set entry: busy"))

    def test_move_now_leaves_the_current_targets_next_move_in_the_log(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        output = home / "move.log"
        with (scratch_account_home(home, {}, clear=True),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(accounts, "claude_account_dir", return_value=home / ".claude2"),
              patch.object(stop_resume, "detach", return_value=output) as detach):
            _ = next_moves.add_next_move("units", 1, "claude2")
            _ = next_moves.add_next_move("units", 2, "claude3")
            before = next_moves.next_moves_file().read_bytes()
            with patch.object(accounts, "move_group") as move:
                self.assertEqual(accounts_page.move_group_now("units", "claude2"), accounts_page.Saved())
                move.assert_not_called()
            detach.assert_called_once_with(["console-group-move", "units", "claude2"], "move",
                                           program=Path(accounts.__file__), initiator=moves.MoveInitiator.CONSOLE)
            self.assertEqual(next_moves.next_moves_file().read_bytes(), before)

            destination = accounts.MoveTargetReady(accounts.NamedAccount("claude2", home / ".claude2"), ())
            members = accounts.GroupMoveMembers((), (), False, frozenset())
            with (patch.object(accounts, "check_move_target", return_value=destination),
                  patch.object(accounts, "group_transition", return_value=accounts.NoGroupTransition()),
                  patch.object(accounts, "group_move_members", return_value=members),
                  patch.object(accounts, "set_group_account") as select):
                self.assertEqual(accounts.main(["console-group-move", "--log", str(output),
                                                "--requester", "", "units", "claude2"]), 0)
            select.assert_called_once()
            wait = cast(moves.HandMoveWait, select.call_args.kwargs["hand_wait"])
            self.assertRegex(wait.batch_id, r"^[a-f0-9]{32}$")
            select.assert_called_once_with("units", "claude2", why="units moved by hand",
                                           keep_claim=ANY, reuse_current=True, move_id=wait.batch_id,
                                           prepare=ANY, hand_wait=wait)
            self.assertEqual((wait.group, wait.target, wait.initiator), ("units", "claude2", moves.MoveInitiator.CONSOLE))
            self.assertEqual(next_moves.next_moves_file().read_bytes(), before)

    def test_a_running_workers_move_blocks_no_group_move_and_a_units_move_blocks_each(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for running, expected in (("workers", accounts_page.Saved()), ("units", accounts_page.MoveInProgress())):
            with (self.subTest(running=running), scratch_account_home(home / running, {}, clear=True),
                  patch.object(accounts, "claude_account_dir", return_value=home / ".claude2"),
                  patch.object(accounts, "validate_workers_move_target"),
                  patch.object(stop_resume, "detach", return_value=home / "move.log") as detach):
                record = replace(move_progress_fixture(), group=running)
                moves.write_move_progress(moves.TrackedMove(record, moves.own_claim_owner(), AT))
                self.assertTrue(moves.read_move_progress()[0].active)
                for group, target in (("units", "claude2"), ("workers", "codex2")):
                    self.assertEqual(accounts_page.move_group_now(group, target), expected)
                self.assertEqual(detach.call_count, 2 if running == "workers" else 0)

    def test_two_detached_group_starts_refuse_the_second_before_selection(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        first_log, second_log = home / "first.log", home / "second.log"
        starts: list[list[str]] = []

        def detach(arguments: list[str], _task: str, *, program: Path, initiator: moves.MoveInitiator) -> Path:
            self.assertEqual(program, Path(accounts.__file__))
            self.assertIs(initiator, moves.MoveInitiator.CONSOLE)
            output = first_log if not starts else second_log
            starts.append([arguments[0], "--log", str(output), *arguments[1:]])
            return output

        write = accounts.write_role_map

        def start_second(change: role_map.RoleMapChange | role_map.WorkersClaudeRouteChange) -> None:
            assert isinstance(change, role_map.RoleMapChange)
            self.assertFalse(accounts.groups_file().exists())
            startup, = moves.read_move_progress()
            self.assertEqual((startup.batch_id, startup.selection_id, startup.target),
                             (change.move_id, change.move_id, "claude2"))
            row, = startup.members
            self.assertIs(row.kind, moves.MoveMemberKind.REQUEST)
            self.assertIsInstance(row.state, moves.MoveQueued)
            self.assertEqual(accounts.main(starts[1]), 1)
            self.assertFalse(accounts.groups_file().exists())
            write(change)

        destination = accounts.MoveTargetReady(accounts.NamedAccount("claude2", home / ".claude2"), ())
        members = accounts.GroupMoveMembers((), (), False, frozenset())
        with (scratch_account_home(home, {"XDG_STATE_HOME": str(home / "state")}, clear=True),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(accounts, "claude_account_dir", return_value=home / ".claude2"),
              patch.object(accounts, "check_move_target", return_value=destination) as check,
              patch.object(accounts, "group_move_members", return_value=members),
              patch.object(accounts, "write_role_map", side_effect=start_second) as selecting,
              patch.object(stop_resume, "detach", side_effect=detach)):
            self.assertEqual(accounts_page.move_group_now("units", "claude2"), accounts_page.Saved())
            self.assertEqual(accounts_page.move_group_now("units", "claude3"), accounts_page.Saved())
            self.assertEqual(len(starts), 2)
            self.assertEqual(accounts.main(starts[0]), 0)
            self.assertEqual(accounts.current_move_account("units"), "claude2")
            check.assert_called_once()
            selecting.assert_called_once()

            refused, = moves.read_move_progress()
            self.assertEqual(refused.target, "claude3")
            self.assertIs(refused.initiator, moves.MoveInitiator.CONSOLE)
            reason = "Another move is in progress. Try again when it ends."
            self.assertEqual(second_log.read_text(), reason + "\n")
            card = accounts_page.moves_dialog((refused,), timezone.utc)
            self.assertIn("Another move is in progress.", card)
            self.assertNotIn("Try again", card)

    def test_dialog_posts_save_clear_and_hand_move_through_the_accounts_route(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def account_home(label: str) -> Path:
            return home / f".{accounts.numbered_account_label(label, 'claude').label}"

        def no_studio_inputs() -> studio_cache.StudioInputs:
            raise AssertionError("The Accounts route must not read the Studio.")

        class AccountsPostServer(JoiningHTTPServer):
            studio_cache: studio_cache.StudioPageCache = studio_cache.StudioPageCache(lambda _query: b"", no_studio_inputs)
            root: Path = home
            bound_address: str = "127.0.0.1"
            forward: None = None
            mode: serve.ServerMode = serve.ServerMode.LIVE
            accounts_cache: serve.AccountsPageCache = serve.AccountsPageCache()
            review_cache: review_page.ReviewSnapshotCache = review_page.ReviewSnapshotCache(home, start_worker=False)

            def reset_accounts_cache(self) -> None:
                self.accounts_cache = serve.AccountsPageCache(render_page=self.accounts_cache.render_page)

            def request_tailscale_address(self) -> str:
                return self.bound_address

        with (scratch_account_home(home, {}, clear=True),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(accounts, "claude_account_dir", new=account_home),
              AccountsPostServer(("127.0.0.1", 0), serve.ReviewLinksHandler) as server):
            original = next_moves.add_next_move("units", 4.5, "claude4", next_moves.HalfPointHold(),
                                                fallback_targets=("claude2", "claude3"))
            assert isinstance(original, next_moves.ClaudeGroupMove)
            later = next_moves.add_next_move("units", 2, "claude3")
            other = next_moves.add_next_move("showrunners", 3, "claude2")
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            worker.start()

            def post(fields: dict[str, str], *, origin: str = "same") -> tuple[int, bytes]:
                headers = {"Content-Type": "application/x-www-form-urlencoded"}
                if origin:
                    headers["Origin"] = f"http://127.0.0.1:{server.server_port}" if origin == "same" else origin
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
                try:
                    connection.request("POST", accounts_page.PAGE_PATH, urlencode({"group": "units", **fields}), headers)
                    response = connection.getresponse()
                    return response.status, response.read()
                finally:
                    connection.close()

            try:
                settings = {"to": "claude4", "percent": "4.5", "measure": "fable"}
                self.assertEqual(post(settings)[0], 200)
                first, second, third = next_moves.read_next_moves()
                assert isinstance(first, next_moves.ClaudeGroupMove)
                self.assertNotEqual(first.id, original.id)
                self.assertEqual(first, replace(original, id=first.id, measure=next_moves.QuotaMeasure.FABLE))
                self.assertEqual((second, third), (later, other))
                with redirect_stderr(io.StringIO()) as errors:
                    for invalid, reason in (
                        ({"percent": "nan"}, "next: percent must be from 0 to 100"),
                        ({"measure": "weekly"}, "next: measure must be all-models or fable"),
                    ):
                        status, body = post({**settings, **invalid})
                        self.assertEqual((status, json.loads(body)), (400, {"reason": reason}))
                        self.assertEqual(errors.getvalue().count(reason), 1)
                self.assertEqual(post({**settings, "percent": "0"})[0], 200)
                zero, second, third = next_moves.read_next_moves()
                self.assertEqual(zero, replace(first, id=zero.id, at_percent=0))
                self.assertEqual((second, third), (later, other))
                reset = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
                self.assertEqual(post({"to": "claude3", "reset": reset.isoformat()})[0], 200)
                first = next_moves.read_next_moves()[0]
                assert isinstance(first, next_moves.ClaudeGroupMove)
                self.assertEqual((first.to, first.at_percent, first.at_reset, first.hold_mode, first.fallback_targets),
                                 ("claude3", 0, next_moves.TargetReset(reset), next_moves.FixedHold(0), ()))
                status, body = post({"to": "claude3", "reset": (reset - timedelta(days=2)).isoformat()})
                self.assertEqual((status, json.loads(body)), (400, {"reason": "The reset time has passed. Reload the page."}))
                self.assertEqual(post({**settings, "reset": reset.isoformat()})[0], 400)
                self.assertEqual(post({**settings, "move_now": "claude4"})[0], 400)
                self.assertEqual(post({"to": "claude4"})[0], 400)
                before = next_moves.next_moves_file().read_bytes()
                action = {"move_now": "claude4"}
                with patch.object(stop_resume, "detach", return_value=home / "move.log") as detach:
                    self.assertEqual(post(action, origin="")[0], 403)
                    self.assertEqual(post(action, origin="http://other.invalid")[0], 403)
                    with patch.object(moves, "read_move_progress", return_value=(move_progress_fixture(),)):
                        status, body = post(action)
                    self.assertEqual(status, 409)
                    self.assertEqual(json.loads(body), {"state": "move-in-progress", "reason": moves.GROUP_MOVE_BUSY_REASON})
                    detach.assert_not_called()
                    self.assertEqual(post(action)[0], 200)
                    detach.assert_called_once_with(["console-group-move", "units", "claude4"], "move",
                                                   program=Path(accounts.__file__), initiator=moves.MoveInitiator.CONSOLE)
                with (patch.object(stop_resume, "detach", side_effect=OSError("fixture launch failure")),
                      redirect_stderr(io.StringIO()) as errors):
                    status, body = post(action)
                    self.assertEqual((status, json.loads(body)), (409, {"reason": accounts_page.MOVE_NOT_STARTED, "fault": True}))
                    self.assertEqual(errors.getvalue().count("fixture launch failure"), 1)
                self.assertEqual(next_moves.next_moves_file().read_bytes(), before)
                self.assertEqual(post({"clear": "first"})[0], 200)
                status, body = post({"group": "producers", "clear": "first"})
                self.assertEqual((status, json.loads(body)), (400, {"reason": "The group has no next move."}))
                self.assertEqual(next_moves.read_next_moves(), (later, other))

                for target in ("claude4", "codex2"):
                    with self.subTest(worker_target=target), patch.object(accounts, "_codex_move_target",
                            return_value=accounts.SelectableCodexAccount(home / ".codex2", "fixture@example.invalid", "codex2")):
                        self.assertEqual(post({"group": "workers", "to": target, "percent": "2.5",
                                               "measure": "all-models"})[0], 200)
                        unit, runner, worker_move = next_moves.read_next_moves()
                        self.assertEqual((unit, runner), (later, other))
                        assert isinstance(worker_move, next_moves.WorkersMove), worker_move
                        self.assertEqual((next_moves.target_label(worker_move), worker_move.at_percent), (target, 2.5))
                before_hand_move = next_moves.read_next_moves()
                with patch.object(stop_resume, "detach", return_value=home / "workers.log") as detach:
                    self.assertEqual(post({"group": "workers", "move_now": "claude4"})[0], 200)
                detach.assert_called_once_with(["console-group-move", "workers", "claude4"], "move",
                                               program=Path(quota_alert.__file__), initiator=moves.MoveInitiator.CONSOLE)
                self.assertEqual(next_moves.read_next_moves(), before_hand_move)
            finally:
                server.shutdown()
                worker.join(TEST_HANG_GUARD_SECS)

    def test_reset_entry_shows_at_reset_in_the_next_cell_and_offers_its_time_until_it_passes(self) -> None:
        rows = (replace(status_row("claude1"), selected_roles=("units",)), status_row("claude2"))
        entry = next_moves.ClaudeGroupMove("unit-fixture", "units", 0, 0, "claude2", AT,
                                         at_reset=next_moves.TargetReset(AT + timedelta(hours=2)))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT, first_next_moves=first_moves(entry))
        for configured_percent in ("0", "3"):
            _ = write_config_fixture(conf.path("accounts"), f"move.next_percent={configured_percent}\n")
            for checked_at, saved in ((AT, ["2026-11-15T17:00:00+00:00", "Sun 11-15 17:00 UTC"]),
                                      (AT + timedelta(hours=3), ["", ""])):
                with self.subTest(percent=configured_percent, checked_at=checked_at), patch.object(
                        accounts, "read_status", return_value=replace(reading, checked_at=checked_at)):
                    page = accounts_page.page().decode()
                    self.assertIn('<span class="next-muted" title="Moves when claude2 resets, Sun 11-15 17:00 UTC">'
                                  + "at reset</span>", page)
                    settings = {"units": [configured_percent, "all-models", *saved]}
                    self.assertIn(html.escape(json.dumps(settings), quote=True), page)

    def test_default_accounts_render_includes_member_moves(self) -> None:
        with (patch.object(accounts, "read_status", return_value=sort_reading()),
              staff.supplied_snapshot(staff.StaffSnapshot(()))):
            markup = re.sub(r"<script\b[^>]*>.*?</script>", "", accounts_page.page().decode(), flags=re.S)
        self.assertIn('<dialog class="move-dialog"', markup)
        self.assertIn('<section class="card role-profiles" hidden>', markup)
        for attribute in ("data-move-results", "data-pilot-fields", "data-move-preview"):
            with self.subTest(attribute=attribute):
                self.assertIsNotNone(re.search(rf'<[a-z][^>]*\s{attribute}\b', markup))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_move_now_disables_save_for_empty_weekly_quota_and_the_roles_model_family(self) -> None:
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        with registry.open("a", encoding="utf-8") as file:
            _ = file.write("\n[roles]\nproducer=claude:fable:medium\nshowrunner=claude:fable:medium\nunit=claude:opus:high\n")
        rows = (
            replace(status_row("claude1"), roles=("producers", "showrunners", "units"),
                    selected_roles=("producers", "showrunners", "units")),
            replace(status_row("claude2"), weekly_left_percent=0, fable_left_percent=0),
            replace(status_row("claude3"), fable_left_percent=0),
            replace(status_row("claude4"), weekly_left_percent=0.4, fable_left_percent=0.4),
        )
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT,
                                         first_next_moves=accounts.FirstNextMoveEntries())
        with patch.object(accounts, "read_status", return_value=reading):
            page = accounts_page.AccountsRender(accounts_page.page(), 0.5, 200).with_recent_times((0.5,)).decode()
        setup = """<script>
const realFetch=fetch;
const posts=[];
window.fetch=(path,options)=>String(path).endsWith('/confirm') ? Promise.resolve(Response.json({})) : options?.method==='POST'
 ? (posts.push(options),Promise.resolve(Response.json({
  state:'capacity-refused',
  reason:'claude4 has 0% left this week. The showrunners cannot move to it now.'
 },{status:400}))) : realFetch(path,options);
</script>"""
        probe = """<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const field=selector=>document.querySelector('[data-move-dialog] '+selector);
 const target=name=>field('input[name=target][value='+name+']');
 const timing=name=>field('input[name=when][value='+name+']');
 const start=group=>document.querySelector('[data-next-button][data-move-group='+group+']').click();
 const save=field('[data-move-submit]'),hint=field('[data-move-hint]');
 const color=getComputedStyle(hint).color;
 const blocked=(reason,label)=>{
  check(save.disabled && hint.textContent===reason && getComputedStyle(hint).color!==color,label);
 };
 try{
  start('showrunners');
  target('claude2').click();timing('now').click();
  blocked('claude2 has 0% left this week. The showrunners cannot move to it now.','weekly quota takes precedence');
  save.click();check(posts.length===0,'a disabled Save sends no request');
  timing('reset').click();
  check(!save.disabled && hint.textContent.includes('resets.') && getComputedStyle(hint).color===color,
   'the reset choice is available');
  timing('percent').click();check(!save.disabled && hint.textContent.includes('% left'),'the percent choice is available');
  timing('now').click();target('claude3').click();
  blocked('claude3 has no Fable capacity left (0%). The showrunners run on Fable and cannot move to it now.',
   'the showrunner profile selects Fable');
  const positive=target('claude4');
  positive.click();check(!save.disabled,'a target with capacity enables Save');
  const meters=positive.closest('label');
  check(meters.querySelector('.move-all').textContent==='0.4%' &&
   meters.querySelector('.move-fable').textContent==='0.4%','both meters show positive balances below 1%');
  save.click();
  for(const end=performance.now()+5000;performance.now()<end && !hint.textContent.startsWith('claude4');)
   await new Promise(resolve=>setTimeout(resolve,20));
  blocked('claude4 has 0% left this week. The showrunners cannot move to it now.',
   'a stale page shows the server refusal in the hint');
  check(posts.length===1 && field('[data-move-error]').hidden,'the server refusal appears once');
  save.click();check(posts.length===1,'Save does not repeat the refused request');
  timing('reset').click();
  check(!save.disabled && field('[data-move-error]').hidden && hint.textContent.includes('resets.'),
   'changing timing clears the refusal for the same target');
  timing('now').click();check(save.disabled,'the refusal applies when returning to Move now');
  field('[data-move-cancel]').click();start('producers');
  target('claude3').click();timing('now').click();
  blocked('claude3 has no Fable capacity left (0%). The producers run on Fable and cannot move to it now.',
   'the producer profile selects Fable');
  field('[data-move-cancel]').click();start('units');
  target('claude3').click();timing('now').click();
  check(!save.disabled && hint.textContent==='Save moves the units to claude3 now.',
   'an Opus role can use the remaining weekly quota');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        page = page.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_new_percent_moves_use_the_role_model_and_saved_moves_keep_their_measure(self) -> None:
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        _ = registry.write_text(
            "[claude.families]\nfable=fable\nopus=opus\n"
            + "[roles]\nproducer=claude:fable:high\nunit=claude:fable:high\n"
            + "showrunner=claude:opus:high\n", encoding="utf-8")
        _ = write_config_fixture(conf.path("accounts"), "move.next_percent=2.5\n")
        rows = (replace(status_row("claude1"), roles=("producers",), selected_roles=("producers",),
                        fable_left_percent=18),
                replace(status_row("claude2"), roles=("showrunners",), selected_roles=("showrunners",),
                        fable_left_percent=18),
                replace(status_row("claude3"), selected_roles=("units",), fable_left_percent=18),
                status_row("claude4"))
        saved = replace(claude_move("units", "claude4"), at_percent=7, measure=next_moves.QuotaMeasure.ALL_MODELS)
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT, first_next_moves=first_moves(saved))
        with patch.object(accounts, "read_status", return_value=reading):
            page = accounts_page.page()
        probe = b"""<script>
const errors=[];
try{
 const dialog=document.querySelector('[data-move-dialog]'), form=dialog.querySelector('form');
 for(const [group,source,percent,measure,label] of [
  ['producers','claude1','2.5','fable','Fable'],
  ['showrunners','claude2','2.5','all-models','all models'],
  ['units','claude3','7','all-models','all models'],
 ]){
  document.querySelector('[data-next-button][data-move-group="'+group+'"]').click();
  if(!dialog.open || form.elements.namedItem('percent').value!==percent ||
     form.elements.namedItem('measure').value!==measure) errors.push(group+' opens with the wrong threshold or measure');
  form.querySelector('input[name="target"][value="claude4"]').click();
  const hint='Save moves the '+group+' to claude4 when '+source+' has '+percent+'% left of '+label+'.';
  if(form.querySelector('[data-move-hint]').textContent!==hint) errors.push(group+' shows the wrong confirmation');
  form.querySelector('[data-move-cancel]').click();
 }
}catch(error){errors.push(String(error));}
fetch('/results',{method:'POST',body:JSON.stringify(errors)});
</script>"""
        self.assertEqual(firefox_probe_results(page.replace(b"</body>", probe + b"</body>")), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_saved_reset_move_uses_the_role_model_for_the_percent_choice(self) -> None:
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        _ = registry.write_text("[claude.families]\nfable=fable\n[roles]\nunit=claude:fable:high\n",
                                encoding="utf-8")
        _ = write_config_fixture(conf.path("accounts"), "move.next_percent=2.5\n")
        rows = (replace(status_row("claude1"), selected_roles=("units",)), status_row("claude2"))
        entry = replace(claude_move("units", "claude2"), at_percent=0,
                        at_reset=next_moves.TargetReset(AT + timedelta(hours=2)))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT, first_next_moves=first_moves(entry))
        with patch.object(accounts, "read_status", return_value=reading):
            page = accounts_page.page()
        probe = b"""<script>
const errors=[];
try{
 const dialog=document.querySelector('[data-move-dialog]'), form=dialog.querySelector('form');
 const when=value=>form.querySelector('input[name="when"][value="'+value+'"]');
 const reset=when('reset'), percent=when('percent');
 document.querySelector('[data-next-button][data-move-group="units"]').click();
 if(!dialog.open || !reset.checked || reset.dataset.reset!=='2026-11-15T17:00:00+00:00')
  errors.push('The dialog must show the saved reset time.');
 for(const choice of ['reset','now']){
  when(choice).click();percent.click();
  if(!percent.checked || form.elements.namedItem('percent').value!=='2.5' ||
     form.elements.namedItem('measure').value!=='fable') errors.push('Percent must use the Fable default after '+choice+'.');
 }
 reset.click();
 if(!reset.checked || reset.dataset.reset!=='2026-11-15T17:00:00+00:00')
  errors.push('The reset choice must keep the saved time.');
}catch(error){errors.push(String(error));}
fetch('/results',{method:'POST',body:JSON.stringify(errors)});
</script>"""
        self.assertEqual(firefox_probe_results(page.replace(b"</body>", probe + b"</body>")), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_saving_unchanged_legacy_workers_choice_keeps_the_queue_entry(self) -> None:
        self.check_legacy_workers_dialog(default_in_picker=True, assertions='''
  check(target('claude2').checked && !save.disabled,'the default Claude account is selected');
  save.click();
  check(!dialog.open && saves.length===0,'Save closes the dialog without changing the queue');
''')

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_legacy_workers_dialog_requires_a_choice_when_the_default_is_absent(self) -> None:
        self.check_legacy_workers_dialog(default_in_picker=False, assertions='''
  check(!target('claude2') && !form.querySelector('[name="target"]:checked'),
   'the absent default leaves all target radios unchecked');
  check(save.disabled && form.querySelector('[data-move-hint]').textContent==='Choose an account or auto.',
   'Save is disabled and the hint asks for a choice');
  save.click();
  form.requestSubmit();
  check(dialog.open && saves.length===0,'submitting without a choice leaves the dialog open and sends no request');
  target('codex2').click();
  check(target('codex2').checked && !save.disabled && saves.length===0,'an account choice enables Save');
  form.querySelector('[data-move-cancel]').click();
  button.click();
  check(save.disabled,'reopening without a choice disables Save');
  target('').click();
  check(target('').checked && !save.disabled && saves.length===0,'the removal choice enables Save');
  save.click();
  const fields=Object.fromEntries(new URLSearchParams(saves[0]?.options.body));
  check(saves.length===1 && JSON.stringify(fields)===JSON.stringify({group:'workers',clear:'first'}),
   'Save sends clear=first for the workers');
''')

    def check_legacy_workers_dialog(self, *, default_in_picker: bool, assertions: str) -> None:
        self.write_login_notes("codex1", "codex2")
        if default_in_picker:
            self.write_login_notes("claude2")
        queue = next_moves.next_moves_file()
        queue.parent.mkdir(parents=True)
        saved = json.dumps([{"id": "legacy", "group": "workers", "to": "claude",
                             "at_percent": 2.5, "added_at": AT.isoformat()}]).encode()
        _ = queue.write_bytes(saved)
        default = accounts.NamedAccount("claude2", self.review_root.parent / "fixture-home/.claude2")
        rows = (replace(status_row("claude2"), roles=()),
                replace(status_row("codex1"), tool="codex", roles=("workers",), selected_roles=("workers",)),
                replace(status_row("codex2"), tool="codex", roles=()))
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT,
            first_next_moves=first_moves(*next_moves.read_next_moves()))
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts, "account_for_unscoped_launch", return_value=default)):
            initial = accounts_page.page().decode()
        setup = MENU_SETUP.replace("FRESH_PAGE", json.dumps(initial).replace("</", "<\\/"))
        probe = '''<script>
(async()=>{
 const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
 try{
  const button=document.querySelector('[data-move-group="workers"]');
  check(button.dataset.nextTarget==='claude','the board retains the legacy target');
  button.click();
  const dialog=document.querySelector('[data-move-dialog]');
  const form=dialog.querySelector('form'), save=form.querySelector('[data-move-submit]');
  const target=value=>form.querySelector('[name="target"][value="'+value+'"]');
  check(dialog.open && form.querySelector('[name="percent"]').value==='2.5',
   'the open dialog shows the saved percent');
  LEGACY_DIALOG_ASSERTIONS
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''.replace("LEGACY_DIALOG_ASSERTIONS", assertions)
        page = initial.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>").encode()
        self.assertEqual(firefox_probe_results(page), [[]])
        self.assertEqual(queue.read_bytes(), saved)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_dialog_edits_each_role_and_contains_the_keyboard_focus(self) -> None:
        self.write_login_notes("claude1", "claude2", "claude3", "codex1", "codex2")
        _ = note_file.note_path("claude4").write_text("---\nlogin: null\n---\n", encoding="utf-8")
        runners_row = replace(status_row("claude2"), roles=("showrunners",), selected_roles=("showrunners",))
        workers_row = replace(status_row("codex1"), tool="codex", roles=("workers",), selected_roles=("workers",))
        rows = (replace(status_row("claude1"), selected_roles=("units",)),
                runners_row,
                replace(status_row("claude3"), weekly_left_percent=accounts.StatusUnavailable("unavailable"),
                        resets_at=accounts.StatusUnavailable("unavailable")),
                workers_row,
                replace(status_row("codex2"), tool="codex"),
                replace(status_row("codex3"), tool="codex", roles=()),
                replace(status_row("~/.codex"), tool="codex", folder="~/.codex", roles=()),
                replace(status_row("claude4"), roles=()))
        units = next_moves.ClaudeGroupMove("unit-fixture", "units", 4.5, 0, "claude2", AT,
                                         measure=next_moves.QuotaMeasure.FABLE)
        runners = next_moves.ClaudeGroupMove("runner-fixture", "showrunners", 0, 0, "claude1", AT,
                                           at_reset=next_moves.TargetReset(AT + timedelta(hours=2)))
        workers = next_moves.WorkersMove("workers-fixture", 2.5,
            next_moves.WorkersToClaude(next_moves.ClaudeWorkersTarget("claude2")), AT)
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT,
            first_next_moves=first_moves(units, runners, workers))
        with patch.object(accounts, "read_status", return_value=reading):
            content = accounts_page.page()
        initial = accounts_page.AccountsRender(content, 0.5, 200).with_recent_times((0.5,)).decode()
        claude_workers = replace(runners_row, roles=("showrunners", "workers"),
            selected_roles=("showrunners", "workers"), role_counts=(*runners_row.role_counts, accounts.NoRoleCount()))
        codex_spare = replace(workers_row, roles=("spare",), selected_roles=(), role_counts=(accounts.NoRoleCount(),))
        routed_rows = {"claude2": claude_workers, "codex1": codex_spare}
        claude_route = replace(reading, first_next_moves=accounts.FirstNextMoveEntries(), rows=tuple(
            routed_rows.get(row.label, row) for row in rows))
        with patch.object(accounts, "read_status", return_value=claude_route):
            empty = accounts_page.page().decode()
        codex_route = replace(reading, first_next_moves=accounts.FirstNextMoveEntries())
        with patch.object(accounts, "read_status", return_value=codex_route):
            codex_empty = accounts_page.page().decode()
        unreadable = replace(reading, first_next_moves=accounts.NextMovesUnavailable("fixture read error"))
        with patch.object(accounts, "read_status", return_value=unreadable):
            unavailable = accounts_page.page().decode()
        probe = (MOVE_DIALOG_PROBE.replace("CODEX_ROUTE_PAGE", json.dumps(codex_empty).replace("</", "<\\/"))
                 .replace("CLAUDE_ROUTE_PAGE", json.dumps(empty).replace("</", "<\\/"))
                 .replace("UNAVAILABLE_PAGE", json.dumps(unavailable).replace("</", "<\\/")))
        setup = MENU_SETUP.replace("FRESH_PAGE", json.dumps(initial).replace("</", "<\\/"))
        page = initial.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>").encode()
        self.assertEqual(firefox_probe_results(page), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_shared_move_form_previews_and_submits_accounts_and_profiles(self) -> None:
        for source, profiles in DOCUMENT_JOB_PROFILES:
            with self.subTest(source=source):
                self.assert_shared_move_form(source.format(role="designer"), profiles)

    def pilot_form_fixture(self, *, duplicate_names: bool = False, include_workers_choice: bool = False,
                           delay_move_data: bool = False, pilot_workers: bool = False,
                           mixed_showrunners: bool = False, all_targets: bool = False, empty_units: bool = False,
                           live_showrunner: bool = False, live_workers: bool = False, normal: bool = False,
                           page_buttons: bool = False) -> str:
        self.write_login_notes("claude2", "codex1", "codex2")
        if not include_workers_choice or all_targets:
            self.write_login_notes("claude1", "claude3", "codex3")
        codex1 = replace(status_row("codex1"), tool="codex", weekly_left_percent=74)
        entries: tuple[next_moves.NextMove, ...] = (claude_move("units", "claude2"),)
        if include_workers_choice:
            codex1 = replace(codex1, roles=("workers",), selected_roles=("workers",))
            entries += (next_moves.WorkersMove("workers-fixture", 2.5, next_moves.WorkersToClaude(), AT),)
        rows = (replace(status_row("claude1"), selected_roles=("units",), fable_left_percent=65),
                replace(status_row("claude2"), fable_left_percent=68),
                replace(status_row("claude3"), roles=("showrunners",),
                        selected_roles=("showrunners", "producers") if normal else ("showrunners",)),
                codex1, replace(status_row("codex2"), tool="codex", weekly_left_percent=42),
                replace(status_row("codex3"), tool="codex", weekly_left_percent=0))
        if empty_units:
            rows = tuple(replace(row, role_counts=()) if "units" in row.roles else row for row in rows)
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT, first_next_moves=first_moves(*entries), role_accounts={
            "units": {"claude": "claude1", "codex": "codex1"}, "showrunners": {"claude": "claude3", "codex": "codex1"},
            "producers": {"claude": "claude3", "codex": "codex1"}, "workers": {"claude": "claude3", "codex": "codex1"}})
        unit = staff.StaffRow(staff.StaffId("test-unit-0"), "test_unit", "i1716-fixture-unit", staff.StaffRoot(),
                              current_session=staff.StaffId("fixture-unit-session"))
        roster = () if empty_units else (unit,)
        if mixed_showrunners:
            roster += (staff.StaffRow(staff.StaffId("test-showrunner"), "test_showrunner", "i1716-fixture-showrunner",
                                     staff.StaffRoot(), current_session=staff.StaffId("test-showrunner-session")),)
        if mixed_showrunners or live_showrunner:
            roster += (staff.StaffRow(staff.StaffId("live-showrunner"), "showrunner", "live-showrunner",
                                     staff.StaffRoot(), current_session=staff.StaffId("live-showrunner-session")),)
        if pilot_workers:
            worker = staff.StaffRow(staff.StaffId("test-worker"), "test_worker", "i1716-fixture-worker", staff.ReportsTo(unit.id),
                                    current_session=staff.StaffId("fixture-worker-session"),
                                    role=staff.KnownWorkerRole("impl"))
            roster = (unit, worker)
        if live_workers:
            worker_roles: tuple[staff.WorkerRole, ...] = ("impl", "test", "fix", "review")
            roster += tuple(staff.StaffRow(staff.StaffId(f"live-{role}"), "worker", f"live-{role}",
                                          staff.ReportsTo(unit.id), current_session=staff.StaffId(f"live-{role}-session"),
                                          role=staff.KnownWorkerRole(role)) for role in worker_roles)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.dict(os.environ, {moves.PROFILE_PILOT_REGISTRY_ENV: "" if normal else os.environ["MODELS_CONFIG_FILE"]}),
              patch.object(accounts, "account_for_unscoped_launch",
                           return_value=accounts.NamedAccount("claude2", self.review_root.parent / "fixture-home/.claude2"))):
            content = accounts_page.page() if normal else accounts_page.page(document_jobs=staff.StaffSnapshot(roster), serve_move_form=True)
            html = accounts_page.AccountsRender(content, 0.5, 200).with_recent_times((0.5,)).decode()
        if page_buttons:
            html = page_frame.with_owner(html.encode(), "accounts", page_frame.NoShownOwner(), staff.StaffSnapshot(()),
                                         lambda: "", recipient=page_frame.OwnerNewItem.UNAVAILABLE,
                                         actions=accounts_page.page_actions()).decode()
        roles = [dict(role=role, group=group, name=name, live=normal, editable=bool(group) or not normal,
                     profile="claude:opus:high" if group in ("units", "showrunners", "producers") else "codex:sol:high")
                 for role, group, _, name in moves.PROFILE_ROLES]
        script = r"""<script>
const realFetch=fetch, requests=[], submits=[], accountPosts=[], previews=[];
const roles=ROLES, members=Array.from({length:UNIT_COUNT},(_,i)=>({
 id:'test-unit-'+i,name:MEMBER_NAMES[i] ?? 'test unit '+i,role:'unit',group:'units',role_label:'unit director',
 profile:'claude:opus:high',family:'claude',account:'claude1',override:false,
}));
if(MIXED_SHOWRUNNERS) members.push({id:'test-showrunner',name:'i1716-fixture-showrunner',role:'showrunner',
 group:'showrunners',profile:'claude:opus:high',family:'claude',account:'claude3',override:false});
members.push({id:'test-worker',name:'test worker',role:'impl',group:'workers',role_label:'implementation worker',
 profile:'codex:sol:high',family:'codex',account:'codex1',override:false});
if(NORMAL_PAGE){
 members.push({id:'producer-1',name:'morty',live:true,role:'producer',group:'producers',
  profile:'claude:opus:high',family:'claude',account:'claude3',override:false});
 members.push({id:'worker-1',name:'gomez/impl',sessionName:'impl',live:true,role:'impl',group:'workers',
  profile:'codex:sol:high',family:'codex',account:'codex2',override:false});
}
const profiles=['claude:opus:high','claude:opus:medium','claude:sonnet:xhigh','claude:fable:medium',
 'codex:sol:high','codex:astra:xhigh'];
const labels={'claude:opus':'claude-opus-5-5','claude:sonnet':'claude-sonnet-4-6','claude:fable':'claude-fable-5-1',
 'codex:sol':'gpt-6.2-sol','codex:astra':'gpt-6.2-astra'};
const codexCapacity=[{label:'codex1',left:'74.0%',picked:true},{label:'codex2',left:'42.0%',picked:false}];
const claudeCapacity=[{label:'claude1',left:'50.0%',picked:true},
 {label:'claude2',left:'74.0%',picked:false},{label:'claude3',left:'42.0%',picked:false}];
const capacity={'claude:opus':claudeCapacity,'claude:sonnet':claudeCapacity,'codex:sol':codexCapacity,'codex:astra':codexCapacity,
 'claude:fable':[{label:'claude2',left:'60.0%',fable:'68.0%',picked:true}]};
const reply=data=>({ok:true,json:async()=>data});
let fresh=PAGE, receipts=[], delayPreview=false, delaySubmit=false, rejectSubmit=false, respondSubmit;
let submitReply, failSubmit='', runs=[];
const queuedProfiles=[], timedSaves=new Set();
let loseSchedule=false, refuseSchedule='', updateRoleDefault=false, previewFields={}, changeStart='now', canMove=true, failPreview='';
let releaseMoveData, failMoveData=false;
let moveDataGate=DELAY_MOVE_DATA ? new Promise(resolve=>{releaseMoveData=resolve;}) : null;
let accountReplyGate=null, releaseAccountReply;
const holdAccountReply=()=>{accountReplyGate=new Promise(resolve=>{releaseAccountReply=resolve;});};
// The page ignores Next and Move until an account save ends. It then removes aria-busy from the move form.
const accountSaveEnd=()=>new Promise(resolve=>{
 const form=document.querySelector('[data-move-dialog] form');
 if(!form.hasAttribute('aria-busy')){resolve();return;}
 const watch=new MutationObserver(()=>{
  if(form.hasAttribute('aria-busy')) return;
  watch.disconnect();resolve();
 });
 watch.observe(form,{attributes:true,attributeFilter:['aria-busy']});
});
function getRows({scope,target}){
 const family=target.account?.startsWith('codex') ? 'codex' : 'claude';
 const rows=(scope.role ? members.filter(member=>(!NORMAL_PAGE || member.live) && (scope.role==='worker' ? member.group==='workers' : member.role===scope.role) &&
   (target.profile ? !member.override : member.family===family)) :
  members.filter(member=>member.id===scope.member)).map(member=>({
   member_id:member.id,name:member.sessionName ?? member.name,actual_profile:member.profile,
   desired_profile:target.profile || (target.remove_override ?
    roles.find(role=>role.role===member.role).profile : member.profile),
   actual_account:member.account,desired_account:target.account || member.account,
   eligible:canMove,reason:'',revision:'fixture-revision',change_start:changeStart,
  }));
 // The server gives one role row when no session moves with the role.
 return rows.length || !scope.role ? rows : [{member_id:'role:'+scope.role,name:scope.role,actual_profile:'',
  desired_profile:target.profile,actual_account:'',desired_account:target.account,eligible:true,reason:'',revision:'fixture-revision'}];
}
window.fetch=async(path,options)=>{
 if(path.endsWith('/confirm')) return Response.json({});
 if(path===location.pathname+'?view=move-data'){
  if(moveDataGate) await moveDataGate;
  if(failMoveData instanceof Error || failMoveData instanceof DOMException) throw failMoveData;
  if(failMoveData) return {ok:false};
  return reply({members,roles,profiles,model_labels:labels,capacity,receipts,accounts:[],
   queued_profiles:queuedProfiles,moves:runs});
 }
 if(options?.method!=='POST') return {ok:true,text:async()=>fresh};
 if(new Headers(options.headers).get('Content-Type')==='application/x-www-form-urlencoded'){
  accountPosts.push(Object.fromEntries(new URLSearchParams(options.body)));
  await accountReplyGate;
  return Response.json({state:'saved'});
 }
 const request=JSON.parse(options.body);
 requests.push(request);
 if(request.action==='preview'){
  if(failPreview) throw new Error(failPreview);
  const data={preview_id:'preview-'+requests.length,members:getRows(request),...previewFields};
  if(delayPreview) return new Promise(resolve=>previews.push(()=>resolve(reply(data))));
  return reply(data);
 }
 submits.push(request);
 if(request.when){
  if(loseSchedule==='reply'){loseSchedule='busy';timedSaves.add(request.request_id);throw new TypeError('Connection lost');}
  if(loseSchedule){loseSchedule=false;return Response.json({state:'unknown',reason:'The queue is locked.'},{status:503});}
  if(refuseSchedule){
   const reason=refuseSchedule;refuseSchedule='';
   return Response.json({state:'refused',reason},{status:409});
  }
  timedSaves.add(request.request_id);
  return Response.json({state:'scheduled'});
 }
 if(rejectSubmit){rejectSubmit=false;throw new Error('Fixture connection closed.');}
 if(submitReply){const response=submitReply;submitReply=null;return response;}
 if(failSubmit){
  const {scope,target,request_id}=request;
  runs=[{scope,target,request_id,state:'failed',reason:failSubmit}];failSubmit='';
  return Response.json({state:'moving'});
 }
 if(delaySubmit) await new Promise(resolve=>{respondSubmit=resolve;});
 runs=[];
 const result=getRows(request);
 for(const row of result){
  const member=members.find(member=>member.id===row.member_id);
  if(!member) continue;
  member.profile=row.desired_profile;
  if(request.target.account) member.account=request.target.account;
  if(request.target.profile || request.target.remove_override) member.override=Boolean(request.scope.member && !request.target.remove_override);
 }
 if(updateRoleDefault && request.scope.role && request.target.profile)
  roles.find(role=>role.role===request.scope.role).profile=request.target.profile;
 const saved=result.map(row=>({...row,state:'saved',operation_id:request.request_id,request_id:request.request_id}));
 receipts.push(...saved);
 return Response.json({state:'moving'});
};
</script>""".replace("NORMAL_PAGE", json.dumps(normal)).replace("ROLES", json.dumps(roles)).replace(
            "MEMBER_NAMES", json.dumps(["report", "report" if duplicate_names else "release"])
        ).replace("MIXED_SHOWRUNNERS", json.dumps(mixed_showrunners)).replace(
            "UNIT_COUNT", "0" if empty_units else "14").replace(
            "DELAY_MOVE_DATA", json.dumps(delay_move_data)).replace("PAGE", json.dumps(html).replace("</", "<\\/"))
        return html.replace("<script>", script + "<script>", 1)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_member_move_ignores_failed_and_pending_targets(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'),field=selector=>dialog.querySelector(selector);
 const open=()=>document.querySelector('[data-move-selected-member=test-unit-0][data-move-profile-entry=change]').click();
 try{
  members[0].account='claude3';
  const scope={group:'units',member:'test-unit-0'},target={profile:'claude:sonnet:xhigh',account:'claude2'};
  const old={...getRows({scope,target})[0],scope,target,request_id:'old',preview_id:'old-preview',operation_id:'old-op',
   when:{source:'claude3',percent:7,measure:'all-models'},reason:'The account is full.'};
  const effort=field('[data-pilot-effort]'),save=field('[data-move-submit]');
  for(const state of ['pending','failed']){
   receipts=[{...old,state}];
   if(state==='pending') releaseMoveData();
   else document.dispatchEvent(new Event('visibilitychange'));
   await flush();
   const toggle=document.querySelector('[data-role-toggle=unit]');
   if(toggle.getAttribute('aria-expanded')==='false') toggle.click();
   open();await flush();
   check(dialog.open && field('[data-pilot-model]').value.includes('opus') && effort.value==='high' &&
    field('[name=target][value=claude3]').checked && field('[name=when][value=now]').checked,
    state+' opens with the current profile and account and starts now.');
   save.click();await flush();
   check(!dialog.open && !requests.length,state+' sends nothing without a change.');
  }
  open();
  effort.value='medium';effort.dispatchEvent(new Event('change',{bubbles:true}));await flush();
  save.click();await flush();
  const sent=submits.at(-1);
  check(submits.length===1 && sent.target.profile==='claude:opus:medium' && sent.target.account==='claude3' &&
   !sent.when && sent.request_id!=='old','Save changes only the effort.');
  for(const member of members) if(member.group==='units') member.account='claude3';
  document.dispatchEvent(new Event('visibilitychange'));await flush();
  document.querySelector('[data-pilot-role=unit] [data-move-profile-entry=role]').click();await flush();
  check(field('[data-move-current]').textContent.includes('claude3'),'A test role shows the account of its members.');
  field('[data-move-cancel]').click();
  roles.find(role=>role.role==='unit').profile='codex:sol:high';
  codexCapacity[0].picked=false;codexCapacity[1].picked=true;
  runs=[{scope:{role:'showrunner'},target:{profile:'claude:sonnet:xhigh',account:'claude2'},request_id:'old-role',
   state:'failed',reason:'The account is full.'}];
  document.dispatchEvent(new Event('visibilitychange'));await flush();
  document.querySelector('[data-pilot-role=unit] [data-move-profile-entry=role]').click();await flush();
  check(field('[name=target]:checked')?.value==='codex1' && field('[data-move-source]').textContent==='codex1',
   'A Codex test role starts and measures from its Codex account.');
  field('[data-move-cancel]').click();
  document.querySelector('[data-pilot-role=showrunner] [data-move-member-mark]').click();await flush();
  check(field('[name=target]:checked')?.value==='claude3' && field('[data-pilot-model]').value.includes('opus'),
   'The failure message of a role opens with the current account and model.');
  field('[data-move-cancel]').click();
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(delay_move_data=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_move_keeps_the_current_account_when_the_model_changes_back(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'),field=selector=>dialog.querySelector(selector);
 const open=id=>document.querySelector('[data-profile-member='+id+'] [data-move-profile-entry=change]').click();
 const model=field('[data-pilot-model]'),save=field('[data-move-submit]');
 const pick=async value=>{
  model.value=value;model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));await flush();
 };
 try{
  const producer=members.find(member=>member.id==='producer-1');
  producer.profile='claude:opus:medium';
  members.push({...producer,id:'unknown',name:'unknown',account:''},{...producer,id:'empty',name:'empty',profile:''},
   {...producer,id:'unlisted',name:'unlisted',account:'claude9'},
   {...members.find(member=>member.id==='worker-1'),id:'empty-worker',name:'empty-worker',profile:''});
  roles.find(role=>role.role==='showrunner').profile='claude:opus:';
  releaseMoveData();await flush();
  document.querySelector('[data-role-toggle=producer]').click();
  document.querySelector('[data-role-toggle=impl]').click();
  open('worker-1');await flush();
  check(field('[name=target][value=codex1]') && field('[name=target][value=""]').checked,
   'The worker keeps codex2 when both accounts have capacity.');
  await pick('astra');
  check(requests.at(-1)?.target.account==='codex2','A new model keeps the current worker account.');
  field('[data-move-cancel]').click();
  const beforeMember=requests.length;
  open('producer-1');await pick('fable');
  check(!field('[name=target]:checked') && save.disabled,'Fable cannot use the current account.');
  await pick('opus');
  check(field('[name=target][value=claude3]').checked,'Opus restores the current account.');
  save.click();await flush();
  check(!dialog.open && requests.length===beforeMember,'Save sends nothing after the original model returns.');
  open('unknown');await flush();
  check(field('[name=target][value=""]').checked,'Keep the unknown account.');
  const effort=field('[data-pilot-effort]');
  effort.value='high';effort.dispatchEvent(new Event('change',{bubbles:true}));await flush();
  check(save.disabled && requests.length===beforeMember,'A profile change needs an account.');
  field('[data-move-cancel]').click();
  open('empty');await flush();
  check(field('[name=target][value=claude3]').checked && !field('[name=target][value=codex1]'),
   'The recorded family supplies the accounts.');
  await pick('opus');
  check(model.value.includes('opus'),'The recorded family offers Opus.');
  field('[data-move-cancel]').click();
  open('unlisted');await flush();
  check(field('[name=target][value=""]').checked,'Keep an account that is not in the list.');
  field('[data-move-cancel]').click();
  open('empty-worker');await flush();
  check(field('[name=target][value=codex1]') && field('[name=target][value=""]').checked,
   'A worker with no recorded profile shows its accounts.');
  field('[data-move-cancel]').click();
  const before=requests.length;
  document.querySelector('[data-pilot-role=showrunner] [data-move-profile-entry=role]').click();await flush();
  check(effort.value==='high','The window shows high for the native effort.');
  save.click();await flush();
  check(!dialog.open && requests.length===before,'Save keeps the native effort without a request.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(normal=True, include_workers_choice=True, all_targets=True, delay_move_data=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_live_member_move_on_the_normal_page(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const find=selector=>document.querySelector(selector);
 const toggle=()=>find('[data-role-toggle=producer]');
 const row=()=>find('[data-profile-member=producer-1]');
 const dialog=find('[data-move-dialog]'), field=selector=>dialog.querySelector(selector);
 const visible=node=>Boolean(node.getClientRects().length);
 const when=()=>[...dialog.querySelectorAll('[name=when]')].filter(visible).map(input=>input.value).join();
 try{
  const card=()=>find('.role-profiles');
  const warning='The Accounts move data could not be read.';
  const refresh=async failure=>{
   failMoveData=failure;
   document.dispatchEvent(new Event('visibilitychange'));await flush();
  };
  failMoveData=true;releaseMoveData();await flush();
  check(visible(card()) && card().innerText.trim().replace(/\s+/g,' ')==='Role profiles '+warning,
   'Show only the heading and the read failure before the first good reply.');
  await refresh(false);
  check(!card().innerText.includes(warning),'Clear the first read failure.');
  check(!find('[data-pilot-role=designer] [data-move-profile-entry]') && !find('[data-pilot-role=reviewer] [data-move-profile-entry]') && !find('[data-role-toggle=designer]') &&
   !find('[data-role-toggle=reviewer]') && !find('[data-role-toggle=showrunner]'),'Only roles with members expand.');
  check(visible(toggle()) && !visible(row()) && toggle().getAttribute('aria-expanded')==='false','Start closed.');
  toggle().click();
  check(visible(row()) && toggle().getAttribute('aria-expanded')==='true','Show the producer.');
  toggle().click();
  check(!visible(row()),'Hide the producer.');
  const old=toggle();old.click();
  await refresh(new TypeError('Connection lost'));
  check(visible(row()) && card().innerText.includes(warning),'Keep the rows and report the failed refresh.');
  await refresh(false);
  check(!card().innerText.includes(warning),'Clear the warning after recovery.');
  await refresh(new DOMException('Page hidden','AbortError'));
  check(visible(row()) && !card().innerText.includes(warning),'Ignore a cancelled refresh.');
  await refresh(false);
  check(!old.isConnected && visible(row()) && toggle().getAttribute('aria-expanded')==='true','Keep the role open.');
  row().querySelector('button').click();await flush();
  const model=field('[data-pilot-model]');model.click();
  const options=field('[role=listbox]').innerText;
  check(options.includes('opus') && options.includes('gpt-'),'Show the models of both programs.');
  model.blur();
  check([...dialog.querySelectorAll('[name=target]')].map(input=>input.value).join()==='claude1,claude2,claude3,',
   'Show Claude accounts and Keep current account.');
  field('[name=target][value=claude2]').click();await flush();
  const preview=requests.at(-1), previewId='preview-'+requests.length;
  check(when()==='now' && preview.action==='preview' && preview.scope.member==='producer-1' &&
   preview.scope.group==='producers' && JSON.stringify(preview.target)==='{"account":"claude2"}','Preview one producer.');
  delaySubmit=true;field('[data-move-submit]').click();
  check(!dialog.open && row().innerText.includes('Moving'),'Show the move at once.');
  const saved=submits.at(-1);
  check(saved.request_id===preview.request_id && saved.preview_id===previewId &&
   JSON.stringify(saved.scope)===JSON.stringify(preview.scope) && JSON.stringify(saved.target)===JSON.stringify(preview.target)
   && !saved.when,'Submit the same move now.');
  respondSubmit();await flush();await flush();
  row().querySelector('button').click();
  field('[name=target][value=claude3]').click();await flush();
  rejectSubmit=true;field('[data-move-submit]').click();await flush();
  await flush();
  const failed=()=>row().querySelector('button[data-move-member-mark]');
  const lost=submits.at(-1), sent=submits.length;
  check(!dialog.open && !failed() && row().innerText.includes('Moving'),'A lost account move shows no failure.');
  // The page waits before it repeats a request. The test ends that wait.
  saveOutbox.resume();await flush();respondSubmit();await flush();await flush();
  check(submits.length===sent+1 && JSON.stringify(submits.at(-1))===JSON.stringify(lost) &&
   JSON.stringify(lost.target)==='{"account":"claude3"}' && !row().innerText.includes('mov') && members.find(({id})=>id==='producer-1').account==='claude3',
   'The page repeats the same account move.');
  row().querySelector('button').click();
  field('[name=target][value=claude2]').click();await flush();
  failSubmit='Move failed.';field('[data-move-submit]').click();await flush();await flush();
  check(failed()?.textContent==='Not moved: Move failed.','Show a failed member.');
  failed().click();await flush();
  check(dialog.open && field('[name=target][value=claude3]').checked,'The failure shows the current account.');
  field('[data-move-cancel]').click();
  row().querySelector('button').click();
  const effort=field('[data-pilot-effort]');
  effort.value='medium';effort.dispatchEvent(new Event('change',{bubbles:true}));await flush();
  check(when()==='now' && requests.at(-1).target.profile==='claude:opus:medium','A live profile changes now.');
  submitReply=Response.json({state:'refused',reason:'Account full.'},{status:400});
  field('[data-move-submit]').click();await flush();await flush();
  check(!dialog.open && failed()?.textContent==='Not moved: Account full.' &&
   submits.at(-1).target.profile==='claude:opus:medium' && submits.at(-1).target.account,'Show a refused move.');
  failed().click();await flush();
  check(dialog.open && effort.value==='high','The failure shows the current effort.');
  effort.value='medium';effort.dispatchEvent(new Event('change',{bubbles:true}));await flush();
  delaySubmit=false;field('[data-move-submit]').click();await flush();await flush();
  check(visible(row().querySelector('[data-move-profile-entry=remove]')),'Offer Remove for the saved profile.');
  row().querySelector('[data-move-profile-entry=remove]').click();await flush();
  failSubmit='The member is busy.';field('[data-move-submit]').click();
  check(!dialog.open && row().querySelector('[data-move-running]')?.textContent==='Removing' &&
   document.activeElement===row().querySelector('[data-move-running]'),'Show the removal at once and keep the focus in the row.');
  await flush();await flush();
  check(failed()?.textContent==='Not removed: The member is busy.','Show a failed removal.');
  find('[data-role-toggle=impl]').click();
  const workerRow=()=>find('[data-profile-member=worker-1]');
  const worker=workerRow(), move=worker.querySelector('button');
  const oneLine=(node,text)=>{
   const range=document.createRange();range.selectNodeContents(node.firstChild);
   return node.firstChild.textContent===text && range.getClientRects().length===1 &&
    range.getBoundingClientRect().right<=node.getBoundingClientRect().right;
  };
  check(oneLine(worker.cells[0],'gomez/impl') && move.getAttribute('aria-label')==='Move gomez/impl',
   'Identify the worker in the row and the Move button label.');
  move.click();await flush();
  check(oneLine(field('#move-title'),'Move gomez/impl') &&
   oneLine(field('[data-move-member-id=worker-1]'),'gomez/impl'),'Keep the full name in the title and preview.');
  const targets=()=>[...dialog.querySelectorAll('[name=target]')].map(input=>input.value);
  check(targets().join()==='codex1,' && field('[name=target][value=""]').checked &&
   !visible(field('[data-move-capacity-note]')),'Keep the current worker account when both accounts have capacity.');
  const beforeSave=requests.length;
  field('[data-move-submit]').click();await flush();
  check(!dialog.open && requests.length===beforeSave,'Save sends no request for an unchanged worker.');
  const current=members.find(member=>member.id==='worker-1');
  const openWorker=()=>workerRow().querySelector('[data-move-profile-entry=change]')?.click();
  const [pool,home]=codexCapacity;
  codexCapacity.pop();await refresh(false);openWorker();
  check(JSON.stringify(targets())==='["codex1"]' && !field('[name=target]:checked') && field('[data-move-submit]').disabled &&
   !visible(field('[data-move-capacity-note]')),'Require a selection when the current worker account is full.');
  field('[data-move-cancel]').click();
  codexCapacity[0]=home;
  for(const currentModelFull of [false,true]){
   capacity['codex:sol']=currentModelFull ? [] : codexCapacity;
   await refresh(false);openWorker();
   const onlyKeep=()=>dialog.open && JSON.stringify(targets())==='[""]' &&
    field('[name=target]').checked && !field('[name=target]').matches(':disabled') &&
    !visible(field('[data-move-capacity-note]'));
   check(currentModelFull ? dialog.open && !targets().length : onlyKeep(),'Offer Keep according to model capacity.');
   if(!dialog.open) continue;
   model.value='astra';model.dispatchEvent(new Event('input',{bubbles:true}));
   model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));await flush();
   check(onlyKeep() && requests.at(-1).target.account==='codex2' && requests.at(-1).target.profile==='codex:astra:xhigh',
    'Preview a model change on the current account when the workers account is full.');
   field('[data-move-cancel]').click();
  }
  capacity['codex:sol']=codexCapacity;
  codexCapacity.unshift(pool);
  current.account='codex1';current.override=true;
  await refresh(false);
  workerRow().querySelector('[data-move-profile-entry=change]').click();
  check(JSON.stringify(targets())==='["codex1",""]' && !field('[name=target][value=""]').disabled,
   'Offer Keep current account when the worker uses the workers account.');
  field('[data-move-cancel]').click();
  const original=fresh;
  codexCapacity.shift();
  for(const unavailable of ['full','unknown']){
   if(unavailable==='unknown') fresh=original.replace('data-workers-account="codex1"','data-workers-account=""');
   await refresh(false);openWorker();
   check(dialog.open && !targets().length && visible(field('[data-move-capacity-note]')),
    'Offer no Codex account when the workers account is '+unavailable+'.');
   model.value='opus';model.dispatchEvent(new Event('input',{bubbles:true}));
   model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));await flush();
   check(targets().join()==='claude1,claude2,claude3','Offer Claude when the workers account is '+unavailable+'.');
   field('[data-move-cancel]').click();
  }
  codexCapacity.unshift(pool);
  await refresh(false);openWorker();
  check(dialog.open && JSON.stringify(targets())==='[""]' && field('[name=target]').checked,
   'Keep the current account when the workers account is unknown and capacity returns.');
  field('[data-move-cancel]').click();
  fresh=original;
  Object.assign(current,{account:'claude1',family:'claude',profile:'claude:opus:high'});
  await refresh(false);
  workerRow().querySelector('[data-move-profile-entry=change]').click();
  check(targets().join()==='claude1,claude2,claude3,','Keep all Claude worker choices.');
  field('[data-move-cancel]').click();
  find('[data-profile-member=test-worker] button').click();
  field('[name=target][value=claude1]').click();await flush();
  check(when().split(',').length===3 && field('[data-pilot-model]').value.startsWith('claude'),
   'A test worker can change family and schedule the move.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(normal=True, include_workers_choice=True, all_targets=True, delay_move_data=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_each_live_member_can_change_its_program(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'), field=selector=>dialog.querySelector(selector);
 const model=field('[data-pilot-model]');
 const pick=async words=>{
  model.value=words;model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));await flush();
 };
 const targets=()=>[...dialog.querySelectorAll('[name=target]')].map(input=>input.value).join();
 const checked=()=>field('[name=target]:checked')?.value;
 const profiles={claude:'claude:opus:high',codex:'codex:sol:high'}, names={claude:'opus',codex:'sol'};
 try{
  const producer=members.find(member=>member.id==='producer-1');
  members.push({...producer,id:'showrunner-1',name:'sdlc',role:'showrunner',group:'showrunners'},
   {...producer,id:'unit-1',name:'gomez',role:'unit',group:'units'});
  releaseMoveData();await flush();
  for(const [id,claude] of [['producer-1','claude3'],['showrunner-1','claude3'],['unit-1','claude1'],['worker-1','claude3']]){
   const member=members.find(member=>member.id===id), worker=id==='worker-1';
   for(const [source,other] of [['claude','codex'],['codex','claude']]){
    const words=id+' '+source+' to '+other+': ', account=source==='claude' ? 'claude2' : 'codex2';
    Object.assign(member,{profile:profiles[source],family:source,account,override:false});
    document.dispatchEvent(new Event('visibilitychange'));await flush();
    document.querySelector('[data-profile-member='+id+'] [data-move-profile-entry=change]').click();await flush();
    model.click();
    const options=field('[role=listbox]').innerText;
    check(options.includes('opus') && options.includes('gpt-'),words+'offer both programs.');
    await pick(names[other]);
    check(targets()===(other==='claude' ? 'claude1,claude2,claude3' : worker ? 'codex1' : 'codex1,codex2,codex3'),
     words+'show only the accounts of the selected program, not '+targets()+'.');
    check(checked()===(other==='claude' ? claude : 'codex1'),words+'select the account of the role, not '+checked()+'.');
    await pick(names[source]);
    check(checked()==='' && field('[data-move-hint]').textContent==='There are no changes to save.',
     words+'keep the current account in the current program.');
    await pick(names[other]);
    check(!field('[data-move-submit]').disabled,words+'permit Save.');
    field('[data-move-submit]').click();await flush();await flush();
   }
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(
  failures.length ? failures : submits.map(({scope,target})=>JSON.stringify({scope,target})))});
})();
</script>"""
        page = self.pilot_form_fixture(normal=True, include_workers_choice=True, all_targets=True, delay_move_data=True)
        [results] = firefox_probe_results(page.replace("</body>", probe + "</body>").encode())
        expected = [program_move(group, member, profile, account)
                    for group, member, claude in (("producers", "producer-1", "claude3"), ("showrunners", "showrunner-1", "claude3"),
                                                  ("units", "unit-1", "claude1"), ("workers", "worker-1", "claude3"))
                    for profile, account in (("codex:sol:high", "codex1"), ("claude:opus:high", claude))]
        self.assertTrue(all(result.startswith("{") for result in results), results)
        self.assertEqual([cast(ProgramMove, json.loads(result)) for result in results], expected)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_a_live_worker_without_a_task_gets_no_promise_of_now(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'), field=selector=>dialog.querySelector(selector);
 const shown=node=>node.getClientRects().length>0;
 const note=()=>field('[data-move-task-note]'), hint=()=>field('[data-move-hint]').textContent;
 const line='gomez/impl has no task now. Save makes the change, and its next task starts with it.';
 const open=async(id,entry='change')=>{
  document.querySelector('[data-profile-member='+id+'] [data-move-profile-entry='+entry+']').click();await flush();
 };
 const pick=async words=>{
  const model=field('[data-pilot-model]');
  model.value=words;model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));await flush();
 };
 const promises=()=>shown(field('[data-move-when]')) || / now\./.test(hint());
 try{
  members.find(member=>member.id==='worker-1').override=true;
  releaseMoveData();await flush();
  const target=document.querySelector('[data-role-toggle=impl]');
  if(target.getAttribute('aria-expanded')!=='true') target.click();
  changeStart='next task';
  await open('worker-1');
  check(!promises(),'Promise no time before the preview.');
  await pick('opus');
  check(shown(note()) && note().textContent===line,'Say when the worker changes, not '+note().textContent);
  check(note().getBoundingClientRect().top>=field('[data-move-accounts]').getBoundingClientRect().bottom,
   'Show the line below the choices.');
  check(!promises() && hint()==='Save moves gomez/impl to Claude · opus · high · claude3.','Do not promise now: '+hint());
  field('[name=target][value=claude2]').click();await flush();
  check(shown(note()) && !promises(),'Keep the line when the account changes.');
  await pick('sol');
  check(!shown(note()) && hint()==='There are no changes to save.','Remove the line for the current model: '+hint());
  await pick('opus');
  check(shown(note()),'Show the line again for a new model.');
  field('[data-move-cancel]').click();
  await open('worker-1','remove');
  check(note().textContent===line && !promises(),'Show the line for Remove.');
  field('[data-move-cancel]').click();
  changeStart='not known';
  await open('worker-1');await pick('opus');
  check(!shown(note()) && !promises() && hint()==='Save moves gomez/impl to Claude · opus · high · claude3.',
   'Promise no time for a worker that the server cannot read: '+hint());
  field('[data-move-cancel]').click();
  changeStart='now';
  await open('producer-1');await pick('sol');
  check(!shown(note()) && promises(),'A producer changes now.');
  field('[data-move-cancel]').click();
  await open('worker-1');await pick('opus');
  check(!shown(note()) && promises(),'A worker with a task changes now.');
  for(const start of ['now','next task']){
   changeStart=start;
   field('[name=target][value=claude1]').click();await flush();
   check(shown(field('[data-move-when]'))===(start==='now') && shown(note())===(start==='next task'),'Show the start: '+start);
   delayPreview=true;
   await pick(start==='now' ? 'sonnet' : 'opus');
   check(previews.length===1 && !field('[data-move-submit]').disabled && shown(field('[data-move-when]'))===(start==='now') &&
    shown(note())===(start==='next task'),'Keep the start while a preview loads: '+start);
   delayPreview=false;previews.pop()();await flush();
   check(!field('[data-move-submit]').disabled && shown(field('[data-move-when]'))===(start==='now') &&
    shown(note())===(start==='next task'),'Show the start of the new preview: '+start);
   failPreview='Fixture preview failed.';
   field('[name=target][value=claude2]').click();await flush();
   check(shown(field('[data-move-error]')) && !shown(note()) && !promises(),'Promise no time after a failed preview: '+start);
   failPreview='';
  }
  canMove=false;
  field('[name=target][value=claude1]').click();await flush();
  check(hint()==='Save is not available, because 1 member cannot move.' && !shown(note()) && !shown(field('[data-move-when]')),
   'Promise no start for a worker that cannot move: '+hint());
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(normal=True, include_workers_choice=True, all_targets=True, delay_move_data=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_live_role_move_sends_the_profile_and_the_account(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'), field=selector=>dialog.querySelector(selector);
 const roleRow=role=>document.querySelector('[data-pilot-role='+role+']');
 const open=async role=>{roleRow(role).querySelector('[data-move-profile-entry=role]').click();await flush();};
 const hint=()=>field('[data-move-hint]').textContent;
 const names=()=>[...field('[data-move-preview-rows]').children].map(row=>row.textContent).join();
 const count=()=>field('[data-move-preview-count]').textContent;
 const refreshMoves=async()=>{document.dispatchEvent(new Event('visibilitychange'));await flush();};
 const pick=async words=>{
  const model=field('[data-pilot-model]');
  model.value=words;model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));await flush();
 };
 try{
  members.push({...members.find(member=>member.id==='producer-1'),id:'producer-2',name:'bob'},
   {...members.find(member=>member.id==='producer-1'),id:'producer-3',name:'dwight',override:true});
  releaseMoveData();await flush();
  check([...document.querySelectorAll('[data-pilot-role]')].filter(row=>row.querySelector('[data-move-profile-entry]'))
   .map(row=>row.dataset.pilotRole).join()==='producer,showrunner,unit,impl,test,fix,review',
   'Each role with a group has a Move button.');
  await open('producer');
  check(field('#move-title').textContent==='Move producers' &&
   field('[data-move-current]').textContent==='Current · claude3 · opus · high','Name the role and its current values.');
  check([...dialog.querySelectorAll('[name=target]')].map(input=>input.value).join()==='claude1,claude2,claude3' &&
   field('[name=target][value=claude3]').checked,'Offer the accounts of the selected program only.');
  check([...dialog.querySelectorAll('[name=when]')].every(input=>input.getClientRects().length && !input.disabled),
   'Offer the three times.');
  check(hint()==='There are no changes to save.' && !field('[data-move-preview]').hidden &&
   count()==='0 sessions restart' && !field('[data-move-preview-rows]').childElementCount && !requests.length,
   'An unchanged role asks for no preview.');
  field('[data-move-submit]').click();await flush();
  check(!dialog.open && !requests.length,'Save closes an unchanged window with no request.');
  await open('producer');
  field('[name=target][value=claude1]').click();await flush();
  check(JSON.stringify(requests.at(-1).scope)==='{"role":"producer"}' &&
   JSON.stringify(requests.at(-1).target)==='{"profile":"claude:opus:high","account":"claude1"}',
   'An account change also sends the profile.');
  check(count()==='2 sessions restart' && names()==='morty,bob' && !field('[data-move-live-member]'),
   'Name only the sessions of the preview.');
  check(hint()==='Save sets producers to opus · high and restarts 2 sessions on claude1 now.','Say what Save does now.');
  field('[name=when][value=reset]').click();await flush();
  check(hint()==='Save sets producers to opus · high and restarts 2 sessions on claude1 when claude1 resets.' &&
   requests.at(-1).request_id.startsWith('timed-'),'Say when the reset starts the move.');
  field('[name=when][value=percent]').click();
  const percent=field('[name=percent]');percent.value='7';percent.dispatchEvent(new Event('input',{bubbles:true}));await flush();
  check(hint()==='Save sets producers to opus · high and restarts 2 sessions on claude1 when claude3 has 7% left of all models.',
   'Say which percent starts the move.');
  refuseSchedule='The account is full.';field('[data-move-submit]').click();
  const mark=()=>roleRow('producer').querySelector('[data-move-member-mark]');
  check(!dialog.open && mark()?.textContent==='Saving' && !accountPosts.length,'A timed save closes the window at the press.');
  await flush();await flush();
  check(mark()?.textContent==='Not moved: The account is full.','The row shows a refused timed save.');
  mark().click();await flush();
  check(dialog.open && field('[name=target][value=claude3]').checked && field('[name=when][value=now]').checked,
   'The failure shows the current account and starts now.');
  field('[name=target][value=claude1]').click();
  field('[name=when][value=percent]').click();
  percent.value='7';percent.dispatchEvent(new Event('input',{bubbles:true}));await flush();
  loseSchedule='reply';field('[data-move-submit]').click();
  const timed=submits.at(-1), sent=submits.length, wrong=[];
  const watch=new MutationObserver(()=>{if(/Not saved|Not moved|Try again/.test(document.body.innerText)) wrong.push(mark()?.textContent);});
  watch.observe(document.body,{childList:true,subtree:true,characterData:true,attributes:true});
  await flush();await refreshMoves();
  check(!loseSchedule && mark()?.textContent==='Saving','A timed save that waits keeps its mark.');
  while(mark()) await flush();
  watch.disconnect();
  check(!wrong.length && submits.length===sent+2 && timedSaves.size===1 &&
   submits.slice(sent).every(again=>JSON.stringify(again)===JSON.stringify(timed)),
   'After a lost reply and a busy server the page repeats the same timed save, and the server saves it one time.');
  check(!dialog.open && !mark() && timed.target.profile==='claude:opus:high' && timed.target.account==='claude1' &&
   JSON.stringify(timed.when)==='{"source":"claude3","percent":7,"measure":"all-models"}','Save the timed move of the role.');
  members.find(member=>member.id==='producer-2').override=true;
  await open('producer');field('[name=target][value=claude1]').click();await flush();
  check(count()==='1 session restarts' && hint().includes(' and restarts 1 session on claude1 now.'),'Use the singular for one session.');
  updateRoleDefault=true;field('[data-move-submit]').click();
  check(!dialog.open && mark()?.textContent==='Moving','The row shows the move at the press.');
  await flush();await flush();
  check(!mark() && submits.at(-1).target.account==='claude1' && !submits.at(-1).when,'The move ends in the row.');
  await open('showrunner');await pick('fable');
  field('[name=target][value=claude2]').click();await flush();
  check(field('[data-move-preview]').hidden && !field('[data-move-submit]').disabled &&
   hint()==='Save sets showrunners to fable · medium on claude2 now.','A role without sessions changes only its default.');
  const bothPrograms=async()=>{field('[data-pilot-model]').click();await flush();
   const models=field('[role=listbox]').innerText;return models.includes('gpt-') && models.includes('opus');};
  check(await bothPrograms(),'Showrunners offer both programs.');
  field('[data-move-cancel]').click();
  await open('unit');check(await bothPrograms(),'Units offer both programs.');
  field('[data-move-cancel]').click();
  await open('producer');check(await bothPrograms(),'Producers offer both programs.');
  await pick('astra');
  check([...dialog.querySelectorAll('[name=target]')].map(input=>input.value).join()==='codex1,codex2,codex3' &&
   hint()==='Choose an account that can run this model.','A different program changes the account list.');
  field('[data-move-cancel]').click();
  const sameColor=(shown,name)=>{
   const sample=document.createElement('i');sample.style.color='var(--'+name+')';shown.after(sample);
   const same=getComputedStyle(shown).color===getComputedStyle(sample).color;sample.remove();return same;
  };
  runs=[{scope:{role:'producer'},target:{profile:'claude:opus:high',account:'claude2'},request_id:'pending-role',
   state:'pending',reason:'bob: The resume waits.'}];
  await refreshMoves();
  check(mark()?.textContent==='Pending: bob: The resume waits.' && sameColor(mark(),'warning'),
   'The role row shows the session that a move waits for.');
  mark().click();await flush();
  check(dialog.open && field('[name=target][value=claude3]').checked,'The pending role shows the current account.');
  field('[data-move-cancel]').click();
  runs=[];
  receipts.push({member_id:'bob',name:'bob',scope:{role:'producer'},target:{profile:'claude:sonnet:high',account:'claude2'},
   request_id:'open-role',preview_id:'open-preview',state:'pending',desired_profile:'claude:sonnet:high'});
  await refreshMoves();
  await open('producer');
  check(field('[data-pilot-model]').value.includes('opus') && !hint().includes('sonnet'),
   'A new window shows the current default, not the target of an open move.');
  field('[data-move-cancel]').click();
  members.find(member=>member.id==='producer-1').account='claude3';
  const openMove={scope:{group:'producers',member:'producer-1'},target:{account:'claude2',profile:'claude:sonnet:xhigh'},
   request_id:'open-member',state:'pending'};
  const fullReason='producer-1: move pending: another operation holds this row. Run again: agents move producer-1 claude2';
  runs=[{...openMove,reason:fullReason,short_reason:'Another operation uses this session now.'}];
  receipts=[{...getRows(openMove)[0],...openMove,preview_id:'open-member-preview',operation_id:'open-member-op'}];
  await refreshMoves();
  document.querySelector('[data-role-toggle=producer]').click();
  const memberMark=()=>document.querySelector('[data-profile-member=producer-1] [data-move-member-mark]');
  check(memberMark()?.textContent==='Pending: Another operation uses this session now.' && memberMark().title===fullReason,
   'The session row shows a short reason. Its title has the full reason.');
  check(!sameColor(memberMark(),'error') && sameColor(memberMark(),'warning'),'A pending session row has the warning color.');
  const weight=getComputedStyle(memberMark()).fontWeight;
  const openRuns=runs, openReceipts=receipts;
  runs=[{...openMove,state:'failed',reason:'The account is full.'}];
  await refreshMoves();
  check(memberMark()?.textContent==='Not moved: The account is full.' && memberMark().title==='The account is full.' &&
   sameColor(memberMark(),'error') && getComputedStyle(memberMark()).fontWeight===weight,
   'A failed session row has the error color and the same weight.');
  const longReason='The path /'+'fixture'.repeat(40)+' is not available. '.repeat(8);
  runs=[{...openMove,state:'failed',reason:longReason}];
  await refreshMoves();
  const lines=memberMark().getBoundingClientRect().height/parseFloat(getComputedStyle(memberMark()).lineHeight);
  check(lines>2.5 && lines<3.2 && memberMark().scrollHeight>memberMark().clientHeight && memberMark().title===longReason,
   'A long reason has three lines in the row. Its title has the full reason.');
  runs=openRuns;receipts=openReceipts;
  await refreshMoves();
  const beforeOpen=requests.length;
  memberMark().click();await flush();
  check(dialog.open && field('[name=target][value=claude3]').checked && requests.length===beforeOpen,
   'The pending session shows the current account without a request.');
  await pick('sonnet');
  const asked=requests.length;
  field('[name=target][value=claude2]').click();await flush();
  field('[data-move-submit]').click();await flush();
  check(requests.length===asked+1 && submits.at(-1).request_id==='open-member' &&
   submits.at(-1).preview_id==='open-member-preview','Save repeats the open move and starts no second move.');
  await flush();
  receipts=[];
  previewFields={actual_account:'codex2'};
  await open('impl');
  field('[name=target][value=codex2]').click();await flush();
  check(!hint().includes('all four'),'An account that does not change needs no note.');
  field('[data-move-cancel]').click();
  previewFields={actual_account:'codex1'};
  await open('impl');
  check(field('#move-title').textContent==='Move workers · implement' &&
   field('[data-move-current]').textContent.startsWith('Current · codex1 · '),'Worker roles use the workers account.');
  field('[name=target][value=codex2]').click();await flush();
  check(names()==='gomez/impl' && requests.at(-1).scope.role==='impl' && requests.at(-1).target.profile==='codex:sol:high',
   'Worker names come from the preview.');
  check(hint()==='Save sets workers · implement to gpt-6.2-sol · high and restarts 1 session on codex2 now. The account changes for all four worker rows.',
   'Say that the account of all workers changes.');
  field('[data-move-cancel]').click();
  roles.find(role=>role.role==='fix').profile='claude:opus:high';
  await refreshMoves();await open('fix');
  check(field('[data-move-current]').textContent==='Current · claude3 · opus · high' && field('[name=target][value=claude3]').checked,
   'Claude workers without their own account show the account of the showrunners.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(normal=True, include_workers_choice=True, all_targets=True, delay_move_data=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_move_windows_clear_the_page_buttons(self) -> None:
        markup = self.pilot_form_fixture(normal=True, include_workers_choice=True, all_targets=True, page_buttons=True)
        probe = r"""<script>
(async()=>{
 const failures=[],paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const find=selector=>document.querySelector(selector), dialog=find('[data-move-dialog]');
 const rect=node=>node.getBoundingClientRect();
 try{
  await paint();
  find('[data-role-toggle=producer]').click();
  const card=find('[data-scheduled-targets]'), original=card.dataset.scheduledTargets;
  const targets=JSON.parse(original),claude=targets.find(([label])=>label==='claude1');
  for(const label of ['claude4','claude5','claude6','claude7']) targets.push([label,...claude.slice(1)]);
  for(const [width,height] of [[390,660],[1440,1000],[1440,800]]){
   Object.assign(frameElement.style,{width:width+'px',height:height+'px'});await paint();
   for(const [name,selector] of [
    ['role','[data-pilot-role=impl] [data-move-profile-entry=role]'],
    ['session','[data-profile-member=producer-1] [data-move-profile-entry=change]'],
    ['Next','[data-next-button][data-move-group=workers]']]){
    const label=name+' '+height, trigger=find(selector);
    card.dataset.scheduledTargets=name==='role' ? JSON.stringify(targets) : original;
    trigger.click();await paint();
    const checkFooter=step=>{
     const box=rect(dialog),save=rect(find('[data-move-submit]')),cancel=rect(find('[data-move-cancel]'));
     for(const button of [save,cancel]){
      if(!button.height || button.top<box.top || button.bottom>box.bottom || button.left<0 || button.right>width)
       failures.push(step+' hides an action');
     }
     if(name==='Next') return;
     const footer=rect(dialog.querySelector('.move-footer'));
     const rows=[...dialog.querySelectorAll('.move-choice')].map(rect);
     if(rows.some(row=>row.width && row.height && (footer.left>row.left || footer.right<row.right)))
      failures.push(step+' block is narrower than a row');
     let edge=Math.min(save.top,cancel.top);
     for(const [selector,part] of [['[data-move-error]','error'],['[data-move-hint]','Save note']]){
      const node=find(selector),text=rect(node);
      if(node.hidden && part==='error') continue;
      const center=document.elementFromPoint(text.x+text.width/2,text.y+text.height/2);
      if(!text.height || text.left<box.left || text.right>box.right || text.top<box.top ||
         text.bottom>edge || !node.contains(center)) failures.push(step+' hides the '+part);
      edge=text.top;
     }
    };
    const checkVisible=step=>{
     const box=rect(dialog),title=rect(find('#move-title'));
     const buttons=[...dialog.querySelectorAll('[data-page-window-actions] button')].map(rect).filter(b=>b.width && b.height);
     if(!dialog.open || !title.height || !buttons.length) throw Error(step+' missing window, title or buttons');
     if(buttons.some(b=>b.left<title.right && b.right>title.left && b.top<title.bottom && b.bottom>title.top))
      failures.push(step+' page buttons cover the title');
     if(box.bottom>height-8+0.01) failures.push(step+' window exceeds the view');
     checkFooter(step);
     const limit=dialog.style.getPropertyValue('--page-window-top');
     if(width===1440 && limit) failures.push(step+' has a top limit');
     const bottom=Math.max(...buttons.map(b=>b.bottom));
     if(width===390 && (!limit || box.top<bottom)) failures.push(step+' starts above the buttons');
     return box;
    };
    const box=checkVisible(label);
    if(width===390 && name==='role' && dialog.scrollHeight<=dialog.clientHeight)
     failures.push(label+' must scroll');
    if(width===1440){
     const anchor=rect(trigger);
     const x=name==='Next' ? anchor.left : (document.documentElement.clientWidth-box.width)/2;
     const y=name==='Next' ? Math.min(anchor.bottom+4,height-8-box.height) : (height-box.height)/2;
     if(Math.abs(box.x-x)>.01 || Math.abs(box.y-y)>.01) failures.push(label+' changed position '+[x,y]);
     if(name==='Next' ? box.width!==330 : Math.abs(box.height-parseFloat(dialog.style.height))>.01)
      failures.push(label+' changed size');
    }
    const place=()=>[dialog,find('[data-move-submit]'),find('[data-move-cancel]')].map(node=>{
     const r=rect(node);return [r.x,r.y,r.width,r.height];
    }).join();
    const start=place(), hintTop=rect(find('[data-move-hint]')).top;
    const check=async change=>{
     await paint();
     checkVisible(label+' '+change);
     if(name==='Next') return;
     if(rect(find('[data-move-hint]')).top!==hintTop) failures.push(label+' '+change+' moves the Save note');
     if(place()!==start) failures.push(label+' '+change+' moves the window or actions '+start+' to '+place());
    };
    if(name==='role'){
     const model=find('[data-pilot-model]');
     model.value='opus';model.dispatchEvent(new Event('input',{bubbles:true}));
     model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
     await check('model');
     const effort=find('[data-pilot-effort]');
     effort.value='medium';effort.dispatchEvent(new Event('change',{bubbles:true}));await check('effort');
    }
    find('[name=target][value=claude2]').click();await check('account');
    find('[name=when][value=now]').click();await check('time');
    if(width===390 && name==='role'){
     const error=find('[data-move-error]');
     error.textContent='The settings were not saved.';error.hidden=false;
     for(const fraction of [0,.5,1]){
      dialog.scrollTop=fraction*(dialog.scrollHeight-dialog.clientHeight);await paint();
      checkFooter(label+' scroll '+fraction);
     }
     if(rect(find('[data-move-preview]')).bottom>rect(find('[data-move-instructions]')).top+1)
      failures.push(label+' cannot scroll the preview above the note');
     error.hidden=true;error.textContent='';dialog.scrollTop=0;
    }
    find('[data-move-cancel]').click();await paint();
   }
   if(width===390){
    for(const [selector,windowSelector] of [
     ['[data-next-button][data-move-group=workers]','[data-move-dialog]'],
     ['[data-color-key="account.claude1"]','[data-color-picker]']]){
     const trigger=find(selector), popup=find(windowSelector);
     trigger.scrollIntoView();await paint();
     trigger.click();await paint();
     const limit=parseFloat(popup.style.getPropertyValue('--page-window-top'));
     if(!popup.open || !limit || rect(popup).top<limit) failures.push(windowSelector+' overlaps the buttons');
     popup.querySelector('[data-move-cancel],[data-color-cancel]').click();scrollTo(0,0);await paint();
    }
   }
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertEqual(firefox_probe_results(markup.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_worker_move_keeps_the_buttons_in_place_across_models(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[];
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'), field=selector=>dialog.querySelector(selector);
 const pick=async words=>{
  const model=field('[data-pilot-model]');
  model.value=words;model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));await flush();
 };
 try{
  const card=document.querySelector('[data-scheduled-targets]');
  const targets=JSON.parse(card.dataset.scheduledTargets).filter(([name])=>name!=='codex3');
  for(const label of ['claude4','claude5','claude6','claude7']){
   targets.push([label,...targets.find(([name])=>name==='claude1').slice(1)]);
   claudeCapacity.push({label,left:'50.0%',picked:false});
  }
  card.dataset.scheduledTargets=JSON.stringify(targets);
  window.addEventListener('error',event=>failures.push(event.message));
  window.addEventListener('unhandledrejection',event=>failures.push(String(event.reason)));
  const worker=members.find(member=>member.id==='worker-1');
  members.push({...worker,id:'unit-1',name:'gomez',sessionName:'gomez',role:'unit',group:'units'});
  previewFields={actual_account:'codex1'};
  releaseMoveData();await flush();
  frameElement.style.width='1440px';
  for(const [font,height] of [['',1000],['',800],['"DejaVu Sans", sans-serif',1000],['"DejaVu Sans", sans-serif',800]]){
   dialog.style.fontFamily=font;frameElement.style.height=height+'px';await flush();
   document.querySelector('[data-pilot-role=impl] [data-move-profile-entry=role]').click();await flush();
   let sessionsTop;
   const measure=count=>{
    const box=dialog.getBoundingClientRect(), save=field('[data-move-submit]').getBoundingClientRect();
    const cancel=field('[data-move-cancel]').getBoundingClientRect(), hint=field('[data-move-hint]').getBoundingClientRect();
    const accounts=field('[data-move-accounts]');
    const top=selector=>field(selector).getBoundingClientRect().top;
    const position=[box.top,box.height,save.x,save.y,cancel.x,cancel.y,
     ...['[data-pilot-model]','[data-pilot-effort]','[data-move-accounts]','[data-move-when]'].map(top)].join();
    const sessions=field('.move-preview-status');
    if(sessions.getClientRects().length){
     const place=top('.move-preview-status');
     if(place!==(sessionsTop??=place)) failures.push(height+' px The sessions line moves from '+sessionsTop+' to '+place);
    }
    if(dialog.querySelectorAll('[name=target]').length!==count) failures.push('Wrong account count.');
    if(dialog.scrollHeight>dialog.clientHeight || accounts.scrollHeight>accounts.clientHeight) failures.push('Scroll bar.');
    if(!hint.height || hint.top<box.top || hint.bottom>save.top || save.bottom>box.bottom) failures.push('Hidden hint or Save.');
    return position;
   };
   const start=measure(2), hintTop=field('[data-move-hint]').getBoundingClientRect().top;
   await pick('opus');
   const claude=measure(7);
   if(claude!==start) failures.push(height+' px Claude layout '+claude+' differs from '+start);
   if(field('[data-move-hint]').getBoundingClientRect().top!==hintTop) failures.push(height+' px The model moves the text above Save.');
   if(field('[data-move-hint]').textContent!=='Choose an account that can run this model.') failures.push('Wrong hint.');
   field('[name=target][value=claude2]').click();await flush();
   if(measure(7)!==start) failures.push('The account changes the layout.');
   const effort=field('[data-pilot-effort]');
   effort.value='medium';effort.dispatchEvent(new Event('change',{bubbles:true}));await flush();
   if(measure(7)!==start) failures.push('The effort changes the layout.');
   field('[name=when][value=percent]').click();await flush();
   if(measure(7)!==start) failures.push('The time changes the layout.');
   await pick('sol');
   const codex=measure(2);
   if(codex!==start) failures.push(height+' px Codex layout '+codex+' differs from '+start);
   field('[data-move-cancel]').click();
   for(const id of ['worker-1','unit-1']){
    document.querySelector('[data-profile-member='+id+'] [data-move-profile-entry=change]').click();await flush();
    const layout=count=>{
     const box=dialog.getBoundingClientRect(), save=field('[data-move-submit]').getBoundingClientRect();
     const cancel=field('[data-move-cancel]').getBoundingClientRect();
     if(!dialog.open || dialog.querySelectorAll('[name=target]').length!==count) failures.push(id+' has the wrong account count.');
     if(dialog.scrollHeight>dialog.clientHeight) failures.push(id+' has a scroll bar at '+height+' px.');
     return [box.x,box.y,box.width,box.height,save.x,save.y,cancel.x,cancel.y].join();
    };
    const count=id==='worker-1' ? 2 : 3, initial=layout(count);
    changeStart='now';
    await pick('opus');
    if(layout(7)!==initial || field('[data-move-when]').hidden || !field('[data-move-task-note]').hidden)
     failures.push(id+' changes the layout or hides When for an immediate start.');
    changeStart='next task';
    field('[name=target][value=claude2]').click();await flush();
    if(id==='worker-1' && (!field('[data-move-when]').hidden || field('[data-move-task-note]').hidden))
     failures.push('The worker must show only the next task note.');
    if(layout(7)!==initial) failures.push(id+' moves after the account preview.');
    effort.value='medium';effort.dispatchEvent(new Event('change',{bubbles:true}));await flush();
    if(layout(7)!==initial) failures.push(id+' moves after the effort change.');
    await pick('sol');
    if(layout(count)!==initial) failures.push(id+' moves after the return to Codex.');
    field('[data-move-cancel]').click();
    changeStart='now';
   }
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(normal=True, include_workers_choice=True, all_targets=True, delay_move_data=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_move_aligns_when_rows_and_selected_backgrounds(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[];
 try{
  frameElement.style.width='1440px';
  document.querySelector('[data-profile-resets]').dataset.profileResets=JSON.stringify(
   Object.fromEntries(['claude1','claude2','codex1'].map(name=>[name,['reset','Mon 12-28 13:00 +07']])));
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  document.querySelector('[data-pilot-role=producer] [data-move-profile-entry=role]').click();
  const dialog=document.querySelector('[data-move-dialog]'), field=selector=>dialog.querySelector(selector);
  const radios=[...dialog.querySelectorAll('[name=when]')];
  const left=node=>node.getBoundingClientRect().left;
  const range=document.createRange();
  range.selectNode(radios[0].nextSibling);
  const starts=[left(range),left(radios[1].nextElementSibling),left(field('.move-when')),left(field('.move-measures'))];
  if(new Set(radios.map(left)).size!==1) failures.push('Radio positions '+radios.map(left));
  if(new Set(starts).size!==1) failures.push('Text positions '+starts);
  const heights=radios.slice(0,2).map(radio=>radio.closest('.move-choice').offsetHeight);
  if(new Set(heights).size!==1) failures.push('The reset time uses a second line '+heights+' '+radios[1].closest('.move-choice').textContent);
  dialog.style.fontFamily='"DejaVu Sans", sans-serif';
  if(new Set(radios.slice(0,2).map(radio=>radio.closest('.move-choice').offsetHeight)).size!==1) failures.push('The reset time uses a second line in a wide font.');
  dialog.style.fontFamily='';
  const head=field('.move-head').getBoundingClientRect();
  for(const name of ['target','when']){
   const row=field('[name='+name+']:checked').closest('.move-choice').getBoundingClientRect();
   if(row.left!==head.left-8 || row.right!==head.right+8) failures.push(name+' edges '+[row.left,row.right]);
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(normal=True, include_workers_choice=True, all_targets=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_a_new_page_shows_a_scheduled_move_that_still_waits(self) -> None:
        waiting = r"""<script>
let store;
Object.defineProperty(window,'saveOutbox',{get:()=>store,set(outbox){
 store=outbox;
 // An earlier page left these saves.
 for(const role of ['producer','showrunner']) store.start('left-'+role,location.pathname,
  new Headers({'Content-Type':'application/json'}),JSON.stringify({action:'submit',scope:{role},
   target:{profile:'claude:opus:high',account:'claude1'},preview_id:'p',request_id:'timed-'+role,
   when:{source:'claude3',percent:7,measure:'all-models'}}),'Accounts','Save',undefined,undefined,undefined,undefined,true);
}});
</script>"""
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const mark=role=>document.querySelector('[data-pilot-role='+role+'] [data-move-member-mark]')?.textContent;
 try{
  releaseMoveData();await flush();await flush();
  check(submits.length===2 && mark('producer')==='Saving' && mark('showrunner')==='Saving','Show the saves that wait.');
  answers['timed-producer'](Response.json({state:'refused',reason:'the account is full',short_reason:'The account is full.'},{status:409}));
  answers['timed-showrunner'](Response.json({state:'scheduled'}));
  await flush();await flush();
  check(mark('producer')==='Not moved: The account is full.','The row shows the reason of the server.');
  check(mark('showrunner')===undefined && submits.length===2,'A saved move leaves the row.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        hold = """<script>
const answers={}, fixtureFetch=window.fetch;
window.fetch=(path,options)=>{
 const request=options?.body?.startsWith?.('{') && JSON.parse(options.body);
 if(!request?.when) return fixtureFetch(path,options);
 submits.push(request);
 return new Promise(resolve=>{answers[request.request_id]=resolve;});
};
</script>"""
        page = self.pilot_form_fixture(normal=True, include_workers_choice=True, all_targets=True, delay_move_data=True)
        first, last = page.split("</script>", 1)
        page = first + "</script>" + hold + waiting + last
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_a_new_page_shows_one_time_a_refusal_that_a_different_page_got(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=JSON.parse(sessionStorage.failures ?? '[]'),check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const mark=()=>document.querySelector('[data-pilot-role=producer] [data-move-member-mark]')?.textContent;
 const visit=Number(sessionStorage.visit ?? 0);
 try{
  releaseMoveData();await flush();await flush();
  if(visit===0){
   // This send has no row on the page, as a send from a different page.
   const entry=saveOutbox.start('left',location.pathname,new Headers({'Content-Type':'application/json'}),
    JSON.stringify({action:'submit',scope:{role:'producer'},target:{profile:'claude:opus:high',account:'claude1'},
     preview_id:'p',request_id:'timed',when:{source:'claude3',percent:7,measure:'all-models'}}),
    'Accounts','Save',undefined,undefined,undefined,undefined,true);
   await saveOutbox.send(entry);
   check(mark()===undefined,'The first page does not show the refusal.');
  }else if(visit===1) check(mark()==='Not moved: The account is full.','The next page shows the reason: '+mark());
  else check(mark()===undefined,'A later page does not show it again: '+mark());
 }catch(error){failures.push(String(error));}
 if(visit<2){
  sessionStorage.failures=JSON.stringify(failures);sessionStorage.visit=visit+1;location.reload();return;
 }
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        refuse = """<script>
const fixtureFetch=window.fetch;
window.fetch=(path,options)=>options?.body?.startsWith?.('{') && JSON.parse(options.body).when
 ? Promise.resolve(Response.json({state:'refused',reason:'The account is full.'},{status:409}))
 : fixtureFetch(path,options);
</script>"""
        page = self.pilot_form_fixture(normal=True, include_workers_choice=True, all_targets=True, delay_move_data=True)
        first, last = page.split("</script>", 1)
        page = first + "</script>" + refuse + last
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_queued_profile_row_shows_the_pending_reason(self) -> None:
        probe = r"""<script>
(async()=>{
 queuedProfiles.push({id:'queued-fixture',role:'unit',family:'codex',model:'sol',effort:'high',
  to:'codex2',when:{reset:'fixture-reset'},started:true,outcome:'',reason:'codex2: waiting for quota after the reset'});
 releaseMoveData();
 await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const row=document.querySelector('[data-queued-profile-rows] li');
 const valid=row?.textContent.includes(queuedProfiles[0].reason) && !row.querySelector('[data-cancel-profile-next]');
 await realFetch('/results',{method:'POST',body:JSON.stringify(valid ? [] : ['The pending reason is missing.'])});
})();
</script>"""
        page = self.pilot_form_fixture(delay_move_data=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_pilot_preview_lists_live_members_of_the_role(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'),field=selector=>dialog.querySelector(selector);
 try{
  await flush();
  document.querySelector('[data-pilot-role=showrunner] [data-move-profile-entry]').click();await flush();
  const names=()=>[...field('[data-move-preview-rows]').children].map(row=>row.firstChild.textContent);
  check(names().join(',')==='i1716-fixture-showrunner,live-showrunner · live member',
   'The preview lists the test and live members.');
  field('[name=target][value=codex1]').click();await flush();
  check(names().join(',')==='i1716-fixture-showrunner,live-showrunner · live member',
   'The live member stays in the preview after a destination is selected.');
  field('[data-move-submit]').click();await flush();
  check(!dialog.open && submits.length===1 && submits[0].scope.role==='showrunner' && !accountPosts.length,
   'Save uses the test profile request.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(mixed_showrunners=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_live_role_move_keeps_the_test_scope(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'),field=selector=>dialog.querySelector(selector);
 try{
  await flush();
  document.querySelector('[data-pilot-role=showrunner] [data-move-profile-entry]').click();
  const choices=[...field('[data-move-when]').querySelectorAll('input[name=when]')]
   .filter(row=>!row.closest('.move-choice').hidden).map(row=>row.value);
  check(choices.join(',')==='now','Role Move uses the scoped account controls.');
  field('[name=target][value=claude2]').click();await flush();
  check(requests.at(-1)?.scope.role==='showrunner' && requests.at(-1)?.target.account==='claude2',
   'Role Move previews the scoped account request.');
  field('[data-move-submit]').click();await flush();
  check(!accountPosts.length,'Role Move sends no live account request.');
  if(dialog.open) field('[data-move-cancel]').click();
  document.querySelector('[data-next-button][data-move-group=showrunners]').click();
  check(dialog.open && !dialog.hasAttribute('data-profile-mode'),'Next opens the existing account form.');
  field('[name=target][value=claude2]').click();field('[name=when][value=now]').click();
  field('[data-move-submit]').click();await flush();
  check(!dialog.open && JSON.stringify(accountPosts.at(-1))===JSON.stringify({group:'showrunners',move_now:'claude2'}),
   'Next submits the existing account request.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(live_showrunner=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_worker_role_preview_lists_only_its_live_members(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[];
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 try{
  await flush();
  document.querySelector('[data-pilot-role=impl] [data-move-profile-entry]').click();await flush();
  const live=[...document.querySelectorAll('[data-move-preview-rows] [data-move-live-member]')];
  if(live.map(row=>row.textContent).join(',')!=='live-impl · live member')
   failures.push('The preview lists the live implementation worker.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(live_workers=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_empty_pilot_roster_keeps_next_on_the_account_form(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[];
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 try{
  const dialog=document.querySelector('[data-move-dialog]'),field=selector=>dialog.querySelector(selector);
  const next=document.querySelector('[data-next-button][data-move-group=units]');
  next.click();
  if(!dialog.open || dialog.hasAttribute('data-profile-mode'))
   failures.push('Next opens the account form before pilot data loads.');
  field('[name=target][value=claude2]').click();field('[name=when][value=now]').click();
  field('[data-move-submit]').click();await accountSaveEnd();await flush();
  if(dialog.open || JSON.stringify(accountPosts.at(-1))!==JSON.stringify({group:'units',move_now:'claude2'}) || requests.length)
   failures.push('Next sends the account request.');
  releaseMoveData();await flush();
  const move=document.querySelector('[data-pilot-role=unit] [data-move-profile-entry]');
  move.click();await flush();
  if(!dialog.open || !dialog.hasAttribute('data-profile-mode'))
   failures.push('Role Move opens the profile form.');
  if(field('[data-pilot-model]').value!=='claude-opus-5-5')
   failures.push('Role Move shows the current model.');
  if(field('[data-move-preview-rows]').childElementCount)
   failures.push('Role Move has an empty preview.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(empty_units=True, delay_move_data=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_reopen_after_a_family_switch_reads_the_new_profile(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'),field=selector=>dialog.querySelector(selector);
 const next=()=>document.querySelector('[data-next-button][data-move-group=units]');
 try{
  await flush();
  next().click();
  check(field('[data-pilot-model]').value==='claude-opus-5-5','Open with the original Claude profile.');
  field('[name=target][value=codex1]').click();await flush();
  updateRoleDefault=true;
  moveDataGate=new Promise(resolve=>{releaseMoveData=resolve;});
  field('[data-move-submit]').click();await flush();
  check(!dialog.open && submits.length===1,'Save completes the family switch.');
  next().click();await flush();
  check(!dialog.open,'Next waits for the updated profile.');
  releaseMoveData();await flush();
  check(dialog.open && field('[data-pilot-model]').value==='gpt-6.2-astra',
   'Next opens with the new Codex profile.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture()
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_live_next_does_not_wait_for_pilot_data(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[], check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]');
 const field=selector=>dialog.querySelector(selector);
 const next=group=>document.querySelector('[data-next-button][data-move-group='+group+']');
 // Hold each reply past two frames, as a slow machine does.
 const save=async()=>{
  holdAccountReply();
  field('[data-move-submit]').click();
  const ended=accountSaveEnd();await flush();releaseAccountReply();await ended;
 };
 try{
  for(const failed of [false,true]){
   for(const group of ['showrunners','workers']){
    next(group).click();
    check(dialog.open && !dialog.hasAttribute('data-profile-mode') &&
     field('#move-title').textContent==='Next move of '+group,'Live Next opens the account form at once.');
    field('[name=target][value=claude2]').click();field('[name=when][value=now]').click();
    await save();
    check(!dialog.open && JSON.stringify(accountPosts.at(-1))===JSON.stringify({group,move_now:'claude2'}) &&
     !requests.length,'Live Next uses the existing account request.');
   }
   if(!failed){
    failMoveData=true;releaseMoveData();await flush();
    next('units').click();await flush();
    const error=field('[data-move-error]');
    check(dialog.open && !error.hidden && error.textContent==='The Accounts move data could not be read.',
     'The dialog shows the pilot read error.');
    field('[name=target][value=claude2]').click();field('[name=when][value=now]').click();
    await save();
    check(!dialog.open && accountPosts.at(-1)?.group==='units' && accountPosts.at(-1)?.move_now==='claude2' &&
     !requests.length,'The account controls still save the move.');
   }
  }
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(include_workers_choice=True, delay_move_data=True, mixed_showrunners=True)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_served_profile_dialog_uses_the_shared_account_frame(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[], check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'), find=selector=>document.querySelector(selector);
 const field=selector=>dialog.querySelector(selector), visible=node=>Boolean(node?.getClientRects().length);
 const model=field('[data-pilot-model]'), submit=field('[data-move-submit]');
 const cancel=field('[data-move-cancel]'), title=field('#move-title'), preview=field('[data-move-preview]');
 const change=(select,value)=>{select.value=value;select.dispatchEvent(new Event('change',{bubbles:true}));};
 const key=(input,key)=>input.dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
 const search=query=>{model.focus();model.value=query;model.dispatchEvent(new Event('input',{bubbles:true}));};
 const choose=query=>{search(query);key(model,'ArrowDown');key(model,'Enter');};
 const accountChoices=()=>[...dialog.querySelectorAll('[name=target]')].map(row=>row.value);
 const openRole=()=>find('[data-pilot-role=unit] [data-move-profile-entry]');
 const openNext=()=>find('[data-next-button][data-move-group=units]');
 const when=value=>field('[name=when][value='+value+']');
 const form=dialog.querySelector('form');
 const percent=field('[name=percent]');
 const measure=value=>field('[name=measure][value='+value+']');
 const timingNote=field('[data-profile-timing]');
 const luminance=color=>{
  const channels=color.match(/[\d.]+/g).slice(0,3).map(value=>Number(value)/255)
   .map(value=>value<=0.04045 ? value/12.92 : ((value+0.055)/1.055)**2.4);
  return 0.2126*channels[0]+0.7152*channels[1]+0.0722*channels[2];
 };
 const everyWhen=()=>[when('now'),when('reset'),when('percent'),percent,measure('all-models'),measure('fable')]
  .every(input=>visible(input) && !input.matches(':disabled')) && !visible(timingNote);
 try{
  await flush();
  openNext().click();await flush();
  check(!dialog.open && !openRole(),'Next waits for the pilot roster.');
  releaseMoveData();await flush();
  check(dialog.open && visible(model) && title.textContent==='Move units' && openRole(),
   'An early Next opens the pilot form when the roster arrives.');
  cancel.click();
  const baseline=openNext().outerHTML;
  for(const [launch,timing,fields] of [
   [openNext,'now',{group:'units',move_now:'claude2'}],
   [openRole,'percent',{group:'units',to:'claude2',percent:'7',measure:'all-models'}],
   [openNext,'percent',{group:'units',to:'claude2',percent:'7',measure:'fable'}],
   [openRole,'reset',{group:'units',to:'claude2',reset:RESET}],
   [openNext,'clear',{group:'units',clear:'first'}],
  ]){
   launch().click();
   check(dialog.open && dialog.querySelector('form')===form && dialog.hasAttribute('data-profile-mode') &&
    submit.textContent==='Save' && title.textContent==='Move units' && visible(model) &&
    model.value==='claude-opus-5-5' &&
    field('[data-pilot-effort]').value==='high','Next and Move open the same form.');
   check([when('now'),when('reset'),when('percent'),percent,measure('all-models'),measure('fable')]
    .every(input=>visible(input) && !input.matches(':disabled')) && !visible(timingNote),
    'An unchanged profile keeps every timing choice available.');
   check(visible(preview) && preview.querySelectorAll('[data-move-member-id]').length===14,
    'An unchanged group form lists its pilot members.');
   if(timing==='clear') field('[name=target][value=""]').click();
   else {
    field('[name=target][value=claude2]').click();
    percent.value='7';
    if(fields.measure) measure(fields.measure).click();
    when(timing).click();
   }
   submit.click();await flush();
   for(const end=performance.now()+5000;form.hasAttribute('aria-busy') && performance.now()<end;) await flush();
   check(JSON.stringify(accountPosts.at(-1))===JSON.stringify(fields),'The '+timing+' fields match the account form.');
   check(!dialog.open,'The '+timing+' save closes the form.');
   if(dialog.open) cancel.click();
  }
  check(openNext().outerHTML===baseline && !requests.length,
   'The account form uses no profile requests.');
  const open=openRole();open.focus();open.click();
  check(dialog.open && title.textContent==='Move units' &&
   model.value==='claude-opus-5-5' && visible(field('[data-move-accounts]')) &&
   visible(field('[data-move-when]')) && when('percent').checked && field('[name=target]:checked').value==='claude2',
   'Role Move opens the form with the saved account and timing.');
  check(accountChoices().join(',')==='claude1,claude2,claude3,codex1,codex2,codex3,' &&
   field('[name=target][value=""]').closest('label').textContent.trim()==='No next move',
   'Role Move lists the current account and can clear the next move.');
  const priorTheme=document.documentElement.dataset.theme;
  cancel.focus({preventScroll:true});
  for(const name of ['light','dark','contrast']){
   document.documentElement.dataset.theme=name;
   const card=luminance(getComputedStyle(dialog).backgroundColor);
   const style=getComputedStyle(submit), edge=luminance(style.borderTopColor);
   check(document.activeElement!==submit && parseFloat(style.borderTopWidth)>0 &&
    (Math.max(edge,card)+0.05)/(Math.min(edge,card)+0.05)>=3,
    'The unfocused Save border meets 3:1 contrast in the '+name+' theme.');
  }
  if(priorTheme===undefined) delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme=priorTheme;
  key(dialog,'Escape');await flush();
  check(!dialog.open && !requests.length && document.activeElement===openRole(),
   'Cancel restores the Move button without a profile request.');
  openRole().click();
  delayPreview=true;
  choose('snt46');choose('op55');choose('sont');
  check(model.value==='claude-sonnet-4-6' && !submit.disabled,'Fuzzy search accepts partial model names on the keyboard.');
  previews[1]();await flush();previews[0]();await flush();delayPreview=false;
  check(everyWhen(),'A model change offers every timing choice.');
  check(!submit.disabled && !preview.hidden && field('[data-move-preview-count]').textContent==='14 members move',
   'A late preview has no effect on the selected profile.');
  check(field('[data-move-preview-rows]').scrollHeight>field('[data-move-preview-rows]').clientHeight &&
   visible(field('[data-move-scroll-cue]')),'The member list scrolls and shows its cue.');
  frameElement.style.width='390px';frameElement.style.height='490px';await flush();
  check(submit.getBoundingClientRect().bottom<=innerHeight,'The footer stays visible in a narrow viewport.');
  check(visible(field('[data-move-accounts]')) && requests.at(-1).target.account==='claude2',
   'A model change keeps the capacity list and includes the chosen account.');
  choose('g62sl');await flush();
  check(everyWhen(),'A family change offers every timing choice.');
  const quotas=[...dialog.querySelectorAll('[data-move-choices] .move-all')].map(row=>row.textContent);
  check(accountChoices().join(',')==='claude1,claude2,claude3,codex1,codex2,codex3' &&
   quotas.join(',')==='60.0%,60.0%,60.0%,74.0%,42.0%,0.0%' &&
   !field('[name=target]:checked') && submit.disabled,
   'The form keeps all accounts and clears an incompatible selection.');
  const capacityField=field('[data-move-accounts]');
  check(capacityField.scrollWidth===capacityField.clientWidth,'The capacity list fits the dialog width.');
  field('[name=target][value=codex2]').click();await flush();
  check(!submit.disabled && requests.at(-1).scope.role==='unit' && requests.at(-1).target.account==='codex2',
   'The role preview binds the chosen account.');
  choose('g62astra');await flush();choose('g62sl');await flush();
  check(field('[name=target]:checked')?.value==='codex2','An eligible manual choice stays selected.');
  key(dialog,'Escape');await flush();
  check(!submits.length && !dialog.open && document.activeElement===openRole(),'Cancel restores focus without a submit.');
  openNext().click();
  field('[name=target][value=claude3]').click();
  percent.value='37';measure('fable').click();
  change(field('[data-pilot-effort]'),'medium');await flush();
  check(everyWhen() && requests.at(-1).target.profile==='claude:opus:medium',
   'An effort change from Next offers every timing choice.');
  change(field('[data-pilot-effort]'),'high');await flush();
  check(visible(when('reset')) && visible(when('percent')) && !visible(timingNote),
   'Restoring the profile restores the timing choices.');
  check(field('[name=target]:checked')?.value==='claude3' && when('percent').checked &&
   percent.value==='37' && measure('fable').checked,'Restoring the profile keeps unsaved account and quota choices.');
  field('[name=target][value=claude2]').click();when('reset').click();
  change(field('[data-pilot-effort]'),'medium');await flush();
  change(field('[data-pilot-effort]'),'high');await flush();
  check(field('[name=target]:checked')?.value==='claude2' && when('reset').checked,
   'Restoring the profile keeps the unsaved reset choice.');
  cancel.click();

  find('[data-role-toggle=unit]').click();
  const memberMove=id=>find('[data-move-selected-member="'+id+'"][data-move-profile-entry=change]');
  check(find('[data-profile-member=test-unit-0] th').textContent===find('[data-profile-member=test-unit-1] th').textContent &&
   memberMove('test-unit-0').dataset.moveSelectedMember!==memberMove('test-unit-1').dataset.moveSelectedMember,
   'Member lines distinguish equal names by member ID.');
  check(!find('[data-move-override-picker],[data-move-add-override],[data-move-member],[data-move-profile]'),
   'The form has no separate override controls.');
  const beforeMember=requests.length;
  memberMove('test-unit-1').click();submit.click();
  check(!dialog.open && requests.length===beforeMember,'Save sends no request for an unchanged member.');
  memberMove('test-unit-1').click();
  const keepAccount=field('[name=target][value=""]');
  check(accountChoices().join(',')==='claude1,claude2,claude3,codex1,codex2,codex3,' &&
   keepAccount?.closest('label').textContent.trim()==='Keep current account',
   'Member Move offers Keep current account.');
  keepAccount?.click();choose('sonnt');await flush();
  check(title.textContent==='Move report' && !submit.disabled && requests.at(-1).scope.member==='test-unit-1' &&
   requests.at(-1).target.account==='claude1','Member Move previews the chosen profile and current account.');
  submitReply=Response.json({state:'refused',reason:'The account is full.'},{status:409});submit.click();await flush();
  await flush();
  const refused=find('[data-profile-member=test-unit-1] button[data-move-member-mark]');
  check(!dialog.open && refused?.textContent==='Not moved: The account is full.','The row shows a refused move.');
  refused.click();choose('sonnt');await flush();
  delaySubmit=true;submit.click();submit.click();
  check(submits.length===2 && JSON.stringify(submits[0].target)===JSON.stringify(submits[1].target) &&
   submits[0].request_id!==submits[1].request_id,'A second Save sends one new request.');
  respondSubmit();delaySubmit=false;await flush();await flush();
  const override=find('[data-profile-override]');
  check(!dialog.open && override?.dataset.profileMember==='test-unit-1' &&
   override.textContent.includes('claude-sonnet-4-6') && document.activeElement===memberMove('test-unit-1'),
   'Save reads the new override under the role and restores focus.');
  check(roles.find(role=>role.role==='unit').profile==='claude:opus:high' && !members[0].override,
   'A member change keeps the role default and the other member.');

  find('[data-role-toggle=impl]').click();
  memberMove('test-worker').click();
  choose('fbl51');await flush();
  check(accountChoices().join(',')==='claude1,claude2,claude3,codex1,codex2,codex3,' &&
   [...dialog.querySelectorAll('[name=target]:enabled')].map(input=>input.value).join(',')==='claude2' &&
   field('[data-move-accounts]').innerText.includes('68.0%') &&
   field('[data-move-accounts]').innerText.includes('Fable'),'Fable enables only the account with Fable capacity.');
  cancel.click();

  const workers=find('[data-next-button][data-move-group=workers]');
  const posts=accountPosts.length, profileRequests=requests.length;
  workers.click();
  check(dialog.open && !dialog.hasAttribute('data-shared-move') && !dialog.hasAttribute('data-profile-mode') &&
   !visible(model) && title.textContent==='Next move of workers','The workers line uses its next-choice controls.');
  check(accountChoices().join(',')==='claude1,claude2,claude3,codex2,codex3,' && field('[name=target]:checked')?.value==='claude2',
   'The workers line offers both families and selects the legacy Claude account.');
  submit.click();
  check(!dialog.open && accountPosts.length===posts,'Save preserves the unchanged legacy choice.');
  workers.click();
  field('[name=target][value=codex2]').click();when('now').click();
  submit.click();await accountSaveEnd();await flush();
  check(accountPosts.length===posts+1 && accountPosts.at(-1).group==='workers' &&
   accountPosts.at(-1).move_now==='codex2' && requests.length===profileRequests,
   'Move now sends the workers account request.');

  const note=field('[data-move-capacity-note]');
  delete capacity['claude:sonnet'];
  openRole().click();choose('sonnt');await flush();
  check(visible(note) && note.textContent==='No account has capacity for this model.',
   'A profile change shows its capacity notice.');
  cancel.click();openNext().click();
  check(!visible(note) && !note.textContent,'Next clears the previous capacity notice.');
  cancel.click();

  const worker=members.find(member=>member.id==='test-worker');
  const overridden={...worker,id:'codex-override',name:'Codex override',account:'codex2',
   profile:'codex:astra:xhigh',override:true};
  const otherFamily={...worker,id:'claude-override',name:'Claude override',account:'claude2',
   family:'claude',profile:'claude:opus:high',override:true};
  members.push(overridden,otherFamily);
  const openWorkerRole=()=>find('[data-pilot-role=impl] [data-move-profile-entry]').click();
  openWorkerRole();await flush();
  const workerPreview=requests.at(-1);
  const workerRows=[...preview.querySelectorAll('[data-move-member-id]')].map(row=>row.dataset.moveMemberId);
  check(workerPreview.scope.role==='impl' && Object.keys(workerPreview.target).join(',')==='account' &&
   workerPreview.target.account==='codex1' && workerRows.join(',')==='test-worker,codex-override' &&
   !submit.disabled,'The account preview includes the same-family override.');
  const retained=id=>preview.querySelector('[data-move-member-id="'+id+'"] p')?.textContent;
  check(field('[data-move-hint]').textContent==='Save moves 2 workers · implement to codex1 now.' &&
   retained('test-worker')==='Keeps Codex · gpt-6.2-sol · high' &&
   retained('codex-override')==='Keeps Codex · gpt-6.2-astra · xhigh',
   'The account summary names the account and each row keeps its profile.');
  submit.click();await flush();await flush();
  check(!dialog.open && submits.at(-1).request_id===workerPreview.request_id &&
   overridden.account==='codex1' && overridden.profile==='codex:astra:xhigh' && otherFamily.account==='claude2',
   'Save applies the preview and keeps each override profile.');
  const beforeNoChange=submits.length;
  openWorkerRole();await flush();
  check(requests.at(-1).action==='preview' && field('[data-move-hint]').textContent==='There are no changes to save.',
   'The controller preview detects an unchanged account for the role.');
  submit.click();
  check(!dialog.open && submits.length===beforeNoChange,'An unchanged account sends no move.');

  const unitRole=roles.find(role=>role.role==='unit');
  unitRole.profile='codex:sol:high';
  Object.assign(members[0],{profile:unitRole.profile,family:'codex',account:'codex1'});
  document.dispatchEvent(new Event('visibilitychange'));await flush();
  const beforeCodexPosts=accountPosts.length;
  for(const launch of [openNext,openRole]){
   launch().click();await flush();
   check(model.value==='gpt-6.2-sol' &&
    accountChoices().join(',')==='claude1,claude2,claude3,codex1,codex2,codex3' &&
    when('now').checked && !visible(when('percent')) && !visible(when('reset')) &&
    !visible(timingNote),'An unchanged Codex pilot keeps its account-only move.');
   field('[name=target][value=codex2]').click();await flush();
   check(requests.at(-1).scope.role==='unit' && JSON.stringify(requests.at(-1).target)==='{"account":"codex2"}' &&
    !submit.disabled,'An unchanged Codex pilot previews a scoped account move.');
   if(launch===openNext){submit.click();await flush();}
   else cancel.click();
  }
  check(accountPosts.length===beforeCodexPosts && submits.at(-1).scope.role==='unit' &&
   submits.at(-1).target.account==='codex2','A Codex pilot move uses the scoped submit request.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(duplicate_names=True, include_workers_choice=True,
                                       delay_move_data=True, all_targets=True)
        page = page.replace("</body>", probe + "</body>")
        reset = json.dumps((AT + timedelta(days=1)).isoformat())
        self.assertEqual(firefox_probe_results(page.replace("RESET", reset).encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_pilot_model_search_fits_the_next_dialog(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'),field=selector=>dialog.querySelector(selector);
 const next=group=>document.querySelector('[data-next-button][data-move-group='+group+']');
 const model=field('[data-pilot-model]'),effort=field('[data-pilot-effort]');
 const list=field('#move-model-options'),active=()=>list.querySelector('[aria-selected=true]');
 const key=key=>model.dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
 const search=query=>{model.value=query;model.dispatchEvent(new Event('input',{bubbles:true}));};
 try{
  frameElement.style.width='800px';frameElement.style.height='700px';
  await flush();
  next('showrunners').click();
  const nextWidth=dialog.getBoundingClientRect().width;
  check(dialog.open && Math.abs(nextWidth-330)<1,'The account Next dialog width is '+nextWidth+' px.');
  field('[data-move-cancel]').click();
  next('units').click();await flush();
  check(!field('[data-pilot-family]'),'The pilot has no Family field.');
  model.click();
  const names=[...list.children].map(row=>row.textContent);
  check(names.includes('claude-opus-5-5') && names.includes('gpt-6.2-sol'),
   'Model search offers both families.');
  search('opus');
  const match=new Range();
  match.selectNodeContents(active());
  check(new Set([...match.getClientRects()].map(rect=>rect.top)).size===1,
   'The Opus match fits on one line.');
  key('Escape');
  const [modelBox,effortBox]=[model,effort].map(input=>input.getBoundingClientRect());
  check(dialog.open && dialog.getBoundingClientRect().width>=340 &&
   dialog.scrollWidth===dialog.clientWidth,'The Move window is at least 340 px wide and has no scroll bar.');
  check(modelBox.top===effortBox.top && modelBox.right<effortBox.left,'The profile fields share one row.');
  const text=new Range();
  const nameWidth=Math.max(...[...field('[data-model-width]').children].map(name=>{
   text.selectNodeContents(name);return text.getBoundingClientRect().width;
  }));
  check(modelBox.width>=nameWidth+30 && modelBox.width<=nameWidth+35,
   'The Model field width is '+modelBox.width+' px for a '+nameWidth+' px name.');
  model.focus();search('g62sl');
  check(!list.hidden && list.children.length===1 && active()?.textContent==='gpt-6.2-sol' &&
   [...active().querySelectorAll('mark')].map(mark=>mark.textContent).join('')==='g62sl' &&
   model.getAttribute('aria-activedescendant')===active().id,'The list marks a fuzzy match.');
  search('gpt');
  check(list.children.length===2 && active()?.textContent==='gpt-6.2-astra','The first match is active.');
  key('ArrowDown');check(active()?.textContent==='gpt-6.2-sol','Arrow Down marks the next model.');
  key('ArrowUp');check(active()?.textContent==='gpt-6.2-astra','Arrow Up marks the previous model.');
  key('ArrowDown');key('Enter');
  check(list.hidden && model.value==='gpt-6.2-sol' && effort.value==='high','Enter selects the marked model.');
  search('astra');key('Escape');
  check(dialog.open && list.hidden && model.value==='gpt-6.2-sol' && effort.value==='high' &&
   model.getAttribute('aria-expanded')==='false' && !model.hasAttribute('aria-activedescendant'),
   'Escape closes the list and restores the selected model.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture()
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_pilot_account_selects_its_family_default(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'),field=selector=>dialog.querySelector(selector);
 const model=field('[data-pilot-model]'),effort=field('[data-pilot-effort]');
 const select=account=>field('[name=target][value='+account+']').click();
 try{
  await flush();
  document.querySelector('[data-next-button][data-move-group=units]').click();
  check(model.value==='claude-opus-5-5' && effort.value==='high','Next opens with the current Claude profile.');
  select('codex1');
  check(model.value==='gpt-6.2-astra' && effort.value==='xhigh','A Codex account selects its default profile.');
  select('codex2');
  check(model.value==='gpt-6.2-astra' && effort.value==='xhigh','A same-family account keeps the model and effort.');
  select('codex1');await flush();
  field('[data-move-submit]').click();await flush();
  check(!dialog.open && submits.length===1 && !accountPosts.length &&
   submits[0].target.profile==='codex:astra:xhigh' && submits[0].target.account==='codex1',
   'Save sends the default Codex profile and account without a manual model choice.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture()
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_pilot_model_disables_incompatible_accounts(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'),field=selector=>dialog.querySelector(selector);
 const model=field('[data-pilot-model]'),save=field('[data-move-submit]');
 const radios=()=>[...dialog.querySelectorAll('[name=target]')].filter(input=>input.value);
 const choose=query=>{
  model.value=query;model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
 };
 try{
  await flush();
  document.querySelector('[data-next-button][data-move-group=units]').click();
  choose('g62sl');
  check(radios().map(row=>row.value).join(',')==='claude1,claude2,claude3,codex1,codex2,codex3',
   'All six accounts stay visible.');
  check(radios().filter(row=>row.disabled).map(row=>row.value).join(',')==='claude1,claude2,claude3,codex3' &&
   radios().filter(row=>row.disabled).every(row=>getComputedStyle(row.closest('label')).opacity==='0.5'),
   'The form dims incompatible accounts and disables their radios.');
  field('[name=target][value=claude2]').click();
  check(!field('[name=target]:checked') && save.disabled && !requests.length,
   'The form clears an incompatible selection and blocks Save.');
  field('[name=target][value=codex2]').click();await flush();
  check(!save.disabled && JSON.stringify(requests.at(-1).target)==='{"profile":"codex:sol:high","account":"codex2"}',
   'A compatible account and the selected model form the request.');
  choose('g62astra');await flush();
  check(field('[name=target]:checked')?.value==='codex2','A compatible account stays selected.');
  choose('fbl51');await flush();
  check(radios().filter(row=>!row.disabled).map(row=>row.value).join(',')==='claude2' &&
   !field('[name=target]:checked') && save.disabled,'Fable checks capacity within the Claude family.');
  choose('opus');
  const effort=field('[data-pilot-effort]');
  effort.value='high';effort.dispatchEvent(new Event('change',{bubbles:true}));
  await flush();
  check(radios().filter(row=>row.disabled).map(row=>row.value).join(',')==='claude1',
   'The account form disables only the current account after restoring the profile.');
  field('[name=target][value=claude3]').click();field('[name=when][value=now]').click();
  save.click();await flush();
  check(!dialog.open && !submits.length && accountPosts.at(-1)?.move_now==='claude3',
   'Save uses the account request after restoring the current profile.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture()
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_pilot_move_without_model_edit_keeps_the_account_request(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'),field=selector=>dialog.querySelector(selector);
 try{
  await flush();
  document.querySelector('[data-next-button][data-move-group=units]').click();
  check(['claude2','claude3','codex1','codex2','codex3'].every(label=>
   !field('[name=target][value='+label+']').disabled),'The model does not disable any destination at open.');
  field('[name=target][value=claude3]').click();field('[name=when][value=now]').click();
  field('[data-move-submit]').click();await flush();
  check(!dialog.open && JSON.stringify(accountPosts.at(-1))==='{"group":"units","move_now":"claude3"}' &&
   !requests.length,'Save sends the existing account request when Model and Effort are untouched.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture()
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_changed_profile_submits_each_when_choice(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'), field=selector=>dialog.querySelector(selector);
 const profile='codex:sol:high';
 const summary='Save moves 14 units to Codex · gpt-6.2-sol · high · ';
 const reset=FIXTURE_RESET;
 const cases=[
  ['reset','all-models','codex3',{reset},' when codex3 resets.'],
  ['percent','all-models','codex3',{source:'claude1',percent:7,measure:'all-models'},' when claude1 has 7% left of all models.'],
  ['percent','fable','codex1',{source:'claude1',percent:7,measure:'fable'},' when claude1 has 7% left of Fable.'],
  ['now','all-models','codex1',undefined,' now.'],
 ];
 try{
  await flush();
  for(const [when,measure,account,expected,words] of cases){
   document.querySelector('[data-next-button][data-move-group=units]').click();
   const model=field('[data-pilot-model]');
   model.value='g62sl';model.dispatchEvent(new Event('input',{bubbles:true}));
   model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
   check(field('[name=target][value=codex3]').disabled,'Now disables the exhausted account.');
   const percent=field('[name=percent]');
   percent.value='7';
   field('[name=measure][value='+measure+']').click();
   field('[name=when][value='+when+']').click();
   if(when!=='now'){
    check(!field('[name=target][value=codex3]').disabled,'Scheduled moves allow an exhausted account.');
    check(field('[name=target][value=claude2]').disabled,'Scheduled moves disable the other family.');
   }
   field('[name=target][value='+account+']').click();
   await flush();
   check(field('[data-move-hint]').textContent===summary+account+words,'Show the '+when+' summary.');
   field('[data-move-submit]').click();await flush();
   const applied=submits.at(-1);
   check(!dialog.open && applied?.target.profile===profile && applied?.target.account===account &&
    JSON.stringify(applied.when)===JSON.stringify(expected),'Send the '+when+' profile request.');
  }
  check(submits.length===4 && !accountPosts.length,'Use only the profile requests.');
  members.filter(member=>member.role==='unit').forEach(member=>{member.account='claude2';});
  document.querySelector('[data-next-button][data-move-group=units]').click();
  const model=field('[data-pilot-model]');
  model.value='g62sl';model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
  field('[name=target][value=codex1]').click();
  field('[name=when][value=percent]').click();await flush();
  check(field('[data-move-source]').textContent==='claude1','Use the selected group account instead of the member pin.');
  refuseSchedule='The account is full.';field('[data-move-submit]').click();await flush();
  const saved=submits.at(-1);
  await flush();
  const lost=document.querySelector('[data-pilot-role=unit] [data-move-member-mark]');
  check(!dialog.open && saved.request_id.startsWith('timed-') && lost?.textContent.startsWith('Not moved: '),
   'The row shows a refused timed save.');
  lost.click();await flush();
  check(dialog.open && model.value.includes('opus') && field('[name=when][value=now]').checked,
   'The failure shows the current model and starts now.');
  model.value='g62sl';model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
  field('[name=target][value=codex1]').click();
  field('[name=percent]').value=saved.when.percent;
  field('[name=measure][value='+saved.when.measure+']').click();
  field('[name=when][value=percent]').click();await flush();
  field('[data-move-submit]').click();
  queuedProfiles.push({id:submits.at(-1).request_id,role:'unit',family:'codex',model:'sol',effort:'high',
   to:'codex1',when:saved.when,started:false,outcome:'',reason:''});
  await flush();await flush();
  check(!dialog.open && submits.at(-1).request_id!==saved.request_id &&
   JSON.stringify([submits.at(-1).target,submits.at(-1).when])===JSON.stringify([saved.target,saved.when]) &&
   !document.querySelector('[data-pilot-role=unit] [data-move-member-mark]') &&
   document.querySelectorAll('[data-queued-profile-rows] li').length===1,'The second save shows in the queue.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture()
        reset = json.dumps((AT + timedelta(days=1)).isoformat())
        page = page.replace("</body>", probe.replace("FIXTURE_RESET", reset) + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_a_lost_now_result_repeats_the_same_request(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'),field=selector=>dialog.querySelector(selector);
 try{
  await flush();
  document.querySelector('[data-next-button][data-move-group=units]').click();
  const model=field('[data-pilot-model]');
  model.value='g62sl';model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
  field('[name=target][value=codex1]').click();
  field('[name=when][value=now]').click();await flush();
  const fetchMove=window.fetch;
  let saved;
  window.fetch=async(path,options)=>{
   const reply=await fetchMove(path,options);
   if(!saved && submits.length){saved=submits[0];throw new Error('Fixture lost the Now result.');}
   return reply;
  };
  field('[data-move-submit]').click();await flush();
  await flush();
  const mark=()=>document.querySelector('[data-pilot-role=unit] [data-move-member-mark]')?.textContent;
  check(!dialog.open && submits.length===1 && !mark()?.startsWith('Not moved'),'A lost result shows no failure.');
  // The page waits before it repeats a request. The test ends that wait.
  saveOutbox.resume();await flush();await flush();
  check(submits.length===2 && JSON.stringify(submits[1])===JSON.stringify(saved) && !saved.when &&
   !saved.request_id.startsWith('timed-') &&
   !document.querySelector('[data-pilot-role=unit] [data-move-member-mark]') &&
   members.filter(member=>member.role==='unit').every(member=>member.profile==='codex:sol:high'),
   'The page repeats the same request, and the row shows the result.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture()
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_workers_next_schedules_a_test_group_profile_change(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,words)=>{if(!ok) failures.push(words);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]'), field=selector=>dialog.querySelector(selector);
 try{
  await flush();
  document.querySelector('[data-next-button][data-move-group=workers]').click();
  check(field('#move-title').textContent==='Move workers','Next opens the test workers form.');
  const model=field('[data-pilot-model]');
  model.value='fbl51';model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
  field('[name=target][value=claude2]').click();
  const fable=field('[name=measure][value=fable]');
  check(fable.disabled && !fable.getClientRects().length && field('[name=measure][value=all-models]').checked,
   'A Codex source offers only all models.');
  field('[name=when][value=reset]').click();
  await flush();
  field('[data-move-submit]').click();await flush();
  const submit=submits.at(-1);
  check(!dialog.open && submit?.scope.role==='worker' && submit?.target.account==='claude2' &&
   submit?.target.profile==='claude:fable:medium' && submit?.when.reset===FIXTURE_RESET &&
   !accountPosts.length,'The reset request includes the test group profile and account.');
  document.querySelector('[data-next-button][data-move-group=workers]').click();
  model.value='fbl51';model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
  field('[name=target][value=claude2]').click();
  field('[name=when][value=now]').click();await flush();
  failSubmit='No worker can move.';field('[data-move-submit]').click();
  const mark=()=>document.querySelector('[data-next-button][data-move-group=workers]').nextElementSibling;
  check(!dialog.open && mark()?.textContent==='Moving','The account card shows the move of the workers.');
  await flush();await flush();
  check(mark()?.textContent==='Not moved: No worker can move.' && !mark().hasAttribute('aria-label'),
   'The account card shows the failure.');
  mark().click();await flush();
  check(dialog.open && field('#move-title').textContent==='Move workers','The failure opens the workers form.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = self.pilot_form_fixture(include_workers_choice=True, pilot_workers=True)
        reset = json.dumps((AT + timedelta(days=1)).isoformat())
        page = page.replace("</body>", probe.replace("FIXTURE_RESET", reset) + "</body>")
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def assert_shared_move_form(self, source: str, profiles: str) -> None:
        self.write_login_notes("claude1", "claude2", "codex1", "codex2")
        prefix = f"i1716-{uuid4().hex}-4"
        registry = self.review_root.parent / "staff.json"
        _ = registry.write_text(staff.StaffSnapshot(()).encode(), encoding="utf-8")
        reading = accounts.StatusReading((
            replace(status_row("claude1"), roles=("units", "producers"), selected_roles=("units", "producers"),
                    role_counts=(accounts.RoleSessionCounts(18, 0, 0, 0), accounts.RoleSessionCounts(1, 0, 0, 0))),
            status_row("claude2"),
            replace(status_row("codex1"), tool="codex", roles=("workers",), selected_roles=("workers",)),
            replace(status_row("codex2"), tool="codex", roles=("spare",), role_counts=(accounts.NoRoleCount(),)),
        ), (), (), timezone.utc, AT, first_next_moves=first_moves(
            next_moves.ClaudeGroupMove(f"{prefix}-saved-move", "units", 4.5, 0, "claude2", AT)))
        with (patch.dict(os.environ, {"STAFF_FILE": str(registry),
                                     moves.PROFILE_PILOT_REGISTRY_ENV: os.environ["MODELS_CONFIG_FILE"]}),
              patch.object(accounts, "read_status", return_value=reading)):
            models = Path(os.environ["MODELS_CONFIG_FILE"])
            _ = models.write_text(profiles.format(effort="xhigh"), encoding="utf-8")
            rendered = accounts_page.page(serve_move_form=True)
            _ = models.write_text(profiles.format(effort="medium"), encoding="utf-8")
            saved_settings = accounts_page.page(serve_move_form=True).decode()
            _ = models.write_text(profiles.format(effort="xhigh"), encoding="utf-8")
            later_settings = accounts_page.page(serve_move_form=True).decode()
        initial = accounts_page.AccountsRender(rendered, 0.5, 200).with_recent_times((0.5,)).decode()
        setup = MENU_SETUP.replace("FRESH_PAGE", json.dumps(initial).replace("</", "<\\/"))
        adapter = r"""<script>
const fixtureFetch=fetch;
const prefix=FIXTURE_PREFIX;
const actual='claude:opus:high', desired='claude:fable:medium';
const unitMembers=Array.from({length:18},(_,number)=>({
 id:prefix+'-unit-id-'+number,name:prefix+'-unit-'+number,group:'units',
 role:'unit',family:'claude',account:'claude1',profile:actual,override:false
}));
const worker={
 id:prefix+'-worker-id',name:prefix+'-worker',group:'workers',role:'review',
 account:'codex1',family:'codex',profile:'codex:sol:medium',override:true
};
const producer={
 id:prefix+'-producer-id',name:prefix+'-producer',group:'producers',role:'producer',
 account:'claude1',family:'claude',profile:actual,override:false
};
const designer={
 id:prefix+'-design-id',name:prefix+'-design',group:'designer',profile_key:'designer',
 account:'',profile:'codex:astra:xhigh',source:FIXTURE_SOURCE,editable:true
};
const roles=[
 {role:'unit',group:'units',name:'units',profile:actual,editable:true},
 {role:'producer',group:'producers',name:'producers',profile:actual,editable:true},
 {role:'review',group:'workers',name:'workers · review',profile:worker.profile,editable:true},
];
const claudeCapacity=[
 {label:'claude1',left:'33.0%',fable:'35%',picked:true},
 {label:'claude2',left:'40.0%',fable:'51%',picked:false},
];
const capacity={'claude:opus':claudeCapacity,'claude:fable':claudeCapacity,
 'codex:sol':[{label:'codex1',left:'60.0%',picked:true}]};
const previews=[],applies=[],publications=new Map(),runs=new Map();
let previewRows=[],resultRows=[],refuse='',applyReason='',moving=false,lost=false;
const row=(member,profile,account,source,revision)=>({
 member_id:member.id,name:member.name,actual_profile:member.profile,desired_profile:profile,
 actual_account:member.account,desired_account:account,eligible:true,reason:'',source,revision,
});
const data=(value,ok=true)=>({ok,status:ok ? 200 : 400,json:async()=>value});
window.fetch=async(path,options)=>{
 if(path===location.pathname+'?view=move-data'){
  const refreshed=new DOMParser().parseFromString(freshPage,'text/html');
  const setting=refreshed.querySelector('[data-job-profile=designer] [data-job-setting]');
  return data({members:[...unitMembers,worker,producer,{...designer,profile:setting.textContent,source:setting.title}],
   roles,profiles:[actual,desired,worker.profile,'codex:sol:high','codex:astra:xhigh','codex:astra:medium'],
   model_labels:{},capacity,receipts:[...publications.values()],accounts:[],moves:[...runs.values()]});
 }
 if(String(path).endsWith('/confirm')) return Response.json({});
 if(options?.method!=='POST' || new Headers(options.headers).get('Content-Type')!=='application/json') return fixtureFetch(path,options);
 const {action,...request}=JSON.parse(options.body);
 if(action==='preview'){
  const preview_id=prefix+'-preview-'+previews.length;
  previews.push({...request,preview_id});
  return data({preview_id,members:previewRows});
 }
 applies.push(request);
 if(lost) throw new TypeError('The connection dropped.');
 const failed=resultRows.find(result=>result.state==='failed');
 const reason=refuse || failed?.reason || applyReason;
 runs.set(JSON.stringify(request.scope),{...request,state:moving ? 'moving' : reason ? 'failed' : 'ended',reason});
 if(refuse || moving) return Response.json({state:'moving'});
 for(const result of resultRows){
  const published=publications.get(result.operation_id);
  publications.set(result.operation_id,published ? {...published,state:result.state,proof:result.proof,reason:result.reason} :
   {...result,scope:request.scope,target:request.target,request_id:request.request_id,preview_id:request.preview_id});
 }
 return Response.json({state:'moving'});
};
</script>""".replace("FIXTURE_PREFIX", json.dumps(prefix)).replace("FIXTURE_SOURCE", json.dumps(source))
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,reason)=>{if(!ok) failures.push(reason);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const dialog=document.querySelector('[data-move-dialog]');
 const field=selector=>dialog.querySelector(selector);
 const target=label=>field('[name=target][value="'+label+'"]');
 const submit=field('[data-move-submit]'),cancel=field('[data-move-cancel]');
 const preview=field('[data-move-preview]'),alert=field('[data-move-error]');
 const results=()=>document.querySelector('[data-move-results]').textContent;
 const openRole=()=>document.querySelector('[data-pilot-role=unit] [data-move-profile-entry]').click();
 const openMember=(member,action='change')=>{
  const button=document.querySelector('[data-move-selected-member="'+member.id+'"][data-move-profile-entry='+action+']');
  if(button.closest('tr').hidden) document.querySelector('[data-role-toggle="'+member.role+'"]').click();
  button.click();
 };
 function selectModel(value){
  const model=field('[data-pilot-model]');
  model.value=value;model.dispatchEvent(new Event('input',{bubbles:true}));
  model.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
 }
 const receipt=(member,state)=>document.querySelector(
  '[data-move-results] [data-move-member-id="'+member.id+'"][data-move-state="'+state+'"]');
 const mark=member=>document.querySelector('[data-move-member-mark="'+member.id+'"]')?.textContent.toLowerCase();
 const counts=()=>document.querySelector('[data-move-counts]').textContent;
 const jobSetting=()=>document.querySelector('[data-job-profile=designer] [data-job-setting]');
 const refresh=async()=>{document.dispatchEvent(new Event('visibilitychange'));await flush();};
 const same=(actual,expected)=>JSON.stringify(actual)===JSON.stringify(expected);
 const proof=move=>({profile:move.desired_profile,account:move.desired_account,revision:move.revision});
 const send=async expected=>{
  submit.click();await flush();
  const applied=applies.at(-1);
  check(applied?.request_id===expected.request_id && applied.preview_id===expected.preview_id &&
   same(applied.scope,expected.scope) && same(applied.target,expected.target),'Save uses the original preview.');
  await refresh();await flush();
 };
 try{
  await flush();
  const initialPage=freshPage, initialJob=jobSetting();
  freshPage=SAVED_SETTINGS;await refresh();
  check(!initialJob.isConnected && jobSetting().textContent==='codex:astra:medium' &&
   jobSetting().title===designer.source && !receipt(designer,'saved'),'A refresh reads a job profile without a receipt.');
  freshPage=initialPage;await refresh();

  previewRows=unitMembers.map(unit=>row(unit,desired,'claude2','unit','account-rev'));
  const first=previewRows[0], failed=previewRows[3];
  Object.assign(previewRows[1],{eligible:false,reason:'The peer is stale.'});
  Object.assign(previewRows[2],{eligible:false,reason:'The unit is stopped.'});
  frameElement.style.width='390px';frameElement.style.height='580px';await flush();
  openRole();selectModel('fable');target('claude2').click();await flush();
  check(same(previews.at(-1).scope,{role:'unit'}) &&
   same(previews.at(-1).target,{profile:desired,account:'claude2'}),
   'The role preview binds the changed profile and account.');
  check(preview.textContent.includes('16 of 18 members can move') &&
   preview.textContent.includes('Cannot move: The peer is stale.') &&
   preview.textContent.includes('Cannot move: The unit is stopped.') && submit.disabled,'The preview shows refusals.');
  check(preview.innerText.split('The peer is stale.').length===2,'The preview shows each reason one time.');
  check(field('[data-move-hint]').textContent==='Save is not available, because 2 members cannot move.','The line tells why Save is disabled.');
  previewRows[2].eligible=true;
  target('claude1').click();target('claude2').click();await flush();
  check(field('[data-move-hint]').textContent==='Save is not available, because 1 member cannot move.','The line counts one member.');
  const profileLines=()=>[...preview.querySelectorAll('[data-move-member-id="'+unitMembers[1].id+'"] .move-row-values p')]
   .map(line=>line.textContent).filter(text=>/^(Current|Destination) · /.test(text));
  const destination='Destination · claude2 · fable · medium';
  for(const [actual_profile,actual_account,...expected] of [
   [actual,'claude1','Current · claude1 · opus · high',destination],
   ['codex:sol:medium','codex1','Current · Codex · codex1 · sol · medium','Destination · Claude · claude2 · fable · medium'],
   [actual,'','Current · Claude · opus · high',destination],
   ['','claude1','Current · claude1',destination],['','',destination],
  ]){
   Object.assign(previewRows[1],{actual_profile,actual_account});
   target('claude1').click();target('claude2').click();await flush();
   check(same(profileLines(),expected),'The member lines use the form of the window head: '+profileLines().join(', '));
  }
  Object.assign(previewRows[1],{actual_profile:actual,actual_account:'claude1'});
  check([...dialog.querySelectorAll('.move-group legend,.move-head span')].every(
   heading=>getComputedStyle(heading).textTransform==='none'),'The headings use normal case.');
  const canvas=document.createElement('canvas'),context=canvas.getContext('2d');
  const luminance=value=>{
   context.clearRect(0,0,1,1);context.fillStyle=value;context.fillRect(0,0,1,1);
   const [r,g,b]=[...context.getImageData(0,0,1,1).data].slice(0,3).map(value=>value/255)
    .map(value=>value<=.04045 ? value/12.92 : ((value+.055)/1.055)**2.4);
   return .2126*r+.7152*g+.0722*b;
  };
  const shownTheme=document.documentElement.dataset.theme;
  for(const theme of ['light','dark','contrast']){
   document.documentElement.dataset.theme=theme;
   const pair=[getComputedStyle(cancel).borderTopColor,getComputedStyle(dialog).backgroundColor].map(luminance);
   check((Math.max(...pair)+.05)/(Math.min(...pair)+.05)>=3,theme+' Cancel outline meets 3:1.');
  }
  if(shownTheme===undefined) delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme=shownTheme;
  const scroller=field('[data-move-preview-rows]');
  scroller.scrollTop=scroller.scrollHeight;
  check(scroller.scrollTop>0 && !field('[data-move-scroll-cue]').hidden,'The member list scrolls.');
  const box=dialog.getBoundingClientRect();
  check(box.left>=0 && box.right<=innerWidth+1 && box.bottom<=innerHeight+1 &&
   submit.getBoundingClientRect().bottom<=innerHeight,'The dialog and Save fit the viewport.');
  for(const result of previewRows) Object.assign(result,{eligible:true,reason:''});
  target('claude1').click();target('claude2').click();await flush();
  const accountPreview=previews.at(-1);
  const pending={...first,operation_id:prefix+'-account-op',state:'pending'};
  const failure={...failed,operation_id:prefix+'-failed-op',state:'failed',reason:'The unit did not restart.'};
  resultRows=[pending,failure];
  await send(accountPreview);
  check(!dialog.open && receipt(unitMembers[0],'pending') &&
   receipt(unitMembers[3],'failed') && counts()==='1 pending · 1 failed' &&
   mark(unitMembers[0])==='pending' && mark(unitMembers[3])==='not moved: the unit did not restart.','Results and member rows show the same failure.');
  cancel.click();openRole();await flush();
  selectModel('fable');await flush();
  const beforeRetry=previews.length;
  target('claude2').click();await flush();
  resultRows=[{...pending,state:'proved',proof:{...proof(pending),account:'claude1'}},
   {...failure,state:'proved',proof:proof(failure),reason:''}];
  await send(accountPreview);
  check(previews.length===beforeRetry && !dialog.open && receipt(unitMembers[0],'pending') &&
   counts()==='1 pending · 1 proved' && mark(unitMembers[3])==='proved','The retry keeps its IDs and requires exact proof.');
  const provedText=receipt(unitMembers[3],'proved').textContent;
  check(provedText.includes('Before move · claude1 · opus · high') && !provedText.includes('Current') &&
   receipt(unitMembers[0],'pending').textContent.includes('Current'),'Only a moved member shows its old account as Before move.');
  check(!provedText.includes(failed.revision) && !provedText.includes(failure.operation_id),
   'The result shows no revision and no operation ID.');

  const added=row(producer,desired,producer.account,'producer.'+producer.id,'add-rev');
  previewRows=[added];openMember(producer);selectModel('fable');await flush();
  const addPreview=previews.at(-1);
  check(same(addPreview.scope,{group:'producers',member:producer.id}) &&
   same(addPreview.target,{profile:desired,account:producer.account}),
   'The member preview includes the current account with the new profile.');
  const producerPending={...added,operation_id:prefix+'-producer-op',state:'pending'};
  resultRows=[producerPending];await send(addPreview);
  check(addPreview.request_id!==accountPreview.request_id && results().includes(failure.name) &&
   results().includes(producer.name),'A profile save keeps earlier results.');
  for(const [key,value] of [['profile',actual],['account','claude1'],['revision','earlier-rev']]){
   publications.set(pending.operation_id,{...publications.get(pending.operation_id),state:'proved',
    proof:{...proof(pending),[key]:value}});
   await refresh();
   check(receipt(unitMembers[0],'pending') && counts().includes('2 pending'),'A different '+key+' keeps the result pending.');
  }
  publications.set(pending.operation_id,{...publications.get(pending.operation_id),state:'proved',proof:proof(pending)});
  await refresh();
  check(receipt(unitMembers[0],'proved') && counts().includes('1 pending'),'Matching proof clears one pending result.');
  publications.set(producerPending.operation_id,{...publications.get(producerPending.operation_id),state:'proved',
   proof:proof(producerPending)});
  await refresh();
  const memberRow=()=>document.querySelector('[data-profile-member="'+producer.id+'"]');
  check(receipt(producer,'proved') && !memberRow().hasAttribute('data-profile-override'),
   'Proof does not replace the profile from the current registry.');
  Object.assign(producer,{override:true,profile:desired});await refresh();
  check(memberRow().hasAttribute('data-profile-override') &&
   memberRow().querySelector('[data-move-profile-entry=remove]'),'The registry supplies the override and Remove control.');

  const unit=unitMembers[4],combined=row(unit,desired,'claude2','unit.'+unit.id,'combined-rev');
  previewRows=[combined];openMember(unit);selectModel('fable');target('claude2').click();await flush();
  const combinedPreview=previews.at(-1);
  check(same(combinedPreview.target,{profile:desired,account:'claude2'}) &&
   combinedPreview.scope.member===unit.id,'One preview contains both changed fields.');
  resultRows=[{...combined,operation_id:prefix+'-combined-op',state:'saved'}];
  await send(combinedPreview);
  check(receipt(unit,'saved') && mark(unit)==='saved' && !receipt(unit,'pending'),'A saved move has no pending mark.');

  const removed=row(worker,'codex:sol:high',worker.account,'worker.review',10);
  previewRows=[removed];openMember(worker,'remove');await flush();
  const removePreview=previews.at(-1);
  check(removePreview.scope.member===worker.id && same(removePreview.target,{remove_override:true}) &&
   field('[data-move-hint]').textContent.includes('Codex · sol · high'),'Remove identifies the inherited profile.');
  resultRows=[{...removed,operation_id:prefix+'-remove-op',state:'pending'}];
  await send(removePreview);

  const nextJob={...row(designer,'codex:astra:medium','',designer.source,2),next_job:true};
  previewRows=[nextJob];
  document.querySelector('[data-move-profile-key=designer]').click();
  field('[data-pilot-effort]').value='medium';
  field('[data-pilot-effort]').dispatchEvent(new Event('change',{bubbles:true}));await flush();
  const jobPreview=previews.at(-1);
  check(jobPreview.scope.profile_key==='designer' && jobPreview.target.profile===nextJob.desired_profile &&
   preview.textContent.includes('Current · Codex · astra · xhigh') &&
   preview.textContent.includes('Next job · Codex · astra · medium'),
   'The job preview shows the current and next profile.');
  resultRows=[{...nextJob,operation_id:prefix+'-job-op',state:'saved'}];await send(jobPreview);
  check(!dialog.open && receipt(designer,'saved') && jobSetting().textContent===designer.profile,
   'The current job profile comes from the server.');
  freshPage=SAVED_SETTINGS;await refresh();
  check(jobSetting().textContent===nextJob.desired_profile && jobSetting().title===nextJob.source,
   'The saved job profile appears after a refresh.');
  freshPage=LATER_SETTINGS;await refresh();
  check(receipt(designer,'saved') && jobSetting().textContent===designer.profile,
   'The newer registry profile leaves the saved receipt in history.');

  const moved=unitMembers[0],newMove={...row(moved,desired,moved.account,'unit.'+moved.id,'new-rev'),
   state:'pending',operation_id:prefix+'-second-account-op'};
  previewRows=[newMove];resultRows=[newMove];
  openMember(moved);selectModel('fable');await flush();await send(previews.at(-1));
  const previous=receipt(moved,'proved'),history=previous?.closest('details');
  check(mark(moved)==='pending' && receipt(moved,'pending') && history?.querySelector('summary').textContent===
   'Earlier moves for this member' && !history.open,'The earlier proved result stays in history.');
  history?.querySelector('summary').click();
  check(previous?.textContent.includes('Before move'),'The earlier result shows the account before the move.');

  openMember(unit);selectModel('opus');selectModel('fable');await flush();
  resultRows=[];moving=true;
  const row_=()=>document.querySelector('[data-profile-member="'+unit.id+'"]');
  const again=()=>row_().querySelector('button[data-move-member-mark]');
  submit.click();
  check(!dialog.open && mark(unit)==='moving' && !row_().querySelector('button'),'The row changes at the press.');
  await flush();await refresh();await flush();
  check(mark(unit)==='moving' && !row_().querySelector('button'),'A refresh keeps the running move.');
  moving=false;
  const run=[...runs.values()].find(move=>move.state==='moving');
  Object.assign(run,{state:'failed',reason:'The target has no capacity.'});
  await refresh();await flush();
  check(mark(unit)==='not moved: the target has no capacity.','The row shows the failure reason.');
  again().click();await flush();
  check(dialog.open && field('[data-pilot-effort]').value==='high','The failure shows the current effort.');
  selectModel('fable');await flush();
  check(same(previews.at(-1).target,run.target) && previews.at(-1).request_id!==run.request_id,
   'A new selection gets a new request ID after failure.');
  refuse='The preview is stale.';
  submit.click();await flush();await refresh();await flush();
  check(!dialog.open && mark(unit)==='not moved: the preview is stale.','The row shows a refusal.');
  refuse='';lost=true;
  again().click();selectModel('fable');await flush();submit.click();await flush();await flush();
  const lostMove=applies.at(-1), sent=applies.length;
  check(mark(unit)==='moving','A lost answer shows no failure.');
  lost=false;resultRows=[{...combined,operation_id:prefix+'-again-op',state:'saved'}];
  // The page waits before it repeats a request. The test ends that wait.
  saveOutbox.resume();await flush();await refresh();await flush();
  check(applies.length===sent+1 && same(applies.at(-1),lostMove) && mark(unit)==='saved','The page repeats the same request.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""".replace("SAVED_SETTINGS", json.dumps(saved_settings).replace("</", "<\\/")).replace(
            "LATER_SETTINGS", json.dumps(later_settings).replace("</", "<\\/"))
        page = initial.replace("<script>", setup + adapter + "<script>", 1).replace("</body>", probe + "</body>")
        results = firefox_probe_results(page.encode())
        self.assertEqual(results, [[]], str(results))

    def test_live_astra_designer_appears_in_the_move_form_designer_column(self) -> None:
        config = Path(os.environ["CONF_DIR"]) / "review_links.conf"
        with config.open("a", encoding="utf-8") as settings:
            _ = settings.write("# range: 0..60\nstaff_snapshot_seconds=15\n")
        director = staff.StaffRow(staff.StaffId(str(uuid4())), "unit", "fixture-director", staff.StaffRoot(),
                                  current_session=staff.StaffId(str(uuid4())),
                                  unit_type=staff.UnitDetails("direct"))
        worker = staff.StaffRow(staff.StaffId(str(uuid4())), "worker", "fixture-designer", staff.ReportsTo(director.id),
                                current_session=staff.StaffId(str(uuid4())), role=staff.KnownWorkerRole("astra-designer"))
        stale = replace(worker, id=staff.StaffId(str(uuid4())), name="fixture-removed-worker",
                        current_session=staff.StaffId(str(uuid4())))
        model = accounts.ObservedSessionModel("gpt-6.2-astra", "xhigh")
        home = self.review_root.parent / "codex1"
        workers = (worker, stale)
        observed = accounts.LocalRoleSessions(
            {(home, "workers"): {member.current_session: "busy" for member in workers}}, {}, (), (), (), False,
            frozenset(), models={(home, member.current_session): model for member in workers},
            model_session_names={(home, member.current_session): f"{director.name}/{member.name}" for member in workers})
        row = replace(status_row("codex1"), tool="codex", folder=str(home), roles=("workers",))
        rows, _ = accounts._count_role_sessions((row,), observed)  # pyright: ignore[reportPrivateUsage]
        reading = accounts.StatusReading(rows, (), (), timezone.utc, AT, local_sessions=observed)
        with (patch.object(accounts, "read_status", return_value=reading) as read,
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              started_review_server(("127.0.0.1", 0), self.review_root) as server,
              patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((director, worker))) as authority):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
            try:
                connection.request("GET", accounts_page.PAGE_PATH + "?view=move-form")
                response = connection.getresponse()
                markup = response.read().decode()
                self.assertEqual(response.status, 200, markup)
            finally:
                connection.close()
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)
        read.assert_called_once()
        authority.assert_called_once()
        self.assertIn('id="model-count-gpt-6.2-astra-xhigh-designer" tabindex="0"'
                      + ' aria-label="1: fixture-director/fixture-designer"', markup)
        self.assertNotIn('id="model-count-gpt-6.2-astra-xhigh-workers"', markup)
        self.assertNotIn(stale.name, markup)

    def test_move_form_separates_test_jobs_with_an_unreadable_claude_registry(self) -> None:
        director = staff.StaffRow(staff.StaffId(str(uuid4())), "unit", "fixture-director", staff.StaffRoot(),
                                  current_session=staff.StaffId(str(uuid4())), unit_type=staff.UnitDetails("direct"))
        workers = tuple(staff.StaffRow(staff.StaffId(str(uuid4())), "worker", f"fixture-{role}",
            staff.ReportsTo(director.id), current_session=staff.StaffId(str(uuid4())), role=staff.KnownWorkerRole(role))
            for role in ("astra-designer", "astra-reviewer"))
        test_worker = replace(workers[0], id=staff.StaffId(str(uuid4())), kind="test_worker",
                              name=f"i1716-{uuid4().hex}-4-observed-designer",
                              current_session=staff.StaffId(str(uuid4())))
        home = self.review_root.parent / ".claude1"
        row = replace(status_row("claude1"), folder=str(home), roles=("workers",),
                      role_counts=(accounts.UnknownRoleCounts(),), sessions=tuple(
                          accounts.AccountSessionDocument(session=worker.current_session, state="busy") for worker in workers))
        observed = accounts.LocalRoleSessions({(home, "workers"): {test_worker.current_session: "busy"}},
                                              {}, (), (), (), True, frozenset())
        reading = accounts.StatusReading((row,), (), (), timezone.utc, AT,
                                         claude_registry_unreadable=True, local_sessions=observed)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(quota_state, "no_worker_mode", return_value=False)):
            markup = accounts_page.page(document_jobs=staff.StaffSnapshot((director, *workers, test_worker)), serve_move_form=True).decode()
        roles = re.search(r'<table\b[^>]* aria-label="Roles">.*?</table>', markup, re.S)
        models = re.search(r'<table\b[^>]* aria-label="Models">.*?</table>', markup, re.S)
        assert roles is not None and models is not None
        rows = cast(list[str], re.findall(r'<tr\b[^>]*>.*?</tr>', roles[0], re.S))
        test_row, = [line for line in rows if 'aria-label="test_worker busy sessions' in line]
        self.assertIn('id="role-count-test_worker-busy" tabindex="0" aria-label="1: claude1: 1"', test_row)
        self.assertNotIn(test_worker.name, models[0])
        for role in ("designer", "reviewer"):
            with self.subTest(role=role):
                self.assertIn(f'data-model-sort="{role}"', models[0])
                self.assertIn(f'aria-label="1: fixture-director/fixture-astra-{role}"', models[0])

    def test_document_jobs_show_local_counts_and_names_independently_of_the_peer(self) -> None:
        models = Path(os.environ["MODELS_CONFIG_FILE"])
        for source, profiles in DOCUMENT_JOB_PROFILES:
            with self.subTest(source=source):
                _ = models.write_text(profiles.format(effort="xhigh"), encoding="utf-8")
                self.assert_document_job_counts_and_names(source)

    def test_accounts_move_form_keeps_a_test_worker_out_of_the_live_workers_line(self) -> None:
        live = staff.StaffRow(staff.StaffId(str(uuid4())), "worker", "fixture-live-worker", staff.STAFF_ROOT,
                              current_session=staff.StaffId(str(uuid4())))
        test = replace(live, id=staff.StaffId(str(uuid4())), kind="test_worker",
                       name="fixture-renamed-test-worker", current_session=staff.StaffId(str(uuid4())),
                       paused=staff.Paused(AT.isoformat(), "fixture", "fixture hold"))
        record = staff.StaffSnapshot((live, test))
        model = accounts.ObservedSessionModel("gpt-6.2-astra", "xhigh")
        root = self.review_root.parent
        home = root / ".claude1"
        running = [sessions.SessionRecord(pid=pid, sessionId=member.current_session, name=member.name,
                    messagingSocketPath="", updatedAt=1, tmux="", formerNames=[], status="busy")
                   for pid, member in enumerate((live, test), start=100)]
        with (patch.object(staff, "local_snapshot", return_value=record),
              patch.object(sessions, "sessions_dir", return_value=root / "sessions"),
              patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())),
              patch.object(sessions, "running_sessions", return_value=running),
              patch.object(pane_launch, "record_directory", return_value=root / "launches"),
              patch.object(accounts, "_session_config_dir", return_value=account.ConfiguredClaudeFolder(home)),
              patch.object(accounts.SessionModelReader, "worker", return_value=model),
              patch.object(pane_reader, "process_environment", return_value={}),
              patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK)):
            observed = accounts._read_local_role_sessions(accounts.GroupAccounts(), include_models=True)  # pyright: ignore[reportPrivateUsage]
        row = replace(status_row("claude1"), folder=str(home), roles=("workers",))
        counted, _ = accounts._count_role_sessions((row,), observed, include_test=True)  # pyright: ignore[reportPrivateUsage]
        reading = accounts.StatusReading(counted, (), (), timezone.utc, AT, local_sessions=observed)
        with (patch.object(accounts, "read_status", return_value=reading),
              patch.object(quota_state, "no_worker_mode", return_value=False)):
            markup = accounts_page.page(document_jobs=record, serve_move_form=True).decode()
        roles = re.search(r'<table\b[^>]* aria-label="Roles">.*?</table>', markup, re.S)
        assert roles is not None
        rows = cast(list[str], re.findall(r'<tr\b[^>]*>.*?</tr>', roles[0], re.S))
        live_row, = [line for line in rows if 'aria-label="workers busy sessions' in line]
        test_row, = [line for line in rows if 'aria-label="test_worker busy sessions' in line]
        self.assertEqual(counted[0].named_sessions_by_role["workers"], (accounts.NamedSession(live.name, "busy"),))
        self.assertNotIn(test.name, live_row)
        self.assertIn(test.name, test_row)
        models = re.search(r'<table\b[^>]* aria-label="Models">.*?</table>', markup, re.S)
        assert models is not None
        self.assertIn(f'aria-label="1: {live.name}"', models[0])
        self.assertNotIn(test.name, models[0])

    def assert_document_job_counts_and_names(self, source: str) -> None:
        prefix = f"i1716-{uuid4().hex}-4"
        showrunner = staff.StaffRow(staff.StaffId(str(uuid4())), "test_showrunner", f"{prefix}-showrunner", staff.StaffRoot(),
                                    current_session=staff.StaffId(str(uuid4())))
        director = staff.StaffRow(staff.StaffId(str(uuid4())), "test_unit", f"{prefix}-director", staff.ReportsTo(showrunner.id),
                                  current_session=staff.StaffId(str(uuid4())), unit_type=staff.UnitDetails("direct"),
                                  worktree=staff.PresentWorktree("natedev", self.review_root.parent / "unit"))

        live_showrunner = replace(showrunner, id=staff.StaffId(str(uuid4())), name="fixture-live-showrunner",
                                  kind="showrunner", current_session=staff.StaffId(str(uuid4())))
        second_director = replace(director, id=staff.StaffId(str(uuid4())), name="fixture-live-director",
                                  kind="unit", parent=staff.ReportsTo(live_showrunner.id),
                                  current_session=staff.StaffId(str(uuid4())),
                                  worktree=staff.PresentWorktree("natedev", self.review_root.parent / "other-unit"))
        staff_file = Path(os.environ["STAFF_FILE"])
        owners = (showrunner, director, live_showrunner, second_director)
        _ = staff_file.write_text(staff.StaffSnapshot(owners).encode(), encoding="utf-8")
        folder = self.review_root.parent / "codex1"
        launch_records = self.review_root.parent / "launch-records"

        def worker(name: str, role: staff.WorkerRole, parent: staff.StaffRow = director) -> staff.StaffRow:
            worker_name = f"{prefix}-{name}" if parent.kind == "test_unit" else f"fixture-{name}"
            start = worker_admission.WorkerStartAllowed(worker_name, parent.id, self.review_root.parent,
                                                       worker_admission.NewWorkerSlot())
            with patch.object(pane_launch, "record_directory", return_value=launch_records):
                admitted = worker_admission.publish_created(start, str(uuid4()),
                    lambda _: worker_admission.NoDestinationToStop(), family="codex", launch_home=staff.SessionHome(folder))
            self.assertIsInstance(admitted.row.ownership, staff.LegacyOwnership)
            return staff.set_worker_role(admitted.row.id, staff.KnownWorkerRole(role))

        def bind_job(member: staff.StaffRow, role: staff.DocumentJobRole, *, completed: bool = False) -> staff.StaffRow:
            brief = astra_work.DocumentBrief(director.id, member.id, role, "", str(self.review_root),
                                            "Read the plan.", (), ())
            job_id = astra_work.document_job_id(brief.caller, brief.request_id)
            job_folder = (astra_work.job_folder(job_id) if role == "designer"
                          else self.review_root.parent / "review-jobs" / job_id)
            job = astra_work.reserve_document_job(job_folder, brief,
                astra_work.JobProfile("codex", "gpt-6.2-astra", "xhigh", "", "codex1"))
            launch = astra_work.JobLaunchProved("natedev", AT.isoformat(), "fixture", str(folder),
                                               member.current_session, "pane", "terminal", "", 1)
            astra_work.write_document_job(job_folder, replace(job, launch=launch))
            pending = astra_work.document_jobs_root() / "pending" / job_id
            pending.parent.mkdir(parents=True, exist_ok=True)
            _ = pending.write_text(f"{job_folder}\n", encoding="utf-8")
            if completed:
                self.assertTrue(document_job.save_document_job_outcome(job_folder, member.current_session,
                                                                        f"Done.\nDONE {job_id}"))
            return replace(member, ownership=staff.RecordedOwnership(1, "codex", "natedev"),
                           job_binding=staff.DocumentJobBinding(job_id, role, 1))

        designer = bind_job(worker("pass", "review"), "designer")
        reviewer = replace(bind_job(worker("review-job", "review"), "reviewer"),
                           paused=staff.Paused(AT.isoformat(), "fixture", "test"))
        ordinary = worker("pass", "review", second_director)
        peer = bind_job(worker("peer-design", "astra-designer"), "designer")
        completed_jobs = (bind_job(worker("completed-design", "review"), "designer", completed=True),
                          bind_job(worker("completed-review", "review"), "reviewer", completed=True))
        finished = replace(worker("finished", "astra-designer", second_director),
                           exited=staff.Exited(AT.isoformat(), "fixture", "Job finished."))
        unbound = worker("unbound", "astra-reviewer", second_director)
        membership = staff.StaffSnapshot((*owners, designer, reviewer, ordinary,
                                          finished, unbound, *completed_jobs))
        for member in completed_jobs:
            self.assertIsInstance(staff.resolve_document_job(membership, member.current_session), staff.ActiveDocumentJob)
        _ = staff_file.write_text(replace(membership, rows=(*membership.rows, peer)).encode(), encoding="utf-8")

        astra = accounts.ObservedSessionModel("gpt-6.2-astra", "xhigh")
        sol = accounts.ObservedSessionModel("gpt-6.2-sol", "high")
        non_job_model = accounts.ObservedSessionModel("gpt-6.2-sol", "medium")
        fixture = replace(status_row("codex1"), tool="codex", folder=str(folder), roles=("workers",),
                          selected_roles=("workers",),
                          role_counts=(accounts.RoleSessionCounts(3, 0, 0, 0),))
        panes_by_member = ((designer, "w1:p1"), (reviewer, "w1:p2"),
                           (completed_jobs[0], "w1:p5"), (completed_jobs[1], "w1:p6"),
                           (finished, "w1:p3"), (unbound, "w1:p4"), (ordinary, "w1:p7"))
        completed_states: dict[str, session_state.SessionState] = {member.current_session: "busy" for member in completed_jobs}
        observed = accounts.LocalRoleSessions(
            counts={(folder, "workers"): {member.current_session: "busy" for member in (ordinary, finished, unbound)},
                    (folder, "designer"): {designer.current_session: "busy"},
                    (folder, "reviewer"): {reviewer.current_session: "paused"}},
            members={}, inputs=(), session_lines=(), continuation_lines=(), claude_registry_unreadable=False,
            running_claude_sessions=frozenset(),
            models={(folder, designer.current_session): astra, (folder, reviewer.current_session): astra,
                    (folder, ordinary.current_session): sol,
                    **{(folder, member.current_session): non_job_model for member in (finished, unbound, *completed_jobs)}},
            model_session_names={(folder, member.current_session): membership.name_with_runner(member) for member, _ in panes_by_member},
            document_workers={designer.current_session: accounts.DocumentJobSession("designer", f"{director.name}/{designer.name}"),
                              reviewer.current_session: accounts.DocumentJobSession("reviewer", f"{director.name}/{reviewer.name}")})
        rows = (fixture, replace(status_row("codex2"), tool="codex", roles=("spare",),
                                 role_counts=(accounts.NoRoleCount(),)))
        local_reading = accounts.StatusReading(rows, (), (), timezone.utc, AT)

        def render(reading: accounts.StatusReading, *, capacity: bool,
                   document_jobs: accounts.LocalRoleSessions = observed) -> str:
            with (patch.object(accounts, "read_status", return_value=reading),
                  patch.object(quota_state, "no_worker_mode", return_value=not capacity)):
                return accounts_page.page(document_jobs=document_jobs).decode()

        available = render(local_reading, capacity=True)
        no_capacity = render(local_reading, capacity=False)

        def render_page() -> accounts_page.AccountsRender:
            return accounts_page.AccountsRender(accounts_page.page(), .1, time.time())

        def read_model(home: Path, identity: str, _family: str, **_native: object) -> accounts.CountedSessionModel:
            return observed.models[home, identity]

        def read_status(**_options: object) -> accounts.StatusReading:
            local = accounts._read_local_role_sessions(accounts.GroupAccounts(), include_models=True)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(local.counts, {
                (folder, "workers"): observed.counts[folder, "workers"],
                (folder, "test_worker"): {designer.current_session: "busy", reviewer.current_session: "paused",
                                           **completed_states},
            })
            self.assertEqual(local.document_workers, observed.document_workers)
            counted, _ = accounts._count_role_sessions((rows[0],), local, include_test=True)  # pyright: ignore[reportPrivateUsage]
            return accounts.StatusReading((*counted, rows[1]), (), (), timezone.utc, AT,
                                          local_sessions=local)

        panes = {parent.id: [worker_panes.OpenWorker(member, pane, "", herdr.AgentStatus.WORKING)
                            for member, pane in panes_by_member if member.reports_to(parent.id)]
                 for parent in (director, second_director)}
        with (patch.object(accounts, "read_status", side_effect=read_status) as read,
              patch.object(quota_state, "no_worker_mode", return_value=False),
              patch.object(pane_launch, "record_directory", return_value=launch_records),
              patch.object(session_state, "running_detached_work", return_value=session_state.NO_DETACHED_WORK),
              patch.object(sessions, "sessions_dir", return_value=self.review_root.parent / "sessions"),
              patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())),
              patch.object(sessions, "running_sessions", return_value=[]),
              patch.object(staff.StaffSnapshot, "backends", new_callable=PropertyMock,
                           return_value={member.id: staff.CodexBackend(folder) for member, _ in panes_by_member}),
              patch.object(worker_panes, "observe_parents", return_value=panes),
              patch.object(accounts, "_session_counts_machine", return_value="natedev"),
              patch.object(accounts.SessionModelReader, "worker", side_effect=read_model) as model_read,
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(accounts_page, "render_with_facts", side_effect=render_page),
              started_review_server(("127.0.0.1", 0), self.review_root) as server):
            worker_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            worker_thread.start()
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
            try:
                pages: list[str] = []
                for query in ("", "?view=move-form"):
                    with self.subTest(query=query):
                        read.reset_mock()
                        model_read.reset_mock()
                        connection.request("GET", accounts_page.PAGE_PATH + query)
                        response = connection.getresponse()
                        page = response.read().decode()
                        self.assertEqual(response.status, 200, page)
                        read.assert_called_once()
                        self.assertEqual(model_read.call_args_list, [
                            call(folder, member.current_session, "codex", staff_pane=pane, pid=None)
                            for member, pane in panes_by_member
                        ])
                        pages.append(page)
            finally:
                connection.close()
                server.shutdown()
                worker_thread.join(TEST_HANG_GUARD_SECS)
        live, move_form = pages
        self.assertIn('<section class="card role-profiles" hidden>', live)
        self.assertIn('<section class="card role-profiles"', move_form)
        expected_move_form = render(local_reading, capacity=True, document_jobs=replace(
            observed, counts={
                (folder, "workers"): observed.counts[folder, "workers"],
                (folder, "test_worker"): {designer.current_session: "busy", reviewer.current_session: "paused",
                                           **completed_states},
            },
            document_workers={**observed.document_workers,
                finished.current_session: accounts.DocumentJobSession("designer", f"{second_director.name}/{finished.name}"),
                unbound.current_session: accounts.DocumentJobSession("reviewer", f"{second_director.name}/{unbound.name}"),
            }))

        for heading in ("Roles", "Models"):
            table = re.compile(rf'<table\b[^>]* aria-label="{heading}">.*?</table>', re.S)
            visible, = cast(list[str], table.findall(available))
            self.assertNotIn(peer.name, visible)
            live_table, = cast(list[str], table.findall(live))
            self.assertNotIn(">designer<", live_table)
            self.assertNotIn(">reviewer<", live_table)
            self.assertEqual(cast(list[str], table.findall(expected_move_form)), cast(list[str], table.findall(move_form)))

        live_models = re.search(r'<table aria-label="Models">.*?</table>', live, re.S)
        assert live_models is not None
        self.assertIn(f'id="model-count-{sol.model}-{sol.effort}-workers" tabindex="0"'
                      + f' aria-label="1: {second_director.name}/{ordinary.name}"', live_models[0])
        for member in (designer, reviewer, *completed_jobs):
            self.assertNotIn(member.name, live_models[0])
        for role in ("designer", "reviewer"):
            self.assertNotIn(f'data-model-sort="{role}"', live_models[0])

        incomplete_counts = (
            ("missing worker count", replace(fixture, role_counts=(accounts.NoRoleCount(),))),
            ("stale worker count", replace(fixture, role_counts=(accounts.RoleSessionCounts(1, 0, 0, 0),))),
            ("existing designer row", replace(fixture, roles=("workers", "designer"),
                role_counts=(*fixture.role_counts, accounts.RoleSessionCounts(0, 0, 0, 0)))),
        )
        for label, row in incomplete_counts:
            with self.subTest(worker_reading=label):
                partial = render(replace(local_reading, rows=(row, rows[1])), capacity=True)
                for heading in ("Roles", "Models"):
                    table = re.compile(rf'<table\b[^>]* aria-label="{heading}">.*?</table>', re.S)
                    self.assertEqual(table.findall(partial), table.findall(available))

        no_worker_role = replace(fixture, roles=(), role_counts=(), selected_roles=())
        partial = render(replace(local_reading, rows=(no_worker_role, rows[1])), capacity=True)
        for role, member in (("designer", designer), ("reviewer", reviewer)):
            with self.subTest(missing_worker_role=role):
                name = f"{director.name}/{member.name}"
                cell = (f'id="model-count-{astra.model}-{astra.effort}-{role}" tabindex="0"'
                        f' aria-label="1: {name}" data-model-sessions="{name}"')
                self.assertTrue(cell in partial, f"The Models table omits {member.name} from {role}.")

        models = re.search(r'<table aria-label="Models">.*?</table>', available, re.S)
        assert models is not None
        markup = models[0]
        for role, member, model in (("designer", designer, astra), ("reviewer", reviewer, astra),
                                    ("workers", ordinary, sol)):
            with self.subTest(role=role):
                name = membership.name_with_runner(member)
                self.assertIn(f'data-model-sort="{role}"', markup)
                self.assertIn(f'id="model-count-{model.model}-{model.effort}-{role}" tabindex="0"'
                              + f' aria-label="1: {name}" data-model-sessions="{name}"', markup)
        self.assertNotIn("held", markup.casefold())
        non_jobs = ", ".join(sorted(f"{second_director.name}/{member.name}" for member in (finished, unbound)))
        self.assertIn(f'aria-label="2: {non_jobs}"', markup)
        for role in ("designer", "reviewer"):
            self.assertNotIn(f'id="model-count-{non_job_model.model}-{non_job_model.effort}-{role}"', markup)
        self.assertIn(f"1 paused ({director.name}/{reviewer.name})", available)
        for role in ("designer", "reviewer"):
            address = "design_reviewer" if source.startswith("roles.") and role == "reviewer" else role
            setting = source.format(role=address)
            self.assertIn(f'<li data-job-profile="{role}"><strong>{role}</strong> '
                          + f'<span data-job-setting title="{setting}">codex:astra:xhigh</span>', available)
        roles = no_capacity.split('aria-label="Roles"', 1)[1].split("</table>", 1)[0]
        for role in ("workers", "designer", "reviewer"):
            with self.subTest(role=role):
                cells = roles.partition(f">{role}</span>")[2].partition("</tr>")[0]
                self.assertIn("no capacity", cells)
        total = roles.split("<tr data-summary>", 1)[1].split("</tr>", 1)[0]
        self.assertEqual(re.findall(r'<td class="right">(.*?)</td>', NOT_RUNNING_SLOT.sub("", total)),
                         ['<span class="default">0</span>'] * 3 + ["0"])

    def test_page_reads_stored_status_and_holds_the_refresh_root(self) -> None:
        reading = accounts.StatusReading((), (), (), timezone.utc, AT)
        with tempfile.TemporaryDirectory() as temporary:
            settings = Path(temporary) / "review_links.conf"
            _ = write_config_fixture(Path(temporary) / "accounts.conf", ACCOUNT_SETTINGS + LOGIN_CARD_SETTINGS)
            _ = write_config_fixture(Path(temporary) / "console.conf", PAGE_STATUS_SETTINGS)
            _ = write_config_fixture(Path(temporary) / "showrunners.conf")
            write_machine_config(Path(temporary))
            for seconds in (15, 37):
                with self.subTest(refresh_seconds=seconds):
                    _ = write_config_fixture(settings, f"page_refresh_seconds={seconds}\naccounts_move_refresh_seconds=3\n")
                    claude_home = Path(temporary) / ".claude-fixture"
                    source = accounts.AccountsPageUsage(agent_accounts.ClaudeConfigHome(
                        claude_home, agent_accounts.ClaudeConfigLayout.EXPLICIT))
                    with (patch.object(accounts, "read_status", return_value=reading) as status,
                          patch.dict(os.environ, {"CONF_DIR": temporary, "USER_ZONE": "UTC",
                                                  "CLAUDE_CONFIG_DIR": str(claude_home)})):
                        page = accounts_page.page().decode()
                    status.assert_called_once_with(source=source, include_models=True,
                                                   include_upcoming_move_lines=False, account_config=ANY)
                    self.assertIn("<div data-accounts>", page)
                    self.assertIn(console_theme.CSS, page)
                    self.assertIn(page_frame.STYLE, page)
                    self.assertEqual(page.count(page_frame.BUTTON_STATES), 1)
                    self.assertIn('<h1 class="page-title">Accounts</h1>', page)
                    self.assertIn("'console-shown'", page)
                    self.assertIn(f'data-refresh-seconds="{float(seconds)}" data-move-refresh-seconds="3.0"', page)
                    self.assertEqual(page.count(page_frame.REFRESH_SCRIPT), 1)
                    self.assertIn("createPageRefresh(refresh, movePeriod, hold)", page)
                    self.assertIn("view.querySelector('[data-move-active]') || memberMoves().some(move=>move.state==='moving') ? main.dataset.moveRefreshSeconds", page)
                    self.assertNotIn('<input type="color"', page)
                    self.assertNotIn('showPicker', page)
                    self.assertIn('data-color-area role="slider"', page)
                    self.assertIn('type="range" id="account-color-hue"', page)
                    self.assertIn('type="text" id="account-color-value"', page)
                    self.assertIn('data-color-preview', page)
                    for action in ("Try", "Save", "Cancel"):
                        self.assertIn(f'>{action}</button>', page)
                    self.assertNotIn('previousElementSibling', page)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_page_status_uses_the_real_accounts_loader_with_configured_timing(self) -> None:
        reading = accounts.StatusReading((), (), (), timezone.utc, AT)
        with tempfile.TemporaryDirectory() as temporary:
            settings = Path(temporary) / "review_links.conf"
            _ = write_config_fixture(Path(temporary) / "accounts.conf", ACCOUNT_SETTINGS + LOGIN_CARD_SETTINGS)
            _ = write_config_fixture(Path(temporary) / "console.conf", PAGE_STATUS_SETTINGS)
            _ = write_config_fixture(Path(temporary) / "showrunners.conf")
            write_machine_config(Path(temporary))
            for seconds in (15, 37):
                with self.subTest(refresh_seconds=seconds):
                    _ = write_config_fixture(settings, f"page_refresh_seconds={seconds}\n")
                    with (patch.object(accounts, "read_status", return_value=reading),
                          patch.dict(os.environ, {"CONF_DIR": temporary, "USER_ZONE": "UTC"})):
                        page = accounts_page.page().decode()
                    assert_status_states(self, page, seconds)

    def test_cached_render_failure_reaches_the_real_loader_and_keeps_the_board(self) -> None:
        reading = accounts.StatusReading((), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            content = accounts_page.page()
        content = content.replace(b'<div data-accounts>', b'<div data-accounts><p>board</p>')
        cache = serve.AccountsPageCache()
        refresh = conf.read("review_links").number("page_refresh_seconds")
        with (patch.object(time, "monotonic", return_value=100),
              patch.object(accounts_page, "render_with_facts", return_value=accounts_page.AccountsRender(content, .1, time.time()))):
            good = cache.get()
        with (patch.object(time, "monotonic", return_value=101 + refresh),
              patch.object(accounts_page, "render_with_facts", side_effect=OSError("private failure"))):
            failed = cache.get()
        self.assertIn(b'data-read-error="The Accounts render failed."', failed)
        self.assertNotIn(b'private failure', failed)
        self.assertEqual(cache.page, good)
        self.assertEqual(tuple(cache.recent_times), (.1,))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_page_status_reports_a_cached_accounts_render_failure(self) -> None:
        reading = accounts.StatusReading((), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            content = accounts_page.page()
        content = content.replace(b'<div data-accounts>', b'<div data-accounts><p>board</p>')
        cache = serve.AccountsPageCache()
        refresh = conf.read("review_links").number("page_refresh_seconds")
        with (patch.object(time, "monotonic", return_value=100),
              patch.object(accounts_page, "render_with_facts", return_value=accounts_page.AccountsRender(content, .1, time.time()))):
            good = cache.get()
        with (patch.object(time, "monotonic", return_value=101 + refresh),
              patch.object(accounts_page, "render_with_facts", side_effect=OSError("private failure"))):
            failed = cache.get()
        assert_status_states(self, good.decode(), 15, failed_markup=failed.decode())

    def test_render_runs_the_page_in_a_child_and_names_its_failure(self) -> None:
        diagnostics = b"fixture child warning\nreview-links: move failed: Fixture start failed.\n"
        with (patch.object(subprocess, "run", return_value=subprocess.CompletedProcess((), 0, b"<p>page</p>",
                                                                                       diagnostics)) as run,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(accounts_page.render(), b"<p>page</p>")
        self.assertEqual(run.call_args.args[0], accounts_page.CHILD)
        self.assertEqual(errors.getvalue(), "")
        with (patch.object(subprocess, "run", return_value=subprocess.CompletedProcess((), 0, b'<p data-page-facts></p>', b"")),
              patch.object(time, "perf_counter", side_effect=[10, 10.75]),
              patch.object(time, "time", return_value=100)):
            rendered = accounts_page.render_with_facts()
        markup = rendered.with_recent_times((0.25, rendered.seconds))
        self.assertIn(b'data-render-seconds="0.750000"', markup)
        self.assertIn(b'data-read-at="100.000000"', markup)
        self.assertIn(b'data-render-median="0.500000"', markup)
        self.assertIn(b'data-render-count="2"', markup)
        with (patch.object(subprocess, "run", return_value=subprocess.CompletedProcess((), 1, b"", b"Traceback\nOSError: no staff\n")),
              self.assertRaisesRegex(OSError, "exited 1: OSError: no staff$")):
            _ = accounts_page.render()
        with (patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired((), 30)),
              self.assertRaisesRegex(OSError, "took longer than 30 s")):
            _ = accounts_page.render()

    def test_render_entry_point_keeps_console_actions_out_of_the_child(self) -> None:
        import sys

        output = io.BytesIO()
        reading = accounts.StatusReading((status_row("claude1"),), (), (), timezone.utc, AT)
        with (patch.dict(sys.modules, {"scripts.review_links.console_tune": None, "scripts.review_links.change_page": None}),
              patch.object(sys, "stdout", SimpleNamespace(buffer=output, flush=output.flush)),
              patch.object(os, "_exit", side_effect=sys.exit),
              patch.object(accounts, "read_status", return_value=reading),
              self.assertRaises(SystemExit) as result):
            _ = runpy.run_path(accounts_page.__file__, run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        self.assertIn(b'data-account-row="claude1"', output.getvalue())

    def test_new_item_opens_above_the_color_picker_and_its_screenshot_shows_the_picker(self) -> None:
        from scripts.review_links.test_page_frame import PAGE_OWNER, WINDOW_BROWSERS, WINDOW_PROBE, window_probe_results

        if not WINDOW_BROWSERS:
            self.skipTest("Chrome or Firefox is required for the window rule.")
        _ = conf.path("workflow").write_bytes((conf.repository_root() / "config/workflow.conf").read_bytes())
        reading = accounts.StatusReading((status_row("claude1"), status_row("claude2")), (), (), timezone.utc, AT)
        with patch.object(accounts, "read_status", return_value=reading):
            content = accounts_page.page()
        rendered = accounts_page.AccountsRender(content, .1, 200).with_recent_times((.1,))
        markup = page_frame.with_owner(rendered, "accounts", PAGE_OWNER, staff.StaffSnapshot((PAGE_OWNER,)),
                                       new_item_dialog.render)
        probe = r'''
(async()=>{
 if(nested) return;
 try{
  await painted();
  const popup=document.querySelector('[data-color-picker]');
  document.querySelector('[data-color-key="account.claude1"]').click();
  await until(()=>popup.open,'the color picker');
  await painted();
  check(pressNewItem('over the color picker')!==null,'The press reaches New item.');
  const capture=await newItemOver(popup,'the color picker');
  const snapshot=await capturedDocument(capture);
  check(capture.place===location.pathname && snapshot.querySelector('[data-color-picker][open][data-capture-modal]'),
   'The snapshot includes the open color picker.');
  check(!snapshot.querySelector('#review-new-item'),'The snapshot omits New item.');
  await closeNewItem(popup,'the color picker');
 }catch(error){failures.push(String(error));}
 await report();
})();'''
        page = markup.replace(b"</body>", b"<script>" + (WINDOW_PROBE + probe).encode() + b"</script></body>", 1)
        for browser in WINDOW_BROWSERS:
            with self.subTest(browser=browser):
                self.assertEqual(window_probe_results({"/console/accounts.html": page}, "/console/accounts.html", browser),
                                 [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_refresh_obeys_visibility_and_updates_the_load_time_and_data_age(self) -> None:
        reading = accounts.StatusReading((status_row("claude1"), replace(status_row("claude2"), selected_roles=("units",))),
            (), (), timezone.utc, AT, first_next_moves=first_moves(claude_move("units", "claude1")))
        with patch.object(accounts, "read_status", return_value=reading):
            content = accounts_page.page()
        initial = accounts_page.AccountsRender(content, 0.75, 200).with_recent_times((0.25, 0.75)).decode()
        fresh = accounts_page.AccountsRender(content, 0.6, 220).with_recent_times((0.6,)).decode()
        setup = '''<script>
const realFetch=fetch, intervals=new Map();let nextTimer=0, calls=0, visible='visible', tick=0;
Date.now=()=>214000;
Object.defineProperty(performance,'getEntriesByType',{value:()=>[{requestStart:100,responseEnd:350}]});
Object.defineProperty(performance,'now',{value:()=>{tick+=15001;return tick;}});
Object.defineProperty(document,'visibilityState',{get:()=>visible});
window.requestAnimationFrame=run=>setTimeout(()=>run(performance.now()),0);
window.setInterval=(load,ms)=>{intervals.set(++nextTimer,{load,ms});return nextTimer;};
window.clearInterval=id=>intervals.delete(id);
// A save fault report is not a page read.
window.fetch=async path=>{
 if(path===location.pathname+'?view=move-data') return {ok:false};
 if(path===PAGE_SAVE_REPORT) return {ok:true,json:async()=>({})};
 calls++;return {ok:true,text:async()=>FRESH_PAGE};
};
</script>'''.replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/")).replace(
            "PAGE_SAVE_REPORT", json.dumps(page_frame.PAGE_SAVE_REPORT_PATH))
        probe = '''<script>
(async()=>{
 const failures=[], check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>setTimeout(resolve,0))));
 const line=()=>document.querySelector('[data-page-status]');
 const state=()=>line().dataset.state;
 const timer=()=>[...intervals.values()].find(value=>value.ms===15000);
 try{
  if(document.readyState!=='complete') await new Promise(resolve=>addEventListener('load',resolve,{once:true}));
  await flush();
  check(state()==='Live' && line().textContent.includes('14 s ago') && line().textContent.includes('render 0.75 s'),'first timing');
  check(line().querySelector('[data-status-render]').title==='Median 0.50 s of the last 2 renders.','median hover text');
  check(timer(),'the Accounts interval');
  const swatch=document.querySelector('[data-color-key="account.claude1"]');
  swatch.scrollIntoView({block:'nearest',inline:'nearest'});
  frameElement.style.height='560px';
  const popup=document.querySelector('[data-color-picker]'), picker=popup.querySelector('#account-color-value');
  const area=popup.querySelector('[data-color-area]'), hue=popup.querySelector('#account-color-hue');
  const preview=popup.querySelector('[data-color-preview]');
  const pick=value=>{picker.value=value;picker.dispatchEvent(new Event('input',{bubbles:true}));};
  const key=(control,value,shiftKey=false)=>control.dispatchEvent(new KeyboardEvent('keydown',
   {key:value,shiftKey,bubbles:true,cancelable:true}));
  const label=()=>swatch.closest('tr').querySelector('[data-account-name] span');
  const nextTarget=()=>document.querySelector('.next-cell [data-color-text="account.claude1"]');
  const sameAccountColor=()=>nextTarget()?.style.color===label().style.color;
  const action=name=>popup.querySelector('[data-color-'+name+']');
  const original=label().style.color, originalSwatch=swatch.style.background;
  const row=swatch.closest('tr'), cell=swatch.closest('td');
  const headings=table=>[...document.querySelectorAll('table[aria-label="'+table+'"] thead th')].map(head=>{
   const copy=head.cloneNode(true);
   copy.querySelector('.sort-arrow')?.remove();
   return copy.textContent;
  });
  const heads=headings('Accounts'), roleHeads=headings('Roles');
  check(cell===row.cells[2] && row.cells[1].contains(label()) && heads[1]==='account' && heads[2]==='' && heads[3]==='left',
   'the swatch column without a heading sits between account and left');
  check(heads.slice(4,13).join(',')==='Fable left,used / hour,empty at,role,,next,weekly reset,resets,Fable resets',
   'Accounts keeps the quota, role, and reset columns in order');
  check(roleHeads.map(head=>head.trim()).join(',')==='role,,max context,busy, last 24 h,account,busy,idle,total,code mode',
   'Roles shows the max context column and the code mode column');
  check(getComputedStyle(cell).textAlign==='left' && getComputedStyle(swatch).marginLeft==='0px' &&
   Math.abs(swatch.getBoundingClientRect().left-cell.getBoundingClientRect().left-parseFloat(getComputedStyle(cell).paddingLeft))<1,
   'the swatch aligns with the cell content on the left');
  const other=document.querySelector('[data-color-key="account.claude2"]');
  const otherLabel=other.closest('tr').querySelector('[data-account-name] span'), otherColor=otherLabel.style.color;
  const normalFetch=window.fetch;let pendingRead;
  window.fetch=()=>new Promise(resolve=>pendingRead=resolve);
  timer().load();
  swatch.click();
  check(popup.open && document.activeElement===area && area.getBoundingClientRect().height>=130,
   'the swatch opens the visible picker before the click returns');await flush();
  pendingRead({ok:true,text:async()=>'<div data-accounts>old response</div>'});await flush();
  check(swatch.isConnected && popup.open,'an in-flight refresh cannot replace an open chooser');
  window.fetch=normalFetch;
  check(popup.open && picker.value===swatch.dataset.savedColor,'the picker starts with the saved color');
  check([...popup.querySelectorAll('input,button')].every(control=>
   getComputedStyle(control).fontFamily===getComputedStyle(popup).fontFamily &&
   getComputedStyle(control).fontSize===getComputedStyle(popup).fontSize),'the popup controls inherit its font');
  const rect=popup.getBoundingClientRect();
  check(rect.left>=0 && rect.right<=innerWidth && rect.top>=0 && rect.bottom<=innerHeight,'the popup fits a phone viewport');
  frameElement.style.width='280px';dispatchEvent(new Event('resize'));
  const narrow=popup.getBoundingClientRect();
  check(narrow.left>=0 && narrow.right<=innerWidth && popup.scrollWidth<=popup.clientWidth,
   'the picker fits a narrow phone without horizontal scrolling');
  const accountScroll=cell.closest('.scroll'), accountCard=accountScroll.closest('.card');
  check(accountScroll.scrollWidth>accountScroll.clientWidth && getComputedStyle(accountScroll).overflowX==='auto' &&
   accountScroll.getBoundingClientRect().right<=accountCard.getBoundingClientRect().right &&
   document.documentElement.scrollWidth<=innerWidth,'the wide Accounts table scrolls inside its card');
  frameElement.style.width='420px';dispatchEvent(new Event('resize'));
  swatch.scrollIntoView({block:'nearest',inline:'nearest'});dispatchEvent(new Event('scroll'));
  const aligned=popup.getBoundingClientRect();
  check(Math.abs(aligned.left-Math.max(8,Math.min(swatch.getBoundingClientRect().left,innerWidth-aligned.width-8)))<1,
   'the popup stays beside the swatch within the viewport');
  frameElement.style.width='';dispatchEvent(new Event('resize'));
  document.documentElement.dataset.theme='light';const light=getComputedStyle(popup).backgroundColor;
  document.documentElement.dataset.theme='dark';const dark=getComputedStyle(popup).backgroundColor;
  check(light!==dark,'the popup uses both themes');delete document.documentElement.dataset.theme;
  check(!popup.querySelector('input[type=color]') && hue.type==='range','the picker uses page controls instead of a native color input');
  check(preview.getBoundingClientRect().height>=56 && preview.getBoundingClientRect().width>200,
   'the dialog shows a large box of color');
  pick('#FF0000');
  check(picker.value==='#ff0000' && hue.value==='0' && preview.style.background==='rgb(255, 0, 0)',
   'typed hex updates the hue and the large color box');
  hue.value='120';hue.dispatchEvent(new Event('input',{bubbles:true}));
  check(picker.value==='#00ff00','the hue slider selects green');
  hue.value='240';hue.dispatchEvent(new Event('input',{bubbles:true}));
  check(picker.value==='#0000ff','the hue slider selects blue');
  key(hue,'Home');check(picker.value==='#ff0000','the hue slider supports the Home key');
  key(hue,'ArrowRight',true);check(hue.value==='10','the hue slider supports keyboard steps');
  key(hue,'ArrowLeft');check(hue.value==='9','the hue slider supports reverse keyboard steps');
  key(hue,'End');check(hue.value==='360' && picker.value==='#ff0000','the hue slider supports the End key');
  key(area,'ArrowLeft',true);key(area,'ArrowDown',true);
  check(area.getAttribute('aria-valuetext')==='Saturation 90%, brightness 90%' && picker.value==='#e61717',
   'area keys change saturation and brightness with an accessible value');
  key(area,'ArrowRight',true);key(area,'ArrowUp',true);
  check(picker.value==='#ff0000','area keys return to full saturation and brightness');
  const box=area.getBoundingClientRect();
  const point=(type,x,y)=>area.dispatchEvent(new PointerEvent(type,{pointerId:7,button:0,
   clientX:box.left+box.width*x,clientY:box.top+box.height*y,bubbles:true}));
  point('pointerdown',0,0);check(picker.value==='#ffffff','the area selects white at the upper left');
  point('pointermove',1,.5);check(picker.value==='#800000','a pointer drag changes saturation and brightness');
  point('pointermove',2,2);check(picker.value==='#000000','a pointer drag clamps at the area edges');
  point('pointerup',2,2);point('pointermove',1,0);
  check(picker.value==='#000000','a released pointer stops changing the pick');
  point('pointerdown',1,0);point('pointercancel',1,0);point('pointermove',0,0);
  check(picker.value==='#ff0000','a cancelled pointer stops changing the pick');
  pick('#234567');
  check(preview.style.background==='rgb(35, 69, 103)' && label().style.color===original &&
   swatch.style.background===originalSwatch,'a pick changes only the color box');
  pick('invalid');
  check(!picker.checkValidity() && action('try').disabled && action('save').disabled,
   'an invalid hex value cannot be tried or saved');
  // A held refresh still reads the page, so it can find a newer script. It does not change the view.
  pick('#123456');timer().load();await flush();
  check(calls===1 && swatch.isConnected && label().style.color===original && swatch.style.background===originalSwatch,
   'a held refresh reads the page and keeps the view and the pick unchanged');
  calls=0;action('try').click();
  check(popup.open && label().style.color==='rgb(18, 52, 86)' && swatch.style.background==='rgb(18, 52, 86)' && calls===0,
   'Try paints the account name and swatch without a request');
  check(swatch.dataset.savedColor==='#af875f','Try keeps the saved color unchanged');
  check(sameAccountColor(),'Try paints the next target with the account name color');
  pick('#234567');
  check(label().style.color==='rgb(18, 52, 86)' && preview.style.background==='rgb(35, 69, 103)',
   'a later pick keeps the last tried color on the page');
  check(otherLabel.style.color===otherColor,'Try keeps the other account color');
  check(state()==='Paused','the chooser pauses refresh');
  action('cancel').click();
  check(!popup.open && label().style.color===original && swatch.style.background===originalSwatch,'Cancel restores the saved color');
  check(sameAccountColor(),'Cancel restores the next target and account name to the same color');
  swatch.click();pick('#abcdef');action('try').click();
  popup.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
  check(!popup.open && label().style.color===original && swatch.style.background===originalSwatch,'Escape restores the saved color');
  swatch.click();
  check(popup.open && picker.value===swatch.dataset.savedColor,'a reopened picker starts with the saved color');
  pick('#654321');action('try').click();
  check(label().style.color==='rgb(101, 67, 33)' && swatch.style.background==='rgb(101, 67, 33)','Try applies a typed hex value');
  popup.dispatchEvent(new Event('cancel',{cancelable:true}));
  check(!popup.open && label().style.color===original && swatch.style.background===originalSwatch,'dialog cancel restores both saved colors');
  const beforeReopenedSaveFetch=window.fetch;let reopenedSave;
  window.fetch=(path,options)=>path.endsWith('/confirm') ? Promise.resolve(Response.json({})) : options?.method==='POST' ?
   new Promise(resolve=>reopenedSave=resolve) : beforeReopenedSaveFetch(path,options);
  swatch.click();pick('#123456');action('save').click();swatch.click();
  check(popup.open && picker.value==='#123456','the same account reopens with its pending color');
  pick('#654321');action('try').click();pick('invalid');
  reopenedSave(Response.json({reason:'reopened save failed'},{status:400}));await flush();
  check(label().style.color===original && swatch.style.background===originalSwatch && swatch.dataset.savedColor==='#af875f',
   'a failed save restores the account colors while its dialog remains open');
  check(popup.open && picker.value==='#af875f' && preview.style.background===originalSwatch && picker.checkValidity() &&
   !action('try').disabled && !action('save').disabled,'a failed save restores the reopened picker and its usable controls');
  check(line().textContent.includes('claude1: reopened save failed') && !line().querySelector('[data-color-save-error]').hidden,
   'a failed reopened save reports its error in the page status');
  check(swatch.isConnected && state()==='Paused','the reopened dialog keeps refresh paused after a failed save');
  pick('#234567');action('try').click();
  check(label().style.color==='rgb(35, 69, 103)' && swatch.style.background==='rgb(35, 69, 103)',
   'Try remains usable after the reopened save fails');
  action('cancel').click();
  check(!popup.open && label().style.color===original && swatch.style.background===originalSwatch,
   'Cancel restores the saved colors after the reopened save fails');
  window.fetch=beforeReopenedSaveFetch;
  const pageFetch=window.fetch, saves=[];
  window.fetch=(path,options)=>path.endsWith('/confirm') ? Promise.resolve(Response.json({})) : options?.method==='POST' ?
   new Promise((resolve,reject)=>saves.push({path,options,resolve,reject})) : pageFetch(path,options);
  swatch.click();picker.value='#123456';action('save').click();
  check(!popup.open && [...popup.querySelectorAll('input,button')].every(control=>!control.disabled),
   'Save closes the dialog before the POST completes');
  check(label().style.color==='rgb(18, 52, 86)' && swatch.style.background==='rgb(18, 52, 86)',
   'Save retains the new name and swatch colors');
  check(swatch.dataset.savedColor==='#af875f','a pending POST retains the previous saved color');
  check(sameAccountColor(),'a pending Save keeps the next target and account name the same color');
  check(saves.length===1 && saves[0].path===location.pathname && saves[0].options.method==='POST','Save posts to this page');
  const form=new URLSearchParams(saves[0].options.body);
  check(form.get('key')==='account.claude1' && form.get('value')==='#123456' && [...form.keys()].length===2 &&
   new Headers(saves[0].options.headers).get('Content-Type')==='application/x-www-form-urlencoded','Save sends the form fields');
  timer().load();dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));await flush();
  check(swatch.isConnected && state()==='Paused','a pending POST holds interval and visibility refreshes');
  other.click();
  check(popup.open && picker.value===other.dataset.savedColor,'another swatch opens while a save is pending');
  picker.value='#fedcba';action('save').click();
  check(!popup.open && saves.length===2,'another account saves without waiting for the first POST');
  const otherForm=new URLSearchParams(saves[1].options.body);
  check(otherForm.get('key')==='account.claude2' && otherForm.get('value')==='#fedcba','each pending POST retains its account and color');
  saves[1].resolve(Response.json({state:'saved'}));await flush();
  check(other.dataset.savedColor==='#fedcba' && otherLabel.style.color==='rgb(254, 220, 186)',
   'success stores the second account color');
  check(swatch.isConnected,'refresh remains held until every POST completes');
  other.click();
  saves[0].resolve(Response.json({reason:'tune: cannot publish'},{status:400}));await flush();
  check(popup.open && picker.value==='#fedcba','a failed earlier save keeps another account dialog open');
  check(label().style.color===original && swatch.style.background===originalSwatch && swatch.dataset.savedColor==='#af875f',
   'a failed POST restores its own name, swatch, and saved color');
  check(otherLabel.style.color==='rgb(254, 220, 186)' && other.dataset.savedColor==='#fedcba',
   'a failed earlier save preserves the other successful color');
  check(line().textContent.includes('claude1: tune: cannot publish') && !line().querySelector('[data-color-save-error]').hidden,
   'the page status line reports the save error');
  action('cancel').click();
  other.click();picker.value='#010203';action('save').click();
  swatch.click();picker.value='#abcdef';action('save').click();
  saves[2].reject(new Error('network unavailable'));await flush();
  check(other.dataset.savedColor==='#fedcba' && otherLabel.style.color==='rgb(1, 2, 3)' &&
   other.style.background==='rgb(1, 2, 3)','A lost request keeps the pressed color and the previous saved color.');
  check(label().style.color==='rgb(171, 205, 239)' && swatch.isConnected,'a network failure preserves another pending color and the refresh hold');
  check(!line().textContent.includes('network unavailable'),'The pending save shows no network error.');
  dispatchEvent(new Event('online'));await flush();
  const retry=saves.pop();
  check(new Headers(retry.options.headers).get('X-Undo-Request')===new Headers(saves[2].options.headers).get('X-Undo-Request'),
   'The retry keeps the request ID.');
  retry.resolve(Response.json({reason:'Choose a color.'},{status:400}));await flush();
  check(other.dataset.savedColor==='#fedcba' && otherLabel.style.color==='rgb(254, 220, 186)' &&
   other.style.background==='rgb(254, 220, 186)','A refusal restores the previous color.');
  swatch.click();
  saves[3].resolve(Response.json({state:'saved'}));await flush();
  check(popup.open && swatch.dataset.savedColor==='#abcdef' && swatch.isConnected,'success keeps a newly opened chooser intact');
  action('cancel').click();
  check(label().style.color==='rgb(171, 205, 239)','Cancel retains a color that saved while the chooser was open');
  swatch.click();picker.value='#234567';action('save').click();
  swatch.click();picker.value='#654321';action('save').click();
  check(saves.length===5 && !popup.open,'the same account queues another save without holding the dialog open');
  saves[4].resolve(Response.json({state:'saved'}));await flush();
  check(saves.length===6 && swatch.dataset.savedColor==='#234567' && label().style.color==='rgb(101, 67, 33)',
   'the same account publishes in order and retains its latest preview');
  other.click();
  saves[5].resolve(Response.json({reason:'later save failed'},{status:400}));await flush();
  check(popup.open && swatch.dataset.savedColor==='#234567' && label().style.color==='rgb(35, 69, 103)' &&
   swatch.style.background==='rgb(35, 69, 103)','a queued failure restores the previous successful color');
  action('cancel').click();
  swatch.click();picker.value='#abcdef';action('save').click();calls=0;
  saves[6].resolve(Response.json({state:'saved'}));await flush();
  check(swatch.dataset.savedColor==='#abcdef','success stores the chosen color before refresh');
  check(!popup.open && calls===1,'a successful save closes the popup and refreshes');
  const roles=[...document.querySelectorAll('[data-color-key="role.unit-director"]')];
  const roleWords=[...document.querySelectorAll('[data-color-text="role.unit-director"]')];
  const tables=nodes=>nodes.map(node=>node.closest('table').getAttribute('aria-label')).sort().join(',');
  check(tables(roles)==='Accounts,Accounts,Roles' && tables(roleWords)==='Accounts,Accounts,Models,Roles' &&
   roleWords.every(word=>word.textContent==='units' && word.style.color==='rgb(215, 175, 0)'),
   'Accounts and Roles show the units swatch and all three tables show the units label');
  roles[0].click();
  check(popup.open && picker.value==='#d7af00' && popup.querySelector('#color-title').textContent==='Change units color',
   'a role swatch opens the picker with the role color');
  pick('#102030');action('try').click();
  check(roles.every(button=>button.style.background==='rgb(16, 32, 48)') &&
   roleWords.every(word=>word.style.color==='rgb(16, 32, 48)') &&
   document.querySelector('[data-color-key="account.claude1"]').style.background==='rgb(175, 135, 95)',
   'Try paints every units swatch and word and keeps the account colors');
  action('cancel').click();
  check(roles.every(button=>button.style.background==='rgb(215, 175, 0)') &&
   roleWords.every(word=>word.style.color==='rgb(215, 175, 0)'),'Cancel restores every units color');
  roles[0].click();pick('#405060');action('save').click();
  const roleForm=new URLSearchParams(saves[7].options.body);
  check(roleForm.get('key')==='role.unit-director' && roleForm.get('value')==='#405060','Save posts the role key');
  saves[7].resolve(Response.json({reason:'role save failed'},{status:400}));await flush();
  check(roles.every(button=>button.dataset.savedColor==='#d7af00' && button.style.background==='rgb(215, 175, 0)') &&
   roleWords.every(word=>word.style.color==='rgb(215, 175, 0)') && line().textContent.includes('units: role save failed'),
   'a failed role save restores every units color and names the role');
  window.fetch=pageFetch;calls=0;
  timer().load();await flush();
  check(calls===1,'the interval loads once');
  check(state()==='Live' && line().textContent.includes('0 s ago') && line().textContent.includes('render 0.60 s'),'refresh timing and clock skew');
  visible='hidden';document.dispatchEvent(new Event('visibilitychange'));await flush();
  check(!timer() && calls===1,'a hidden tab stops its timer');
  visible='visible';document.dispatchEvent(new Event('visibilitychange'));await flush();
  check(!!timer() && calls===2,'a visible tab restarts and loads once');
  frameElement.hidden=true;timer().load();await flush();
  check(calls===2,'a hidden frame does not load');
  frameElement.hidden=false;
  const shown=(source,origin)=>dispatchEvent(new MessageEvent('message',{source,origin,data:'console-shown'}));
  shown(window,location.origin);shown(parent,'https://other.invalid');await flush();
  check(calls===2,'other messages do not load');
  shown(parent,location.origin);await flush();
  check(calls===3,'the console shows the page and loads once');
  const priorTimers=new Set(intervals.keys()),loads=[];
  const imagesRefresh=createPageRefresh(value=>{loads.push(value);});
  const added=[...intervals.entries()].filter(([id])=>!priorTimers.has(id));
  check(added.length===1 && added[0][1].ms===1000,'a page without seconds adds only the age timer');
  await imagesRefresh.refresh(true);check(loads.length===1 && loads[0]===true,'the helper keeps supersede');
  const pending=[];
  window.fetch=()=>new Promise(resolve=>pending.push(resolve));
  const load=timer().load;
  load();shown(parent,location.origin);
  check(pending.length===2,'two refreshes overlap');
  const response=(board,seconds,finished)=>({ok:true,text:async()=>
   `<div data-accounts>${board}</div><p data-page-status data-page-facts data-render-seconds="${seconds}" `+
   `data-read-at="${finished}" data-render-median="1.10" data-render-count="2"></p>`+studioDetailEnd});
  pending[1](response('newer board',1.2,210));await flush();
  const latest=()=>state()==='Live' && line().textContent.includes('4 s ago') && line().textContent.includes('render 1.20 s');
  check(document.querySelector('[data-accounts]').textContent==='newer board','the newer response updates the board');
  check(latest(),'the newer response updates the timing facts');
  pending[0](response('older board',0.8,190));await flush();
  check(document.querySelector('[data-accounts]').textContent==='newer board','a late older response keeps the newer board');
  check(latest(),'a late older response keeps the newer timing facts');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        page = initial.replace("<script>", setup + "<script>", 1).replace("</body>", probe + "</body>").encode()
        self.assertEqual(firefox_probe_results(page), [[]])


class ConsoleThemeTests(unittest.TestCase):
    def test_a_page_takes_the_theme_or_only_its_tokens_at_one_placeholder(self) -> None:
        self.assertEqual(console_theme.with_theme(f"<style>{console_theme.PLACEHOLDER}p{{}}</style>"),
                         f"<style>{console_theme.CSS}p{{}}</style>")
        self.assertEqual(console_theme.with_theme(f"<style>{console_theme.TOKENS_PLACEHOLDER}p{{}}</style>"),
                         f"<style>{console_theme.TOKENS}p{{}}</style>")
        self.assertTrue(console_theme.CSS.startswith(console_theme.TOKENS))
        # page_frame owns the main column and the page title.
        self.assertNotRegex(console_theme.CSS, r"(^|[}\n])(main|h1)\{")
        for source in ("<style></style>", console_theme.PLACEHOLDER + console_theme.TOKENS_PLACEHOLDER):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "needs one"):
                _ = console_theme.with_theme(source)


if __name__ == "__main__":
    _ = unittest.main()
