"""Test how /new_item sends a request and reports the List number."""
from __future__ import annotations

import io
import itertools
from base64 import b64decode
from http.client import HTTPConnection
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import unittest
from collections.abc import Callable, Mapping
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, NoReturn, cast, override
from unittest import mock
from urllib.parse import quote
from zoneinfo import ZoneInfo
from uuid import uuid4

from scripts.production.question_test_support import legacy_question_store
from scripts.production import list_destination
from scripts.production import list_records
from scripts.agents.remote import local_machine
from scripts.console_text import check as console_text
from scripts.console_text.test_support import accepting_console_text, real_review_question
from scripts.lib import conf, file_lock, prompt_ledger, ssh_command, transcripts
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.notify import review
from scripts.notify.test_review import FakeReviewer, question_batch, question_request, verdict
from scripts.notify.user_action import NoActionRequired
from scripts.production import investigation, record_store, staff, the_list, workflow
from scripts.production.staff_test_support import fixture_member
from scripts.production.test_prompt_record import absorbed_row, queued_row, typed_row
from scripts.review_links import (
    change_page, for_you, list_page, new_item, new_item_dialog, review_actions, review_items, review_page, review_submissions,
    send_hold, staff_names, test_new_item_dialog, test_review_submissions, test_serve,
)

from scripts.review_links.browser_test_support import firefox_probe_results


REPLY_TYPES = (new_item.ItemType.BUG, new_item.ItemType.QUESTION, new_item.ItemType.INVESTIGATION,
               new_item.ItemType.ENHANCEMENT, new_item.ItemType.PROPOSAL,
               new_item.ItemType.EFFICIENCY)

def member(identity: str, kind: staff.Kind, name: str, parent: staff.StaffRow | None = None) -> staff.StaffRow:
    reports: staff.ReportsTo | staff.StaffRoot = staff.ReportsTo(parent.id) if parent is not None else staff.StaffRoot()
    return staff.StaffRow(staff.StaffId(identity), kind, name, reports, current_session=staff.StaffId(identity))


DWIGHT = member("920b0a64-6eee-479e-8c07-e03e4dcd4ef6", "producer", "dwight")
BOB = member("2c1f7d2e-5a43-4a3e-9d0b-6f1f2b9e8c11", "producer", "bob")
SPACETIME = member("a0882376-677b-4da5-adbb-f11db9146021", "showrunner", "spacetime")
MODELS = member("f5636030-6745-4ff4-aeda-4c2773d18da8", "unit", "models", SPACETIME)
NATEDEV = member("96b016bf-87cf-4a19-af7a-77425852c2e2", "showrunner", "natedev")
POSTMASTER = member("e404d92e-8cc6-4714-952f-528c8de5cb7c", "unit", "postmaster", NATEDEV)
CARGO = member("4dbdb78e-a83b-4248-b8f9-ff278dcbc60c", "showrunner", "cargo-liner")
TILE = member("10000000-0000-4000-8000-000000000006", "unit", "tile", CARGO)
HIDDEN = member("10000000-0000-4000-8000-000000000007", "showrunner", "hidden")
CARGO_STYLE = member("10000000-0000-4000-8000-000000000008", "unit", "style", CARGO)
SPACETIME_STYLE = member("10000000-0000-4000-8000-000000000009", "unit", "style", SPACETIME)
MORTY = member("01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a", "producer", "morty")
ROWS = (DWIGHT, BOB, SPACETIME, MODELS, NATEDEV, POSTMASTER, CARGO, TILE, HIDDEN, CARGO_STYLE, SPACETIME_STYLE)
MEMBERS = staff.StaffSnapshot((*ROWS, staff.StaffRow.from_json({
    **MORTY.to_json(), staff.LEGACY_PRODUCER_MARK: MORTY.name,
})))
ADDRESS = for_you.ConsoleAddress("192.0.2.1", 8765)
EXCHANGE = new_item.exchange


def typed_new_item_row(arguments: str, moment: datetime) -> dict[str, object]:
    # Claude Code omits promptSource on this command row.
    return {
        "type": "user", "origin": {"kind": "human"}, "turnOrigin": "human",
        "isSidechain": False, "turnPosition": {"promptIndex": 1, "turnIndex": 1},
        "timestamp": moment.isoformat(), "message": {
            "role": "user",
            "content": "\n".join(("<command-message>new_item</command-message>",
                                 "<command-name>/new_item</command-name>",
                                 f"<command-args>{arguments}</command-args>")),
        },
    }


class CountedTranscript(io.BytesIO):
    def __init__(self, content: bytes) -> None:
        super().__init__(content)
        self.bytes_read: int = 0

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        data = super().read(size)
        self.bytes_read += len(data)
        return data


class SilentConnection:
    """Take the request, then give no reply."""

    def __init__(self, *_arguments: object, **_options: object) -> None:
        pass

    def request(self, *_arguments: object, **_options: object) -> None:
        pass

    def getresponse(self) -> NoReturn:
        raise TimeoutError("timed out")

    def close(self) -> None:
        pass


class HeldReply:
    """Give one reply of a scripted held send."""

    def __init__(self, status: int, fields: dict[str, object]) -> None:
        self.status: int = status
        self.body: bytes = json.dumps(fields).encode()

    def read(self) -> bytes:
        return self.body


class HeldConnection:
    """Hold a POST, answer one read with pending and the next read with the result."""

    requests: list[tuple[str, str]] = []
    replies: list[HeldReply] = []

    def __init__(self, *_arguments: object, **_options: object) -> None:
        pass

    def request(self, method: str, target: str, *_arguments: object, **_options: object) -> None:
        HeldConnection.requests.append((method, target))

    def getresponse(self) -> HeldReply:
        return HeldConnection.replies.pop(0)

    def close(self) -> None:
        pass


class FakeServer:
    """Answer the window's two requests without a socket."""

    def __init__(self) -> None:
        self.recipients: tuple[staff.StaffRow, ...] = (BOB, DWIGHT)
        self.posts: list[dict[str, object]] = []
        self.reads: int = 0
        self.list_number: int | None = 3
        self.review_key: str | None = "fixture-key"

    def exchange(self, _address: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str,
                 body: bytes = b"") -> new_item.ServerReply:
        if method == "GET":
            assert target == new_item.OPTIONS_TARGET
            self.reads += 1
            return new_item.ServerReply(200, {"token": "fixture-token", "recipients": [
                {"id": row.id, "name": row.name, "proposal": True} for row in self.recipients]})
        assert target == review_page.NEW_ITEM_PATH
        self.posts.append(cast(dict[str, object], json.loads(body)))
        fields: dict[str, object] = {"id": "I7", "version": "1"}
        if self.review_key is not None:
            fields["key"] = self.review_key
        if self.list_number is not None:
            fields["list_number"] = self.list_number
        return new_item.ServerReply(200, fields)


class ServerFixture(unittest.TestCase):
    """Patch the console server, the address and the producer map for each test."""

    config: Path = Path()
    folder: Path = Path()
    server: FakeServer = FakeServer()

    @override
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.folder / "producer_map.conf"
        _ = self.config.write_text("# The producer of a showrunner or of a unit.\n", encoding="utf-8")
        _ = write_config_fixture(self.folder / "review_links.conf")
        _ = write_config_fixture(self.folder / "user_zone.conf")
        _ = write_config_fixture(self.folder / "the_list.conf", "max_chars.title=200\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(self.folder),
                                                                        "NOTIFY_STATE_DIR": str(self.folder / "notify"),
                                                                        "XDG_STATE_HOME": str(self.folder / "state"),
                                                                        "HOME": str(self.folder), "CLAUDE_CONFIG_DIR": "",
                                                                        "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": ""})))
        self.enterContext(accepting_console_text())
        self.server = FakeServer()
        _ = self.enterContext(mock.patch.object(new_item, "exchange", side_effect=self.server.exchange))
        _ = self.enterContext(mock.patch.object(for_you, "console_address", return_value=ADDRESS))
        _ = self.enterContext(mock.patch("platform.system", return_value="Linux"))

    def map_row(self, row: staff.StaffRow, producer: staff.StaffRow) -> None:
        with self.config.open("a", encoding="utf-8") as stream:
            _ = stream.write(f"{row.id} = {producer.id}  # {row.name} = {producer.name}\n")

    def scheduled_members(self) -> staff.StaffSnapshot:
        document = self.config.parent / "natedev.md"
        _ = document.write_text("> **Status: PRODUCTION — running.**\n", encoding="utf-8")
        natedev = replace(NATEDEV, doc=staff.LiveDoc(local_machine(), document))
        return staff.StaffSnapshot(tuple(natedev if row == NATEDEV else row for row in ROWS) + (MORTY,))

    def run_main(self, *arguments: str) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = new_item.main([*arguments, "--session", "another-session"]) if arguments else new_item.main([])
        return code, output.getvalue(), errors.getvalue()


class NewItemTests(ServerFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(mock.patch.object(staff, "snapshot", return_value=MEMBERS))

    def test_fixture_keeps_the_name_of_an_inactive_producer(self) -> None:
        row = staff.snapshot().by_id(MORTY.id)
        assert row is not None
        self.assertEqual(row.name, "morty")
        self.assertTrue(row.awaits_legacy_removal)
        self.assertNotIn(row, staff.active(staff.snapshot(), "producer"))

    def test_no_arguments_print_the_usage(self) -> None:
        code, output, _ = self.run_main()
        self.assertEqual(code, new_item.Outcome.USAGE)
        self.assertEqual(output.splitlines(), [
            "/new_item <type> <assignee> <description> [extra, such as a time]",
            "Types: bug, question, investigation, proposal, efficiency, enhancement, feature, task, scheduled",
            "Assignee: a producer, a showrunner or a unit",
            "/new_item scheduled natedev Set the time zone back to Eastern time. Start Fri Nov 27 13:00.",
            "Resend a reply command: new_item.py resend-reply <item-id>",
        ])
        self.assertEqual((self.server.reads, self.server.posts), (0, []))

    def test_six_review_types_file_as_server_kinds(self) -> None:
        self.assertEqual([*new_item.ItemType, new_item_dialog.SCHEDULED_KIND],
                         ["bug", "question", "investigation", "proposal", "efficiency", "enhancement", "feature", "task",
                          "scheduled"])
        investigation = new_item_dialog.SubmissionKind.INVESTIGATION
        self.assertEqual(new_item.FILED_KINDS[new_item.ItemType.EFFICIENCY], investigation)
        for kind in new_item_dialog.SubmissionKind:
            self.assertEqual(new_item.FILED_KINDS[new_item.ItemType(kind.value)], kind)
        for item_type in new_item.ItemType:
            with self.subTest(item_type=item_type):
                code, output, _ = self.run_main(item_type.value.upper(), "bob", "Check the chart.")
                self.assertEqual(code, 0)
                self.assertEqual(output, f"{item_type.value.capitalize()} \u2192 bob. List item 3.\n")
                self.assertEqual(self.server.posts[-1]["kind"], new_item.FILED_KINDS[item_type])
                self.assertEqual(self.server.posts[-1]["notice"], {"kind": item_type.value, "from_command": True})
                words = "Efficiency: Check the chart." if item_type == new_item.ItemType.EFFICIENCY else "Check the chart."
                self.assertEqual(self.server.posts[-1]["words"], words)
        with self.assertRaises(SystemExit):
            _ = self.run_main("chore", "bob", "Check the chart.")

    def test_new_item_command_checks_title_before_saving_a_draft(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": SPACETIME.current_session}))
        title = "Show the next check ".ljust(200, "x")
        code, output, error = self.run_main("task", "bob", title + "x")
        self.assertEqual((code, output), (new_item.Outcome.FAILED, ""))
        self.assertIn("201 characters. The limit is 200.", error)
        self.assertIn("A title states the work to do.", error)
        self.assertEqual(self.server.posts, [])
        status = "Check " + "the display and " * 40 + "the settings."
        code, _, error = self.run_main("task", "bob", title + "\n" + status)
        self.assertEqual((code, error), (new_item.Outcome.FILED, ""))
        self.assertEqual(len(self.server.posts), 1)

    def test_new_item_command_sends_a_long_bug_or_enhancement_description(self) -> None:
        # List 2493: nate's words for a Bug or an Enhancement are the description, not a title.
        words = "Show the next check ".ljust(305, "x")
        for count, kind in enumerate(("bug", "enhancement"), 1):
            with self.subTest(kind=kind):
                code, _, error = self.run_main(kind, "bob", words)
                self.assertEqual((code, error), (new_item.Outcome.FILED, ""))
                self.assertEqual(len(self.server.posts), count)
                self.assertEqual(self.server.posts[-1]["words"], words)

    def test_scheduled_menu_and_custom_rules_save_the_named_owner_and_read_back(self) -> None:
        folder = self.config.parent
        staff_file = folder / "staff.json"
        members = self.scheduled_members()
        _ = staff_file.write_text(json.dumps({"schema": 1, "rows": [
            row.to_json() for row in staff.active(members, "producer")
        ]}))
        _ = write_config_fixture(folder / "console.conf", f"page.list.owner={MORTY.id}\n")
        _ = write_config_fixture(folder / "the_list.conf", "series_run_limit=730\nmax_tags=3\n")
        _ = (folder / "review_links.conf").write_text(
            "review_attachments_root=review-attachments\npage_typing_quiet_seconds=2\n")
        self.map_row(NATEDEV, DWIGHT)
        self.map_row(POSTMASTER, BOB)
        notices: list[tuple[staff.StaffId, str]] = []

        def send(recipient: staff.StaffRow, text: str, *, urgent: bool = False) -> None:
            self.assertTrue(urgent)
            notices.append((recipient.id, text))

        now = datetime(2026, 11, 23, 18, tzinfo=UTC)
        first_words = "Set the time zone back to Eastern time."
        words = "Check the account predictions."
        long_title = "Check the schedule ".ljust(199, "x") + "."
        monday = "Start Mon Nov 30 09:00."
        cases = (
            (NATEDEV, DWIGHT, first_words, "Start Fri Nov 27 13:00.", "",
             "2026-11-27T13:00:00-08:00", "", "Does not repeat"),
            (NATEDEV, DWIGHT, long_title, monday, "",
             "2026-11-30T09:00:00-08:00", "", "Does not repeat"),
            (NATEDEV, DWIGHT, "Check the queue?", monday, "",
             "2026-11-30T09:00:00-08:00", "", "Does not repeat"),
            (NATEDEV, DWIGHT, words, monday, "Does not repeat.",
             "2026-11-30T09:00:00-08:00", "", "Does not repeat"),
            (NATEDEV, DWIGHT, words, monday, "Repeat Daily.",
             "2026-11-30T09:00:00-08:00", "FREQ=DAILY", "Repeats: Daily"),
            (NATEDEV, DWIGHT, words, monday, "Repeat Weekly on Monday.",
             "2026-11-30T09:00:00-08:00", "FREQ=WEEKLY;BYDAY=MO", "Repeats: Weekly on Monday"),
            (NATEDEV, DWIGHT, words, monday, "Repeat Monthly on the last Monday.",
             "2026-11-30T09:00:00-08:00", "FREQ=MONTHLY;BYDAY=-1MO", "Repeats: Monthly on the last Monday"),
            (NATEDEV, DWIGHT, words, monday, "Repeat Annually on November 30.",
             "2026-11-30T09:00:00-08:00", "FREQ=YEARLY", "Repeats: Annually on November 30"),
            (NATEDEV, DWIGHT, words, monday, "Repeat Every weekday (Monday to Friday).",
             "2026-11-30T09:00:00-08:00", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
             "Repeats: Every weekday (Monday to Friday)"),
            (POSTMASTER, BOB, words, monday, "Repeat every 2 weeks on Monday and Thursday.",
             "2026-11-30T09:00:00-08:00", "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH",
             "Repeats: Every 2 weeks on Monday and Thursday"),
            (NATEDEV, DWIGHT, words, monday, "Repeat every 3 months on the same day number. Ends after 13 occurrences.",
             "2026-11-30T09:00:00-08:00", "FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=30;COUNT=13",
             "Repeats: Every 3 months on day 30 for 13 runs"),
            (NATEDEV, DWIGHT, words, monday, "Repeat every 3 months on the same weekday of the month. Ends never.",
             "2026-11-30T09:00:00-08:00", "FREQ=MONTHLY;INTERVAL=3;BYDAY=-1MO",
             "Repeats: Every 3 months on the last Monday"),
            (BOB, BOB, words, "Start 2026-11-30T09:00 America/New_York.",
             "Repeat every 2 days. Ends on Mar 15, 2027.", "2026-11-30T09:00:00-05:00",
             "FREQ=DAILY;INTERVAL=2;UNTIL=20270316T035959Z", "Repeats: Every 2 days until Mar 15, 2027"),
            (NATEDEV, DWIGHT, words, "Start 2026-11-30T09:00+02:00.", "Repeat every 2 years.",
             "2026-11-30T09:00:00+02:00", "FREQ=YEARLY;INTERVAL=2", "Repeats: Every 2 years on November 30"),
            (NATEDEV, DWIGHT, words, "Start Sun Nov 7 2027 01:30-08:00[America/Los_Angeles].", "Repeat Daily.",
             "2027-11-07T01:30:00-08:00", "FREQ=DAILY", "Repeats: Daily"),
            (NATEDEV, DWIGHT, words, "Start Mon Feb 22 2027 09:00.", "Repeat Monthly on the fourth Monday.",
             "2027-02-22T09:00:00-08:00", "FREQ=MONTHLY;BYDAY=4MO", "Repeats: Monthly on the fourth Monday"),
            (NATEDEV, DWIGHT, words, "Start Mon Feb 22 2027 09:00.", "Repeat Monthly on the last Monday.",
             "2027-02-22T09:00:00-08:00", "FREQ=MONTHLY;BYDAY=-1MO", "Repeats: Monthly on the last Monday"),
            (MORTY, MORTY, words, monday, "Repeat daily after 730 occurrences.",
             "2026-11-30T09:00:00-08:00", "FREQ=DAILY;COUNT=730", "Repeats: Daily for 730 runs"),
        )
        with (mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(folder / "state"),
                                          "STAFF_FILE": str(staff_file), "USER_ZONE": "America/Los_Angeles",
                                          "REVIEW_LINKS_ROOT": str(folder / "review")}),
              mock.patch.object(staff, "snapshot", return_value=members),
              mock.patch.object(the_list, "_send_assignment_notice", side_effect=send),
              mock.patch.object(the_list, "now", return_value=now)):
            with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": SPACETIME.current_session}):
                code, output, errors = self.run_main("scheduled", NATEDEV.name, f"{long_title[:-1]}x. {monday}")
            self.assertEqual((code, output), (new_item.Outcome.REFUSED, ""))
            self.assertIn("201 characters. The limit is 200.", errors)
            self.assertIn("A title states the work to do.", errors)
            self.assertEqual(the_list.records(MORTY.id), [])
            self.assertEqual(notices, [])
            for number, (owner, producer, instruction, start_words, repeat, stamp, rule, readback) in enumerate(cases, 1):
                with self.subTest(start=start_words, repeat=repeat):
                    notices.clear()
                    arguments = ("scheduled", owner.name, f"{instruction} {start_words} {repeat}".strip())
                    code, preview, errors = self.run_main(*arguments, "--preview")
                    self.assertEqual((code, errors), (0, ""))
                    self.assertEqual(len(the_list.records(MORTY.id)), number - 1)
                    code, output, errors = self.run_main(*arguments)
                    self.assertEqual(code, 0)
                    item = list_records.load(MORTY.id, f"L{number}")
                    self.assertIs(item.state, list_records.ItemState.SCHEDULED)
                    self.assertIs(item.new_item_draft_id, review_submissions.NoNewItemDraft.ABSENT)
                    schedule = item.schedule
                    if isinstance(schedule, list_records.ScheduledSeries):
                        run, rrule = schedule.first, schedule.rule.rrule
                    else:
                        assert isinstance(schedule, list_records.ScheduledRun)
                        run, rrule = schedule, ""
                    self.assertEqual((item.owner, run.words, run.start.isoformat(), rrule),
                                     (owner.id, instruction, stamp, rule))
                    self.assertEqual(item.title, "Check the schedule…" if instruction == long_title else instruction)
                    self.assertEqual(the_list.item_description(item), instruction)
                    self.assertEqual(item.producer, producer.id)
                    self.assertEqual(item.unit, owner.name if owner.kind == "unit" else "")
                    self.assertEqual(item.log[0].source, "nate via /new_item")
                    if owner is BOB:
                        self.assertIn("the owner has no current showrunner staff row", errors)
                        self.assertIn("At least one assignment notice failed. The List item is saved.", output)
                        expected = [BOB.id]
                    elif producer is MORTY:
                        self.assertEqual(errors, "")
                        expected = []
                    else:
                        self.assertEqual(errors, "")
                        expected = [producer.id, NATEDEV.id]
                    self.assertEqual([target for target, _ in notices], expected)
                    for notice_target, text in notices:
                        self.assertIn(f"item {number}: {instruction}", text, notice_target)
                        self.assertNotIn(instruction + ".", text, notice_target)
                    zone = ("America/New_York" if owner is BOB else "America/Los_Angeles")
                    if not start_words.endswith("+02:00."):
                        self.assertEqual(run.start.tzinfo, ZoneInfo(zone))
                    self.assertEqual(preview.splitlines()[1:], [readback])
                    self.assertIn(stamp[11:16], preview.splitlines()[0])
                    if number == 1:
                        self.assertEqual(preview.splitlines()[0], "Starts: Fri Nov 27 2026 13:00 PST")
                    if owner is BOB:
                        self.assertEqual(preview.splitlines()[0], "Starts: Mon Nov 30 2026 09:00 EST (06:00 PST)")
                    self.assertEqual(output.splitlines()[:2], preview.splitlines())
                    self.assertIn(f"List item {number}.", output.splitlines()[2])
            with self.subTest(recovery="closed Scheduled item"):
                before = the_list.records(MORTY.id, include_closed=True)
                draft_id = new_item_dialog.ScheduledDraftId("s1-" + "c" * 32)
                request = new_item_dialog.ScheduledSubmission(
                    draft_id, MORTY.id, f"{words} {monday}", "list")
                saved = new_item.submit_scheduled(request)
                closed = the_list.close(MORTY.id, saved.id, "The user cancelled this item.", source="morty")
                receipts = list((folder / "review-attachments").glob(f"**/{draft_id.value}/receipt.json"))
                self.assertEqual(len(receipts), 2)
                for receipt in receipts:
                    receipt.unlink()
                self.assertEqual(new_item.submit_scheduled(request), saved)
                self.assertEqual(list_records.load(MORTY.id, saved.id), closed)
                self.assertEqual(closed.new_item_draft_id, review_submissions.NewItemDraft(draft_id, saved.claim))
                self.assertCountEqual(the_list.records(MORTY.id, include_closed=True), [*before, closed])
        self.assertEqual((self.server.reads, self.server.posts), (0, []))

    def test_scheduled_refuses_past_times_and_repeats_outside_the_menu(self) -> None:
        self.map_row(NATEDEV, BOB)
        _ = write_config_fixture(self.config.parent / "the_list.conf", "series_run_limit=730\nmax_tags=3\n")
        now = datetime(2026, 11, 23, 18, tzinfo=UTC)
        cases = (
            ("Start Fri Nov 20 13:00.", "The start must be in the future."),
            ("Start Fri Nov 27 13:00. Repeat twice a day.", "Use a repeat from the List menu or a Custom repeat."),
            ("Start Sun Nov 7 2027 01:30 America/Los_Angeles.", "This start time occurs twice. Give its UTC offset and time zone."),
            ("Start 2027-11-07T01:30-06:00[America/Los_Angeles].", "The start offset does not match its time zone."),
            ("Start Mon Feb 22 2027 09:00. Repeat every month on the same weekday.",
             "Choose the fourth Monday or the last Monday."),
            ("Start Fri Nov 27 13:00. Repeat daily after 731 occurrences.", "The repeat exceeds the series limit of 730 runs."),
        )
        with (mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.config.parent / "state"),
                                          "USER_ZONE": "America/Los_Angeles"}),
              mock.patch.object(the_list, "now", return_value=now)):
            for start, reason in cases:
                for flags in ((), ("--preview",)):
                    with self.subTest(start=start, flags=flags):
                        code, output, errors = self.run_main("scheduled", "natedev", f"Check the chart. {start}", *flags)
                        self.assertEqual((code, output, errors), (new_item.Outcome.REFUSED, "", f"new_item: {reason}\n"))
            available = self.scheduled_members()
            for target, owner in ((BOB, NATEDEV), (NATEDEV, NATEDEV), (POSTMASTER, POSTMASTER)):
                for reason in ("exit", "pending retirement"):
                    if reason == "exit":
                        exited = staff.Exited("2026-11-20", "nate", "Test exit")
                        members = replace(available, rows=tuple(replace(row, exited=exited) if row.id == target.id
                                                               else row for row in available.rows))
                    else:
                        members = replace(available, pending_retire=(target.id,))
                    with self.subTest(target=target.name, reason=reason), mock.patch.object(staff, "snapshot", return_value=members):
                        result = self.run_main("scheduled", owner.name, "Check the chart. Start Fri Nov 27 13:00.")
                        self.assertEqual(result, (new_item.Outcome.REFUSED, "",
                                                  f"new_item: {target.name} is unavailable. Choose another recipient.\n"))
            self.assertEqual(the_list.records(MORTY.id), [])
        self.assertEqual((self.server.reads, self.server.posts), (0, []))

    def test_a_producer_assignee_has_no_lookup(self) -> None:
        code, output, _ = self.run_main("bug", "bob", "A waiting row has no drag grip.")
        self.assertEqual((code, output), (0, "Bug \u2192 bob. List item 3.\n"))
        self.assertEqual(self.server.posts[0]["recipient_id"], BOB.id)
        self.assertEqual(self.server.posts[0]["assignee_id"], BOB.id)

    def test_command_filing_attributes_only_words_typed_outside_a_paste(self) -> None:
        transcript = self.folder / ".claude" / "projects" / "fixture" / f"{SPACETIME.current_session}.jsonl"
        transcript.parent.mkdir(parents=True)
        _ = write_config_fixture(conf.path("prompt_ledger"), f"directory={self.folder / 'ledger'}\n")
        now = datetime.now(UTC)
        typed = "Keep the labels visible."
        pasted = "Change the colors in the chart."
        prompt = f"{typed}\n<pasted_content>\n{pasted}\n</pasted_content>"
        _ = transcript.write_text(json.dumps(typed_row(prompt, now)) + "\n", encoding="utf-8")
        prompt_ledger.append(transcript.stem, prompt, now)
        with (mock.patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.folder))),
              mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": SPACETIME.current_session})):
            for description, author in ((typed, "nate"), (pasted, "filer")):
                with self.subTest(description=description):
                    code, _, errors = self.run_main("bug", "bob", description)
                    self.assertEqual((code, errors), (new_item.Outcome.FILED, ""))
                    self.assertEqual(self.server.posts[-1]["notice"], {
                        "kind": "bug", "from_command": True,
                        "filing": {"filer": {"staff_id": SPACETIME.id}, "words": author},
                    })

    def test_typed_new_item_requires_the_full_command_and_reads_only_the_transcript_tail(self) -> None:
        session = SPACETIME.current_session
        transcript = self.folder / ".claude" / "projects" / "fixture" / f"{session}.jsonl"
        transcript.parent.mkdir(parents=True)
        _ = write_config_fixture(conf.path("prompt_ledger"), f"directory={self.folder / 'ledger'}\n")
        now = datetime.now(UTC)
        description = "Keep the chart labels."
        pasted = "Hide the chart totals."
        arguments = f"bug bob {description}\n<pasted_content>\n{pasted}\n</pasted_content>"
        row = json.dumps(typed_new_item_row(arguments, now)).encode()
        _ = transcript.write_bytes(row)
        filing_words = cast(Callable[[str, str], new_item_dialog.FilingWords], getattr(new_item, "_filing_words"))
        with mock.patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.folder))):
            prompt_ledger.append(session, arguments, now)
            prompt_ledger.append(session, f"/new_item bug bob {description}", now)
            self.assertEqual(filing_words(session, description), new_item_dialog.FilingWords.FILER)
            prompt_ledger.append(session, f"/new_item {arguments}", now)
            self.assertEqual(filing_words(session, pasted), new_item_dialog.FilingWords.FILER)

            history = (json.dumps({"type": "assistant", "message": "x" * 1024}) + "\n").encode() * 8192
            stream = CountedTranscript(history + row)
            with mock.patch.object(transcripts, "open_transcript", return_value=stream):
                self.assertEqual(filing_words(session, description), new_item_dialog.FilingWords.NATE)
            self.assertEqual(stream.bytes_read, 64 * 1024)

    def test_new_item_presents_the_first_line_to_the_model_once(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": SPACETIME.current_session}))
        title = "the new item tool must not refuse you"
        facts = "1. The preview stays open.\n2. The List keeps your words."
        words = f"{title}\n\n{facts}"
        guide = FakeReviewer(verdict(review.Draft("example", "0", "", NoActionRequired(), words, False)))

        def read(key: review.QuestionKey, draft: str, *, console_kind: str) -> review.QuestionOutcome:
            return real_review_question(key, draft, runner=guide, console_kind=console_kind)

        def judge(*_args: object, system_prompt: str, prompt: str, **_options: object) -> review.StructuredCall:
            self.assertEqual(prompt.count(title), 1)
            self.assertIn("use the first line of draft", system_prompt)
            request = question_request(prompt)
            self.assertEqual(request["draft"], f"## {title}\n\n{facts}")
            self.assertEqual(request["parts"]["1"], {"role": "title", "text": ""})
            return question_batch(request)

        with (mock.patch.object(review, "review_question", side_effect=read),
              mock.patch.object(review, "GUIDE", self.folder),
              mock.patch.object(review, "review_timeout_seconds", return_value=10.0),
              mock.patch.object(review, "reviewer_environment", return_value=({}, "fixture")),
              mock.patch.object(review, "reviewer_binary", return_value=review.ResolvedReviewerBinary(self.folder / "claude")),
              mock.patch.object(review, "structured_call", side_effect=judge) as reader):
            outcome, _, errors = self.run_main("question", "bob", words)
        self.assertEqual((outcome, errors), (0, ""))
        reader.assert_called_once()
        posted, = self.server.posts
        self.assertEqual(posted["words"], words)

    def test_new_item_reviews_a_command_title_before_adding_its_heading(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": SPACETIME.current_session}))
        with mock.patch.object(review, "review_question") as reader:
            for kind in ("proposal", "efficiency"):
                with self.subTest(kind=kind):
                    outcome, _, errors = self.run_main(kind, "bob", "`cargo check`", "The preview stays open.")
                    self.assertEqual(outcome, new_item.Outcome.FAILED)
                    self.assertIn("command-for-user-only: `cargo check`", errors)
        # List 2474: the fixed-rule refusal also gives the model feedback.
        self.assertEqual(reader.call_count, 2)
        self.assertEqual(self.server.posts, [])

    def test_new_item_accepts_a_repeat_after_model_feedback(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": SPACETIME.current_session}))
        words = "Keep the preview open."
        refused = review.QuestionReviewFailed("", ("Name the page.",))
        with mock.patch.object(review, "review_question", return_value=refused) as reader:
            for retry in (words, "Keep the image preview open."):
                with self.subTest(retry=retry):
                    before = len(self.server.posts)
                    reader.reset_mock()
                    outcome, _, errors = self.run_main("proposal", "bob", words)
                    self.assertEqual(outcome, new_item.Outcome.FAILED)
                    self.assertIn("Name the page.", errors)
                    self.assertEqual(len(self.server.posts), before)
                    outcome, _, errors = self.run_main("proposal", "bob", retry)
                    self.assertEqual((outcome, errors), (0, ""))
                    reader.assert_called_once()
                    self.assertEqual(len(self.server.posts), before + 1)
                    self.assertEqual(self.server.posts[-1]["words"], retry)
        first, second = self.server.posts
        self.assertNotEqual(first["request_id"], second["request_id"])

    def test_a_showrunner_with_a_row_files_nate_extra_words_as_written(self) -> None:
        self.map_row(SPACETIME, DWIGHT)
        code, output, _ = self.run_main("question", "spacetime", "Can the server start with no saved world?",
                                        "Answer by Monday.")
        self.assertEqual(code, 0)
        self.assertEqual(output, "Question → spacetime. Producer: dwight (set for spacetime). "
                         + "List item 3.\n")
        self.assertEqual(self.server.posts[0]["words"], "Can the server start with no saved world?\n\nAnswer by Monday.")
        self.assertEqual(self.server.posts[0]["assignee_id"], SPACETIME.id)

    def test_a_unit_uses_its_showrunner_row(self) -> None:
        self.map_row(SPACETIME, DWIGHT)
        code, output, _ = self.run_main("bug", "models", "The frame time graph has a gap.")
        self.assertEqual(code, 0)
        self.assertEqual(output, "Bug → models, a unit of spacetime. Producer: dwight (from spacetime). "
                         + "List item 3.\n")
        self.assertEqual(self.server.posts[0]["recipient_id"], DWIGHT.id)
        self.assertEqual(self.server.posts[0]["assignee_id"], MODELS.id)

    def test_a_unit_under_a_producer_omits_the_repeated_source(self) -> None:
        showrunner = replace(SPACETIME, parent=staff.ReportsTo(DWIGHT.id))
        members = replace(MEMBERS, rows=tuple(showrunner if row.id == showrunner.id else row for row in MEMBERS.rows))
        with mock.patch.object(staff, "snapshot", return_value=members):
            code, output, errors = self.run_main("bug", "models", "The frame time graph has a gap.")
        self.assertEqual((code, output, errors),
                         (0, "Bug → models, a unit of spacetime. Producer: dwight. List item 3.\n", ""))
        self.assertEqual(self.server.posts[0]["recipient_id"], DWIGHT.id)

    def test_a_unit_row_wins_over_its_showrunner_row(self) -> None:
        self.map_row(NATEDEV, DWIGHT)
        self.map_row(POSTMASTER, BOB)
        code, output, _ = self.run_main("proposal", "postmaster", "One phone text for each nightly result.")
        self.assertEqual(code, 0)
        self.assertEqual(output, "Proposal → postmaster, a unit of natedev. Producer: bob (set for postmaster). "
                         + "List item 3.\n")
        self.assertEqual(self.server.posts[0]["recipient_id"], BOB.id)
        self.assertEqual(self.server.posts[0]["assignee_id"], POSTMASTER.id)

    def test_an_item_for_this_session_says_so(self) -> None:
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": DWIGHT.id}):
            receipt = self.run_main("investigation", "dwight", "The status of item 65 is old.")
        self.assertEqual(receipt, (0, "Investigation → dwight, this session. List item 3.\n", ""))

    def test_a_unit_receipt_uses_the_reply_recipients_session(self) -> None:
        self.map_row(SPACETIME, DWIGHT)
        for caller, delivery in ((MODELS, ""), (SPACETIME, ""),
                                 (DWIGHT, " Reply command goes to dwight, this session.")):
            with (self.subTest(caller=caller.name),
                  mock.patch.dict(os.environ, {"CODEX_THREAD_ID": caller.current_session})):
                receipt = self.run_main("bug", "models", "The frame time graph has a gap.")
                self.assertEqual(receipt,
                                 (0, "Bug → models, a unit of spacetime. Producer: dwight (from spacetime). "
                                  + f"List item 3.{delivery}\n", ""))
                self.assertEqual(self.server.posts[-1]["recipient_id"], DWIGHT.id)

    def test_the_receipt_uses_the_owner_returned_by_the_server(self) -> None:
        def exchange(address: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str,
                     body: bytes = b"") -> new_item.ServerReply:
            reply = self.server.exchange(address, method, target, body)
            if method == "POST":
                return replace(reply, fields={**reply.fields, "reply_owner": BOB.id})
            return reply

        with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": BOB.current_session}),
              mock.patch.object(new_item, "exchange", side_effect=exchange)):
            receipt = self.run_main("bug", "dwight", "The frame time graph has a gap.")
        self.assertEqual(self.server.posts[-1]["recipient_id"], DWIGHT.id)
        self.assertEqual(receipt, (0, "Bug → dwight. List item 3. Reply command goes to bob, this session.\n", ""))

    def test_a_session_argument_cannot_replace_an_unknown_caller(self) -> None:
        output, errors = io.StringIO(), io.StringIO()
        with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": str(uuid4())}),
              redirect_stdout(output), redirect_stderr(errors)):
            code = new_item.main(["bug", "dwight", "The status of item 65 is old.", "--session", DWIGHT.id])
            self.assertEqual((code, output.getvalue(), errors.getvalue().splitlines()), (new_item.Outcome.REFUSED, "", [
                "new_item: The New item session has no staff row. Use --for-nate only to relay nate's request."]))
            self.assertEqual((self.server.reads, self.server.posts), (0, []))
            code = new_item.main(["bug", "dwight", "The status of item 65 is old.", "--for-nate"])
        self.assertEqual(code, new_item.Outcome.FILED)
        self.assertNotIn("caller", self.server.posts[0])

    def test_the_mac_forwarded_session_resolves_the_live_codex_caller(self) -> None:
        owner = replace(BOB, ownership=staff.RecordedOwnership(7, "codex", "mac"))
        members = staff.StaffSnapshot((owner,))
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": owner.current_session}):
            caller = new_item.current_filing_caller(staff.caller_identity(), members)
        self.assertEqual(caller, staff.LegacyOwner(owner))
        proof = new_item.filing_identity(caller)
        assert isinstance(proof, new_item.RegisteredFilingCaller)
        self.assertEqual(new_item.filing_author(proof.fields(), members), owner)

    def test_a_showrunner_with_no_row_asks_and_files_nothing(self) -> None:
        for kind, words in (
                ("investigation", "Why does the tile test take 4 minutes?"),
                ("scheduled", "Check the chart. Start 2099-11-30T09:00Z.")):
            with self.subTest(kind=kind):
                code, output, _ = self.run_main(kind, "cargo-liner", words)
                self.assertEqual(code, new_item.Outcome.NO_PRODUCER)
                self.assertEqual(output, "cargo-liner has no producer yet. Which producer?\ndwight / bob\n")
        self.assertEqual((self.server.reads, self.server.posts), (0, []))

    def test_a_unit_with_no_row_asks_about_both(self) -> None:
        code, output, _ = self.run_main("bug", "tile", "The tile demo clips the last column.")
        self.assertEqual(code, new_item.Outcome.NO_PRODUCER)
        self.assertEqual(output, "tile is a unit of cargo-liner. Neither has a producer yet. Which producer?\n"
                         + "dwight / bob\n")
        self.assertEqual(self.server.posts, [])

    def test_an_unknown_name_asks_and_files_nothing(self) -> None:
        code, output, _ = self.run_main("bug", "til", "The demo clips the last column.")
        self.assertEqual(code, new_item.Outcome.UNKNOWN_NAME)
        self.assertEqual(output, 'No session has the name "til". Do you mean tile, a unit of cargo-liner? yes / a different name\n')
        for kind, words in (
                ("bug", "The demo clips the last column."),
                ("scheduled", "Check the chart. Start 2099-11-30T09:00Z.")):
            with self.subTest(kind=kind):
                code, output, _ = self.run_main(kind, "qqqq", words)
                self.assertEqual((code, output), (new_item.Outcome.UNKNOWN_NAME, 'No session has the name "qqqq".\n'))
        self.assertEqual((self.server.reads, self.server.posts), (0, []))

    def test_a_name_with_many_matches_asks_which_one(self) -> None:
        code, output, _ = self.run_main("bug", "style", "The demo clips the last column.")
        self.assertEqual(code, new_item.Outcome.UNKNOWN_NAME)
        self.assertEqual(output, 'More than one session has the name "style": cargo-liner/style, spacetime/style. Which one?\n')
        self.assertEqual((self.server.reads, self.server.posts), (0, []))

    def test_a_guess_that_many_sessions_share_asks_which_one(self) -> None:
        code, output, _ = self.run_main("bug", "styl", "The demo clips the last column.")
        self.assertEqual(code, new_item.Outcome.UNKNOWN_NAME)
        self.assertEqual(output, 'No session has the name "styl". More than one session has the name "style": '
                         + "cargo-liner/style, spacetime/style. Which one?\n")
        self.assertEqual((self.server.reads, self.server.posts), (0, []))

    def test_a_stale_row_asks_for_its_holder_and_files_nothing(self) -> None:
        self.map_row(NATEDEV, DWIGHT)
        self.map_row(POSTMASTER, MORTY)
        for kind, words in (
                ("proposal", "One phone text for each nightly result."),
                ("scheduled", "Check the chart. Start 2099-11-30T09:00Z.")):
            with self.subTest(kind=kind):
                code, output, _ = self.run_main(kind, "postmaster", words)
                self.assertEqual(code, new_item.Outcome.NO_PRODUCER)
                self.assertEqual(output, "The row of postmaster names morty, who is not active. Which producer for postmaster?\n"
                                 + "dwight / bob\n")
        self.assertEqual((self.server.reads, self.server.posts), (0, []))

    def test_a_member_with_no_to_row_producer_is_refused(self) -> None:
        self.map_row(HIDDEN, DWIGHT)
        self.server.recipients = (BOB,)
        code, _, errors = self.run_main("bug", "hidden", "Fix the chart.")
        self.assertEqual(code, new_item.Outcome.REFUSED)
        self.assertIn("dwight is not in the To row: bob", errors)
        self.assertEqual(self.server.posts, [])

    def test_a_server_that_does_not_answer_gives_one_error_line(self) -> None:
        self.map_row(SPACETIME, DWIGHT)
        with mock.patch.object(new_item, "exchange", side_effect=new_item.ServerUnavailable("the console server does not answer")):
            code, output, errors = self.run_main("bug", "spacetime", "Fix the chart.")
        self.assertEqual((code, output, errors), (1, "", "new_item: the console server does not answer\n"))
        lookup = subprocess.CalledProcessError(1, ["tailscale"])
        with mock.patch.object(for_you, "console_address", side_effect=lookup):
            code, output, errors = self.run_main("bug", "spacetime", "Fix the chart.")
        self.assertEqual((code, output), (1, ""))
        self.assertTrue(errors.startswith("new_item: cannot find the console server address: "), errors)

        self.map_row(POSTMASTER, MORTY)
        cases = (
            ("cargo-liner", "cargo-liner has no producer yet. Which producer?"),
            ("postmaster", "The row of postmaster names morty, who is not active. Which producer for postmaster?"),
        )
        for assignee, question in cases:
            with self.subTest(assignee=assignee), mock.patch.object(for_you, "console_address", side_effect=lookup):
                result = self.run_main("bug", assignee, "Fix the chart.")
                self.assertEqual(result, (new_item.Outcome.NO_PRODUCER, f"{question}\ndwight / bob\n", ""))
        self.assertEqual((self.server.reads, self.server.posts), (0, []))

    def test_a_post_without_a_reply_says_that_a_second_run_is_safe(self) -> None:
        with mock.patch("scripts.review_links.new_item.HTTPConnection", new=SilentConnection):
            cases: tuple[tuple[Literal["GET", "POST"], bool], ...] = (("POST", True), ("GET", False))
            for method, expected in cases:
                with self.subTest(method=method), self.assertRaises(new_item.ServerUnavailable) as caught:
                    _ = EXCHANGE(ADDRESS, method, review_page.NEW_ITEM_PATH, b"{}")
                self.assertEqual(new_item.MAY_BE_FILED in str(caught.exception), expected)

    def test_a_held_post_waits_for_the_result_of_its_hold(self) -> None:
        HeldConnection.requests = []
        HeldConnection.replies = [HeldReply(202, {"hold": "h1", "reason": "held"}), HeldReply(202, {"pending": True}),
                                  HeldReply(201, {"id": "L5"})]
        # The fixture replaces exchange, and the reads of the hold go through it.
        with (mock.patch("scripts.review_links.new_item.HTTPConnection", new=HeldConnection),
              mock.patch.object(new_item, "exchange", new=EXCHANGE), redirect_stderr(io.StringIO()) as shown):
            reply = EXCHANGE(ADDRESS, "POST", review_page.NEW_ITEM_PATH, b"{}")
        self.assertEqual(reply, new_item.ServerReply(201, {"id": "L5"}))
        held = f"{send_hold.HOLD_PATH}/h1"
        self.assertEqual(HeldConnection.requests, [("POST", review_page.NEW_ITEM_PATH), ("GET", held), ("GET", held)])
        self.assertIn("waits for the result", shown.getvalue())

    def test_the_mac_forwards_a_codex_filer_as_a_codex_thread(self) -> None:
        with (mock.patch("platform.system", return_value="Darwin"),
              mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "mac-thread", "CLAUDE_CODE_SESSION_ID": ""}),
              mock.patch.object(new_item, "_filing_words", return_value=new_item_dialog.FilingWords.FILER),
              mock.patch.object(ssh_command, "run_owner", return_value=subprocess.CompletedProcess(
                  [], 0, "", "")) as ssh, redirect_stdout(io.StringIO())):
            self.assertEqual(new_item.main(["bug", "models", "Fix the chart.", "Today."]), 0)
        forwarded = shlex.split(cast(str, ssh.call_args.args[0]))
        self.assertEqual(forwarded[:3], ["env", "CODEX_THREAD_ID=mac-thread", "CLAUDE_CODE_SESSION_ID="])

    def test_a_held_post_with_no_later_answer_has_an_unknown_result(self) -> None:
        self.map_row(SPACETIME, DWIGHT)
        ids: list[object] = []

        def exchange(address: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str,
                     body: bytes = b"") -> new_item.ServerReply:
            if method == "POST":
                ids.append(cast(dict[str, object], json.loads(body))["request_id"])
                HeldConnection.replies = [HeldReply(202, {"hold": "h1"})]
                return EXCHANGE(address, method, target, body)
            if target.startswith(send_hold.HOLD_PATH):
                raise new_item.ServerUnavailable("the console server does not answer: timed out")
            return self.server.exchange(address, method, target, body)

        arguments = ("bug", "spacetime", "Fix the chart.")
        with (mock.patch("scripts.review_links.new_item.HTTPConnection", new=HeldConnection),
              mock.patch.object(new_item, "exchange", new=exchange)):
            code, output, errors = self.run_main(*arguments)
        self.assertEqual((code, output), (new_item.Outcome.FAILED, ""))
        self.assertIn(new_item.MAY_BE_FILED, errors)
        self.assertNotIn(new_item.SAVE_REPEATS, errors)
        self.assertEqual(self.run_main(*arguments)[0], new_item.Outcome.FILED)
        self.assertEqual({*ids, self.server.posts[0]["request_id"]}, {ids[0]})

    def test_the_wait_for_a_held_post_ends_only_outside_a_list_stop(self) -> None:
        pending = HeldReply(202, {"pending": True})
        filed = new_item.ServerReply(201, {"id": "L5"})
        for stopped, expected in ((True, filed), (False, new_item.ServerReply(202, {"error": new_item.SAVE_REPEATS}))):
            HeldConnection.replies = [HeldReply(202, {"hold": "h1"}), pending, pending, HeldReply(201, {"id": "L5"})]
            with (self.subTest(stopped=stopped),
                  mock.patch("scripts.review_links.new_item.HTTPConnection", new=HeldConnection),
                  mock.patch.object(new_item, "exchange", new=EXCHANGE), redirect_stderr(io.StringIO()),
                  mock.patch.object(new_item, "is_stopped", return_value=stopped),
                  mock.patch.object(new_item, "monotonic", side_effect=itertools.count(0, 60))):
                self.assertEqual(EXCHANGE(ADDRESS, "POST", review_page.NEW_ITEM_PATH, b"{}"), expected)

    def test_the_mac_forwards_the_command_and_its_session_to_natedev(self) -> None:
        arguments = ["bug", "models", "Fix the chart.", "Today.", "--session", "draft-session"]
        output = io.StringIO()
        with (mock.patch("platform.system", return_value="Darwin"),
              mock.patch.dict(os.environ, {"ZONE_SSH": "fixture-ssh", "CODEX_THREAD_ID": "",
                                           "CLAUDE_CODE_SESSION_ID": "mac-session"}),
              mock.patch.object(staff, "snapshot") as snapshot,
              mock.patch.object(new_item, "_filing_words", return_value=new_item_dialog.FilingWords.NATE) as words,
              mock.patch.object(ssh_command, "run_command", return_value=subprocess.CompletedProcess(
                  [], 0, "", "")) as ssh, redirect_stdout(output)):
            self.assertEqual(new_item.main(arguments), 0)
            self.assertEqual(new_item.main([]), new_item.Outcome.USAGE)
            self.assertEqual(new_item.main(["resend-reply", "I45"]), 0)
        snapshot.assert_not_called()
        words.assert_called_once_with("mac-session", "Fix the chart.")
        filing, resend = (cast(list[str], call.args[0]) for call in ssh.call_args_list)
        forwarded = shlex.split(filing[-1])
        self.assertEqual(forwarded, [
            "env", "CODEX_THREAD_ID=", "CLAUDE_CODE_SESSION_ID=mac-session",
            "$HOME/.claude/scripts/lib/py", "$HOME/.claude/scripts/review_links/new_item.py", *arguments,
            "--forwarded-words", "nate"])
        self.assertEqual(shlex.split(resend[-1]), [
            "$HOME/.claude/scripts/lib/py", "$HOME/.claude/scripts/review_links/new_item.py", "resend-reply", "I45"])
        for command in (filing, resend):
            self.assertEqual((command[-2], command[0]), ("natedev", "fixture-ssh"))
        self.assertEqual(output.getvalue(), new_item.usage() + "\n")
        self.assertEqual((self.server.reads, self.server.posts), (0, []))

        self.map_row(MODELS, BOB)
        filer = replace(SPACETIME, current_session=staff.StaffId("mac-session"))
        members = staff.StaffSnapshot(tuple(filer if row == SPACETIME else row for row in MEMBERS.rows))
        environment = {key: value for key, _, value in (entry.partition("=") for entry in forwarded[1:3])}
        errors = io.StringIO()
        with (mock.patch.object(staff, "snapshot", return_value=members),
              mock.patch.object(new_item, "_filing_words") as words,
              mock.patch.dict(os.environ, {**environment, "SSH_CONNECTION": ""}),
              redirect_stdout(io.StringIO()), redirect_stderr(errors)):
            self.assertEqual(new_item.main(forwarded[5:]), new_item.Outcome.FAILED)
            self.assertIn("Filing attribution must come from the forwarding session.", errors.getvalue())
            with mock.patch.dict(os.environ, {"SSH_CONNECTION": "fixture-connection"}):
                self.assertEqual(new_item.main(forwarded[5:]), new_item.Outcome.FILED)
        words.assert_not_called()
        self.assertEqual(len(self.server.posts), 1)
        self.assertEqual(self.server.posts[0]["notice"], {"kind": "bug", "from_command": True,
                         "filing": {"filer": {"staff_id": filer.id}, "words": "nate"}})

    def test_the_mac_says_if_natedev_did_not_get_the_filing(self) -> None:
        refused = "ssh: connect to host natedev port 22: Connection timed out"
        lost = "client_loop: send disconnect: Broken pipe"
        for error, words in ((refused, "Nothing was sent."), (lost, new_item.MAY_BE_FILED)):
            shown = io.StringIO()
            with (self.subTest(error=error), mock.patch("platform.system", return_value="Darwin"),
                  mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "mac-session"}),
                  mock.patch.object(new_item, "_filing_words", return_value=new_item_dialog.FilingWords.NATE),
                  mock.patch.object(ssh_command, "run_command", return_value=subprocess.CompletedProcess(
                      [], 255, "", error + "\n")) as run, redirect_stderr(shown)):
                self.assertEqual(new_item.main(["bug", "models", "Fix the chart."]), new_item.Outcome.FAILED)
            self.assertEqual(shown.getvalue(), f"new_item: natedev: {error}. {words}\n")
            run.assert_called_once()

    def test_the_mac_forwards_a_prefixed_live_caller_without_reading_the_authority(self) -> None:
        session = staff.StaffId(str(uuid4()))
        caller = replace(BOB, name="i1716-live-caller", current_session=session)
        arguments = ["bug", "models", "Fix the chart."]
        with (mock.patch("platform.system", return_value="Darwin"),
              mock.patch.dict(os.environ, {"CODEX_THREAD_ID": session, "CLAUDE_CODE_SESSION_ID": "",
                                           "CLAUDE_SESSION_NAME": caller.name}),
              mock.patch.object(staff, "local_by_current_session", return_value=caller) as local,
              mock.patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("Unavailable")) as authority,
              mock.patch.object(ssh_command, "run_owner", return_value=subprocess.CompletedProcess([], 0, "", "")) as ssh):
            self.assertEqual(new_item.main(arguments), 0)
        local.assert_called_once_with(session)
        authority.assert_not_called()
        self.assertEqual(shlex.split(cast(str, ssh.call_args.args[0])), [
            "env", f"CODEX_THREAD_ID={session}", "CLAUDE_CODE_SESSION_ID=",
            "$HOME/.claude/scripts/lib/py", "$HOME/.claude/scripts/review_links/new_item.py", *arguments])

    def test_mac_forwards_an_unnamed_live_caller_without_an_extra_process(self) -> None:
        session = staff.StaffId(str(uuid4()))
        caller = replace(BOB, current_session=session, ownership=staff.RecordedOwnership(7, "codex", "mac"))
        staff_file = self.folder / "staff.json"
        fields = {**caller.to_json(), "home": "old-relative-home"}
        _ = staff_file.write_text(json.dumps({"schema": 2, "rows": [fields]}), encoding="utf-8")
        arguments = ["bug", "models", "Fix the chart."]
        stdout, stderr = io.StringIO(), io.StringIO()
        with (mock.patch("platform.system", return_value="Darwin"),
              mock.patch.dict(os.environ, {"CODEX_THREAD_ID": session, "CLAUDE_CODE_SESSION_ID": "",
                                           "CLAUDE_SESSION_NAME": "", "HERDR_SESSION": "fixture",
                                           "HERDR_PANE_ID": "p1", "STAFF_FILE": str(staff_file)}),
              mock.patch.object(subprocess, "Popen", side_effect=AssertionError("Unexpected subprocess")) as process,
              mock.patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("Unavailable")) as authority,
              mock.patch.object(ssh_command, "run_owner", return_value=subprocess.CompletedProcess(
                  [], 4, "Remote output.\n", "Remote diagnostic.\n")) as ssh,
              redirect_stdout(stdout), redirect_stderr(stderr)):
            self.assertEqual(new_item.main(arguments), 4)
        process.assert_not_called()
        authority.assert_not_called()
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("Remote output.\n", "Remote diagnostic.\n"))
        self.assertEqual(shlex.split(cast(str, ssh.call_args.args[0])), [
            "env", f"CODEX_THREAD_ID={session}", "CLAUDE_CODE_SESSION_ID=",
            "$HOME/.claude/scripts/lib/py", "$HOME/.claude/scripts/review_links/new_item.py", *arguments])

    def test_mac_codex_caller_without_pane_metadata_forwards_the_recorded_owner(self) -> None:
        identity, thread = (staff.StaffId(str(uuid4())) for _ in range(2))
        member = staff.StaffRow(identity, "test_producer", f"i1716-{uuid4().hex[:8]}-4-caller", staff.StaffRoot(),
                                current_session=thread, ownership=staff.RecordedOwnership(7, "codex", "mac"))
        staff_file = self.folder / "staff.json"
        _ = staff_file.write_text(json.dumps({"schema": 2, "rows": [member.to_json()]}), encoding="utf-8")
        arguments = ["bug", "models", "Fix the chart."]
        with (mock.patch("platform.system", return_value="Darwin"),
              mock.patch.dict(os.environ, {"CODEX_THREAD_ID": thread, "CLAUDE_CODE_SESSION_ID": "",
                                           "CLAUDE_SESSION_NAME": "", "HERDR_SESSION": "",
                                           "HERDR_PANE_ID": "", "STAFF_FILE": str(staff_file)}),
              mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((member,))),
              mock.patch.object(ssh_command, "run_owner", return_value=subprocess.CompletedProcess([], 0, "", "")) as ssh):
            self.assertEqual(new_item.main(arguments), 0)
        command = shlex.split(cast(str, ssh.call_args.args[0]))
        self.assertEqual(command[1:3], [f"CODEX_THREAD_ID={thread}", "CLAUDE_CODE_SESSION_ID="])
        self.assertEqual(json.loads(command[3].removeprefix("NEW_ITEM_CALLER_PROOF=")),
                         {"address": f"codex:{thread}", "host": "mac", "generation": 7})
        self.assertEqual(command[6:], arguments)

    def test_mac_codex_caller_keeps_the_thread_and_rejects_stale_proof(self) -> None:
        caller_id, thread = (staff.StaffId(str(uuid4())) for _ in range(2))
        caller = staff.StaffRow(caller_id, "test_producer", "fixture-codex-caller", staff.StaffRoot(),
                                current_session=thread, ownership=staff.RecordedOwnership(7, "codex", "mac"))
        record = staff.StaffSnapshot((*MEMBERS.rows, caller))
        self.map_row(MODELS, BOB)
        arguments = ["bug", "models", "The chart has a gap."]
        with (mock.patch("platform.system", return_value="Darwin"),
              mock.patch.object(staff, "snapshot", return_value=record),
              mock.patch.object(staff, "local_by_current_session", side_effect=record.by_current_session),
              mock.patch.dict(os.environ, {"CODEX_THREAD_ID": thread, "CLAUDE_CODE_SESSION_ID": "",
                                           "CLAUDE_SESSION_NAME": caller.name}),
              mock.patch.object(ssh_command, "run_owner", return_value=subprocess.CompletedProcess([], 0, "", "")) as ssh):
            self.assertEqual(new_item.main(arguments), 0)
            live = replace(caller, kind="producer", name="i1716-live-caller")
            with (mock.patch.object(staff, "local_by_current_session", return_value=live),
                  mock.patch.dict(os.environ, {"CLAUDE_SESSION_NAME": live.name})):
                self.assertFalse(new_item.test_filing_caller(thread))
        command = shlex.split(cast(str, ssh.call_args.args[0]))
        self.assertEqual(command[1:3], [f"CODEX_THREAD_ID={thread}", "CLAUDE_CODE_SESSION_ID="])
        variables = dict(variable.split("=", 1) for variable in command[1:4])
        self.assertEqual(command[6:], arguments)
        proof = {"address": f"codex:{thread}", "host": "mac", "generation": 7}
        self.assertEqual(json.loads(variables["NEW_ITEM_CALLER_PROOF"]), proof)

        with (mock.patch("platform.system", return_value="Linux"), mock.patch.dict(os.environ, variables),
              mock.patch.object(staff, "snapshot", return_value=record)):
            code, _, _ = self.run_main(*arguments)
            self.assertEqual(code, new_item.Outcome.FILED)
            self.assertEqual(self.server.posts[-1]["caller"], proof)
            self.assertEqual(self.server.posts[-1]["assignee_id"], MODELS.id)
            moved = replace(caller, current_session=staff.StaffId(str(uuid4())),
                            ownership=staff.RecordedOwnership(8, "claude", "natedev"))
            with mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((*MEMBERS.rows, moved))):
                code, _, error = self.run_main(*arguments)
            self.assertEqual(code, new_item.Outcome.REFUSED)
            self.assertIn("no longer the current owner", error)
        self.assertEqual(len(self.server.posts), 1)

    def test_a_conflict_keeps_the_test_caller_draft_for_a_new_owner(self) -> None:
        thread = staff.StaffId(str(uuid4()))
        caller = staff.StaffRow(staff.StaffId(str(uuid4())), "test_producer", f"i1716-{uuid4().hex[:8]}-4-caller",
                                staff.StaffRoot(), current_session=thread,
                                ownership=staff.RecordedOwnership(1, "codex", "mac"))
        filer_id = caller.id
        moved = replace(caller, current_session=staff.StaffId(str(uuid4())),
                        ownership=staff.RecordedOwnership(2, "codex", "mac"))
        self.map_row(MODELS, BOB)
        arguments = ("bug", "models", "Keep the original draft.")
        drafts: list[str] = []

        def post(_address: for_you.ConsoleAddress, _options: new_item.Options, _kind: new_item.ItemType,
                 draft: new_item.PendingListDraft, _words: str, *,
                 filing: new_item_dialog.CommandFiling, caller: new_item.FilingCaller) -> new_item.ServerReply:
            drafts.append(draft.request_id)
            self.assertEqual(filing.filer, new_item_dialog.StaffFiler(filer_id))
            self.assertEqual(caller.address, f"codex:{thread if len(drafts) == 1 else moved.current_session}")
            return new_item.ServerReply(409, {"error": "The caller moved."}) if len(drafts) == 1 else new_item.ServerReply(
                200, {"id": "I7", "list_number": 3, "version": "1"})

        with mock.patch.object(new_item, "post_item", side_effect=post):
            for member in (caller, moved):
                with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": member.current_session, "NEW_ITEM_CALLER_PROOF": ""}),
                      mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((*MEMBERS.rows, member)))):
                    _ = self.run_main(*arguments)
        self.assertEqual(len(drafts), 2)
        self.assertEqual(drafts[0], drafts[1])

    def test_post_body_has_the_window_fields(self) -> None:
        self.map_row(MODELS, BOB)
        code, _, _ = self.run_main("proposal", "models", "Add a chart.", "Next week.")
        self.assertEqual(code, 0)
        body = self.server.posts[0]
        request_id = body.pop("request_id")
        self.assertTrue(review_submissions.is_draft_id(request_id))
        self.assertEqual(body, {
            "token": "fixture-token", "kind": "proposal", "recipient_id": BOB.id,
            "notice": {"kind": "proposal", "from_command": True},
            "words": "Add a chart.\n\nNext week.", "evidence": {"kind": "none"}, "images": [],
            "page": "list", "page_recipient": "producer", "assignee_id": MODELS.id})
        request = new_item_dialog.read_request({**body, "request_id": request_id})
        self.assertEqual((request.kind, request.recipient_id, request.page_recipient),
                         (new_item_dialog.SubmissionKind.PROPOSAL, BOB.id, new_item_dialog.PageRecipient.PRODUCER))

    def test_bug_and_enhancement_bodies_carry_the_mockup_choice(self) -> None:
        self.map_row(MODELS, BOB)
        cases = (("bug", "Fix the chart.", True), ("enhancement", "Add a chart. No mockup.", False))
        for kind, words, mockup_first in cases:
            with self.subTest(kind=kind):
                code, _, _ = self.run_main(kind, "models", words)
                self.assertEqual(code, 0)
                self.assertIs(self.server.posts[-1]["mockup_first"], mockup_first)

    def test_a_task_files_as_its_own_kind_and_asks_for_no_mockup(self) -> None:
        self.map_row(MODELS, BOB)
        code, _, _ = self.run_main("task", "models", "Set the owner of item 1113.")
        self.assertEqual(code, 0)
        post = self.server.posts[-1]
        self.assertEqual((post["kind"], post["notice"], post["assignee_id"]),
                         ("task", {"kind": "task", "from_command": True}, MODELS.id))
        self.assertNotIn("mockup_first", post)

    def test_pending_command_keeps_its_legacy_recipient_and_assignee(self) -> None:
        request_id = "r6-" + "a" * 32
        words = "Check the chart."
        draft = new_item.draft_path(ADDRESS, "fixture-session", MODELS.id, new_item.ItemType.BUG, words)
        draft.parent.mkdir(parents=True)
        _ = draft.write_text(f"{request_id}\n{SPACETIME.id}\n")
        code = new_item.main(["bug", "models", words, "--session", "fixture-session"])
        self.assertEqual(code, new_item.Outcome.FILED)
        post, = self.server.posts
        self.assertEqual((post["request_id"], post["recipient_id"], post["page_recipient"], post["list_assignee"]),
                         (request_id, SPACETIME.id, "selected", MODELS.id))
        self.assertFalse(draft.exists())

    def test_staff_and_nate_keep_separate_pending_drafts(self) -> None:
        self.map_row(MODELS, BOB)
        arguments = ["bug", "models", "Check the chart.", "--session", SPACETIME.id]

        def keep_pending(address: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str,
                         body: bytes = b"") -> new_item.ServerReply:
            reply = self.server.exchange(address, method, target, body)
            return new_item.ServerReply(503, {"error": "The save is uncertain."}) if method == "POST" else reply

        with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": SPACETIME.current_session}),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            with mock.patch.object(new_item, "exchange", side_effect=keep_pending):
                self.assertEqual(new_item.main([*arguments, "--for-nate"]), new_item.Outcome.FAILED)
                self.assertEqual(new_item.main(arguments), new_item.Outcome.FAILED)
            nate, agent = self.server.posts[::2]
            self.assertNotEqual(nate["request_id"], agent["request_id"])
            self.assertNotIn("caller", nate)
            self.assertEqual(agent["caller"], {"session": SPACETIME.current_session, "staff_id": SPACETIME.id})
            self.assertEqual(new_item.main([*arguments, "--for-nate"]), new_item.Outcome.FILED)
            self.assertEqual(new_item.main(arguments), new_item.Outcome.FILED)
        self.assertEqual(self.server.posts, [nate, nate, agent, agent, nate, agent])

    def test_legacy_session_drafts_reuse_the_request_id_after_a_lost_reply(self) -> None:
        caller = replace(SPACETIME, current_session=staff.StaffId(str(uuid4())))
        members = staff.StaffSnapshot(tuple(caller if row.id == caller.id else row for row in MEMBERS.rows))
        self.map_row(MODELS, BOB)
        for layout in ("flat", "scoped"):
            with self.subTest(layout=layout):
                words = f"Check the {layout} chart."
                request_id = "r6-" + uuid4().hex
                draft = new_item.draft_path(ADDRESS, caller.current_session, MODELS.id, new_item.ItemType.BUG, words)
                values = [request_id, BOB.id, "selected"]
                if layout == "scoped":
                    scope = new_item.draft_scope(ADDRESS, caller.current_session, new_item.ItemType.BUG, words)
                    draft = scope / draft.with_suffix(".draft").name
                    values.extend((MODELS.id, MODELS.name))
                draft.parent.mkdir(parents=True, exist_ok=True)
                _ = draft.write_text("\n".join(values) + "\n", encoding="utf-8")

                def exchange(address: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str,
                             body: bytes = b"") -> new_item.ServerReply:
                    reply = self.server.exchange(address, method, target, body)
                    if method == "POST":
                        raise new_item.ServerUnavailable("The reply was lost.")
                    return reply

                with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": caller.current_session}),
                      mock.patch.object(staff, "snapshot", return_value=members)):
                    with mock.patch.object(new_item, "exchange", side_effect=exchange):
                        self.assertEqual(self.run_main("bug", "models", words)[0], new_item.Outcome.FAILED)
                    self.assertTrue(draft.is_file())
                    self.assertEqual(self.run_main("bug", "models", words)[0], new_item.Outcome.FILED)
                self.assertEqual([post["request_id"] for post in self.server.posts[-2:]], [request_id, request_id])
                self.assertFalse(draft.exists())


    def test_a_reply_without_a_list_number_reports_the_saved_review_item(self) -> None:
        self.server.list_number = None
        code, output, errors = self.run_main("bug", "bob", "A waiting row has no drag grip.")
        self.assertEqual((code, errors), (new_item.Outcome.FILED, ""))
        self.assertEqual(output, "Bug → bob. Filed “A waiting row has no drag grip.” in Review. No List row was filed.\n")

    def test_enhancement_with_no_producer_saves_nothing(self) -> None:
        code, output, errors = self.run_main("enhancement", "tile", "Show the next check in the row.")
        self.assertEqual((code, errors), (new_item.Outcome.NO_PRODUCER, ""))
        self.assertIn("Which producer?", output)
        self.assertEqual((self.server.reads, self.server.posts), (0, []))
        drafts = (self.folder / "state/new-item").glob("*")
        self.assertEqual([draft for draft in drafts if draft.suffix != ".lock"], [])

    def test_a_reply_without_a_review_key_reports_the_list_number(self) -> None:
        self.server.review_key = None
        code, output, errors = self.run_main("bug", "bob", "A waiting row has no drag grip.")
        self.assertEqual((code, output, errors), (new_item.Outcome.FILED, "Bug → bob. List item 3.\n", ""))

    def test_a_reply_without_a_review_key_or_list_number_exits_filed(self) -> None:
        self.server.review_key = ""
        self.server.list_number = None
        code, output, errors = self.run_main("bug", "bob", "A waiting row has no drag grip.")
        self.assertEqual((code, errors), (new_item.Outcome.FILED, ""))
        self.assertEqual(output, "Bug → bob. Filed “A waiting row has no drag grip.” in Review. No List row was filed.\n")

    def test_a_list_write_failure_after_filing_keeps_the_draft(self) -> None:
        def exchange(address: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str,
                     body: bytes = b"") -> new_item.ServerReply:
            reply = self.server.exchange(address, method, target, body)
            if method == "POST" and len(self.server.posts) <= 2:
                return new_item.ServerReply(503, {"error": "No space left on device"})
            return reply

        arguments = ("bug", "bob", "A waiting row has no drag grip.")
        with mock.patch.object(new_item, "exchange", side_effect=exchange):
            code, output, errors = self.run_main(*arguments)
            self.assertEqual((code, output), (new_item.Outcome.FAILED, ""))
            self.assertIn("No space left on device", errors)
            self.assertEqual(self.run_main(*arguments),
                             (new_item.Outcome.FILED, "Bug → bob. List item 3.\n", ""))
        self.assertEqual(len(self.server.posts), 3)
        self.assertEqual(self.server.posts, [self.server.posts[0]] * 3)

    def test_retry_keeps_the_assignee_id_after_the_old_name_is_reused(self) -> None:
        def exchange(address: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str,
                     body: bytes = b"") -> new_item.ServerReply:
            reply = self.server.exchange(address, method, target, body)
            if method == "POST" and len(self.server.posts) <= 2:
                raise new_item.ServerUnavailable(new_item.MAY_BE_FILED)
            return reply

        arguments = ("bug", "bob", "Check the chart.")
        renamed = replace(BOB, name="build-producer")
        replacement = replace(DWIGHT, name=BOB.name)
        changed = replace(MEMBERS, rows=(renamed, replacement, *ROWS[2:]))
        with mock.patch.object(new_item, "exchange", side_effect=exchange):
            code, _, error = self.run_main(*arguments)
            self.assertEqual(code, new_item.Outcome.FAILED)
            self.assertIn(new_item.MAY_BE_FILED, error)
            with mock.patch.object(staff, "snapshot", return_value=changed):
                result = self.run_main(*arguments)
        self.assertEqual(self.server.posts, [self.server.posts[0]] * 3)
        self.assertEqual(result, (new_item.Outcome.FILED, "Bug → build-producer. List item 3.\n", ""))


    def stage_legacy_draft(self, assignee: str, words: str) -> tuple[Path, str]:
        request_id = "r6-" + uuid4().hex
        path = new_item.draft_path(ADDRESS, "another-session", staff.StaffId(assignee), new_item.ItemType.BUG, words, legacy=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(f"{request_id}\n{BOB.id}\n", encoding="utf-8")
        return path, request_id

    def test_legacy_draft_refuses_a_reused_assignee_name(self) -> None:
        words = "Check the chart."
        renamed = replace(BOB, name="build-producer")
        replacement = replace(DWIGHT, name=BOB.name)
        changed = replace(MEMBERS, rows=(renamed, replacement, *ROWS[2:]))
        path, _ = self.stage_legacy_draft(BOB.name, words)
        with mock.patch.object(staff, "snapshot", return_value=changed):
            code, _, error = self.run_main("bug", "bob", words)
            self.assertEqual((code, self.server.posts), (new_item.Outcome.REFUSED, []))
            self.assertIn("Retry with the original fixed staff ID or the new name.", error)
            self.assertTrue(path.exists())
            path.unlink()
            path, request_id = self.stage_legacy_draft(BOB.id, words)
            self.assertEqual(self.run_main("bug", renamed.name, words),
                             (new_item.Outcome.FILED, "Bug → build-producer. List item 3.\n", ""))
        post, = self.server.posts
        self.assertEqual((post["request_id"], post["list_assignee"], post["recipient_id"]),
                         (request_id, BOB.id, BOB.id))
        self.assertFalse(path.exists())

    def test_legacy_draft_blocks_a_reused_name_after_staff_removal(self) -> None:
        words = "Check the chart."
        replacement = replace(DWIGHT, name=BOB.name)
        changed = replace(MEMBERS, rows=(replacement, *ROWS[2:]))
        for reference in ("bob", "Bob"):
            with self.subTest(reference=reference):
                path, _ = self.stage_legacy_draft(reference, words)
                self.addCleanup(path.unlink, missing_ok=True)
                with mock.patch.object(staff, "snapshot", return_value=changed):
                    code, _, error = self.run_main("bug", "Bob", words)
                self.assertEqual((code, self.server.reads, self.server.posts), (new_item.Outcome.REFUSED, 0, []))
                self.assertIn('Cannot prove the assignee of the pending New item draft for "bob".', error)
                path.unlink()

    def test_legacy_draft_retries_by_the_fixed_id_after_staff_removal(self) -> None:
        words = "Check the chart."
        path, request_id = self.stage_legacy_draft(BOB.id, words)
        replacement = replace(DWIGHT, name=BOB.name)
        changed = replace(MEMBERS, rows=(replacement, *ROWS[2:]))
        with mock.patch.object(staff, "snapshot", return_value=changed):
            self.assertEqual(self.run_main("bug", BOB.id, words),
                             (new_item.Outcome.FILED, f"Bug → {BOB.id}. List item 3.\n", ""))
        post, = self.server.posts
        self.assertEqual((post["request_id"], post["list_assignee"], post["recipient_id"]),
                         (request_id, BOB.id, BOB.id))
        self.assertFalse(path.exists())

    def test_unrelated_legacy_draft_does_not_block_a_new_request(self) -> None:
        path, request_id = self.stage_legacy_draft(BOB.id, "Check Bob's chart.")
        words = "Check Dwight's report."
        self.assertEqual(self.run_main("bug", "dwight", words),
                         (new_item.Outcome.FILED, "Bug → dwight. List item 3.\n", ""))
        post, = self.server.posts
        self.assertEqual((post["assignee_id"], post["recipient_id"], post["words"]), (DWIGHT.id, DWIGHT.id, words))
        self.assertNotEqual(post["request_id"], request_id)
        self.assertEqual(path.read_text(encoding="utf-8"), f"{request_id}\n{BOB.id}\n")

    def test_retry_finds_the_saved_assignee_id_after_staff_removal(self) -> None:
        words = "Check the chart."
        with mock.patch.object(new_item, "exchange", side_effect=[
            new_item.ServerReply(200, {"token": "fixture-token", "recipients": [
                {"id": BOB.id, "name": BOB.name, "proposal": False}]}),
            new_item.ServerUnavailable(new_item.MAY_BE_FILED),
            new_item.ServerUnavailable(new_item.MAY_BE_FILED),
        ]):
            first, _, error = self.run_main("bug", BOB.name, words)
        self.assertEqual(first, new_item.Outcome.FAILED)
        self.assertIn(new_item.MAY_BE_FILED, error)
        scope = new_item.draft_scope(ADDRESS, "another-session", new_item.ItemType.BUG, words)
        path, = scope.glob("*.draft")
        request_id, recipient, routing, assignee, reference, requester = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(routing, new_item_dialog.PageRecipient.PRODUCER)
        self.assertEqual((recipient, assignee, reference), (BOB.id, BOB.id, BOB.name))
        self.assertEqual(requester, "nate")
        remaining = replace(MEMBERS, rows=tuple(row for row in ROWS if row.id != BOB.id))
        with mock.patch.object(staff, "snapshot", return_value=remaining):
            self.assertEqual(self.run_main("bug", BOB.id, words),
                             (new_item.Outcome.FILED, f"Bug → {BOB.id}. List item 3.\n", ""))
        post, = self.server.posts
        self.assertEqual((post["request_id"], post["assignee_id"], post["recipient_id"]),
                         (request_id, assignee, recipient))
        self.assertFalse(path.exists())


class ScheduledNoticeTests(unittest.TestCase):
    def test_a_failed_staff_read_still_sends_the_live_scheduled_notice(self) -> None:
        notice = review_submissions.ListAssignmentNotice(BOB.id, "producer", "Fix the page.")
        result = subprocess.CompletedProcess([], 0, "SENT: fixture\n", "")
        with (mock.patch.object(subprocess, "run", return_value=result) as run,
              staff.supplied_snapshot(staff.StaffSnapshot((BOB,)))):
            self.assertTrue(new_item._deliver_scheduled_notice(notice, "L7", "review:notice"))  # pyright: ignore[reportPrivateUsage]
            live_call = run.call_args
            run.reset_mock()
            with mock.patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("Unavailable")):
                self.assertTrue(new_item._deliver_scheduled_notice(notice, "L7", "review:notice"))  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(run.call_args_list, [live_call])

    def test_a_notice_uses_the_urgent_route_and_a_kept_notice_is_not_delivered(self) -> None:
        notice = review_submissions.ListAssignmentNotice(BOB.id, "producer", "Fix the page.")
        for word, code, delivered in (("SENT", 0, True), ("KEPT", 0, False), ("QUEUED", 1, True)):
            with self.subTest(outcome=word):
                result = subprocess.CompletedProcess([], code, f"{word}: fixture\n", "")
                with (mock.patch.object(subprocess, "run", return_value=result) as run,
                      staff.supplied_snapshot(staff.StaffSnapshot((BOB,))),
                      redirect_stderr(io.StringIO())):
                    self.assertEqual(new_item._deliver_scheduled_notice(notice, "L7", "review:notice"), delivered)  # pyright: ignore[reportPrivateUsage]
                argv = cast(list[str], run.call_args.args[0])
                self.assertIn("--urgent", argv)
                self.assertEqual(argv[argv.index("--recipient-kind") + 1], "producer")

    def test_a_producer_notice_gives_an_update_command_with_the_producer_source(self) -> None:
        for producer_name, source in (("bob", "bob"), ("", BOB.id)):
            with self.subTest(producer_name=producer_name):
                notice = review_submissions.ListAssignmentNotice(BOB.id, "producer", "Fix the page.", producer_name)
                message = new_item._assignment_message(notice, "L7")  # pyright: ignore[reportPrivateUsage]
                self.assertIn(f" update --id L7 --source {source}`", message)


LONG_QUESTION = (
    "When a build waits in the queue for more than ten minutes, can the Builds page show me which build is ahead of it? "
    "I also want to see the time each build entered the queue, the runner it needs, and the reason it still waits. "
    "Can the page show me when the runner will be free and whether I need to change build settings?"
)
QUESTION_TITLE = "When a build waits in the queue for more than ten minutes, can the Builds page show me which build…"


class NewItemServerTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"NOTIFY_STATE_DIR": folder}))
        self.enterContext(accepting_console_text())

    def test_lost_command_reply_reads_the_list_row_before_notice_preparation_finishes(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        owner = fixture_member("producer", name="bob")
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        address = for_you.ConsoleAddress("127.0.0.1", server.port)
        started = threading.Event()
        release = threading.Event()
        prepare = review_actions.prepare_submission_deliveries
        posts: list[bytes] = []

        def slow_notice(saved: review_submissions.SavedSubmission, words: str, status: change_page.DeliveryStatus,
                        *, evidence_page: str, members: staff.StaffSnapshot, claims: ExitStack) -> review_actions.SubmissionDeliveries:
            started.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise AssertionError("The notice blocked the receipt.")
            return prepare(saved, words, status, evidence_page=evidence_page, members=members, claims=claims)

        def lose_reply(target: for_you.ConsoleAddress, method: Literal["GET", "POST"], path: str,
                       body: bytes = b"") -> new_item.ServerReply:
            reply = EXCHANGE(target, method, path, body)
            if method == "POST":
                posts.append(body)
                self.assertEqual(reply.status, 200, reply.fields)
                raise new_item.ServerUnavailable(new_item.MAY_BE_FILED)
            return reply

        output, errors = io.StringIO(), io.StringIO()
        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(for_you, "console_address", return_value=address),
              mock.patch.object(change_page, "send_message"),
              mock.patch.object(review_actions, "prepare_submission_deliveries", side_effect=slow_notice),
              mock.patch.object(new_item, "exchange", side_effect=lose_reply),
              mock.patch("platform.system", return_value="Linux")):
            try:
                with redirect_stdout(output), redirect_stderr(errors):
                    result = new_item.main(["bug", owner.name, "The chart disappears."])
                self.assertEqual(result, new_item.Outcome.FILED, errors.getvalue())
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                body, = posts
                row, = the_list.records(keeper.id)
                self.assertIn(f"List item {row.number}.", output.getvalue())
                release.set()
                retry = server.new_item_http(body)
                self.assertEqual(retry.status, 200, retry.body)
                self.assertEqual(json.loads(retry.body)["list_number"], row.number)
                self.assertEqual([item.id for item in the_list.records(keeper.id)], [row.id])
            finally:
                release.set()
                server.finish_new_item_posts()

    def test_each_type_accepts_an_edited_draft_after_one_model_refusal(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        document = server.root.parent / "bob"
        document.mkdir()
        bob = fixture_member("producer", name="bob", doc=staff.LiveDoc(local_machine(), document))
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        address = for_you.ConsoleAddress("127.0.0.1", server.port)
        draft = "Check the layout.\n\nKeep the details as written."
        words = draft + "\nUse the current screenshot."
        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(for_you, "console_address", return_value=address),
              mock.patch.object(change_page, "send_message"),
              mock.patch.object(new_item, "_deliver_scheduled_notice", return_value=True),
              mock.patch.object(review, "review_question",
                                return_value=review.QuestionReviewFailed(draft, ("Name the screenshot.",))) as reader,
              mock.patch("platform.system", return_value="Linux")):
            for item_type in (*new_item.ItemType, new_item_dialog.SCHEDULED_KIND):
                session = "" if item_type in new_item.DESCRIPTION_KINDS else bob.current_session
                with self.subTest(item_type=item_type), mock.patch.dict(
                        os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": session}):
                    description = words + " Start 2099-11-30T09:00Z." if item_type == "scheduled" else words
                    before = {item.id for item in the_list.records(keeper.id)}
                    output, errors = io.StringIO(), io.StringIO()
                    start = " Start 2099-11-30T09:00Z." if item_type == "scheduled" else ""
                    reader.reset_mock()
                    # List 2493: no check refuses nate's words for a Bug or an Enhancement.
                    described = item_type in new_item.DESCRIPTION_KINDS
                    if not described:
                        with redirect_stdout(output), redirect_stderr(errors):
                            refused = new_item.main([item_type, bob.name, draft + start])
                        self.assertEqual(refused, new_item.Outcome.FAILED)
                        self.assertIn("Name the screenshot.", errors.getvalue())
                        self.assertEqual({item.id for item in the_list.records(keeper.id)}, before)
                    errors = io.StringIO()
                    with redirect_stdout(output), redirect_stderr(errors):
                        outcome = new_item.main([item_type, bob.name, description])
                    server.finish_new_item_posts()
                    self.assertEqual(outcome, new_item.Outcome.FILED, errors.getvalue())
                    self.assertEqual(reader.call_count, 0 if described else 1)
                    added, = (item for item in the_list.records(keeper.id) if item.id not in before)
                    self.assertIn(f"List item {added.number}.", output.getvalue())
                    if item_type == "scheduled":
                        self.assertIsInstance(added.schedule, list_records.ScheduledRun)
                        assert isinstance(added.schedule, list_records.ScheduledRun)
                        self.assertEqual(added.schedule.words, words)
                    else:
                        expected = f"Efficiency: {words}" if item_type == new_item.ItemType.EFFICIENCY else words
                        if item_type in new_item.DESCRIPTION_KINDS:
                            expected += "\n\n" + new_item_dialog.MOCKUP_FIRST
                        self.assertEqual(the_list.item_description(added), expected)

    def test_a_title_limit_refusal_is_the_one_refusal(self) -> None:
        """List 2474: the title limit refusal also gives the review, and the next draft that keeps the limit files."""
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        document = server.root.parent / "bob"
        document.mkdir()
        bob = fixture_member("producer", name="bob", doc=staff.LiveDoc(local_machine(), document))
        self.enterContext(mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": bob.current_session}))
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        _ = write_config_fixture(conf.path("the_list"), "max_chars.title=200\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        address = for_you.ConsoleAddress("127.0.0.1", server.port)
        body = "\n\nKeep the details as written."
        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(for_you, "console_address", return_value=address),
              mock.patch.object(change_page, "send_message"),
              mock.patch.object(review, "review_question",
                                return_value=review.QuestionReviewFailed("", ("Name the screenshot.",))) as reader,
              mock.patch("platform.system", return_value="Linux")):
            before = {item.id for item in the_list.records(keeper.id)}
            errors = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(errors):
                refused = new_item.main(["task", bob.name, "Check the layout ".ljust(201, "x") + body + " Read /tmp/proof.txt."])
            self.assertEqual(refused, new_item.Outcome.FAILED, errors.getvalue())
            self.assertIn("The limit is 200.", errors.getvalue())
            self.assertIn("Name the screenshot.", errors.getvalue())
            self.assertIn("omit-file-path: /tmp/proof.txt", errors.getvalue())
            self.assertIn("Keep the length limits: --title 200 characters.", errors.getvalue())
            self.assertEqual(errors.getvalue().count(console_text.FIXED_RULES), 1)
            self.assertEqual({item.id for item in the_list.records(keeper.id)}, before)
            errors = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(errors):
                outcome = new_item.main(["task", bob.name, "Check the layout." + body])
            server.finish_new_item_posts()
            self.assertEqual(outcome, new_item.Outcome.FILED, errors.getvalue())
            reader.assert_called_once()

    def test_nate_can_file_long_questions_and_scheduled_instructions_without_review(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        address = for_you.ConsoleAddress("127.0.0.1", server.port)
        words = "Check the next item ".ljust(319, "x")
        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(for_you, "console_address", return_value=address),
              mock.patch.object(change_page, "send_message"),
              mock.patch.object(review, "review_question") as reader,
              mock.patch("platform.system", return_value="Linux")):
            for kind, extra, session in (("question", [], ""),
                                         ("scheduled", ["Start 2099-11-30T09:00Z.", "--for-nate"], keeper.current_session)):
                with self.subTest(kind=kind), mock.patch.dict(os.environ, {"CODEX_THREAD_ID": session, "CLAUDE_CODE_SESSION_ID": ""}):
                    before = {row.id for row in the_list.records(keeper.id)}
                    errors = io.StringIO()
                    with redirect_stdout(io.StringIO()), redirect_stderr(errors):
                        outcome = new_item.main([kind, keeper.name, words, *extra])
                    server.finish_new_item_posts()
                    self.assertEqual(outcome, new_item.Outcome.FILED, errors.getvalue())
                    item, = (row for row in the_list.records(keeper.id) if row.id not in before)
                    self.assertEqual(item.title, "Check the next item…")
                    self.assertEqual(the_list.item_description(item), words)
                    reader.assert_not_called()

    def test_new_item_send_checks_the_title_before_filing(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        _ = write_config_fixture(conf.path("the_list"), "max_chars.title=200\n")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        words = LONG_QUESTION
        request = new_item_dialog.NewItemRequest(
            "r6-" + uuid4().hex, new_item_dialog.SubmissionKind.QUESTION, keeper.id, words,
            new_item_dialog.NoEvidence(), page="list", page_recipient=new_item_dialog.PageRecipient.PRODUCER)
        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(change_page, "send_to_staff") as send):
            body = server.new_item_body(request)
            headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: send_hold.new_hold_id()}
            status, _, held = server.held_http("POST", review_page.NEW_ITEM_PATH, body, headers=headers)
            self.assertEqual(status, 202, held)
            self.assertEqual(the_list.records(keeper.id), [])
            send.assert_not_called()
            hold_path = f"{send_hold.HOLD_PATH}/{held['hold']}"
            self.assertEqual(server.held_http("POST", hold_path + "/send")[0], 200)
            status, _, filed = server.held_result(hold_path)
            self.assertEqual(status, 200, filed)
            number = filed["list_number"]
            item = list_records.load(keeper.id, f"L{number}")
            self.assertEqual(item.title, QUESTION_TITLE)
            self.assertEqual(the_list.item_description(item), words)
            _ = write_config_fixture(conf.path("the_list"), "max_chars.title=199\n")
            replay = server.new_item_http(body, finished=True)
            self.assertEqual(replay.status, 200, replay.body)
            self.assertEqual(json.loads(replay.body)["list_number"], number)
            edited = server.new_item_http(server.new_item_body(replace(request, words=words + "Edit")), finished=True)
            self.assertEqual(edited.status, 409, edited.body)
            self.assertEqual(json.loads(edited.body)["code"], "already_filed")
            self.assertEqual([row.number for row in the_list.records(keeper.id)], [number])

    def test_submission_title_cuts_a_long_line_at_its_last_full_word(self) -> None:
        # morty, List 2495: a cut Bug or Enhancement title never ends in a part of a word.
        title = review_submissions.submission_title
        self.assertEqual(title("Fix the page.\nMore."), "Fix the page.")
        self.assertEqual(title("a" * 120), "a" * 120)
        words = ("word " * 30).strip()
        cut = title(words)
        self.assertEqual(cut, ("word " * 24).strip() + "…")
        self.assertLessEqual(len(cut), 120)
        self.assertEqual(title("x" * 130), "x" * 119 + "…")
        # A first part of only punctuation keeps its characters.
        self.assertEqual(title("- " * 59 + "x" * 20), "- " * 59 + "x…")
        self.assertEqual(title("\n  First word\t" + "x" * 130), "First word…")
        for picture_only, shown in (("Image:", "Picture"), ("Enhancement: Image:", "Enhancement: Picture"),
                                    ("Use the word Image: here.", "Use the word Image: here.")):
            with self.subTest(words=picture_only):
                self.assertEqual(title(picture_only), shown)

    def test_new_item_send_files_a_long_bug_or_enhancement_description(self) -> None:
        # List 2493: nate's words for a Bug or an Enhancement are the description, not a title.
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        _ = write_config_fixture(conf.path("the_list"), "max_chars.title=200\n")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        document = server.root.parent / "bob"
        document.mkdir()
        producer = fixture_member("producer", name="bob", doc=staff.LiveDoc(local_machine(), document))
        kind = new_item_dialog.SubmissionKind
        cases: tuple[tuple[str, new_item_dialog.SubmissionKind | new_item_dialog.ListKind, str], ...] = (
            ("list", kind.BUG, ""), ("review", "enhancement", "Enhancement: "),
            ("studio", "feature", "Feature: "), ("builds", "task", ""),
            ("list", kind.QUESTION, ""), ("review", kind.PROPOSAL, ""),
            ("studio", kind.INVESTIGATION, ""), ("builds", kind.INVESTIGATION, "Efficiency: "),
        )
        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(change_page, "send_to_staff"),
              mock.patch.object(review, "review_question", side_effect=AssertionError("Do not review nate's words."))):
            for page, choice, prefix in cases:
                with self.subTest(page=page, kind=choice):
                    if choice == kind.QUESTION:
                        words = LONG_QUESTION
                        expected = QUESTION_TITLE
                    else:
                        words = "Show the next check ".ljust(319, "x") + "\nMore words."
                        expected = prefix + "Show the next check…"
                    request = new_item_dialog.NewItemRequest(
                        "r6-" + uuid4().hex, choice, producer.id, words,
                        new_item_dialog.NoEvidence(), page=page, page_recipient=new_item_dialog.PageRecipient.PRODUCER)
                    if prefix == "Efficiency: ":
                        request = replace(request, words=prefix + words, notice=new_item_dialog.SubmissionNotice("efficiency"))
                    response = server.new_item_http(server.new_item_body(request), finished=True)
                    self.assertEqual(response.status, 200, response.body)
                    number = cast(dict[str, object], json.loads(response.body))["list_number"]
                    item = list_records.load(keeper.id, f"L{number}")
                    self.assertEqual(item.title, expected)
                    self.assertIn(words, the_list.item_description(item))

    def test_scheduled_send_checks_instruction_title_before_filing(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        _ = server.review_fixture()
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        _ = write_config_fixture(conf.path("the_list"), "max_chars.title=200\n")
        instruction = "Check the schedule ".ljust(319, "x") + "."
        request = {"token": server.server.new_item_token, "kind": new_item_dialog.SCHEDULED_KIND,
                   "page": "list", "page_recipient": "producer", "recipient_id": keeper.id, "request_id": "s1-" + uuid4().hex}
        body = json.dumps({**request, "words": f"{instruction} Start 2099-11-30T09:00Z."}).encode()
        response = server.new_item_http(body, finished=True)
        self.assertEqual(response.status, 200, response.body)
        identity = cast(dict[str, str], json.loads(response.body))["id"]
        item = list_records.load(keeper.id, identity)
        self.assertEqual(item.title, "Check the schedule…")
        self.assertEqual(the_list.item_description(item), instruction)
        assert isinstance(item.schedule, list_records.ScheduledRun)
        self.assertEqual(item.schedule.words, instruction)
        _ = write_config_fixture(conf.path("the_list"), "max_chars.title=199\n")
        replay = server.new_item_http(body, finished=True)
        self.assertEqual((replay.status, replay.body), (200, response.body))

    def test_scheduled_send_keeps_long_instructions_once_after_replay(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        _ = server.review_fixture()
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        instruction = "Check the schedule. " + "x" * 40_001
        words = instruction + " Start 2099-11-30T09:00Z."
        request = {"token": server.server.new_item_token, "kind": new_item_dialog.SCHEDULED_KIND,
                   "page": "list", "page_recipient": "producer", "recipient_id": morty.id, "words": words}
        saved_body = json.dumps({**request, "request_id": "s1-" + "a" * 32}).encode()
        saved = server.new_item_http(saved_body, finished=True)
        self.assertEqual(saved.status, 200, saved.body)
        replay = server.new_item_http(saved_body, finished=True)
        self.assertEqual((replay.status, replay.body), (200, saved.body))
        item, = the_list.records(morty.id)
        self.assertEqual(item.id, json.loads(saved.body)["id"])
        self.assertEqual(the_list.item_description(item), instruction)

    def test_report_filing_writes_the_number_and_owner_together(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        owner = case.ready_submission_recipient()
        producer = fixture_member("producer", name="dwight")
        keeper = fixture_member("producer", name="morty")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        writes: list[tuple[str, str, str, str]] = []
        write_record = record_store.NumberedRecords.write

        def write(store: record_store.NumberedRecords, identity: str, fields: Mapping[str, str], body: str, *,
                  path: Path | None = None, new_record: bool = False) -> None:
            write_record(store, identity, fields, body, path=path, new_record=new_record)
            if store.collection == "list":
                writes.append((identity, fields["number"], fields["owner"], fields["producer"]))

        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(record_store.NumberedRecords, "write", autospec=True, side_effect=write),
              mock.patch.object(change_page, "send_to_staff", return_value=None) as send):
            cases: tuple[tuple[new_item_dialog.SubmissionKind | Literal["enhancement"], str], ...] = (
                (new_item_dialog.SubmissionKind.BUG, "list"), ("enhancement", "review"))
            for kind, page in cases:
                with self.subTest(kind=kind):
                    request = new_item_dialog.NewItemRequest(
                        "r6-" + uuid4().hex, kind, producer.id, "Keep the chosen owner.",
                        new_item_dialog.NoEvidence(), page=page, page_recipient=new_item_dialog.PageRecipient.PRODUCER,
                        assignment=new_item_dialog.ChosenAssignee(owner.id))
                    body = server.new_item_body(request)
                    writes.clear()
                    send.reset_mock()
                    if page == "review":
                        _ = write_config_fixture(conf.path("console"), "page.list.owner=missing\n")
                        failure = server.failed_new_item(body)
                        self.assertEqual(failure.status, 503, failure.body)
                        self.assertEqual(writes, [])
                        send.assert_not_called()
                    _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
                    for attempt in range(2):
                        reply = (server.repeat_new_item(body) if page == "review" and not attempt
                                 else server.new_item_http(body, finished=True))
                        self.assertEqual(reply.status, 200, reply.body)
                        receipt = cast(dict[str, object], json.loads(reply.body))
                        number = receipt["list_number"]
                        self.assertEqual((receipt["list_owner"], receipt["list_producer"], receipt["reply_owner"]),
                                         (owner.name, producer.name, producer.id))
                        self.assertEqual(writes, [(f"L{number}", str(number), owner.id, producer.id)])
                    self.assertCountEqual([call.args[0] for call in send.call_args_list], [producer.id, owner.id])

    def test_self_filed_items_give_the_owner_a_scoped_reply_from_both_entry_points(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        assignee = case.ready_submission_recipient()
        owner = fixture_member("producer", name="native-owner")
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        _ = conf.path("producer_map").write_text(f"{assignee.id} = {owner.id}\n", encoding="utf-8")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        address = for_you.ConsoleAddress("127.0.0.1", server.port)
        received: list[tuple[str, str]] = []
        delivered = threading.Condition()
        copies: list[tuple[str, str]] = []

        # Hold the first question refresh after both notices reach the test.
        release = threading.Event()
        published: list[str] = []
        publish = cache.publish_delivery_result
        self.addCleanup(release.set)

        def refresh(key: str) -> None:
            if release.wait(TEST_HANG_GUARD_SECS):
                publish(key)
                published.append(key)

        def finish_posts() -> None:
            release.set()
            server.finish_new_item_posts()

        def capture(recipient: str, _sender: str, message: str, **_options: str) -> None:
            command = message.splitlines()[-1]
            with delivered:
                if " answer-question --item " in command or "/the_list.py answer " in command:
                    received.append((recipient, command))
                else:
                    copies.append((recipient, message))
                delivered.notify_all()

        def next_delivery(words: str) -> tuple[str, str]:
            with delivered:
                self.assertTrue(delivered.wait_for(lambda: bool(received and copies), TEST_HANG_GUARD_SECS))
                copy, = copies
                self.assertEqual(copy[0], f"staff:{assignee.id}")
                self.assertIn(words, copy[1])
                copies.clear()
                return received.pop()

        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(server.server.RequestHandlerClass, "log_request"),
              mock.patch.object(change_page, "send_message", side_effect=capture),
              mock.patch.object(for_you, "console_address", return_value=address),
              mock.patch.object(cache, "publish_delivery_result", refresh),
              mock.patch("platform.system", return_value="Linux")):
            for item_type in REPLY_TYPES:
                with self.subTest(item_type=item_type):
                    output, errors = io.StringIO(), io.StringIO()
                    with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": owner.current_session}),
                          redirect_stdout(output), redirect_stderr(errors)):
                        outcome = new_item.main([item_type, assignee.name, "Check the command filing."])
                    self.assertEqual((outcome, errors.getvalue()), (new_item.Outcome.FILED, ""))
                    command_owner, command = next_delivery("Check the command filing.")
                    self.assertEqual(command_owner, f"staff:{owner.id}")
                    self.assertIn("List item ", output.getvalue())
                    self.assertTrue(output.getvalue().endswith(f". Reply command goes to {owner.name}, this session.\n"))
                    if item_type == new_item.ItemType.QUESTION:
                        finish_posts()
                        self.assertEqual(len(published), 1)
                    token = self.run_reply_command(command, "The command reply works.", owner)
                    self.assertNotIn(token, output.getvalue())

                    kind = new_item.FILED_KINDS[item_type]
                    filed_kind = kind if isinstance(kind, new_item_dialog.SubmissionKind) else new_item_dialog.SubmissionKind.INVESTIGATION
                    request = replace(case.submission_request(filed_kind, owner.id), kind=kind, page="list",
                                      request_id=f"r6-{uuid4().hex}",
                                      page_recipient=new_item_dialog.PageRecipient.PRODUCER,
                                      assignment=new_item_dialog.ChosenAssignee(assignee.id))
                    reply = server.new_item_http(server.new_item_body(request), finished=True)
                    self.assertEqual(reply.status, 200, reply.body)
                    receipt = cast(dict[str, object], json.loads(reply.body))
                    self.assertEqual(receipt["reply_owner"], owner.id)
                    row = list_records.load(morty.id, f"L{receipt['list_number']}")
                    self.assertEqual((row.owner, row.producer), (assignee.id, owner.id))
                    window_owner, command = next_delivery(request.words)
                    self.assertEqual(window_owner, f"staff:{owner.id}")
                    token = self.run_reply_command(command, "The window reply works.", owner)
                    self.assertNotIn(token.encode(), reply.body)

            output, errors = io.StringIO(), io.StringIO()
            with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": morty.current_session}),
                  redirect_stdout(output), redirect_stderr(errors)):
                outcome = new_item.main(["bug", assignee.name, "Check the caller identity.",
                                         "--session", owner.current_session])
            self.assertEqual((outcome, errors.getvalue()), (new_item.Outcome.FILED, ""))
            server.finish_new_item_posts()
            self.assertNotIn("this session", output.getvalue())
            command_owner, command = next_delivery("Check the caller identity.")
            self.assertEqual(command_owner, f"staff:{owner.id}")
            token = self.run_reply_command(command, "Only the owner received the command.", owner)
            self.assertNotIn(token, output.getvalue())
            self.assertEqual(received, [])

    def test_command_filing_shows_who_supplied_the_words(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        owner = fixture_member("producer", name="morty")
        filer = fixture_member("showrunner", name="filing-agent")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        address = for_you.ConsoleAddress("127.0.0.1", server.port)
        home = server.root / "home"
        folder = home / ".claude" / "projects" / "fixture"
        folder.mkdir(parents=True)
        transcript = folder / f"{filer.current_session}.jsonl"
        ledger = home / "ledger"
        _ = conf.path("prompt_ledger").write_text(
            f"# text: nonempty path\ndirectory={ledger}\n# whole: 1..120\nmatch_seconds=10\n", encoding="utf-8")
        now = datetime.now(UTC)
        arguments = f"bug {owner.name} Add a chart title."
        queued = "File a bug for morty. Keep the   axis visible."
        other = "Include the totals in the chart."
        without_transcript = "Keep the chart title visible."
        command_id = str(uuid4())
        _ = transcript.write_text("\n".join(json.dumps(row) for row in (
            typed_new_item_row(arguments, now), queued_row(queued, now, command_id), absorbed_row(command_id),
            typed_row(other, now))) + "\n", encoding="utf-8")
        for text in (f"/new_item {arguments}", queued):
            prompt_ledger.append(filer.current_session, text, now)
        prompt_ledger.append(owner.current_session, other, now)
        prompt_ledger.append(owner.current_session, without_transcript, now)
        missing = "session-without-staff"
        cases = (
            ("CODEX_THREAD_ID", filer.current_session, "The chart needs a label.", filer.id, filer.id, filer.name),
            ("CLAUDE_CODE_SESSION_ID", filer.current_session, "Add a chart title.", "nate", filer.id, filer.name),
            ("CLAUDE_CODE_SESSION_ID", filer.current_session, "Keep the axis visible.", "nate", filer.id, filer.name),
            ("CLAUDE_CODE_SESSION_ID", filer.current_session, other, filer.id, filer.id, filer.name),
            ("CLAUDE_CODE_SESSION_ID", owner.current_session, without_transcript, owner.id, owner.id, owner.name),
            ("CLAUDE_CODE_SESSION_ID", missing, "Show all the labels.", "nate",
             f"{missing} (no staff row)", f"{missing} (no staff row)"),
        )
        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(server.server.RequestHandlerClass, "log_request"),
              mock.patch.object(change_page, "send_message"),
              mock.patch.object(for_you, "console_address", return_value=address),
              mock.patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(home))),
              mock.patch.dict(os.environ, {"HOME": str(home), "CLAUDE_CONFIG_DIR": ""}),
              mock.patch("platform.system", return_value="Linux")):
            for number, (backend, session, words, requester, source, label) in enumerate(cases, 1):
                with self.subTest(words=words):
                    output, errors = io.StringIO(), io.StringIO()
                    identity = {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "", backend: session}
                    with (mock.patch.dict(os.environ, identity), redirect_stdout(output), redirect_stderr(errors)):
                        arguments = ["bug", owner.name, words]
                        if session == missing:
                            arguments.append("--for-nate")
                        outcome = new_item.main(arguments)
                    self.assertEqual((outcome, errors.getvalue()), (new_item.Outcome.FILED, ""))
                    server.finish_new_item_posts()
                    item = list_records.load(owner.id, f"L{number}")
                    nate = requester == "nate"
                    suffix = " (nate's words)" if nate else ""
                    self.assertEqual(item.requested_by, requester)
                    self.assertEqual(item.log[0].source, f"{source} via /new_item{suffix}")
                    assert isinstance(item.report, list_records.ListReport)
                    expected_words = f"{words}\n\n{new_item_dialog.MOCKUP_FIRST}" if nate else words
                    self.assertEqual(item.report.words, expected_words)
                    card = cache.get().body(item.report.evidence_key)
                    detail = server.studio_detail(owner.id, item).body
                    self.assertRegex(detail, rb"<small>[^<]*(?:<span[^>]*>)?" + re.escape(label.encode()) + rb"(?:</span>)? via /new_item")
                    if nate:
                        self.assertIn(b"<h3>You asked</h3>", card)
                        self.assertIn(b"<h3>Description", detail)
                    else:
                        heading = rb"<h3>Words from (?:<span[^>]*>)?" + re.escape(label.encode()) + rb"(?:</span>)?"
                        self.assertRegex(card, heading + rb"</h3>")
                        self.assertRegex(detail, heading)
                        self.assertNotIn(b"You asked", card)
            request = case.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id)
            fields = cast(dict[str, object], json.loads(server.new_item_body(request)))
            fields["notice"] = {"kind": "bug", "from_command": True, "filing": {
                "filer": {"staff_id": "not-a-staff-id"}, "words": "nate"}}
            refused = server.new_item_http(json.dumps(fields).encode(), finished=True)
            self.assertEqual(refused.status, 400)
            self.assertEqual(len(the_list.records(owner.id)), len(cases))

            item = list_records.load(owner.id, "L1")
            assert isinstance(item.report, list_records.ListReport)
            report = investigation.list_evidence_record(item.report.evidence_key)
            output, errors = io.StringIO(), io.StringIO()
            with (mock.patch.object(staff, "runtime_id", return_value=filer.current_session),
                  redirect_stdout(output), redirect_stderr(errors)):
                code = investigation.main(["remove", "--owner", owner.id, "--id", report.id])
            self.assertEqual(code, 0, errors.getvalue())
            self.assertEqual(output.getvalue(), f"{report.id} removed from Review. L1 closed.\n")
            self.assertNotIn(report.id, [entry.id for entry in investigation.records(owner.id, include_read=True)])
            self.assertNotIn(item.id, [row.id for row in the_list.records(owner.id)])
            closed = list_records.load(owner.id, item.id)
            self.assertEqual((closed.state, closed.closing_words, closed.closed_by),
                             (list_records.ItemState.CLOSED, "Filed in error", filer.name))
            self.assertEqual(closed.log[-1].source, filer.name)

    def test_bug_and_enhancement_use_the_list_from_the_new_item_window(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        owner = case.ready_submission_recipient()
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(change_page, "send_to_staff") as send):
            cases: tuple[tuple[new_item_dialog.SubmissionKind | new_item_dialog.ListKind, list_records.ReportKind, str], ...] = (
                (new_item_dialog.SubmissionKind.BUG, list_records.ReportKind.BUG, "\n\n" + new_item_dialog.MOCKUP_FIRST),
                ("enhancement", list_records.ReportKind.ENHANCEMENT, "\n\n" + new_item_dialog.MOCKUP_FIRST),
                ("task", list_records.ReportKind.TASK, ""))
            for kind, report_kind, mockup in cases:
                with self.subTest(kind=kind):
                    send.reset_mock()
                    words = f"The {report_kind} report keeps my words."
                    report = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, keeper.id),
                                     kind=kind, page="list", request_id=f"r6-{uuid4().hex}", words=words,
                                     images=(test_review_submissions.IMAGE,),
                                     page_recipient=new_item_dialog.PageRecipient.PRODUCER,
                                     assignment=new_item_dialog.ChosenAssignee(owner.id))
                    response = server.new_item_http(server.new_item_body(report), finished=True)
                    self.assertEqual(response.status, 200, response.body)
                    fields = cast(dict[str, object], json.loads(response.body))
                    key = cast(str, fields["key"])
                    item = list_records.load(keeper.id, f'L{fields["list_number"]}')
                    self.assertIsInstance(item.report, list_records.ListReport)
                    assert isinstance(item.report, list_records.ListReport)
                    self.assertEqual((item.report.kind, item.report.evidence_key, item.report.words),
                                     (report_kind, key, words + mockup))
                    self.assertEqual((list_records.item_type(item), item.owner), (list_records.TYPE_BY_REPORT[report_kind], owner.id))
                    self.assertIs(item.state, list_records.ItemState.NEW)
                    snapshot = cache.get()
                    self.assertFalse(any(entry["key"] == key for entry in snapshot.entries))
                    record = snapshot.records[key]
                    origin = review_items.submission_origin(record)
                    assert isinstance(origin, new_item_dialog.ReviewSubmission)
                    image, = origin.images
                    if kind == new_item_dialog.SubmissionKind.BUG:
                        attachment = review_page.attachment_url(key, image)
                        card = snapshot.body(key)
                        self.assertIn(b"Open List item", card)
                        self.assertNotIn(b"Mark as read", card)
                    else:
                        destination = list_destination.ListDestination(keeper.id, item.number)
                        studio_url = review_page.report_url(destination) + "&reveal=1"
                        redirect = server.request(review_page.card_url(key))
                        self.assertEqual((redirect.status, redirect.headers.get("location")), (303, studio_url))
                        self.assertEqual(fields["studio_report"], studio_url)
                        detail = server.studio_detail(keeper.id, item).body
                        self.assertIn(words.encode(), detail)
                        attachment = review_page.attachment_url(key, image, list_copy=review_page.list_review_copy(record))
                        self.assertIn(f'<a href="{attachment}"'.encode(), detail)
                        self.assertIn(f'src="{attachment}"'.encode(), detail)
                        self.assertNotIn(b"data-review-form", detail)
                    connection = HTTPConnection("127.0.0.1", server.port, timeout=5)
                    self.addCleanup(connection.close)
                    connection.request("GET", attachment.replace("&amp;", "&"))
                    image_reply = connection.getresponse()
                    self.assertEqual(image_reply.status, 200)
                    self.assertEqual(image_reply.read(), b64decode(test_review_submissions.PNG))
                    primary, copy = send.call_args_list
                    self.assertEqual((primary.args[0], copy.args[0]), (keeper.id, owner.id))
                    self.assertIn("Evidence on the List", cast(str, primary.args[2]))
                    self.assertIn(words, cast(str, copy.args[2]))
                    source = record.source
                    assert isinstance(source, review_items.InvestigationSource)
                    scoped = new_item_dialog.read_submission_key(source.record.submission_scope)
                    self.assertTrue(investigation.answer_submission(
                        source.path, scoped, "Check the menu again.", origin.reply_token, owner=keeper.id))
                    if kind == new_item_dialog.SubmissionKind.BUG:
                        answered = review_page.build_snapshot(case.root).body(key)
                        self.assertNotIn(b">Mark read</button>", answered)
                        self.assertNotIn(b"data-later-toggle", answered)
                    else:
                        answered = server.studio_detail(keeper.id, item).body
                        self.assertNotIn(b'name="outcome" value="read"', answered)
                        self.assertIn(b'data-later-toggle>Park ', answered)
                    self.assertIn(b"Check the menu again.", answered)
                    self.assertNotIn(b"data-review-form", answered)

    def test_report_recovery_waits_for_the_list_row_before_it_sends(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        owner = case.ready_submission_recipient()
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\npage.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(change_page, "send_to_staff") as send):
            for page, failure, recover in (("list", "disk", True), ("review", "disk", True),
                                           ("list", "keeper", True), ("list", "keeper", False)):
                with self.subTest(page=page, failure=failure, recover=recover):
                    send.reset_mock()
                    count = len(the_list.records(keeper.id))
                    request = replace(case.submission_request(new_item_dialog.SubmissionKind.BUG, keeper.id),
                                      page=page, request_id=f"r6-{uuid4().hex}",
                                      words=f"The {page} menu fails in case {count + 1}.",
                                      page_recipient=new_item_dialog.PageRecipient.PRODUCER,
                                      assignment=new_item_dialog.ChosenAssignee(owner.id))
                    body = server.new_item_body(request)
                    if failure == "keeper":
                        _ = write_config_fixture(conf.path("console"), "page.list.owner=missing\n")
                        failed = server.failed_new_item(body)
                        review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
                        self.assertEqual(len(the_list.records(keeper.id)), count)
                        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
                    else:
                        with mock.patch.object(the_list, "_save", side_effect=OSError("The List disk is full.")):
                            failed = server.failed_new_item(body)
                    self.assertEqual(failed.status, 503, failed.body)
                    send.assert_not_called()
                    native = next(record for record in investigation.records(keeper.id) if record.question == f"{request.words}\n\n{new_item_dialog.MOCKUP_FIRST}")
                    key = review_items.investigation_record_key(native)
                    snapshot = review_page.build_snapshot(case.root)
                    self.assertIn(key, {entry["key"] for entry in snapshot.entries})
                    self.assertFalse(review_items.on_list(snapshot.records[key]))

                    if recover:
                        review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
                        self.assertEqual(len(the_list.records(keeper.id)), count + 1)
                        self.assertEqual([call.args[0] for call in send.call_args_list], [keeper.id, owner.id])
                    retry = server.repeat_new_item(body)
                    self.assertEqual(retry.status, 200, retry.body)
                    destination = investigation.load(keeper.id, native.id).list_destination
                    assert isinstance(destination, list_destination.ListDestination)
                    recovered = list_records.load(keeper.id, f"L{destination.number}")
                    assert isinstance(recovered.report, list_records.ListReport)
                    self.assertEqual((recovered.report.evidence_key, recovered.report.words),
                                     (key, f"{request.words}\n\n{new_item_dialog.MOCKUP_FIRST}"))
                    self.assertEqual(json.loads(retry.body)["list_number"], count + 1)
                    self.assertEqual(recovered.number, count + 1)
                    self.assertEqual(recovered.owner, owner.id)
                    self.assertEqual(len(the_list.records(keeper.id)), count + 1)
                    current = review_page.build_snapshot(case.root)
                    self.assertNotIn(key, {entry["key"] for entry in current.entries})
                    self.assertTrue(review_items.on_list(current.records[key]))
                    self.assertEqual([call.args[0] for call in send.call_args_list], [keeper.id, owner.id])

    def test_initial_report_delivery_checks_the_transferred_native_record(self) -> None:
        case = test_review_submissions.ReviewSubmissionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        keeper = MORTY
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        _ = conf.path("producer_map").write_text("# Use the List producer.\n", encoding="utf-8")
        request = test_review_submissions.request(new_item_dialog.SubmissionKind.BUG)
        with investigation.file_for_list(investigation.InvestigationPurpose.BUG_REPORT):
            saved = review_submissions.submit(request)
        status = change_page.DeliveryStatus(case.root / "review")
        row = saved.request_id
        key = review_items.submission_review_key(saved)
        message = (f"{saved.words}\n\nEvidence in Review\nhttp://console/console/review.html#item={key}\n\n"
                   + change_page.reply_command(saved.key))
        record: change_page.StoredReviewMessage = {
            "source": str(saved.path), "row": row, "saved": True, "owner": saved.owner,
            "message": message, "submission_request": row,
            "scoped_reply": {"key": saved.key, "token_sha256": saved.details.reply_token_sha256},
        }
        page = change_page.ReviewMessagePage(saved.path, saved.path.parent, (row,), "", record)
        intent = change_page.DeliveryIntent(uuid4().hex, "verdict", recipients=(saved.owner,))
        with status.locked():
            status.write_slots(page, row, status.slots(page, row).updated("verdict", intent))
        delivery = change_page.MessageDelivery(page, row, intent.recipients, message, intent.attempt, (saved.owner,))
        wrapped = case.wrap_fixture()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(case.tidy_fixture(wrapped), (0, ""))
        members = replace(wrapped, rows=(*wrapped.rows, keeper))
        _ = self.enterContext(mock.patch.object(staff, "snapshot", return_value=members))
        _ = self.enterContext(mock.patch.object(staff, "authority_snapshot", return_value=members))
        self.assertFalse(saved.path.exists())
        successor = test_review_submissions.PRODUCER
        with mock.patch.object(change_page, "send_to_staff") as send:
            self.assertIsInstance(change_page.deliver_with_outcome(delivery, status), change_page.DeliveryUnconfirmed)
            with self.assertRaisesRegex(change_page.ReportAwaitingList, "still needs a List item"):
                _ = change_page.resend_submission_reply(saved.key)
            send.assert_not_called()
            self.assertEqual(the_list.records(keeper.id), [])
            restarted = change_page.DeliveryStatus(status.root)
            review_actions.recover_interrupted_list_reports()
            change_page.recover_review_messages(restarted)
            send.assert_called_once()
            native = investigation.load(successor, saved.id)
            destination = native.list_destination
            assert isinstance(destination, list_destination.ListDestination)
            self.assertEqual(destination.keeper, keeper.id)
            self.assertEqual([item.number for item in the_list.records(keeper.id)], [destination.number])
            sent = cast(str, send.call_args.args[2])
            item_key = quote(f"{keeper.id}/L{destination.number}", safe="")
            self.assertIn("Evidence on the List", sent)
            self.assertIn(f"http://console/console/studio.html#item={item_key}", sent.splitlines())
            review_actions.recover_submission_deliveries(status, review_page.PAGE_PATH)
            send.assert_called_once()

    def test_an_answered_item_never_sends_its_new_item_notice_again(self) -> None:
        # List 2985: a QUEUED notice stays pending, and each Review restart sent it again.
        case = test_review_submissions.ReviewSubmissionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        request = test_review_submissions.request(new_item_dialog.SubmissionKind.BUG)
        with investigation.file_for_list(investigation.InvestigationPurpose.BUG_REPORT):
            saved = review_submissions.submit(request)
        status = change_page.DeliveryStatus(case.root / "review")
        row = saved.request_id + change_page.ASSIGNEE_ROW_SUFFIX
        assignee = staff.StaffId("assignee-fixture")
        message = f"New bug {saved.id}. You are the assignee."
        record: change_page.StoredReviewMessage = {
            "source": str(saved.path), "row": row, "saved": True, "owner": assignee,
            "message": message, "submission_request": row,
        }
        page = change_page.ReviewMessagePage(saved.path, saved.path.parent, (row,), "", record)
        intent = change_page.DeliveryIntent(uuid4().hex, "verdict", recipients=(assignee,))
        with status.locked():
            status.write_slots(page, row, status.slots(page, row).updated("verdict", intent))
        delivery = change_page.MessageDelivery(page, row, intent.recipients, message, intent.attempt, (assignee,))

        def notices(send: mock.MagicMock) -> int:
            return sum(call.args[2] == message for call in send.call_args_list)

        with (mock.patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()) as send,
              redirect_stderr(io.StringIO())):
            change_page.deliver(delivery, status)
            self.assertEqual(notices(send), 1)
            # An open item still gets its unconfirmed notice again after a restart.
            change_page.recover_review_messages(change_page.DeliveryStatus(status.root))
            self.assertEqual(notices(send), 2)
            self.assertTrue(investigation.answer_submission(
                saved.path, new_item_dialog.read_submission_key(saved.key), "The answer.", saved.details.reply_token,
                owner=saved.owner))
            for _ in range(2):
                change_page.recover_review_messages(change_page.DeliveryStatus(status.root))
            self.assertEqual(notices(send), 2)
        restarted = change_page.DeliveryStatus(status.root)
        stored = restarted.metadata_page(page)
        assert isinstance(stored, change_page.ReviewMessagePage)
        self.assertTrue(stored.delivery_confirmed())
        self.assertIsInstance(restarted.failed_delivery(page, row), change_page.NoFailedDelivery)
        self.assertEqual(restarted.slots(page, row).intents(), ())

    def test_a_held_new_item_notice_goes_one_time_until_its_receipt(self) -> None:
        # List 3052 (I508): the sender kept the notice, and each try and each restart sent a new copy.
        case = test_review_submissions.ReviewSubmissionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        request = test_review_submissions.request(new_item_dialog.SubmissionKind.BUG)
        with investigation.file_for_list(investigation.InvestigationPurpose.BUG_REPORT):
            saved = review_submissions.submit(request)
        status = change_page.DeliveryStatus(case.root / "review")
        row = saved.request_id + change_page.ASSIGNEE_ROW_SUFFIX
        assignee = staff.StaffId("assignee-fixture")
        message = f"New bug {saved.id}. You are the assignee."
        record: change_page.StoredReviewMessage = {
            "source": str(saved.path), "row": row, "saved": True, "owner": assignee,
            "message": message, "submission_request": row,
        }
        page = change_page.ReviewMessagePage(saved.path, saved.path.parent, (row,), "", record)
        intent = change_page.DeliveryIntent(uuid4().hex, "verdict", recipients=(assignee,))
        with status.locked():
            status.write_slots(page, row, status.slots(page, row).updated("verdict", intent))
        delivery = change_page.MessageDelivery(page, row, intent.recipients, message, intent.attempt, (assignee,))
        held = change_page.DeliveryUnconfirmed(needs_staff_receipt=True, held=True)
        with (mock.patch.object(change_page, "send_to_staff", return_value=held) as send,
              mock.patch.object(staff, "delivery_recorded", return_value=False),
              redirect_stderr(io.StringIO())):
            change_page.deliver(delivery, status)
            self.assertEqual(send.call_count, 1)
            for _ in range(2):
                change_page.recover_review_messages(change_page.DeliveryStatus(status.root))
            self.assertEqual(send.call_count, 1)
        with (mock.patch.object(change_page, "send_to_staff", return_value=held) as send,
              mock.patch.object(staff, "delivery_recorded", return_value=True),
              redirect_stderr(io.StringIO())):
            change_page.recover_review_messages(change_page.DeliveryStatus(status.root))
            send.assert_not_called()
        restarted = change_page.DeliveryStatus(status.root)
        self.assertIsInstance(restarted.failed_delivery(page, row), change_page.NoFailedDelivery)
        self.assertEqual(restarted.slots(page, row).intents(), ())

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_review_recovers_two_report_drafts_after_reload(self) -> None:
        probe = test_new_item_dialog.TWO_LIST_DRAFTS_PROBE.replace(
            "const prefix = 'console.list.pending-send.', probeKey = 'test-list-drafts';",
            """const probeKey = 'test-list-drafts';
const submitted = 'console.new-item.submitted';
function storedRecipient(id) {
 for (const key of [submitted, submitted + '.' + id]) {
  const draft = JSON.parse(sessionStorage.getItem(key) || 'null');
  if (draft?.payload.request_id === id) return draft.payload.recipient_id;
 }
 return null;
}""").replace("sessionStorage.getItem(prefix + ", "storedRecipient(")
        self.assertEqual(firefox_probe_results(test_new_item_dialog.bug_fixture_page(script=probe)), [[]])

    def test_resend_reply_reads_each_native_type_and_refuses_completed_or_unknown_items(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        owner = case.ready_submission_recipient()
        with (mock.patch("platform.system", return_value="Linux"),
              mock.patch.object(change_page, "send_to_staff") as send,
              mock.patch.object(change_page.DeliveryStatus, "metadata_page",
                                side_effect=AssertionError("Resend read delivery metadata."))):
            for item_type in REPLY_TYPES:
                with self.subTest(item_type=item_type):
                    kind = new_item.FILED_KINDS[item_type]
                    filed_kind = kind if isinstance(kind, new_item_dialog.SubmissionKind) else new_item_dialog.SubmissionKind.INVESTIGATION
                    request = replace(case.submission_request(filed_kind, owner.id), kind=kind)
                    saved = review_submissions.submit(request)
                    token = saved.details.reply_token
                    question = review_submissions.list_question_reply(saved.key)
                    self.assertEqual(question is not None, item_type == new_item.ItemType.QUESTION)
                    expected = question.command if question is not None else change_page.reply_command(saved.key, token)
                    output, errors = io.StringIO(), io.StringIO()
                    with redirect_stdout(output), redirect_stderr(errors):
                        result = new_item.main(["resend-reply", saved.id])
                    self.assertEqual((result, errors.getvalue()), (0, ""))
                    self.assertEqual(output.getvalue(),
                                     f"Accepted the reply command for delivery to the owner of {saved.id}.\n")
                    send.assert_called_once_with(owner.id, change_page.SENDER,
                                                 f"Reply command for {saved.id}.\n\n{expected}", action_key=mock.ANY)
                    send.reset_mock()
                    if item_type == new_item.ItemType.INVESTIGATION:
                        with (mock.patch.object(change_page, "send_to_staff", side_effect=RuntimeError(token)),
                              redirect_stderr(errors)):
                            self.assertEqual(new_item.main(["resend-reply", saved.key]), new_item.Outcome.REFUSED)
                        self.assertEqual(errors.getvalue(), "new_item: [reply token]\n")
                        errors = io.StringIO()
                    self.assertEqual(self.run_reply_command(expected, "The resent reply works.", owner),
                                     expected if question is not None else token)
                    if item_type == new_item.ItemType.BUG:
                        closed = investigation.mark_read(owner.id, saved.id)
                        self.assertEqual(closed.state, investigation.InvestigationState.READ)
                    with redirect_stderr(errors):
                        self.assertEqual(new_item.main(["resend-reply", saved.id]), new_item.Outcome.REFUSED)
                    self.assertEqual(errors.getvalue(), "new_item: The item is not waiting for a reply.\n")
                    send.assert_not_called()
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.assertEqual(new_item.main(["resend-reply", "I999999"]), new_item.Outcome.REFUSED)
            self.assertEqual(errors.getvalue(), "new_item: No sent item has that ID.\n")
            send.assert_not_called()

    def test_resend_finds_a_transferred_item_and_holds_its_owner_lock_during_delivery(self) -> None:
        case = test_review_submissions.ReviewSubmissionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        saved = review_submissions.submit(test_review_submissions.request(new_item_dialog.SubmissionKind.BUG))
        successor = test_review_submissions.PRODUCER
        read_items = review_items.read

        def move_after_read(root: Path, *, kinds: tuple[review_items.ReviewType, ...]) -> list[review_items.ReviewItem]:
            items = read_items(root, kinds=kinds)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(case.tidy_fixture(case.wrap_fixture()), (0, ""))
            return items

        def send(address: str, sender: str, message: str) -> None:
            self.assertEqual((address, sender), (f"staff:{successor}", change_page.SENDER))
            self.assertEqual(message.splitlines()[-1], change_page.reply_command(saved.key, saved.reply_token))
            self.assertFalse(saved.path.exists())
            lock = case.root / "state" / "investigation-locks" / (successor + ".lock")
            self.assertEqual(file_lock.probe_existing_exclusive(lock), file_lock.LockAvailability.HELD)

        with (mock.patch.object(review_items, "read", side_effect=move_after_read),
              mock.patch.object(change_page, "send_message", side_effect=send) as delivered):
            self.assertEqual(change_page.resend_submission_reply(saved.id), saved.id)
        delivered.assert_called_once()

    def run_reply_command(self, command: str, words: str, owner: staff.StaffRow) -> str:
        """Run the answer command as its owner. Return the reply token, or the command of a question, which has none."""
        arguments = shlex.split(command)
        if arguments[1] == "~/.claude/scripts/production/the_list.py":
            self.assertEqual((arguments[2], arguments[-2:]), ("answer", ["--text", "<your answer>"]))
            output, errors = io.StringIO(), io.StringIO()
            with (mock.patch.object(staff, "is_owner", return_value=True),
                  mock.patch.dict(os.environ, {"CODEX_THREAD_ID": owner.current_session}),
                  redirect_stdout(output), redirect_stderr(errors)):
                result = the_list.main([*arguments[2:-1], words])
            self.assertEqual((result, output.getvalue(), errors.getvalue()), (0, f"answered {arguments[3]}\n", ""))
            return command
        self.assertEqual(arguments[:3], ["~/.claude/scripts/lib/py",
                                         "~/.claude/scripts/review_links/change_page.py", "answer-question"])
        self.assertEqual(arguments[-2:], ["--text", "<your answer>"])
        key = arguments[arguments.index("--item") + 1]
        token = arguments[arguments.index("--question") + 1]
        output, errors = io.StringIO(), io.StringIO()
        with (mock.patch.object(staff, "is_owner", return_value=True),
              redirect_stdout(output), redirect_stderr(errors)):
            result = change_page.main([*arguments[2:-1], words])
        self.assertEqual((result, output.getvalue(), errors.getvalue()), (0, f"Answered {key}\n", ""))
        return token

    def test_delivery_finishes_before_review_fixture_cleanup(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        release = threading.Event()
        observed: list[bool] = []

        def deliver() -> None:
            if release.wait(TEST_HANG_GUARD_SECS):
                observed.append(case.fixture.temporary.is_dir())

        delivery = server.server.start_new_item_delivery(deliver, claim=None)
        assert delivery is not None
        join = delivery.join

        def release_at_join(timeout: float | None = None) -> None:
            release.set()
            join(timeout)

        with mock.patch.object(delivery, "join", release_at_join):
            self.assertTrue(server.doCleanups())
        self.assertEqual(observed, [True])

    def test_identical_bugs_create_distinct_list_evidence_and_skip_review_queue(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        document = server.root.parent / "bob"
        document.mkdir()
        bob = fixture_member("producer", name="bob", doc=staff.LiveDoc(local_machine(), document))
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        _ = conf.path("producer_map").write_text("# Producers use their own rows.\n", encoding="utf-8")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        address = for_you.ConsoleAddress("127.0.0.1", server.port)
        output, errors = io.StringIO(), io.StringIO()
        words = "A waiting row has no drag grip."
        arguments = ["bug", bob.name, words, "--session", "another-session"]
        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(server.server.RequestHandlerClass, "log_request"),
              mock.patch.object(for_you, "console_address", return_value=address),
              mock.patch("platform.system", return_value="Linux"),
              redirect_stdout(output), redirect_stderr(errors)):
            for _ in range(2):
                self.assertEqual(new_item.main(arguments), new_item.Outcome.FILED, errors.getvalue())
                self.assertTrue(server.new_item_posts.wait_until_none_run())
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(output.getvalue().splitlines(), ["Bug → bob. List item 1.", "Bug → bob. List item 2."])
        first, second = the_list.records(morty.id, include_closed=True)
        self.assertEqual((first.number, second.number), (1, 2))
        assert isinstance(first.report, list_records.ListReport)
        assert isinstance(second.report, list_records.ListReport)
        self.assertNotEqual(first.report.evidence_key, second.report.evidence_key)
        snapshot = cache.get()
        queued_keys = {entry["key"] for entry in snapshot.entries}
        for item, report in ((first, first.report), (second, second.report)):
            key = report.evidence_key
            self.assertEqual((item.owner, item.producer, item.unit, item.title), (bob.id, bob.id, "", words))
            self.assertEqual((report.kind, report.words), (list_records.ReportKind.BUG, f"{words}\n\n{new_item_dialog.MOCKUP_FIRST}"))
            self.assertEqual(item.reviews, ())
            self.assertNotIn(key, queued_keys)
            self.assertIn(b"Open List item", snapshot.body(key))
            self.assertEqual((snapshot.records[key].owner, snapshot.records[key].title), (bob.id, words))


    def test_list_requester_and_mockup_follow_the_new_item_caller(self) -> None:
        server = test_serve.ReviewLinksServerTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = server.review_fixture()
        document = server.root.parent / "bob"
        document.mkdir()
        bob = fixture_member("producer", name="bob", doc=staff.LiveDoc(local_machine(), document))
        morty = fixture_member("producer", name="morty")
        builds = fixture_member("showrunner", name="builds")
        dwight = fixture_member("producer", name="dwight")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        _ = conf.path("producer_map").write_text("# Producers use their own rows.\n", encoding="utf-8")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        address = for_you.ConsoleAddress("127.0.0.1", server.port)
        words = "The requester appears in the List log."
        attempts: list[object] = []

        def send(site: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str,
                 body: bytes = b"") -> new_item.ServerReply:
            if method == "POST":
                fields = cast(dict[str, object], json.loads(body))
                attempts.append(fields["request_id"])
            return EXCHANGE(site, method, target, body)

        def lose_send_reply(site: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str,
                            body: bytes = b"") -> new_item.ServerReply:
            reply = send(site, method, target, body)
            if method == "POST":
                self.assertEqual(reply.status, 200)
                raise new_item.ServerUnavailable("The reply was lost.")
            return reply

        with (mock.patch.object(server.server, "review_cache", cache),
              mock.patch.object(server.server, "delivery_status", case.status),
              mock.patch.object(change_page, "send_to_staff"),
              mock.patch.object(new_item, "exchange", side_effect=send),
              mock.patch.object(for_you, "console_address", return_value=address),
              mock.patch("platform.system", return_value="Linux")):
            for number, (caller, relay, requester, label, route) in enumerate((
                    (builds, (), builds.id, "builds", "producer"),
                    (builds, ("--for-nate",), list_records.RequestedBy.NATE, "nate", "producer"),
                    (dwight, (), dwight.id, "dwight", "producer"),
                    (builds, (), builds.id, "builds", "selected"),
                    (builds, (), list_records.RequestedBy.NATE, "nate", "selected replay"),
                    (builds, (), builds.id, "builds", "selected retry")), 1):
                with self.subTest(requester=label, route=route):
                    scope = "" if route == "selected replay" else builds.current_session
                    draft = new_item.draft_path(address, scope, bob.id, new_item.ItemType.BUG, words)
                    request_id = "r6-" + uuid4().hex
                    if route != "producer":
                        draft.parent.mkdir(parents=True, exist_ok=True)
                        _ = draft.write_text(f"{request_id}\n{bob.id}\n", encoding="utf-8")
                    output, errors = io.StringIO(), io.StringIO()
                    arguments = ["bug", bob.name, words, *relay]
                    with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": caller.current_session}),
                          redirect_stdout(output), redirect_stderr(errors)):
                        if route == "selected replay":
                            attempts.clear()
                            with (mock.patch.object(new_item, "exchange", side_effect=lose_send_reply),
                                  mock.patch.object(review_submissions, "filed_list_submission",
                                                    side_effect=OSError("Receipt unavailable."))):
                                self.assertEqual(new_item.main([*arguments, "--for-nate"]), new_item.Outcome.FAILED,
                                                 errors.getvalue())
                                server.finish_new_item_posts()
                            self.assertTrue(draft.is_file())
                            self.assertEqual(len(the_list.records(morty.id)), number)
                        if route == "selected retry":
                            unavailable = review_submissions.ListFilingUnavailable("The producer map is unavailable.")
                            # The server keeps the save. The command ends and keeps the draft.
                            with (mock.patch.object(review_submissions, "_list_filing_producer", return_value=unavailable),
                                  mock.patch.object(new_item, "monotonic", side_effect=itertools.count(0, 60)),
                                  mock.patch.object(send_hold, "result_wait", return_value=0), server.new_item_repeats_wait()):
                                self.assertEqual(new_item.main(arguments), new_item.Outcome.FAILED, errors.getvalue())
                                server.finish_new_item_posts()
                            self.assertIn(new_item.SAVE_REPEATS, errors.getvalue())
                            self.assertIn("Run the same command again later to read the List number", errors.getvalue())
                            self.assertTrue(draft.is_file())
                            self.assertEqual(len(the_list.records(morty.id)), number - 1)
                            hold, = server.server.send_holds.open_saves()
                            self.assertTrue(server.server.send_holds.send_now(hold))
                        result = new_item.main(arguments)
                        if route == "selected replay":
                            self.assertEqual(attempts, [request_id, request_id, request_id])
                    self.assertEqual(result, new_item.Outcome.FILED, output.getvalue() + errors.getvalue())
                    server.finish_new_item_posts()
                    self.assertEqual(len(the_list.records(morty.id)), number)
                    item = list_records.load(morty.id, f"L{number}")
                    self.assertEqual(item.requested_by, requester)
                    added, = the_list.log_field_changes(item)
                    self.assertEqual(added["requested_by"], requester)
                    suffix = " (nate's words)" if requester is list_records.RequestedBy.NATE else ""
                    self.assertEqual(item.log[0].source, f"{caller.id} via /new_item{suffix}")
                    names = staff_names.StaffNames(staff.snapshot())
                    names.colors["role.showrunner"] = "#86aacc"
                    self.assertIn("<span", names.html(builds.id))
                    self.assertEqual(label, list_page.field_html("requested_by", item.requested_by, datetime.now(UTC), names,
                                                                   definition=workflow.FIXED))
                    assert isinstance(item.report, list_records.ListReport)
                    expected = (f"{words}\n\n{new_item_dialog.MOCKUP_FIRST}"
                                if requester is list_records.RequestedBy.NATE else words)
                    self.assertEqual(item.report.words, expected)
                    source = investigation.list_evidence_record(item.report.evidence_key)
                    self.assertEqual(source.question, expected)


class ListFilingRecoveryTests(unittest.TestCase):
    keeper: staff.StaffId = staff.StaffId("")
    producer: staff.StaffId = staff.StaffId("")
    unit: staff.StaffId = staff.StaffId("")
    body: bytes = b""
    notices: Path = Path()

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.server: test_serve.ReviewLinksServerTests = test_serve.ReviewLinksServerTests()

    @override
    def setUp(self) -> None:
        self.addCleanup(self.server.doCleanups)
        self.server.setUp()
        case = self.server.review_fixture()
        owner = case.ready_submission_recipient()
        self.keeper = fixture_member("producer", name="morty").id
        self.producer = fixture_member("producer", name="list-producer").id
        self.unit = fixture_member("unit", name="old-layout", parent=owner.id).id
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={self.keeper}\n")
        _ = conf.path("producer_map").write_text(f"{self.unit} = {self.producer}\n", encoding="utf-8")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        _ = self.enterContext(mock.patch.object(self.server.server, "review_cache", cache))
        _ = self.enterContext(mock.patch.object(self.server.server, "delivery_status", case.status))
        self.notices = self.enterContext(test_serve.new_item_notice_log(self.server.root, self.keeper))
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="list", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        # A legacy List draft could file for a showrunner and route the List row to a producer.
        with legacy_question_store():
            saved = review_submissions.submit(request)
        route = review_submissions.ListFilingRoute(keeper=self.keeper, owner=owner.id, producer=self.producer,
                                                   unit="", unit_id=self.unit, source="nate via /new_item")
        route_file = review_submissions.image_folder(saved).parent / "list-filing.json"
        _ = route_file.write_text(json.dumps(route), encoding="utf-8")
        marker = route_file.with_name("first-message.json")
        _ = marker.write_text(json.dumps({"kind": saved.kind, "request_id": saved.request_id,
                                          "evidence_origin": ""}), encoding="utf-8")
        self.body = self.server.new_item_body(request)

    def stage_pending_filing(self) -> None:
        with mock.patch("scripts.production.the_list._save", side_effect=OSError("The List write stopped.")):
            reply = self.server.failed_new_item(self.body)
        self.assertEqual(reply.status, 503, reply.body)
        self.assertEqual(the_list.records(self.keeper), [])
        self.assertEqual(test_serve.read_new_item_notices(self.notices), [])

    def test_resumed_list_filing_uses_the_renamed_unit(self) -> None:
        self.stage_pending_filing()
        _ = staff.rename(self.unit, "new-layout")
        reply = self.server.repeat_new_item(self.body)
        self.assertEqual(reply.status, 200, reply.body)
        row, = the_list.records(self.keeper)
        self.assertEqual(row.unit, "new-layout")

    def test_missing_staff_record_keeps_list_filing_pending(self) -> None:
        self.stage_pending_filing()
        status = self.server.server.delivery_status
        pending, = review_submissions.pending_initial_deliveries(status.root)
        members = staff.snapshot()
        path = staff.record_path()
        original = path.read_bytes()
        path.unlink()
        try:
            with staff.supplied_snapshot(members), redirect_stderr(io.StringIO()) as errors:
                review_actions.recover_submission_deliveries(status, review_page.PAGE_PATH)
            self.assertIn("cannot read staff record", errors.getvalue())
            self.assertEqual(list(review_submissions.pending_initial_deliveries(status.root)), [pending])
            self.assertEqual(the_list.records(self.keeper), [])
            self.assertEqual(test_serve.read_new_item_notices(self.notices), [])
        finally:
            _ = path.write_bytes(original)
        reply = self.server.repeat_new_item(self.body)
        self.assertEqual(reply.status, 200, reply.body)
        row, = the_list.records(self.keeper)
        notice, = test_serve.read_new_item_notices(self.notices)
        self.assertEqual(notice["rows"], [row.id])

    def test_readable_staff_record_without_the_producer_permanently_skips_the_row(self) -> None:
        self.stage_pending_filing()
        members = staff.snapshot()
        absent = replace(members, rows=tuple(row for row in members.rows if row.id != self.producer))
        path = staff.record_path()
        _ = path.write_text(absent.encode(), encoding="utf-8")
        with redirect_stderr(io.StringIO()) as errors:
            reply = self.server.repeat_new_item(self.body)
        self.assertEqual(reply.status, 200, errors.getvalue())
        saved = cast(dict[str, object], json.loads(reply.body))
        self.assertNotIn("list_number", saved)
        self.assertIn(f"{self.producer}: The producer has no current producer staff row.", errors.getvalue())
        _ = path.write_text(members.encode(), encoding="utf-8")
        retry = self.server.new_item_http(self.body, finished=True)
        self.assertEqual(retry.status, 200, retry.body)
        repeated = cast(dict[str, object], json.loads(retry.body))
        self.assertEqual(repeated["id"], saved["id"])
        self.assertNotIn("list_number", repeated)
        self.assertEqual(the_list.records(self.keeper), [])
        notice, = test_serve.read_new_item_notices(self.notices)
        self.assertEqual(notice["rows"], [])


if __name__ == "__main__":
    _ = unittest.main()
