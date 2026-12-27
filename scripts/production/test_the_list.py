"""Test The List against private staff records and state folders."""
from __future__ import annotations

import errno
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import zlib
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import IO, Literal, Protocol, cast, final, override
from unittest import mock
from unittest.mock import ANY, MagicMock, Mock, patch
from urllib.parse import urlencode
from uuid import uuid4
from zoneinfo import ZoneInfo

from scripts.production import list_design, list_destination
from scripts.review_links import console_paths, settings_page
from scripts.console_text import check as console_text
from scripts.console_text.test_support import ConsoleEditingReviewer, accepting_console_text, using_console_reviewer
from scripts.list_stop import admission
from scripts.agents import remote
from scripts.agents.remote import local_machine
from scripts.herdr.place import HerdrPlace
from scripts.lib import atomic_file, conf, file_lock, operation_deadline, ssh_command
from scripts.lib.garbage_test_support import loop_objects
from scripts.lib.user_zone import shown_time, user_zone
from scripts.message import send_result, session_send
from scripts.message.courier_result_test_support import SAVED, SUBMITTED
from scripts.notify import review
from scripts.production import list_records, list_settings, plan_state, producer_map, readiness, unrouted_alert
from scripts.production.list_records import ItemState, ItemType, NoStep, StepStarted, WorkStep, shown_step
from scripts.production import change_review, change_routing, delivery_state, go_notice, investigation, list_exchange, new_item_answer, new_records, queue_order, record_store, repeat_rule, session_pane, staff, the_list, update_registration
from scripts.production.staff_test_support import legacy_producer_fixture
from scripts.production.staff_rows_test_support import OWNER, OTHER, RUNNER
from scripts.review_links import list_question_delivery
from scripts.review_links import change_page, go_ledger, image_store, images, list_draft, list_page, new_item_dialog, question_record, review_items, review_submissions, staff_names, studio_cache

MORTY = staff.StaffRow(staff.StaffId("536997b5-4415-4cb1-b683-d777e02e9a22"), "producer", "morty", staff.StaffRoot(),
                       current_session=staff.StaffId("20fa30c6-3cad-493a-b74a-0e408a93f865"))
BOB = staff.StaffRow(staff.StaffId("a02a55c8-a2c4-47d9-bf99-fd30ffe75247"), "producer", "bob", staff.StaffRoot(),
                     current_session=staff.StaffId("32c954ea-25b3-44e7-9eed-3218ce9df1d6"))
START = datetime(2026, 11, 16, 18, tzinfo=UTC)
UPKEEP_INTERVAL = timedelta(minutes=2)
# The process tests stop a send after this many seconds; the live budget is send.py's.
SHORT_SEND_SECONDS = 2.0
LIST_TEXT_LIMITS = {
    "max_chars.title": 200,
    "max_chars.latest_status": 80,
    "max_chars.next_step": 72,
    "max_chars.evidence_line": 90,
}
REFUSAL_LIMITS = ("Keep the length limits: --title 200 characters, --latest-status 80 characters, --next-step 72 characters, "
                  + "--description 80 characters, --evidence 90 characters per line, --add-evidence 90 characters per line. "
                  + console_text.FIXED_RULES)
LIST_ROW_EXAMPLES = Path(__file__).with_name("fixtures") / "list_rows"
LIST_CACHE_SETTINGS = "# whole: 1..\ndetail_cache_bytes=16777216\n# whole: 1..\nprojection_cache_rows=8192\n"


def scheduled_send_seconds() -> float:
    return cast(Callable[[], float], getattr(the_list, "_scheduled_send_seconds"))()


@contextmanager
def fixed_scheduled_clock() -> Generator[None]:
    with (patch.object(time, "monotonic", return_value=0.0),
          patch.object(the_list, "monotonic", return_value=0.0)):
        yield


@contextmanager
def accept_scheduled_sends(record: Callable[[str, list_records.RunNotice], None], *,
                           reply: str = "SENT: delivered\n") -> Generator[None]:
    def launch(command: list[str], *, stdout: IO[bytes], pass_fds: tuple[int, ...],
               **_options: object) -> MagicMock:
        _, identity, _, kind = command[command.index("--key") + 1].split(":")
        record(identity, list_records.RunNotice[kind.upper()])
        output_size = stdout.write(reply.encode())
        _ = os.write(pass_fds[0], f"0 {output_size} 0\n".encode())
        return MagicMock(returncode=0)

    with patch.object(subprocess, "Popen", side_effect=launch):
        yield


# These scheduled cases check how the sender process and its children end, so their sender runs as a process.
PROCESS_SENDER_CASES = frozenset({"slow notice", "accepted notice", "orphan sender", "exited sender"})


@contextmanager
def scheduled_sender_in_process(sender: Path) -> Generator[None]:
    """Run the fixture sender in this process, and write the report that the sender group wrapper writes."""
    code = compile(sender.read_text(), str(sender), "exec")

    def launch(command: list[str], *, stdin: IO[bytes], stdout: IO[bytes], stderr: IO[bytes], pass_fds: tuple[int, ...],
               **_options: object) -> MagicMock:
        assert str(sender) in command, command
        output, errors = io.StringIO(), io.StringIO()
        status = 0
        with (patch.object(sys, "argv", command[command.index(str(sender)):]),
              patch.object(sys, "stdin", io.StringIO(stdin.read().decode())),
              patch.dict(os.environ, {"SEND_REPEAT_NOTICE_JOB": "1"}), redirect_stdout(output), redirect_stderr(errors)):
            try:
                exec(code, {"__name__": "__main__", "__file__": str(sender)})
            except SystemExit as exit_status:
                status = exit_status.code if isinstance(exit_status.code, int) else 0 if exit_status.code is None else 1
        output_bytes, error_bytes = output.getvalue().encode(), errors.getvalue().encode()
        _ = stdout.write(output_bytes)
        _ = stderr.write(error_bytes)
        _ = os.write(pass_fds[0], f"{status} {len(output_bytes)} {len(error_bytes)}\n".encode())
        return MagicMock(returncode=0)

    with patch.object(subprocess, "Popen", side_effect=launch):
        yield


def copy_list_item(identity: str, *, source_keeper: staff.StaffId, destination_keeper: staff.StaffId) -> None:
    """Copy a List fixture into another keeper's folder."""
    filename = f"{identity}.md"
    destination = list_records.folder(destination_keeper)
    destination.mkdir(parents=True, exist_ok=True)
    _ = shutil.copyfile(list_records.folder(source_keeper) / filename, destination / filename)


class ProducerScopedUpdate(Protocol):
    def __call__(self, keeper: staff.StaffId, identity: str, changes: the_list.ItemChanges, *,
                 source: str, assigned_to: staff.StaffRow, schedule_edits: the_list.ScheduleChanges) -> the_list.ListEdit: ...


scoped_update = cast(ProducerScopedUpdate, getattr(the_list, "_update"))


class PreviousLogEntry(Protocol):
    @property
    def what(self) -> object: ...


class PreviousListItem(Protocol):
    @property
    def title(self) -> str: ...

    @property
    def latest_status(self) -> str: ...

    @property
    def next_step(self) -> str: ...

    @property
    def log(self) -> tuple[PreviousLogEntry, ...]: ...

    @property
    def latest_status_time(self) -> object: ...

    @property
    def unread_since(self) -> object: ...


class PreviousListReader(Protocol):
    def load(self, keeper: staff.StaffId, identity: str) -> PreviousListItem: ...

    def update(self, keeper: staff.StaffId, identity: str, changes: dict[str, str], *,
               source: str) -> PreviousListItem: ...


@final
class TheListTests(unittest.TestCase):
    root: Path = Path()
    list_config: Path = Path()

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.notices: list[tuple[staff.StaffId, str]] = []
        self.send_patch = patch.object(the_list, "_send_assignment_notice", side_effect=self.record_notice)

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        staff_file = self.root / "staff.json"
        rows = [row.to_json() for row in (MORTY, RUNNER, OWNER, OTHER, BOB)]
        _ = staff_file.write_text(json.dumps({"schema": 1, "rows": rows}))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "STAFF_FILE": str(staff_file),
            "SHOWRUNNER_STATE_DIR": str(self.root / "state"), "CODEX_THREAD_ID": "",
            "REVIEW_LINKS_ROOT": str(self.root / "reviews"),
            "CLAUDE_CODE_SESSION_ID": MORTY.current_session,
            # Each date this file expects is a New York date; the live zone setting must not move it.
            "USER_ZONE": "America/New_York"}))
        _ = os.environ.pop("CONF_DIR", None)
        self.list_config = self.root / ".claude/config/the_list.conf"
        self.list_config.parent.mkdir(parents=True)
        _ = self.list_config.with_name("console.conf").write_text(f"page.list.owner={MORTY.id}\n")
        settings = {**LIST_TEXT_LIMITS, "series_run_limit": 730, "confirm_wait_minutes": 15, "max_tags": 3,
                    "question_answer.owner_minutes": 10, "question_answer.producer_minutes": 10}
        text_settings = "".join(f"# whole: 1..\n{key}={limit}\n" for key, limit in settings.items())
        _ = self.list_config.write_text(LIST_CACHE_SETTINGS + text_settings + "late_working_time=23:59\n")
        _ = self.enterContext(patch.object(the_list, "now", return_value=START))
        self.enterContext(accepting_console_text())
        _ = self.send_patch.start()
        self.addCleanup(self.send_patch.stop)

    def record_notice(self, recipient: staff.StaffRow, text: str, *, urgent: bool = False,
                      accept_deferred: bool = False, once_key: str = "") -> None:
        del urgent, once_key
        if accept_deferred:
            self.assertIn("name an ETA", text)
        self.notices.append((recipient.id, text))

    def command(self, *args: str) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            result = the_list.main(list(args))
        return result, output.getvalue(), errors.getvalue()

    def add(self, title: str = "Deliver the page", *, number: int | the_list.NextNumber | the_list.ReservedNumber = the_list.NextNumber.AVAILABLE,
            changes: the_list.ItemChanges | None = None) -> list_records.ListItem:
        return the_list.add(MORTY.id, title, owner=RUNNER.id, source="nate", number=number,
                            changes=changes if changes is not None else {})

    def check_working(self, identity: str, count: int, step: WorkStep | NoStep) -> None:
        saved = list_records.load(MORTY.id, identity)
        self.assertEqual((saved.state, saved.working_count, shown_step(saved)), (ItemState.WORKING, count, step))
        self.assertEqual(sum(isinstance(change.what, StepStarted) for change in saved.log), count)

    def test_working_entries(self) -> None:
        for model, count, code, study, task in (
            (list_settings.Model.OLD, 0, NoStep.ABSENT, NoStep.ABSENT, NoStep.ABSENT),
            (list_settings.Model.NEW, 1, WorkStep.WRITING, WorkStep.INVESTIGATING, WorkStep.TASK_WORKING),
        ):
            with self.subTest(model=model):
                list_settings.write_model(list_records.folder(MORTY.id), model)
                bug = self.add(changes={"item_type": ItemType.BUG})
                _ = the_list.update(MORTY.id, bug.id, {"state": ItemState.WORKING}, source="runner")
                self.check_working(bug.id, count, code)
                _ = the_list.update(MORTY.id, bug.id, {"item_type": ItemType.INVESTIGATION}, source="runner")
                self.check_working(bug.id, count * 2, study)

                queued = self.add(changes={"item_type": ItemType.INVESTIGATION})
                _ = the_list.queue_item(MORTY.id, queued.id, top=False, source="runner")
                with patch.object(the_list, "save_item", wraps=the_list.save_item) as save:
                    _ = the_list.start_item(MORTY.id, queued.id, {"eta": list_records.EtaStatus.NO_ETA_YET}, source="runner")
                self.assertEqual(save.call_count, 1)
                self.check_working(queued.id, count, study)

                immediate = self.add(changes={"item_type": ItemType.TASK, "state": ItemState.WORKING})
                self.check_working(immediate.id, count, task)
                closed = the_list.close(MORTY.id, immediate.id, "Complete.", source="runner")
                self.assertEqual((closed.working_count, shown_step(closed)), (count, NoStep.ABSENT))
                reopened = the_list.reopen(MORTY.id, immediate.id, source="runner")
                if model is list_settings.Model.OLD:
                    self.assertEqual((reopened.state, reopened.working_count, shown_step(reopened)),
                                     (ItemState.NEW, 0, NoStep.ABSENT))
                else:
                    self.check_working(immediate.id, 2, task)

                key = "sdlc/C7" if model is list_settings.Model.OLD else "sdlc/C8"
                report = list_records.ListReport(list_records.ReportKind.CHANGE, key, "Check the scroll.")
                destination = the_list.file_report(MORTY.id, report, "Check the scroll", owner=RUNNER.id,
                                                   producer=MORTY.id, unit="", source="nate",
                                                   state=ItemState.WORKING)
                identity = f"L{destination.number}"
                self.check_working(identity, count, code)
                _ = the_list.update(MORTY.id, identity, {"state": ItemState.DELIVERED, "next_step": "Scroll the page."},
                                    source="runner")
                _ = the_list.not_fixed(MORTY.id, identity, "It stops.", "The page still fails.", source="morty")
                self.check_working(identity, count * 2, code)

                scheduled = self.add("Check the figures", changes={
                    "item_type": ItemType.TASK, "state": ItemState.SCHEDULED,
                    "schedule": list_records.ScheduledRun(START, "Check the figures."),
                })
                with (fixed_scheduled_clock(), patch.object(remote, "local_machine", return_value="natedev"),
                      accept_scheduled_sends(lambda identity, notice: None)):
                    the_list.fire_scheduled(UPKEEP_INTERVAL)
                self.check_working(scheduled.id, count, task)

                picture = self.add(changes={"item_type": ItemType.BUG, "state": ItemState.DELIVERED})
                _ = the_list.save_image_answer(MORTY.id, picture.id, "review:picture", "Move the link.",
                                               image_id="000000000001", approved=False)
                self.check_working(picture.id, count, code)

                delivered, (ask,) = self.read_with_go_asks(ItemState.DELIVERED, OWNER.id)
                feedback = list_records.PageFeedback("tell-link", "Move the link.")
                with patch.object(the_list, "save_item", wraps=the_list.save_item) as save:
                    _ = the_list.save_feedback(MORTY.id, delivered.id, feedback)
                self.assertEqual(save.call_count, 1)
                self.check_working(delivered.id, count, code)
                told = list_records.load(MORTY.id, delivered.id)
                entries = told.log[len(delivered.log):]
                self.assertEqual((entries[0].what, entries[1].what), (list_records.WORKING_CHANGE, feedback))
                given = the_list.give_go(MORTY.id, delivered.id, ask.ask_id, "0" * 32, source="nate").item
                self.assertIs(given.unread_since, list_records.NoTimestamp.UNSET)

                source_key = f"submission/question/width-{model.value}"
                exchange = list_exchange.Exchange(
                    list_exchange.Source.SCOPED_REPLY, source_key, "followup:1", list_exchange.Direction.ANSWER_TO_NATE,
                    "Which width?", START - timedelta(minutes=2), list_exchange.Nate.USER, RUNNER.id,
                    list_exchange.ExchangeAnswer("Use 800 pixels.", START - timedelta(minutes=1),
                                                 list_exchange.AnswerRead.UNREAD),
                    binding=list_exchange.ExchangeBinding(list_exchange.QuestionSlot("width"),
                                                          list_exchange.ReplyWithoutEvent.SLOT))
                with the_list.lock_exchange_source(source_key) as source:
                    row = the_list.file_exchanges(source, (exchange,), exchange.question,
                                                  linked=the_list.NextNumber.AVAILABLE, owner=RUNNER.id,
                                                  members=staff.snapshot())
                question_id = f"L{row.number}"
                self.assertIs(list_records.load(row.keeper, question_id).state, ItemState.ANSWERED)
                _ = the_list.save_message(row.keeper, question_id, sender=list_exchange.Nate.USER,
                                          action=list_exchange.ConversationAction.ASK, words="Which height?",
                                          request="height", recipient=RUNNER.id)
                question = list_records.load(row.keeper, question_id)
                self.assertEqual((question.state, question.working_count), (ItemState.WORKING, count))
                self.assertFalse(any(isinstance(entry.what, StepStarted) for entry in question.log))

    def test_move_change_accepts_only_the_initial_step(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        work = self.add("Original work")
        key = "runner/C12"
        separate = the_list.add_change_item("Check the page", owner=RUNNER.id, review_key=key, source="change review")
        self.check_working(separate, 1, WorkStep.TASK_WORKING)
        store = list_records.item_store(MORTY.id)
        with store.locked():
            move = the_list.prepare_published_change_move(key, separate, work.id)
        self.assertEqual(move.source_removals, (store.path(separate),))
        self.assertNotIn(b"Step started", move.destination_writes[store.path(work.id)])
        event = StepStarted("proof", 1, "tool", "worker", WorkStep.PROVING, START)
        _ = the_list.record_step(MORTY.id, separate, event, source="runner")
        with store.locked(), self.assertRaisesRegex(list_records.ListError, "saved activity"):
            _ = the_list.prepare_published_change_move(key, separate, work.id)

    def test_record_step_retry_after_reload(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add(changes={"state": ItemState.WORKING, "item_type": ItemType.BUG})
        before = the_list.mark_read(MORTY.id, item.id, source="nate")
        self.notices.clear()
        event = StepStarted("review", 1, "tool", "worker", WorkStep.REVIEWING, START)
        with patch.object(the_list, "save_item", wraps=the_list.save_item) as save:
            result = the_list.record_step(MORTY.id, item.id, event, source="runner")
            loaded = list_records.load(MORTY.id, item.id)
            self.assertEqual(result, loaded)
            self.assertEqual(loaded.log, (*before.log, list_records.ItemChange(START, event, "runner")))
            self.assertEqual((loaded.unread_since, shown_step(loaded)), (list_records.NoTimestamp.UNSET, WorkStep.REVIEWING))
            retry = the_list.record_step(MORTY.id, loaded.id, event, source="runner")
            self.assertEqual(retry, loaded)
            self.assertEqual(save.call_count, 1)
        self.assertEqual(self.notices, [])
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.OLD)
        _ = the_list.record_step(MORTY.id, item.id, replace(event, event_id="next", step=WorkStep.TESTING), source="runner")
        self.assertEqual(list_records.load(MORTY.id, item.id), loaded)

    def test_found_work_returns(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        add = list_records.FoundWorkAnswer.ADD
        for kind, current, found_kind, count, expected in (
            (ItemType.BUG, WorkStep.TESTING, ItemType.BUG, 2, WorkStep.WRITING),
            (ItemType.INVESTIGATION, WorkStep.REPORTING, ItemType.TASK, 2, WorkStep.INVESTIGATING),
            (ItemType.TASK, WorkStep.REVIEWING, ItemType.BUG, 2, WorkStep.WRITING),
            (ItemType.TASK, WorkStep.REPORTING, ItemType.TASK, 2, WorkStep.TASK_WORKING),
            (ItemType.BUG, WorkStep.WRITING, ItemType.BUG, 1, WorkStep.WRITING),
        ):
            with self.subTest(kind=kind, current=current):
                item = self.add(changes={"item_type": kind, "state": ItemState.WORKING})
                key = MORTY.id, item.id
                if shown_step(item) is not current:
                    event = StepStarted("later", 1, "tool", "worker", current, START)
                    _ = the_list.record_step(*key, event, source="runner")
                found = list_records.FoundWork("Check the link", "The link fails.", "The link opens.",
                                               found_kind, add, "The page needs it.")
                question = the_list.found_work(*key, RUNNER, found, request="ask")
                before = list_records.load(*key)
                _ = the_list.answer_question(*key, question.question_id, add, "Include the link.", "answer")
                saved = list_records.load(*key)
                self.assertEqual((saved.working_count, shown_step(saved)), (count, expected))
                changes = [change.what for change in saved.log[len(before.log):]]
                self.assertEqual([change.question.subject for change in changes
                                  if isinstance(change, list_records.AgentQuestionAnswered)], [found])
                self.assertEqual([change.step for change in changes if isinstance(change, StepStarted)],
                                 [] if count == 1 else [expected])

    def test_display_reads_only_the_selected_items(self) -> None:
        first = self.add("First item")
        second = self.add("Second item")
        selected = frozenset({second.id})
        self.assertEqual(the_list.records(MORTY.id), [first, second])
        self.assertEqual(the_list.records(MORTY.id, only_items=selected), [second])
        self.assertEqual(the_list.records(MORTY.id, only_items=frozenset()), [])
        rows = the_list.display_list_records(include_closed=True, only_items=selected)
        self.assertEqual([row.item for row in rows], [second])
        self.assertEqual(the_list.display_list_records(include_closed=True, only_items=frozenset()), [])

    def test_conversation_saves_once_and_waits_for_both_replies(self) -> None:
        item = self.add()

        def ask(request: str) -> the_list.SavedMessage:
            saved = the_list.save_message(
                MORTY.id, item.id, sender=list_exchange.Nate.USER, action=list_exchange.ConversationAction.ASK,
                words="What changed?", request=request, recipient=RUNNER.id, notify=True)
            assert saved is not None
            return saved

        first = ask("first")
        repeated = ask("first")
        self.assertTrue(repeated.repeated)
        self.assertEqual(first.message, repeated.message)
        second = ask("second")
        self.assertNotEqual(first.message.id, second.message.id)
        for index, question in enumerate((second, first)):
            result = the_list.save_message(
                MORTY.id, item.id, sender=RUNNER.id, action=list_exchange.ConversationAction.REPLY,
                words="The gate passed.", request=f"reply-{index}", reply_to=question.message.id)
            assert result is not None and result.item.conversation is not None
            expected = (list_exchange.ConversationMembership.WAITING if index == 0
                        else list_exchange.ConversationMembership.ANSWERED)
            self.assertIs(result.item.conversation.membership(), expected)
        saved = list_records.load(MORTY.id, item.id)
        assert saved.conversation is not None
        self.assertEqual(len(saved.conversation.messages), 4)
        self.assertEqual(saved.conversation.messages[0].intent, first.message.intent)
        self.assertEqual([question.answer is not None for question in saved.questions], [True, True])

    def test_the_detail_cache_evicts_records_by_bytes_and_forgets_deleted_records(self) -> None:
        first, second = self.add("First"), self.add("Later")
        folder = list_records.folder(MORTY.id)
        path = folder / f"{first.id}.md"
        kept = list_records.load(MORTY.id, first.id)
        cache = list_records._decoded_items  # pyright: ignore[reportPrivateUsage]
        limit = cache[path].size
        with patch.object(list_records, "_detail_cache_limit", return_value=limit):
            self.assertEqual(list_records.load(MORTY.id, second.id), second)
            self.assertNotIn(path, cache)
            self.assertEqual(again := list_records.load(MORTY.id, first.id), first)
            self.assertIsNot(again, kept)
        path.unlink()
        _ = the_list.list_projections()
        self.assertNotIn(path, cache)

    def test_projection_cache_uses_its_limit_and_forgets_deleted_records(self) -> None:
        first, second = self.add("First"), self.add("Later")
        with patch.object(the_list, "_projection_cache_limit", return_value=1):
            scan = the_list.list_projections()
        self.assertEqual({row.number for row in scan.rows}, {first.number, second.number})
        cache = the_list._decoded_projections  # pyright: ignore[reportPrivateUsage]
        folder = list_records.folder(MORTY.id).resolve()
        kept = [path for path in cache if path.parent == folder]
        self.assertEqual(len(kept), 1)
        kept[0].unlink()
        scan = the_list.list_projections()
        self.assertEqual(len(scan.rows), 1)
        self.assertNotIn(kept[0], cache)

    def test_detail_hit_applies_a_lower_limit_with_one_read(self) -> None:
        first, second = self.add("First"), self.add("Later")
        kept = list_records.load(MORTY.id, first.id)
        _ = list_records.load(MORTY.id, second.id)
        cache = list_records._decoded_items  # pyright: ignore[reportPrivateUsage]
        path = list_records.folder(MORTY.id) / f"{first.id}.md"
        with patch.object(list_records, "_detail_cache_limit", return_value=cache[path].size) as limit:
            self.assertIs(list_records.load(MORTY.id, first.id), kept)
            limit.assert_called_once_with()
        self.assertEqual(list(cache), [path])

    def test_projection_hit_applies_a_lower_limit_with_one_read(self) -> None:
        first, second = self.add("First"), self.add("Later")
        _ = the_list.list_projections()
        cache = the_list._decoded_projections  # pyright: ignore[reportPrivateUsage]
        with (patch.object(the_list, "_projection_cache_limit", return_value=1) as limit,
              patch.object(the_list, "_studio_display_item", side_effect=AssertionError("decoded again"))):
            row = the_list.read_review_handoff(MORTY.id, second.id, user_zone())
            limit.assert_called_once_with()
        self.assertEqual(row.item.number, second.number)
        self.assertEqual(len(cache), 1)
        with patch.object(the_list, "_projection_cache_limit", return_value=1) as limit:
            scan = the_list.list_projections()
            limit.assert_called_once_with()
        self.assertEqual({row.number for row in scan.rows}, {first.number, second.number})

    def test_refresh_repairs_damaged_index_entries(self) -> None:
        item = self.add("Recover this title")
        folder = list_records.folder(MORTY.id)
        entry, = folder.parent.glob(f".*-projection/{item.id}.json.z")
        complete = entry.read_bytes()
        cache: dict[Path, tuple[record_store.FileStamp, the_list.ValidatedListProjection]] = {}
        for damage, content in (("empty", b""), ("short", complete[:len(complete) // 2]),
                                ("zeros", bytes(len(complete)))):
            with self.subTest(damage=damage), patch.object(the_list, "_decoded_projections", cache):
                _ = entry.write_bytes(content)
                cache.clear()
                scan = the_list.list_projections()
                self.assertTrue(scan.unindexed)
                self.assertEqual(scan.rows, ())
                self.assertFalse(the_list.refresh_list_projections().unindexed)
                cache.clear()
                row, = the_list.list_projections().rows
                self.assertEqual((row.number, row.summary.title), (item.number, item.title))

    def test_record_save_flushes_to_disk_but_index_refresh_does_not(self) -> None:
        flushed: list[os.stat_result] = []
        fsync = os.fsync

        def observe(fd: int) -> None:
            flushed.append(os.fstat(fd))
            fsync(fd)

        def was_flushed(path: Path) -> bool:
            saved = path.stat()
            return any(os.path.samestat(saved, observed) for observed in flushed)

        with patch.object(os, "fsync", observe):
            item = self.add()
            folder = list_records.folder(MORTY.id)
            self.assertTrue(was_flushed(folder / f"{item.id}.md"))
            self.assertTrue(was_flushed(folder))
            entry, = folder.parent.glob(f".*-projection/{item.id}.json.z")
            self.assertFalse(was_flushed(entry))
            self.assertFalse(was_flushed(entry.parent))
            flushed.clear()
            entry.unlink()
            _ = entry.with_name(f".{entry.name}.0.locked.tmp").write_bytes(b"interrupted")
            row, = the_list.refresh_list_projections().rows
            self.assertEqual(row.number, item.number)
            self.assertFalse(was_flushed(entry))
            self.assertFalse(was_flushed(entry.parent))

    def test_saved_work_facts_follow_the_log(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        source = self.add("Improve the layout", changes={"item_type": ItemType.ENHANCEMENT})
        member = self.add("First draft", changes={"item_type": ItemType.BUG, "state": ItemState.QUEUED})
        plan = the_list.make_plan(MORTY.id, source.id, (member.number,), "convert")
        _ = the_list.record_plan_approval(MORTY.id, plan.id, list_records.PlanApproved("v7", "Add to queue"))
        _ = the_list.update(MORTY.id, member.id, {"state": ItemState.DELIVERED}, source="morty")
        _ = the_list.close(MORTY.id, member.id, "The draft is ready.", source="nate")
        bug = self.add("Fix the width", changes={"item_type": ItemType.BUG, "state": ItemState.WORKING})
        other = self.add("Other draft", changes={"item_type": ItemType.BUG, "state": ItemState.DELIVERED})
        rows = {row.number: row.summary for row in the_list.list_projections().rows}
        self.assertFalse(rows[other.number].delivered_in_plan)
        self.assertTrue(rows[plan.number].plan_approved)
        self.assertEqual(rows[member.number].part_of, plan.number)
        self.assertTrue(rows[member.number].delivered_in_plan)
        self.assertEqual(rows[member.number].state, ItemState.CLOSED)
        self.assertEqual(shown_step(rows[bug.number]), WorkStep.WRITING)
        review = StepStarted("review", 1, "tool", "worker", WorkStep.REVIEWING, START)
        _ = the_list.record_step(MORTY.id, bug.id, review, source="runner")
        updated, = (row.summary for row in the_list.list_projections().rows if row.number == bug.number)
        self.assertEqual(shown_step(updated), WorkStep.REVIEWING)

    def test_projection_revision_proves_copies_and_repairs_only_once(self) -> None:
        folder = list_records.folder(MORTY.id)
        list_settings.write_model(folder, list_settings.Model.NEW)
        plan = self.add("Prepare the release", changes={"item_type": ItemType.PLAN, "state": ItemState.NEW})
        current_version = 20
        for version, change, decodes in (
            (current_version, "copy", 0), (current_version, "same", 0), (current_version, "published change", 0),
            (current_version, "item number", 0), (current_version, "tag", 0), (current_version, "report", 0),
            (current_version, "change question", 0), (current_version, "title", 1),
            (19, "same", 1), (19, "ended question", 1),
            (18, "copy", 1), (18, "same", 1), (18, "report", 1), (18, "change question", 1),
            (17, "range", 1), (16, "range", 1),
            (16, "copy", 1), (16, "same", 1), (16, "published change", 1), (16, "item number", 1), (16, "tag", 1), (16, "title", 1),
            (15, "copy", 1), (15, "same", 1), (15, "feedback", 1), (15, "published change", 1), (15, "item number", 1), (15, "tag", 1),
            (15, "title", 1),
            (14, "copy", 1), (14, "same", 1), (14, "step", 1), (14, "feedback", 1), (14, "keyless", 1), (14, "published change", 1),
            (14, "report", 1), (14, "change question", 1), (14, "item number", 1), (14, "tag", 1), (14, "title", 1),
            (13, "copy", 1), (13, "same", 1), (13, "step", 1), (13, "feedback", 1), (13, "keyless", 1), (13, "report", 1),
            (13, "item number", 1), (13, "tag", 1), (13, "title", 1), (13, "published change", 1),
            (12, "copy", 1), (12, "same", 1), (12, "step", 1), (12, "feedback", 1), (12, "keyless", 1), (12, "report", 1),
            (12, "item number", 1), (12, "title", 1), (12, "published change", 1),
            (11, "copy", 1), (11, "same", 1), (11, "step", 1), (11, "keyless", 1), (11, "feedback", 1), (11, "parked", 1),
            (11, "report", 1), (11, "item number", 1), (11, "published change", 1), (11, "title", 1),
            (10, "copy", 1), (10, "same", 1), (10, "step", 1), (10, "part_of", 1), (10, "not_before", 1), (10, "keyless", 1),
            (10, "feedback", 1), (10, "legacy", 1), (10, "parked", 1), (10, "old alert", 1), (10, "title", 1),
            (9, "copy", 1), (9, "same", 1), (9, "step", 1), (9, "part_of", 1), (9, "not_before", 1), (9, "keyless", 1),
            (9, "feedback", 1), (9, "legacy", 1), (9, "parked", 1), (9, "old alert", 1), (9, "title", 1),
            (8, "copy", 1), (8, "same", 1), (8, "step", 1), (8, "part_of", 1),
            (8, "design", 1), (8, "not_before", 1), (8, "keyless", 1),
            (8, "feedback", 1), (8, "legacy", 1), (8, "parked", 1), (8, "old alert", 1), (8, "title", 1),
            (7, "copy", 1), (7, "same", 1), (7, "feedback", 1), (7, "legacy", 1), (7, "parked", 1), (7, "old alert", 1),
            (7, "title", 1), (7, "step", 1), (7, "approval", 1), (7, "part_of", 1), (7, "closed_plan", 1),
            (6, "copy", 1), (6, "same", 1), (6, "design", 1), (6, "later_reports", 1),
        ):
            with self.subTest(version=version, change=change):
                item = the_list.add(MORTY.id, "Old title", owner=RUNNER.id, source="nate",
                                    changes={"item_type": ItemType.PLAN if change in ("approval", "closed_plan") else ItemType.BUG,
                                             "state": ItemState.WORKING if change == "step" else ItemState.NEW},
                                    mockup=list_design.MockupChoice.FIRST if change == "design"
                                    else list_records.NoDesign.ABSENT)
                if change in ("not_before", "keyless"):
                    if change == "not_before":
                        item = replace(item, not_before=START + timedelta(hours=3))
                    else:
                        item = replace(item, item_type=list_records.NoItemType.ABSENT,
                                       keyless_question_kind=list_records.QuestionItemKind.TO_NATE)
                    store = list_records.item_store(MORTY.id)
                    with store.locked():
                        the_list.save_item(store, item)
                if change == "approval":
                    item = the_list.record_plan_approval(MORTY.id, item.id, list_records.PlanApproved("v7", "Add to queue"))
                if change == "closed_plan":
                    queued = list_records.ItemChange(START, list_records.FieldChange("Updated", {"state": ItemState.QUEUED}), "nate")
                    store = list_records.item_store(MORTY.id)
                    with store.locked():
                        the_list.save_item(store, replace(item, state=ItemState.CLOSED, closed=START, closed_by="nate",
                                                          closing_words="Done.", log=(*item.log, queued)))
                if change == "part_of":
                    store = list_records.item_store(MORTY.id)
                    with store.locked():
                        the_list.save_item(store, replace(item, part_of=plan.number))
                if change == "report":
                    # A Bug of nate from New item that waits for a first answer.
                    report = list_records.ListReport(list_records.ReportKind.BUG, f"{MORTY.id}/I1", item.title,
                                                     f"{new_item_dialog.KEY_PREFIX}bug/{MORTY.id}/I1/r1-{'c' * 32}-bug-{MORTY.id}")
                    item = replace(item, report=report, opened=datetime(2026, 12, 26, tzinfo=UTC))
                    store = list_records.item_store(MORTY.id)
                    with store.locked():
                        the_list.save_item(store, item)
                if change == "later_reports":
                    for key in ("runner/C14", "runner/C13"):
                        _ = the_list.file_change_verdict_report(item.id, key, "Check this.", title=item.title)
                    item = list_records.load(MORTY.id, item.id)
                if change == "published change":
                    published = list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C15", "The switch is blue.")
                    item = replace(list_records.with_report(item, published), record_details={published.evidence_key: {}})
                    store = list_records.item_store(MORTY.id)
                    with store.locked():
                        the_list.save_item(store, item)
                if change == "change question":
                    key = "runner/C15"
                    published = list_records.ListReport(list_records.ReportKind.CHANGE, key, "The switch is blue.")
                    asked = list_exchange.Message(key + "/14ea165c", list_exchange.Nate.USER, "Which blue?", START,
                                                  recipient=RUNNER.id, source_slot="14ea165c")
                    item = replace(list_records.with_report(item, published), record_details={key: {}},
                                   conversation=list_exchange.Conversation(list_exchange.ConversationOrigin.FROM_NATE,
                                                                           asked.id, RUNNER.id, (asked,)))
                    store = list_records.item_store(MORTY.id)
                    with store.locked():
                        the_list.save_item(store, item)
                if change == "parked":
                    _ = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                                        "needs_me_sentence": "Which date?"}, source=MORTY.name)
                    choice = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=RUNNER.id,
                        what="Which date?", why="Choose a date.", config=False, requester=MORTY.id, source=MORTY.name,
                        details=list_records.ChoiceDetails(("Today", "Tomorrow"), "We set the date."))
                    _ = the_list.park(MORTY.id, item.id, START + timedelta(days=1), source="nate")
                    item = the_list.give_go(MORTY.id, item.id, choice.ask.ask_id, "a" * 32, source="nate", answer="Today").item
                    self.assertIn(list_records.ItemMark.NEEDS_ME, item.marks)
                if change == "old alert":
                    old = list_records.PageFeedback("b" * 32, "Please check.", state="alerted", alerted_to="Sam",
                                                    origin=list_records.PageNoticeOrigin.STUDIO)
                    item = replace(item, log=(*item.log, list_records.ItemChange(START, old, list_records.PAGE_SOURCE)))
                    store = list_records.item_store(MORTY.id)
                    with store.locked():
                        the_list.save_item(store, item)
                    self.assertFalse(the_list.feedback_requests(list_records.load(MORTY.id, item.id))[old.request].typed_words)
                if change == "tag":
                    _ = the_list.update(MORTY.id, item.id, {"latest_status": "See #gpuhana."}, source="morty")
                if change == "range":
                    _ = the_list.update(MORTY.id, item.id, {"latest_status": "See items 2281-2292."}, source="morty")
                if change == "item number":
                    _ = the_list.update(MORTY.id, item.id, {"latest_status": f"List {plan.number} is done."}, source="morty")
                if change in ("feedback", "legacy"):
                    _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback("a"*32, "Please check."))
                path = folder / f"{item.id}.md"
                entry, = folder.parent.glob(f".*-projection/{item.id}.json.z")
                if version < current_version:
                    data = cast(dict[str, object], json.loads(zlib.decompress(entry.read_bytes())))
                    data["version"] = version
                    if change == "ended question":
                        old = question_record.Question("Q1", START.isoformat(), "Old question?")
                        cast(dict[str, str], data["studio_fields"])["questions"] = json.dumps([question_record.stored(old)])
                        cast(dict[str, str], data["studio_fields"])["nate_waits_for_team"] = "true"
                    if change == "report":
                        del cast(dict[str, str], data["studio_fields"])["waiting_question_ids"]
                    if change == "change question":
                        del cast(dict[str, str], data["studio_fields"])["waiting_change_question_ids"]
                    if version < 14:
                        _ = cast(dict[str, str], data["studio_fields"]).pop("record_details", None)
                    if version < 13 and change == "feedback":
                        del cast(dict[str, str], data["studio_fields"])["tell_waits"]
                    if version < 11 and change in ("feedback", "legacy"):
                        lines = path.read_text().splitlines()
                        last = cast(dict[str, object], json.loads(lines[-1].removeprefix("- ")))
                        feedback = cast(dict[str, object], last["feedback"])
                        if change == "legacy":
                            del last["feedback"]
                            last["note"] = "Feedback to Sam: " + json.dumps(feedback)
                        else:
                            del feedback["alerted_to"]
                        lines[-1] = "- " + json.dumps(last)
                        _ = path.write_text("\n".join(lines) + "\n")
                        cast(dict[str, object], data["studio_facts"])["revision"] = hashlib.sha256(path.read_bytes()).hexdigest()
                    if version < 10:
                        del cast(dict[str, object], data["studio_facts"])["answer_deliveries"]
                    if version == 8:
                        work = cast(dict[str, object], data["work"])
                        del work["not_before"], work["is_question"]
                    elif version < 8:
                        del data["work"]
                    if version == 6:
                        fields = cast(dict[str, str], data["studio_fields"])
                        _ = fields.pop("design", None)
                        _ = fields.pop("later_reports", None)
                    _ = entry.write_bytes(zlib.compress(json.dumps(data).encode()))
                if change == "copy":
                    atomic_file.write_bytes_atomic(path, path.read_bytes())
                if change == "title":
                    _ = path.write_text(path.read_text().replace("Old title", "New title"))
                expected = "New title" if change == "title" else item.title
                # The page can show an older row only if its questions still apply.
                early = version < 14 or change in ("title", "ended question")
                with patch.object(the_list, "read_item", wraps=list_records.read_item) as decode:
                    for scan in (the_list.list_projections(), the_list.list_projections()):
                        row, = (row for row in scan.rows if row.number == item.number)
                        if change == "ended question":
                            self.assertFalse(row.studio.display.questions)
                        self.assertEqual(row.summary.title, expected)
                        self.assertEqual(row.studio.display.design, item.design)
                        self.assertEqual(row.summary.design, item.design)
                        self.assertEqual(row.summary.not_before, item.not_before)
                        self.assertEqual(list_records.is_question_type(row.summary), change == "keyless")
                        self.assertEqual(shown_step(row.summary), WorkStep.WRITING if change == "step" else NoStep.ABSENT)
                        self.assertEqual(row.summary.plan_approved, change in ("approval", "closed_plan"))
                        self.assertEqual(row.summary.part_of, plan.number if change == "part_of" else list_records.NoPlan.ABSENT)
                        if change == "later_reports":
                            later, = row.studio.display.later_reports
                            self.assertEqual(later.evidence_key, "runner/C13")
                        self.assertEqual(list_records.held_change_keys(row.studio.display), list_records.held_change_keys(item))
                        self.assertEqual(scan.unindexed, early and bool(decodes))
                    self.assertEqual(decode.call_count, decodes if early else 0)
                    self.assertFalse(the_list.refresh_list_projections().unindexed)
                    self.assertEqual(decode.call_count, decodes)
                repaired = cast(dict[str, object], json.loads(zlib.decompress(entry.read_bytes())))
                self.assertEqual(repaired["version"], current_version)
                self.assertEqual(repaired["stamp"], list(record_store.file_stamp(path)))
                self.assertEqual(cast(dict[str, str], repaired["fields"])["title"], expected)
                if change == "report":
                    self.assertEqual(cast(dict[str, str], repaired["studio_fields"])["waiting_question_ids"], '["I1"]')
                if change == "change question":
                    self.assertEqual(cast(dict[str, str], repaired["studio_fields"])["waiting_change_question_ids"], '["14ea165c"]')
                if change == "feedback":
                    self.assertEqual(cast(dict[str, str], repaired["studio_fields"])["tell_waits"], "true")
                if change == "later_reports":
                    self.assertIn("runner/C13", cast(dict[str, str], repaired["studio_fields"])["later_reports"])
                stamp = record_store.file_stamp(entry)
                _ = the_list.refresh_list_projections()
                self.assertEqual(record_store.file_stamp(entry), stamp)

    def test_command_uses_copied_projections_without_a_full_read(self) -> None:
        items = (self.add("First"), self.add("Second"))
        for item in items:
            path = list_records.folder(MORTY.id) / f"{item.id}.md"
            atomic_file.write_bytes_atomic(path, path.read_bytes())
        with patch.object(the_list, "read_item", wraps=list_records.read_item) as decode:
            titles = the_list.display_projected_list_records(
                lambda row: row.summary.title, lambda keeper, item, row: self.fail(f"Full read of {keeper}/{item.id} with {row}"))
            self.assertCountEqual(titles, [item.title for item in items])
            decode.assert_not_called()

    def test_save_between_repairs_and_resume_after_a_stop(self) -> None:
        folder = list_records.folder(MORTY.id)
        first, second, third = self.add("First"), self.add("Second"), self.add("Third")
        entries: list[Path] = []
        for item in (first, second, third):
            path = folder / f"{item.id}.md"
            atomic_file.write_bytes_atomic(path, path.read_bytes())
            entry, = folder.parent.glob(f".*-projection/{item.id}.json.z")
            entries.append(entry)
        before = [record_store.file_stamp(entry) for entry in entries]
        with ThreadPoolExecutor(max_workers=1) as pool:
            def stop_after_save() -> bool:
                if record_store.file_stamp(entries[0]) == before[0]:
                    return False
                if record_store.file_stamp(entries[1]) == before[1]:
                    save = pool.submit(the_list.update, MORTY.id, second.id, {"title": "Saved"}, source="nate")
                    self.assertEqual(save.result(timeout=10).title, "Saved")
                return True

            self.assertTrue(the_list.refresh_list_projections(stopping=stop_after_save).unindexed)
        stopped = [record_store.file_stamp(entry) for entry in entries]
        self.assertNotEqual(stopped[0], before[0])
        self.assertNotEqual(stopped[1], before[1])
        self.assertEqual(stopped[2], before[2])
        for entry, title in zip(entries, ("First", "Saved", "Third"), strict=True):
            self.assertEqual(json.loads(zlib.decompress(entry.read_bytes()))["fields"]["title"], title)
        scan = the_list.refresh_list_projections()
        self.assertFalse(scan.unindexed)
        self.assertCountEqual([row.summary.title for row in scan.rows], ["First", "Saved", "Third"])
        resumed = [record_store.file_stamp(entry) for entry in entries]
        self.assertEqual(resumed[:2], stopped[:2])
        self.assertNotEqual(resumed[2], stopped[2])

    def test_projection_repair_decodes_only_the_new_projection(self) -> None:
        item = self.add("Old title")
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        _ = path.write_text(path.read_text().replace("Old title", "New title"))
        with patch.object(the_list, "_studio_display_item",
                          wraps=the_list._studio_display_item) as decode:  # pyright: ignore[reportPrivateUsage]
            scan = the_list.refresh_list_projections()
        self.assertFalse(scan.unindexed)
        row, = scan.rows
        self.assertEqual(row.summary.title, "New title")
        decode.assert_called_once()

        def render(_query: str) -> bytes:
            scan = the_list.list_projections(source_stamps=studio_cache.source_stamps())
            return ",".join(row.summary.title for row in scan.rows).encode()

        inputs = studio_cache.StudioInputs(staff.snapshot(), user_zone(), "", settings_page.SystemTheme())
        cache = studio_cache.StudioPageCache(render, lambda: inputs)
        original = path.read_bytes()
        path.unlink()
        _ = path.write_bytes(original)
        restored = cache.read("")
        with self.subTest(change="same bytes restored before validation"):
            self.assertEqual(restored.body, b"New title")
            self.assertTrue(cache.current(restored))
            self.assertIs(cache.read(""), restored)
        with self.subTest(change="new title"):
            _ = path.write_bytes(original.replace(b"New title", b"Next title"))
            self.assertFalse(cache.current(restored))
            pending = cache.read("")
            _ = the_list.refresh_list_projections()
            self.assertFalse(cache.current(pending))
            self.assertEqual(cache.read("").body, b"Next title")
        with self.subTest(change="validator rejects the revision"):
            _ = path.write_bytes(b"invalid")
            pending = cache.read("")
            with redirect_stderr(io.StringIO()):
                _ = the_list.refresh_list_projections()
            self.assertFalse(cache.current(pending))
            self.assertEqual(cache.read("").body, b"")

    def saved_example_rows(self) -> dict[str, dict[str, object]]:
        """Save the rows of the example records, and read them without the file stamps."""
        folder = list_records.folder(MORTY.id)
        folder.mkdir(parents=True, exist_ok=True)
        records = sorted(LIST_ROW_EXAMPLES.glob("*.md"))
        for record in records:
            _ = shutil.copyfile(record, folder / record.name)
        self.assertFalse(the_list.refresh_list_projections().unindexed)
        rows: dict[str, dict[str, object]] = {}
        for record in records:
            entry = the_list._projection_path(folder, record.stem)  # pyright: ignore[reportPrivateUsage]
            row = cast(dict[str, object], json.loads(zlib.decompress(entry.read_bytes())))
            del row["stamp"], row["allowance_stamp"]
            rows[record.stem] = row
        return rows

    def test_a_changed_row_needs_a_new_row_version(self) -> None:
        """List 5838: the saved rows kept an old unread mark because the row rule changed without a new version."""
        example = LIST_ROW_EXAMPLES / "rows.json"
        rows = json.dumps(self.saved_example_rows(), ensure_ascii=False, indent=1) + "\n"
        self.maxDiff = None
        order = ("Add 1 to _LIST_PROJECTION_VERSION in the_list.py, so that each saved row is made again. "
                 "If a link, a tag, a source, a change key, the Plan number or the state changed, "
                 "also add 1 to the first number of _LINK_ROWS_VERSION. "
                 "If a page must not show the old row, also set _SHOWN_PROJECTION_VERSION to the new version.")
        self.assertEqual(rows, example.read_text(),
                         f"\nThe saved List rows changed. {order} Then put this text in {example}:\n{rows}")

    def test_a_row_from_an_older_version_is_made_again(self) -> None:
        rows = self.saved_example_rows()
        folder = list_records.folder(MORTY.id)
        entry = the_list._projection_path(folder, "L103")  # pyright: ignore[reportPrivateUsage]
        saved = cast(dict[str, dict[str, object]], json.loads(zlib.decompress(entry.read_bytes())))
        self.assertEqual(saved["fields"]["unread_since"], "")
        version = the_list._LIST_PROJECTION_VERSION  # pyright: ignore[reportPrivateUsage]
        old = {**saved, "version": version - 1,
               "fields": {**saved["fields"], "unread_since": START.isoformat()}}
        _ = entry.write_bytes(zlib.compress(json.dumps(old).encode()))
        the_list._decoded_projections.clear()  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(the_list.list_projections().unindexed)
        scan = the_list.refresh_list_projections()
        self.assertFalse(scan.unindexed)
        self.assertEqual({row.number: row.summary.unread_since for row in scan.rows}[103],
                         list_records.NoTimestamp.UNSET)
        self.assertEqual(self.saved_example_rows(), rows)

    def test_a_page_shows_a_row_that_waits_for_the_new_version(self) -> None:
        rows = self.saved_example_rows()
        folder = list_records.folder(MORTY.id)
        entry = the_list._projection_path(folder, "L103")  # pyright: ignore[reportPrivateUsage]
        saved = cast(dict[str, object], json.loads(zlib.decompress(entry.read_bytes())))
        version = the_list._LIST_PROJECTION_VERSION - 1  # pyright: ignore[reportPrivateUsage]
        _ = self.enterContext(patch.object(the_list, "_SHOWN_PROJECTION_VERSION", version))
        old = zlib.compress(json.dumps({**saved, "version": version}).encode())
        _ = entry.write_bytes(old)
        the_list._decoded_projections.clear()  # pyright: ignore[reportPrivateUsage]
        # The first read takes the row from the disk, and the second read takes the kept row.
        for _ in range(2):
            scan = the_list.list_projections()
            self.assertFalse(scan.unindexed)
            self.assertIn(103, {row.number for row in scan.rows})
        self.assertEqual(entry.read_bytes(), old)
        self.assertFalse(the_list.refresh_list_projections().unindexed)
        repaired = cast(dict[str, object], json.loads(zlib.decompress(entry.read_bytes())))
        self.assertEqual(repaired["version"], version + 1)
        self.assertEqual(self.saved_example_rows(), rows)

    def test_the_list_reports_each_missing_cache_limit(self) -> None:
        item = self.add()
        with patch.dict(os.environ, {"CONF_DIR": str(self.list_config.parent)}):
            _ = self.list_config.write_text("# whole: 1..\ndetail_cache_bytes=16777216\n")
            with self.assertRaisesRegex(conf.Unusable, r"the_list\.conf: projection_cache_rows='<missing>'"):
                _ = the_list.list_projections()
            _ = self.list_config.write_text("# whole: 1..\nprojection_cache_rows=8192\n")
            with self.assertRaisesRegex(conf.Unusable, r"the_list\.conf: detail_cache_bytes='<missing>'"):
                _ = list_records.load(MORTY.id, item.id)

    def test_unanswered_question_orders_the_agent_on_the_page_then_the_producer(self) -> None:
        """The agent on the page gets an urgent order first. The producer wait starts at that order."""
        item = self.add("Answer nate")
        asked = question_record.Question("Q1", START.isoformat(), "Why did the run stop?")
        store = list_records.item_store(MORTY.id)
        the_list.save_item(store, replace(item, producer=BOB.id, questions=(asked,)))
        members = staff.snapshot()
        owner_wait, producer_wait = 10, 15
        _ = self.enterContext(patch.object(the_list, "question_wait_minutes", return_value=(owner_wait, producer_wait)))
        sent: list[tuple[staff.StaffId, bool]] = []

        def record(recipient: staff.StaffRow, text: str, *, urgent: bool = False, once_key: str = "",
                   accept_deferred: bool = False) -> None:
            del accept_deferred
            self.assertTrue(text.startswith(f"URGENT: nate asked a question on List item {item.number} at "))
            self.assertEqual(text.count(asked.question_id), 1)
            self.assertIn(f"answer {item.id} --keeper {MORTY.id} --question Q1", text)
            self.assertTrue(once_key)
            sent.append((recipient.id, urgent))

        # The question has no saved recipient, so the page names the List producer.
        # The first run comes after both waits, as for an old question: only the first agent gets an order.
        first = owner_wait + producer_wait + 30
        one, both = [(MORTY.id, True)], [(MORTY.id, True), (BOB.id, True)]
        with patch.object(the_list, "_send_assignment_notice", side_effect=record):
            for minutes, expected in ((owner_wait - 1, []), (first, one), (first + producer_wait - 1, one),
                                      (first + producer_wait, both), (first + 3 * producer_wait, both)):
                with patch.object(the_list, "now", return_value=START + timedelta(minutes=minutes)):
                    the_list.remind_unanswered_questions(store, members)
                self.assertEqual(sent, expected, minutes)
                # The Late mark shows only after the producer order.
                late = the_list.question_late(list_records.load(MORTY.id, item.id), MORTY.id)
                self.assertEqual(late, expected == both, minutes)
            current = list_records.load(MORTY.id, item.id)
            answered = replace(asked, answer=question_record.Answer("It ran out of disk.", START.isoformat()))
            the_list.save_item(store, replace(current, questions=(answered,)))
            sent.clear()
            with patch.object(the_list, "now", return_value=START + timedelta(hours=2)):
                the_list.remind_unanswered_questions(store, members)
            self.assertEqual(sent, [])

    def test_a_reminder_checks_the_item_again_after_the_first_send(self) -> None:
        item = self.add("Review the filter")
        store = list_records.item_store(MORTY.id)
        questions = (question_record.Question("Q1", START.isoformat(), "Which filter?"),
                     question_record.Question("Q2", START.isoformat(), "Which width?"))
        the_list.save_item(store, replace(item, questions=questions))
        moment = START + timedelta(days=1)
        due = the_list.due_question_reminders(store, moment)
        self.assertEqual([question.question_id for _, question, _ in due], ["Q1", "Q2"])

        def park(*_args: object, **_kwargs: object) -> None:
            _ = the_list.park(MORTY.id, item.id, moment + timedelta(days=1), source="nate")

        with (patch.object(the_list, "now", return_value=moment),
              patch.object(the_list, "_send_assignment_notice", side_effect=park) as send):
            the_list.remind_unanswered_questions(store, staff.snapshot())
        send.assert_called_once()

    def test_each_agent_with_a_part_in_a_change_can_answer_it(self) -> None:
        self.assertEqual(staff.snapshot().by_id(OTHER.id), OTHER)
        slot = "14ea165c"
        asked = list_exchange.Message(f"runner/C11/{slot}", list_exchange.Nate.USER, "Which layout?", START,
                                      recipient=OTHER.id, source_slot=slot)
        answer = list_exchange.Message(f"{asked.id}/reply", OTHER.id, "The wide one.", START, asked.id,
                                       action=list_exchange.ConversationAction.REPLY)
        answered = list_exchange.Conversation(list_exchange.ConversationOrigin.FROM_NATE, asked.id,
                                              list_exchange.ConversationTurn.NATE, (asked, answer))
        base = replace(self.add("Check the change"), producer=BOB.id)
        cells = {"Producer": OWNER.id, "Production": RUNNER.id, "Item": base.id}
        for role, item, checkers, row, caller in (
                ("assignee", replace(base, owner=OTHER.id), (), cells, OTHER),
                ("item producer", replace(base, producer=OTHER.id), (), cells, OTHER),
                ("saved recipient of an answered question", replace(base, conversation=answered), (), cells, OTHER),
                ("checker", base, (OTHER.id,), cells, OTHER),
                ("unit", base, (), {**cells, "Producer": OTHER.id}, OTHER),
                ("showrunner", base, (), {**cells, "Production": OTHER.id}, OTHER),
                ("List producer", base, (), {**cells, "Producer": ""}, MORTY),
                ("mapped producer of a change with no item", base, (), {**cells, "Item": ""}, OTHER),
                ("none", base, (), cells, OTHER)):
            with (self.subTest(role=role), patch.object(list_records, "load", return_value=item),
                  patch.object(producer_map, "producer_for", return_value=producer_map.MappedProducer(OTHER, RUNNER))):
                if role == "none":
                    with self.assertRaisesRegex(list_records.NotAnAnswerer, "can answer this change"):
                        the_list.require_change_answerer(row, checkers, caller, staff.snapshot())
                else:
                    the_list.require_change_answerer(row, checkers, caller, staff.snapshot())

    def test_each_agent_that_gets_an_order_can_answer_with_its_command(self) -> None:
        store, members = list_records.item_store(MORTY.id), staff.snapshot()
        # The first order goes to the recipient that the page names. RUNNER owns the item, so RUNNER can also answer.
        for recipient, producer, agents in ((OTHER, BOB, (OTHER, BOB)), (MORTY, BOB, (MORTY, BOB)),
                                            (MORTY, MORTY, (MORTY, RUNNER))):
            for answerer in dict.fromkeys((*agents, RUNNER)):
                with self.subTest(recipient=recipient.name, producer=producer.name, answerer=answerer.name):
                    item = self.add("Answer nate")
                    asked = question_record.Question("Q1", START.isoformat(), "Why did the run stop?", recipient=recipient.id)
                    the_list.save_item(store, replace(item, producer=producer.id, questions=(asked,)))
                    texts: dict[staff.StaffId, str] = {}

                    def record(target: staff.StaffRow, text: str, *, urgent: bool, once_key: str,
                               texts: dict[staff.StaffId, str] = texts) -> None:
                        self.assertTrue(urgent and once_key)
                        texts[target.id] = text

                    with patch.object(the_list, "_send_assignment_notice", side_effect=record):
                        for minutes in (10, 20):
                            with patch.object(the_list, "now", return_value=START + timedelta(minutes=minutes)):
                                the_list.remind_unanswered_questions(store, members)
                    self.assertEqual(list(texts), [agent.id for agent in agents])
                    command = texts.get(answerer.id, texts[recipient.id]).splitlines()[1].replace("<your answer>", "It ran out of disk.")
                    _, _, *args = shlex.split(command)
                    with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": answerer.current_session}):
                        self.assertEqual(self.command(*args), (0, f"answered {item.id}\n", ""))
                    question, = list_records.load(MORTY.id, item.id).questions
                    assert question.answer is not None
                    self.assertEqual(question.answer.text, "It ran out of disk.")

    def test_late_working_reason(self) -> None:
        item = replace(self.add(), state=list_records.ItemState.WORKING)
        self.assertEqual(the_list.late_reason(replace(item, eta=START - timedelta(seconds=1)), START),
                         "Late: the ETA passed")
        self.assertEqual(the_list.late_reason(replace(item, eta=list_records.EtaStatus.NO_ETA_YET), START),
                         "Late: no ETA")
        for eta in (START, START + timedelta(hours=1), START.date()):
            self.assertEqual(the_list.late_reason(replace(item, eta=eta), START), "")
        self.assertEqual(the_list.late_reason(replace(item, state=list_records.ItemState.NEW), START), "")

    def test_daily_late_working_notice(self) -> None:
        store = list_records.item_store(MORTY.id)
        members = staff.snapshot()
        item = replace(self.add("First"), state=list_records.ItemState.WORKING, producer=MORTY.id,
                       eta=list_records.EtaStatus.NO_ETA_YET)
        rows = [item, replace(item, number=2, title="Second", eta=START),
                replace(item, number=3, title="Third", producer=BOB.id)]

        def record_late(recipient: staff.StaffRow, text: str, *, once_key: str, accept_deferred: bool) -> None:
            self.assertTrue(accept_deferred)
            self.assertEqual(once_key, f"list-late:2026-11-16:{recipient.id}")
            self.assertTrue(text.startswith("Late Working items for 2026-11-16"))
            self.notices.append((recipient.id, text))

        with (patch.object(the_list, "display_projected_list_records", return_value=rows),
              patch.object(the_list, "_send_assignment_notice", side_effect=record_late)):
            the_list.remind_late_producers(store, members, START)
            self.assertEqual(self.notices, [])
            due = START + timedelta(hours=10, minutes=59)
            the_list.remind_late_producers(store, members, due)
            the_list.remind_late_producers(store, members, due)
            self.assertEqual([recipient for recipient, _ in self.notices], [MORTY.id, BOB.id])
            self.assertIn("L1 First — Late: no ETA", self.notices[0][1])
            self.assertIn("L2 Second — Late: the ETA passed", self.notices[0][1])
            self.assertNotIn("Third", self.notices[0][1])
            self.assertIn("L3 Third", self.notices[1][1])
            rows.clear()
            rows.append(replace(item, eta=due + timedelta(days=2)))
            the_list.remind_late_producers(store, members, due + timedelta(days=1))
            self.assertEqual(len(self.notices), 2)

    def test_question_reminder_reads_a_time_with_no_offset_as_utc_and_skips_a_parked_item(self) -> None:
        """List 2495: a time with no offset never stops the run, and a Parked item gets no order."""
        item = self.add("Answer nate")
        naive = question_record.Question("Q1", START.replace(tzinfo=None).isoformat(), "Why did the run stop?")
        store = list_records.item_store(MORTY.id)
        the_list._save(store, replace(item, questions=(naive,)))  # pyright: ignore[reportPrivateUsage]
        owner_wait = 10
        _ = self.enterContext(patch.object(the_list, "question_wait_minutes", return_value=(owner_wait, 10)))
        moment = START + timedelta(minutes=owner_wait)
        due = the_list.due_question_reminders(store, moment)
        self.assertEqual([(question, reminder) for _, question, reminder in due],
                         [(naive, the_list.QuestionReminder.FIRST)])
        self.assertEqual(the_list.due_question_reminders(store, moment - timedelta(minutes=1)), [])
        current = list_records.load(MORTY.id, item.id)
        the_list._save(store, replace(current, parked_until=moment + timedelta(days=1)))  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(the_list.due_question_reminders(store, moment), [])

    def change_question(self, *, verdict: str = "", kind: str = "", item_cell: str | None = None) -> list_records.ListItem:
        """List 2495: write one open change of OWNER with a question of nate and no answer."""
        item = self.add("Check the change")
        the_list.save_item(list_records.item_store(MORTY.id), replace(item, producer=BOB.id))
        lists, reviews = self.root / "change-review", self.root / "reviews"
        lists.mkdir()
        reviews.mkdir()
        self.enterContext(patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(lists)}))
        path = lists / "change-review - runner.md"
        _ = path.write_text("## To review\n\n| # | Change | Verdict | Producer | Production | Item |\n"
                            + "| --- | --- | --- | --- | --- | --- |\n"
                            + f"| C11 | A change | {verdict} | {OWNER.id} | {RUNNER.id} | {item.id if item_cell is None else item_cell} |\n")
        question = {"question_id": "14ea165c", "text": "What no longer applies?", "delivery": None}
        _ = change_routing.delivery_path(reviews, path, "C11").write_text(json.dumps(
            {"handed_at": START.isoformat(), "question": question | ({"kind": kind} if kind else {})}))
        return item

    def test_unanswered_question_on_a_change_orders_the_producer_then_the_unit(self) -> None:
        item = self.change_question()
        store = list_records.item_store(MORTY.id)
        members = staff.snapshot()
        owner_wait, producer_wait = the_list.question_wait_minutes()
        sent: list[staff.StaffId] = []

        def record(recipient: staff.StaffRow, text: str, *, urgent: bool, once_key: str) -> None:
            self.assertTrue(urgent and once_key)
            self.assertTrue(text.startswith(f"URGENT: nate asked a question on change runner/C11 (List item {item.number}) at "))
            self.assertIn("change_page.py answer-question --item runner/C11 --question 14ea165c", text)
            self.assertTrue(text.endswith("nate's question: What no longer applies?"))
            sent.append(recipient.id)

        with patch.object(the_list, "_send_assignment_notice", side_effect=record):
            for minutes, expected in ((owner_wait - 1, []), (owner_wait, [BOB.id]),
                                      (owner_wait + producer_wait - 1, [BOB.id]),
                                      (owner_wait + producer_wait, [BOB.id, OWNER.id]),
                                      (owner_wait + 3 * producer_wait, [BOB.id, OWNER.id])):
                with patch.object(the_list, "now", return_value=START + timedelta(minutes=minutes)):
                    the_list.remind_unanswered_questions(store, members)
                self.assertEqual(sent, expected, minutes)
            # List 1103: the move puts the same question id on the item. The receipts stop a second order.
            current = list_records.load(MORTY.id, item.id)
            moved = question_record.Question("14ea165c", START.isoformat(), "What no longer applies?")
            the_list.save_item(store, replace(current, questions=(moved,)))
            list_settings.write_routes(store.folder(), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
            with patch.object(the_list, "now", return_value=START + timedelta(days=1)):
                the_list.remind_unanswered_questions(store, members)
            self.assertEqual(sent, [BOB.id, OWNER.id])

    def test_question_on_a_change_of_a_gone_unit_goes_to_its_showrunner(self) -> None:
        _ = self.change_question()
        store = list_records.item_store(MORTY.id)
        members = staff.snapshot()
        exited = replace(OWNER, exited=staff.Exited("2026-11-16T12:00:00-05:00", str(MORTY.id), "The work ended."))
        retired = replace(OWNER, worktree=staff.RemovedWorktree(local_machine(), self.root))
        others = tuple(row for row in members.rows if row.id != OWNER.id)
        moment = START + timedelta(hours=1)
        for name, rows, unit in (("active", members.rows, OWNER.id), ("exited", (*others, exited), RUNNER.id),
                                 ("retired", (*others, retired), RUNNER.id), ("removed", others, RUNNER.id)):
            with self.subTest(name=name):
                orders = the_list.due_change_question_orders(store, replace(members, rows=rows), moment)
                self.assertEqual([(order.first, order.second) for order in orders], [(BOB.id, unit)])

    def test_question_on_a_change_with_no_readable_item_gets_both_orders(self) -> None:
        store = list_records.item_store(MORTY.id)
        members = staff.snapshot()
        mapped = producer_map.MappedProducer(BOB, RUNNER)
        for cell, subject, found, producer in (("", "runner-C11", mapped, BOB.id),
                                               ("", "runner-C11", producer_map.NO_ROW, MORTY.id),
                                               ("L999", "L999", mapped, BOB.id)):
            with self.subTest(cell=cell, producer=producer), tempfile.TemporaryDirectory() as folder:
                errors = io.StringIO()
                with patch.object(self, "root", Path(folder)):
                    _ = self.change_question(item_cell=cell)
                    reviews = self.root / "reviews"
                sent: list[tuple[staff.StaffId, str, str]] = []

                def record(recipient: staff.StaffRow, text: str, *, urgent: bool, once_key: str,
                           sent: list[tuple[staff.StaffId, str, str]] = sent) -> None:
                    self.assertTrue(urgent)
                    self.assertTrue(text.startswith("URGENT: nate asked a question on change runner/C11 at "))
                    sent.append((recipient.id, once_key, text))

                receipts = Path(folder) / "receipts"
                with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(reviews)}), redirect_stderr(errors),
                      patch.object(the_list, "_question_receipts", return_value=receipts),
                      patch.object(producer_map, "producer_for", return_value=found),
                      patch.object(the_list, "_send_assignment_notice", side_effect=record)):
                    for minutes in (10, 20, 60):
                        with patch.object(the_list, "now", return_value=START + timedelta(minutes=minutes)):
                            the_list.remind_unanswered_questions(store, members)
                self.assertEqual([target for target, _, _ in sent], [producer, OWNER.id])
                self.assertEqual(sorted(path.name for path in receipts.iterdir()),
                                 [f"{subject}-14ea165c-owner", f"{subject}-14ea165c-producer"])
                self.assertEqual("L999" in errors.getvalue(), cell == "L999")

    def test_a_failed_change_read_does_not_stop_the_order_of_a_list_item(self) -> None:
        item = self.add("Answer nate")
        store = list_records.item_store(MORTY.id)
        asked = question_record.Question("Q1", START.isoformat(), "Why did the run stop?")
        lists = self.root / "change-review"
        lists.mkdir()
        self.enterContext(patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(lists)}))
        moment = START + timedelta(minutes=10)
        sent: list[staff.StaffId] = []

        def record(recipient: staff.StaffRow, _text: str, *, urgent: bool, once_key: str) -> None:
            self.assertTrue(urgent and once_key)
            sent.append(recipient.id)

        for number, name in enumerate(("damaged routes", "no time left"), 1):
            with self.subTest(name=name):
                sent.clear()
                the_list.save_item(store, replace(list_records.load(MORTY.id, item.id),
                                                  questions=(replace(asked, question_id=f"Q{number}"),)))
                errors = io.StringIO()
                fault = (patch.object(the_list, "due_change_question_orders", side_effect=TimeoutError("no time left"))
                         if name == "no time left" else nullcontext())
                _ = (store.folder() / list_settings.ROUTES_FILE).write_text("{damaged")
                with (fault, redirect_stderr(errors), patch.object(the_list, "now", return_value=moment),
                      patch.object(the_list, "_send_assignment_notice", side_effect=record)):
                    the_list.remind_unanswered_questions(store, staff.snapshot())
                self.assertEqual(sent, [MORTY.id])
                self.assertIn("the_list: changes: question reminder: ", errors.getvalue())

    def test_question_on_a_change_with_no_readable_time_sends_both_orders_once(self) -> None:
        _ = self.change_question()
        store = list_records.item_store(MORTY.id)
        delivery = next((self.root / "reviews").iterdir())
        saved = cast(dict[str, object], json.loads(delivery.read_text()))
        for name, value in (("absent", None), ("bad", "yesterday")):
            with self.subTest(name=name):
                fields = {key: field for key, field in saved.items() if key != "handed_at"}
                _ = delivery.write_text(json.dumps(fields if value is None else fields | {"handed_at": value}))
                sent: list[tuple[staff.StaffId, int]] = []
                minutes = 0

                def record(recipient: staff.StaffRow, text: str, *, urgent: bool, once_key: str,
                           sent: list[tuple[staff.StaffId, int]] = sent) -> None:
                    self.assertTrue(urgent and once_key)
                    self.assertRegex(text, r"^URGENT: nate asked a question on change runner/C11 \(List item \d+\), and it ")
                    sent.append((recipient.id, minutes))

                with (patch.object(the_list, "_question_receipts", return_value=self.root / name),
                      patch.object(the_list, "_send_assignment_notice", side_effect=record)):
                    for minutes in (0, 9, 10, 20, 60):
                        # A later save of the delivery file changes no order.
                        os.utime(delivery)
                        with patch.object(the_list, "now", return_value=START + timedelta(minutes=minutes)):
                            the_list.remind_unanswered_questions(store, staff.snapshot())
                self.assertEqual(sent, [(BOB.id, 0), (OWNER.id, 10)])

    def test_question_on_a_change_with_one_agent_sends_one_order_and_shows_late(self) -> None:
        item = self.change_question()
        asked = question_record.Question("14ea165c", START.isoformat(), "What no longer applies?")
        store = list_records.item_store(MORTY.id)
        members = staff.snapshot()
        keepers = tuple(row for row in members.rows if row.id not in (OWNER.id, RUNNER.id, BOB.id))
        exited = replace(BOB, exited=staff.Exited("2026-11-16T12:00:00-05:00", str(MORTY.id), "The work ended."))
        for name, rows, saved, producer in (("producer at work", (*keepers, BOB), BOB.id, BOB.id),
                                            ("producer not in the staff", keepers, BOB.id, MORTY.id),
                                            ("producer exited", (*keepers, exited), BOB.id, MORTY.id),
                                            ("producer is the unit", members.rows, OWNER.id, OWNER.id)):
            with self.subTest(name=name):
                current = replace(list_records.load(MORTY.id, item.id), producer=saved)
                the_list._save(store, current)  # pyright: ignore[reportPrivateUsage]
                sent: list[tuple[staff.StaffId, int]] = []
                minutes = 0

                def record(recipient: staff.StaffRow, text: str, *, urgent: bool, once_key: str,
                           sent: list[tuple[staff.StaffId, int]] = sent) -> None:
                    self.assertTrue(urgent and once_key.endswith(f"-owner:{recipient.id}:{recipient.id}"), once_key)
                    self.assertIn(", and it has no answer. ", text)
                    sent.append((recipient.id, minutes))

                with (patch.object(the_list, "_question_receipts", return_value=self.root / name),
                      patch.object(the_list, "_send_assignment_notice", side_effect=record)):
                    for minutes in (9, 10, 12, 20, 60):
                        with patch.object(the_list, "now", return_value=START + timedelta(minutes=minutes)):
                            the_list.remind_unanswered_questions(store, replace(members, rows=rows))
                        # After the move, the item holds the question. It shows Late after the second wait.
                        late = the_list.question_late(replace(current, questions=(asked,)), MORTY.id)
                        self.assertEqual(late, minutes >= 20, minutes)
                    self.assertEqual(the_list.due_change_question_orders(store, members, START + timedelta(days=1)), [])
                self.assertEqual(sent, [(producer, 10)])

    def test_question_on_a_change_with_a_verdict_gets_no_order(self) -> None:
        _ = self.change_question(verdict=change_review.WITHDRAWN)
        self.assertEqual(the_list.due_change_question_orders(
            list_records.item_store(MORTY.id), staff.snapshot(), START + timedelta(days=1)), [])

    def test_feedback_on_a_change_gets_no_order(self) -> None:
        _ = self.change_question(kind="feedback")
        self.assertEqual(the_list.due_change_question_orders(
            list_records.item_store(MORTY.id), staff.snapshot(), START + timedelta(days=1)), [])

    def test_question_on_a_change_with_a_parked_item_gets_no_order(self) -> None:
        item = self.change_question()
        store = list_records.item_store(MORTY.id)
        current = list_records.load(MORTY.id, item.id)
        the_list._save(store, replace(current, parked_until=START + timedelta(days=2)))  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(the_list.due_change_question_orders(store, staff.snapshot(), START + timedelta(days=1)), [])

    def old_record(self, title: str = "Deliver the page", *,
                   changes: the_list.ItemChanges | None = None) -> list_records.ListItem:
        """Item 753: only a record from before the type field has no type, in its fields or in its log."""
        item = self.add(title, changes=changes)
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        stored = re.sub(r"^item_type: .*\n", "", path.read_text(), count=1, flags=re.MULTILINE)

        def untyped(line: str) -> str:
            if not line.startswith("- {"):
                return line
            entry = cast(dict[str, object], json.loads(line[2:]))
            fields = entry.get("fields")
            if isinstance(fields, dict):
                _ = cast(dict[str, object], fields).pop("item_type", None)
            return "- " + json.dumps(entry, ensure_ascii=False)

        _ = path.write_text("".join(untyped(line.removesuffix("\n")) + line[len(line.removesuffix("\n")):]
                                    for line in stored.splitlines(keepends=True)))
        return list_records.load(MORTY.id, item.id)

    def test_reached_main_reads_the_state_and_the_states_before_a_close(self) -> None:
        cases = ((list_records.ItemState.WORKING, list_records.NO_ITEM_MARKS, False),
                 (list_records.ItemState.WORKING, frozenset({list_records.ItemMark.BLOCKED}), False),
                 (list_records.ItemState.DELIVERED, list_records.NO_ITEM_MARKS, True))
        for state, marks, expected in cases:
            with self.subTest(state=state, marks=marks):
                item = self.add(changes={"state": state, "marks": marks})
                self.assertIs(the_list.reached_main(item), expected)
                closed = the_list.close(MORTY.id, item.id, "The check passed.", source="morty")
                self.assertIs(the_list.reached_main(closed), expected)

    def test_an_item_after_two_items_starts_when_both_are_done(self) -> None:
        first = self.add("First item", changes={"state": list_records.ItemState.WORKING})
        second = self.add("Second item", changes={"state": list_records.ItemState.WORKING})
        after = list_records.ItemDependency
        both = self.add("Waits for both", changes={
            "marks": frozenset({list_records.ItemMark.BLOCKED}),
            "blocked_by": (after(first.number, list_records.AFTER_CONDITION), after(second.number, list_records.AFTER_CONDITION))})
        one = self.add("Waits for the first", changes={
            "marks": frozenset({list_records.ItemMark.BLOCKED}), "blocked_by": (after(first.number, list_records.AFTER_CONDITION),)})
        other = self.add("Waits for a free condition", changes={
            "marks": frozenset({list_records.ItemMark.BLOCKED}),
            "blocked_by": (after(first.number, list_records.AFTER_CONDITION), after(second.number, "the vault is saved"))})

        def states() -> tuple[tuple[list_records.ItemState, frozenset[list_records.ItemMark]], ...]:
            saved = (list_records.load(MORTY.id, item.id) for item in (both, one, other))
            return tuple((item.state, frozenset(item.marks)) for item in saved)

        blocked = (list_records.ItemState.NEW, frozenset({list_records.ItemMark.BLOCKED}))
        started = (list_records.ItemState.WORKING, list_records.NO_ITEM_MARKS)
        _ = the_list.update(MORTY.id, first.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
        self.assertEqual(states(), (blocked, started, blocked))
        saved = list_records.load(MORTY.id, one.id)
        self.assertIs(saved.eta, list_records.EtaStatus.NO_ETA_YET)
        moved = saved.log[-1]
        self.assertEqual((moved.source, moved.what), (the_list.FOLLOW_SOURCE,
                                                       list_records.FieldChange("Updated", {"state": list_records.ItemState.WORKING, "marks": list_records.NO_ITEM_MARKS})))
        self.assertEqual(self.notices, [(RUNNER.id, f"Item {one.number} can start: Waits for the first\n"
                                         + f"The items before it are done: item {first.number} (First item). "
                                         + "The item is Working now.")])
        self.notices.clear()
        _ = the_list.close(MORTY.id, second.id, "Not needed.", source="morty")
        self.assertEqual(states(), (started, started, blocked))
        self.assertEqual(self.notices, [(RUNNER.id, f"Item {both.number} can start: Waits for both\n"
                                         + f"The items before it are done: item {first.number} (First item), "
                                         + f"item {second.number} (Second item). The item is Working now.")])

    def test_a_failed_start_notice_keeps_the_started_item(self) -> None:
        alert = self.enterContext(patch.object(change_page, "alert_delivery_failures", return_value=True))
        first = self.add("First item", changes={"state": list_records.ItemState.WORKING})
        follower = self.add("Waits", changes={"state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.BLOCKED}), "blocked_by": (
            list_records.ItemDependency(first.number, list_records.AFTER_CONDITION),)})
        errors = io.StringIO()
        with (patch.object(the_list, "_send_assignment_notice", side_effect=OSError("no delivery")),
              redirect_stderr(errors)):
            _ = the_list.close(MORTY.id, first.id, "Done.", source="morty")
        self.assertIs(list_records.load(MORTY.id, follower.id).state, list_records.ItemState.WORKING)
        self.assertEqual(errors.getvalue(), f"the_list: {follower.id} started. The notice to its owner {RUNNER.id} "
                         + "failed. no delivery\n")

        saved = list_records.load(MORTY.id, follower.id)
        notice, = the_list.feedback_requests(saved).values()
        self.assertEqual(notice.failed_recipients, (RUNNER.id,))
        self.assertEqual(notice.state, "pending")
        self.assertIsInstance(saved.log[-1].what, list_records.FieldChange)
        with (patch.object(the_list, "_send_assignment_notice", side_effect=OSError("no delivery")),
              redirect_stderr(errors)):
            list_page.recover_notices(self.root / "reviews")
        self.assertEqual(list_records.load(MORTY.id, follower.id), saved)
        alert.assert_called_once()
        list_page.recover_notices(self.root / "reviews")
        delivered = list_records.load(MORTY.id, follower.id)
        self.assertFalse(the_list.feedback_requests(delivered))
        self.assertEqual(delivered.log[-1], saved.log[-1])

    def test_server_start_sends_a_saved_follower_notice_once_after_a_stop(self) -> None:
        first = self.add("First item", changes={"state": list_records.ItemState.WORKING})
        follower = self.add("Waits", changes={
            "marks": frozenset({list_records.ItemMark.BLOCKED}),
            "blocked_by": (list_records.ItemDependency(first.number, list_records.AFTER_CONDITION),)})
        self.send_patch.stop()
        with patch.object(change_page, "send_to_staff", side_effect=SystemExit) as stopped, self.assertRaises(SystemExit):
            _ = the_list.close(MORTY.id, first.id, "Done.", source="morty")
        saved = list_records.load(MORTY.id, follower.id)
        self.assertIs(saved.state, list_records.ItemState.WORKING)
        self.assertNotIn(list_records.ItemMark.BLOCKED, saved.marks)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            for _ in range(2):
                list_page.recover_pending(self.root / "reviews")
                sent.assert_called_once()
            self.assertEqual(sent.call_args, stopped.call_args)
            self.assertTrue(sent.call_args.kwargs["key"])
            self.assertEqual(sent.call_args.args[0], RUNNER.id)
            self.assertEqual(sent.call_args.args[2], f"Item {follower.number} can start: Waits\n"
                             + f"The items before it are done: item {first.number} (First item). The item is Working now.")
        self.assertFalse(the_list.feedback_requests(list_records.load(MORTY.id, follower.id)))

    def test_a_start_delay_schedules_the_follower_and_a_new_wait_moves_its_start(self) -> None:
        """List 1126: the clock starts when the items before are complete; the item starts the wait later."""
        first = self.add("First item", changes={"state": list_records.ItemState.WORKING})
        follower = self.add("Review", changes={
            "state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.BLOCKED}), "next_step": "Show nate the record.",
            "blocked_by": (list_records.ItemDependency(first.number, list_records.AFTER_CONDITION),)})
        lone = self.add("No After link")
        scheduled = list_records.ItemState.SCHEDULED

        def wait(identity: str, shown: int, hours: int) -> list_records.ListItem:
            request = list_records.PageRequest(uuid4().hex, "start-delay", json.dumps([shown, hours]))
            return the_list.save_start_delay(MORTY.id, identity, request)

        refusals = ((lone.id, 0, 48, "Link an item with Order After first."),
                    (follower.id, 24, 48, "The wait changed. Open the item again."),
                    (follower.id, 0, -1, "Use the wait shown on this page."))
        for identity, shown, hours, message in refusals:
            with self.subTest(message=message), self.assertRaisesRegex(list_records.ListError, re.escape(message)) as refusal:
                _ = wait(identity, shown, hours)
            if hours >= 0:
                self.assertIsInstance(refusal.exception, the_list.ActionChanged)
        blocked = wait(follower.id, 0, 48)
        self.assertEqual((blocked.state, blocked.marks, blocked.start_delay_hours, blocked.schedule),
                         (follower.state, {list_records.ItemMark.BLOCKED}, 48, list_records.NoSchedule.UNSET))
        self.assertEqual(blocked.log[-1].what, list_records.FieldChange("Updated", {"start_delay_hours": 48}))
        _ = the_list.update(MORTY.id, first.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
        started = list_records.load(MORTY.id, follower.id)
        run = list_records.ScheduledRun(START + timedelta(hours=48), "Show nate the record.")
        self.assertEqual((started.state, started.start_delay_hours, started.schedule, the_list.follow_scheduled(started)),
                         (scheduled, 48, run, run))
        self.assertEqual((started.log[-1].source, started.log[-1].what), (
            the_list.FOLLOW_SOURCE, list_records.FieldChange("Updated", {"state": scheduled, "schedule": run, "marks": list_records.NO_ITEM_MARKS})))
        self.assertEqual(self.notices, [(RUNNER.id, f"Item {follower.number} can start: Review\n"
                                         + f"The items before it are done: item {first.number} (First item). "
                                         + "The item starts at Nov 18, 2026, 13:00 EST.")])
        sooner = wait(follower.id, 48, 1)
        self.assertEqual((sooner.state, sooner.schedule), (scheduled, replace(run, start=START + timedelta(hours=1))))
        self.assertEqual(sooner.log[-1].what, list_records.FieldChange("Updated", {
            "start_delay_hours": 1, "schedule": sooner.schedule}))
        at_once = wait(follower.id, 1, 0)
        self.assertEqual((at_once.state, at_once.schedule), (scheduled, replace(run, start=START)))
        self.assertEqual(list_records.load(MORTY.id, follower.id), at_once)

    def test_an_unlink_starts_the_clock_of_a_waiting_item_or_clears_its_wait(self) -> None:
        done = self.add("Done item", changes={"state": list_records.ItemState.DELIVERED})
        open_item = self.add("Open item", changes={"state": list_records.ItemState.WORKING})
        after = list_records.ItemDependency
        both = self.add("Waits for both", changes={
            "state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.BLOCKED}), "start_delay_hours": 24, "blocked_by": (
                after(done.number, list_records.AFTER_CONDITION), after(open_item.number, list_records.AFTER_CONDITION))})
        one = self.add("Waits for one", changes={
            "state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.BLOCKED}), "start_delay_hours": 24,
            "blocked_by": (after(open_item.number, list_records.AFTER_CONDITION),)})

        def unlink(identity: str) -> list_records.ListItem:
            request = list_records.PageRequest(uuid4().hex, "unlink-item", json.dumps([open_item.number, [], "after"]))
            return the_list.save_related_item_action(MORTY.id, identity, request)

        clock = unlink(both.id)
        run = list_records.ScheduledRun(START + timedelta(hours=24), "Waits for both")
        self.assertEqual((clock.state, clock.schedule, the_list.follow_scheduled(clock)),
                         (list_records.ItemState.SCHEDULED, run, run))
        cleared = unlink(one.id)
        self.assertEqual((cleared.state, cleared.start_delay_hours, cleared.schedule),
                         (list_records.ItemState.WORKING, 0, list_records.NoSchedule.UNSET))
        self.assertEqual(cleared.log[-1].what, list_records.FieldChange("Updated", {
            "related_to": (), "blocked_by": (), "marks": list_records.NO_ITEM_MARKS, "start_delay_hours": 0}))

        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        for links, done_words in (
                (one.blocked_by, ""),
                (both.blocked_by, f"The items before it are done: item {done.number} (Done item). ")):
            with self.subTest(links=links):
                queued = self.add("Check the labels", changes={
                    "item_type": ItemType.BUG, "state": ItemState.QUEUED, "blocked_by": links})
                self.notices.clear()
                _ = unlink(queued.id)
                self.assertEqual(self.notices, [(RUNNER.id, f"Item {queued.number} can start: Check the labels\n"
                                 + done_words + f"The link to item {open_item.number} (Open item) was removed. "
                                 + "The item is Queued.")])

    def test_sequence_steps_put_the_items_before_one_item_in_its_step_before(self) -> None:
        def after(*numbers: int) -> the_list.ItemChanges:
            return {"blocked_by": tuple(list_records.ItemDependency(number, list_records.AFTER_CONDITION) for number in numbers)}

        start = self.add("Start")
        early = self.add("Early", changes=after(start.number))
        late = self.add("Late", changes=after(start.number))
        middle = self.add("Middle", changes=after(early.number))
        end = self.add("End", changes=after(middle.number, late.number))
        alone = self.add("Alone")
        items = the_list.after_links(MORTY.id)
        self.assertEqual(items[end.number], (middle.number, late.number))
        self.assertNotIn(alone.number, items)
        steps = ((start.number,), (early.number,), tuple(sorted((middle.number, late.number))), (end.number,))
        self.assertEqual(the_list.sequence_steps(items, late.number), steps)
        self.assertEqual(the_list.sequence_steps(items, start.number), steps)
        self.assertEqual(the_list.sequence_steps(items, alone.number), ())
        _ = the_list.update(MORTY.id, end.id, {"blocked_by": ()}, source="morty")
        self.assertNotIn(end.number, the_list.after_links(MORTY.id))

    @staticmethod
    def link_rows_after_restart() -> tuple[list[object], set[str]]:
        """Clear the memory as a restart does. Give the link rows and the items whose links came from their own files."""
        cast(dict[object, object], getattr(the_list, "_after_indexes")).clear()
        read_row = cast(Callable[..., object], getattr(the_list, "_saved_folder_row"))
        read_rows = cast(Callable[[staff.StaffId], list[object]], getattr(the_list, "_folder_rows"))
        with patch.object(the_list, "_saved_folder_row", side_effect=read_row) as reads:
            rows = sorted(read_rows(MORTY.id), key=lambda row: cast(int, getattr(row, "number")))
        return rows, {cast(Path, call.args[0]).stem for call in reads.call_args_list}

    def linked_items(self) -> tuple[list_records.ListItem, list_records.ListItem, list_records.ListItem]:
        """Add three items with each kind of link.

        The second item is in a Plan and is Working. The answers name the new item in each form of an answerer and a time.
        The first item holds a change. It also names a change that it does not hold.
        """
        first, second, third = self.add("First"), self.add("Second"), self.add("Third")
        _ = the_list.update(MORTY.id, second.id, {
            "blocked_by": (list_records.ItemDependency(first.number, the_list.AFTER_CONDITION),),
            "related_to": (third.number,)}, source="morty")
        _ = the_list.add_tag(MORTY.id, second.id, list_records.Tag("gpuhana"), source="morty")
        exchanges = tuple(list_exchange.FiledExchange(
            list_exchange.Source.STAFF_QUESTION, f"question/{OWNER.id}/Q{number}.md", "initial",
            list_exchange.Direction.QUESTION_TO_NATE, f"Where — {number}?", START, OWNER.id, answerer,
            list_exchange.ExchangeAnswer(f"Here.\n\nNew item: {second.id}", moment, list_exchange.AnswerRead.READ))
            for number, answerer, moment in (
                (1, OWNER.id, START), (2, list_exchange.RecordedAnswerer("astra"), list_exchange.TimeNotRecorded.ABSENT)))
        store = list_records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, replace(
                list_records.load(MORTY.id, first.id), filed_exchanges=exchanges,
                report=list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C13", "Check this."),
                later_reports=(list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C14", "Check that."),),
                reviews=("proposal/2",), record_details=new_records.decode('{"runner/C13": {"merge": "abcdef12"}}')))
            the_list.save_item(store, replace(list_records.load(MORTY.id, second.id),
                                              part_of=third.number, state=list_records.ItemState.WORKING))
        return first, second, third

    def test_a_restart_reads_the_links_of_only_the_changed_items(self) -> None:
        first, second, third = self.linked_items()
        full, _ = self.link_rows_after_restart()
        self.assertEqual([(cast(object, getattr(row, "part_of")), cast(object, getattr(row, "state"))) for row in full], [
            (list_records.NoPlan.ABSENT, list_records.ItemState.NEW), (third.number, list_records.ItemState.WORKING),
            (list_records.NoPlan.ABSENT, list_records.ItemState.NEW)])
        self.assertEqual([cast(object, getattr(row, "changes")) for row in full], [("runner/C13",), (), ()])
        self.assertEqual([cast(object, getattr(row, "reviews")) for row in full], [("proposal/2",), (), ()])
        self.assertEqual(len(the_list.folder_links(MORTY.id)[1]), 1)
        with patch.object(the_list, "_read_list_projection", return_value=(the_list.UnindexedListRevision.MISSING, True)):
            with patch.object(the_list, "_projection_path", return_value=self.root / "missing"):
                self.assertEqual(self.link_rows_after_restart()[0], full, "The item files give the same rows.")
        self.assertEqual(self.link_rows_after_restart()[0], full)
        the_list.save_link_rows()
        saved = self.root / "state/counts/list-links.json"
        stamp = record_store.file_stamp(saved)
        self.assertEqual(self.link_rows_after_restart(), (full, set()))
        the_list.save_link_rows()
        self.assertEqual(record_store.file_stamp(saved), stamp)
        version = the_list._LIST_PROJECTION_VERSION  # pyright: ignore[reportPrivateUsage]
        with patch.object(the_list, "_LIST_PROJECTION_VERSION", version + 1):
            self.assertEqual(self.link_rows_after_restart(), (full, set()), "A new index version keeps the saved links.")

        added = self.add("Added")
        _ = the_list.add_tag(MORTY.id, second.id, list_records.Tag("later"), source="morty")
        (list_records.folder(MORTY.id) / f"{third.id}.md").unlink()
        rows, reads = self.link_rows_after_restart()
        self.assertEqual(reads, {second.id, added.id})
        saved.unlink()
        self.assertEqual(self.link_rows_after_restart(), (rows, {first.id, second.id, added.id}))

    def test_an_unusable_file_of_saved_links_gives_a_full_read(self) -> None:
        first, second, third = self.linked_items()
        everything = {first.id, second.id, third.id}
        full, _ = self.link_rows_after_restart()
        the_list.save_link_rows()
        saved = self.root / "state/counts/list-links.json"
        complete = saved.read_text()
        row = cast(dict[str, dict[str, dict[str, list[object]]]], json.loads(complete))
        damaged = row["folders"][str(list_records.folder(MORTY.id))][f"{second.id}.md"]
        values = cast(list[object], damaged[1])
        infinite = complete.replace(json.dumps(damaged, separators=(",", ":")),
                                    json.dumps([damaged[0], [float("inf"), *values[1:]]]))
        damaged[1] = [*values[:-2], True, values[-1]]
        boolean = json.dumps(row)
        damaged[1] = [*values[:-4], [True], *values[-3:]]
        changes = json.dumps(row)
        damaged[1] = [*values[:-3], [True], *values[-2:]]
        reviews = json.dumps(row)
        damaged[1] = [*values[:-1], "No such state"]
        unknown = json.dumps(row)
        damaged[1] = ["bad"]
        for damage, content, reads in (("empty", "", everything), ("cut", complete[:len(complete) // 2], everything),
                                       ("zeros", "\0" * len(complete), everything), ("no head", "{}", everything),
                                       ("one bad row", json.dumps(row), {second.id}),
                                       ("a bool as the Plan", boolean, {second.id}),
                                       ("a bool as a change key", changes, {second.id}),
                                       ("a bool as a review key", reviews, {second.id}),
                                       ("unknown state", unknown, {second.id}),
                                       ("infinite number", infinite, {second.id})):
            with self.subTest(damage=damage):
                _ = saved.write_text(content)
                self.assertEqual(self.link_rows_after_restart(), (full, reads))
        _ = saved.write_text(complete)
        with self.list_config.open("a") as config:
            _ = config.write("# A changed setting can change a row.\n")
        self.assertEqual(self.link_rows_after_restart(), (full, everything))

    def test_the_links_of_a_backup_are_not_saved(self) -> None:
        _ = self.linked_items()
        _ = self.link_rows_after_restart()
        saved = self.root / "state/counts/list-links.json"
        backup = self.root / "backup/list"
        copy = backup / MORTY.id / "list"
        _ = shutil.copytree(list_records.folder(MORTY.id), copy)
        remove = record_store.show_lists_from(lambda: record_store.ListView(backup=backup))
        try:
            self.assertEqual(len(the_list.after_links(MORTY.id)), 1)
            the_list.save_link_rows()
            self.assertFalse(saved.exists())
        finally:
            remove()
        the_list.save_link_rows()
        folders = cast(dict[str, dict[str, object]], json.loads(saved.read_text()))["folders"]
        self.assertEqual(folders.keys(), {str(list_records.folder(MORTY.id))})

    def test_sequence_follows_after_links_and_includes_related_links_on_the_open_item(self) -> None:
        after = the_list.SequenceLink(2, 1, the_list.LinkOrder.AFTER)
        related = the_list.SequenceLink(2, 3, the_list.LinkOrder.RELATED)
        remote = the_list.SequenceLink(3, 4, the_list.LinkOrder.RELATED)
        index = the_list.SequenceLinkIndex((after, related, remote))
        self.assertEqual(index.group(2), (after, related))
        self.assertEqual(index.steps(2), ((1,), (2, 3)))
        self.assertEqual(index.group(1), (after,))
        self.assertEqual(index.steps(1), ((1,), (2,)))
        self.assertEqual(index.group(4), ())
        self.assertEqual(index.steps(4), ((4,),))
        self.assertEqual(index.group(3), (remote,))
        self.assertEqual(index.steps(3), ((3, 4),))
        self.assertEqual(loop_objects(lambda: index.after_steps(2)), 0)

    def test_sequence_excludes_an_incoming_related_link(self) -> None:
        related = the_list.SequenceLink(4, 2, the_list.LinkOrder.RELATED)
        index = the_list.SequenceLinkIndex((related,))
        self.assertEqual(index.group(2), ())
        self.assertEqual(index.steps(2), ((2,),))
        self.assertEqual(index.group(4), (related,))
        self.assertEqual(index.steps(4), ((2, 4),))

    def test_link_item_adds_a_related_or_after_link_and_refuses_bad_numbers(self) -> None:
        before = self.add("Before", changes={"state": list_records.ItemState.WORKING})
        other = self.add("Other", changes={"state": list_records.ItemState.WORKING})
        item = self.add("Links", changes={"state": list_records.ItemState.WORKING})

        def link(number: int, order: str) -> list_records.ListItem:
            request = list_records.PageRequest(uuid4().hex, "link-item", json.dumps([number, order]))
            return the_list.save_link_item(MORTY.id, item.id, request)

        related = link(other.number, "related")
        self.assertEqual((related.state, related.related_to), (list_records.ItemState.WORKING, (other.number,)))
        waits = link(before.number, "after")
        self.assertEqual((waits.state, waits.marks, the_list.after_numbers(waits)),
                         (item.state, {list_records.ItemMark.BLOCKED}, (before.number,)))
        refusals = ((item.number, "related", "An item cannot link to itself."),
                    (other.number, "after", f"Item {other.number} is already linked."),
                    (before.number, "related", f"Item {before.number} is already linked."),
                    (9999, "related", "Item 9999 does not exist."),
                    (other.number, "later", "Choose Related or After."))
        for number, order, message in refusals:
            with self.subTest(number=number, order=order), self.assertRaisesRegex(list_records.ListError, re.escape(message)):
                _ = link(number, order)
        self.assertEqual(list_records.load(MORTY.id, item.id), waits)

    def test_sequence_add_saves_after_and_parallel_links_from_any_member(self) -> None:
        first = self.add("First")
        peer = self.add("Peer", changes={"related_to": (first.number,)})
        later = self.add("Later")
        parallel = self.add("Parallel")
        column = [first.number, peer.number]
        after = list_records.PageRequest(uuid4().hex, "sequence-add", json.dumps([later.number, "after", column]))
        _ = the_list.save_sequence_add(MORTY.id, peer.id, after)
        loaded = list_records.load(MORTY.id, later.id)
        self.assertEqual(the_list.after_numbers(loaded), tuple(column))
        self.assertIn(list_records.ItemMark.BLOCKED, loaded.marks)
        _ = the_list.save_sequence_add(MORTY.id, peer.id, after)
        self.assertEqual(list_records.load(MORTY.id, later.id), loaded)
        request = list_records.PageRequest(uuid4().hex, "sequence-add", json.dumps([parallel.number, "related", [later.number]]))
        _ = the_list.save_sequence_add(MORTY.id, first.id, request)
        saved = list_records.load(MORTY.id, later.id)
        self.assertEqual(saved.related_to, (parallel.number,))
        self.assertEqual(list_records.load(MORTY.id, parallel.id), parallel)
        _ = the_list.save_sequence_add(MORTY.id, first.id, request)
        self.assertEqual(list_records.load(MORTY.id, later.id), saved)
        links, _ = the_list.folder_sequence_links(MORTY.id)
        for item in (first, peer):
            self.assertEqual(links.steps(item.number), (tuple(column), (later.number,)))
        self.assertEqual(links.steps(later.number), (tuple(column), (later.number, parallel.number)))
        self.assertEqual(links.steps(parallel.number), ((parallel.number,),))
        with self.assertRaisesRegex(list_records.ListError, "The Sequence changed"):
            _ = the_list.save_sequence_add(MORTY.id, later.id, replace(request, request=uuid4().hex))

    def test_sequence_unlink_removes_all_edges_and_keeps_the_other_members(self) -> None:
        first = self.add("First")
        follower = self.add("Follow the first item", changes={
            "blocked_by": (list_records.ItemDependency(first.number, list_records.AFTER_CONDITION),)})
        middle = self.add("Middle", changes={
            "blocked_by": (list_records.ItemDependency(first.number, list_records.AFTER_CONDITION),)})
        other = self.add("Other", changes={
            "blocked_by": (list_records.ItemDependency(middle.number, list_records.AFTER_CONDITION),)})
        last = self.add("Last", changes={
            "blocked_by": (list_records.ItemDependency(middle.number, list_records.AFTER_CONDITION),),
            "marks": frozenset({list_records.ItemMark.BLOCKED})})
        links, _ = the_list.folder_sequence_links(MORTY.id)
        words = json.dumps([middle.number, [link.fields() for link in links.group(last.number)]])
        request = list_records.PageRequest(uuid4().hex, "sequence-unlink", words)
        saved = the_list.save_sequence_unlink(MORTY.id, last.id, request)
        self.assertEqual(the_list.after_numbers(saved), ())
        self.assertNotIn(list_records.ItemMark.BLOCKED, saved.marks)
        self.assertEqual(the_list.after_numbers(list_records.load(MORTY.id, other.id)), ())
        self.assertEqual(the_list.after_numbers(list_records.load(MORTY.id, middle.id)), ())
        links, _ = the_list.folder_sequence_links(MORTY.id)
        self.assertEqual(the_list.after_numbers(list_records.load(MORTY.id, follower.id)), (first.number,))
        self.assertEqual(links.steps(last.number), ((first.number, follower.number, other.number, last.number),))
        self.assertEqual(links.steps(middle.number), ((middle.number,),))
        self.assertEqual(the_list.save_sequence_unlink(MORTY.id, last.id, request), saved)

    def test_sequence_parallel_add_keeps_the_whole_selected_step(self) -> None:
        added = self.add("Add this item", number=1)
        prior = self.add("Finish the other item", number=2)
        _ = the_list.update(MORTY.id, added.id, {"blocked_by": (
            list_records.ItemDependency(prior.number, list_records.AFTER_CONDITION),)}, source="morty")
        anchor = self.add("Check the work", number=3)
        _ = self.add("Read the result", number=4)
        _ = self.add("Check the first step", number=5)
        last = self.add("Check the last step", number=6, changes={"blocked_by": tuple(
            list_records.ItemDependency(number, list_records.AFTER_CONDITION) for number in (3, 4, 5))})
        links, _ = the_list.folder_sequence_links(MORTY.id)
        self.assertEqual(links.steps(anchor.number), ((3, 4, 5), (6,)))
        request = list_records.PageRequest(uuid4().hex, "sequence-add", json.dumps([1, "related", [3, 4, 5]]))
        _ = the_list.save_sequence_add(MORTY.id, last.id, request)
        links, _ = the_list.folder_sequence_links(MORTY.id)
        self.assertEqual(links.steps(anchor.number), ((added.number, 3, 4, 5), (6,)))
        self.assertEqual(links.steps(added.number), ((prior.number,), (added.number,)))
        self.assertEqual(list_records.load(MORTY.id, added.id).related_to, ())

    def test_sequence_parallel_add_uses_the_link_owners_view(self) -> None:
        before = self.add("Complete the first item")
        anchor = self.add("Open the second item", changes={
            "blocked_by": (list_records.ItemDependency(before.number, list_records.AFTER_CONDITION),)})
        added = self.add("Add the third item", changes={"related_to": (before.number,)})
        request = list_records.PageRequest(uuid4().hex, "sequence-add",
                                       json.dumps([added.number, "related", [anchor.number]]))
        saved = the_list.save_sequence_add(MORTY.id, anchor.id, request)
        self.assertEqual(saved.related_to, (added.number,))
        links, _ = the_list.folder_sequence_links(MORTY.id)
        self.assertEqual(links.steps(anchor.number), ((before.number,), (anchor.number, added.number)))
        self.assertEqual(list_records.load(MORTY.id, added.id), added)

    def test_sequence_unlink_keeps_a_related_items_other_links(self) -> None:
        local = self.add("Keep the other local link")
        remote = self.add("Keep the remote link")
        target = self.add("Unlink this item", changes={"related_to": (remote.number,)})
        source = self.add("Open this item", changes={"related_to": (target.number, local.number)})
        _ = the_list.update(MORTY.id, target.id, {"related_to": (remote.number, source.number)}, source="morty")
        links, _ = the_list.folder_sequence_links(MORTY.id)
        words = json.dumps([target.number, [link.fields() for link in links.group(source.number)]])
        request = list_records.PageRequest(uuid4().hex, "sequence-unlink", words)
        saved = the_list.save_sequence_unlink(MORTY.id, source.id, request)
        self.assertEqual(saved.related_to, (local.number,))
        self.assertEqual(list_records.load(MORTY.id, target.id).related_to, (remote.number, source.number))
        self.assertEqual(the_list.save_sequence_unlink(MORTY.id, source.id, request), saved)

    def test_sequence_parallel_add_refuses_an_unreadable_step(self) -> None:
        before = self.add("Check the first step")
        later = self.add("Check the second step", changes={"blocked_by": (
            list_records.ItemDependency(before.number, list_records.AFTER_CONDITION),)})
        added = self.add("Add the other item")
        path = list_records.folder(MORTY.id) / f"{before.id}.md"
        stored = path.read_bytes()
        request = list_records.PageRequest(uuid4().hex, "sequence-add", json.dumps([added.number, "related", [before.number]]))
        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt):
                path.unlink(missing_ok=True)
                if corrupt:
                    _ = path.write_bytes(b"\xff")
                with self.assertRaisesRegex(list_records.ListError, "This step has no readable item"):
                    _ = the_list.save_sequence_add(MORTY.id, later.id, request)
                self.assertEqual(list_records.load(MORTY.id, added.id), added)
        _ = path.write_bytes(stored)
        _ = the_list.save_sequence_add(MORTY.id, later.id, request)
        self.assertEqual(list_records.load(MORTY.id, before.id).related_to, (added.number,))
        self.assertEqual(list_records.load(MORTY.id, added.id), added)

    def test_sequence_unlink_uses_a_readable_survivor(self) -> None:
        bad = self.add("Read this record")
        hub = self.add("Unlink this item", changes={"related_to": (bad.number,)})
        first = self.add("Keep the first item")
        second = self.add("Keep the second item")
        hub = the_list.update(MORTY.id, hub.id, {"related_to": (bad.number, first.number, second.number)}, source="morty")
        _ = (list_records.folder(MORTY.id) / f"{bad.id}.md").write_bytes(b"\xff")
        links, _ = the_list.folder_sequence_links(MORTY.id)
        words = json.dumps([hub.number, [link.fields() for link in links.group(hub.number)]])
        request = list_records.PageRequest(uuid4().hex, "sequence-unlink", words)
        _ = the_list.save_sequence_unlink(MORTY.id, hub.id, request)
        self.assertEqual(list_records.load(MORTY.id, first.id).related_to, (bad.number, second.number))
        self.assertEqual(list_records.load(MORTY.id, second.id).related_to, ())
        self.assertEqual(list_records.load(MORTY.id, hub.id).related_to, ())

    def test_sequence_unlink_restores_all_records_when_the_second_write_fails(self) -> None:
        first = self.add("Check the first item")
        middle = self.add("Unlink this item", changes={
            "blocked_by": (list_records.ItemDependency(first.number, list_records.AFTER_CONDITION),)})
        last = self.add("Check the last item", changes={
            "blocked_by": (list_records.ItemDependency(middle.number, list_records.AFTER_CONDITION),)})
        links, _ = the_list.folder_sequence_links(MORTY.id)
        words = json.dumps([middle.number, [link.fields() for link in links.group(first.number)]])
        request = list_records.PageRequest(uuid4().hex, "sequence-unlink", words)
        folder = list_records.folder(MORTY.id)
        originals = {path: path.read_bytes() for path in folder.glob("L*.md")}
        write = record_store.NumberedRecords.write
        writes: list[str] = []

        def fail_second(store: record_store.NumberedRecords, identity: str, fields: dict[str, str], body: str) -> None:
            writes.append(identity)
            if len(writes) == 2:
                self.assertNotEqual((folder / f"{writes[0]}.md").read_bytes(), originals[folder / f"{writes[0]}.md"])
                raise OSError("The second write failed.")
            write(store, identity, fields, body)

        with (patch.object(record_store.NumberedRecords, "write", autospec=True, side_effect=fail_second),
              self.assertRaisesRegex(OSError, "The second write failed")):
            _ = the_list.save_sequence_unlink(MORTY.id, first.id, request)
        self.assertEqual(writes, [first.id, middle.id])
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
        _ = the_list.save_sequence_unlink(MORTY.id, first.id, request)
        self.assertEqual(list_records.load(MORTY.id, first.id).related_to, (last.number,))

    def test_sequence_write_store_requires_a_held_lock(self) -> None:
        store = the_list._LockedListStore  # pyright: ignore[reportPrivateUsage]
        with self.assertRaisesRegex(TypeError, "Acquire the List write lock"):
            _ = store()
        with store.hold(MORTY.id) as locked:
            self.assertEqual(locked.records().owner, MORTY.id)
        with self.assertRaisesRegex(RuntimeError, "write lock is not held"):
            _ = locked.records()

    def test_sequence_unlink_continues_rollback_after_a_restore_fails(self) -> None:
        first = self.add("Check the first item")
        middle = self.add("Unlink this item", changes={
            "blocked_by": (list_records.ItemDependency(first.number, list_records.AFTER_CONDITION),)})
        last = self.add("Check the last item", changes={
            "blocked_by": (list_records.ItemDependency(middle.number, list_records.AFTER_CONDITION),)})
        links, _ = the_list.folder_sequence_links(MORTY.id)
        words = json.dumps([middle.number, [link.fields() for link in links.group(first.number)]])
        request = list_records.PageRequest(uuid4().hex, "sequence-unlink", words)
        folder = list_records.folder(MORTY.id)
        original = (folder / f"{first.id}.md").read_bytes()
        write, restore = record_store.NumberedRecords.write, Path.replace
        restored: list[str] = []

        def fail_write(store: record_store.NumberedRecords, identity: str, fields: dict[str, str], body: str) -> None:
            write(store, identity, fields, body)
            if identity == middle.id:
                raise OSError("The second save failed.")

        def fail_restore(backup: Path, path: Path) -> Path:
            restored.append(path.stem)
            if path.stem == middle.id:
                raise OSError("The second record could not be restored.")
            return restore(backup, path)

        with (patch.object(record_store.NumberedRecords, "write", autospec=True, side_effect=fail_write),
              patch.object(Path, "replace", autospec=True, side_effect=fail_restore),
              self.assertRaisesRegex(the_list.SequenceRestoreFailed, f"could not restore {middle.id}")):
            _ = the_list.save_sequence_unlink(MORTY.id, first.id, request)
        self.assertEqual(restored, [middle.id, first.id])
        self.assertEqual((folder / f"{first.id}.md").read_bytes(), original)
        self.assertEqual(list_records.load(MORTY.id, last.id), last)

    def test_link_order_makes_an_item_wait_and_start_and_refuses_a_circle(self) -> None:
        before = self.add("Before", changes={"state": list_records.ItemState.WORKING})
        item = self.add("Follows", changes={"state": list_records.ItemState.WORKING, "related_to": (before.number,)})
        blocked, working = frozenset({list_records.ItemMark.BLOCKED}), list_records.ItemState.WORKING

        def order(identity: str, number: int, value: str) -> list_records.ListItem:
            request = list_records.PageRequest(uuid4().hex, "link-order", json.dumps([number, value]))
            return the_list.save_link_order(MORTY.id, identity, request)

        waits = order(item.id, before.number, "after")
        self.assertEqual((waits.state, waits.marks, waits.related_to, the_list.after_numbers(waits)),
                         (working, blocked, (), (before.number,)))
        self.assertEqual(waits.log[-1].what, list_records.FieldChange("Updated", {
            "related_to": (), "blocked_by": waits.blocked_by, "marks": blocked}))
        with self.assertRaisesRegex(list_records.ListError, "The linked items changed"):
            _ = order(before.id, item.number, "after")
        _ = the_list.update(MORTY.id, before.id, {"related_to": (item.number,)}, source="morty")
        circle = f"Item {item.number} already comes after this item. An After link cannot make a circle."
        with self.assertRaisesRegex(list_records.ListError, circle):
            _ = order(before.id, item.number, "after")
        starts = order(item.id, before.number, "related")
        self.assertEqual((starts.state, starts.related_to, starts.blocked_by), (working, (before.number,), ()))

        _ = order(item.id, before.number, "after")
        unlink = list_records.PageRequest(uuid4().hex, "unlink-item", json.dumps([before.number, [], "after"]))
        unlinked = the_list.save_related_item_action(MORTY.id, item.id, unlink)
        self.assertEqual((unlinked.state, unlinked.related_to, unlinked.blocked_by), (working, (), ()))
        undo = list_records.PageRequest(uuid4().hex, "undo-unlink-item", unlink.request)
        restored = the_list.save_related_item_action(MORTY.id, item.id, undo)
        self.assertEqual((restored.state, restored.marks, the_list.after_numbers(restored)), (working, blocked, (before.number,)))
        _ = the_list.update(MORTY.id, before.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
        self.assertIs(list_records.load(MORTY.id, item.id).state, working)

        gone = self.add("Gone", changes={"state": list_records.ItemState.WORKING})
        late = self.add("Late", changes={"state": list_records.ItemState.WORKING, "related_to": (gone.number,)})
        linked = order(late.id, gone.number, "after")
        self.assertEqual((linked.state, linked.marks), (working, blocked))
        (list_records.folder(MORTY.id) / f"{gone.id}.md").unlink()
        unlink = list_records.PageRequest(uuid4().hex, "unlink-item", json.dumps([gone.number, [], "after"]))
        unlinked = the_list.save_related_item_action(MORTY.id, late.id, unlink)
        self.assertEqual((unlinked.state, unlinked.blocked_by), (working, ()))

    def test_description_defaults_to_the_report_words_until_nate_saves_one(self) -> None:
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "sdlc/C1", "Check the change.\nKeep the rows.")
        destination = the_list.file_report(MORTY.id, report, "Check the change", owner=RUNNER.id, producer=MORTY.id,
                                           unit="", source="nate")
        item = list_records.load(destination.keeper, f"L{destination.number}")
        self.assertEqual(the_list.item_description(item), "Check the change.\nKeep the rows.")
        with self.assertRaisesRegex(list_records.ListError, "Write a description"):
            _ = the_list.save_description(destination.keeper, item.id, "a" * 32, report.words, "  ")
        with self.assertRaisesRegex(list_records.ListError, "The description changed"):
            _ = the_list.save_description(destination.keeper, item.id, "a" * 32, "Older words", "New words")
        self.assertEqual(list_records.load(destination.keeper, item.id), item)
        path = list_records.folder(destination.keeper) / f"{item.id}.md"
        before = path.read_bytes(), path.stat().st_mtime_ns
        status_limit = LIST_TEXT_LIMITS["max_chars.latest_status"]
        settings = self.list_config.read_text().replace(f"max_chars.latest_status={status_limit}",
                                                        "max_chars.latest_status=70000")
        _ = self.list_config.write_text(settings)
        code, output, errors = self.command("update", "--id", item.id, "--description", "  \n ", "--source", "morty")
        self.assertEqual((code, output, errors),
                         (1, "", "the_list: Write a description before you save it.\n"))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        saved = the_list.save_description(destination.keeper, item.id, "b" * 32, report.words, " A longer ask.\n\nTwo parts. ")
        self.assertEqual((saved.description, the_list.item_description(saved)), ("A longer ask.\n\nTwo parts.",) * 2)
        self.assertEqual(list_records.load(destination.keeper, item.id), saved)
        self.assertEqual(saved.log[-1].source, "nate")
        self.assertEqual(saved.log[-1].what, list_records.FieldChange("Updated", {"description": saved.description}))
        for source in ("morty", "nate"):
            with self.subTest(source=source):
                result = self.command("update", "--id", item.id, "--source", source, "--description", "Agent words.",
                                      "--next-step", "Check the new words.")
                self.assertEqual(result, (1, "", "the_list: Nate saved this description in Studio. "
                                                 + "Only Nate can change it there.\n"))
                self.assertEqual(list_records.load(destination.keeper, item.id), saved)
        self.assertEqual(the_list.item_description(self.add()), "")

        encoded = "é" * 9_000
        long_text = "a" * 60_000
        wide_text = "界" * 12_000
        editable = (
            ("line endings", " First.\r\nSecond.\rThird. ", "First.\nSecond.\nThird."),
            ("encoded text", encoded, encoded),
            ("long text", long_text, long_text),
            ("text above 100,000 encoded bytes", wide_text, wide_text),
        )
        for label, description, expected in editable:
            with self.subTest(editable=label):
                item = self.add(changes={"producer": OTHER.id})
                self.assertEqual(self.command("update", "--id", item.id, "--description", description, "--source", "check"),
                                 (0, "", ""))
                entry = list_records.ItemChange(START, list_records.FieldChange("Updated", {"description": expected}), "check")
                self.assertEqual(list_records.load(MORTY.id, item.id),
                                 replace(item, description=expected, log=(*item.log, entry)))
                request = "c" * 32
                token = list_page.signed_token(list_page.form_secret(self.root), MORTY.id, item.id, request)
                body = urlencode({"keeper": MORTY.id, "id": item.id, "request": request + "." + "d" * 32,
                                  "token": token, "action": "edit-description",
                                  "words": json.dumps([expected, "x"], ensure_ascii=False, separators=(",", ":")),
                                  "until": ""})
                _ = list_page.save_action(self.root, body)
                self.assertEqual(list_records.load(MORTY.id, item.id).description, "x")

        alias_folder = record_store.state_root() / os.fsdecode(b"\xff") / "list"
        alias_folder.parent.mkdir()
        alias_folder.symlink_to(path.parent, target_is_directory=True)
        item = self.add()
        with self.subTest(description="default limit with an invalid alias"):
            _ = self.list_config.write_text(settings.replace("max_chars.latest_status=70000", "max_chars.latest_status=200"))
            self.assertEqual(self.command("update", "--id", item.id, "--description", "Check the layout.",
                                          "--source", "morty"), (0, "", ""))
            self.assertEqual(list_records.load(MORTY.id, item.id).description, "Check the layout.")
        with self.subTest(description="high limit with short text"):
            _ = self.list_config.write_text(settings)
            with studio_cache.recorded_reads() as reads:
                self.assertEqual(self.command("update", "--id", item.id, "--description", "Check the wide layout.",
                                              "--source", "morty"), (0, "", ""))
            self.assertNotIn(record_store.state_root(), reads)
            self.assertEqual(list_records.load(MORTY.id, item.id).description, "Check the wide layout.")

    def test_image_answer_retry_keeps_the_original_producer_and_a_later_state(self) -> None:
        item = self.add(changes={"producer": BOB.id, "state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                                 "eta": list_records.EtaStatus.NO_ETA_YET, "next_step": "Check the results."})
        key = "review:" + "a" * 64
        words = "Image 000000000001 approved.\nKeep the first row."
        self.assertEqual(the_list.save_image_answer(
            MORTY.id, item.id, key, words, image_id="000000000001", approved=True), BOB.id)
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.WORKING)
        self.assertIs(saved.eta, list_records.EtaStatus.NO_ETA_YET)
        self.assertEqual(saved.next_step, "bob: act on nate's answer to picture 000000000001")
        self.assertIs(the_list.unread_update(saved), list_records.NoUnreadUpdate.ABSENT)
        self.assertEqual(saved.log[-1].what, words)
        later = the_list.update(MORTY.id, item.id, {"producer": MORTY.id,
                                "state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME})}, source="morty")
        self.assertEqual(the_list.save_image_answer(
            MORTY.id, item.id, key, words, image_id="000000000001", approved=True), BOB.id)
        self.assertEqual(list_records.load(MORTY.id, item.id), later)

    def test_image_answer_replaces_the_next_step(self) -> None:
        image = "000000000001"
        item = self.add(changes={"producer": BOB.id, "next_step": f"nate reviews picture {image}."})
        _ = the_list.save_image_answer(MORTY.id, item.id, "review:next", f"Image {image}: Approved.",
                                       image_id=image, approved=True)
        self.assertEqual(list_records.load(MORTY.id, item.id).next_step,
                         f"bob: act on nate's answer to picture {image}")

    def test_image_answer_marks_read_and_keeps_open_questions(self) -> None:
        image = "000000000001"
        item = self.add()
        question = question_record.Question("Q1", START.isoformat(), "Which check passed?")
        self.write_legacy_question(item, question)
        self.assertIsInstance(the_list.unread_update(list_records.load(MORTY.id, item.id)), list_records.UnreadUpdate)
        _ = the_list.save_image_answer(MORTY.id, item.id, "review:read", f"Image {image}: Feedback.",
                                       image_id=image, approved=False)
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.unread_since, list_records.NoTimestamp.UNSET)
        self.assertEqual(saved.questions, (question,))
        self.assertTrue(any(isinstance(entry.what, list_records.MarkedRead) for entry in saved.log))

    def test_image_answer_marks_read_and_closes_only_the_matching_ask(self) -> None:
        image = "000000000001"
        item = self.add()
        picture_ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
            what=f"Review picture {image}.", why="The layout changed.", config=False, requester=MORTY.id, source="morty")
        other_ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
            what=f"Check picture f{image}.", why="Another layout changed.", config=False, requester=MORTY.id, source="morty")
        _ = the_list.save_image_answer(MORTY.id, item.id, "review:read", f"Image {image}: Feedback.",
                                       image_id=image, approved=False)
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.unread_since, list_records.NoTimestamp.UNSET)
        self.assertEqual(the_list.open_asks(saved), (other_ask,))
        self.assertEqual(saved.asks[0].ask_id, picture_ask.ask_id)
        self.assertTrue(any(isinstance(entry.what, list_records.MarkedRead) for entry in saved.log))

    def test_image_answer_keeps_the_eta_in_each_state(self) -> None:
        image = "000000000001"
        answer_step = f"bob: act on nate's answer to picture {image}"
        for state, marks in ((ItemState.WORKING, frozenset({list_records.ItemMark.NEEDS_ME})),
                             (ItemState.CLOSED, list_records.NO_ITEM_MARKS),
                             (ItemState.DELIVERED, list_records.NO_ITEM_MARKS),
                             (ItemState.WORKING, list_records.NO_ITEM_MARKS)):
            for approved in (True, False):
                with self.subTest(state=state, marks=marks, approved=approved):
                    eta = (list_records.EtaStatus.DELIVERED if state is ItemState.DELIVERED
                           else START + timedelta(days=1) if marks else list_records.EtaStatus.NO_ETA_YET)
                    initial = ItemState.WORKING if state is ItemState.CLOSED else state
                    item = self.add(changes={"state": initial, "marks": marks, "eta": eta,
                                             "producer": BOB.id, "next_step": "Check the results."})
                    if state is ItemState.CLOSED:
                        item = the_list.close(MORTY.id, item.id, "Finished", source="nate")
                    words = f"Image {image}: " + ("Approved." if approved else "Feedback.")
                    _ = the_list.save_image_answer(MORTY.id, item.id, "review:state", words,
                                                   image_id=image, approved=approved)
                    saved = list_records.load(MORTY.id, item.id)
                    reopens = state is ItemState.DELIVERED and not approved
                    expected_state = ItemState.WORKING if reopens else state
                    self.assertEqual((saved.state, saved.marks), (expected_state, set()))
                    expected = list_records.EtaStatus.NO_ETA_YET if reopens else item.eta
                    self.assertEqual(saved.eta, expected)
                    self.assertEqual(saved.log[-1].what, words)
                    expected_step = answer_step if expected_state is ItemState.WORKING else item.next_step
                    self.assertEqual(saved.next_step, expected_step)

        store = record_store.NumberedRecords(MORTY.id, "list", "L", "List item", list_records.ListError)
        for old in list_records.LegacyEtaWord:
            with self.subTest(retired_eta=old):
                item = self.add(changes={"state": list_records.ItemState.DELIVERED,
                                         "eta": list_records.EtaStatus.NO_ETA_YET})
                fields, body = store.read(item.id)
                store.write(item.id, {**fields, "eta": old}, body)
                _ = the_list.save_image_answer(MORTY.id, item.id, "review:state", "Feedback.",
                                               image_id=image, approved=False)
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual((saved.state, saved.eta),
                                 (list_records.ItemState.WORKING, list_records.EtaStatus.NO_ETA_YET))
                self.assertEqual(store.read(item.id)[0]["eta"], old)
                self.notices.clear()
                code, output, errors = self.command("eta-move", "--write")
                self.assertEqual((code, errors), (0, ""))
                self.assertIn(f"{item.id}  {old} -> No ETA yet", output)
                [(recipient, words)] = self.notices
                self.assertEqual(recipient, RUNNER.id)
                self.assertIn(item.id, words)

    def test_tag_normalizes_one_line_and_refuses_invalid_text(self) -> None:
        self.assertEqual(list_records.Tag(" Review  Flow ").text, "review flow")
        self.assertEqual(list_records.Tag("#GPUhana").text, "gpuhana")
        self.assertEqual(list_records.Tag("## review flow").text, "review flow")
        for text in ("", "  ", "#", " # ", "review,flow", "review\nflow", "review\r", "review\u2028flow"):
            with self.subTest(text=text), self.assertRaises(list_records.ListError):
                _ = list_records.Tag(text)

    def test_tag_and_page_action_refuse_control_characters(self) -> None:
        error = "^a tag cannot contain a control character$"
        for text in ("a\u0000b", "a\tb", "a\x7fb", "a\x80b", "a\x9fb"):
            with self.subTest(text=text), self.assertRaisesRegex(list_records.ListError, error):
                _ = list_records.Tag(text)
        for text in ("a\ud800b", "a\udfffb"):
            with self.subTest(text=text), self.assertRaisesRegex(
                    list_records.ListError, "^a tag cannot contain a lone surrogate$"):
                _ = list_records.Tag(text)
        self.assertEqual(list_records.Tag("a\ufffdb").text, "a\ufffdb")
        self.assertEqual(list_records.Tag("a\U0001f642b").text, "a\U0001f642b")

        item = self.add()
        signed = list_page.signed_tag_request(self.root, MORTY.id, item.id)
        body = urlencode({**signed, "keeper": MORTY.id, "id": item.id,
                          "action": "add-tag", "words": "a\u0000b", "until": ""})
        with self.assertRaisesRegex(list_records.ListError, error):
            _ = list_page.save_action(self.root, body)
        self.assertEqual(list_records.load(MORTY.id, item.id), item)

    def test_tag_refuses_the_reserved_empty_list_text(self) -> None:
        for text in ("none", "None", "  NONE  "):
            with self.subTest(text=text), self.assertRaisesRegex(
                    list_records.ListError, "'none' is reserved for an empty tag list"):
                _ = list_records.Tag(text)
        self.assertEqual(list_records.Tag("Review none").text, "review none")

    def test_tag_changes_keep_order_and_log_once_for_each_write(self) -> None:
        item = self.add()
        flow, build = list_records.Tag("Review flow"), list_records.Tag("build")
        change = the_list.add_tag(MORTY.id, item.id, flow, source="morty")
        self.assertEqual(change.log, (*item.log, list_records.ItemChange(
            START, list_records.TagsChanged((flow,)), "morty")))
        change = the_list.add_tag(MORTY.id, item.id, build, source="morty")
        self.assertEqual(change.tags, (flow, build))
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertIn(("tags: " + json.dumps(json.dumps(["review flow", "build"])) + "\n").encode(), before[0])
        self.assertEqual(the_list.add_tag(MORTY.id, item.id, list_records.Tag("Review  Flow "), source="morty"), change)
        self.assertEqual(the_list.remove_tag(MORTY.id, item.id, list_records.Tag("missing"), source="morty"), change)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

        removed = the_list.remove_tag(MORTY.id, item.id, flow, source="morty")
        self.assertEqual(removed.tags, (build,))
        self.assertEqual(removed.log, (*change.log, list_records.ItemChange(
            START, list_records.TagsChanged((build,)), "morty")))
        restored = the_list.add_tag(MORTY.id, item.id, flow, source="morty")
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved, restored)
        self.assertEqual(saved.tags, (build, flow))
        self.assertEqual(list(the_list.log_field_changes(saved, include_tags=True))[-1], {"tags": (build, flow)})
        self.assertEqual(list(the_list.log_field_changes(saved))[-1], {})

    def previous_list_reader(self, commit: str = "9f48ce4ef2") -> PreviousListReader:
        revision = f"{commit}:scripts/production/the_list.py"
        old_sources = Path(__file__).with_name("fixtures") / "old_commits" / commit
        old_source = (old_sources / "the_list.py.fixture").read_text(encoding="utf-8")
        module = ModuleType("scripts.production.previous_the_list")
        module.__file__ = str(Path(the_list.__file__).with_name("previous_the_list.py"))
        self.enterContext(patch.dict(sys.modules, {module.__name__: module}))
        exec(compile(old_source, revision, "exec"), module.__dict__)
        _ = self.enterContext(patch.object(module, "now", return_value=START))
        return cast(PreviousListReader, cast(object, module))

    def test_previous_reader_accepts_tag_add_and_last_removal(self) -> None:
        previous = self.previous_list_reader()
        item = self.old_record(changes={"latest_status": "The page is ready."})
        original = previous.load(MORTY.id, item.id)
        tag = list_records.Tag('Review "flow"')
        added = the_list.add_tag(MORTY.id, item.id, tag, source="morty")
        with self.subTest(operation="add"):
            saved = previous.load(MORTY.id, item.id)
            self.assertEqual((saved.title, saved.latest_status), (original.title, original.latest_status))
            self.assertEqual(saved.log[:-1], original.log)
            self.assertEqual(len(saved.log), len(added.log))
            self.assertEqual(saved.log[-1].what, 'Tags: review "flow"')

        with self.subTest(operation="rewrite with the previous writer"):
            saved = previous.update(MORTY.id, item.id, {"next_step": "Run checks."}, source="morty")
            path = list_records.folder(MORTY.id) / f"{item.id}.md"
            self.assertNotIn(b"\ntags:", path.read_bytes())
            replayed = list_records.load(MORTY.id, item.id)
            self.assertEqual(replayed.tags, (tag,))
            self.assertEqual(replayed.log[:-1], added.log)
            self.assertEqual(replayed.next_step, saved.next_step)

        removed = the_list.remove_tag(MORTY.id, item.id, tag, source="morty")
        with self.subTest(operation="remove last"):
            saved = previous.load(MORTY.id, item.id)
            self.assertEqual((saved.title, saved.latest_status), (original.title, original.latest_status))
            self.assertEqual(saved.log[:len(original.log)], original.log)
            self.assertEqual(len(saved.log), len(removed.log))
            self.assertEqual(saved.log[-1].what, "Tags: none")

        current = list_records.load(MORTY.id, item.id)
        self.assertEqual(current, removed)
        self.assertEqual(current.tags, ())
        self.assertEqual(list(the_list.log_field_changes(current, include_tags=True))[-3:],
                         [{"tags": (tag,)}, {"next_step": "Run checks."}, {"tags": ()}])

    def test_tag_edits_leave_unread_and_mark_read_target_unchanged(self) -> None:
        item = self.old_record()
        target = the_list.unread_update(item)
        assert isinstance(target, list_records.UnreadUpdate)
        tag = list_records.Tag("build")
        with patch.object(the_list, "now", return_value=START + timedelta(minutes=1)):
            added = the_list.add_tag(MORTY.id, item.id, tag, source="morty")
            with self.subTest(operation="add to unread item"):
                self.assertEqual(added.unread_since, item.unread_since)
                self.assertEqual(the_list.unread_update(list_records.load(MORTY.id, item.id)), target)
            removed = the_list.remove_tag(MORTY.id, item.id, tag, source="morty")
            with self.subTest(operation="remove from unread item"):
                self.assertEqual(removed.unread_since, item.unread_since)
                self.assertEqual(the_list.unread_update(removed), target)
        read = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE, update=target)
        self.assertIs(read.unread_since, list_records.NoTimestamp.UNSET)
        previous = self.previous_list_reader()
        updated = the_list.update(MORTY.id, item.id, {"tags": (tag,), "title": read.title}, source="morty")
        self.assertIs(the_list.unread_update(updated), list_records.NoUnreadUpdate.ABSENT)
        self.assertEqual(previous.load(MORTY.id, item.id).unread_since, "")
        self.assertIs(the_list.unread_update(the_list.remove_tag(MORTY.id, item.id, tag, source="morty")),
                      list_records.NoUnreadUpdate.ABSENT)

    def test_previous_reader_keeps_added_fields_and_status_time_with_tags(self) -> None:
        previous = self.previous_list_reader()
        original = self.old_record(changes={"latest_status": "The page is ready."})
        tag = list_records.Tag("review flow")
        tagged = self.old_record(changes={"latest_status": original.latest_status, "tags": (tag,)})
        original_saved = previous.load(MORTY.id, original.id)
        tagged_saved = previous.load(MORTY.id, tagged.id)
        with self.subTest(operation="add"):
            self.assertEqual(tagged_saved.log[0], original_saved.log[0])
            self.assertEqual(tagged_saved.latest_status_time, START)
            self.assertEqual(tagged_saved.log[1].what, "Tags: review flow")

        moment = START + timedelta(minutes=1)
        with patch.object(the_list, "now", return_value=moment):
            updated = the_list.update(MORTY.id, tagged.id, {
                "latest_status": "The check passed.", "tags": (tag, list_records.Tag("build"))}, source="morty")
        with self.subTest(operation="update"):
            saved = previous.load(MORTY.id, tagged.id)
            self.assertEqual(saved.latest_status, "The check passed.")
            self.assertEqual(saved.latest_status_time, moment)
            self.assertEqual(saved.log[-1].what, "Tags: review flow, build")
            self.assertEqual(len(saved.log), len(tagged_saved.log) + 2)
        self.assertEqual(list_records.load(MORTY.id, tagged.id), updated)
        self.assertEqual(list(the_list.log_field_changes(updated, include_tags=True))[-2:],
                         [{"latest_status": "The check passed."}, {"tags": (tag, list_records.Tag("build"))}])

    def test_unrelated_and_invalid_tag_notes_stay_plain(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        before = path.read_text().rstrip("\n") + "\n"
        for note in ("List tags: review later", "Tags: see later,", "Tags: build, build",
                     "Tags: "):
            with self.subTest(note=note):
                row = {"time": START.isoformat(), "source": "morty", "note": note}
                _ = path.write_text(before + "- " + json.dumps(row) + "\n")
                current = list_records.load(MORTY.id, item.id)
                self.assertEqual(current.log[-1].what, note)
                self.assertEqual(current.tags, ())

        note = "Tags: see later"
        _ = path.write_text(before + f"- 2026-11-16 18:00:00+00:00 {note} — morty\n")
        current = list_records.load(MORTY.id, item.id)
        self.assertEqual(current.log[-1].what, note)
        self.assertEqual(current.tags, ())
        _ = the_list.update(MORTY.id, item.id, {"next_step": "Review the page."}, source="morty")
        reread = list_records.load(MORTY.id, item.id)
        self.assertEqual(reread.log[-2].what, note)
        self.assertEqual(reread.tags, ())

    def test_an_item_takes_at_most_three_tags(self) -> None:
        item = self.add()
        for word in ("one", "two", "three"):
            item = the_list.add_tag(MORTY.id, item.id, list_records.Tag(word), source="nate")
        with self.assertRaisesRegex(list_records.ListError, "at most 3 tags"):
            _ = the_list.add_tag(MORTY.id, item.id, list_records.Tag("four"), source="nate")
        self.assertEqual(list_records.load(MORTY.id, item.id), item)

    def test_a_refreshed_evidence_line_adds_no_log_entry_and_no_unread_mark(self) -> None:
        item = self.add(changes={"evidence": "1 read, first 11-30 14:00, last 11-30 14:00: fixture"})
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        before = list_records.load(MORTY.id, item.id)
        evidence = "4 reads, first 11-30 14:00, last 11-30 14:09: fixture"
        _ = the_list.refresh_evidence(MORTY.id, item.id, evidence)
        after = list_records.load(MORTY.id, item.id)
        self.assertEqual(after.evidence, evidence)
        self.assertEqual((after.log, after.unread_since, after.updated),
                         (before.log, before.unread_since, before.updated))
        self.assertEqual(the_list.refresh_evidence(MORTY.id, item.id, evidence), after)
        _ = the_list.close(MORTY.id, item.id, "fixture closed", source="morty")
        with self.assertRaises(list_records.ListError):
            _ = the_list.refresh_evidence(MORTY.id, item.id, "5 reads")

    def test_duplicate_tags_are_refused_in_edits_and_read_once_from_headers(self) -> None:
        item = self.add()
        tags = (list_records.Tag("build"), list_records.Tag("BUILD"))
        with self.assertRaises(list_records.ListError):
            _ = the_list.update(MORTY.id, item.id, {"tags": tags}, source="morty")
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        # An older record can hold '#build' and 'build'; it reads as one tag.
        duplicates = json.dumps(json.dumps(["#build", "BUILD"]))
        _ = path.write_text(path.read_text().replace('tags: "[]"', f"tags: {duplicates}"))
        self.assertEqual(list_records.load(MORTY.id, item.id).tags, (list_records.Tag("build"),))

    def test_old_record_without_tags_reads_without_a_write(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        _ = path.write_text(path.read_text().replace('tags: "[]"\n', ""))
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertNotIn(b"\ntags:", before[0])
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        self.assertEqual(list_records.load(MORTY.id, item.id).tags, ())
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_tags_count_open_items_and_list_requires_every_tag(self) -> None:
        flow, build, archive = list_records.Tag("review flow"), list_records.Tag("build"), list_records.Tag("archive")
        both = self.add("Both tags", changes={"tags": (flow, build), "producer": OTHER.id})
        one = self.add("One tag", changes={"tags": (flow,), "producer": BOB.id})
        _ = self.add("No tags")
        closed = self.add("Closed item", changes={"tags": (flow, build)})
        _ = the_list.close(MORTY.id, closed.id, "Delivered.", source="morty")
        self.assertEqual(self.command("tag", "--id", closed.id, "--add", "Archive", "--source", "morty"), (0, "", ""))
        items = the_list.records(MORTY.id, include_closed=True)
        closed = next(item for item in items if item.id == closed.id)
        self.assertEqual(closed.tags, (flow, build, archive))
        self.assertEqual(closed.unread_since, list_records.NoTimestamp.UNSET)
        self.assertEqual(the_list.tag_counts(items), {flow: 2, build: 1})
        self.assertEqual(the_list.select_by_tags(items, (flow, build, flow)), [both, closed])
        self.assertEqual(the_list.select_by_tags(items, ()), items)
        self.assertEqual(self.command("tags"), (0, "build\t1\nreview flow\t2\n", ""))
        code, output, error = self.command("list", "--tag", "Review  Flow ", "--tag", "Build")
        self.assertEqual((code, error), (0, ""))
        self.assertIn(both.title, output)
        for title in (one.title, "No tags", closed.title):
            self.assertNotIn(title, output)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": BOB.current_session}):
            self.assertEqual(self.command("tags"), (0, "review flow\t1\n", ""))
            code, output, error = self.command("list", "--tag", "Review Flow", "--tag", "Build")
            self.assertEqual((code, error), (0, ""))
            self.assertNotIn(both.title, output)

    def test_producer_tags_only_its_own_items_under_the_write_lock(self) -> None:
        own = self.add(changes={"producer": OTHER.id})
        other = self.add(changes={"producer": BOB.id, "tags": (list_records.Tag("build"),)})
        path = list_records.folder(MORTY.id) / f"{other.id}.md"
        before = path.read_bytes(), path.stat().st_mtime_ns
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command("tag", "--id", own.id, "--add", " Build "), (0, "", ""))
            tagged = list_records.load(MORTY.id, own.id)
            self.assertEqual(tagged.tags, (list_records.Tag("build"),))
            self.assertEqual(tagged.log[-1].source, OTHER.name)
            self.assertEqual(self.command("tag", "--id", own.id, "--remove", "BUILD", "--source", "morty"), (0, "", ""))
            for option in ("--add", "--remove"):
                with self.subTest(option=option):
                    self.assertEqual(self.command("tag", "--id", other.id, option, "build"), (1, "", (
                        f"the_list: {other.id} is assigned to another producer. "
                        + "A producer can change only its own items.\n")))
        saved = list_records.load(MORTY.id, own.id)
        self.assertEqual(saved.tags, ())
        self.assertEqual(saved.log[-1].source, OTHER.name)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(self.command("tag", "--id", other.id, "--remove", "build", "--source", "morty"), (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, other.id).tags, ())

    def test_log_field_changes_replays_linked_delivery(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING})
        delivered = list_records.UnparkedForDelivery(list_records.LinkedChangeDelivered("sdlc/C1"))
        update = list_records.FieldChange("Updated", {"state": list_records.ItemState.DELIVERED, "next_step": "Read the page."})
        item = replace(item, log=(*item.log, list_records.ItemChange(START, delivered, "the List"),
                                  list_records.ItemChange(START, update, "morty")))
        self.assertEqual(list(the_list.log_field_changes(item))[-2:], [{}, {"next_step": "Read the page."}])

    def test_log_field_changes_shows_only_new_sentences_of_text_fields(self) -> None:
        item = self.add()
        steps = ("Ask a question. The repair is due about 06:15 EST.",
                 "Ask a question. The repair is due about 06:45 EST.",
                 "Ask a question.\nThe repair is due about 06:45 EST. Then press Works.",
                 "Ask a question.")
        for step in steps:
            _ = the_list.update(MORTY.id, item.id, {"next_step": step, "latest_status": "The repair is live."},
                                source="morty")
        shown = list(the_list.log_field_changes(list_records.load(MORTY.id, item.id)))[-len(steps):]
        self.assertEqual(shown, [
            {"next_step": steps[0], "latest_status": "The repair is live."},
            {"next_step": "The repair is due about 06:45 EST."},
            {"next_step": "Then press Works."},
            {"next_step": "Ask a question."},
        ])

    def test_log_field_changes_replays_legacy_reopened(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING})
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        _ = path.write_text(path.read_text().rstrip("\n")
            + '\n- 2026-11-16 18:10:00+00:00 Closed: Done. — nate\n'
            + '- 2026-11-16 18:20:00+00:00 Reopened — nate\n'
            + '- 2026-11-16 18:30:00+00:00 Updated state: "New"; next_step: "Read the page." — morty\n')
        restored = list_records.load(MORTY.id, item.id)
        self.assertEqual(list(the_list.log_field_changes(restored))[-1], {"next_step": "Read the page."})

    def test_log_field_changes_replays_the_saved_requester(self) -> None:
        saved_staff = staff.StaffId("01a19d07-c162-7b43-bb48-3ee6c913b3f0")
        for requester in (*list_records.RequestedBy, staff.StaffId("s123456789ab"), saved_staff):
            with self.subTest(requester=requester):
                item = the_list.add(MORTY.id, "Track the requester", owner=RUNNER.id, source="nate",
                                    requested_by=requester, changes={})
                _ = the_list.update(MORTY.id, item.id, {"requested_by": requester, "next_step": "Read the page."},
                                    source="morty")
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(saved.requested_by, requester)
                added, updated = the_list.log_field_changes(saved)
                self.assertEqual(added["requested_by"], requester)
                self.assertEqual(updated, {"next_step": "Read the page."})

    def test_log_field_changes_uses_defaults_for_fields_that_legacy_added_omits(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        header, marker, _ = path.read_text().partition("## Log\n\n")
        _ = path.write_text(header + marker
            + '- 2026-11-16 18:00:00+00:00 Added; title: "Deliver the page" — nate\n'
            + '- 2026-11-16 18:10:00+00:00 Updated evidence: "" — morty\n')
        added, updated = the_list.log_field_changes(list_records.load(MORTY.id, item.id))
        self.assertEqual(added, {"title": item.title})
        self.assertEqual(updated, {})

    def test_log_field_changes_shows_only_the_append_after_legacy_evidence_cleanup(self) -> None:
        item = self.add(changes={"evidence": "Keep this line.\nMigration copy."})
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        _ = path.write_text(path.read_text().rstrip("\n")
            + "\n- 2026-11-16 18:10:00+00:00 Removed the migration copy of checkins.json from Evidence — morty\n"
            + r'- 2026-11-16 18:20:00+00:00 Updated evidence: "Keep this line.\nAppended line." — morty' + "\n")
        changes = list(the_list.log_field_changes(list_records.load(MORTY.id, item.id)))
        self.assertEqual(changes[1:], [{}, {"evidence": "Appended line."}])

    def test_log_field_changes_shows_only_added_evidence_lines_in_order(self) -> None:
        item = self.add(changes={"evidence": "Keep this line.\nRemove this line."})
        _ = the_list.update(MORTY.id, item.id,
                            {"evidence": "First addition.\nKeep this line.\nSecond addition."}, source="morty")
        updated = the_list.update(MORTY.id, item.id, {"evidence": "Keep this line."}, source="morty")
        changes = list(the_list.log_field_changes(updated))
        self.assertEqual(changes[1:], [{"evidence": "First addition.\nSecond addition."}, {}])

    def test_log_field_changes_ignores_evidence_line_ending_changes(self) -> None:
        item = self.add(changes={"evidence": "First line.\r\nSecond line.\r\n"})
        _ = the_list.update(MORTY.id, item.id, {"evidence": "First line.\nSecond line.\n"}, source="morty")
        added, updated = the_list.log_field_changes(list_records.load(MORTY.id, item.id))
        self.assertEqual(added["evidence"], "First line.\r\nSecond line.\r\n")
        self.assertEqual(updated, {})

    def test_log_field_changes_shows_the_first_requester_after_legacy_added_omits_it(self) -> None:
        item = self.add(changes={"requested_by": OTHER.id})
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        header, marker, _ = path.read_text().partition("## Log\n\n")
        _ = path.write_text(header + marker
            + '- 2026-11-16 18:00:00+00:00 Added; title: "Deliver the page" — nate\n'
            + '- 2026-11-16 18:10:00+00:00 Updated requested_by: "nate" — morty\n'
            + '- 2026-11-16 18:20:00+00:00 Updated requested_by: "nate" — morty\n')
        changes = list(the_list.log_field_changes(list_records.load(MORTY.id, item.id)))
        self.assertEqual(changes[1:], [{"requested_by": list_records.RequestedBy.NATE}, {}])

    def test_an_old_record_that_names_its_producer_requester_is_refused_until_the_repair(self) -> None:
        # repair_list_requesters.py writes the staff ID into each old record one time before the merge.
        item = self.add(changes={"requested_by": OTHER.id})
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        text = path.read_text()
        self.assertIn(OTHER.id, text)
        _ = path.write_text(text.replace(OTHER.id, OTHER.name))
        with self.assertRaisesRegex(list_records.ListError, "invalid requester"):
            _ = list_records.load(MORTY.id, item.id)

    def test_commands_preserve_fields_text_and_history(self) -> None:
        content = "Use the result.\r\n\n\n## Latest status\n\nThis heading stays in the text.\n"
        result = self.command("add", "--item-type", "Task", "--title", 'The page: "List"', "--owner", RUNNER.id,
            "--number", "106", "--source", "nate", "--state", "Working", "--unit", "unit-board",
            "--next-check", "2026-11-16T19:00:00+00:00", "--eta", "Nov 16 15:00 EST",
            "--next-step", content, "--latest-status", content, "--evidence", content, "--done-when", content,
            "--requested-by", OTHER.id)
        self.assertEqual(result, (0, "L106\n", ""))
        item = list_records.load(MORTY.id, "L106")
        self.assertEqual((item.number, item.owner, item.unit, item.state, item.requested_by),
            (106, RUNNER.id, "unit-board", list_records.ItemState.WORKING, OTHER.id))
        self.assertEqual((item.next_step, item.latest_status, item.evidence, item.done_when), (content,) * 4)
        self.assertEqual((item.opened, item.updated, item.unread_since), (START,) * 3)
        self.assertIs(item.closed, list_records.NoTimestamp.UNSET)
        self.assertEqual(item.eta, START + timedelta(hours=2))
        path = list_records.folder(MORTY.id) / "L106.md"
        initial_log = item.log[0]
        self.assertEqual(initial_log.time, START)
        self.assertIn('"action": "Added"', path.read_text())
        self.assertNotIn("keeper:", path.read_text())
        self.assertEqual(initial_log.what, list_records.FieldChange("Added", {
            "title": item.title, "owner": RUNNER.id, "producer": MORTY.id, "state": list_records.ItemState.WORKING,
            "eta": item.eta, "next_step": content, "latest_status": content, "unit": "unit-board",
            "next_check": START + timedelta(hours=1), "done_when": content, "evidence": content,
            "requested_by": OTHER.id, "item_type": list_records.ItemType.TASK}))
        self.assertEqual(self.command("mark-read", "--id", item.id, "--source", "nate"), (0, "", ""))
        self.assertIs(list_records.load(MORTY.id, item.id).unread_since, list_records.NoTimestamp.UNSET)
        with patch.object(the_list, "now", return_value=START + timedelta(minutes=10)):
            self.assertEqual(self.command("update", "--id", item.id, "--state", "Delivered",
                                          "--source", "sdlc report")[0], 1)
            self.assertEqual(self.command("update", "--id", item.id, "--mark", "Needs me", "--eta",
                "No ETA yet", "--needs-me-sentence", "Review the page.", "--next-step", "Review the page.",
                "--latest-status", "The page is available.",
                "--source", "sdlc report"), (0, "", ""))
        item = list_records.load(MORTY.id, item.id)
        self.assertEqual((item.state, item.marks, item.eta, item.latest_status),
                         (list_records.ItemState.WORKING, {list_records.ItemMark.NEEDS_ME},
                          list_records.EtaStatus.NO_ETA_YET, "The page is available."))
        self.assertEqual(item.unread_since, START + timedelta(minutes=10))
        self.assertEqual([entry.source for entry in item.log], ["nate", "nate", "sdlc report"])
        self.assertEqual(item.log[-1].what, list_records.FieldChange("Updated", {
            "marks": frozenset({list_records.ItemMark.NEEDS_ME}), "eta": list_records.EtaStatus.NO_ETA_YET,
            "needs_me_sentence": "Review the page.", "next_step": "Review the page.",
            "latest_status": "The page is available."}))
        self.assertEqual(item.log[0], initial_log)
        self.assertEqual(item.next_step, "Review the page.")
        self.assertIn('"action": "Marked read"', path.read_text())
        self.assertEqual(item.log[1], list_records.ItemChange(START, list_records.MarkedRead(), "nate"))
        self.assertIn("| # | Owner | Producer | Item | State | Next step | ETA | Update |", self.command("list")[1])
        self.assertRegex(self.command("list")[1], r'\| 106 \| show \| morty \| The page: "List" \| Working · Needs me;')

    def test_page_read_logs_the_read_time_and_keeps_the_shown_reply_time(self) -> None:
        item = self.add()
        shown = the_list.PreparedReplyRead(START, True, False, lambda: None)
        read_at = START + timedelta(minutes=10)
        with patch.object(the_list, "now", return_value=read_at):
            read = the_list.mark_read_edit(MORTY.id, item.id, source="nate", update=the_list.ReadCurrentUpdate.CURRENT,
                                           page_request=the_list.NoPageRequest.ABSENT,
                                           prepare_reply_read=lambda _item: shown).item
        self.assertEqual(read.log[-1], list_records.ItemChange(read_at, list_records.MarkedRead(START), "nate"))
        self.assertIs(read.unread_since, list_records.NoTimestamp.UNSET)
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        self.assertIn(f'"through": "{START.isoformat()}"', path.read_text())
        self.assertEqual(list_records.load(MORTY.id, item.id), read)

    def test_add_and_update_check_visible_fields_before_writing(self) -> None:
        add = ("add", "--item-type", "Task", "--source", "morty", "--owner", RUNNER.id, "--title", "Keep the display usable")
        before = the_list.records(MORTY.id)
        code, _, errors = self.command(*add, "--next-step", "Read /tmp/proof.txt.", "--latest-status", "Saved at 9ab82dea.")
        self.assertEqual(code, 1)
        self.assertIn("omit-file-path: /tmp/proof.txt", errors)
        self.assertIn("omit-commit-hash: 9ab82dea", errors)
        self.assertIn("Revise the list field draft.", errors)
        self.assertEqual(the_list.records(MORTY.id), before)

        code, output, errors = self.command(*add, "--next-step", "Check both labels.")
        self.assertEqual(code, 0, errors)
        identity = output.strip()
        item = list_records.load(MORTY.id, identity)
        self.assertEqual(item.next_step, "Check both labels.")
        update = ("update", "--source", "morty", "--id", identity)
        code, _, errors = self.command(*update, "--add-evidence", "Read /tmp/screen.png.")
        self.assertEqual(code, 1)
        self.assertIn("omit-file-path: /tmp/screen.png", errors)
        self.assertEqual(list_records.load(MORTY.id, identity), item)

        code, _, errors = self.command(*update, "--description", "Read /tmp/proof.txt.")
        self.assertEqual(code, 1)
        self.assertIn("omit-file-path: /tmp/proof.txt", errors)
        self.assertEqual(list_records.load(MORTY.id, identity), item)

        code, _, errors = self.command(*update, "--add-evidence", "Both labels are visible.")
        self.assertEqual(code, 0, errors)
        self.assertEqual(list_records.load(MORTY.id, identity).evidence, "Both labels are visible.")

    def add_scheduled(self, start: str, *options: str) -> tuple[int, str, str]:
        return self.command("add", "--item-type", "Task", "--title", "Check the predictions", "--owner", RUNNER.id,
                            "--state", "scheduled", "--start", start, "--do", "Read the figures.\nSend the total.",
                            "--source", "nate", *options)

    def save_series_progress(self, identity: str, *, finished: range | frozenset[int]) -> None:
        store = record_store.NumberedRecords(MORTY.id, "list", "L", "list item", list_records.ListError)
        fields, body = store.read(identity)
        schedule = cast(dict[str, object], json.loads(fields["schedule"]))
        schedule["runs_used"] = len(finished)
        schedule["finished_runs"] = sorted(finished)
        fields["schedule"] = json.dumps(schedule)
        store.write(identity, fields, body)

    def test_scheduled_items_round_trip_and_list_their_next_run(self) -> None:
        start = "2026-11-30T09:00[America/Los_Angeles]"
        stamp = "2026-11-30T09:00:00-08:00[America/Los_Angeles]"
        draft = review_submissions.NewItemDraft(new_item_dialog.ScheduledDraftId("s1-" + "a" * 32), review_submissions.ListDraftClaim(
            "b" * 64, MORTY.id, "Assign to the runner.", ("Starts on Monday.", "Does not repeat"),
            (review_submissions.ListAssignmentNotice(RUNNER.id, "showrunner", "Read the figures.", "morty"),)))
        for options, detail, origin in (
            ((), "Does not repeat", review_submissions.NoNewItemDraft.ABSENT),
            (("--repeat", "RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH"), "Repeats: Every 2 weeks on Monday and Thursday",
             review_submissions.NoNewItemDraft.ABSENT),
            ((), "Does not repeat", draft),
        ):
            with self.subTest(detail=detail, origin=origin):
                if isinstance(origin, review_submissions.NewItemDraft):
                    start_time = datetime(2026, 11, 30, 9, tzinfo=ZoneInfo("America/Los_Angeles"))
                    chosen: list[int] = []
                    saved = the_list.add(MORTY.id, "Check the predictions", owner=RUNNER.id, source="nate",
                                         changes={"state": list_records.ItemState.SCHEDULED,
                                                  "schedule": list_records.ScheduledRun(start_time, "Read the figures.\nSend the total."),
                                                  "evidence": "Read the source report."},
                                         new_item_draft_id=origin, before_save=chosen.append)
                    self.assertEqual(chosen, [saved.number])
                    identity = saved.id
                else:
                    code, output, errors = self.add_scheduled(start, *options)
                    self.assertEqual((code, errors), (0, ""))
                    description, identity = output.splitlines()
                    self.assertEqual(description, detail)
                item = list_records.load(MORTY.id, identity)
                self.assertEqual(item.new_item_draft_id, origin)
                expected_requester = list_records.RequestedBy.NATE if isinstance(origin, review_submissions.NewItemDraft) else MORTY.id
                self.assertEqual(item.requested_by, expected_requester)
                schedule = item.schedule
                self.assertIs(item.state, list_records.ItemState.SCHEDULED)
                self.assertIs(item.parked_until, list_records.NoTimestamp.UNSET)
                if isinstance(schedule, list_records.ScheduledSeries):
                    run = schedule.first
                    self.assertEqual(schedule.rule.rrule, "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH")
                else:
                    assert isinstance(schedule, list_records.ScheduledRun)
                    run = schedule
                self.assertEqual(run.start.tzinfo, ZoneInfo("America/Los_Angeles"))
                self.assertEqual(run.words, "Read the figures.\nSend the total.")
                shown = self.command("list")[1]
                self.assertIn(f"Scheduled · Starts {stamp}", shown)
                if options:
                    self.assertIn(f"Every 2 weeks on Monday and Thursday · next {stamp}", shown)
                event = item.log[-1].what
                assert isinstance(event, list_records.FieldChange)
                self.assertEqual(event.fields.get("schedule"), schedule)
                page = list_page.render(self.root, include_counts=False).decode()
                self.assertIn("Check the predictions", page)
                if isinstance(origin, review_submissions.NewItemDraft):
                    self.assertEqual(item.evidence, "Read the source report.")
                    self.assertNotIn(origin.id.value, shown)
                    self.assertNotIn(origin.id.value, page)

        second = datetime(2026, 11, 30, 17, tzinfo=UTC) + timedelta(days=1)
        moved = second + timedelta(hours=1)
        third = second + timedelta(days=1)
        for label, finished, expected in (
            ("run 2 comes before a delayed run 1", frozenset[int](), ((2, second), (1, moved), (3, third))),
            ("finished run 2 leaves run 1 pending", frozenset({2}), ((1, moved), (3, third))),
            ("finishing both runs leaves run 3 pending", frozenset({1, 2}), ((3, third),)),
        ):
            with self.subTest(label=label):
                code, output, errors = self.add_scheduled((second - timedelta(days=1)).isoformat(), "--repeat", "FREQ=DAILY;COUNT=3")
                self.assertEqual((code, errors), (0, ""))
                identity = output.splitlines()[-1]
                self.assertEqual(self.command("update", "--id", identity, "--scope", "this", "--source", "nate",
                                              "--start", moved.isoformat()), (0, "Repeats: Daily for 3 runs\n", ""))
                series = list_records.load(MORTY.id, identity).schedule
                assert isinstance(series, list_records.ScheduledSeries)
                progress = series.finish_runs(finished)
                self.assertEqual(progress.runs_used, len(finished))
                self.assertEqual(progress.finished_runs, finished)
                self.save_series_progress(identity, finished=progress.finished_runs)
                saved = list_records.load(MORTY.id, identity).schedule
                self.assertEqual(saved, progress)
                assert isinstance(saved, list_records.ScheduledSeries)
                self.assertEqual(tuple((run.number, run.run.start) for run in saved.runs()),
                                 expected)
                rows = self.command("list")[1].splitlines()
                row = next(line for line in rows if line.startswith(f"| {identity.removeprefix('L')} |"))
                self.assertIn(f"· next {expected[0][1].isoformat()}", row)

        settings = self.list_config.read_text()
        for label, offset, old_cursor, expected_finished in (
            ("6de0503120 split", 1, {}, frozenset({1})),
            ("9eb8ed1201 cursor", 0, {"runs_used": 2}, frozenset({1})),
        ):
            with self.subTest(label=label):
                _ = self.list_config.write_text(settings.replace("series_run_limit=730", "series_run_limit=4"))
                code, output, errors = self.add_scheduled(start, "--repeat", "FREQ=DAILY;COUNT=4")
                self.assertEqual((code, errors), (0, ""))
                identity = output.splitlines()[-1]
                store = record_store.NumberedRecords(MORTY.id, "list", "L", "list item", list_records.ListError)
                fields, body = store.read(identity)
                legacy = {"start": stamp, "do": "Check the figures.", "repeat": "FREQ=DAILY;COUNT=4",
                          "runs_before": offset, "exceptions": [{"number": 2, "removed": True}], **old_cursor}
                current = fields["schedule"]
                fields["schedule"] = json.dumps(legacy)
                body = body.replace('"schedule": ' + current, '"schedule": ' + fields["schedule"])
                store.write(identity, fields, body)
                saved = list_records.load(MORTY.id, identity)
                series = saved.schedule
                assert isinstance(series, list_records.ScheduledSeries)
                self.assertEqual((series.finished_runs, series.skipped_runs, series.runs_used),
                                 (expected_finished, frozenset({2}), 2))
                self.assertEqual(series.run_number_offset, offset)
                event = saved.log[-1].what
                assert isinstance(event, list_records.FieldChange)
                self.assertEqual(event.fields.get("schedule"), series)
                self.assertEqual(series.run_allowance, 4)
                _ = the_list.update(MORTY.id, identity, {"title": "Check the totals"}, source="nate")
                _ = self.list_config.write_text(settings.replace("series_run_limit=730", "series_run_limit=2"))
                migrated = list_records.load(MORTY.id, identity)
                self.assertEqual(migrated.schedule, series)
                self.assertEqual(migrated.log[-2], saved.log[-1])

        parked = self.add("A parked item")
        _ = the_list.park(MORTY.id, parked.id, START + timedelta(days=1), source="nate")
        self.assertEqual(self.command("update", "--id", parked.id, "--state", "Scheduled", "--start", start,
                                     "--do", "Check the total.", "--source", "nate"), (0, "Does not repeat\n", ""))
        saved = list_records.load(MORTY.id, parked.id)
        self.assertEqual(saved.parked_until, list_records.NoTimestamp.UNSET)
        self.assertEqual(saved.schedule, list_records.ScheduledRun(
            datetime(2026, 11, 30, 9, tzinfo=ZoneInfo("America/Los_Angeles")), "Check the total."))

    @contextmanager
    def scheduled_case(self, case: str, config: str, sender_code: str) -> Generator[tuple[Path, Path, Path]]:
        root = self.root / case
        list_config = root / self.list_config.relative_to(self.root)
        list_config.parent.mkdir(parents=True)
        _ = shutil.copyfile(self.list_config.with_name("console.conf"), list_config.with_name("console.conf"))
        _ = list_config.write_text(config)
        # The case HOME needs the console file that names the List producer.
        console = self.list_config.with_name("console.conf")
        _ = list_config.with_name(console.name).write_bytes(console.read_bytes())
        sender = root / "send.py"
        sent = root / "sent.jsonl"
        attempted = root / "attempted.jsonl"
        _ = sender.write_text(sender_code)
        _ = sent.write_text("")
        _ = attempted.write_text("")
        with (patch.dict(os.environ, {"HOME": str(root), "SHOWRUNNER_STATE_DIR": str(root / "state")}),
              patch.object(self, "list_config", list_config),
              patch.object(session_send, "SEND_SCRIPT", sender),
              nullcontext() if case in PROCESS_SENDER_CASES else scheduled_sender_in_process(sender)):
            yield sender, sent, attempted

    def test_scheduled_run_cycle(self) -> None:
        sender_code = r"""from pathlib import Path
import json
import os
import subprocess
import sys
import time

args = [*sys.argv[1:], "--text", sys.stdin.read()]
log = Path(__file__).with_name("sent.jsonl")
attempted = log.with_name("attempted.jsonl")
key = args[args.index("--key") + 1]
to = args[args.index("--to") + 1]
text = args[args.index("--text") + 1]
with attempted.open("a") as stream:
    stream.write(json.dumps(args) + "\n")
if ("Slow notice" in text or "Accepted notice" in text) and key.endswith(":owner_start"):
    lock = log.with_name("sender-child.lock")
    program = (
        "import fcntl, sys, time\n"
        "with open(sys.argv[1], 'w') as lock:\n"
        "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "    print('ready', flush=True)\n"
        "    time.sleep(10)\n"
    )
    command = [sys.executable, "-c", program, str(lock)]
    child = subprocess.Popen(command, stdout=subprocess.PIPE,
                             start_new_session=os.environ.get("SEND_REPEAT_NOTICE_JOB") != "1")
    assert child.stdout.readline() == b"ready\n"
    child.stdout.close()
    if "Slow notice" in text:
        child.wait()
if ("Orphan sender" in text or "Exited sender" in text) and key.endswith(":owner_start"):
    program = (
        "import os, signal, socket, sys\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "with socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=8) as connection:\n"
        "    connection.sendall(b'R')\n"
        "    if connection.recv(1) == b'X':\n"
        "        print('release', flush=True)\n"
        "        os.close(1)\n"
        "        connection.recv(1)\n"
    )
    command = [sys.executable, "-c", program, os.environ["SCHEDFIRE_TEST_READY_PORT"]]
    if "Exited sender" in text:
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert child.stdout.readline() == b"release\n"
        child.stdout.close()
    else:
        with subprocess.Popen(command, stdout=subprocess.DEVNULL) as child:
            child.wait()
rows = log.read_text().splitlines() if log.exists() else []
if any(key in json.loads(row) for row in rows):
    print("SKIPPED: key already accepted")
    sys.exit(0)
with log.open("a") as stream:
    stream.write(json.dumps(args) + "\n")
if "Lose receipt" in text and key.endswith(":producer_start"):
    sys.exit(3)
if to == "user":
    print("KEPT: held during silence")
else:
    print("SENT: delivered")
"""
        cases = (
            ("confirmed", "", 730, 0, RUNNER),
            ("timeout", "", 730, 0, MORTY),
            ("count", "FREQ=DAILY;COUNT=2", 730, 0, MORTY),
            ("until", "FREQ=DAILY;UNTIL=20261117T180000Z", 730, 0, RUNNER),
            ("cap", "FREQ=DAILY", 2, 0, RUNNER),
            ("missed", "FREQ=DAILY;COUNT=4", 730, 2, RUNNER),
            ("Lose receipt", "", 730, 0, RUNNER),
            ("owner changed", "", 730, 0, RUNNER),
        )
        config = self.list_config.read_text().replace("confirm_wait_minutes=15", "confirm_wait_minutes=2")
        with (patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(sys, "platform", "linux")):
            for case, rule, limit, missed_days, caller in cases:
                settings = config.replace("series_run_limit=730", f"series_run_limit={limit}")
                with self.subTest(case=case), self.scheduled_case(case, settings, sender_code) as (_, sent, attempted):
                    scheduled = list_records.ScheduledRun(START, "Compare the account predictions.")
                    schedule = list_records.ScheduledSeries(scheduled, repeat_rule.parse(rule), limit) if rule else scheduled
                    item = self.add(case, changes={"state": list_records.ItemState.SCHEDULED,
                                                   "schedule": schedule, "producer": BOB.id})
                    if case == "cap":
                        _ = self.list_config.write_text(config.replace("series_run_limit=730", "series_run_limit=1"))
                    due = START + timedelta(days=missed_days)
                    tick = due + timedelta(minutes=1) if missed_days else due
                    if case in {"confirmed", "cap"}:
                        path = list_records.folder(MORTY.id) / f"{item.id}.md"
                        _ = path.write_text("".join(line for line in path.read_text().splitlines(keepends=True)
                                                    if not line.startswith("scheduled_check:")))
                    with (patch.object(the_list, "now", return_value=START - timedelta(seconds=1)),
                          patch.object(list_records, "load", side_effect=AssertionError("the future record was loaded"))):
                        the_list.fire_scheduled(UPKEEP_INTERVAL)
                    self.assertEqual(sent.read_text(), "")
                    extra_logs = missed_days + int(case == "Lose receipt")
                    with patch.object(the_list, "now", return_value=tick), redirect_stderr(io.StringIO()):
                        with fixed_scheduled_clock():
                            the_list.fire_scheduled(UPKEEP_INTERVAL)
                        working = list_records.load(MORTY.id, item.id)
                        self.assertIs(working.state, list_records.ItemState.WORKING)
                        self.assertEqual(len(working.log), len(item.log) + 1 + extra_logs)
                        self.assertIn("Instruction sent", str(working.log[len(item.log) + missed_days].what))
                        if missed_days:
                            expected = [f"Scheduled run due {(START + timedelta(days=day)).isoformat()}. Missed."
                                        for day in range(missed_days)]
                            self.assertEqual([entry.what for entry in working.log[len(item.log):-1]], expected)
                        starts = [cast(list[str], json.loads(row)) for row in sent.read_text().splitlines()]
                        self.assertEqual([args[args.index("--to") + 1] for args in starts],
                                         [f"staff:{RUNNER.id}", f"staff:{BOB.id}"])
                        for args in starts:
                            message = args[args.index("--text") + 1]
                            self.assertIn(f"Scheduled List item {item.number} starts now: {case}", message)
                            self.assertIn(scheduled.words, message)
                            self.assertIn(due.isoformat(), message)
                        self.assertEqual(len(working.run_deliveries), 1)
                        run_key = working.run_deliveries[0].key
                        if case == "Lose receipt":
                            the_list.fire_scheduled(UPKEEP_INTERVAL)
                            sends = [cast(list[str], json.loads(row)) for row in attempted.read_text().splitlines()]
                            self.assertEqual(sends, starts)
                            self.assertIn("Delivery uncertain for producer start", str(working.log[-1].what))
                            self.assertEqual(list_records.load(MORTY.id, item.id).log, working.log)
                        if case == "owner changed":
                            _ = the_list.update(MORTY.id, item.id, {"owner": OTHER.id}, source="nate")
                            extra_logs += 1
                            with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": OTHER.current_session}):
                                code, _, error = self.command("confirm", "--id", item.id, "--run", run_key)
                            self.assertEqual(code, 1)
                            self.assertIn("only the owner or the List producer", error)
                        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": BOB.current_session}):
                            code, _, error = self.command("confirm", "--id", item.id)
                        self.assertEqual(code, 1)
                        self.assertIn("only the owner or the List producer", error)
                        if case != "timeout":
                            with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller.current_session}):
                                result = self.command("confirm", "--id", item.id, "--run", run_key)
                            self.assertEqual(result, (0, f"confirmed {item.id}\n", ""))
                    with patch.object(the_list, "now", return_value=tick + timedelta(minutes=2, seconds=-1)):
                        the_list.fire_scheduled(UPKEEP_INTERVAL)
                    self.assertEqual(len(sent.read_text().splitlines()), 2)
                    with patch.object(the_list, "now", return_value=tick + timedelta(minutes=2)):
                        if case == "timeout":
                            code, _, error = self.command("confirm", "--id", item.id)
                            self.assertEqual(code, 1)
                            self.assertIn("the confirmation time has passed", error)
                        the_list.fire_scheduled(UPKEEP_INTERVAL)
                        the_list.fire_scheduled(UPKEEP_INTERVAL)
                    changed = list_records.load(MORTY.id, item.id)
                    self.assertEqual(len(changed.log), len(item.log) + 1 + extra_logs)
                    result_entry = changed.log[len(item.log) + missed_days]
                    rows = [cast(list[str], json.loads(row)) for row in sent.read_text().splitlines()]
                    if case == "timeout":
                        self.assertIn("No confirmation", str(result_entry.what))
                        self.assertEqual([args[args.index("--to") + 1] for args in rows],
                                         [f"staff:{RUNNER.id}", f"staff:{BOB.id}", f"staff:{BOB.id}"])
                        self.assertIn("has no confirmation", rows[2][rows[2].index("--text") + 1])
                        self.assertEqual(["--urgent" in args for args in rows], [True, False, False])
                    else:
                        self.assertIn("Confirmed", str(result_entry.what))
                        self.assertEqual(rows, starts)
                    if rule:
                        self.assertIs(changed.state, list_records.ItemState.SCHEDULED)
                        next_time = due + timedelta(days=1)
                        self.assertIn(f"next {next_time.isoformat()}", the_list.table(MORTY.id))
                        with patch.object(the_list, "now", return_value=next_time), fixed_scheduled_clock():
                            the_list.fire_scheduled(UPKEEP_INTERVAL)
                            code, _, error = self.command("confirm", "--id", item.id, "--run", run_key)
                            self.assertEqual(code, 1)
                            self.assertIn("no matching scheduled run", error)
                            self.assertEqual(self.command("confirm", "--id", item.id),
                                             (0, f"confirmed {item.id}\n", ""))
                        changed = list_records.load(MORTY.id, item.id)
                        self.assertEqual(len(changed.log), len(item.log) + 2 + extra_logs)
                        self.assertIn(next_time.isoformat(), str(changed.log[-1].what))
                        self.assertEqual(len(sent.read_text().splitlines()), 4)
                        with (patch.object(the_list, "now", return_value=next_time + timedelta(days=1)),
                              fixed_scheduled_clock()):
                            the_list.fire_scheduled(UPKEEP_INTERVAL)
                        self.assertEqual(len(sent.read_text().splitlines()), 4)
                    self.assertIs(changed.state, list_records.ItemState.WORKING)
                    self.assertIs(changed.schedule, list_records.NoSchedule.UNSET)

            for case in ("interrupted owner", "slow notice", "accepted notice", "scan resume", "overlapping runs",
                         "same check", "state changed", "all confirmations", "pending instruction",
                         "reopened", "capture allocation fails", "Mac", "orphan sender", "exited sender"):
                with self.subTest(case=case), self.scheduled_case(case, config, sender_code) as (sender, sent, attempted):
                    match case:
                        case "interrupted owner":
                            self.check_scheduled_instruction_interrupt(attempted)
                        case "slow notice" | "accepted notice":
                            self.check_slow_scheduled_notice(sent, attempted, accepted=case == "accepted notice")
                        case "scan resume":
                            self.check_scheduled_scan_resumes(sent)
                        case "overlapping runs" | "same check" | "state changed":
                            self.check_overlapping_scheduled_runs(sent, attempted, case)
                        case "all confirmations" | "pending instruction":
                            self.check_manual_run_settlement(attempted, pending_instruction=case == "pending instruction")
                        case "reopened":
                            self.check_reopened_run_settlement(attempted)
                        case "capture allocation fails":
                            self.check_scheduled_capture_failure(sent, attempted)
                        case "Mac":
                            self.check_mac_scheduled_run(attempted)
                        case "orphan sender" | "exited sender":
                            self.check_scheduled_sender_stops_after_upkeep_dies(sender, sender_exits=case == "exited sender")

    def test_timeout_tells_only_the_producer_and_older_phone_notices_stay_unsent(self) -> None:
        schedule = list_records.ScheduledRun(START, "Check the figures.")
        older_timeouts = cast(tuple[list_records.RunNotice, ...], getattr(list_records, "_OLDER_TIMEOUT_NOTICES"))
        sends: list[list_records.RunNotice] = []
        with (fixed_scheduled_clock(), patch.object(remote, "local_machine", return_value="natedev"),
              accept_scheduled_sends(lambda _identity, notice: sends.append(notice))):
            # A run saved before the change still holds the phone notice; the List must not send it.
            for timeouts in (None, older_timeouts):
                with self.subTest(older=timeouts is not None):
                    sends.clear()
                    item = self.add(f"No answer {len(older_timeouts) if timeouts else 1}", changes={
                        "state": list_records.ItemState.SCHEDULED, "schedule": schedule, "producer": BOB.id})
                    with patch.object(the_list, "now", return_value=START):
                        the_list.fire_scheduled(UPKEEP_INTERVAL)
                    with (patch.object(the_list, "now", return_value=START + timedelta(hours=1)),
                          patch.object(list_records, "TIMEOUT_NOTICES", timeouts or ())
                          if timeouts else nullcontext()):
                        the_list.fire_scheduled(UPKEEP_INTERVAL)
                    saved = list_records.load(MORTY.id, item.id)
                    self.assertEqual(sends, [list_records.RunNotice.OWNER_START, list_records.RunNotice.PRODUCER_START,
                                             list_records.RunNotice.PRODUCER_TIMEOUT])
                    self.assertEqual(saved.run_deliveries, ())
                    self.assertIn("No confirmation", "\n".join(str(entry.what) for entry in saved.log))

    def test_upkeep_starts_one_scheduled_unit_with_the_full_send_budget(self) -> None:
        def ran(code: int, error: str = "") -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess([], code, "", error)

        with patch.object(remote, "local_machine", return_value="mac"), patch.object(subprocess, "run") as run:
            the_list.start_scheduled_job(UPKEEP_INTERVAL)
        run.assert_not_called()
        with (patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(subprocess, "run", return_value=ran(0)) as run):
            the_list.start_scheduled_job(UPKEEP_INTERVAL)
        command = cast(list[str], run.call_args.args[0])
        self.assertEqual(command[:5], ["systemd-run", "--user", "--collect", "--quiet",
                                       f"--unit={the_list.SCHEDULED_JOB_UNIT}"])
        self.assertEqual(command[-3:], ["fire-scheduled", "--interval-seconds", "120.0"])
        limit = int(next(part for part in command if part.startswith("--property=RuntimeMaxSec=")).split("=")[-1])
        self.assertGreater(limit, 4 * scheduled_send_seconds())
        for active, raised in ((0, False), (3, True)):
            with (self.subTest(active=active), patch.object(remote, "local_machine", return_value="natedev"),
                  patch.object(subprocess, "run", side_effect=[ran(1, "unit exists"), ran(active)])):
                if raised:
                    with self.assertRaisesRegex(list_records.ListError, "unit exists"):
                        the_list.start_scheduled_job(UPKEEP_INTERVAL)
                else:
                    the_list.start_scheduled_job(UPKEEP_INTERVAL)
        with patch.object(the_list, "fire_scheduled") as fire:
            self.assertEqual(self.command("fire-scheduled", "--interval-seconds", "120"), (0, "", ""))
        fire.assert_called_once_with(UPKEEP_INTERVAL)

    def test_slow_owner_leaves_producer_notice_ready_for_the_next_pass(self) -> None:
        schedule = list_records.ScheduledRun(START, "Check the figures.")
        item = self.add("Slow owner", changes={"state": list_records.ItemState.SCHEDULED,
                                              "schedule": schedule, "producer": BOB.id})
        clock = Mock(return_value=0.0)
        sends: list[list_records.RunNotice] = []
        owner = list_records.RunNotice.OWNER_START
        producer = list_records.RunNotice.PRODUCER_START

        def record(_identity: str, notice: list_records.RunNotice) -> None:
            sends.append(notice)
            if notice is owner:
                clock.return_value = scheduled_send_seconds()

        with (patch.object(time, "monotonic", clock), patch.object(the_list, "monotonic", clock),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(the_list, "TemporaryFile", wraps=tempfile.TemporaryFile) as capture,
              accept_scheduled_sends(record)):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual(sends, [owner])
            self.assertEqual(capture.call_count, 3)
            self.assertEqual(saved.run_deliveries[0].notices, (
                list_records.ScheduledNotice(owner, list_records.NoticeState.ACCEPTED),
                list_records.ScheduledNotice(producer, list_records.NoticeState.READY),
            ))
            self.assertNotIn("Delivery uncertain", "\n".join(str(entry.what) for entry in saved.log))

            the_list.fire_scheduled(UPKEEP_INTERVAL)
            self.assertEqual(sends, [owner, producer])
            self.assertEqual(list_records.load(MORTY.id, item.id).run_deliveries[0].notices, (
                list_records.ScheduledNotice(owner, list_records.NoticeState.ACCEPTED),
                list_records.ScheduledNotice(producer, list_records.NoticeState.ACCEPTED),
            ))

    def test_an_owner_start_without_proof_of_arrival_stays_uncertain_and_gets_no_second_send(self) -> None:
        schedule = list_records.ScheduledRun(START, "Check the figures.")
        owner, producer = list_records.RunNotice.OWNER_START, list_records.RunNotice.PRODUCER_START
        for result in (SAVED, SUBMITTED):
            with self.subTest(text=result.text):
                item = self.add(result.text.partition("\n")[0], changes={"state": list_records.ItemState.SCHEDULED, "schedule": schedule})
                sends: list[list_records.RunNotice] = []

                def record(_identity: str, notice: list_records.RunNotice, sends: list[list_records.RunNotice] = sends) -> None:
                    sends.append(notice)

                with (fixed_scheduled_clock(), patch.object(remote, "local_machine", return_value="natedev"),
                      accept_scheduled_sends(record, reply=result.text)):
                    for _ in range(3):
                        the_list.fire_scheduled(UPKEEP_INTERVAL)
                self.assertEqual(sends, [owner, producer])
                self.assertEqual(list_records.load(MORTY.id, item.id).run_deliveries[0].notices, (
                    list_records.ScheduledNotice(owner, list_records.NoticeState.UNCERTAIN),
                    list_records.ScheduledNotice(producer, list_records.NoticeState.ACCEPTED)))

    def test_short_upkeep_budget_sends_one_notice_per_item_on_each_pass(self) -> None:
        schedule = list_records.ScheduledRun(START, "Check the figures.")
        changes: the_list.ItemChanges = {"state": list_records.ItemState.SCHEDULED, "schedule": schedule}
        first = self.add("First", changes=changes)
        second = self.add("Second", changes=changes)
        owner, producer = list_records.RunNotice.OWNER_START, list_records.RunNotice.PRODUCER_START
        sends: list[tuple[str, list_records.RunNotice]] = []
        budget = scheduled_send_seconds() / 2

        def record(identity: str, notice: list_records.RunNotice) -> None:
            sends.append((identity, notice))

        with (fixed_scheduled_clock(),
              patch.object(remote, "local_machine", return_value="natedev"),
              accept_scheduled_sends(record),
              operation_deadline.within(budget)):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
            self.assertEqual(sends, [(first.id, owner), (second.id, owner)])
            the_list.fire_scheduled(UPKEEP_INTERVAL)
        self.assertEqual(sends, [(first.id, owner), (second.id, owner),
                                 (second.id, producer), (first.id, producer)])
        for item in (first, second):
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual(saved.run_deliveries[0].notices, (
                list_records.ScheduledNotice(owner, list_records.NoticeState.ACCEPTED),
                list_records.ScheduledNotice(producer, list_records.NoticeState.ACCEPTED),
            ))

    def test_an_owner_who_is_the_producer_gets_one_start_message(self) -> None:
        schedule = list_records.ScheduledRun(START, "Check the figures.")
        item = self.add("One person", changes={"state": list_records.ItemState.SCHEDULED, "schedule": schedule,
                                               "owner": MORTY.id, "producer": MORTY.id})
        start, timeout = list_records.RunNotice.OWNER_START, list_records.RunNotice.PRODUCER_TIMEOUT
        sends: list[list_records.RunNotice] = []
        with (fixed_scheduled_clock(), patch.object(remote, "local_machine", return_value="natedev"),
              accept_scheduled_sends(lambda _identity, notice: sends.append(notice))):
            for _ in range(2):
                the_list.fire_scheduled(UPKEEP_INTERVAL)
            self.assertEqual(sends, [start])
            started = list_records.load(MORTY.id, item.id)
            run = started.run_deliveries[0]
            self.assertEqual(run.notices, (list_records.ScheduledNotice(start, list_records.NoticeState.ACCEPTED),))
            older = replace(run, notices=(*run.notices, list_records.ScheduledNotice(list_records.RunNotice.PRODUCER_START)))
            list_records.validate_item(replace(started, run_deliveries=(older,)))
            with self.assertRaisesRegex(list_records.ListError, "invalid scheduled run delivery"):
                list_records.validate_item(replace(started, run_deliveries=(replace(run, producer=BOB.id),)))
            with patch.object(the_list, "now", return_value=START + timedelta(hours=1)):
                the_list.fire_scheduled(UPKEEP_INTERVAL)
        self.assertEqual(sends, [start, timeout])

    def test_deadline_before_sender_start_restores_ready(self) -> None:
        schedule = list_records.ScheduledRun(START, "Check the figures.")
        item = self.add("Restore ready", changes={"state": list_records.ItemState.SCHEDULED, "schedule": schedule})
        clock = Mock(return_value=0.0)
        owner, producer = list_records.RunNotice.OWNER_START, list_records.RunNotice.PRODUCER_START

        def expire(*_args: object) -> tuple[list[str], str]:
            delivery = list_records.load(MORTY.id, item.id).run_deliveries[0]
            self.assertEqual(delivery.notices[0], list_records.ScheduledNotice(owner, list_records.NoticeState.SENDING))
            clock.return_value = scheduled_send_seconds() * cast(float, getattr(the_list, "_SCHEDULED_ITEM_SENDS"))
            return ["unused"], "unused"

        with (patch.object(time, "monotonic", clock), patch.object(the_list, "monotonic", clock),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(the_list, "_scheduled_notice_command", side_effect=expire),
              patch.object(subprocess, "Popen", side_effect=AssertionError("The sender must stay stopped.")) as popen):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
        popen.assert_not_called()
        saved = list_records.load(MORTY.id, item.id)
        delivery = saved.run_deliveries[0]
        self.assertIs(delivery.confirmation, list_records.AwaitingInstruction.OWNER)
        self.assertEqual(delivery.notices, (list_records.ScheduledNotice(owner), list_records.ScheduledNotice(producer)))
        self.assertNotIn("Delivery uncertain", "\n".join(str(entry.what) for entry in saved.log))

    def test_later_notice_with_short_budget_at_launch_stays_ready(self) -> None:
        schedule = list_records.ScheduledRun(START, "Check the figures.")
        item = self.add("Slow preparation", changes={"state": list_records.ItemState.SCHEDULED, "schedule": schedule})
        clock = Mock(return_value=0.0)
        owner, producer = list_records.RunNotice.OWNER_START, list_records.RunNotice.PRODUCER_START
        send_budget = scheduled_send_seconds()
        item_budget = scheduled_send_seconds() * cast(float, getattr(the_list, "_SCHEDULED_ITEM_SENDS"))
        prepared: list[list_records.RunNotice] = []
        sends: list[list_records.RunNotice] = []

        def command(identity: str, delivery: list_records.RunDelivery, notice: list_records.RunNotice) -> tuple[list[str], str]:
            prepared.append(notice)
            if notice is producer:
                saved = list_records.load(MORTY.id, identity).run_deliveries[0]
                self.assertIn(list_records.ScheduledNotice(producer, list_records.NoticeState.SENDING), saved.notices)
                self.assertGreaterEqual(operation_deadline.remaining(), send_budget)
                clock.return_value = item_budget - send_budget / 2
            return ["--key", f"list-run:{identity}:{delivery.key}:{notice.name.lower()}"], "The item starts now."

        with (patch.object(time, "monotonic", clock), patch.object(the_list, "monotonic", clock),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(the_list, "_scheduled_notice_command", side_effect=command),
              accept_scheduled_sends(lambda _identity, notice: sends.append(notice))):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
        self.assertEqual(prepared, [owner, producer])
        self.assertEqual(sends, [owner])
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.run_deliveries[0].notices, (
            list_records.ScheduledNotice(owner, list_records.NoticeState.ACCEPTED),
            list_records.ScheduledNotice(producer, list_records.NoticeState.READY),
        ))
        self.assertNotIn("Delivery uncertain", "\n".join(str(entry.what) for entry in saved.log))

    def check_scheduled_instruction_interrupt(self, attempted: Path) -> None:
        schedule = list_records.ScheduledRun(START, "Check the figures.")
        item = self.add("Interrupted", changes={"state": list_records.ItemState.SCHEDULED, "schedule": schedule})
        with (patch.object(the_list, "_send_scheduled_notice", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
        interrupted = list_records.load(MORTY.id, item.id)
        active = interrupted.run_deliveries[0]
        self.assertEqual(active.notices[0], list_records.ScheduledNotice(list_records.RunNotice.OWNER_START,
                                                                    list_records.NoticeState.SENDING))
        code, _, error = self.command("confirm", "--id", item.id)
        self.assertEqual(code, 1)
        self.assertIn("waiting for its owner instruction", error)
        recovered_at = START + timedelta(minutes=3)
        with patch.object(the_list, "now", return_value=recovered_at):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
            the_list.fire_scheduled(UPKEEP_INTERVAL)
        recovered = list_records.load(MORTY.id, item.id)
        self.assertEqual(recovered.run_deliveries[0].confirmation,
                         list_records.AwaitingConfirmation(recovered_at + timedelta(minutes=2)))
        self.assertEqual([entry.what for entry in recovered.log[len(item.log):]],
                         [f"Scheduled run due {START.isoformat()}. Instruction uncertain. Waiting for confirmation.",
                          f"Scheduled run due {START.isoformat()}. Delivery uncertain for owner start."])
        rows = [cast(list[str], json.loads(row)) for row in attempted.read_text().splitlines()]
        self.assertEqual([args[args.index("--key") + 1].split(":")[-1] for args in rows], ["producer_start"])
        with patch.object(the_list, "now", return_value=recovered_at + timedelta(minutes=2)):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
            the_list.fire_scheduled(UPKEEP_INTERVAL)
        rows = [cast(list[str], json.loads(row)) for row in attempted.read_text().splitlines()]
        self.assertEqual([args[args.index("--key") + 1].split(":")[-1] for args in rows],
                         ["producer_start", "producer_timeout"])

    def check_slow_scheduled_notice(self, sent: Path, attempted: Path, *, accepted: bool) -> None:
        # One command argument cannot hold these words.
        schedule = list_records.ScheduledRun(START, "Check the figures. " + "w" * 200_000)
        changes: the_list.ItemChanges = {"state": list_records.ItemState.SCHEDULED, "schedule": schedule}
        slow = self.add("Accepted notice" if accepted else "Slow notice", changes=changes)
        later = self.add("Later item", changes=changes)
        # A short send budget makes the slow sender time out.
        with (fixed_scheduled_clock(), patch.object(the_list, "_scheduled_send_seconds", return_value=SHORT_SEND_SECONDS),
              redirect_stderr(io.StringIO()) as errors):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
        self.assertIn("timed out", errors.getvalue())
        with sent.with_name("sender-child.lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rows = [cast(list[str], json.loads(row)) for row in sent.read_text().splitlines()]
        self.assertEqual(sum(later.title in args[args.index("--text") + 1] for args in rows), 2)
        self.assertTrue(all(schedule.words in args[args.index("--text") + 1] for args in rows))
        done = list_records.load(MORTY.id, slow.id)
        if accepted:
            self.assertIn("sender group timed out after the sender exited", errors.getvalue())
            run = done.run_deliveries[0]
            self.assertEqual(run.notices[0], list_records.ScheduledNotice(list_records.RunNotice.OWNER_START,
                                                                     list_records.NoticeState.ACCEPTED))
            self.assertEqual(done.log[run.log_index].what,
                             f"Scheduled run due {START.isoformat()}. Instruction sent. Waiting for confirmation.")
            self.assertNotIn("Delivery uncertain", "\n".join(str(entry.what) for entry in done.log))
        else:
            self.assertIn("Delivery uncertain for owner start", str(done.log[-1].what))
        for item in (slow, later):
            self.assertEqual(self.command("confirm", "--id", item.id), (0, f"confirmed {item.id}\n", ""))
        the_list.fire_scheduled(UPKEEP_INTERVAL)
        rows = [cast(list[str], json.loads(row)) for row in attempted.read_text().splitlines()]
        self.assertEqual(sum(slow.title in args[args.index("--text") + 1] and args[args.index("--key") + 1].endswith(":owner_start")
                             for args in rows), 1)

    def check_scheduled_sender_stops_after_upkeep_dies(self, sender: Path, *, sender_exits: bool) -> None:
        schedule = list_records.ScheduledRun(START, "Check the figures.")
        title = "Exited sender" if sender_exits else "Orphan sender"
        _ = self.add(title, changes={"state": list_records.ItemState.SCHEDULED, "schedule": schedule})
        program = """import sys
from datetime import datetime, timedelta
from pathlib import Path
from scripts.agents import remote
from scripts.message import session_send
from scripts.production import the_list

session_send.SEND_SCRIPT = Path(sys.argv[1])
the_list.now = lambda: datetime.fromisoformat(sys.argv[2])
remote.local_machine = lambda: "natedev"
setattr(the_list, "_scheduled_send_seconds", lambda: float(sys.argv[3]))
the_list.fire_scheduled(timedelta(minutes=2))
"""
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            # Three Python processes start before the sender connects. A loaded test machine can need more than 5 s.
            listener.settimeout(30)
            address = cast(tuple[str, int], listener.getsockname())
            env = {**os.environ, "SCHEDFIRE_TEST_READY_PORT": str(address[1])}
            with subprocess.Popen([sys.executable, "-c", program, str(sender), START.isoformat(), str(SHORT_SEND_SECONDS)],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as upkeep:
                try:
                    connection = listener.accept()[0]
                    with connection:
                        connection.settimeout(5)
                        self.assertEqual(connection.recv(1), b"R")
                        upkeep.kill()
                        if sender_exits:
                            _ = upkeep.wait(timeout=5)
                            connection.sendall(b"X")
                        self.assertEqual(connection.recv(1), b"")
                finally:
                    upkeep.kill()

    def check_scheduled_scan_resumes(self, sent: Path) -> None:
        schedule = list_records.ScheduledRun(START, "Read the figures.")
        changes: the_list.ItemChanges = {"state": list_records.ItemState.SCHEDULED, "schedule": schedule}
        slow = self.add("Scan resume", changes=changes)
        later = self.add("Later scan item", changes=changes)
        clock = Mock(return_value=0.0)

        def timeout_sender(*_args: object, **_kwargs: object) -> None:
            clock.return_value = scheduled_send_seconds() * cast(float, getattr(the_list, "_SCHEDULED_CHECK_SENDS"))
            raise list_records.ListError("message delivery timed out")

        with redirect_stderr(io.StringIO()):
            with (patch.object(time, "monotonic", clock), patch.object(the_list, "monotonic", clock),
                  patch.object(the_list, "_send_scheduled_notice", side_effect=timeout_sender)):
                the_list.fire_scheduled(UPKEEP_INTERVAL)
            first_check = list_records.load(MORTY.id, slow.id)
            self.assertIn("Delivery uncertain for owner start", str(first_check.log[-1].what))
            self.assertEqual(list_records.load(MORTY.id, later.id), later)
            with fixed_scheduled_clock():
                the_list.fire_scheduled(UPKEEP_INTERVAL)
        rows = [cast(list[str], json.loads(row)) for row in sent.read_text().splitlines()]
        self.assertEqual(sum(later.title in args[args.index("--text") + 1] for args in rows), 2)
        for item in (slow, later):
            self.assertEqual(self.command("confirm", "--id", item.id), (0, f"confirmed {item.id}\n", ""))

    def check_overlapping_scheduled_runs(self, sent: Path, attempted: Path, case: str) -> None:
        first = list_records.ScheduledRun(START.replace(hour=17), "First words.")
        schedule = list_records.ScheduledSeries(first, repeat_rule.parse("FREQ=DAILY;COUNT=2"), 730)
        item = self.add("Lose receipt in moved run", changes={"state": list_records.ItemState.SCHEDULED, "schedule": schedule})
        second = first.start + timedelta(days=1)
        moved = second + timedelta(minutes=1)
        self.assertEqual(self.command("update", "--id", item.id, "--scope", "this", "--start", moved.isoformat(),
                                      "--source", "nate"), (0, "Repeats: Daily for 2 runs\n", ""))
        if case != "same check":
            with (patch.object(the_list, "now", return_value=second), fixed_scheduled_clock(),
                  redirect_stderr(io.StringIO())):
                the_list.fire_scheduled(UPKEEP_INTERVAL)
                after_second = list_records.load(MORTY.id, item.id)
                active = after_second.run_deliveries[0]
                self.assertEqual(active.run.start, second)
                self.assertIn("Delivery uncertain for producer start", str(after_second.log[-1].what))
                remaining = after_second.schedule
                assert isinstance(remaining, list_records.ScheduledSeries)
                self.assertEqual(remaining.finished_runs, frozenset({2}))
                self.assertEqual(remaining.runs_used, 1)
                self.assertEqual([(run.number, run.run.start) for run in remaining.runs()], [(1, moved)])
                if case == "state changed":
                    self.assertEqual(self.command("deliver", "--id", item.id, "--how", "Open the page.", "--where", "The console.", "--proof", "nate opened it.",
                                                  "--source", "nate"), (0, f"{item.id} Delivered\n", ""))
                    delivered = list_records.load(MORTY.id, item.id)
                    self.assertIs(delivered.state, list_records.ItemState.DELIVERED)
                    self.assertEqual(delivered.schedule, remaining)
                    self.assertEqual(delivered.run_deliveries, ())
                    self.assertEqual(delivered.log[active.log_index].what,
                                     f"Scheduled run due {second.isoformat()}. Settled by a manual state change.")
        tick = moved + timedelta(seconds=30) if case == "same check" else moved
        with (patch.object(the_list, "now", return_value=tick), fixed_scheduled_clock(),
              redirect_stderr(io.StringIO())):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
            if case == "same check":
                first_check = list_records.load(MORTY.id, item.id)
                self.assertEqual([run.run.start for run in first_check.run_deliveries], [second, moved])
                self.assertNotIn("Missed.", "\n".join(str(entry.what) for entry in first_check.log))
            the_list.fire_scheduled(UPKEEP_INTERVAL)
            started = list_records.load(MORTY.id, item.id)
            expected = [moved] if case == "state changed" else [second, moved]
            self.assertEqual([run.run.start for run in started.run_deliveries], expected)
            if case == "state changed":
                sends = attempted.read_text()
                with patch.object(the_list, "now", return_value=second + timedelta(minutes=2)):
                    the_list.fire_scheduled(UPKEEP_INTERVAL)
                self.assertEqual(attempted.read_text(), sends)
            for run in started.run_deliveries:
                self.assertEqual(self.command("confirm", "--id", item.id, "--run", run.key),
                                 (0, f"confirmed {item.id}\n", ""))
        rows = [cast(list[str], json.loads(row)) for row in sent.read_text().splitlines()]
        self.assertEqual(len(rows), 4)
        for args, due in zip(rows, (second, second, moved, moved), strict=True):
            self.assertIn(due.isoformat(), args[args.index("--text") + 1])
        self.assertIs(list_records.load(MORTY.id, item.id).schedule, list_records.NoSchedule.UNSET)

    def check_manual_run_settlement(self, attempted: Path, *, pending_instruction: bool) -> None:
        wait = timedelta(days=3)
        settings = self.list_config.read_text().replace("confirm_wait_minutes=2", "confirm_wait_minutes=4320")
        _ = self.list_config.write_text(settings)
        first = list_records.ScheduledRun(START, "Read the figures.")
        days = "MO,TU,WE" if pending_instruction else "MO,TU"
        rule = repeat_rule.parse(f"FREQ=WEEKLY;BYDAY={days};COUNT={4 if pending_instruction else 3}")
        item = self.add("Manual settlement", changes={"state": list_records.ItemState.SCHEDULED,
                                                     "schedule": list_records.ScheduledSeries(first, rule, 730)})
        due = (START, START + timedelta(days=1), START + timedelta(days=2))
        for tick in due[:2]:
            with patch.object(the_list, "now", return_value=tick), fixed_scheduled_clock():
                the_list.fire_scheduled(UPKEEP_INTERVAL)
        if pending_instruction:
            with (patch.object(the_list, "now", return_value=due[2]),
                  patch.object(the_list, "_deliver_scheduled_notice", side_effect=KeyboardInterrupt),
                  self.assertRaises(KeyboardInterrupt)):
                the_list.fire_scheduled(UPKEEP_INTERVAL)

        active = list_records.load(MORTY.id, item.id)
        first_run, second_run, *pending = active.run_deliveries
        for run, tick in zip((first_run, second_run), due[:2], strict=True):
            self.assertEqual(run.confirmation, list_records.AwaitingConfirmation(tick + wait))
        if pending_instruction:
            self.assertEqual([(run.run.start, run.confirmation) for run in pending],
                             [(due[2], list_records.AwaitingInstruction.OWNER)])

        with patch.object(the_list, "now", return_value=due[2]):
            self.assertEqual(self.command("deliver", "--id", item.id, "--how", "Open the page.", "--where", "The console.", "--proof", "nate opened it.", "--source", "nate"),
                             (0, f"{item.id} Delivered\n", ""))
            delivered = list_records.load(MORTY.id, item.id)
            self.assertIs(delivered.state, list_records.ItemState.DELIVERED)
            self.assertEqual(delivered.schedule, active.schedule)
            self.assertEqual(delivered.run_deliveries, tuple(pending))
            for run in (first_run, second_run):
                self.assertEqual(delivered.log[run.log_index].what,
                                 f"Scheduled run due {run.run.start.isoformat()}. Settled by a manual state change.")
            if pending_instruction:
                with fixed_scheduled_clock():
                    the_list.fire_scheduled(UPKEEP_INTERVAL)
                resumed = list_records.load(MORTY.id, item.id)
                self.assertEqual([(run.key, run.confirmation) for run in resumed.run_deliveries],
                                 [(pending[0].key, list_records.AwaitingConfirmation(due[2] + wait))])

        sends = attempted.read_text()
        for tick in due[:2]:
            with patch.object(the_list, "now", return_value=tick + wait):
                the_list.fire_scheduled(UPKEEP_INTERVAL)
        self.assertEqual(attempted.read_text(), sends)

    def check_reopened_run_settlement(self, attempted: Path) -> None:
        schedule = list_records.ScheduledRun(START, "Read the figures.")
        item = self.add("Reopened run", changes={"state": list_records.ItemState.SCHEDULED, "schedule": schedule})
        with (patch.object(the_list, "_deliver_scheduled_notice", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
        self.assertEqual(self.command("close", "--id", item.id, "--words", "Close this item.", "--source", "nate"),
                         (0, "", ""))
        closed = list_records.load(MORTY.id, item.id)
        self.assertIs(closed.state, list_records.ItemState.CLOSED)
        self.assertIs(closed.run_deliveries[0].confirmation, list_records.AwaitingInstruction.OWNER)

        with fixed_scheduled_clock():
            the_list.fire_scheduled(UPKEEP_INTERVAL)
        instructed = list_records.load(MORTY.id, item.id)
        run = instructed.run_deliveries[0]
        deadline = START + timedelta(minutes=2)
        self.assertEqual(run.confirmation, list_records.AwaitingConfirmation(deadline))
        self.assertEqual(self.command("reopen", "--id", item.id, "--source", "nate"), (0, "", ""))
        reopened = list_records.load(MORTY.id, item.id)
        self.assertIs(reopened.state, list_records.ItemState.NEW)
        self.assertEqual(reopened.run_deliveries, ())
        self.assertEqual(reopened.log[run.log_index].what,
                         f"Scheduled run due {START.isoformat()}. Settled by a manual state change.")
        self.assertEqual(reopened.log[-1].what, list_records.Reopened())

        sends = attempted.read_text()
        with patch.object(the_list, "now", return_value=deadline):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
        self.assertEqual(attempted.read_text(), sends)
        self.assertEqual(list_records.load(MORTY.id, item.id), reopened)

    def check_scheduled_capture_failure(self, sent: Path, attempted: Path) -> None:
        schedule = list_records.ScheduledRun(START, "Read the figures.")
        item = self.add("Capture allocation", changes={"state": list_records.ItemState.SCHEDULED, "schedule": schedule})
        with (tempfile.TemporaryFile() as report, redirect_stderr(io.StringIO()) as errors,
              patch.object(the_list, "TemporaryFile", side_effect=(report, OSError(errno.ENOSPC, "No space left")))):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
            self.assertTrue(report.closed)
        self.assertIn("No space left", errors.getvalue())
        self.assertEqual(attempted.read_text(), "")

        pending = list_records.load(MORTY.id, item.id)
        run = pending.run_deliveries[0]
        self.assertIs(run.confirmation, list_records.AwaitingInstruction.OWNER)
        self.assertEqual(run.notices, (list_records.ScheduledNotice(list_records.RunNotice.OWNER_START),
                                       list_records.ScheduledNotice(list_records.RunNotice.PRODUCER_START)))
        self.assertEqual([entry.what for entry in pending.log[len(item.log):]],
                         [f"Scheduled run due {START.isoformat()}. Sending the instruction."])

        the_list.fire_scheduled(UPKEEP_INTERVAL)
        the_list.fire_scheduled(UPKEEP_INTERVAL)
        self.assertEqual(attempted.read_text(), sent.read_text())
        rows = [cast(list[str], json.loads(row)) for row in sent.read_text().splitlines()]
        self.assertEqual([args[args.index("--key") + 1] for args in rows],
                         [f"list-run:{item.id}:{run.key}:owner_start", f"list-run:{item.id}:{run.key}:producer_start"])
        delivered = list_records.load(MORTY.id, item.id).run_deliveries[0]
        self.assertEqual(delivered.confirmation, list_records.AwaitingConfirmation(START + timedelta(minutes=2)))
        self.assertEqual([notice.state for notice in delivered.notices], [list_records.NoticeState.ACCEPTED] * 2)

    def check_mac_scheduled_run(self, attempted: Path) -> None:
        schedule = list_records.ScheduledRun(START, "Check the figures.")
        item = self.add("Mac check", changes={"state": list_records.ItemState.SCHEDULED, "schedule": schedule})
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        before = path.read_bytes()
        settings = self.list_config.with_name("live_settings.conf")
        _ = settings.write_text("# whole: 1..\nnatedev_forward_seconds=45\n")
        run_key = "fixture run"
        receipt = subprocess.CompletedProcess(["ssh"], 0, f"confirmed {item.id}\n", "")
        with (patch.object(remote, "local_machine", return_value="mac"),
              patch.object(staff, "is_owner", return_value=False),
              patch.object(ssh_command, "run_command", return_value=receipt) as ssh):
            the_list.fire_scheduled(UPKEEP_INTERVAL)
            self.assertEqual(attempted.read_text(), "")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(self.command("confirm", "--id", item.id, "--run", run_key),
                             (0, f"confirmed {item.id}\n", ""))
            ssh.assert_called_once()
            command, limit = cast(tuple[list[str], float], ssh.call_args.args)
            self.assertEqual((command[0], command[-2], limit), (os.environ.get("ZONE_SSH") or "ssh", "natedev", 45))
            self.assertEqual(shlex.split(command[-1]), ["cd", "/", "&&", "CODEX_THREAD_ID=", f"CLAUDE_CODE_SESSION_ID={MORTY.current_session}",
                             "$HOME/.claude/scripts/lib/py", "$HOME/.claude/scripts/production/the_list.py",
                             "confirm", "--id", item.id, "--run", run_key])

    def test_repeat_series_limit_uses_the_live_setting(self) -> None:
        start = "2026-11-30T17:00:00Z"
        original_settings = self.list_config.read_text()
        for limit in (730, 2):
            with self.subTest(limit=limit):
                _ = self.list_config.write_text(original_settings.replace("series_run_limit=730", f"series_run_limit={limit}"))
                code, output, errors = self.add_scheduled(start, "--repeat", "FREQ=DAILY")
                self.assertEqual((code, errors), (0, ""))
                saved = list_records.load(MORTY.id, output.splitlines()[-1])
                series = saved.schedule
                assert isinstance(series, list_records.ScheduledSeries)
                last = series.first.start + timedelta(days=limit - 1)
                self.assertEqual(series.rule.next_after(series.first.start, last - timedelta(days=1),
                                                       list_records.series_run_limit()), last)
                self.assertIs(series.rule.next_after(series.first.start, last, list_records.series_run_limit()),
                              repeat_rule.NoNextRun.REMAINING)
                refused, message, errors = self.add_scheduled(start, "--repeat", f"FREQ=DAILY;COUNT={limit + 1}")
                self.assertEqual((refused, message), (1, ""))
                self.assertIn(f"COUNT exceeds the series limit of {limit} runs", errors)

                for numbers, unissued in (((1, 999), 999), ((1,), 0)):
                    with self.subTest(finish=numbers):
                        if unissued:
                            with self.assertRaisesRegex(list_records.ListError, f"the series did not issue run {unissued}"):
                                _ = series.finish_runs(numbers)
                        else:
                            completed = series.finish_runs(numbers)
                            self.assertEqual((completed.finished_runs, completed.runs_used), (frozenset({1}), 1))
                            self.assertIs(completed.finish_runs(numbers), completed)

                if limit == 2:
                    with self.subTest(finish="the live limit changes after selection"):
                        selected = tuple(series.runs())[-1]
                        settings = self.list_config.read_text()
                        _ = self.list_config.write_text(settings.replace("series_run_limit=2", "series_run_limit=1"))
                        try:
                            self.assertEqual(list_records.series_run_limit(), 1)
                            completed = series.finish_runs((selected.number,))
                            self.assertEqual((completed.finished_runs, completed.runs_used), (frozenset({2}), 1))
                        finally:
                            _ = self.list_config.write_text(settings)

                for progress in ("exhausted", "skipped"):
                    with self.subTest(progress=progress):
                        if progress == "skipped":
                            self.save_series_progress(saved.id, finished=range(1, limit - 1))
                            moment = last - timedelta(days=1)
                            with patch.object(the_list, "now", return_value=moment):
                                self.assertEqual(self.command("close", "--id", saved.id, "--scope", "this",
                                                              "--source", "nate", "--words", "Skip once."), (0, "", ""))
                        else:
                            self.save_series_progress(saved.id, finished=range(1, limit + 1))
                            moment = last + timedelta(microseconds=1)
                        path = list_records.folder(MORTY.id) / f"{saved.id}.md"
                        before = path.read_bytes()
                        new_start = last + timedelta(days=1)
                        with patch.object(the_list, "now", return_value=moment):
                            code, output, errors = self.command("update", "--id", saved.id, "--scope", "all",
                                                                "--start", new_start.isoformat(), "--source", "nate")
                        if progress == "exhausted":
                            self.assertEqual((code, output), (1, ""))
                            self.assertIn("no runs left under the limit", errors)
                            self.assertEqual(path.read_bytes(), before)
                        else:
                            self.assertEqual((code, errors), (0, ""))
                            updated = list_records.load(MORTY.id, saved.id).schedule
                            assert isinstance(updated, list_records.ScheduledSeries)
                            self.assertEqual([(run.number, run.run.start) for run in updated.runs()],
                                             [(limit, new_start + timedelta(days=limit - 1))])

        for end, next_start, expected in (
            ("", "2026-12-01T09:00:00+00:00", (2, 3, 4)),
            (";UNTIL=20261201T090000Z", "2026-12-04T10:00:00+00:00", (2, 6, 7)),
        ):
            with self.subTest(end=end):
                initial_limit = 2 if end else 4
                _ = self.list_config.write_text(original_settings.replace("series_run_limit=730", f"series_run_limit={initial_limit}"))
                code, output, errors = self.add_scheduled("2026-11-30T09:00+00:00", "--repeat", f"FREQ=DAILY{end}")
                self.assertEqual((code, errors), (0, ""))
                identity = output.splitlines()[-1]
                self.save_series_progress(identity, finished=frozenset({1}))
                if end:
                    self.assertEqual(self.command("update", "--id", identity, "--scope", "this", "--source", "nate",
                                                  "--start", next_start), (0, "Repeats: Daily until 2026-12-01 09:00:00 UTC\n", ""))
                    _ = self.list_config.write_text(original_settings.replace("series_run_limit=730", "series_run_limit=4"))
                    self.assertEqual(self.command("update", "--id", identity, "--scope", "following", "--source", "nate",
                                                  "--repeat", "FREQ=DAILY"), (0, "Repeats: Daily\n", ""))
                for live_limit in (4, 2, 1, 9):
                    with self.subTest(live_limit=live_limit):
                        _ = self.list_config.write_text(original_settings.replace("series_run_limit=730",
                                                                                f"series_run_limit={live_limit}"))
                        reloaded = list_records.load(MORTY.id, identity).schedule
                        assert isinstance(reloaded, list_records.ScheduledSeries)
                        self.assertEqual(tuple(run.number for run in reloaded.runs()), expected)
                        self.assertEqual(reloaded.finish_runs(expected).finished_runs, frozenset((1, *expected)))
                        code, output, errors = self.command("list")
                        self.assertEqual((code, errors), (0, ""))
                        row = next(line for line in output.splitlines() if line.startswith(f"| {identity.removeprefix('L')} |"))
                        self.assertIn(f"· next {next_start}", row)
                        if live_limit == 1 and end:
                            code, _, errors = self.command("update", "--id", identity, "--scope", "following",
                                                           "--source", "nate", "--repeat", "FREQ=DAILY")
                            self.assertEqual((code, errors), (0, ""))
                            self.assertEqual(list_records.load(MORTY.id, identity).schedule, reloaded)
                            code, output, errors = self.command("update", "--id", identity, "--scope", "following",
                                                                "--source", "nate", "--repeat", "FREQ=DAILY;COUNT=1")
                            self.assertEqual((code, output), (1, ""))
                            self.assertIn("no runs left under the limit of 1", errors)
                            self.assertEqual(list_records.load(MORTY.id, identity).schedule, reloaded)

        moved_start = "2026-12-01T18:00:00+00:00"
        moved_words = "Read the figures at the new time."
        for rule, words, start_flags, expected_exceptions in (
            ("FREQ=DAILY", "Read the figures.\nSend the total.", (), ()),
            ("FREQ=DAILY;UNTIL=20261203T170000Z", "Read the December figures.", (), ()),
            ("FREQ=DAILY;COUNT=4", "Send the December total.", (), ()),
            ("FREQ=DAILY", moved_words, ("--start", moved_start),
             (list_records.RunException(2, list_records.ScheduledRun(datetime.fromisoformat(moved_start), moved_words)),)),
        ):
            with self.subTest(words_only=rule, start_flags=start_flags):
                _ = self.list_config.write_text(original_settings.replace("series_run_limit=730", "series_run_limit=4"))
                code, output, errors = self.add_scheduled(start, "--repeat", rule)
                self.assertEqual((code, errors), (0, ""))
                identity = output.splitlines()[-1]
                self.save_series_progress(identity, finished=frozenset({1}))
                if start_flags:
                    code, _, errors = self.command("update", "--id", identity, "--scope", "this", "--source", "nate",
                                                   *start_flags)
                    self.assertEqual((code, errors), (0, ""))
                before = list_records.load(MORTY.id, identity).schedule
                assert isinstance(before, list_records.ScheduledSeries)
                _ = self.list_config.write_text(original_settings.replace("series_run_limit=730", "series_run_limit=2"))
                code, _, errors = self.command("update", "--id", identity, "--scope", "following", "--source", "nate",
                                               "--do", words, *start_flags)
                self.assertEqual((code, errors), (0, ""))
                after = list_records.load(MORTY.id, identity).schedule
                assert isinstance(after, list_records.ScheduledSeries)
                self.assertEqual(after, replace(before, first=replace(before.first, words=words),
                                                exceptions=expected_exceptions))
                self.assertEqual(tuple((run.number, run.run.start) for run in after.runs()),
                                 tuple((run.number, run.run.start) for run in before.runs()))
                self.assertEqual(tuple(run.run.words for run in after.runs()), (words, words, words))

        with self.subTest(allowance="above sys.maxsize"):
            allowance = sys.maxsize + 1
            _ = self.list_config.write_text(original_settings.replace("series_run_limit=730", f"series_run_limit={allowance}"))
            code, output, errors = self.add_scheduled(start, "--repeat", "FREQ=DAILY")
            self.assertEqual((code, errors), (0, ""))
            identity = output.splitlines()[-1]
            _ = self.list_config.write_text(original_settings.replace("series_run_limit=730", "series_run_limit=4"))
            code, output, errors = self.command("list")
            self.assertEqual((code, errors), (0, ""))
            row = next(line for line in output.splitlines() if line.startswith(f"| {identity.removeprefix('L')} |"))
            self.assertIn("· next 2026-11-30T17:00:00+00:00", row)
            after = list_records.load(MORTY.id, identity).schedule
            assert isinstance(after, list_records.ScheduledSeries)
            self.assertEqual(after.run_allowance, allowance)

    def test_repeated_item_updates_use_the_selected_scope(self) -> None:
        start = datetime(2026, 11, 30, 17, tzinfo=UTC)
        second = start + timedelta(days=1)
        moved = second + timedelta(hours=1)
        for scope, now_at, first, run_number_offset, next_words in (
            ("this", second, start, 0, "Read the figures.\nSend the total."),
            ("following", second, moved, 1, "Read new figures."),
            ("all", START, moved, 0, "Read new figures."),
        ):
            with self.subTest(scope=scope):
                code, output, errors = self.add_scheduled(start.isoformat(), "--repeat", "FREQ=DAILY;COUNT=4")
                self.assertEqual((code, errors), (0, ""))
                identity = output.splitlines()[-1]
                if now_at == second:
                    self.save_series_progress(identity, finished=frozenset({1}))
                before = list_records.load(MORTY.id, identity)
                with patch.object(the_list, "now", return_value=now_at):
                    code, output, errors = self.command("update", "--id", identity, "--source", "nate",
                        "--scope", scope, "--start", moved.isoformat(), "--do", "Read new figures.")
                self.assertEqual((code, errors), (0, ""))
                self.assertIn("Repeats: Daily", output)
                item = list_records.load(MORTY.id, identity)
                series = item.schedule
                assert isinstance(series, list_records.ScheduledSeries)
                self.assertEqual((series.first.start, series.run_number_offset), (first, run_number_offset))
                next_run = series.next_run()
                assert isinstance(next_run, list_records.SeriesRun)
                self.assertEqual(next_run.run, list_records.ScheduledRun(moved, "Read new figures."))
                after = series.finish_runs((next_run.number,)).next_run()
                assert isinstance(after, list_records.SeriesRun)
                self.assertEqual(after.run.words, next_words)
                self.assertEqual(len(tuple(series.rule.runs(series.first.start, list_records.series_run_limit()))),
                                 3 if scope == "following" else 4)
                self.assertEqual(item.log[:-1], before.log)
                self.assertEqual(item.log[-1].what, list_records.FieldChange("Updated", {"schedule": series}))

        original_words = "Read the figures.\nSend the total."
        moved_first = start + timedelta(hours=1)
        reanchored_start = moved + timedelta(hours=1)
        for label, now_at, finished, prepare, scope, change, number, expected in (
            ("following keeps the pending move", second, frozenset({1}), ("update", "--start", moved.isoformat()),
             "following", ("--repeat", "FREQ=DAILY;INTERVAL=2"), 2, list_records.ScheduledRun(moved, original_words)),
            ("all keeps a skip after a time edit", second, frozenset({1}), ("close", "--words", "Skip this check."),
             "all", ("--start", moved_first.isoformat()), 3, list_records.ScheduledRun(moved + timedelta(days=1), original_words)),
            ("all keeps the pending run when repeat ends", second, frozenset({1}), (), "all",
             ("--repeat", ""), 2, list_records.ScheduledRun(second, original_words)),
            ("this edits run 2 before a delayed run 1", second, frozenset[int](), ("update", "--start", moved.isoformat()),
             "this", ("--do", "Read new figures."), 2, list_records.ScheduledRun(second, "Read new figures.")),
            ("repeat removal keeps run 2 before a delayed run 1", second, frozenset[int](),
             ("update", "--start", moved.isoformat()), "all", ("--repeat", ""), 2,
             list_records.ScheduledRun(second, original_words)),
            ("following uses the moved Monday for a new weekday rule", start, frozenset({1}),
             ("update", "--start", moved_first.isoformat()), "following", ("--repeat", "FREQ=WEEKLY;BYDAY=MO"), 2,
             list_records.ScheduledRun(moved_first, original_words)),
            ("following changes the start of a delayed run after run 2 finishes", second, frozenset({2}),
             ("update", "--start", moved.isoformat()), "following", ("--start", reanchored_start.isoformat()), 3,
             list_records.ScheduledRun(reanchored_start, original_words)),
        ):
            with self.subTest(label=label):
                code, output, errors = self.add_scheduled(start.isoformat(), "--repeat", "FREQ=DAILY;COUNT=4")
                self.assertEqual((code, errors), (0, ""))
                identity = output.splitlines()[-1]
                self.save_series_progress(identity, finished=finished)
                with patch.object(the_list, "now", return_value=now_at):
                    if prepare:
                        verb, *flags = prepare
                        code, _, errors = self.command(verb, "--id", identity, "--source", "nate",
                                                       "--scope", "this", *flags)
                        self.assertEqual((code, errors), (0, ""))
                    log = list_records.load(MORTY.id, identity).log
                    code, _, errors = self.command("update", "--id", identity, "--source", "nate",
                                                   "--scope", scope, *change)
                self.assertEqual((code, errors), (0, ""))
                item = list_records.load(MORTY.id, identity)
                self.assertEqual(item.log[:-1], log)
                if change == ("--repeat", ""):
                    self.assertEqual(item.schedule, expected)
                else:
                    assert isinstance(item.schedule, list_records.ScheduledSeries)
                    pending = item.schedule.next_run()
                    assert isinstance(pending, list_records.SeriesRun)
                    self.assertEqual((pending.number, pending.run), (number, expected))

        settings = self.list_config.read_text()
        for rule, old_end, moves, end, limits, description, expected in (
            ("FREQ=DAILY", "", ("2026-12-01T10:00+00:00",), "COUNT=3", (730, 730), "Daily for 3 runs",
             ((2, "2026-12-01T10:00+00:00"), (3, "2026-12-02T09:00+00:00"), (4, "2026-12-03T09:00+00:00"))),
            ("FREQ=WEEKLY;BYDAY=MO", "", ("2026-12-08T09:00+00:00",), "COUNT=3", (730, 730), "Weekly on Monday for 3 runs",
             ((2, "2026-12-08T09:00+00:00"), (3, "2026-12-14T09:00+00:00"), (4, "2026-12-21T09:00+00:00"))),
            ("FREQ=DAILY", "", ("2026-12-01T10:00+00:00",), "UNTIL=20261203T090000Z", (730, 730),
             "Daily until 2026-12-03 09:00:00 UTC",
             ((2, "2026-12-01T10:00+00:00"), (3, "2026-12-02T09:00+00:00"), (4, "2026-12-03T09:00+00:00"))),
            ("FREQ=DAILY", "", ("2026-12-04T10:00+00:00",), "COUNT=1", (730, 730), "Daily for 1 run",
             ((3, "2026-12-02T09:00+00:00"),)),
            ("FREQ=DAILY", "", ("2026-12-04T10:00+00:00", "2026-12-01T08:00+00:00"),
             "UNTIL=20261201T120000Z", (730, 730), "Daily until 2026-12-01 12:00:00 UTC",
             ((3, "2026-12-01T08:00+00:00"),)),
            ("FREQ=DAILY", "COUNT=3", ("2026-12-10T10:00+00:00",), "COUNT=2", (730, 730), "Daily for 2 runs",
             ((3, "2026-12-02T09:00+00:00"), (2, "2026-12-10T10:00+00:00"))),
            ("FREQ=DAILY", "COUNT=3", ("2026-12-10T10:00+00:00",), "COUNT=3", (730, 730), "Daily for 3 runs",
             ((3, "2026-12-02T09:00+00:00"), (4, "2026-12-03T09:00+00:00"), (2, "2026-12-10T10:00+00:00"))),
            ("FREQ=DAILY", "COUNT=2", ("2026-12-10T10:00+00:00",), "COUNT=2", (3, 3), "Daily for 2 runs",
             ((2, "2026-12-10T10:00+00:00"), (12, "2026-12-11T09:00+00:00"))),
            ("FREQ=DAILY", "COUNT=2", ("2026-12-10T10:00+00:00",), "UNTIL=20261211T090000Z", (3, 3),
             "Daily until 2026-12-11 09:00:00 UTC",
             ((2, "2026-12-10T10:00+00:00"), (12, "2026-12-11T09:00+00:00"))),
            ("FREQ=DAILY", "UNTIL=20261201T090000Z", ("2026-12-04T10:00+00:00",), "", (4, 4), "Daily",
             ((2, "2026-12-04T10:00+00:00"), (6, "2026-12-05T09:00+00:00"), (7, "2026-12-06T09:00+00:00"))),
            ("FREQ=DAILY", "UNTIL=20261202T090000Z", ("2026-12-04T10:00+00:00",),
             "UNTIL=20261202T090000Z", (4, 2), "Daily until 2026-12-02 09:00:00 UTC",
             ((3, "2026-12-02T09:00+00:00"),)),
        ):
            saved_limit, live_limit = limits
            with self.subTest(rule=rule, old_end=old_end, moves=moves, end=end, limits=limits):
                _ = self.list_config.write_text(settings.replace("series_run_limit=730", f"series_run_limit={saved_limit}"))
                anchor = "2026-11-30T09:00+00:00"
                code, output, errors = self.add_scheduled(anchor, "--repeat", f"{rule};{old_end}" if old_end else rule)
                self.assertEqual((code, errors), (0, ""))
                identity = output.splitlines()[-1]
                self.save_series_progress(identity, finished=frozenset({1}))
                for moved_at in moves:
                    code, _, errors = self.command("update", "--id", identity, "--source", "nate",
                                                   "--scope", "this", "--start", moved_at)
                    self.assertEqual((code, errors), (0, ""))
                before = list_records.load(MORTY.id, identity).schedule
                assert isinstance(before, list_records.ScheduledSeries)
                _ = self.list_config.write_text(settings.replace("series_run_limit=730", f"series_run_limit={live_limit}"))
                now_at = START if end else datetime(2026, 12, 3, 9, tzinfo=UTC)
                with patch.object(the_list, "now", return_value=now_at):
                    code, output, errors = self.command("update", "--id", identity, "--source", "nate",
                                                          "--scope", "following", "--repeat", f"{rule};{end}" if end else rule)
                self.assertEqual((code, errors), (0, ""))
                self.assertEqual(output, f"Repeats: {description}\n")
                item = list_records.load(MORTY.id, identity)
                changed = item.schedule
                assert isinstance(changed, list_records.ScheduledSeries)
                self.assertEqual(changed.first.start, datetime.fromisoformat(anchor))
                self.assertEqual(changed.run_allowance, saved_limit)
                self.assertEqual(changed.exceptions, before.exceptions)
                self.assertEqual(item.log[-1].what, list_records.FieldChange("Updated", {"schedule": changed}))
                self.assertEqual(tuple((run.number, run.run.start.isoformat(timespec="minutes"))
                                       for run in changed.runs()), expected)
                rows = self.command("list")[1].splitlines()
                row = next(line for line in rows if line.startswith(f"| {identity.removeprefix('L')} |"))
                self.assertIn(f"· {description} · next ", row)
        _ = self.list_config.write_text(settings)

        old_words, new_words = "Read the figures.", "Read new figures."
        fourth = start + timedelta(days=3, hours=2)
        early = second - timedelta(hours=1)
        daily = list_records.ScheduledSeries(list_records.ScheduledRun(start, old_words),
                                        repeat_rule.parse("FREQ=DAILY;COUNT=5"), list_records.series_run_limit(),
                                         runs_used=1, finished_runs=frozenset({1}))
        tokyo_first = datetime(2026, 11, 24, 0, 30, tzinfo=ZoneInfo("Asia/Tokyo"))
        tokyo_second = tokyo_first + timedelta(days=7)
        later_in_tokyo = tokyo_second.replace(hour=1, minute=0)
        ny_start = "2026-11-30T11:00:00-05:00[America/New_York]"
        between_runs = tokyo_first + timedelta(days=1)
        new_repeat = ("--repeat", "FREQ=WEEKLY;INTERVAL=2;BYDAY=TU")
        weekly = list_records.ScheduledSeries(list_records.ScheduledRun(tokyo_first, old_words),
                                         repeat_rule.parse("FREQ=WEEKLY;BYDAY=TU"), list_records.series_run_limit(),
                                          runs_used=1, finished_runs=frozenset({1}))
        moved_run = list_records.RunException(2, list_records.ScheduledRun(moved, old_words))
        for schedule, now_at, repeat_options, expected, repeat_label in (
            (replace(daily, runs_used=2, exceptions=(moved_run, list_records.RunException(3, list_records.SkippedRun("")),
                                        list_records.RunException(4, list_records.ScheduledRun(fourth, old_words)))),
             second, (), ((2, moved, new_words), (4, fourth, new_words), (5, start + timedelta(days=4), new_words)),
             "Repeats: Daily"),
            (replace(daily, exceptions=(list_records.RunException(3, list_records.ScheduledRun(early, old_words)),)),
             early, (), ((3, early, new_words), (2, second, old_words), (4, start + timedelta(days=3), new_words)),
             "Repeats: Daily"),
            (replace(daily, exceptions=(moved_run,)), second + timedelta(minutes=30),
             ("--repeat", ""), list_records.ScheduledRun(moved, new_words), "Does not repeat"),
            (weekly, between_runs, new_repeat,
             ((2, tokyo_second, new_words), (3, tokyo_second + timedelta(days=14), new_words)),
             "Repeats: Every 2 weeks on Tuesday"),
            (weekly, between_runs, (*new_repeat, "--start", ny_start),
             ((2, later_in_tokyo, new_words), (3, later_in_tokyo + timedelta(days=14), new_words)),
             "Repeats: Every 2 weeks on Tuesday"),
            (weekly, between_runs, (),
             ((2, tokyo_second, new_words), (3, tokyo_second + timedelta(days=7), new_words)),
             "Repeats: Weekly on Tuesday"),
            (weekly, between_runs, ("--start", ny_start),
             ((2, later_in_tokyo, new_words), (3, later_in_tokyo + timedelta(days=7), new_words)),
             "Repeats: Weekly on Tuesday"),
        ):
            with self.subTest(scope="following", exceptions=schedule.exceptions, repeat_options=repeat_options):
                item = self.add(changes={"state": list_records.ItemState.SCHEDULED, "schedule": schedule})
                with patch.object(the_list, "now", return_value=now_at):
                    code, output, errors = self.command("update", "--id", item.id, "--source", "nate",
                                                        "--scope", "following", "--do", new_words, *repeat_options)
                self.assertEqual((code, errors), (0, ""))
                self.assertIn(repeat_label, output)
                saved = list_records.load(MORTY.id, item.id).schedule
                if isinstance(expected, list_records.ScheduledRun):
                    self.assertEqual(saved, expected)
                    continue
                assert isinstance(saved, list_records.ScheduledSeries)
                pending = saved.runs()
                for number, date, words in expected:
                    next_run = next(pending)
                    self.assertEqual((next_run.number, next_run.run), (number, list_records.ScheduledRun(date, words)))
                    self.assertEqual(next_run.run.start.tzinfo, date.tzinfo)

    def test_repeated_item_removals_use_the_selected_scope(self) -> None:
        start = datetime(2026, 11, 30, 17, tzinfo=UTC)
        second = start + timedelta(days=1)
        third = start + timedelta(days=2)
        delayed = second + timedelta(hours=1)
        for scope, now_at, operation, options, state, reorder in (
            ("this", second, "close", ("--words", "Skip this check"), list_records.ItemState.SCHEDULED, False),
            ("this", second, "close", ("--words", "Skip this check"), list_records.ItemState.SCHEDULED, True),
            ("following", second, "park", ("--until", third.isoformat()), list_records.ItemState.WORKING, False),
            ("all", START, "close", ("--words", "Stop these checks"), list_records.ItemState.CLOSED, False),
            ("all", START, "update", ("--state", "Working", "--eta", "Nov 20"), list_records.ItemState.WORKING, False),
        ):
            with self.subTest(scope=scope, operation=operation, reorder=reorder):
                code, output, errors = self.add_scheduled(start.isoformat(), "--repeat", "FREQ=DAILY")
                self.assertEqual((code, errors), (0, ""))
                identity = output.splitlines()[-1]
                if reorder:
                    self.assertEqual(self.command("update", "--id", identity, "--scope", "this", "--source", "nate",
                                                  "--start", delayed.isoformat()), (0, "Repeats: Daily\n", ""))
                elif now_at == second:
                    self.save_series_progress(identity, finished=frozenset({1}))
                before = list_records.load(MORTY.id, identity)
                with patch.object(the_list, "now", return_value=now_at):
                    self.assertEqual(self.command(operation, "--id", identity, "--source", "nate",
                                                  "--scope", scope, *options), (0, "", ""))
                item = list_records.load(MORTY.id, identity)
                self.assertIs(item.state, state)
                if scope == "this":
                    series = item.schedule
                    assert isinstance(series, list_records.ScheduledSeries)
                    next_run = series.next_run()
                    assert isinstance(next_run, list_records.SeriesRun)
                    self.assertEqual((next_run.number, next_run.run.start), (1, delayed) if reorder else (3, third))
                    skip = list_records.RunException(2, list_records.SkippedRun("Skip this check"))
                    if reorder:
                        self.assertEqual(series.skipped_runs, frozenset({2}))
                        self.assertIn(skip, series.exceptions)
                    else:
                        self.assertEqual(series.exceptions, (skip,))
                else:
                    self.assertIs(item.schedule, list_records.NoSchedule.UNSET)
                if operation == "park":
                    self.assertEqual(item.parked_until, third)
                self.assertEqual(item.log[:-1], before.log)
                event = item.log[-1].what
                assert isinstance(event, list_records.FieldChange)
                self.assertEqual(event.fields.get("schedule"), item.schedule)

    def test_page_schedule_with_an_open_after_link(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        start = START + timedelta(hours=1)
        words = "Read the figures.\n" + "x" * LIST_TEXT_LIMITS["max_chars.next_step"]
        unset = list_records.NoTimestamp.UNSET
        after = list_records.AFTER_CONDITION
        cases: tuple[tuple[ItemType, ItemState, str, list_records.Parking, bool], ...] = (
            (ItemType.TASK, ItemState.QUEUED, after, unset, True),
            (ItemType.BUG, ItemState.QUEUED, after, unset, False),
            (ItemType.BUG, ItemState.QUEUED, after, start, False),
            (ItemType.BUG, ItemState.QUEUED, after, list_records.ParkUntilDelivered.DELIVERED, False),
            (ItemType.BUG, ItemState.NEW, after, unset, False),
            (ItemType.TASK, ItemState.QUEUED, "ready", unset, False),
        )
        for kind, state, condition, parking, finish in cases:
            with self.subTest(kind=kind, state=state, condition=condition, parking=parking):
                first = self.add("Collect the figures")
                links = (list_records.ItemDependency(first.number, condition),)
                item = self.add(changes={"item_type": kind, "state": state, "blocked_by": links})
                fields: list_records.LogFields = {"not_before": start, "next_step": words}
                if parking is not unset:
                    item = the_list.park(MORTY.id, item.id, parking, source="nate")
                    fields.update({"parked_until": unset, "schedule": list_records.NoSchedule.UNSET})
                if finish:
                    tail = self.add("Check the figures")
                    _ = the_list.queue_item(MORTY.id, tail.id, top=False, source="nate")
                order = queue_order.read(RUNNER.id)
                if state is ItemState.NEW:
                    fields["state"] = ItemState.QUEUED
                    order = (*order, item.id)
                expected = the_list.ScheduleExpectation(list_records.schedule_revision(item.schedule),
                                                        repeat_rule.NoNextRun.REMAINING)
                receipt = list_records.PageRequest(uuid4().hex, "park", words)

                def save() -> the_list.ListEdit:
                    return the_list.save_page_schedule(
                        MORTY.id, item.id, the_list.ScheduleOperation.EDIT, {"start": start, "words": words},
                        scope=the_list.ScheduleScope.UNSPECIFIED, expected=expected, repeat_zone=ZoneInfo("UTC"),
                        receipt=receipt)

                _ = save()
                saved = list_records.load(MORTY.id, item.id)
                self.assertIs(saved.state, ItemState.QUEUED)
                self.assertEqual((saved.blocked_by, saved.not_before, saved.next_step), (links, start, words))
                self.assertIs(saved.schedule, list_records.NoSchedule.UNSET)
                self.assertIs(saved.parked_until, list_records.NoTimestamp.UNSET)
                self.assertEqual(saved.log[-1].what, list_records.FieldChange("Updated", fields))
                self.assertEqual(queue_order.read(RUNNER.id), order)
                self.assertIsInstance(save(), the_list.UnchangedEdit)
                self.assertEqual(list_records.load(MORTY.id, item.id), saved)
                if finish:
                    _ = the_list.close(MORTY.id, first.id, "Done.", source="nate")
                    ready = list_records.load(MORTY.id, item.id)
                    self.assertEqual(ready.schedule, list_records.ScheduledRun(start, words))
                    with (patch.object(the_list, "now", return_value=start), fixed_scheduled_clock(),
                          patch.object(remote, "local_machine", return_value="natedev"),
                          accept_scheduled_sends(lambda identity, notice: None)):
                        the_list.fire_scheduled(UPKEEP_INTERVAL)
                    self.assertIs(list_records.load(MORTY.id, item.id).state, ItemState.WORKING)

    def test_schedule_actions_after_the_run_started(self) -> None:
        run = list_records.ScheduledRun(START + timedelta(hours=1), "Check the page.")
        item = self.add(changes={"state": list_records.ItemState.SCHEDULED, "schedule": run})
        expected = the_list.ScheduleExpectation(list_records.schedule_revision(run), repeat_rule.NoNextRun.REMAINING)
        started = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.WORKING}, source="nate")
        for operation in (the_list.ScheduleOperation.REMOVE, the_list.ScheduleOperation.START_NOW):
            with self.subTest(operation=operation), self.assertRaises(the_list.ActionChanged):
                _ = the_list.save_page_schedule(
                    MORTY.id, item.id, operation, {}, scope=the_list.ScheduleScope.UNSPECIFIED,
                    expected=expected, repeat_zone=ZoneInfo("UTC"),
                    receipt=list_records.PageRequest(uuid4().hex, "park", operation.value))
        self.assertEqual(list_records.load(MORTY.id, item.id), started)

    def test_repeated_item_refuses_an_invalid_scope_without_writing(self) -> None:
        start = datetime(2026, 11, 30, 17, tzinfo=UTC)
        second = start + timedelta(days=1)
        moved = second + timedelta(hours=1)
        for options, moment, runs_used, prepare, reason, rule in (
            (("update", "--do", "Read new figures."), START, 0, (), "use --scope", "FREQ=DAILY"),
            (("update", "--do", "Read new figures.", "--scope", "following"), START, 0, (), "from the second run", "FREQ=DAILY"),
            (("update", "--repeat", "FREQ=WEEKLY", "--scope", "this"), START, 0, (), "change a repeat rule", "FREQ=DAILY"),
            (("close", "--words", "Stop"), START, 0, (), "use --scope", "FREQ=DAILY"),
            (("close", "--words", "Stop", "--scope", "following"), START, 0, (), "from the second run", "FREQ=DAILY"),
            (("update", "--scope", "this", "--start", "2026-12-01T09:00-08:00"),
             START, 0, (), "another run already uses this time", "FREQ=DAILY"),
            (("update", "--scope", "following", "--do", "Read new figures."),
             START, 0, ("update", "--start", moved.isoformat()), "from the second run", "FREQ=DAILY"),
            (("update", "--scope", "following", "--do", "Read new figures."),
             second, 0, ("close", "--words", "Skip the first run."), "from the second run", "FREQ=DAILY"),
            (("update", "--scope", "following", "--start", start.isoformat()),
             second, 1, (), "choose a time on or after now", "FREQ=DAILY"),
            (("update", "--scope", "all", "--repeat", ""),
             second, 0, (), "choose a time on or after now", "FREQ=DAILY"),
            (("update", "--scope", "all", "--repeat", "FREQ=DAILY;COUNT=3"),
             START, 0, ("update", "--start", (second + timedelta(days=1)).isoformat()),
             "another run already uses this time", "FREQ=DAILY;COUNT=2"),
            (("update", "--scope", "following", "--repeat", "FREQ=DAILY;UNTIL=20261130T170000Z"),
             START, 1, (), "UNTIL must be on or after the selected run", "FREQ=DAILY"),
            (("update", "--scope", "following", "--repeat", "FREQ=DAILY;UNTIL=20261201T170000Z"),
             START, 1, ("update", "--start", "2026-12-04T17:00:00+00:00"), "UNTIL must be on or after the selected run",
             "FREQ=DAILY;UNTIL=20261201T170000Z"),
            (("update", "--scope", "all", "--start", "9999-12-30T23:00-05:00"),
             START, 0, (), "COUNT crosses the supported date limit", "FREQ=DAILY;COUNT=2"),
        ):
            with self.subTest(options=options, moment=moment, prepare=prepare):
                code, output, errors = self.add_scheduled(start.isoformat(), "--repeat", rule)
                self.assertEqual((code, errors), (0, ""))
                identity = output.splitlines()[-1]
                if runs_used:
                    self.save_series_progress(identity, finished=range(1, runs_used + 1))
                if prepare:
                    verb, *flags = prepare
                    code, _, errors = self.command(verb, "--id", identity, "--source", "nate", "--scope", "this", *flags)
                    self.assertEqual((code, errors), (0, ""))
                path = list_records.folder(MORTY.id) / f"{identity}.md"
                before = path.read_bytes()
                verb, *flags = options
                with patch.object(the_list, "now", return_value=moment):
                    code, output, errors = self.command(verb, "--id", identity, "--source", "nate", *flags)
                self.assertEqual((code, output), (1, ""))
                self.assertIn(reason, errors)
                self.assertEqual(path.read_bytes(), before)

        for scope, moment, finished, run_number in (
            (the_list.ScheduleScope.THIS, start + timedelta(days=2), frozenset({1, 2}), 2),
            (the_list.ScheduleScope.FOLLOWING, start + timedelta(days=3), frozenset({1, 2, 3}), 2),
            (the_list.ScheduleScope.ALL, start + timedelta(days=2), frozenset({1, 2}), 2),
            (the_list.ScheduleScope.ALL, start, frozenset[int](), repeat_rule.NoNextRun.REMAINING),
        ):
            with self.subTest(scope=scope, moment=moment, run_number=run_number):
                code, output, errors = self.add_scheduled(start.isoformat(), "--repeat", "FREQ=DAILY;COUNT=3")
                self.assertEqual((code, errors), (0, ""))
                identity = output.splitlines()[-1]
                self.save_series_progress(identity, finished=finished)
                path = list_records.folder(MORTY.id) / f"{identity}.md"
                before = path.read_bytes()
                saved = list_records.load(MORTY.id, identity)
                expected = the_list.ScheduleExpectation(list_records.schedule_revision(saved.schedule), run_number)
                with (patch.object(the_list, "now", return_value=moment),
                      self.assertRaisesRegex(the_list.ScheduleSelectionChanged, "The next run changed")):
                    if scope is the_list.ScheduleScope.ALL:
                        _ = the_list.save_page_schedule(
                            MORTY.id, identity, the_list.ScheduleOperation.EDIT,
                            {"words": "Read new figures.", "repeat": repeat_rule.parse("FREQ=DAILY;INTERVAL=2")},
                            scope=scope, expected=expected, repeat_zone=ZoneInfo("America/New_York"),
                            receipt=list_records.PageRequest("repeat", "park", "Repeat"),
                        )
                    else:
                        _ = the_list.close(MORTY.id, identity, "Stop", source="nate", schedule_scope=scope,
                                           expected_schedule=expected)
                self.assertEqual(path.read_bytes(), before)

    def test_text_limits_on_add_and_update(self) -> None:
        cases = (
            ("latest-status", "latest_status", "max_chars.latest_status"),
            ("next-step", "next_step", "max_chars.next_step"),
            ("add-evidence", "evidence", "max_chars.evidence_line"),
            ("evidence", "evidence", "max_chars.evidence_line"),
            ("description", "description", "max_chars.latest_status"),
        )
        for option, field, key in cases:
            limit = LIST_TEXT_LIMITS[key]
            at_limit = "é" * limit
            over_limit = at_limit + "é"
            unit = "characters per line" if field == "evidence" else "characters"
            if option == "evidence":
                at_limit += "\nA second line."
                over_limit = "A first line.\n" + over_limit
            for action in ("update",) if option == "description" else ("add", "update"):
                with self.subTest(action=action, option=option):
                    if action == "add":
                        command = ("add", "--item-type", "Task", "--source", "nate", "--title", "Check the limit", "--owner", RUNNER.id)
                    else:
                        item = self.add()
                        command = ("update", "--source", "nate", "--id", item.id)
                    before = the_list.records(MORTY.id)
                    result = self.command(*command, "--" + option, over_limit)
                    name = option.replace("-", "_")
                    self.assertEqual(result, (1, "", f"the_list: {name}: --{option} limit is {limit} {unit}. "
                                                     + f"write it for nate: two short sentences. {REFUSAL_LIMITS}\n"))
                    self.assertEqual(the_list.records(MORTY.id), before)
                    code, output, error = self.command(*command, "--" + option, at_limit)
                    self.assertEqual((code, error), (0, ""))
                    identity = output.strip() if action == "add" else command[-1]
                    saved = list_records.load(MORTY.id, identity)
                    self.assertEqual(getattr(saved, field), at_limit)

    def test_list_add_accepts_a_changed_status_after_done_when_feedback(self) -> None:
        command = ("add", "--item-type", "Task", "--source", "nate", "--owner", RUNNER.id,
                   "--title", "Show the settings panel", "--latest-status")
        refused = review.QuestionReviewFailed("", ("Name the panel.",))
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", side_effect=[
                  review.QuestionAccepted(command[-2]), review.QuestionAccepted("The panel opens."), refused,
              ]) as reader):
            code, _, errors = self.command(*command, "The panel opens.", "--done-when", "It stays open.")
            self.assertEqual(code, 1)
            self.assertIn("done_when: Revise the list field draft. Name the panel.", errors)
            self.assertNotIn("latest_status:", errors)
            reader.side_effect = None
            reader.return_value = refused
            status = "It opens on the left."
            code, output, errors = self.command(*command, status, "--done-when", "The settings panel stays open.")
            self.assertEqual((code, errors), (0, ""))
            self.assertEqual(reader.call_count, 3)
            self.assertEqual(list_records.load(MORTY.id, output.strip()).latest_status, status)

    def test_list_update_checks_fixed_rules_after_feedback_on_another_field(self) -> None:
        item = self.add()
        command = ("update", "--source", "nate", "--id", item.id, "--latest-status")
        refused = review.QuestionReviewFailed("", ("Name the panel.",))
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", side_effect=[
                  review.QuestionAccepted("The panel opens."), refused,
              ]) as reader):
            code, _, errors = self.command(*command, "The panel opens.", "--done-when", "It stays open.")
            self.assertEqual(code, 1)
            self.assertIn("done_when: Revise the list field draft.", errors)
            reader.side_effect = None
            reader.return_value = refused
            # The item has its one refusal, so the fixed rule applies and the model gives no second review.
            code, _, errors = self.command(*command, "Read /tmp/proof.txt.")
            self.assertEqual(code, 1)
            self.assertIn("omit-file-path: /tmp/proof.txt", errors)
            self.assertNotIn("Name the panel.", errors)
            self.assertEqual(list_records.load(MORTY.id, item.id), item)
            self.assertEqual(reader.call_count, 2)
            status = "It opens on the right."
            self.assertEqual(self.command(*command, status), (0, "", ""))
            self.assertEqual(reader.call_count, 2)
            self.assertEqual(list_records.load(MORTY.id, item.id).latest_status, status)

    def test_one_refusal_covers_all_fields_of_an_item(self) -> None:
        """List 2474: after one refusal of an update or an add, no field gets a second refusal."""
        def answer(_key: review.QuestionKey, words: str, **_options: object) -> review.QuestionOutcome:
            if words.startswith("Accepted"):
                return review.QuestionAccepted(words)
            return review.QuestionReviewFailed(words, ("Name the check.",))

        item = self.add()
        update = ("update", "--source", "nate", "--id", item.id)
        add = ("add", "--item-type", "Bug", "--source", "nate", "--owner", RUNNER.id)
        for name, command in (("update", update), ("add", add)):
            with (self.subTest(name), patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify" / name)}),
                  patch.object(review, "review_question", side_effect=answer) as reader):
                first = (*command, "--title", "Accepted title", "--latest-status", "Accepted status.",
                         "--next-step", "Check it.")
                code, _, errors = self.command(*first)
                self.assertEqual(code, 1)
                self.assertIn("next_step: Revise the list field draft. Name the check.", errors)
                self.assertNotIn("latest_status:", errors)
                calls = reader.call_count
                # The field that passed changes, and the refused field changes: neither gets a second refusal.
                second = (*command, "--title", "Fix the check", "--latest-status", "The check runs.",
                          "--next-step", "Check the page.")
                code, _, errors = self.command(*second)
                self.assertEqual((code, errors), (0, ""))
                self.assertEqual(reader.call_count, calls)

    def test_one_answer_shows_all_faults_and_limits(self) -> None:
        """List 2474: a text, fixed rule and length fault in two fields give one answer, and the corrected call saves."""
        limit = LIST_TEXT_LIMITS["max_chars.next_step"]
        long_step = "Read /tmp/proof.txt. " + "x" * limit
        four = "The fix is in. It is small. It merges today. You do nothing."
        refused = review.QuestionReviewFailed("", ("Name the fix.",))
        update = ("update", "--source", "nate", "--id", self.add().id)
        add = ("add", "--item-type", "Bug", "--source", "nate", "--owner", RUNNER.id, "--title", "Fix the page")
        for name, command, fields in (("update", update, 2), ("add", add, 3)):
            with (self.subTest(name), patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify" / name)}),
                  patch.object(review, "review_question", return_value=refused) as reader):
                code, _, errors = self.command(*command, "--latest-status", four, "--next-step", long_step)
                self.assertEqual(code, 1)
                findings, _, limits = errors.partition("Keep the length limits:")
                # The answer shows the next step before the latest status.
                step, _, status = findings.partition("latest_status: ")
                self.assertIn("next_step: ", step)
                self.assertIn("point-at-most-three-sentences: ", status)
                self.assertIn(f"--next-step limit is {limit} characters", step)
                self.assertIn("omit-file-path: /tmp/proof.txt", step)
                self.assertTrue("Name the fix." in status and "Name the fix." in step, errors)
                self.assertEqual("Keep the length limits:" + limits, REFUSAL_LIMITS + "\n")
                # One model call for each sent field, and none for the corrected call.
                self.assertEqual(reader.call_count, fields)
                self.assertEqual(self.command(*command, "--latest-status", four, "--next-step", "It merges today.")[::2],
                                 (0, ""))
                self.assertEqual(reader.call_count, fields)

    def test_an_unreadable_limit_of_another_field_adds_no_refusal(self) -> None:
        self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(self.list_config.parent)}))
        item = self.add()
        settings = self.list_config.read_text(encoding="utf-8")
        old = f"max_chars.evidence_line={LIST_TEXT_LIMITS['max_chars.evidence_line']}"
        self.assertIn(old, settings)
        _ = self.list_config.write_text(settings.replace(old, "max_chars.evidence_line=0"), encoding="utf-8")
        code, _, errors = self.command("update", "--source", "nate", "--id", item.id, "--next-step", "Read /tmp/proof.txt.")
        self.assertEqual(code, 1)
        self.assertIn("omit-file-path: /tmp/proof.txt", errors)
        self.assertIn(f"--next-step {LIST_TEXT_LIMITS['max_chars.next_step']} characters", errors)
        self.assertNotIn("--evidence", errors)
        self.assertEqual(self.command("update", "--source", "nate", "--id", item.id, "--next-step", "Read the proof."), (0, "", ""))

    def test_a_fixed_rule_refusal_is_the_one_refusal(self) -> None:
        """List 2474: a sentence or length refusal also gives the review, and the next call that keeps the rules saves."""
        limit = LIST_TEXT_LIMITS["max_chars.latest_status"]
        four = "The fix is in. It is small. It merges today. You do nothing."
        cases = (("sentences", four, "point-at-most-three-sentences"),
                 ("length", "The fix is in. " + "x" * limit, "--latest-status limit is"))
        refused = review.QuestionReviewFailed("", ("Name the fix.",))
        for name, first, rule in cases:
            with self.subTest(name), patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify" / name)}):
                item = self.add()
                command = ("update", "--source", "nate", "--id", item.id, "--latest-status")
                with patch.object(review, "review_question", return_value=refused) as reader:
                    code, _, errors = self.command(*command, first)
                    self.assertEqual(code, 1)
                    self.assertIn(rule, errors)
                    self.assertIn("Name the fix.", errors)
                    self.assertEqual(list_records.load(MORTY.id, item.id), item)
                    status = "The fix is in. It merges today. You do nothing."
                    self.assertEqual(self.command(*command, status), (0, "", ""))
                    reader.assert_called_once()
                self.assertEqual(list_records.load(MORTY.id, item.id).latest_status, status)

    def test_a_save_of_another_field_keeps_the_one_refusal_of_a_field(self) -> None:
        """List 2474: an edited field is refused one time, also after a save of another field."""
        item = self.add()
        arguments = ("update", "--source", "nate", "--id", item.id)
        status = "The page opens."

        def answer(_key: review.QuestionKey, words: str, **_options: object) -> review.QuestionOutcome:
            if words == status:
                return review.QuestionAccepted(words)
            return review.QuestionReviewFailed(words, ("Name the check.",))

        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", side_effect=answer) as reader):
            code, _, errors = self.command(*arguments, "--next-step", "Check it.")
            self.assertEqual(code, 1)
            self.assertIn("next_step: Revise the list field draft. Name the check.", errors)
            # The item has its one refusal, so the status saves without a model review.
            self.assertEqual(self.command(*arguments, "--latest-status", status), (0, "", ""))
            step = "Check the page."
            self.assertEqual(self.command(*arguments, "--next-step", step), (0, "", ""))
            self.assertEqual(reader.call_count, 1)
            code, _, errors = self.command(*arguments, "--next-step", "Check the page again.")
            self.assertEqual(code, 1)
            self.assertIn("next_step: Revise the list field draft.", errors)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.latest_status, saved.next_step), (status, step))

    def test_the_save_of_another_caller_keeps_the_one_refusal(self) -> None:
        """List 2474: the refusal of a caller stays after another caller saves the same field."""
        item = self.add()
        refused = review.QuestionReviewFailed("", ("Name the check.",))
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", return_value=refused) as reader):
            with patch.dict(os.environ, {"CODEX_THREAD_ID": RUNNER.current_session}):
                code, _, errors = self.command("update", "--id", item.id, "--next-step", "Check it.")
            self.assertEqual(code, 1)
            self.assertIn("next_step: Revise the list field draft. Name the check.", errors)
            reader.return_value = review.QuestionAccepted("Check the page.")
            self.assertEqual(self.command("update", "--source", "nate", "--id", item.id,
                                          "--next-step", "Check the page."), (0, "", ""))
            self.assertEqual(reader.call_count, 2)
            reader.return_value = refused
            step = "Check the page again."
            with patch.dict(os.environ, {"CODEX_THREAD_ID": RUNNER.current_session}):
                self.assertEqual(self.command("update", "--id", item.id, "--next-step", step), (0, "", ""))
            self.assertEqual(reader.call_count, 2)
        self.assertEqual(list_records.load(MORTY.id, item.id).next_step, step)

    def test_two_new_items_of_one_caller_keep_their_own_refusal(self) -> None:
        """List 2474: the refusal of one new item does not spend or clear the one refusal of another."""
        def answer(_key: review.QuestionKey, words: str, **_options: object) -> review.QuestionOutcome:
            if words.startswith("Refused"):
                return review.QuestionReviewFailed(words, ("Name the check.",))
            return review.QuestionAccepted(words)

        first = ("add", "--item-type", "Bug", "--source", "nate", "--owner", RUNNER.id,
                 "--latest-status", "The page is slow.", "--next-step", "You do nothing.")
        second = ("add", "--item-type", "Enhancement", "--source", "nate", "--owner", RUNNER.id,
                  "--latest-status", "The row shows a token.", "--next-step", "Refused step.")
        four = "The row is gone. The alert is gone. The token stays. The page is fast."
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", side_effect=answer) as reader):
            code, _, errors = self.command(*first, "--title", "Refused title")
            self.assertEqual(code, 1)
            self.assertIn("title: Revise the list field draft. Name the check.", errors)
            # The other item gets its own model review, so one refusal names the model and fixed-rule findings.
            code, _, errors = self.command(*second, "--title", "Remove the token row", "--done-when", four)
            self.assertEqual(code, 1)
            self.assertIn("next_step: Revise the list field draft. Name the check.", errors)
            self.assertIn("done_when: Revise the list field draft. point-at-most-three-sentences", errors)
            calls = reader.call_count
            code, out, errors = self.command(*first, "--title", "Make the page fast")
            self.assertEqual((code, errors), (0, ""))
            # The filed item clears only its own refusal, so the edit of the other item passes.
            three = "The row is gone. The alert is gone. The token stays."
            code, out, errors = self.command(*second, "--title", "Remove the token row", "--done-when", three)
            self.assertEqual((code, errors), (0, ""))
            self.assertEqual(reader.call_count, calls)
            self.assertEqual(list_records.load(MORTY.id, out.strip()).next_step, "Refused step.")

    def test_a_filed_item_with_the_same_settings_keeps_the_refusal_of_another(self) -> None:
        """List 2474: a save of a second item with the same settings does not cause a second refusal of the first."""
        refused = review.QuestionReviewFailed("", ("Name the check.",))
        add = ("add", "--item-type", "Bug", "--source", "nate", "--owner", RUNNER.id)
        done = ("--done-when", "The page opens at once.")
        for name, step in (("saved", "You do nothing."), ("refused", "Read /tmp/proof.txt.")):
            with (self.subTest(name), patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify" / name)}),
                  patch.object(review, "review_question", return_value=refused) as reader):
                code, _, errors = self.command(*add, "--title", "Make the page fast", "--next-step", "Check it.", *done)
                self.assertEqual(code, 1)
                self.assertIn("next_step: Revise the list field draft. Name the check.", errors)
                self.assertEqual(reader.call_count, 3)
                with patch.object(the_list, "now", return_value=START + timedelta(minutes=30)):
                    code, _, errors = self.command(*add, "--title", "Remove the token row", "--next-step", step)
                    if name == "saved":
                        self.assertEqual((code, errors), (0, ""))
                    else:
                        self.assertEqual(code, 1)
                        self.assertIn("omit-file-path: /tmp/proof.txt", errors)
                        code, _, errors = self.command(*add, "--title", "Remove the token row", "--next-step", "Read the proof.")
                        self.assertEqual((code, errors), (0, ""))
                    code, _, errors = self.command(*add, "--title", "Open the page fast", "--next-step", "Check the page.",
                                                   "--done-when", "The page opens in one second.")
                    self.assertEqual((code, errors), (0, ""))
                    self.assertEqual(reader.call_count, 3)
                with patch.object(the_list, "now", return_value=START + timedelta(hours=2)):
                    code, _, errors = self.command(*add, "--title", "Show the date", "--next-step", "Check the date.")
                self.assertEqual(code, 1)
                self.assertIn("Name the check.", errors)

    def test_refused_add_settings_expire_but_text_matches_stay(self) -> None:
        add = ("add", "--item-type", "Bug", "--source", "nate", "--owner", RUNNER.id, "--title")
        refused = review.QuestionReviewFailed("", ("Name the check.",))
        with self.list_config.open("a", encoding="utf-8") as config:
            _ = config.write("# whole: 1..1440\nrefused_add.settings_keep_minutes=5\n")
        for name in ("expired", "old format"):
            state = self.root / "notify" / name
            with (self.subTest(name), patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(state),
                                                             "CONF_DIR": str(self.list_config.parent)}),
                  patch.object(review, "review_question", return_value=refused) as reader):
                self.assertEqual(self.command(*add, "Fast page")[0], 1)
                if name == "old format":
                    record, = (state / "console-refusals/new-items").glob("*/[!.]*")
                    marks = record.read_text(encoding="utf-8").splitlines()
                    _ = record.write_text("".join(mark.partition("@")[0] + "\n" for mark in marks), encoding="utf-8")
                else:
                    with patch.object(the_list, "now", return_value=START + timedelta(minutes=4)):
                        self.assertEqual(self.command(*add, "Show the date")[::2], (0, ""))
                minutes = 5 if name == "expired" else 1
                with patch.object(the_list, "now", return_value=START + timedelta(minutes=minutes)):
                    code, _, errors = self.command(*add, "Open the page fast")
                    self.assertEqual(code, 1)
                    self.assertIn("Name the check.", errors)
                    self.assertEqual(self.command("add", "--item-type", "Task", "--source", "nate", "--owner", RUNNER.id,
                                                  "--title", "Fast page")[::2], (0, ""))
                    self.assertEqual(reader.call_count, 2)

    def test_a_second_item_with_the_same_next_step_keeps_the_refusal_of_the_first(self) -> None:
        """List 2237: two items with the same settings and next step are not one item, so each gets one refusal at most."""
        refused = review.QuestionReviewFailed("", ("Name the check.",))
        add = ("add", "--item-type", "Bug", "--source", "nate", "--owner", RUNNER.id, "--next-step", "You do nothing.")
        first = (*add, "--title", "Make the page fast", "--latest-status")
        second = (*add, "--title", "Remove the token row", "--latest-status", "The row shows a token.")
        for name, refuse_second in (("saved at once", False), ("refused by a fixed rule", True)):
            with (self.subTest(name), patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify" / name)}),
                  patch.object(review, "review_question", return_value=refused)):
                code, _, errors = self.command(*first, "The page is slow.")
                self.assertEqual(code, 1)
                self.assertIn("latest_status: Revise the list field draft. Name the check.", errors)
                if refuse_second:
                    code, _, errors = self.command(*second, "--done-when", "Read /tmp/proof.txt.")
                    self.assertEqual(code, 1)
                    self.assertIn("omit-file-path: /tmp/proof.txt", errors)
                    self.assertNotIn("Name the check.", errors)
                code, _, errors = self.command(*second, "--done-when", "The row is gone.")
                self.assertEqual((code, errors), (0, ""))
                code, out, errors = self.command(*first, "The page opens after 9 seconds.")
                self.assertEqual((code, errors), (0, ""))
                self.assertEqual(list_records.load(MORTY.id, out.strip()).latest_status, "The page opens after 9 seconds.")
                with patch.object(the_list, "now", return_value=START + timedelta(hours=2)):
                    code, _, errors = self.command(*add, "--title", "Show the date")
                self.assertEqual(code, 1)
                self.assertIn("Name the check.", errors)

    def test_a_new_title_with_the_same_status_is_an_edit(self) -> None:
        """List 2237: a corrected call can change the title and the settings."""
        same = ("add", "--source", "nate", "--owner", RUNNER.id, "--latest-status", "The page opens after 9 seconds.")
        refused = review.QuestionReviewFailed("", ("Name the check.",))
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", return_value=refused)):
            code, _, errors = self.command(*same, "--item-type", "Bug", "--title", "Fast page")
            self.assertEqual(code, 1)
            self.assertIn("title: Revise the list field draft. Name the check.", errors)
            code, _, errors = self.command(*same, "--item-type", "Task", "--title", "Make the page fast")
            self.assertEqual((code, errors), (0, ""))

    def test_an_edit_with_a_new_title_and_type_uses_the_whole_refusal(self) -> None:
        """List 2237: after the edit is saved, a different item with the first settings gets its own review."""
        add = ("add", "--source", "nate", "--owner", RUNNER.id, "--item-type")
        status = ("--latest-status", "The page opens after 9 seconds.")
        refused = review.QuestionReviewFailed("", ("Name the check.",))
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", return_value=refused)):
            self.assertEqual(self.command(*add, "Bug", "--title", "Fast page", *status)[0], 1)
            code, _, errors = self.command(*add, "Task", "--title", "Make the page fast", *status)
            self.assertEqual((code, errors), (0, ""))
            with patch.object(the_list, "now", return_value=START + timedelta(hours=2)):
                code, _, errors = self.command(*add, "Bug", "--title", "Show the date", "--latest-status", "The row has no date.")
            self.assertEqual(code, 1)
            self.assertIn("title: Revise the list field draft. Name the check.", errors)

    def test_a_refused_add_keeps_its_draft_when_a_parallel_save_removes_the_earlier_draft(self) -> None:
        """List 2237: the corrected call gets no second model refusal."""
        add = ("add", "--item-type", "Bug", "--source", "nate", "--owner", RUNNER.id)
        second = (*add, "--title", "Remove the token row", "--latest-status", "The row shows a token.", "--done-when")
        refused = review.QuestionReviewFailed("", ("Name the check.",))
        first = (*add, "--title", "Make the page fast")
        field_key = console_text.draft_field_key

        def remove_before_check(draft: review.QuestionKey, field: str) -> review.QuestionKey:
            # Save the first item after the second call selects its draft and before it checks the fields.
            if field == "latest_status":
                self.assertEqual(self.command(*first)[::2], (0, ""))
            return field_key(draft, field)

        for name, done in (("refused", "Read /tmp/proof.txt."), ("saved", "The row is gone.")):
            with (self.subTest(name), patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify" / name)}),
                  patch.object(review, "review_question", return_value=refused) as reader):
                before = len(the_list.records(MORTY.id))
                self.assertEqual(self.command(*first)[0], 1)
                with patch.object(console_text, "draft_field_key", side_effect=remove_before_check):
                    code, _, errors = self.command(*second, done)
                if name == "refused":
                    self.assertEqual(code, 1)
                    self.assertIn("omit-file-path: /tmp/proof.txt", errors)
                    code, _, errors = self.command(*second, "The row is gone.")
                self.assertEqual((code, errors), (0, ""))
                self.assertEqual(len(the_list.records(MORTY.id)), before + 2)
                reader.assert_called_once()

    def test_items_of_two_units_do_not_share_a_refusal(self) -> None:
        """List 2474: a new item of another unit gets its own review and keeps the refusal of the first item."""
        refused = review.QuestionReviewFailed("", ("Name the check.",))
        add = ("add", "--item-type", "Bug", "--source", "nate", "--owner", RUNNER.id, "--unit")
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", return_value=refused)):
            for unit, title in (("queue", "Make the page fast"), ("aws", "Remove the token row")):
                code, _, errors = self.command(*add, unit, "--title", title)
                self.assertEqual(code, 1)
                self.assertIn("Name the check.", errors)
            for unit, title in (("aws", "Remove the row"), ("queue", "Open the page fast")):
                code, _, errors = self.command(*add, unit, "--title", title)
                self.assertEqual((code, errors), (0, ""))

    def second_refusal_rules(self, first: tuple[str, ...], second: tuple[str, ...]) -> tuple[set[str], set[str]]:
        """Run a model refusal, then an edit that breaks a fixed rule. Return the rules each refusal names."""
        rules = re.compile(r"[a-z]+(?:-[a-z]+){2,}")
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question",
                           return_value=review.QuestionReviewFailed("", ("Split the first sentence.",)))):
            code, _, before = self.command(*first)
            self.assertEqual(code, 1)
            self.assertIn("Split the first sentence.", before)
            code, _, after = self.command(*second)
            self.assertEqual(code, 1)
        return set(rules.findall(before)), set(rules.findall(after))

    def test_a_second_refusal_names_no_new_rule(self) -> None:
        """List 2474: a model refusal names the fixed rules, so the edit that breaks one is no new rule."""
        three = "The fix and its test go in one change. It is small. It merges today."
        four = "The fix goes in one change. Its test too. It is small. It merges today."
        path = "Read config/accounts.conf for the delay."
        item = self.add()
        update = ("update", "--source", "nate", "--id", item.id, "--latest-status")
        ask = ("ask", item.id, "--kind", "go", "--target", OWNER.id, "--what", "Merge the fix.", "--why")
        add = ("add", "--item-type", "Task", "--source", "nate", "--owner", RUNNER.id, "--title", "Rename the delay",
               "--next-step")
        for name, first, second, rule in (("update", (*update, three), (*update, path), "omit-file-path"),
                                          ("ask", (*ask, three), (*ask, four), "point-at-most-three-sentences"),
                                          ("add", (*add, "Read the delay."), (*add, path), "omit-file-path")):
            with self.subTest(name):
                before, after = self.second_refusal_rules(first, second)
                self.assertIn(rule, after)
                self.assertLessEqual(after, before)

    def test_list_fields_accept_edits_after_one_model_refusal(self) -> None:
        item = self.add()
        arguments = ("update", "--source", "nate", "--id", item.id)
        first = ("--latest-status", "The page changed.", "--next-step", "Check the result.")
        revised = ("--latest-status", "The preview stays open.", "--next-step", "Check the preview.")
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question",
                           return_value=review.QuestionReviewFailed("", ("Name the change.",))) as reader):
            code, _, errors = self.command(*arguments, *first)
            self.assertEqual(code, 1)
            self.assertIn("latest_status: Revise the list field draft.", errors)
            self.assertIn("next_step: Revise the list field draft.", errors)
            self.assertIn("Name the change.", errors)
            self.assertEqual(list_records.load(MORTY.id, item.id), item)
            limit = LIST_TEXT_LIMITS["max_chars.latest_status"]
            for _ in range(2):
                code, _, errors = self.command(*arguments, "--latest-status", "x" * (limit + 1))
                self.assertEqual(code, 1)
                self.assertIn("--latest-status limit is", errors)
            self.assertEqual(self.command(*arguments, *revised), (0, "", ""))
            self.assertEqual(reader.call_count, 2)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.latest_status, saved.next_step), (revised[1], revised[3]))

    def test_list_add_accepts_a_repeat_after_model_feedback(self) -> None:
        command = ("add", "--item-type", "Task", "--source", "nate", "--owner", RUNNER.id)
        refused = review.QuestionReviewFailed("", ("Name the panel.",))
        with patch.object(review, "review_question", return_value=refused) as reader:
            for number, (title, step) in enumerate((("Keep the icons visible", "Open the panel."),
                                                    ("Keep the settings icons visible", ""),
                                                    ("Show the current image", "Open the image."))):
                # A save that shares no text leaves the refusal to the first texts, so each case has its own state.
                with (self.subTest(title=title),
                      patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify" / str(number))})):
                    before = the_list.records(MORTY.id)
                    reader.reset_mock()
                    first = (*command, "--title", "Keep the icons visible", "--next-step", "Open the panel.")
                    code, _, errors = self.command(*first)
                    self.assertEqual(code, 1)
                    self.assertIn("title: Revise the list field draft. Name the panel.", errors)
                    self.assertIn("next_step: Revise the list field draft. Name the panel.", errors)
                    self.assertEqual(the_list.records(MORTY.id), before)
                    retry = (*command, "--title", title)
                    if step:
                        retry += ("--next-step", step)
                    code, output, errors = self.command(*retry)
                    self.assertEqual((code, errors), (0, ""))
                    self.assertEqual(reader.call_count, 2)
                    saved = list_records.load(MORTY.id, output.strip())
                    self.assertEqual((saved.title, saved.next_step), (title, step))

    def test_cli_add_and_update_check_title_length_before_saving(self) -> None:
        title = "Review the source ".ljust(200, "x")
        for action in ("add", "update"):
            with self.subTest(action=action):
                command = (("add", "--source", "nate", "--owner", RUNNER.id, "--item-type", "Task") if action == "add"
                           else ("update", "--source", "nate", "--id", self.add().id))
                before = the_list.records(MORTY.id)
                code, output, error = self.command(*command, "--title", title + "x")
                self.assertEqual((code, output), (1, ""))
                self.assertIn("A title has 201 characters. The limit is 200.", error)
                self.assertIn("A title states the work to do. A Bug title states the fix.", error)
                self.assertIn("An Enhancement title states the new ability. Put results and details in the status.", error)
                self.assertEqual(the_list.records(MORTY.id), before)
                code, output, error = self.command(*command, "--title", title)
                self.assertEqual((code, error), (0, ""))
                identity = output.strip() if action == "add" else command[-1]
                self.assertEqual(list_records.load(MORTY.id, identity).title, title)

    def test_studio_checks_changed_title_length_before_saving(self) -> None:
        item = self.add()
        title = "Review the source ".ljust(200, "x")
        request = uuid4().hex
        with self.assertRaisesRegex(list_records.ListError, "201 characters.*limit is 200.*work to do"):
            _ = the_list.save_title(MORTY.id, item.id, request, item.title, title + "x")
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        settings = self.list_config.read_text()
        with patch.dict(os.environ, {"CONF_DIR": str(self.list_config.parent)}):
            _ = self.list_config.write_text(settings.replace("max_chars.title=200", "max_chars.title=invalid"))
            with self.assertRaises(conf.Unusable):
                _ = the_list.save_title(MORTY.id, item.id, request, item.title, title)
            _ = self.list_config.write_text(settings)
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        saved = the_list.save_title(MORTY.id, item.id, request, item.title, title)
        self.assertEqual(saved.title, title)

    def test_cli_title_limit_applies_before_and_after_a_model_refusal(self) -> None:
        item = self.add()
        command = ("update", "--source", "nate", "--id", item.id, "--title")
        too_long = "Review the source ".ljust(201, "x")
        refused = review.QuestionReviewFailed("", ("Name the source.",))
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", return_value=refused) as reader):
            # The limit refusal is the one refusal, so it also gives the review.
            code, _, error = self.command(*command, too_long)
            self.assertEqual(code, 1)
            self.assertIn("A title has 201 characters. The limit is 200.", error)
            self.assertIn("Name the source.", error)
            code, _, error = self.command(*command, too_long)
            self.assertEqual(code, 1)
            self.assertIn("A title has 201 characters. The limit is 200.", error)
            self.assertEqual(list_records.load(MORTY.id, item.id), item)
            self.assertEqual(self.command(*command, "Review the layout source"), (0, "", ""))
            reader.assert_called_once()
        self.assertEqual(list_records.load(MORTY.id, item.id).title, "Review the layout source")

    def test_old_long_title_loads_and_survives_status_updates(self) -> None:
        title = "Review the source ".ljust(201, "x")
        item = self.add(title)
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        self.assertEqual(self.command("update", "--source", "nate", "--id", item.id,
                                      "--latest-status", "The source is ready."), (0, "", ""))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.title, saved.latest_status), (title, "The source is ready."))
        self.assertEqual(the_list.save_title(MORTY.id, item.id, uuid4().hex, title, title).title, title)

    def test_done_when_saves_every_result_on_add_and_update(self) -> None:
        done = ("The operator can open the List, find the correct item, and see who owns the next step. "
                "The producer can update that step and confirm that the List shows the new text after a reload.")
        code, output, error = self.command("add", "--item-type", "Task", "--source", "nate", "--title", "Deliver the List",
                                           "--owner", RUNNER.id, "--done-when", done)
        self.assertEqual((code, error), (0, ""))
        identity = output.strip()
        self.assertEqual(list_records.load(MORTY.id, identity).done_when, done)
        updated = done + " The change record includes the review result."
        self.assertEqual(self.command("update", "--source", "nate", "--id", identity, "--done-when", updated),
                         (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, identity).done_when, updated)

    def test_old_long_text_remains_readable_and_survives_other_updates(self) -> None:
        status = "s" * (LIST_TEXT_LIMITS["max_chars.latest_status"] + 1)
        step = "n" * (LIST_TEXT_LIMITS["max_chars.next_step"] + 1)
        done = ("The producer can find the release checklist in the List and confirm that the review, "
                "the browser check, and the final approval are complete before closing the item.")
        evidence = "e" * (LIST_TEXT_LIMITS["max_chars.evidence_line"] + 1)
        item = self.add(changes={"latest_status": status, "next_step": step, "done_when": done, "evidence": evidence})
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        code, output, error = self.command("list", "--latest-status")
        self.assertEqual((code, error), (0, ""))
        self.assertIn(status, output)
        self.assertIn(step, output)
        self.assertEqual(self.command("update", "--id", item.id, "--source", "nate", "--title", "New title",
                                      "--add-evidence", "New fact."), (0, "", ""))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.latest_status, saved.next_step, saved.evidence),
                         (status, step, evidence + "\nNew fact."))
        self.assertEqual(saved.done_when, done)

    def test_text_limit_uses_the_current_config_and_refuses_bad_settings(self) -> None:
        self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(self.list_config.parent)}))
        item = self.add()
        for setting in ("", "# whole: 1..\nmax_chars.latest_status=0\n"):
            with self.subTest(setting=setting):
                _ = self.list_config.write_text(LIST_CACHE_SETTINGS + setting)
                self.assertEqual(self.command("update", "--id", item.id, "--source", "nate", "--latest-status", "ok"),
                                 (1, "", f"the_list: --latest-status needs a valid max_chars.latest_status in "
                                         + f"{self.list_config}\n"))
                self.assertEqual(list_records.load(MORTY.id, item.id), item)
        _ = self.list_config.write_text(LIST_CACHE_SETTINGS + "# whole: 1..\nmax_chars.latest_status=2\n")
        self.assertEqual(self.command("update", "--id", item.id, "--source", "nate", "--latest-status", "ok"),
                         (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).latest_status, "ok")

    def test_eta_accepts_the_agreed_forms_on_add_and_update(self) -> None:
        zone_name = "America/New_York"
        zone = ZoneInfo(zone_name)
        cases = (
            ("Nov 19", date(2026, 11, 19)),
            ("Nov 19 14:30 EST", datetime(2026, 11, 19, 14, 30, tzinfo=zone)),
            ("Jan 2", date(2027, 1, 2)),
            ("Jul 4 14:30 EDT", datetime(2026, 7, 4, 14, 30, tzinfo=zone)),
            ("No ETA yet", "No ETA yet"),
            ("Delivered", "Delivered"),
        )
        with patch.dict(os.environ, {"USER_ZONE": zone_name}):
            for action in ("add", "update"):
                for text, expected in cases:
                    with self.subTest(action=action, eta=text):
                        if action == "add":
                            command = ("add", "--item-type", "Task", "--title", "Check the ETA", "--owner", RUNNER.id)
                            code, output, error = self.command(*command, "--source", "nate", "--eta", text)
                            self.assertEqual((code, error), (0, ""))
                            identity = output.strip()
                        else:
                            identity = self.add().id
                            command = ("update", "--id", identity)
                            self.assertEqual(self.command(*command, "--source", "nate", "--eta", text), (0, "", ""))
                        saved = list_records.load(MORTY.id, identity)
                        self.assertEqual(saved.eta, expected)
                        if text == "Delivered":
                            result, output, error = self.command(*command, "--source", "nate", "--eta", text.lower())
                            self.assertEqual((result, output), (1, ""), error)
                            self.assertIn("put the reason in --latest-status", error)

    def test_date_only_eta_stores_a_plain_date_in_the_record_and_log(self) -> None:
        with patch.dict(os.environ, {"USER_ZONE": "America/New_York"}):
            result = self.command("add", "--item-type", "Task", "--title", "Check the ETA", "--owner", RUNNER.id,
                                  "--source", "nate", "--eta", "Nov 20")
        self.assertEqual(result, (0, "L1\n", ""))
        record = (list_records.folder(MORTY.id) / "L1.md").read_text()
        with self.subTest(where="record"):
            self.assertIn('\neta: "2026-11-20"\neta_kind: "time or status"\n', record)
        with self.subTest(where="log"):
            self.assertIn('"eta": {"value": "2026-11-20", "kind": "time or status"}', record)
        saved = list_records.load(MORTY.id, "L1")
        with self.subTest(where="read"):
            self.assertEqual(saved.eta, date(2026, 11, 20))
            self.assertIsInstance(saved.log[0].what, list_records.FieldChange)
            assert isinstance(saved.log[0].what, list_records.FieldChange)
            self.assertEqual(saved.log[0].what.fields.get("eta"), saved.eta)

    def test_eta_due_uses_the_next_local_day_for_a_date_and_the_end_of_a_range(self) -> None:
        cases = (
            (date(2026, 3, 8), datetime(2026, 3, 9, 4, tzinfo=UTC)),
            (date.max, None),
            (START, START),
            (list_records.EtaRange(START, START + timedelta(hours=1)), START + timedelta(hours=1)),
            (list_records.EtaStatus.NO_ETA_YET, None),
            (list_records.EtaDescription("After the merge"), None),
        )
        with patch.dict(os.environ, {"USER_ZONE": "America/New_York"}):
            for eta, expected in cases:
                with self.subTest(eta=eta):
                    self.assertEqual(the_list.eta_due(eta), expected)

    def test_eta_refuses_other_forms_on_add_and_update(self) -> None:
        item = self.add()
        commands = (
            ("add", "--item-type", "Task", "--title", "Check the ETA", "--owner", RUNNER.id),
            ("update", "--id", item.id),
        )
        with patch.dict(os.environ, {"USER_ZONE": "America/New_York"}):
            for command in commands:
                forms = ("Mon D", "Mon D HH:MM ZONE", "No ETA yet", "Delivered", "put the reason in --latest-status")
                for text, expected in (
                    ("about Nov 19", forms), ("2026-11-19T14:30-05:00/2026-11-20T14:30-05:00", forms),
                    ("After the merge", forms), ("Pending", forms), ("Nov 19 14:30 EDT", forms),
                    ("No time yet", (*forms, "Use No ETA yet in place of No time yet.")), ("paused", forms),
                    ("Waiting for nate", ('Use --mark "Needs me" with a sentence.',)),
                    ("Paused", ("Use --mark Paused.",)),
                ):
                    with self.subTest(action=command[0], eta=text):
                        result, output, error = self.command(*command, "--source", "nate", "--eta", text)
                        self.assertEqual((result, output), (1, ""))
                        for form in expected:
                            self.assertIn(form, error)
                        self.assertEqual(the_list.records(MORTY.id), [item])

    def test_old_eta_values_survive_an_update(self) -> None:
        old_values = (list_records.EtaRange(START, START + timedelta(hours=1)), START,
                      list_records.EtaDescription("After the merge"), list_records.EtaStatus.NOT_ASKED, list_records.EtaStatus.PENDING)
        for eta in old_values:
            with self.subTest(eta=eta):
                item = self.add(changes={"eta": eta})
                self.assertEqual(self.command("update", "--id", item.id, "--source", "nate", "--latest-status",
                                              "Checked."), (0, "", ""))
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(saved.eta, eta)
                self.assertEqual(saved.log[0], item.log[0])
                result, output, error = self.command("update", "--id", item.id, "--source", "nate",
                                                     "--eta", list_records.eta_text(eta))
                self.assertEqual((result, output), (1, ""), error)
                self.assertIn("put the reason in --latest-status", error)

    def test_producer_takes_a_producer_name_or_staff_id_and_shows_its_name(self) -> None:
        self.assertEqual(self.command("add", "--item-type", "Task", "--title", "Plan the year", "--owner", RUNNER.id, "--producer", "dwight",
                                      "--source", "nate"), (0, "L1\n", ""))
        self.assertEqual(list_records.load(MORTY.id, "L1").producer, OTHER.id)
        self.assertEqual(self.command("add", "--item-type", "Task", "--title", "Ship it", "--owner", RUNNER.id, "--source", "nate"), (0, "L2\n", ""))
        self.assertEqual(list_records.load(MORTY.id, "L2").producer, MORTY.id)
        self.assertEqual(self.command("update", "--id", "L2", "--producer", OTHER.id, "--source", "morty"), (0, "", ""))
        item = list_records.load(MORTY.id, "L2")
        self.assertEqual(item.producer, OTHER.id)
        self.assertEqual(item.log[-1].what, list_records.FieldChange("Updated", {"producer": OTHER.id}))
        self.assertEqual(self.command("update", "--id", "L2", "--producer", "morty", "--source", "morty"), (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, "L2").producer, MORTY.id)
        table = self.command("list")[1]
        self.assertIn("| 1 | show | dwight | Plan the year |", table)
        self.assertIn("| 2 | show | morty | Ship it |", table)

    def test_open_saves_refuse_an_old_producer_mark_even_with_a_supplied_snapshot(self) -> None:
        open_item = self.add("Update this")
        old_item = self.add("Close this", changes={"producer": OTHER.id})
        closed_item = self.add("Keep closed", changes={"producer": OTHER.id})
        closed_item = the_list.close(MORTY.id, closed_item.id, "Done", source="fixture")
        with staff.supplied_snapshot(staff.snapshot()):
            _ = legacy_producer_fixture(OTHER.id, "claude:sonnet:high")
            self.assertEqual(staff.snapshot().by_id(OTHER.id), OTHER)
            for arguments in (
                ("add", "--item-type", "Task", "--title", "Add this", "--owner", RUNNER.id, "--producer", OTHER.id),
                ("update", "--id", open_item.id, "--producer", OTHER.id),
                ("reopen", "--id", closed_item.id),
            ):
                with self.subTest(command=arguments[0]):
                    code, _, errors = self.command(*arguments, "--source", "fixture")
                    self.assertEqual(code, 1)
                    self.assertIn(f"{OTHER.name}: retired producer. Choose an active producer.", errors)
            self.assertEqual(the_list.records(MORTY.id, include_closed=True), [open_item, old_item, closed_item])
            closed = the_list.close(MORTY.id, old_item.id, "Done", source="fixture")
            self.assertEqual((closed.state, closed.producer), (list_records.ItemState.CLOSED, OTHER.id))
            self.assertEqual(list_records.load(MORTY.id, old_item.id), closed)

    def test_add_refuses_a_producer_without_a_staff_row(self) -> None:
        path = staff.record_path()
        members = staff.snapshot()
        for record_exists in (False, True):
            with self.subTest(record_exists=record_exists), staff.supplied_snapshot(members):
                if record_exists:
                    _ = path.write_text(staff.StaffSnapshot((MORTY, RUNNER)).encode(), encoding="utf-8")
                    with self.assertRaisesRegex(list_records.ListError, f"{OTHER.id}:.*no current producer staff row"):
                        _ = self.add(changes={"producer": OTHER.id})
                else:
                    path.unlink()
                    with self.assertRaises(staff.StaffAbsent):
                        _ = self.add(changes={"producer": OTHER.id})
                self.assertEqual(the_list.records(MORTY.id, include_closed=True), [])

    def test_move_open_producer_preserves_closed_items_and_retries_without_a_log_entry(self) -> None:
        current = self.add("Move this", changes={"producer": OTHER.id})
        closed = self.add("Keep this", changes={"producer": OTHER.id})
        closed = the_list.close(MORTY.id, closed.id, "Closed for this test", source="fixture")
        for _ in range(2):
            moved = the_list.move_open_producer(MORTY.id, current.id, OTHER.id, MORTY.id, source="agents retire")
            self.assertEqual(moved.producer, MORTY.id)
            self.assertEqual(len(moved.log), len(current.log) + 1)
            self.assertEqual(moved.log[-1].source, "agents retire")
            self.assertEqual(the_list.move_open_producer(MORTY.id, closed.id, OTHER.id, MORTY.id,
                                                        source="agents retire"), closed)
        notes = list_records.folder(MORTY.id) / "L-notes.md"
        _ = notes.write_text("# Notes\n")
        with the_list.require_no_open_producer_items(MORTY.id, OTHER.id):
            self.assertEqual(notes.read_text(), "# Notes\n")

    def test_owner_move_dry_run_lists_only_items_with_removed_staff_ids(self) -> None:
        removed = the_list.add(MORTY.id, "Owner was removed", owner=OWNER.id, source="fixture", changes={})
        _ = self.add("Current owner")
        _ = the_list.add(MORTY.id, "Legacy owner name", owner=staff.StaffId("old-name"),
                         source="fixture", changes={})
        _ = (list_records.folder(MORTY.id) / "L-notes.md").write_text("# Notes\n")
        _ = staff.record_path().write_text(staff.StaffSnapshot((MORTY, RUNNER)).encode())
        path = list_records.folder(MORTY.id) / f"{removed.id}.md"
        before = path.read_bytes(), path.stat().st_mtime_ns
        assignment = f"{OWNER.id}={RUNNER.name}"
        self.assertEqual(self.command("owner-move", "--to", assignment),
                         (0, f"{removed.id}  {removed.state}  {removed.title}  {OWNER.id} -> {RUNNER.name} ({RUNNER.id})\n", ""))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_owner_move_writes_one_log_and_keeps_closed_state_and_items_without_targets(self) -> None:
        removed = the_list.add(MORTY.id, "Closed item", owner=OWNER.id, source="fixture", changes={})
        removed = the_list.close(MORTY.id, removed.id, "Checked.", source="fixture")
        missing = the_list.add(MORTY.id, "No assignment", owner=OTHER.id, source="fixture", changes={})
        _ = staff.record_path().write_text(staff.StaffSnapshot((MORTY, RUNNER)).encode())
        assignment = f"{OWNER.id}={RUNNER.id}"
        no_target = f"{missing.id}  {missing.state}  {missing.title}  {OTHER.id} -> no target\n"
        with patch.object(the_list, "now", return_value=START + timedelta(days=1)):
            code, output, errors = self.command("owner-move", "--to", assignment, "--write")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(output, f"{removed.id}  Closed  {removed.title}  {OWNER.id} -> {RUNNER.name} ({RUNNER.id})\n"
                         + no_target)
        entry = list_records.ItemChange(START + timedelta(days=1), list_records.FieldChange("Updated", {"owner": RUNNER.id}),
                                    "owner-move")
        moved = replace(removed, owner=RUNNER.id, log=(*removed.log, entry))
        self.assertEqual(list_records.load(MORTY.id, removed.id), moved)
        self.assertEqual(list_records.load(MORTY.id, missing.id), missing)
        self.assertEqual(self.command("owner-move", "--to", assignment, "--write"), (0, no_target, ""))
        self.assertFalse(the_list.move_owner(MORTY.id, removed.id, OWNER.id, OTHER.id, source="fixture"))
        self.assertEqual(list_records.load(MORTY.id, removed.id), moved)

    def test_owner_move_refuses_a_target_that_is_not_a_showrunner(self) -> None:
        removed = the_list.add(MORTY.id, "Owner was removed", owner=OWNER.id, source="fixture", changes={})
        _ = staff.record_path().write_text(staff.StaffSnapshot((MORTY, RUNNER, OTHER)).encode())
        code, output, errors = self.command("owner-move", "--write", "--to", f"{OWNER.id}={RUNNER.name}",
                                            "--to", f"{OWNER.id}={OTHER.name}")
        self.assertEqual((code, output), (1, ""))
        self.assertIn(f"{OTHER.name}: choose a live showrunner.", errors)
        self.assertEqual(list_records.load(MORTY.id, removed.id), removed)

    def test_assignment_sends_both_notices_after_save(self) -> None:
        item = self.add("Old title", changes={"latest_status": "The build is complete."})
        _ = the_list.park(MORTY.id, item.id, START + timedelta(days=1), source="morty")
        launcher = "~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py"

        def check_saved(recipient: staff.StaffRow, text: str) -> None:
            identity = "L2" if "item 2:" in text else item.id
            saved = list_records.load(MORTY.id, identity)
            self.assertEqual((saved.title, saved.owner, saved.producer), ("Build plan", RUNNER.id, OTHER.id))
            self.record_notice(recipient, text)

        with patch.object(the_list, "_send_assignment_notice", side_effect=check_saved):
            self.assertEqual(self.command("update", "--id", item.id, "--title", "Build plan", "--producer", OTHER.id,
                                          "--source", "morty"), (0, "", ""))
            self.assertEqual(self.command("add", "--item-type", "Task", "--title", "Build plan", "--owner", RUNNER.id, "--producer", "dwight",
                                          "--source", "morty"), (0, "L2\n", ""))

        for number in (1, 2):
            with self.subTest(number=number):
                producer, showrunner = self.notices[(number - 1) * 2:number * 2]
                self.assertEqual(producer, (OTHER.id, f"You are the producer of item {number}: Build plan. "
                    + f"Its showrunner is show.\nRun `{launcher} list --all --latest-status` to read it. "
                    + f"Run `{launcher} update --id L{number} --source dwight` to update it. "
                    + "Use any of `--title`, `--done-when`, `--unit`, `--latest-status`, `--next-step`, "
                    + "`--eta`, `--state`, `--next-check`, `--owner`, `--producer`, `--related-to`, `--blocked-by`, "
                    + "`--evidence`, `--add-evidence`, `--needs-me-sentence`, `--item-type`, `--description`, "
                    + "`--mark`, `--clear-mark`."))
                self.assertEqual(showrunner, (RUNNER.id, f"dwight is the producer of item {number}: Build plan. "
                    + "Send design questions on this item to dwight."))
        self.assertEqual(len(self.notices), 4)
        read_command = self.notices[0][1].split("`")[1]
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session, "USER_ZONE": "America/New_York"}):
            result, output, error = self.command(*read_command.split()[2:])
        self.assertEqual((result, error), (0, ""))
        self.assertIn("| Latest status |", output)
        self.assertIn("| 1 | show | dwight | Build plan | New; parked until", output)
        self.assertIn("| The build is complete. · 13:00 EST |", output)
        with self.subTest(owner="producer"):
            owned = the_list.add(MORTY.id, "Producer's plan", owner=BOB.id, source="nate",
                                 changes={"producer": OTHER.id})
            errors = io.StringIO()
            with redirect_stderr(errors):
                result = the_list.notify_producer_assignment(owned, MORTY.id, MORTY.id, caller=MORTY.id)
            self.assertEqual((result, errors.getvalue()), (0, ""))
            (notice,) = self.notices[4:]
            self.assertEqual(notice[0], OTHER.id)
            self.assertIn("You are the producer of item 3: Producer's plan.", notice[1])

    def test_assignment_sends_no_notice_for_same_producer_or_morty(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        self.assertEqual(self.command("update", "--id", item.id, "--producer", "dwight", "--next-step", "Read the plan.",
                                      "--source", "morty"), (0, "", ""))
        self.assertEqual(self.command("update", "--id", item.id, "--producer", "morty", "--source", "morty"), (0, "", ""))
        self.assertEqual(self.command("add", "--item-type", "Task", "--title", "New item", "--owner", RUNNER.id, "--producer", "morty",
                                      "--source", "morty"), (0, "L2\n", ""))
        self.assertEqual(self.notices, [])

    def test_assignment_reports_failed_notice_and_keeps_assignment(self) -> None:
        item = self.add()

        def refuse_producer(recipient: staff.StaffRow, text: str) -> None:
            self.record_notice(recipient, text)
            if recipient.id == OTHER.id:
                raise OSError("Sender failed")

        args = ("update", "--id", item.id, "--producer", "dwight", "--source", "morty")
        with patch.object(the_list, "_send_assignment_notice", side_effect=refuse_producer):
            result, output, error = self.command(*args)
            self.assertEqual((result, output), (1, ""))
            self.assertEqual(error, f"the_list: {item.id} was saved. The producer notice to {OTHER.id} failed. Sender failed\n")
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual(saved.producer, OTHER.id)
            self.assertEqual([recipient for recipient, _ in self.notices], [OTHER.id, RUNNER.id])
            self.assertEqual(self.command(*args), (0, "", ""))
            self.assertEqual(list_records.load(MORTY.id, item.id), saved)
        self.assertEqual(len(self.notices), 2)

    def test_assignment_reports_queued_notice(self) -> None:
        item = self.add()
        self.send_patch.stop()
        with patch.object(subprocess, "run", side_effect=(
            subprocess.CompletedProcess([], 0, "SENT: delivered\n", ""),
            subprocess.CompletedProcess([], 1, "QUEUED: showrunner is away\n", ""),
        )) as send:
            result, output, error = self.command("update", "--id", item.id, "--producer", "dwight", "--source", "morty")
        self.assertEqual((result, output), (1, ""))
        self.assertIn(f"The showrunner notice to {RUNNER.id} failed. QUEUED: showrunner is away", error)
        self.assertEqual(list_records.load(MORTY.id, item.id).producer, OTHER.id)
        self.assertEqual([call.args[0][2:8] for call in send.call_args_list],
                         [["--to", OTHER.id, "--recipient-kind", "producer", "--from", "morty"],
                          ["--to", RUNNER.id, "--recipient-kind", "showrunner", "--from", "morty"]])

    def test_assignment_accepts_a_showrunner_notice_held_for_review(self) -> None:
        item = self.add()
        self.send_patch.stop()
        with patch.object(subprocess, "run", side_effect=(
            subprocess.CompletedProcess([], 0, "SENT: delivered\n", ""),
            subprocess.CompletedProcess([], 0, "KEPT: showrunner is in a review; delivered at its end\n", ""),
        )) as send:
            result = self.command("update", "--id", item.id, "--producer", "dwight", "--source", "morty")
        self.assertEqual(result, (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).producer, OTHER.id)
        self.assertEqual([call.args[0][3] for call in send.call_args_list], [OTHER.id, RUNNER.id])

    def test_assignment_notifies_showrunner_if_the_producer_retires_after_save(self) -> None:
        item = self.add()
        members = staff.snapshot()
        retired = replace(members, rows=tuple(row for row in members.rows if row.id != OTHER.id))
        with patch.object(staff, "snapshot", side_effect=(members, retired)):
            result, output, error = self.command("update", "--id", item.id, "--producer", "dwight", "--source", "morty")
        self.assertEqual((result, output), (1, ""))
        self.assertEqual(error, f"the_list: {item.id} was saved. The producer notice to {OTHER.id} failed. "
                         + "The producer has no current producer staff row.\n")
        self.assertEqual(list_records.load(MORTY.id, item.id).producer, OTHER.id)
        self.assertEqual(self.notices, [(RUNNER.id,
            f"The saved assignment for item {item.number}: {item.title} needs a new producer.")])

    def test_assignment_reports_both_unsent_notices_if_staff_refresh_fails(self) -> None:
        item = self.add()
        members = staff.snapshot()
        args = ("update", "--id", item.id, "--producer", "dwight", "--source", "morty")
        with patch.object(staff, "snapshot", side_effect=(members, staff.StaffUnreadable("Staff unavailable."), members)):
            result, output, error = self.command(*args)
            self.assertEqual((result, output), (1, ""))
            self.assertEqual(error, f"the_list: {item.id} was saved. The producer and showrunner notices were not sent. "
                             + "Staff unavailable.\n")
            self.assertEqual(list_records.load(MORTY.id, item.id).producer, OTHER.id)
            self.assertEqual(self.command(*args), (0, "", ""))
        self.assertEqual(self.notices, [])

    def test_assignment_sends_nothing_if_save_fails(self) -> None:
        item = self.add()
        with patch.object(os, "replace", side_effect=OSError("The disk refused replacement")):
            result, _, error = self.command("update", "--id", item.id, "--producer", "dwight", "--source", "morty")
        self.assertEqual(result, 1)
        self.assertIn("The disk refused replacement", error)
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        self.assertEqual(self.notices, [])

    def test_assignment_reports_missing_showrunner(self) -> None:
        result, output, error = self.command("add", "--item-type", "Task", "--title", "Build plan", "--owner", "nate", "--producer", "dwight",
                                            "--source", "morty")
        self.assertEqual((result, output), (1, "L1\n"))
        self.assertIn("The showrunner notice to nate failed. the item has no assigned showrunner", error)
        self.assertEqual(list_records.load(MORTY.id, "L1").producer, OTHER.id)
        self.assertEqual([recipient for recipient, _ in self.notices], [OTHER.id])
        self.assertIn("The item has no assigned showrunner.", self.notices[0][1])

    def test_assignment_refuses_notice_to_an_owner_without_a_current_staff_row(self) -> None:
        missing = staff.StaffId("4bd6593c-bd3b-4de7-ae06-bd5186db2f4a")
        item = the_list.add(MORTY.id, "Build plan", owner=missing, source="morty", changes={})
        self.notices.clear()
        result, output, error = self.command("update", "--id", item.id, "--producer", "dwight", "--source", "morty")
        self.assertEqual((result, output), (1, ""))
        self.assertEqual(error, f"the_list: {item.id} was saved. The showrunner notice to {missing} failed. "
                         + "the owner has no current showrunner or unit staff row\n")
        self.assertEqual(list_records.load(MORTY.id, item.id).producer, OTHER.id)
        self.assertEqual([recipient for recipient, _ in self.notices], [OTHER.id])
        self.assertIn("The item has no assigned showrunner.", self.notices[0][1])

    def test_a_task_takes_a_unit_or_a_producer_as_owner(self) -> None:
        unit = self.command("add", "--item-type", "Task", "--title", "Unit task", "--owner", OWNER.id,
                            "--producer", "dwight", "--source", "morty")
        self.assertEqual(unit[:2], (0, "L1\n"))
        self.assertEqual(list_records.load(MORTY.id, "L1").owner, OWNER.id)
        self.assertEqual([recipient for recipient, _ in self.notices], [OTHER.id, OWNER.id])
        self.assertIn(f"Its owner is {OWNER.name}.", self.notices[0][1])
        self.notices.clear()
        self.assertEqual(self.command("update", "--id", "L1", "--owner", MORTY.id, "--source", "morty"), (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, "L1").owner, MORTY.id)
        self.assertEqual(self.notices, [])

    def test_producer_lists_only_its_items_from_mortys_store(self) -> None:
        own = self.add("Dwight's item", changes={"producer": OTHER.id})
        _ = self.add("Morty's item")
        foreign = self.add("Bob's item", changes={"producer": BOB.id})
        path = list_records.folder(MORTY.id) / f"{foreign.id}.md"
        _ = path.write_text(path.read_text().replace("## Next step", "## Invalid heading"))
        legacy = list_records.folder(OTHER.id)
        legacy.mkdir(parents=True)
        words = (list_records.folder(MORTY.id) / f"{own.id}.md").read_text()
        _ = (legacy / f"{own.id}.md").write_text(words.replace("Dwight's item", "Wrong store"))
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            result, output, error = self.command("list", "--all")
        self.assertEqual((result, error), (0, ""))
        self.assertEqual(output.splitlines()[2:], [f"| {own.number} | show | dwight | Dwight's item | New |  | Not asked | ● |"])

    def test_producer_reports_an_incomplete_list_without_record_details(self) -> None:
        damaged = self.add("Private title", changes={"producer": OTHER.id})
        path = list_records.folder(MORTY.id) / f"{damaged.id}.md"
        _ = path.write_text(path.read_text().replace('title: "Private title"', 'title: invalid private text'))
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            for visible in ((), ("| 2 | show | dwight | Visible item | New |  | Not asked | ● |",)):
                with self.subTest(visible=visible):
                    if visible:
                        _ = self.add("Visible item", changes={"producer": OTHER.id})
                    result, output, error = self.command("list", "--all")
                    self.assertEqual(result, 1)
                    self.assertEqual(error, "the_list: The List results are incomplete. Could not read every record.\n")
                    self.assertEqual(tuple(output.splitlines()[2:]), visible)

    def test_producer_reports_an_incomplete_list_if_the_directory_cannot_be_read(self) -> None:
        _ = self.add("Private title", changes={"producer": OTHER.id})
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}),
              patch.object(Path, "iterdir", side_effect=PermissionError("private path"))):
            result, output, error = self.command("list", "--all")
        self.assertEqual(result, 1)
        self.assertEqual(error, "the_list: The List results are incomplete. Could not read every record.\n")
        self.assertEqual(output.splitlines()[2:], [])

    def test_producer_updates_its_fields_with_its_name_as_source(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command("update", "--id", str(item.number), "--latest-status", "The plan is ready.",
                                          "--next-step", "Review the plan.", "--eta", "No ETA yet",
                                          "--title", "Publish the plan", "--done-when", "The plan is public.",
                                          "--description", " Publish the complete plan. "),
                             (0, "", ""))
            self.assertEqual(self.command("update", "--id", item.id, "--eta", "Delivered", "--source", "morty"), (0, "", ""))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.latest_status, saved.next_step, saved.eta),
                         ("The plan is ready.", "Review the plan.", list_records.EtaStatus.DELIVERED))
        self.assertEqual((saved.title, saved.done_when), ("Publish the plan", "The plan is public."))
        self.assertEqual((saved.producer, saved.owner), (OTHER.id, RUNNER.id))
        self.assertEqual(the_list.item_description(saved), "Publish the complete plan.")
        self.assertEqual([entry.source for entry in saved.log], ["nate", "dwight", "dwight"])
        self.assertEqual(saved.log[-2].what, list_records.FieldChange("Updated", {
            "latest_status": "The plan is ready.", "next_step": "Review the plan.", "eta": list_records.EtaStatus.NO_ETA_YET,
            "title": "Publish the plan", "done_when": "The plan is public.",
            "description": "Publish the complete plan."}))
        item = self.add(changes={"producer": OTHER.id})
        description = "Publish the plan.\n\nInclude the dates."
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command("update", "--id", item.id, "--description", f" {description} ",
                                          "--source", "morty"), (0, "", ""))
        entry = list_records.ItemChange(START, list_records.FieldChange("Updated", {"description": description}), OTHER.name)
        self.assertEqual(list_records.load(MORTY.id, item.id),
                         replace(item, description=description, log=(*item.log, entry)))
        self.assertEqual(self.notices, [])

    def test_unit_and_showrunner_update_their_own_items_without_a_message(self) -> None:
        cases = ((RUNNER, "unread", MORTY.id, False, False), (OWNER, "unread", MORTY.id, False, False),
                 (RUNNER, "read", MORTY.id, False, False), (OTHER, "read", MORTY.id, False, False),
                 (RUNNER, "unread", BOB.id, False, False),
                 (RUNNER, "unread", BOB.id, True, False), (RUNNER, "unread", BOB.id, True, True))
        unread_changes = list_records.unread_changes
        for caller, unread_state, keeper, folder_alias, missing_producer in cases:
            with self.subTest(caller=caller.name, unread_state=unread_state, keeper=keeper, folder_alias=folder_alias,
                              missing_producer=missing_producer):
                owner = RUNNER if caller == OTHER else caller
                item = self.add(changes={"owner": owner.id, "producer": OTHER.id})
                path = list_records.folder(keeper) / f"{item.id}.md"
                if keeper != MORTY.id:
                    copy_list_item(item.id, source_keeper=MORTY.id, destination_keeper=keeper)
                    (list_records.folder(MORTY.id) / f"{item.id}.md").unlink()
                    item = list_records.load(keeper, item.id)
                if folder_alias:
                    alias = list_records.folder(OTHER.id)
                    alias.parent.mkdir(parents=True, exist_ok=True)
                    if not alias.is_symlink():
                        alias.symlink_to(list_records.folder(keeper), target_is_directory=True)
                if missing_producer:
                    text, removed = re.subn(r"^producer: .*\n", "", path.read_text(encoding="utf-8"),
                                            count=1, flags=re.MULTILINE)
                    self.assertEqual(removed, 1)
                    _ = path.write_text(text, encoding="utf-8")
                    item = list_records.load(keeper, item.id)
                    self.assertEqual(item.producer, keeper)
                if unread_state == "read":
                    item = the_list.mark_read(keeper, item.id, source="nate")
                updated = START + timedelta(minutes=1)
                # Return the alias last so the lookup must select the physical keeper.
                order = (patch.object(the_list, "_list_folder_keepers", return_value=iter((keeper, OTHER.id)))
                         if missing_producer else nullcontext())
                with (order, patch.dict(os.environ, {"CODEX_THREAD_ID": caller.current_session}),
                      patch.object(the_list, "now", return_value=updated),
                      patch.object(session_send, "send_argv") as send):
                    self.assertEqual(self.command("update", "--id", item.id, "--latest-status", "The plan is ready.",
                                                  "--next-step", "Review the plan.", "--eta", "Nov 17"), (0, "", ""))
                send.assert_not_called()
                saved = list_records.load(keeper, item.id)
                if missing_producer:
                    self.assertIn(f'producer: "{keeper}"\n', path.read_text(encoding="utf-8"))
                event = list_records.FieldChange if caller == OTHER else list_records.OwnerUpdateChange
                entry = list_records.ItemChange(updated, event("Updated", {
                    "latest_status": "The plan is ready.", "next_step": "Review the plan.",
                    "eta": date(2026, 11, 17),
                }), caller.name)
                self.assertEqual(saved.unread_since, updated)
                self.assertEqual(next(unread_changes(saved), None), entry)
                self.assertNotEqual(the_list.question_update_fingerprint(saved, frozenset()),
                                    the_list.question_update_fingerprint(item, frozenset()))
                self.assertEqual(saved, replace(item, latest_status="The plan is ready.", next_step="Review the plan.",
                                                eta=date(2026, 11, 17), updated=updated, unread_since=updated,
                                                log=(*item.log, entry)))
        self.assertEqual(self.notices, [])

    def test_owner_update_through_a_folder_link_saves_the_linked_folder(self) -> None:
        item = self.add(changes={"owner": RUNNER.id, "producer": OTHER.id})
        configured = list_records.folder(MORTY.id)
        linked = record_store.state_root() / "legacy" / "saved-list"
        linked.parent.mkdir(parents=True)
        _ = configured.rename(linked)
        configured.symlink_to(linked, target_is_directory=True)
        # legacy/list holds the same item, but the link names legacy/saved-list.
        copy_list_item(item.id, source_keeper=MORTY.id, destination_keeper=staff.StaffId("legacy"))
        other = list_records.folder(staff.StaffId("legacy")) / f"{item.id}.md"
        before = other.read_bytes()
        with patch.dict(os.environ, {"CODEX_THREAD_ID": RUNNER.current_session}):
            self.assertEqual(self.command("update", "--id", item.id, "--latest-status", "The plan is ready."),
                             (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).latest_status, "The plan is ready.")
        self.assertEqual(other.read_bytes(), before)
        legacy = staff.StaffId("legacy")
        copy_list_item(item.id, source_keeper=legacy, destination_keeper=BOB.id)
        configured.unlink()
        with patch.dict(os.environ, {"CODEX_THREAD_ID": RUNNER.current_session}):
            self.assertEqual(self.command("update", "--id", item.id, "--latest-status", "The checks are ready."),
                             (1, "", f"the_list: More than one List folder holds {item.id}.\n"))
        self.assertEqual(other.read_bytes(), before)
        self.assertEqual(list_records.load(BOB.id, item.id), list_records.load(legacy, item.id))

    def test_producer_can_set_working_but_cannot_set_closed(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            with self.assertRaises(SystemExit) as refused:
                _ = self.command("update", "--id", item.id, "--state", "Closed")
            self.assertEqual(refused.exception.code, 2)
            self.assertEqual(list_records.load(MORTY.id, item.id), item)
            self.assertEqual(self.command("update", "--id", item.id, "--state", "Working", "--eta", "Nov 20"), (0, "", ""))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.state, list_records.ItemState.WORKING)
        with self.assertRaisesRegex(list_records.ListError, "use close"):
            _ = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.CLOSED}, source=OTHER.name)
        with self.assertRaisesRegex(list_records.ListError, "use close"):
            _ = scoped_update(MORTY.id, item.id, {"state": list_records.ItemState.CLOSED},
                              source=OTHER.name, assigned_to=OTHER, schedule_edits={})
        self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def test_producer_sets_next_check_with_its_name_as_source(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        check = START + timedelta(days=1)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command("update", "--id", item.id, "--next-check", check.isoformat(),
                                          "--source", "morty"), (0, "", ""))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.next_check, check)
        self.assertEqual(saved.log[-1].what, list_records.FieldChange("Updated", {"next_check": check}))
        self.assertEqual(saved.log[-1].source, OTHER.name)

    def test_producer_cannot_update_another_producers_item(self) -> None:
        item = self.add(changes={"producer": BOB.id})
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            for option, value in (("--eta", "No ETA yet"), ("--state", "Working"), ("--next-check", START.isoformat()),
                                  ("--title", "New title"), ("--done-when", "The plan is public."),
                                  ("--unit", "unit-board"), ("--evidence", "An updated result."),
                                  ("--description", "Change the description."),
                                  ("--add-evidence", "An additional result."), ("--owner", RUNNER.id),
                                  ("--blocked-by", "L2:ready"), ("--related-to", "L2")):
                with self.subTest(option=option):
                    self.assertEqual(self.command("update", "--id", item.id, option, value), (1, "", (
                        f"the_list: {item.id} is assigned to another producer. "
                        + "A producer can change only its own items.\n")))
                    self.assertEqual(list_records.load(MORTY.id, item.id), item)

        code, output, errors = self.add_scheduled("2026-11-30T17:00Z", "--producer", BOB.name,
                                                   "--repeat", "FREQ=DAILY")
        self.assertEqual((code, errors), (0, ""))
        identity = output.splitlines()[-1]
        saved = list_records.load(MORTY.id, identity)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command("update", "--id", identity, "--do", "Change the check.", "--scope", "all"),
                             (1, "", f"the_list: {identity} is assigned to another producer. "
                              + "A producer can change only its own items.\n"))
        self.assertEqual(list_records.load(MORTY.id, identity), saved)

    def test_producer_updates_owner_and_links_without_writing_the_target(self) -> None:
        own = self.add(changes={"producer": OTHER.id, "owner": list_records.UnassignedOwner.NATE})
        target = self.add(changes={"producer": BOB.id})
        target_path = list_records.folder(MORTY.id) / f"{target.id}.md"
        before = target_path.read_bytes(), target_path.stat().st_mtime_ns
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command("update", "--id", own.id, "--owner", RUNNER.id,
                                          "--related-to", target.id, "--blocked-by", f"{target.id}:ready"), (0, "", ""))
            saved = list_records.load(MORTY.id, own.id)
            self.assertEqual(saved.log[-1].what, list_records.FieldChange("Updated", {
                "owner": RUNNER.id, "related_to": (target.number,),
                "blocked_by": (list_records.ItemDependency(target.number, "ready"),),
            }))
            self.assertEqual((saved.owner, saved.producer), (RUNNER.id, OTHER.id))
            self.assertEqual(saved.related_to, (target.number,))
            self.assertEqual(saved.blocked_by, (list_records.ItemDependency(target.number, "ready"),))
            self.assertEqual(saved.log[-1].source, OTHER.name)
            result, output, error = self.command("update", "--id", target.id, "--related-to", own.id)
            self.assertEqual((result, output), (1, ""))
            self.assertIn("A producer can change only its own items.", error)
        self.assertEqual((target_path.read_bytes(), target_path.stat().st_mtime_ns), before)
        self.assertEqual(self.notices, [])

    def test_producer_updates_and_appends_its_evidence(self) -> None:
        cases = (
            ("--evidence", "An updated result.\nAnother result.", "An updated result.\nAnother result."),
            ("--add-evidence", "An additional result.", "An old result.\nAn additional result."),
        )
        for option, text, expected in cases:
            with self.subTest(option=option):
                item = self.add(changes={"producer": OTHER.id, "evidence": "An old result."})
                with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
                    self.assertEqual(self.command("update", "--id", item.id, option, text), (0, "", ""))
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(saved.evidence, expected)
                self.assertEqual(saved.log[-1].what, list_records.FieldChange("Updated", {"evidence": expected}))
                self.assertEqual(saved.log[-1].source, OTHER.name)

    def test_producer_updates_the_title_done_when_and_unit_of_its_item(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command("update", "--id", item.id, "--title", "Ship the page",
                                          "--done-when", "The page is live.", "--unit", "unit-board"), (0, "", ""))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.title, saved.done_when, saved.unit), ("Ship the page", "The page is live.", "unit-board"))
        self.assertEqual(saved.log[-1].what, list_records.FieldChange("Updated", {
            "title": "Ship the page", "unit": "unit-board", "done_when": "The page is live."}))
        self.assertEqual(saved.log[-1].source, OTHER.name)

    def test_list_unit_id_saves_the_known_unit_name(self) -> None:
        retired = replace(OWNER, worktree=staff.RemovedWorktree(local_machine(), self.root / "retired"))
        rows = staff.snapshot()
        for unit in (OWNER, retired):
            with self.subTest(worktree=unit.worktree):
                record = replace(rows, rows=tuple(unit if row.id == unit.id else row for row in rows.rows))
                item = self.add(changes={"producer": OTHER.id})
                with (staff.supplied_snapshot(record),
                      patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session})):
                    self.assertEqual(self.command("update", "--id", item.id, "--unit", unit.id), (0, "", ""))
                    saved = list_records.load(MORTY.id, item.id)
                    self.assertEqual(saved.unit, unit.name)
                    self.assertEqual(saved.log[-1].what, list_records.FieldChange("Updated", {"unit": unit.name}))
                    code, number, error = self.command("add", "--title", "New item", "--item-type", "Task",
                                                       "--source", OTHER.name, "--owner", OTHER.id, "--unit", unit.id)
                    self.assertEqual((code, error), (0, ""))
                    self.assertEqual(list_records.load(MORTY.id, number.strip()).unit, unit.name)
                    self.assertEqual(the_list.update(MORTY.id, item.id, {"unit": unit.id}, source="test").unit, unit.name)

    def test_list_unit_keeps_an_unknown_staff_id_and_a_plain_name(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            for value in (str(uuid4()), "unit-board"):
                with self.subTest(value=value):
                    self.assertEqual(self.command("update", "--id", item.id, "--unit", value), (0, "", ""))
                    saved = list_records.load(MORTY.id, item.id)
                    self.assertEqual(saved.unit, value)
                    self.assertEqual(saved.log[-1].what, list_records.FieldChange("Updated", {"unit": value}))

    def test_update_refuses_fields_outside_the_callers_scope(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        fields = (("--requested-by", "nate"),)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            for field, *values in fields:
                with self.subTest(field=field):
                    result, output, error = self.command("update", "--id", item.id, "--eta", "Paused", field, *values)
                    self.assertEqual((result, output), (1, ""))
                    self.assertIn("producers can update only --title, --done-when, --unit, --latest-status, "
                                  + "--next-step, --eta, --state, --next-check, --owner, --producer, --related-to, --blocked-by, "
                                  + "--evidence, --add-evidence, --needs-me-sentence, --item-type, --description, "
                                  + "--mark, --clear-mark.", error)
                    self.assertIn(f"Refused options: {field}", error)
                    self.assertEqual(list_records.load(MORTY.id, item.id), item)
        owner_fields = (
            (("--description", "New description"), "--description"),
            (("--state", "Working", "--owner", OWNER.id), "--owner, --state"),
            (("--related-to",), "--related-to"),
            (("--add-evidence", "First line.\nSecond line.", "--scope", "all"), "--add-evidence, --scope"),
            (("--source", "nate 13:00", "--keeper", MORTY.id), "--keeper, --source"),
        )
        with patch.dict(os.environ, {"CODEX_THREAD_ID": RUNNER.current_session}):
            for options, refused in owner_fields:
                with self.subTest(options=options):
                    self.assertEqual(self.command("update", "--id", item.id, "--eta", "Paused", *options),
                                     (1, "", "the_list: An owner can use only --latest-status, --next-step and --eta. "
                                             + f"The List refuses {refused}.\n"))
                    self.assertEqual(list_records.load(MORTY.id, item.id), item)
            not_filed = (f"The List has no record that nate filed {item.id} with New item. "
                         + "Only its producer can change the title.")
            for options, reason in (((), not_filed),
                                    (("--state", "Working"), "An owner can use only --latest-status, --next-step and --eta. "
                                                             + f"The List refuses --state, --title. {not_filed}")):
                with self.subTest(title=options):
                    self.assertEqual(self.command("update", "--id", item.id, "--eta", "Paused", "--title", "New title", *options),
                                     (1, "", f"the_list: {reason}\n"))
                    self.assertEqual(list_records.load(MORTY.id, item.id), item)
        working = self.add(changes={"producer": OTHER.id, "state": list_records.ItemState.WORKING,
                                    "eta": date(2026, 11, 20)})
        closed = the_list.close(MORTY.id, item.id, "Stop tracking.", source="nate")
        limit = LIST_TEXT_LIMITS["max_chars.latest_status"]
        owner_refusals = (
            (working, "--eta", "Paused", "Use --mark Paused."),
            (working, "--eta", "Delivered", "A Working item needs an owner and an ETA. Set --owner and --eta."),
            (working, "--latest-status", "x" * (limit + 1),
             f"latest_status: --latest-status limit is {limit} characters. write it for nate: two short sentences. {REFUSAL_LIMITS}"),
            (working, "--next-step", "Read /tmp/proof.txt.",
             f"next_step: Revise the list field draft. omit-file-path: /tmp/proof.txt. {REFUSAL_LIMITS}"),
            (closed, "--next-step", "Check it.", f"{closed.id}: reopen the Closed item before changing it"),
        )
        with patch.dict(os.environ, {"CODEX_THREAD_ID": RUNNER.current_session}):
            for saved, option, value, reason in owner_refusals:
                with self.subTest(option=option, reason=reason):
                    self.assertEqual(self.command("update", "--id", saved.id, option, value),
                                     (1, "", f"the_list: {reason}\n"))
                    self.assertEqual(list_records.load(MORTY.id, saved.id), saved)
        self.assertEqual(self.notices, [])

    def test_owner_sets_the_title_of_an_item_that_nate_filed_one_time(self) -> None:
        def file(source: str = "nate via New item", kind: ItemType = ItemType.BUG) -> list_records.ListItem:
            return the_list.add(MORTY.id, "The page shows two buttons and", owner=RUNNER.id, source=source,
                                changes={"producer": OTHER.id, "item_type": kind})

        def refuse(item: list_records.ListItem, reason: str, *options: str, caller: staff.StaffRow = RUNNER) -> None:
            before = list_records.load(MORTY.id, item.id)
            with patch.dict(os.environ, {"CODEX_THREAD_ID": caller.current_session}):
                self.assertEqual(self.command("update", "--id", item.id, *options), (1, "", f"the_list: {reason}\n"))
            self.assertEqual(list_records.load(MORTY.id, item.id), before)

        title = "Fix: Show one button on the page"
        for source, kind in (("nate via New item", ItemType.BUG), ("nate via /new_item", ItemType.TASK)):
            with self.subTest(source=source, kind=kind):
                item = file(source, kind)
                with patch.dict(os.environ, {"CODEX_THREAD_ID": RUNNER.current_session}):
                    self.assertEqual(self.command("update", "--id", item.id, "--title", title), (0, "", ""))
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual((saved.title, saved.log[-1].source, saved.log[-1].what),
                                 (title, RUNNER.name, list_records.OwnerUpdateChange("Updated", {"title": title})))
                refuse(item, f"The title of {item.id} is changed already. Only its producer can change it now.",
                       "--title", "Fix: Show a button", "--latest-status", "The repair is ready.")

        for caller, other_title in ((OTHER, "Fix: Show the first button"), (None, "One button")):
            with self.subTest(changed_by=caller.name if caller else "nate"):
                item = file()
                if caller is None:
                    _ = the_list.save_title(MORTY.id, item.id, uuid4().hex, item.title, other_title)
                    # The first title comes back, but the log keeps the change.
                    _ = the_list.save_title(MORTY.id, item.id, uuid4().hex, other_title, item.title)
                else:
                    with patch.dict(os.environ, {"CODEX_THREAD_ID": caller.current_session}):
                        self.assertEqual(self.command("update", "--id", item.id, "--title", other_title), (0, "", ""))
                refuse(item, f"The title of {item.id} is changed already. Only its producer can change it now.",
                       "--title", title)

        item = file()
        refuse(item, f"{item.id} belongs to another owner. An owner can change only its own items.",
               "--title", title, caller=OWNER)
        refuse(item, "An owner can use only --title, --latest-status, --next-step and --eta. The List refuses --state.",
               "--title", title, "--state", "Working")
        with patch.object(the_list, "_check_owner_update_fields", side_effect=(None, list_records.ListError("changed"))) as check:
            refuse(item, "changed", "--title", title)  # The check runs again under the item lock.
        self.assertEqual(check.call_count, 2)
        limit = LIST_TEXT_LIMITS["max_chars.title"]
        with patch.dict(os.environ, {"CODEX_THREAD_ID": RUNNER.current_session}):
            result, output, error = self.command("update", "--id", item.id, "--title", "Fix: " + "x" * limit)
            self.assertEqual((result, output), (1, ""))
            self.assertIn(f"The limit is {limit}.", error)
            self.assertEqual(list_records.load(MORTY.id, item.id), item)
            self.assertEqual(self.command("update", "--id", item.id, "--title", title), (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).title, title)
        self.assertEqual(self.notices, [])

    def test_producer_update_rejects_an_invalid_owner(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command("update", "--id", item.id, "--owner", "4bd6593c-bd3b-4de7-ae06-bd5186db2f4a"),
                             (1, "", "the_list: owner must name a showrunner, unit or producer staff id\n"))
        self.assertEqual(list_records.load(MORTY.id, item.id), item)

    def test_producer_reassigns_its_own_item_and_the_new_producer_gets_a_notice(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command("update", "--id", item.id, "--producer", BOB.id), (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).producer, BOB.id)
        self.assertEqual(self.notices[0][0], BOB.id)

    def test_producer_scoped_update_reassigns_its_own_item(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        _ = scoped_update(MORTY.id, item.id, {"producer": BOB.id}, source=OTHER.name, assigned_to=OTHER, schedule_edits={})
        self.assertEqual(list_records.load(MORTY.id, item.id).producer, BOB.id)

    def test_producer_scoped_update_logs_its_own_name(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        _ = scoped_update(MORTY.id, item.id, {"latest_status": "The plan is ready."},
                          source=MORTY.name, assigned_to=OTHER, schedule_edits={})
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.latest_status, "The plan is ready.")
        self.assertEqual(saved.log[-1].source, OTHER.name)

    def test_producer_scoped_update_refuses_an_old_producer_mark(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        retired = legacy_producer_fixture(OTHER.id, "claude:sonnet:high")
        with self.assertRaisesRegex(list_records.ListError, "dwight: retired producer"):
            _ = scoped_update(MORTY.id, item.id, {"state": list_records.ItemState.WORKING},
                              source=retired.name, assigned_to=retired, schedule_edits={})
        self.assertEqual(list_records.load(MORTY.id, item.id), item)

    def top_items(self) -> tuple[int | staff.NoTopItem, ...]:
        record = staff.snapshot()
        return tuple(row.top_item.number if isinstance(row.top_item, staff.TopItem) else row.top_item
                     for row in (record.by_id(OTHER.id), record.by_id(BOB.id)) if row is not None)

    def test_make_top_priority_replaces_the_producers_top_item(self) -> None:
        first = self.add(changes={"producer": OTHER.id})
        second = self.add("Second item", changes={"producer": OTHER.id})
        self.assertEqual(the_list.make_top_priority(MORTY.id, first.id, assigned_to=OTHER.id), first)
        _ = the_list.make_top_priority(MORTY.id, second.id)
        self.assertEqual(self.top_items(), (second.number, staff.NoTopItem()))
        self.assertEqual(list_records.load(MORTY.id, second.id), second)

    def test_priority_words_are_prepared_before_the_staff_write(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        request = "fixture-priority"
        words = "Keep these words."
        settle = staff.settle_priority_request

        def inspect(key: staff.PriorityRequestKey, command: staff.ApplyPriorityRequest | staff.RefuseUnappliedPriority
                    ) -> staff.PriorityRequestOutcome:
            saved = the_list.action_words_notice(list_records.load(MORTY.id, item.id), request)
            assert isinstance(saved, list_records.PageFeedback)
            assert isinstance(saved.priority, list_records.PriorityWordsRequest)
            self.assertIs(saved.priority.save, list_records.PriorityWordsSave.PREPARED)
            self.assertFalse(saved.can_deliver())
            self.assertEqual(saved.form_words, words)
            self.assertEqual(saved.recipient_id(MORTY.id), OTHER.id)
            self.assertTrue(saved.priority.delivery_key == key)
            return settle(key, command)

        with patch.object(staff, "settle_priority_request", side_effect=inspect) as native:
            result = the_list.save_priority_words(MORTY.id, item.id, request, words)
        native.assert_called_once()
        self.assertTrue(result.new_request)
        self.assertTrue(result.notice.can_deliver())
        self.assertEqual(self.top_items(), (item.number, staff.NoTopItem()))

    def test_make_top_priority_refuses_a_closed_unknown_or_other_producer_item(self) -> None:
        closed = self.add(changes={"producer": OTHER.id})
        _ = the_list.close(MORTY.id, closed.id, "Done", source="fixture")
        other = self.add("Bob item", changes={"producer": BOB.id})
        cases: tuple[tuple[str, staff.StaffId | list_records.AllItems, str], ...] = (
            (closed.id, list_records.AllItems.INCLUDED, "is Closed"),
            (other.id, OTHER.id, "assigned to another producer"),
            ("L999", list_records.AllItems.INCLUDED, "L999: no list item"))
        for identity, assigned_to, message in cases:
            with self.subTest(identity=identity), self.assertRaisesRegex(list_records.ListError, message):
                _ = the_list.make_top_priority(MORTY.id, identity, assigned_to=assigned_to)
        self.assertEqual(self.top_items(), (staff.NoTopItem(), staff.NoTopItem()))

    def test_top_priority_command_names_a_producers_own_item_and_morty_names_any(self) -> None:
        own = self.add("Review the page", changes={"producer": OTHER.id, "state": list_records.ItemState.WORKING,
            "eta": date(2026, 11, 20), "latest_status": "The page is ready.", "next_step": "Check the page."})
        paused = self.add("Paused work", changes={"producer": OTHER.id, "state": list_records.ItemState.WORKING,
            "eta": date(2026, 11, 20), "marks": frozenset({list_records.ItemMark.PAUSED})})
        undated = self.add("Undated work", changes={"producer": OTHER.id, "state": list_records.ItemState.WORKING,
            "eta": list_records.EtaStatus.NOT_ASKED})
        first = self.add("First item", changes={"producer": OTHER.id})
        other = self.add("Bob item", changes={"producer": BOB.id})
        own_summary = f"{own.id} Review the page\nState: Working\nETA: 2026-11-20\nOwner: show\nLatest status: The page is ready.\n"
        first_summary = f"{first.id} First item\nState: New\nETA: Not asked\nOwner: show\nLatest status: —\n"
        other_summary = f"{other.id} Bob item\nState: New\nETA: Not asked\nOwner: show\nLatest status: —\n"
        paused_summary = f"{paused.id} Paused work\nState: Working\nETA: —\nOwner: show\nLatest status: —\n"
        undated_summary = f"{undated.id} Undated work\nState: Working\nETA: No ETA yet\nOwner: show\nLatest status: —\n"
        words = ("--user-words", "Set this item as top priority.")
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            cases = (
                ("no priority", (), "dwight has no top priority item.\n"),
                ("saved priority", (), first_summary),
                ("paused priority", ("--id", paused.id, *words), paused_summary),
                ("undated priority", ("--id", undated.id, *words), undated_summary),
                ("set priority", ("--id", str(own.number), *words), own_summary),
                ("read after set", (), own_summary),
            )
            for case, arguments, expected in cases:
                with self.subTest(case=case):
                    if case == "saved priority":
                        _ = the_list.make_top_priority(MORTY.id, first.id)
                    self.assertEqual(self.command("top-priority", *arguments), (0, expected, ""))
            refused, _, errors = self.command("top-priority", "--id", other.id, *words)
        self.assertEqual((refused, errors), (1, f"the_list: {other.id} is assigned to another producer\n"))
        with self.subTest(case="morty sets another producer's priority"):
            self.assertEqual(self.command("top-priority", "--id", other.id, *words), (0, other_summary, ""))
        self.assertEqual(self.top_items(), (own.number, other.number))
        with (self.subTest(case="non-producer reads priority"),
              patch.dict(os.environ, {"CODEX_THREAD_ID": RUNNER.current_session})):
            self.assertEqual(self.command("top-priority"), (1, "", "the_list: the current session must be a producer\n"))

        _ = the_list.close(MORTY.id, own.id, "Done", source="fixture")
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            for number, expected in ((own.number, f"dwight's top priority item {own.id} is Closed.\n"),
                                     (999, "Cannot load dwight's top priority item L999.\n")):
                with self.subTest(number=number):
                    if number != own.number:
                        _ = staff.set_producer_top_item(OTHER.id, staff.TopItem(number))
                    self.assertEqual(self.command("top-priority"), (0, expected, ""))

            remote = self.add("Item in Bob's List", changes={"producer": OTHER.id})
            bob_folder = list_records.folder(BOB.id)
            bob_folder.mkdir(parents=True)
            _ = (list_records.folder(MORTY.id) / f"{remote.id}.md").rename(bob_folder / f"{remote.id}.md")
            remote_summary = f"{remote.id} Item in Bob's List\nState: New\nETA: Not asked\nOwner: show\nLatest status: —\n"
            for case, keeper, item, expected in (
                ("priority in Bob's List", BOB.id, remote, remote_summary),
                ("priority reassigned to Bob", MORTY.id, first, f"dwight's top priority item {first.id} now belongs to bob.\n"),
            ):
                with self.subTest(case=case):
                    _ = the_list.make_top_priority(keeper, item.id)
                    if case == "priority reassigned to Bob":
                        _ = the_list.update(keeper, item.id, {"producer": BOB.id}, source="morty")
                    self.assertEqual(self.command("top-priority"), (0, expected, ""))

            plan = self.add("Prepare the release", changes={"producer": OTHER.id, "item_type": ItemType.PLAN,
                "state": ItemState.QUEUED, "eta": date(2026, 11, 20)})
            member = self.add("Check the release", changes={"producer": OTHER.id, "part_of": plan.number,
                "state": ItemState.WORKING})
            for model, arguments, state in (
                (list_settings.Model.NEW, ("--id", plan.id, *words), "Working"),
                (list_settings.Model.NEW, (), "Working"),
                (list_settings.Model.OLD, (), "Queued"),
            ):
                with self.subTest(model=model, arguments=arguments):
                    list_settings.write_model(list_records.folder(MORTY.id), model)
                    summary = (f"{plan.id} Prepare the release\nState: {state}\nETA: 2026-11-20\n"
                               "Owner: show\nLatest status: —\n")
                    self.assertEqual(self.command("top-priority", *arguments), (0, summary, ""))

            list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
            _ = the_list.update(MORTY.id, plan.id, {"marks": frozenset({list_records.ItemMark.PAUSED})}, source="morty")
            facts = the_list.DeliveryFacts("Read the release notes", "The release page", "I opened the release notes")
            _ = the_list.deliver(MORTY.id, member.id, facts, source="morty")
            summary = f"{plan.id} Prepare the release\nState: Delivered\nETA: —\nOwner: show\nLatest status: —\n"
            self.assertEqual(self.command("top-priority"), (0, summary, ""))

    def test_top_priority_command_clears_only_the_named_top_item(self) -> None:
        first = self.add(changes={"producer": OTHER.id})
        second = self.add("Second item", changes={"producer": OTHER.id})
        _ = the_list.make_top_priority(MORTY.id, first.id)
        words = ("--user-words", "Clear this top priority item.")
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command("top-priority", "--id", first.id, "--clear", *words),
                             (0, "dwight has no top priority item.\n", ""))
            self.assertEqual(self.top_items(), (staff.NoTopItem(), staff.NoTopItem()))
            _ = the_list.make_top_priority(MORTY.id, second.id)
            refused, _, errors = self.command("top-priority", "--id", first.id, "--clear", *words)
            self.assertEqual((refused, errors), (1, f"the_list: {first.id}: dwight has a different top priority item\n"))
        self.assertEqual(self.top_items(), (second.number, staff.NoTopItem()))

    def test_top_priority_command_requires_and_saves_user_words(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        refused = "the_list: top-priority --id needs --user-words: the words nate used to ask for this change.\n"
        arguments = ("top-priority", "--id", item.id)
        set_words = "Make this one the top priority."
        clear_words = "Clear the priority for this one."
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command(*arguments), (1, "", refused))
            self.assertEqual(self.command(*arguments, "--user-words", " "), (1, "", refused))
            self.assertEqual(self.top_items(), (staff.NoTopItem(), staff.NoTopItem()))
            self.assertEqual(self.command(*arguments, "--user-words", set_words)[0], 0)
            self.assertEqual(self.top_items(), (item.number, staff.NoTopItem()))
            producer = staff.authority_snapshot().by_id(OTHER.id)
            assert producer is not None
            self.assertEqual(self.command(*arguments, "--user-words", set_words)[0], 0)
            self.assertEqual(staff.authority_snapshot().by_id(OTHER.id), producer)
            self.assertEqual(self.command(*arguments, "--clear"), (1, "", refused))
            self.assertEqual(self.top_items(), (item.number, staff.NoTopItem()))
            self.assertEqual(self.command(*arguments, "--clear", "--user-words", clear_words)[0], 0)
            self.assertEqual(self.top_items(), (staff.NoTopItem(), staff.NoTopItem()))
        saved = list_records.load(MORTY.id, item.id)
        notices = [entry.what for entry in saved.log if isinstance(entry.what, list_records.PageFeedback)
                   and entry.what.action == "action-words"]
        self.assertEqual([notice.form_words for notice in notices], [set_words, set_words, clear_words])
        self.assertTrue(all(notice.studio_save_notice for notice in notices))
        self.assertEqual(the_list.unread_update(item), the_list.unread_update(saved))

    def test_top_priority_command_rejects_abbreviated_id(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        arguments = ("top-priority", "--user-words", "Change this priority.")
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            for options in ((), ("--clear",)):
                with self.subTest(options=options), redirect_stderr(io.StringIO()) as errors:
                    with self.assertRaises(SystemExit) as failure:
                        _ = the_list.main([*arguments, "--i", item.id, *options])
                    self.assertEqual(failure.exception.code, 2)
                    self.assertIn("unrecognized arguments: --i", errors.getvalue())
            self.assertEqual(self.top_items(), (staff.NoTopItem(), staff.NoTopItem()))

    def test_top_priority_change_requires_id_as_the_first_argument(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        words = ("--user-words", "Change this priority.")
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            for options in ((*words, "--id", item.id), ("--clear", "--id", item.id, *words),
                            (f"--id={item.id}", *words), ("--clear",)):
                with self.subTest(options=options), redirect_stderr(io.StringIO()) as errors:
                    with self.assertRaises(SystemExit) as failure:
                        _ = the_list.main(["top-priority", *options])
                    self.assertEqual(failure.exception.code, 2)
                    self.assertIn("top-priority set or clear requires --id as the first argument", errors.getvalue())
            self.assertEqual(self.top_items(), (staff.NoTopItem(), staff.NoTopItem()))

    def test_producer_cli_update_reads_staff_once(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        record = staff.snapshot()
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}),
              patch.object(staff, "snapshot", side_effect=[record, OSError("staff read failed")]) as read_staff):
            self.assertEqual(self.command("update", "--id", item.id, "--state", "Working", "--eta", "Nov 20"), (0, "", ""))
        read_staff.assert_called_once_with()
        self.assertEqual(list_records.load(MORTY.id, item.id).state, list_records.ItemState.WORKING)

    def test_list_shows_the_saved_update_time_beside_latest_status(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        updated = START + timedelta(minutes=20)
        with (patch.dict(os.environ, {"USER_ZONE": "America/New_York", "CODEX_THREAD_ID": OTHER.current_session}),
              patch.object(the_list, "now", return_value=updated)):
            self.assertEqual(self.command("update", "--id", item.id, "--latest-status", "The report is ready."), (0, "", ""))
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual((saved.updated, saved.log[-1].time), (updated, updated))
            self.assertIn("The report is ready. · 13:20 EST", self.command("list", "--latest-status")[1])

        read_at = START + timedelta(hours=11, minutes=5)
        with (patch.dict(os.environ, {"USER_ZONE": "America/New_York", "CODEX_THREAD_ID": OTHER.current_session}),
              patch.object(the_list, "now", return_value=read_at)):
            read = the_list.mark_read(MORTY.id, item.id, source="nate")
            self.assertEqual(read.updated, read_at)
            self.assertIn("The report is ready. · 2026-11-16 13:20 EST", self.command("list", "--latest-status")[1])

    def test_update_refuses_a_clock_time_at_the_end_of_source(self) -> None:
        suffixes = (
            " 13:20", " 13:20 EST", " 13:20+01:00", " 2026-11-18T23:55:00-05:00",
            " 2026-11-18t23:55:00-05:00", " 20261118T235500-0500",
            " 20261118T235500,25-0500", "\t20261118T235500-0500",
        )
        for suffix in suffixes:
            with self.subTest(suffix=suffix):
                item = self.add()
                result, output, error = self.command("update", "--id", item.id, "--state", "Working",
                                                     "--source", "morty: report," + suffix)
                self.assertEqual((result, output), (1, ""))
                self.assertIn("the tool adds the time", error)
                self.assertEqual(list_records.load(MORTY.id, item.id), item)

    def test_update_accepts_source_words_and_a_bare_date(self) -> None:
        for source in ("morty: report", "morty: report, 2026-11-18", "morty: report,20261118"):
            with self.subTest(source=source):
                item = self.add()
                self.assertEqual(self.command("update", "--id", item.id, "--state", "Working", "--eta", "Nov 20",
                                              "--source", source), (0, "", ""))
                self.assertEqual(list_records.load(MORTY.id, item.id).log[-1].source, source)

    def test_producer_can_add_an_item_for_themselves(self) -> None:
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": BOB.current_session}):
            for number, reference in enumerate((BOB.name, BOB.id), 1):
                with self.subTest(reference=reference):
                    identity = f"L{number}"
                    self.assertEqual(self.command("add", "--item-type", "Task", "--title", "New item", "--owner", RUNNER.id,
                                                  "--source", "bob", "--producer", reference), (0, f"{identity}\n", ""))
                    item = list_records.load(MORTY.id, identity)
                    self.assertEqual((item.title, item.owner, item.producer), ("New item", RUNNER.id, BOB.id))
                    self.assertEqual(item.requested_by, BOB.id)
        self.assertEqual(self.notices, [
            (RUNNER.id, f"bob is the producer of item {number}: New item. Send design questions on this item to bob.")
            for number in (1, 2)
        ])

    def test_add_records_the_cli_requester_and_honors_an_explicit_requester(self) -> None:
        cases = (
            (BOB.current_session, (), BOB.id),
            (BOB.current_session, ("--requested-by", "nate"), list_records.RequestedBy.NATE),
            ("", (), list_records.RequestedBy.NATE),
            ("", ("--requested-by", BOB.id), BOB.id),
        )
        for number, (session, options, expected) in enumerate(cases, 1):
            environment = {"CODEX_THREAD_ID": session, "CLAUDE_CODE_SESSION_ID": MORTY.current_session if session else ""}
            with self.subTest(session=session, options=options), patch.dict(os.environ, environment):
                identity = f"L{number}"
                self.assertEqual(self.command("add", "--item-type", "Task", "--title", "New item", "--owner", RUNNER.id,
                                              "--source", "terminal", *options), (0, f"{identity}\n", ""))
                item = list_records.load(MORTY.id, identity)
                self.assertEqual(item.requested_by, expected)
                added = item.log[0].what
                assert isinstance(added, list_records.FieldChange)
                self.assertEqual(added.fields.get("requested_by"), expected)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": ""}):
            self.assertEqual(self.command("add", "--item-type", "Task", "--title", "New item", "--owner", RUNNER.id,
                                          "--source", "terminal", "--requested-by", OTHER.name),
                             (1, "", f"the_list: invalid requester {OTHER.name!r}: give nate, a staff ID or a filing session\n"))

    def test_add_refuses_an_unknown_cli_session_even_with_an_explicit_requester(self) -> None:
        for key in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
            environment = {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "", key: str(uuid4())}
            with self.subTest(key=key), patch.dict(os.environ, environment):
                for options in ((), ("--requested-by", "nate")):
                    self.assertEqual(self.command("add", "--item-type", "Task", "--title", "New item",
                                                  "--owner", RUNNER.id, "--source", "terminal", *options),
                                     (1, "", "the_list: the current session has no staff row\n"))
        self.assertEqual(the_list.records(MORTY.id), [])
        self.assertEqual(self.notices, [])

    def test_add_records_a_unit_or_showrunner_as_requester(self) -> None:
        cases = ((OWNER, ("--producer", BOB.name), BOB.id), (RUNNER, (), MORTY.id))
        for number, (caller, options, producer) in enumerate(cases, 1):
            with self.subTest(role=caller.kind), patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller.current_session}):
                identity = f"L{number}"
                self.assertEqual(self.command("add", "--item-type", "Task", "--title", "New item", "--owner", OWNER.id,
                                              "--source", caller.name, *options), (0, f"{identity}\n", ""))
                item = list_records.load(MORTY.id, identity)
                self.assertEqual((item.requested_by, item.producer), (caller.id, producer))
                added = item.log[0].what
                assert isinstance(added, list_records.FieldChange)
                self.assertEqual(added.fields.get("requested_by"), caller.id)

    def test_producer_add_refuses_another_producer(self) -> None:
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": BOB.current_session}):
            for options in (("--producer", OTHER.name), ("--producer", OTHER.id)):
                with self.subTest(options=options):
                    self.assertEqual(self.command("add", "--item-type", "Task", "--title", "New item", "--owner", RUNNER.id,
                                                  "--source", "bob", *options),
                                     (1, "", "the_list: To add an item, use --producer bob or your staff ID.\n"))
        self.assertEqual(the_list.records(MORTY.id), [])
        self.assertEqual(self.notices, [])

    def test_producer_parks_and_closes_its_own_item(self) -> None:
        item = self.add(changes={"producer": BOB.id})
        other = self.add(changes={"producer": OTHER.id})
        until = START + timedelta(days=1)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": BOB.current_session}):
            for command, options in (("park", ("--until", until.isoformat())), ("close", ("--words", "Accepted"))):
                with self.subTest(command=command):
                    self.assertEqual(self.command(command, "--id", other.id, *options, "--source", "nate"),
                                     (1, "", f"the_list: {other.id} is assigned to another producer. "
                                      + "A producer can change only its own items.\n"))
            self.assertEqual(self.command("park", "--id", item.id, "--until", until.isoformat(),
                                          "--source", BOB.name), (0, "", ""))
            parked = list_records.load(MORTY.id, item.id)
            self.assertEqual((parked.parked_until, parked.log[-1].source), (until, BOB.name))
            self.assertEqual(self.command("close", "--id", item.id, "--words", "Accepted", "--source", "nate"),
                             (0, "", ""))
        closed = list_records.load(MORTY.id, item.id)
        self.assertEqual((closed.state, closed.closing_words, closed.log[-1].source),
                         (list_records.ItemState.CLOSED, "Accepted", "nate"))
        self.assertEqual(list_records.load(MORTY.id, other.id), other)

    def test_producer_parks_closes_and_reopens_its_own_item(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        until = START + timedelta(days=1)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            for name, *args in (("park", "--until", until.isoformat()), ("unpark",), ("close", "--words", "Done")):
                with self.subTest(command=name), self.assertRaises(SystemExit) as refused:
                    _ = self.command(name, "--id", item.id, *args)
                self.assertEqual(refused.exception.code, 2)
            self.assertEqual(self.command("park", "--id", item.id, "--until", until.isoformat(),
                                          "--source", "nate: park it till tomorrow"), (0, "", ""))
            self.assertEqual(list_records.load(MORTY.id, item.id).parked_until, until)
            self.assertEqual(self.command("unpark", "--id", item.id, "--source", "nate: unpark it"), (0, "", ""))
            self.assertIs(list_records.load(MORTY.id, item.id).parked_until, list_records.NoTimestamp.UNSET)
            self.assertEqual(self.command("close", "--id", item.id, "--words", "Done",
                                          "--source", "nate: close it"), (0, "", ""))
            closed = list_records.load(MORTY.id, item.id)
            self.assertEqual((closed.state, closed.closing_words), (list_records.ItemState.CLOSED, "Done"))
            self.assertEqual(self.command("reopen", "--id", item.id, "--source", "nate: reopen it"), (0, "", ""))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.state, list_records.ItemState.NEW)
        self.assertEqual([entry.source for entry in saved.log[1:]],
                         ["nate: park it till tomorrow", "nate: unpark it", "nate: close it", "nate: reopen it"])

    def test_producer_cannot_park_close_or_reopen_another_producers_item(self) -> None:
        item = self.add(changes={"producer": BOB.id})
        item = the_list.park(MORTY.id, item.id, START + timedelta(days=1), source="nate")
        closed = the_list.close(MORTY.id, self.add(changes={"producer": BOB.id}).id, "Done", source="nate")
        commands = (
            ("park", "--id", item.id, "--until", START.isoformat()),
            ("unpark", "--id", item.id),
            ("close", "--id", item.id, "--words", "Done"),
            ("reopen", "--id", closed.id),
        )
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            for name, _, identity, *args in commands:
                with self.subTest(command=name):
                    self.assertEqual(self.command(name, "--id", identity, *args, "--source", "nate: do it"), (1, "", (
                        f"the_list: {identity} is assigned to another producer. "
                        + "A producer can change only its own items.\n")))
        self.assertEqual(the_list.records(MORTY.id, include_closed=True), [item, closed])
        self.assertEqual(self.notices, [])

    def test_producer_cannot_run_other_commands(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        commands = (
            ("mark-read", "--id", item.id),
            ("clean-evidence",),
            ("link", item.id, "--review", "C1"),
            ("unlink", item.id, "--review", "C1"),
        )
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            for name, *args in commands:
                with self.subTest(command=name):
                    self.assertEqual(self.command(name, *args, "--source", "dwight"),
                                     (1, "", f"the_list: only the List producer can run {name}\n"))
            self.assertEqual(self.command("type-move", "--write"), (1, "", "the_list: only the List producer can run type-move\n"))
            self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "Answer",
                                          "--keeper", BOB.id),
                             (1, "", f"the_list: no List folder for keeper {BOB.id}\n{new_item_answer.refused_answer('Answer')}\n"))
        legacy = self.add(changes={"producer": OTHER.id})
        self.write_legacy_question(legacy, question_record.Question("Q1", START.isoformat(), "Which check passed?"))
        folder = list_records.folder(BOB.id)
        folder.mkdir(parents=True)
        path = folder / f"{legacy.id}.md"
        _ = (list_records.folder(MORTY.id) / path.name).rename(path)
        before = path.read_bytes()
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OWNER.current_session}):
            self.assertEqual(self.command("answer", legacy.id, "--question", "Q1", "--text", "Answer",
                                          "--keeper", BOB.id),
                             (1, "", "the_list: Only the question recipient, the item producer or the List producer can answer.\n"
                              + new_item_answer.refused_answer("Answer", (
                                  the_list.question_answer_command(BOB.id, legacy.id, "Q1"),)) + "\n"))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(the_list.records(MORTY.id), [item])
        legacy = self.legacy_item(BOB, list_records.ItemState.WORKING)
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(BOB.id, legacy.id, list_records.PageRequest("ask", "question", "Ready?"), status)
        opened = list_records.load(BOB.id, legacy.id)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            self.assertEqual(self.command("answer", legacy.id, "--question", "Q1", "--text", "Answer",
                                          "--keeper", BOB.id),
                             (1, "", "the_list: Only the question recipient, the item producer or the List producer can answer.\n"
                              + new_item_answer.refused_answer("Answer", (
                                  the_list.question_answer_command(BOB.id, legacy.id, "Q1"),)) + "\n"))
        self.assertEqual(list_records.load(BOB.id, legacy.id), opened)
        self.assertEqual(self.notices, [])

    def test_an_answer_with_no_staff_row_gives_the_words_and_the_command_back(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        self.write_legacy_question(item, question_record.Question("Q1", START.isoformat(), "Which check passed?"))
        before = list_records.load(MORTY.id, item.id)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": str(uuid4())}):
            for identity, options, keeper in ((item.id, (), MORTY.id), (item.id, ("--keeper", MORTY.id), MORTY.id),
                                              ("L999", (), None), ("L999", ("--keeper", MORTY.id), MORTY.id)):
                with self.subTest(identity=identity, options=options):
                    self.assertEqual(self.command("answer", identity, "--question", "Q1", "--text", "The page check.", *options),
                                     (1, "", "the_list: the current session has no staff row\n" + new_item_answer.refused_answer(
                                         "The page check.", (the_list.question_answer_command(keeper, identity, "Q1"),)) + "\n"))
        self.assertEqual(list_records.load(MORTY.id, item.id), before)

    def test_an_answer_with_no_reply_from_natedev_gives_the_words_and_the_command_back(self) -> None:
        words = "The page check."
        key = "question/owner/file.md"
        lost = subprocess.CompletedProcess(["ssh"], 255, "", "client_loop: send disconnect: Broken pipe\n")
        cases = (
            (the_list.main, ["answer", "L4", "--question", "Q1", "--text", words], "the_list",
             the_list.question_answer_command(None, "L4", "Q1")),
            (the_list.main, ["answer", "L4", "--keeper", MORTY.id, "--question=Q1", f"--text={words}"], "the_list",
             the_list.question_answer_command(MORTY.id, "L4", "Q1")),
            (change_page.main, ["answer-question", "--item", key, "--question", "Q1", "--text", words], "change_page",
             change_page.reply_command(key, "Q1")),
            (the_list.main, ["answer", "--new-item", "L9", "L4", "--question", "Q1", "--text", words], "the_list",
             the_list.question_answer_command(None, "L4", "Q1")),
            (the_list.main, ["answer", "L4", "--quest", "Q1", "--tex", words], "the_list",
             the_list.question_answer_command(None, "L4", "Q1")),
            (the_list.main, ["answer", "--question", "Q1", "--text", words], "the_list", None),
            (the_list.main, ["answer", "L4", "--text", words], "the_list", None),
            (the_list.main, ["answer", "--help"], "the_list", ""),
            (the_list.main, ["answer", "L4", "--question", "Q1", "--text"], "the_list", ""),
            (the_list.main, ["show", "L4"], "the_list", ""),
        )
        for command, arguments, label, answer in cases:
            with (self.subTest(arguments=arguments), patch.object(staff, "is_owner", return_value=False),
                  patch.object(ssh_command, "run_owner", return_value=lost), redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(command(arguments), 255)
                self.assertEqual(errors.getvalue(), f"{label}: natedev: client_loop: send disconnect: Broken pipe. "
                                 + "The result is not known. Read the record before you repeat the command."
                                 + ("" if answer == "" else " " + new_item_answer.returned_words(words, (answer,) if answer else None)) + "\n")

    def test_a_wrong_answer_command_keeps_its_error(self) -> None:
        for arguments, error in ((("L4", "--question", "Q1", "--text"), "argument --text: expected one argument"),
                                 (("L4", "--text", "The page check."), "the following arguments are required: --question"),
                                 (("--question", "Q1", "--text", "The page check."), "the following arguments are required: id")):
            with (self.subTest(arguments=arguments), redirect_stderr(io.StringIO()) as errors,
                  self.assertRaises(SystemExit) as stopped):
                _ = the_list.main(["answer", *arguments])
            self.assertEqual((stopped.exception.code, errors.getvalue().count("error: "), errors.getvalue().rstrip().endswith(error)),
                             (2, 1, True))

    def test_two_producers_add_to_mortys_sequence(self) -> None:
        first = self.add()
        for number, producer in enumerate((OTHER, BOB), start=2):
            with patch.dict(os.environ, {"CODEX_THREAD_ID": producer.current_session}):
                result = self.command("add", "--item-type", "Task", "--title", "Check the deployment", "--owner", RUNNER.id,
                                      "--source", "another name")
                self.assertEqual(result, (0, f"L{number}\n", ""))
                item = list_records.load(MORTY.id, f"L{number}")
                self.assertEqual((item.producer, item.log[0].source), (producer.id, producer.name))
                self.assertFalse(list_records.folder(producer.id).exists())
                for option, value in (("--producer", MORTY.id), ("--number", "100")):
                    result, output, _ = self.command("add", "--item-type", "Task", "--title", "Check the deployment",
                                                      "--owner", RUNNER.id, "--source", producer.name, option, value)
                    self.assertEqual((result, output), (1, ""))
        self.assertEqual([item.number for item in the_list.records(MORTY.id)], [first.number, 2, 3])

    def test_unpublished_reservation_does_not_reuse_its_number(self) -> None:
        first = self.add()
        with patch.object(record_store.NumberedRecords, "write", side_effect=OSError("Cannot publish the item")):
            with self.assertRaisesRegex(OSError, "Cannot publish the item"):
                _ = self.add()
        self.assertEqual(the_list.records(MORTY.id), [first])
        with self.assertRaisesRegex(list_records.ListError, "the next available number is L3"):
            _ = self.add(number=2)
        self.assertEqual(self.add().number, 3)

    def test_configured_list_keeper_keeps_old_reservations(self) -> None:
        self.assertEqual(self.add().number, 1)
        with patch.object(record_store.NumberedRecords, "write", side_effect=OSError("Cannot publish the item")):
            with self.assertRaisesRegex(OSError, "Cannot publish the item"):
                _ = self.add()
        config = self.list_config.with_name("console.conf")
        _ = config.write_text(f"page.list.owner={BOB.id}\n")
        with self.assertRaisesRegex(list_records.ListError, "only bob's List folder"):
            _ = self.add()

        result = self.command("add", "--item-type", "Task", "--title", "Check the new folder", "--owner", RUNNER.id, "--source", "morty")
        self.assertEqual(result, (0, "L3\n", ""))
        self.assertEqual(list_records.load(BOB.id, "L3").number, 3)

        _ = config.write_text(f"page.list.owner={MORTY.id}\n")
        self.assertEqual(self.add().number, 4)

    def test_producer_add_resolves_related_items_across_producers(self) -> None:
        foreign = self.add("Private prerequisite", changes={"producer": BOB.id})
        own = self.add("Visible prerequisite", changes={"producer": OTHER.id})
        command = ("add", "--item-type", "Task", "--title", "Track the result", "--owner", RUNNER.id, "--source", OTHER.name)
        refused = (1, "", "the_list: the referenced List item does not exist\n")
        cases = (
            ("--related-to", "L99", refused),
            ("--blocked-by", "L99:Complete", refused),
            ("--blocked-by", foreign.id + ":Complete", refused),
            ("--related-to", foreign.id, (0, "L3\n", "")),
        )
        with patch.dict(os.environ, {"CODEX_THREAD_ID": OTHER.current_session}):
            for option, reference, expected in cases:
                with self.subTest(option=option, reference=reference):
                    self.assertEqual(self.command(*command, option, reference), expected)
            self.assertEqual(self.command(*command, "--related-to", own.id, "--blocked-by", own.id + ":Complete"),
                             (0, "L4\n", ""))
            result, output, error = self.command("list", "--all")
            self.assertEqual((result, error), (0, ""))
            self.assertIn("Track the result", output)
            self.assertNotIn(foreign.title, output)
        self.assertEqual(list_records.load(MORTY.id, "L3").related_to, (foreign.number,))
        saved = list_records.load(MORTY.id, "L4")
        self.assertEqual(saved.related_to, (own.number,))
        self.assertEqual(saved.blocked_by, (list_records.ItemDependency(own.number, "Complete"),))

    def test_close_reopen_and_repeats_keep_the_record_and_number(self) -> None:
        item = self.add(number=70)
        _ = the_list.park(MORTY.id, item.id, START + timedelta(days=1), source="nate")
        path = list_records.folder(MORTY.id) / "L70.md"
        self.assertEqual(self.command("close", "--id", item.id, "--words", "Stop tracking this item", "--source", "nate"), (0, "", ""))
        closed = list_records.load(MORTY.id, item.id)
        self.assertEqual((closed.state, closed.closed, closed.closing_words),
                         (list_records.ItemState.CLOSED, START, "Stop tracking this item"))
        self.assertIs(closed.parked_until, list_records.NoTimestamp.UNSET)
        self.assertEqual(the_list.records(MORTY.id), [])
        self.assertEqual(the_list.records(MORTY.id, include_closed=True), [closed])
        self.assertNotIn("| 70 |", self.command("list")[1])
        self.assertIn("| 70 |", self.command("list", "--all")[1])
        before = path.read_bytes(), path.stat().st_mtime_ns
        notice = the_list.PageItemNotice("late", "Different words", "remove")
        with self.assertRaises(the_list.ActionChanged):
            _ = the_list.close(MORTY.id, item.id, notice.words, source=list_records.PAGE_SOURCE, notice=notice)
        _ = the_list.close(MORTY.id, item.id, "Stop tracking this item", source="nate")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(self.add().number, 71)
        for args in (("update", "--id", item.id, "--state", "Working", "--source", "morty"),
                     ("park", "--id", item.id, "--until", "", "--source", "morty"),
                     ("close", "--id", item.id, "--words", "Different words", "--source", "nate")):
            with self.subTest(args=args):
                self.assertEqual(self.command(*args)[0], 1)
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(self.command("reopen", "--id", item.id, "--source", "nate"), (0, "", ""))
        reopened = list_records.load(MORTY.id, item.id)
        self.assertEqual(reopened.state, list_records.ItemState.NEW)
        self.assertEqual(reopened.closing_words, "")
        self.assertIs(reopened.closed, list_records.NoTimestamp.UNSET)
        self.assertEqual(reopened.log[:-1], closed.log)
        self.assertEqual(reopened.log[-1].what, list_records.Reopened())
        before = path.read_bytes(), path.stat().st_mtime_ns
        _ = the_list.reopen(MORTY.id, item.id, source="nate")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_duplicate_updates_and_reads_do_not_write(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / "L1.md"
        _ = the_list.update(MORTY.id, item.id, {"title": item.title}, source="morty")
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        before = path.read_bytes(), path.stat().st_mtime_ns
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        _ = the_list.update(MORTY.id, item.id, {}, source="morty")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_clean_evidence_removes_only_the_migration_copy_once(self) -> None:
        block = 'Source checkins.json item:\n\n{"owner": "sdlc", "nested": {"state": "Delivered"}}\n'
        cases = (
            ("Keep these words.  \n\n## A heading\n\nKeep this line.\n\n \t\n" + block,
             "Keep these words.  \n\n## A heading\n\nKeep this line.", False),
            (" \t\n\n" + block, "", False),
            ("Closed evidence.\r\n\r\n" + block.replace("\n", "\r\n"), "Closed evidence.", True),
            ("Earlier words.\n\n" + block + "\n\nRecorded identity evidence:\n\nKeep these later words.  \n\n",
             "Earlier words.\n\nRecorded identity evidence:\n\nKeep these later words.  \n\n", False),
            ("Keep every line.\n\n", "Keep every line.\n\n", False),
            ("The Source checkins.json item: words stay.\n", "The Source checkins.json item: words stay.\n", False),
            ("Source checkins.json item:\nA person wrote this.", "Source checkins.json item:\nA person wrote this.", False),
            ('Source checkins.json item:\n{"owner": "sdlc"}}\n', 'Source checkins.json item:\n{"owner": "sdlc"}}\n', False),
            ('Source checkins.json item:\n{"owner": "sdlc"},\n', 'Source checkins.json item:\n{"owner": "sdlc"},\n', False),
        )
        originals: list[tuple[list_records.ListItem, str]] = []
        for evidence, expected, closed in cases:
            item = self.add(changes={"evidence": evidence, "next_step": block,
                                     "latest_status": block, "done_when": block})
            if closed:
                item = the_list.close(MORTY.id, item.id, "The user removed it", source="nate")
            originals.append((item, expected))
        paths = [list_records.folder(MORTY.id) / f"{item.id}.md" for item, _ in originals]
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": OWNER.current_session}):
            self.assertEqual(self.command("clean-evidence", "--source", "morty"),
                             (1, "", "the_list: the current session must be a producer\n"))
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in paths], before)
        moment = START + timedelta(minutes=1)
        with patch.object(the_list, "now", return_value=moment):
            self.assertEqual(self.command("clean-evidence", "--source", "morty"), (0, "4 changed; 5 unchanged\n", ""))
        for index, (original, expected) in enumerate(originals):
            with self.subTest(item=original.id):
                cleaned = list_records.load(MORTY.id, original.id)
                self.assertEqual(cleaned.evidence, expected)
                if original.evidence != expected:
                    entry = list_records.ItemChange(moment, list_records.EvidenceCopyRemoved("checkins.json"), "morty")
                    self.assertEqual(cleaned, replace(original, evidence=expected, updated=moment, log=(*original.log, entry)))
                else:
                    self.assertEqual(cleaned, original)
                    self.assertEqual((paths[index].read_bytes(), paths[index].stat().st_mtime_ns), before[index])
        after = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
        self.assertEqual(self.command("clean-evidence", "--source", "morty"), (0, "0 changed; 9 unchanged\n", ""))
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in paths], after)

    def test_clean_evidence_refuses_a_recursive_row_before_changing_other_rows(self) -> None:
        evidence = 'Source checkins.json item:\n\n{"owner": "sdlc"}\n'
        cleanable = self.add("Cleanable item", changes={"evidence": evidence})
        damaged = self.add("Unreadable item")
        store = list_draft.list_records(MORTY.id, list_records.ListError)
        fields, body = store.read(damaged.id)
        depth = 20_000
        fields["schedule"] = "[" * depth + "0" + "]" * depth
        store.write(damaged.id, fields, body)
        paths = (store.path(cleanable.id), store.path(damaged.id))
        before = [path.read_bytes() for path in paths]

        status, output, errors = self.command("clean-evidence", "--source", "morty")

        for path, original in zip(paths, before, strict=True):
            self.assertTrue(path.read_bytes() == original, f"{path.name} changed")
        self.assertEqual((status, output), (1, ""))
        self.assertIn(damaged.id, errors)

    def test_clean_evidence_removes_the_matching_row_copy_once(self) -> None:
        block = ("## {number}. The former title\n\n**List state:** Working\n\n"
                 + "- **Owner:** sdlc\n- **Next:** Check the result\n  on the other machine.\n")
        copied_json = 'Source checkins.json item:\n\n{"owner": "sdlc"}\n'
        cases = (
            (block, "", 0, 1),
            (block + "\nKeep these later words.  \n\n", "Keep these later words.  \n\n", 0, 1),
            ("Keep earlier words.\n\n" + block + "\n## Human evidence\n\nKeep this proof.\n",
             "Keep earlier words.\n\n## Human evidence\n\nKeep this proof.\n", 0, 1),
            (block.replace("{number}", "999"), block.replace("{number}", "999"), 0, 0),
            (block.replace("**List state:** Working\n\n", ""),
             block.replace("**List state:** Working\n\n", ""), 0, 0),
            ("## {number}. Title\n\n**List state:** Working\n\nKeep human evidence.\n",
             "## {number}. Title\n\n**List state:** Working\n\nKeep human evidence.\n", 0, 0),
            (block.replace("\n", "\r\n"), "", 0, 1),
            (copied_json + "\n" + block + "\nKeep the proof.\n", "Keep the proof.\n", 1, 1),
            (block + "\n" + copied_json + "\nKeep the proof.\n", "Keep the proof.\n", 1, 1),
        )
        originals: list[tuple[list_records.ListItem, str, int, int]] = []
        for number, (evidence, expected, json_entries, row_entries) in enumerate(cases, 54):
            item = self.add(number=number, changes={"evidence": evidence.replace("{number}", str(number))})
            if number == 54:
                item = the_list.close(MORTY.id, item.id, "Finished", source="nate")
            originals.append((item, expected.replace("{number}", str(number)), json_entries, row_entries))
        moment = START + timedelta(minutes=1)
        with patch.object(the_list, "now", return_value=moment), patch.object(
                record_store.NumberedRecords, "write", autospec=True, side_effect=record_store.NumberedRecords.write) as save:
            self.assertEqual(self.command("clean-evidence", "--source", "morty"), (0, "6 changed; 3 unchanged\n", ""))
        self.assertEqual(save.call_count, 6)
        for original, expected, json_entries, row_entries in originals:
            with self.subTest(item=original.id):
                entries = (
                    (list_records.ItemChange(moment, list_records.EvidenceCopyRemoved("checkins.json"), "morty"),)
                    * json_entries
                    + (list_records.ItemChange(moment, list_records.EvidenceCopyRemoved("the List row"), "morty"),)
                    * row_entries
                )
                cleaned = list_records.load(MORTY.id, original.id)
                self.assertEqual(cleaned, replace(original, evidence=expected,
                    updated=moment if entries else original.updated, log=(*original.log, *entries)))
        paths = [list_records.folder(MORTY.id) / f"{item.id}.md" for item, _, _, _ in originals]
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
        self.assertEqual(self.command("clean-evidence", "--source", "morty"), (0, "0 changed; 9 unchanged\n", ""))
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in paths], before)

    def test_clean_evidence_keeps_a_human_bullet_after_the_row_copy(self) -> None:
        proof = "- Deployment failed. Keep this proof.\n"
        block = "## 54. Former title\n\n**List state:** Working\n\n- **Owner:** sdlc\n"
        item = self.add(number=54, changes={"evidence": block + "\n" + proof})
        self.assertEqual(self.command("clean-evidence", "--source", "morty"), (0, "1 changed; 0 unchanged\n", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).evidence, proof)
        self.assertEqual(self.command("clean-evidence", "--source", "morty"), (0, "0 changed; 1 unchanged\n", ""))

    def test_clean_evidence_keeps_text_with_one_leading_space_after_the_row_copy(self) -> None:
        proof = " Keep this proof.\n"
        block = "## 54. Former title\n\n**List state:** Working\n\n- **Owner:** sdlc\n"
        item = self.add(number=54, changes={"evidence": block + "\n" + proof})
        self.assertEqual(self.command("clean-evidence", "--source", "morty"), (0, "1 changed; 0 unchanged\n", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).evidence, proof)
        self.assertEqual(self.command("clean-evidence", "--source", "morty"), (0, "0 changed; 1 unchanged\n", ""))

    def test_original_question_link_reads_studio_and_review_evidence(self) -> None:
        key = "submission/question/q1-fixture"
        card = new_item_dialog.STUDIO_CARD_PATH + "?" + urlencode({"body": key})
        old = "/console/review.html#" + urlencode({"jump": key})
        for evidence in (old, card, console_paths.console_place_url("studio", card)):
            with self.subTest(evidence=evidence):
                item = the_list.add(MORTY.id, "Which layout should the page use?", owner=RUNNER.id,
                                    source=list_records.PAGE_SOURCE, changes={"evidence": evidence + "\nMore evidence."})
                self.assertEqual(the_list.original_question_link(list_records.load(MORTY.id, item.id)), key)

    def test_link_finds_old_proposals_by_number_and_key(self) -> None:
        from scripts.production import proposal_issue

        folder = self.root / "rust/hanadocs/issues"
        folder.mkdir(parents=True)
        for status in ("open", "closed"):
            for option in ("--review", "--review-key"):
                with self.subTest(status=status, option=option):
                    code, output, error = self.command("add", "--title", "Old proposal", "--item-type", "Proposal",
                                                       "--owner", MORTY.id, "--source", "morty")
                    self.assertEqual((code, error), (0, ""))
                    identity = output.strip()
                    number = "P" + identity[1:]
                    path = folder / f"old proposal {number}.md"
                    _ = path.write_text(f'---\nproposal_id: "{number}"\nstatus: open\ntags: [issue]\n---\n')
                    key = f"proposal/{path}"
                    if status == "closed":
                        reason = "nate, Dec 20: closed and stored"
                        with redirect_stdout(io.StringIO()):
                            self.assertEqual(proposal_issue.main(["close", str(path), "--reason", reason]), 0)
                        self.assertEqual(record_store.read_header(path)["reason"], [reason])
                        self.assertEqual(self.command("close", "--id", identity, "--words", reason,
                                                      "--source", "morty"), (0, "", ""))
                    before = list_records.load(MORTY.id, identity)
                    value = number if option == "--review" else key
                    self.assertEqual(self.command("link", identity, option, value, "--source", "morty"), (0, "", ""))
                    linked = list_records.load(MORTY.id, identity)
                    self.assertEqual(linked.reviews, (key,))
                    self.assertIs(linked.state, before.state)
                    self.assertEqual(linked.closing_words, before.closing_words)

    def test_link_refuses_an_unknown_proposal_key(self) -> None:
        item = self.add()
        key = f"proposal/{self.root}/rust/hanadocs/issues/missing.md"
        self.assertEqual(self.command("link", item.id, "--review-key", key, "--source", "morty"),
                         (1, "", f"the_list: unknown review key: {key}\n"))
        self.assertEqual(list_records.load(MORTY.id, item.id), item)

    def test_link_keeps_a_closed_item_read_and_in_place(self) -> None:
        review = investigation.write_record(OWNER.id, "Old review", "Read the result.",
                                            waiting_why="The owner must complete the investigation.")
        key = f"investigation/{OWNER.id}/{review.id}"
        closed = the_list.close(MORTY.id, self.add().id, "The work is complete.", source="nate")
        root = self.root / "reviews"

        def sort_values() -> str:
            rows = list_page.render_closed_rows(root).decode()
            match, = re.finditer(r'data-sort-values="([^"]+)"', rows)
            return match[1]

        before = sort_values()
        later = START + timedelta(days=1)
        with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root)}), patch.object(the_list, "now", return_value=later):
            self.assertEqual(self.command("link", closed.id, "--review-key", key, "--source", "morty"), (0, "", ""))
        linked = list_records.load(MORTY.id, closed.id)
        self.assertEqual(linked.reviews, (key,))
        self.assertIs(linked.state, list_records.ItemState.CLOSED)
        self.assertIs(linked.unread_at, list_records.NoTimestamp.UNSET)
        self.assertFalse(linked.marks)
        self.assertEqual(the_list.order(linked), the_list.order(closed))
        self.assertEqual(sort_values(), before)
        event = list_records.ItemChange(later, list_records.ReviewLinksChanged("Linked reviews", (key,)), "morty")
        self.assertEqual(linked, replace(closed, reviews=(key,), log=(*closed.log, event)))

    def test_review_links_keep_order_history_and_repeat_without_writes(self) -> None:
        first = investigation.write_record(OWNER.id, "First review", "Read the first result.", waiting_why='The owner must complete the investigation.')
        second = investigation.write_record(OWNER.id, "Second review", "Read the second result.", waiting_why='The owner must complete the investigation.')
        identities = (f"{OWNER.name}/{first.id}", f"{OWNER.name}/{second.id}")
        keys = tuple(f"investigation/{OWNER.id}/{review.id}" for review in (first, second))
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root / "reviews")}), patch.object(
                review_items, "read", wraps=review_items.read) as read:
            self.assertEqual(self.command("link", item.id, "--review", identities[1], "--review", identities[0],
                                          "--review", identities[1], "--source", "morty"), (0, "", ""))
        read.assert_called_once()
        linked = list_records.load(MORTY.id, item.id)
        self.assertEqual(linked.reviews, keys[::-1])
        self.assertEqual(linked.log[:-1], item.log)
        self.assertEqual(linked.log[-1],
                         list_records.ItemChange(START, list_records.ReviewLinksChanged("Linked reviews", keys[::-1]), "morty"))
        self.assertEqual(replace(linked, reviews=item.reviews, log=item.log), item)
        before = path.read_bytes(), path.stat().st_mtime_ns
        with patch.object(review_items, "read", return_value=[]) as read:
            self.assertEqual(self.command("link", item.id, "--review-key", keys[0], "--source", "morty"), (0, "", ""))
            read.assert_not_called()
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(self.command("unlink", item.id, "--review-key", keys[1], "--review-key", keys[1],
                                     "--source", "morty"), (0, "", ""))
        unlinked = list_records.load(MORTY.id, item.id)
        self.assertEqual(unlinked.reviews, (keys[0],))
        self.assertEqual(unlinked.log[:-1], linked.log)
        self.assertEqual(unlinked.log[-1].what, list_records.ReviewLinksChanged("Unlinked reviews", (keys[1],)))
        before = path.read_bytes(), path.stat().st_mtime_ns
        with patch.object(review_items, "read", return_value=[]):
            self.assertEqual(self.command("unlink", item.id, "--review", "missing/C9", "--source", "morty"),
                             (1, "", "the_list: unknown review id: missing/C9\n"))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        with patch.object(review_items, "read", return_value=[]):
            self.assertEqual(self.command("link", item.id, "--review-key", keys[0], "--review", "missing/C9",
                                          "--source", "morty"), (1, "", "the_list: unknown review id: missing/C9\n"))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        _ = the_list.close(MORTY.id, item.id, "Stop tracking", source="nate")
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual(self.command("link", item.id, "--review", identities[0], "--source", "morty"), (0, "", ""))
        self.assertEqual(self.command("unlink", item.id, "--review", identities[0], "--source", "morty"),
                         (1, "", f"the_list: {item.id}: reopen the Closed item before changing it. "
                          + "Use --review-key to remove a review link.\n"))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_closed_item_cannot_take_a_review_from_another_item(self) -> None:
        key = "runner/C11"
        owner = the_list.link(MORTY.id, self.add().id, (key,), source="morty")
        closed = the_list.close(MORTY.id, self.add().id, "The work is complete.", source="nate")
        with self.assertRaisesRegex(list_records.ListError, "another List item already holds runner/C11"):
            _ = the_list.link(MORTY.id, closed.id, (key,), source="morty")
        self.assertEqual(list_records.load(MORTY.id, closed.id), closed)
        self.assertEqual(list_records.load(MORTY.id, owner.id), owner)

    def register_list_picture(self, title: str) -> image_store.ImageRecord:
        from scripts.review_links.test_images import PNG

        shot = self.root / "list-picture.png"
        _ = shot.write_bytes(PNG)
        return image_store.register_file(shot, images.images_root(self.root / "reviews"), title)

    def test_change_verdict_report_moves_the_saved_item_to_working(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME})})
        key = "runner/C11"
        for words in ("Check the margin.", "Check the left margin."):
            with self.subTest(words=words):
                report = list_records.ListReport(list_records.ReportKind.CHANGE, key, words)
                destination = the_list.file_change_verdict_report(item.id, key, words, title=item.title)
                self.assertEqual(destination, list_destination.ListDestination(MORTY.id, item.number))
                filed = list_records.load(MORTY.id, item.id)
                self.assertEqual(filed.report, report)
                self.assertEqual(filed.state, list_records.ItemState.WORKING)

        with self.subTest(verdict="a new verdict names a different picture"):
            pictures = tuple(self.register_list_picture(title) for title in ("First", "Second"))
            other = self.add("Check the pictures")
            other_key = "runner/C12"
            verdicts = [f"Check {images.PAGE_PATH}#image={picture['id']}" for picture in pictures]
            for words in verdicts:
                _ = the_list.file_change_verdict_report(other.id, other_key, words, title=other.title)
            saved = list_records.load(MORTY.id, other.id)
            self.assertEqual([event.words for entry in saved.log
                              if isinstance(event := entry.what, list_records.ChangeVerdict)], verdicts)

        with self.subTest(retry="picture cleanup and review row move"):
            words = "Check /console/images.html#image=abcdef123456"
            _ = the_list.file_change_verdict_report(item.id, key, words, title=item.title)
            reviews = self.root / "reviews"
            with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(reviews)}), redirect_stdout(io.StringIO()):
                self.assertEqual(images.main(["clean-links", "--write"]), 0)
            moved = "joined/C2"
            names = change_routing.ListRowRemap(reviews / "change-review - joined.md",
                                                {reviews / "change-review - runner.md": {"C11": "C2"}}, {})
            for path, data in the_list.remap_change_item_keys(names, {moved: key}, None).items():
                _ = path.write_bytes(data)
            saved = list_records.load(MORTY.id, item.id)
            _ = the_list.file_change_verdict_report(item.id, moved, words, title=item.title)
            retried = list_records.load(MORTY.id, item.id)
            verdicts = [(event.evidence_key, event.words) for entry in retried.log
                        if isinstance(event := entry.what, list_records.ChangeVerdict)]
            self.assertEqual(verdicts[-1], (moved, "Check (picture deleted)"))
            self.assertEqual(retried.log, saved.log)

        with self.subTest(retry="picture cleanup on a later report"):
            other = self.add("Check a later picture")
            words = "Check /console/images.html#image=abcdef123456"
            _ = the_list.file_change_verdict_report(other.id, "runner/C14", "Keep this.", title=other.title)
            _ = the_list.file_change_verdict_report(other.id, "runner/C13", words, title=other.title)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(images.main(["clean-links", "--write"]), 0)
            retried = list_records.load(MORTY.id, other.id)
            self.assertEqual(retried.later_reports[0].words, "Check (picture deleted)")
            self.assertEqual(retried.report, list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C14", "Keep this."))

        with self.subTest(retry="cleanup removes just one of two stale links"):
            other = self.add("Check two stale pictures")
            first = self.register_list_picture("First picture")
            stale = f"{images.PAGE_PATH}#image={first['id']}"
            second = self.register_list_picture("Second picture")
            words = f"Check {stale} and {images.PAGE_PATH}#image={second['id']}."
            directory = images.images_root(self.root / "reviews")
            _ = the_list.file_change_verdict_report(other.id, key, words, title=other.title)
            shutil.rmtree(directory / second["id"])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(images.main(["clean-links", "--write"]), 0)
            shutil.rmtree(directory / first["id"])
            _ = the_list.file_change_verdict_report(other.id, key, words, title=other.title)
            retried = list_records.load(MORTY.id, other.id)
            self.assertEqual([entry.what.words for entry in retried.log if isinstance(entry.what, list_records.ChangeVerdict)],
                             [f"Check {stale} and (picture deleted)."])

        with self.subTest(retry="deleted picture answers are unreadable"):
            other = self.add("Keep the cleaned verdict")
            picture = self.register_list_picture("Picture to delete")
            words = f"Check {images.PAGE_PATH}#image={picture['id']}."
            directory = images.images_root(self.root / "reviews")
            _ = the_list.file_change_verdict_report(other.id, key, words, title=other.title)
            image_store.write_answers(directory, image_store.new_answers(picture))
            shutil.rmtree(directory / picture["id"])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(images.main(["clean-links", "--write"]), 0)
            path = list_records.folder(MORTY.id) / f"{other.id}.md"
            before = path.read_bytes()
            answer_file, = directory.glob(f"*{picture['id']}.json")
            answer_file.unlink()
            answer_file.mkdir()
            with self.assertRaisesRegex(ValueError, "Cannot check the picture links"):
                _ = the_list.file_change_verdict_report(other.id, key, words, title=other.title)
            self.assertEqual(path.read_bytes(), before)

    def test_the_handoff_index_names_only_rows_with_a_wanted_key(self) -> None:
        plain, held = self.add("Plain item"), self.add("Report item")
        _ = the_list.file_change_verdict_report(held.id, "runner/C11", "Check the margin.", title=held.title)
        index = the_list.handoff_index_path()
        sources: list[Path] = []
        rows = the_list.handoff_list_records({"runner/C11"}, sources=sources)
        self.assertEqual([(row.keeper, row.item.id) for row in rows], [(MORTY.id, held.id)])
        self.assertEqual(sources, [index, list_records.folder(MORTY.id) / f"{held.id}.md"])
        self.assertEqual(the_list.handoff_list_records({"runner/C99"}), [])
        saved = (index.read_bytes(), index.stat().st_mtime_ns)
        _ = the_list.update(MORTY.id, plain.id, {"title": "Plain item, new title"}, source="nate")
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), saved,
                         "a save that changes no handoff key must not expire the status line")
        with patch.object(the_list, "_record_handoffs"):
            _ = the_list.file_change_verdict_report(plain.id, "runner/C12", "Check the gap.", title=plain.title)
        rows = the_list.handoff_list_records({"runner/C12"})
        self.assertEqual([row.item.id for row in rows], [plain.id], "an unrecorded write must cause a rebuild")
        report_read_error = Mock()
        scan = the_list._scanned_handoff_index(on_read_error=report_read_error)  # pyright: ignore[reportPrivateUsage]
        report_read_error.assert_not_called()
        scanned = json.dumps(scan, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
        self.assertEqual(index.read_text(encoding="utf-8"), scanned)
        index.unlink()
        self.assertEqual([row.item.id for row in the_list.handoff_list_records({"runner/C11", "runner/C12"})],
                         [plain.id, held.id])
        self.assertFalse(index.exists(), "a reader does not create the index")
        _ = the_list.update(MORTY.id, plain.id, {"title": "Plain item, third title"}, source="nate")
        self.assertEqual(index.read_text(encoding="utf-8"), scanned, "the next save writes the index")

    def test_a_page_reads_the_saved_index_and_the_new_keys_of_the_opened_item(self) -> None:
        opened, other = self.add("Opened item"), self.add("Other item")
        _ = the_list.handoff_list_records({"runner/C11"})
        for item, key in ((opened, "runner/C11"), (other, "runner/C12")):
            with patch.object(the_list, "_record_handoffs"):
                _ = the_list.file_change_verdict_report(item.id, key, "Check the margin.", title=item.title)
        row = list_records.ScannedListRow(MORTY.id, list_records.load(MORTY.id, opened.id))

        def found(index: the_list.ReviewHandoffIndex) -> list[str]:
            return [entry.item.id for entry in the_list.review_handoff_list_records(
                {"runner/C11", "runner/C12"}, set(), ZoneInfo("UTC"), sources=[], on_read_error=Mock(),
                on_read_success=Mock(), index=index)]

        with patch.object(the_list, "_rebuilt_handoff_index", side_effect=AssertionError("a page request read every List row")):
            self.assertEqual(found(the_list.ReviewHandoffIndex.for_page(ZoneInfo("UTC"), (row,))), [opened.id])
        self.assertEqual(found(the_list.ReviewHandoffIndex()), [opened.id, other.id])
        self.assertEqual(found(the_list.ReviewHandoffIndex.for_page(ZoneInfo("UTC"))), [opened.id, other.id])

    def test_a_save_does_not_wait_for_an_index_rebuild_and_keeps_its_row(self) -> None:
        saved, unrecorded = self.add("Saved in the scan"), self.add("Unrecorded item")
        _ = the_list.handoff_list_records({"runner/C11"})
        with patch.object(the_list, "_record_handoffs"):
            _ = the_list.file_change_verdict_report(unrecorded.id, "runner/C12", "Check the gap.", title=unrecorded.title)
        scan = the_list._scanned_handoff_index  # pyright: ignore[reportPrivateUsage]

        def save_after_scan(*, on_read_error: Callable[[Path, Exception], None],
                            on_read_success: Callable[[Path], None] | None = None,
                            zone: ZoneInfo | None = None) -> the_list.HandoffIndex:
            index = scan(on_read_error=on_read_error, on_read_success=on_read_success, zone=zone)
            with ThreadPoolExecutor(1) as other:
                _ = other.submit(the_list.file_change_verdict_report, saved.id, "runner/C11", "Check the margin.",
                                 title=saved.title).result(timeout=20)
            return index

        with patch.object(the_list, "_scanned_handoff_index", side_effect=save_after_scan) as scanned:
            for _ in range(2):
                self.assertEqual({row.item.id for row in the_list.handoff_list_records({"runner/C11", "runner/C12"})},
                                 {saved.id, unrecorded.id})
            scanned.assert_called_once()

    def test_one_unreadable_handoff_row_reports_one_read_error(self) -> None:
        held = self.add("Report item")
        _ = the_list.file_change_verdict_report(held.id, "runner/C11", "Check the margin.", title=held.title)
        error = list_records.ListError("damaged row")
        reported: list[tuple[Path, Exception, the_list.SavedHandoffMatch]] = []
        with (patch.object(list_records, "load", side_effect=error), redirect_stderr(io.StringIO()) as printed):
            rows = the_list.handoff_list_records(
                {"runner/C11"}, on_read_error=lambda path, failure, match: reported.append((path, failure, match)))
        self.assertEqual(rows, [])
        self.assertEqual(reported, [(list_records.folder(MORTY.id) / f"{held.id}.md", error,
                                     the_list.SavedHandoffMatch.KNOWN)])
        self.assertEqual(printed.getvalue(), f"List item {MORTY.id}/{held.id}: damaged row\n")

    def test_review_handoff_scan_reports_an_empty_folder_and_a_read_row(self) -> None:
        row = self.add("Read this List row")
        empty = the_list.folder(staff.StaffId("fixture-empty"))
        empty.mkdir(parents=True)
        the_list.handoff_index_path().unlink(missing_ok=True)
        found: list[Path] = []
        failed = Mock()
        _ = the_list.review_handoff_list_records(
            {"runner/C11"}, set(), ZoneInfo("UTC"), sources=[], on_read_error=failed,
            on_read_success=found.append, index=the_list.ReviewHandoffIndex())
        failed.assert_not_called()
        self.assertIn(empty, found)
        self.assertIn(the_list.folder(MORTY.id) / f"{row.id}.md", found)

    def test_a_new_item_keeps_the_handoff_index_current(self) -> None:
        _ = self.add("First item")
        _ = the_list.handoff_list_records({"runner/C11"})
        report = list_records.ListReport(list_records.ReportKind.BUG, "investigation/runner/I1", "Repair the margin.", "runner/draft-1")
        with patch.object(the_list, "_rebuilt_handoff_index", side_effect=AssertionError("read every List row")):
            _ = self.add("Second item")
            self.assertEqual(the_list.handoff_list_records({"runner/C11"}), [])
            destination = the_list.file_report(MORTY.id, report, "Repair the margin", owner=RUNNER.id,
                                               producer=MORTY.id, unit="", source="nate")
            row, = the_list.handoff_list_records({report.evidence_key})
        self.assertEqual(row.item.number, destination.number)

    def test_a_change_task_keeps_the_handoff_index_current(self) -> None:
        _ = self.add("First item")
        _ = the_list.handoff_list_records({"runner/C11"})
        with patch.object(the_list, "_rebuilt_handoff_index", side_effect=AssertionError("read every List row")):
            saved = the_list.change_task("Show the margin", RUNNER.id, list_exchange.Nate.USER, "runner/C{}".format,
                                         lambda item: item, 0, merge="a" * 40, check="Open the page", live=False)
            self.assertEqual(the_list.handoff_list_records({"runner/C11"}), [])
        self.assertEqual(list_records.load(MORTY.id, saved.item.id).reviews, saved.item.reviews)

    def test_a_record_number_keeps_the_handoff_index_current(self) -> None:
        first = self.add("First item")
        _ = the_list.handoff_list_records({"runner/C11"})
        with patch.object(the_list, "_rebuilt_handoff_index", side_effect=AssertionError("read every List row")):
            destination = the_list.reserve_record_number(MORTY.id, self.root / "reservation.json")
            self.assertEqual(the_list.handoff_list_records({"runner/C11"}), [])
        self.assertEqual(destination, list_destination.ListDestination(MORTY.id, first.number + 1))

    def test_the_number_of_a_moved_efficiency_keeps_the_handoff_index_current(self) -> None:
        """The row write of the move makes the index old on purpose, so the index is read before that write."""
        _ = self.add("First item")
        _ = the_list.handoff_list_records({"runner/C11"})
        key = "efficiency/ledger.md/0"
        report = list_records.ListReport(list_records.ReportKind.EFFICIENCY, key, "Save tokens")
        details: new_records.EfficiencyDetails = {"night": "", "scope": "", "kind": "", "gain": "", "source_unit": "",
                                                  "source_report": ""}
        identity, _, save = the_list.prepare_efficiency_item(MORTY.id, RUNNER.id, report, details, ())
        write = record_store.NumberedRecords.write

        def read_then_write(store: record_store.NumberedRecords, record: str, fields: dict[str, str], body: str) -> None:
            with patch.object(the_list, "_rebuilt_handoff_index", side_effect=AssertionError("read every List row")):
                self.assertEqual(the_list.handoff_list_records({"runner/C11"}), [])
            write(store, record, fields, body)

        with patch.object(record_store.NumberedRecords, "write", autospec=True, side_effect=read_then_write) as written:
            save()
        written.assert_called_once()
        row, = the_list.handoff_list_records({key})
        self.assertEqual(row.item.id, identity)

    def test_a_report_filing_decodes_only_the_rows_that_name_the_report(self) -> None:
        others = [self.add(f"Other item {number}").id for number in range(3)]
        key, scope = "investigation/runner/I1", "runner/draft-1"
        report = list_records.ListReport(list_records.ReportKind.BUG, key, "Repair the margin.", scope)
        with patch.object(list_records, "load", wraps=list_records.load) as load:
            destination = the_list.file_report(MORTY.id, report, "Repair the margin", owner=RUNNER.id,
                                               producer=MORTY.id, unit="", source="nate")
            the_list.verify_report_destination(destination, report)
            same = the_list.file_report(MORTY.id, replace(report, evidence_key="investigation/runner/I2"), "Repair the margin",
                                        owner=RUNNER.id, producer=MORTY.id, unit="", source="nate")
        self.assertEqual(same, destination)
        self.assertTrue({call.args[1] for call in load.call_args_list}.isdisjoint(others))
        self.assertIn(f"L{destination.number}", {call.args[1] for call in load.call_args_list})

    def test_a_scan_for_a_key_refuses_a_row_with_no_header(self) -> None:
        item = self.add()
        _ = (the_list.folder(MORTY.id) / f"{item.id}.md").write_text("Unreadable List row.")
        with self.assertRaisesRegex(list_records.IncompleteListScan, "missing frontmatter"):
            _ = list_records.scan_list_records(naming=("investigation/runner/I1",))

    def test_a_scan_for_a_key_decodes_no_header_of_a_whole_row(self) -> None:
        item = self.add('Say "yes" \\ then 日本')
        _ = the_list.link(MORTY.id, item.id, ("runner/C1",), source="test")
        with patch.object(record_store.NumberedRecords, "parse_text", side_effect=AssertionError("a full decode")):
            self.assertEqual(list_records.scan_list_records(naming=("investigation/runner/I1",)), ())

    def test_a_scan_for_a_key_refuses_each_kind_of_damaged_header(self) -> None:
        item = self.add()
        _ = the_list.link(MORTY.id, item.id, ("runner/C1",), source="test")
        path = the_list.folder(MORTY.id) / f"{item.id}.md"
        whole = path.read_text(encoding="utf-8")
        reviews = next(line for line in whole.splitlines() if line.startswith("reviews: "))
        for name, damaged in (
                ("links that end early", whole.replace(reviews, 'reviews: "[\\"runner/C1"')),
                ("a value that ends early", whole.replace(reviews, reviews[:-1])),
                ("an unknown escape", whole.replace(reviews, 'reviews: "\\x"')),
                ("a field two times", whole.replace(reviews, f"{reviews}\n{reviews}")),
                ("the number of another row", whole.replace(f'id: "{item.id}"', 'id: "L999"')),
                ("no end of the header", whole.replace("\n---\n", "\n"))):
            with self.subTest(name):
                self.assertNotEqual(damaged, whole)
                _ = path.write_text(damaged, encoding="utf-8")
                with self.assertRaises(list_records.IncompleteListScan):
                    _ = list_records.scan_list_records(naming=("investigation/runner/I1",))

    def test_a_scan_for_a_key_with_an_escaped_character_reads_every_row(self) -> None:
        key = 'runner "quoted"/C1'
        item = self.add()
        _ = the_list.link(MORTY.id, item.id, (key,), source="test")
        rows = list_records.scan_list_records(naming=(key,))
        self.assertEqual([row.item.reviews for row in rows if key in row.item.reviews], [(key,)])

    def test_unreadable_handoff_row_matches_the_index_that_selected_it(self) -> None:
        item = self.add("Report item")
        key = "runner/C11"
        _ = the_list.file_change_verdict_report(item.id, key, "Check the margin.", title=item.title)
        store = record_store.NumberedRecords(MORTY.id, "list", "L", "list item", list_records.ListError)
        index = the_list.handoff_index_path()
        row_key = f"{MORTY.id}/{item.id}"
        self.assertIn(row_key, index.read_text(encoding="utf-8"))
        error = list_records.ListError("damaged row")

        def replace_handoff_then_fail(*_args: object, **_kwargs: object) -> list_records.ListItem:
            with store.locked():
                the_list._save(store, item)  # pyright: ignore[reportPrivateUsage]
            self.assertNotIn(row_key, index.read_text(encoding="utf-8"))
            raise error

        report = Mock()
        with (patch.object(list_records, "load", side_effect=replace_handoff_then_fail) as load,
              redirect_stderr(io.StringIO())):
            self.assertEqual(the_list.handoff_list_records({key}, on_read_error=report), [])
        load.assert_called_once_with(MORTY.id, item.id, sources=None)
        report.assert_called_once_with(store.path(item.id), error, the_list.SavedHandoffMatch.KNOWN)

    def test_previous_reader_loads_the_exact_change_verdict_words(self) -> None:
        previous = self.previous_list_reader("89975e5e99")
        item = self.old_record()
        key = "runner/C11"
        single = "Check the margin."
        multiple = single + "\r\n\nKeep the second paragraph."
        for words, note in ((single, f"Does not work for {key}: {single}"),
                            (multiple, f"Does not work (multiline) for {key}: {json.dumps(multiple)}")):
            with self.subTest(words=words):
                _ = the_list.file_change_verdict_report(item.id, key, words, title=item.title)

                old_item = previous.load(MORTY.id, item.id)
                self.assertEqual(old_item.log[-1].what, note)
                verdict = list_records.load(MORTY.id, item.id).log[-1].what
                assert isinstance(verdict, list_records.ChangeVerdict)
                self.assertEqual((verdict.evidence_key, verdict.words), (key, words))

    def test_change_join_refuses_an_unreadable_report_or_log_reference(self) -> None:
        key = "runner/C11"
        item = self.add()
        _ = the_list.file_change_verdict_report(item.id, key, "Check the margin.", title=item.title)
        unlinked = the_list.unlink(MORTY.id, item.id, (key,), source="test")
        self.assertEqual(unlinked.reviews, ())
        store = list_draft.list_records(MORTY.id, list_records.ListError)
        fields, body = store.read(item.id)
        path = store.path(item.id)
        reviews = self.root / "reviews"
        names = change_routing.ListRowRemap(reviews / "change-review - joined.md",
                                            {reviews / "change-review - runner.md": {"C11": "C2"}}, {})
        log_only = {name: value for name, value in fields.items() if name != "report"}
        for fault in ("recursive schedule", "unreadable report", "unreadable log"):
            with self.subTest(fault=fault):
                if fault == "recursive schedule":
                    depth = 20_000
                    store.write(item.id, {**fields, "schedule": "[" * depth + "0" + "]" * depth}, body)
                    with self.assertRaises(RecursionError):
                        _ = list_records.load(MORTY.id, item.id)
                else:
                    store.write(item.id, {**(fields if fault == "unreadable report" else log_only),
                                          "state": "invalid"}, body)
                before = path.read_bytes()
                with self.assertRaisesRegex(list_records.IncompleteListScan, item.id):
                    _ = the_list.remap_change_item_keys(names, {"joined/C2": key}, None)
                self.assertEqual(path.read_bytes(), before)

    def test_repeat_change_link_skips_only_unrelated_damaged_items(self) -> None:
        item = self.add()
        unrelated = self.add()
        key = "runner/C11"
        linked = the_list.link(MORTY.id, item.id, (key,), source="test")
        folder = list_records.folder(MORTY.id)
        target = folder / f"{item.id}.md"
        damaged = folder / f"{unrelated.id}.md"
        before = target.read_bytes(), target.stat().st_mtime_ns
        original = damaged.read_bytes()
        _ = damaged.write_bytes(original + b"\xff")

        with redirect_stderr(io.StringIO()):
            self.assertEqual(the_list.link(MORTY.id, item.id, (key,), source="test"), linked)
        self.assertEqual((target.read_bytes(), target.stat().st_mtime_ns), before)

        keys = json.dumps(json.dumps([key])).encode()
        _ = damaged.write_bytes(original.replace(b'reviews: "[]"', b"reviews: " + keys) + b"\xff")
        with self.assertRaisesRegex(list_records.IncompleteListScan, unrelated.id):
            _ = the_list.link(MORTY.id, item.id, (key,), source="test")
        self.assertEqual((target.read_bytes(), target.stat().st_mtime_ns), before)

    def test_legacy_bug_ownership_refuses_an_unreadable_report(self) -> None:
        item = self.add()
        key = "investigation/owner/I1"
        store = list_draft.list_records(MORTY.id, list_records.ListError)
        fields, body = store.read(item.id)
        report = json.dumps([list_records.ReportKind.BUG, key, "The bug report."])
        store.write(item.id, {**fields, "report": report, "state": "invalid"}, body)

        with self.assertRaisesRegex(list_records.IncompleteListScan, item.id):
            _ = the_list.has_legacy_bug_report(key, "")

    def test_change_verdict_keeps_the_legacy_pick_for_two_open_or_closed_holders(self) -> None:
        for number, state in enumerate((list_records.ItemState.NEW, list_records.ItemState.CLOSED), start=11):
            with self.subTest(state=state):
                key = f"runner/C{number}"
                first = self.add()
                second = self.add()
                _ = the_list.link(MORTY.id, first.id, (key,), source="test")
                path = list_records.folder(MORTY.id) / f"{first.id}.md"
                original = path.read_bytes()
                _ = the_list.link(MORTY.id, second.id, (key,), source="test")
                _ = path.write_bytes(original)
                if state is list_records.ItemState.CLOSED:
                    _ = the_list.close(MORTY.id, first.id, "Finished", source="test")
                    _ = the_list.close(MORTY.id, second.id, "Finished", source="test")

                words = "Check the margin."
                destination = the_list.file_change_verdict_report(second.id, key, words, title=first.title)

                self.assertEqual(destination, list_destination.ListDestination(MORTY.id, first.number))
                saved = list_records.load(MORTY.id, first.id)
                self.assertEqual((saved.state, saved.reviews), (state, (key,)))
                self.assertEqual(saved.report, list_records.ListReport(list_records.ReportKind.CHANGE, key, words))
                self.assertEqual(list_records.load(MORTY.id, second.id).reviews, (key,))

    def test_unlink_removes_the_primary_change_item_link(self) -> None:
        reviews = self.root / "change-review"
        reviews.mkdir()
        path = reviews / "change-review - runner.md"
        keys = ("runner/C11", "runner/C12")
        for closed in (False, True):
            with self.subTest(closed=closed):
                item = self.add()
                _ = path.write_text("## To review\n\n| # | Change | Item |\n| --- | --- | --- |\n"
                                    + f"| C11 | Primary change | {item.id} |\n| C12 | Another change | L99 |\n")
                item = the_list.link(MORTY.id, item.id, keys, source="test")
                if closed:
                    item = the_list.close(MORTY.id, item.id, "Stop tracking", source="nate")
                before = path.read_bytes()
                with patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(reviews)}):
                    self.assertEqual(self.command("unlink", item.id, "--review-key", keys[0], "--source", "morty"),
                                     (0, "", ""))
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(saved.reviews, (keys[1],))
                self.assertEqual(saved.log[:-1], item.log)
                self.assertEqual(saved.log[-1].what, list_records.ReviewLinksChanged("Unlinked reviews", (keys[0],)))
                self.assertEqual(saved.state, item.state)
                self.assertEqual(saved.closed, item.closed)
                self.assertEqual(saved.closing_words, item.closing_words)
                if closed:
                    self.assertEqual(saved.unread_since, item.unread_since)
                self.assertEqual(path.read_bytes(), before)

    def test_review_link_ignores_a_producer_directory(self) -> None:
        folder = self.root / "producer"
        folder.mkdir()
        _ = (folder / "README.md").write_text("# Producer\n")
        members = staff.snapshot()
        rows = tuple(replace(row, doc=staff.LiveDoc(local_machine(), folder)) if row.id == MORTY.id
                     else row for row in members.rows)
        _ = staff.record_path().write_text(replace(members, rows=rows).encode())
        report = investigation.write_record(OWNER.id, "Read the result", "Check the result.", waiting_why="Check the result.")
        item = self.add()
        with (patch.object(change_review, "lists_directory", return_value=self.root),
              self.assertNoLogs(review_items.__name__, level="WARNING")):
            self.assertEqual(self.command("link", item.id, "--review", f"{OWNER.name}/{report.id}",
                                          "--source", "morty"), (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).reviews, (f"investigation/{OWNER.id}/{report.id}",))

    def test_review_link_reads_only_the_exact_key_and_sends_no_routing_alert(self) -> None:
        listing = self.root / f"{change_review.PREFIX}{RUNNER.name}.md"
        _ = listing.write_text(
            "## To review\n\n| # | Change | How to check | Producer |\n| --- | --- | --- | --- |\n"
            + "| C1 | Check the first result | Open the result | missing-producer |\n"
            + "| C2 | Check the other result | Open the result | another-missing-producer |\n", encoding="utf-8")
        key = f"{RUNNER.name}/C1"
        members = replace(staff.snapshot(), production=True)
        policy = change_routing.UnroutedAlertPolicy.SEND_WHEN_UNTRACKED
        for option, value in (("--review-key", key), ("--review", "unrouted/C1")):
            with self.subTest(option=option):
                item = self.add()
                with (patch.object(staff, "snapshot", return_value=members),
                      patch.object(change_review, "lists_directory", return_value=self.root),
                      patch.object(change_routing, "unrouted_alert_policy", policy),
                      patch.object(change_routing, "_is_real_list", return_value=True),
                      patch.object(change_routing, "waits_for_user", return_value=True),
                      patch.object(unrouted_alert, "notify") as notify,
                      patch.object(review_items, "read", wraps=review_items.read) as read):
                    status, _, errors = self.command("link", item.id, option, value, "--source", "morty")
                    self.assertIs(change_routing.unrouted_alert_policy, policy)
                self.assertEqual(status, 0, errors)
                self.assertIn(f"change {key}", errors)
                self.assertEqual((read.call_count, notify.call_count), (int(option == "--review"), 0))
                if option == "--review-key":
                    self.assertNotIn(f"change {RUNNER.name}/C2", errors)
                self.assertEqual(list_records.load(MORTY.id, item.id).reviews, (key,))

    def test_review_link_warns_and_skips_an_unreadable_change_list(self) -> None:
        unreadable = self.root / f"{change_review.PREFIX}broken.md"
        _ = unreadable.write_bytes(b"\xff")
        listing = self.root / f"{change_review.PREFIX}{RUNNER.name}.md"
        _ = listing.write_text(
            "## To review\n\n| # | Change | How to check | Producer |\n| --- | --- | --- | --- |\n"
            + f"| C1 | Review the result | Open the result | {RUNNER.id} |\n", encoding="utf-8")
        item = self.add()
        key = f"{RUNNER.name}/C1"
        with (patch.object(change_review, "lists_directory", return_value=self.root),
              self.assertLogs(review_items.__name__, level="WARNING") as warnings):
            self.assertEqual(self.command("link", item.id, "--review", key, "--source", "morty"), (0, "", ""))
        warning, = warnings.output
        self.assertIn(f"Review source {unreadable}:", warning)
        self.assertEqual(list_records.load(MORTY.id, item.id).reviews, (key,))

    def test_old_records_without_reviews_load_without_writes(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        _ = path.write_text(path.read_text().replace('reviews: "[]"\n', "").replace(f'producer: "{MORTY.id}"\n', ""))
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        self.assertEqual((item.reviews, item.producer), ((), MORTY.id))
        self.assertIs(list_records.load(MORTY.id, item.id).schedule, list_records.NoSchedule.UNSET)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_ask_cli_opens_an_ask_and_makes_the_item_unread(self) -> None:
        item = the_list.mark_read(MORTY.id, self.add().id, source="morty")
        self.assertNotIsInstance(item.unread_since, datetime)
        result = self.command("ask", item.id, "--kind", "go", "--target", OWNER.id, "--what", "Merge sdlc to main.",
                              "--why", "The merge needs nate's go.", "--config")
        self.assertEqual(result, (0, f"{item.id} A1\n", ""))
        saved = list_records.load(MORTY.id, item.id)
        ask, = saved.asks
        self.assertEqual((ask.ask_id, ask.kind, ask.target, ask.what, ask.why, ask.config, ask.opened, ask.is_open),
                         ("A1", list_records.AskKind.GO, OWNER.id, "Merge sdlc to main.", "The merge needs nate's go.",
                          True, START, True))
        self.assertEqual(the_list.open_asks(saved), (ask,))
        self.assertIsInstance(saved.unread_since, datetime)
        self.assertEqual(saved.log[-1].what, list_records.AskOpened(ask))

    def test_ask_cli_reports_review_defects_before_saving(self) -> None:
        for kind in ("go", "approval"):
            with self.subTest(kind=kind):
                item = self.add()
                go = ("--team", RUNNER.id, "--stops", "The merge waits.") if kind == "go" else ()
                args = ("ask", item.id, "--kind", kind, "--target", OWNER.id, "--what", "Merge the fix.",
                        "--why", "The fix is ready.", *go)
                verdict = review.QuestionAwaitingFacts("", ("Which fix is ready?",))
                with patch.object(review, "review_question", return_value=verdict) as reader:
                    code, _, error = self.command(*args)
                self.assertEqual(code, 1)
                self.assertIn("Which fix is ready?", error)
                self.assertEqual(list_records.load(MORTY.id, item.id).asks, ())
                words = "## Merge the fix.\n\nThe fix is ready."
                if kind == "go":
                    words += "\n\nChoices:\n- Wait: The merge waits."
                reader.assert_called_once_with(ANY, words, console_kind="question")
                with patch.object(review, "review_question") as repeated:
                    self.assertEqual(self.command(*args), (0, f"{item.id} A1\n", ""))
                repeated.assert_not_called()

    def test_a_fixed_rule_refusal_of_an_ask_is_its_one_refusal(self) -> None:
        """List 2237, from L473: four sentences and the model findings give one refusal, and three sentences save."""
        item = self.add()
        args = ("ask", item.id, "--kind", "go", "--target", OWNER.id, "--what", "Merge the fix.",
                "--team", RUNNER.id, "--stops", "The merge waits.", "--why")
        refused = review.QuestionReviewFailed("", ("Name the fix.",))
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", return_value=refused) as reader):
            code, _, errors = self.command(*args, "The fix is in. It is small. It merges today. You do nothing.",
                                           "--command", "x" * 201)
            self.assertEqual(code, 1)
            for finding in ("point-at-most-three-sentences", "Name the fix.", "Go command must have at most 200 characters"):
                self.assertIn(finding, errors)
            self.assertEqual(list_records.load(MORTY.id, item.id), item)
            self.assertEqual(self.command(*args, "The fix is in. It is small. It merges today.", "--command", "x" * 200),
                             (0, f"{item.id} A1\n", ""))
            reader.assert_called_once()

    def test_one_refusal_of_a_choice_names_each_faulty_text(self) -> None:
        item = self.add()
        refused = review.QuestionReviewFailed("", ("Name the report.",))
        args = ("ask", item.id, "--kind", "choice", "--target", RUNNER.id, "--what", "Which view?",
                "--why", "The report has two views.", "--answer", "Keep")
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", return_value=refused) as reader):
            code, _, errors = self.command(*args, "--answer", "Read /tmp/undo.txt", "--then", "We read /tmp/then.txt.")
            self.assertEqual(code, 1)
            for finding in ("omit-file-path: /tmp/undo.txt", "omit-file-path: /tmp/then.txt", "Name the report."):
                self.assertIn(finding, errors)
            self.assertEqual(self.command(*args, "--answer", "Undo", "--then", "The team updates the report."),
                             (0, f"{item.id} A1\n", ""))
            reader.assert_called_once()

    def test_one_refusal_of_a_choice_also_names_the_needs_me_sentence(self) -> None:
        """List 2237: the sentence rule comes with the first refusal, so the draft gets no second one."""
        item = self.add()
        self.assertEqual(self.command("update", "--id", item.id, "--state", "Working", "--mark", "Needs me",
                                      "--needs-me-sentence", "Which color?", "--source", "morty"), (0, "", ""))
        marked = list_records.load(MORTY.id, item.id)
        args = ("ask", item.id, "--kind", "choice", "--target", RUNNER.id, "--why", "The report has two views.",
                "--answer", "Keep", "--then", "The team updates the report.")
        rule = "Needs me says “Which color?”. Use the same words in --what"
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              patch.object(review, "review_question", return_value=review.QuestionReviewFailed("", ())) as reader):
            code, _, errors = self.command(*args, "--what", "Which view?", "--answer", "Read /tmp/undo.txt")
            self.assertEqual(code, 1)
            self.assertIn("omit-file-path: /tmp/undo.txt", errors)
            self.assertEqual(errors.count(rule), 1)
            self.assertEqual(list_records.load(MORTY.id, item.id), marked)
            self.assertEqual(self.command(*args, "--what", "Which color?", "--answer", "Undo"), (0, f"{item.id} A1\n", ""))
            reader.assert_called_once()
        # A later sentence does not refuse a repeat of the open choice.
        self.assertEqual(self.command("update", "--id", item.id, "--needs-me-sentence", "Which size?",
                                      "--source", "morty"), (0, "", ""))
        self.assertEqual(self.command(*args, "--what", "Which color?", "--answer", "Undo"),
                         (0, f"{item.id} A1, already open\n", ""))

    def test_an_accepted_ask_text_is_accepted_again(self) -> None:
        """List 2237: the model gives no finding on a text of an earlier ask, and it reviews the new words one time."""
        item = self.add()
        args = ("ask", item.id, "--kind", "go", "--target", OWNER.id, "--team", RUNNER.id, "--stops", "The merge waits.")
        why = "The fix is ready."

        def answer(_key: review.QuestionKey, words: str, **_options: object) -> review.QuestionOutcome:
            # The verdict on the same words changes from one review to the next.
            quotes = [quote for quote in (why, "Merge the page.") if quote in words]
            return review.QuestionReviewFailed(words, (), tuple(
                review.RuleFailure("console-standard-5", quote) for quote in quotes))

        with patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}):
            self.assertEqual(self.command(*args, "--what", "Merge the fix.", "--why", why), (0, f"{item.id} A1\n", ""))
            with patch.object(staff, "runtime_id", return_value=MORTY.current_session):
                self.assertEqual(self.command("withdraw-ask", item.id, "--ask", "A1", "--reason", "The fix changed."),
                                 (0, f"withdrew {item.id} A1\n", ""))
            with patch.object(review, "review_question", side_effect=answer) as reader:
                self.assertEqual(self.command(*args, "--what", "Merge the fix.", "--why", why), (0, f"{item.id} A2\n", ""))
                reader.assert_not_called()
                code, _, errors = self.command(*args, "--what", "Merge the page.", "--why", why)
                self.assertEqual(code, 1)
                self.assertIn("console-standard-5: Merge the page.", errors)
                self.assertNotIn(why, errors)
                self.assertEqual(self.command(*args, "--what", "Merge the page.", "--why", why)[0], 0)
                reader.assert_called_once()

    def test_go_request_cli_stores_team_stops_and_command(self) -> None:
        item = self.add()
        command = "x" * 200
        result = self.command("ask", item.id, "--kind", "go", "--target", OWNER.id, "--what", "Merge.",
                              "--why", "It needs nate.", "--team", RUNNER.id, "--stops", "The merge waits.",
                              "--command", command)
        self.assertEqual(result, (0, f"{item.id} A1\n", ""))
        ask, = list_records.load(MORTY.id, item.id).asks
        self.assertEqual((ask.state, ask.team, ask.stops, ask.command), ("open", RUNNER.id, "The merge waits.", command))

    def test_go_commands_use_the_configured_list_keeper(self) -> None:
        _ = self.list_config.with_name("console.conf").write_text(f"page.list.owner={BOB.id}\n")
        item = the_list.add(BOB.id, "Check the merge", owner=RUNNER.id, source="nate", changes={})
        args = ("ask", str(item.number), "--kind", "go", "--target", OWNER.id, "--what", "Merge.",
                "--why", "It needs nate.", "--team", RUNNER.id, "--stops", "The merge waits.")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session}):
            self.assertEqual(self.command(*args), (0, f"{item.id} A1\n", ""))
            self.assertEqual(self.command("go-close-in-tab", item.id, "A1"), (0, f"{item.id} A1 closed_in_tab\n", ""))
            self.assertEqual(self.command(*args), (0, f"{item.id} A2\n", ""))
        go_id = "1" * 32
        _ = the_list.give_go(BOB.id, item.id, "A2", go_id, source="nate")
        with (patch.object(the_list, "now", return_value=START + timedelta(seconds=10)),
              patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session})):
            _ = the_list.start_go(BOB.id, item.id, "A2", go_id, caller=OWNER.id)
            self.assertEqual(self.command("go-result", item.id, "A2", "--state", "done", "--result", "Merged."),
                             (0, f"{item.id} A2 done\n", ""))
        self.assertEqual([ask.state for ask in list_records.load(BOB.id, item.id).asks],
                         [list_records.GoState.CLOSED_IN_TAB, list_records.GoState.DONE])

    def test_go_request_cli_refuses_long_command_without_writing(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        before = path.read_bytes()
        result = self.command("ask", item.id, "--kind", "go", "--target", OWNER.id, "--what", "Merge.",
                              "--why", "It needs nate.", "--team", RUNNER.id, "--stops", "The merge waits.",
                              "--command", "x" * 201)
        self.assertEqual(result, (1, "", "the_list: Go command must have at most 200 characters\n"))
        self.assertEqual(path.read_bytes(), before)

    def open_go_request(self, item: list_records.ListItem) -> list_records.Ask:
        return the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                                why="It needs nate.", config=False, requester=MORTY.id, source="morty",
                                details=list_records.GoRequestDetails(RUNNER.id, "The merge waits."))

    def test_go_request_cli_limits_fields_and_keeps_approval_compatible(self) -> None:
        item = self.add()
        args = ("ask", item.id, "--target", OWNER.id, "--what", "Merge.", "--why", "It needs nate.", "--kind")
        for kind, fields, reason in (
            ("approval", ("--answer", "Keep"), "only a choice can use --answer or --then"),
            ("go", ("--then", "We continue."), "only a choice can use --answer or --then"),
            ("choice", ("--answer", "Keep"), "a choice needs 2 to 4 different answers"),
            ("choice", ("--answer", "Keep", "--answer", "Keep"), "a choice needs 2 to 4 different answers"),
            ("choice", ("--answer", "Keep", "--answer", "Undo"), "--then must have one nonempty line"),
            ("choice", ("--answer", "A", "--answer", "B", "--answer", "C", "--answer", "D", "--answer", "E"),
             "a choice needs 2 to 4 different answers"),
            ("approval", ("--team", RUNNER.id), "an approval cannot use --team, --stops or --command"),
            ("go", ("--team", RUNNER.id), "use --team and --stops together for a Go request"),
            ("go", ("--team", "unknown", "--stops", "The merge waits."), "--team must name a staff id"),
            ("go", ("--team", RUNNER.id, "--stops", "one\ntwo"), "Go stops must have one nonempty line"),
            ("go", ("--team", RUNNER.id, "--stops", "Wait.", "--command", "one\ntwo"),
             "Go command must have one nonempty line"),
        ):
            with self.subTest(kind=kind, fields=fields):
                self.assertEqual(self.command(*args, kind, *fields), (1, "", f"the_list: {reason}\n"))
        self.assertEqual(list_records.load(MORTY.id, item.id).asks, ())
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session}):
            self.assertEqual(self.command(*args, "go", "--team", RUNNER.id, "--stops", "The merge waits."),
                             (0, f"{item.id} A1\n", ""))

    def test_choice_state_in_table_and_owner_withdrawal(self) -> None:
        item = self.add()
        choice = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=RUNNER.id,
            what="Which view?", why="The report has two views.", config=False, requester=MORTY.id, source=MORTY.name,
            details=list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the report."))
        repeat = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=RUNNER.id,
            what="Which view?", why="The report has two views.", config=False, requester=MORTY.id, source=MORTY.name,
            details=list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the report."))
        self.assertIsInstance(choice, list_records.AskOpened)
        self.assertIsInstance(repeat, the_list.ChoiceAlreadyOpen)
        self.assertEqual(choice.ask, repeat.ask)
        with self.subTest("state"):
            self.assertIn("Which view? (Keep / Undo)", the_list.table(MORTY.id).splitlines()[-1].split("|")[5])
        with self.subTest("current owner"):
            the_list.withdraw_ask(MORTY.id, item.id, choice.ask.ask_id, "The report changed.", caller=RUNNER)
            self.assertNotIn("Which view?", the_list.table(MORTY.id))

    def test_owner_names_answers_and_withdraws_the_choice(self) -> None:
        item = self.add()
        args = ("ask", item.id, "--kind", "choice", "--target", RUNNER.id, "--what", "Which view?",
                "--why", "The report has two views.", "--then", "The team updates the report.",
                "--answer", "Keep", "--answer", "Undo")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session}):
            self.assertEqual(self.command(*args), (0, f"{item.id} A1\n", ""))
            path = list_records.folder(MORTY.id) / f"{item.id}.md"
            original_bytes = path.read_bytes()
            for old, new, suffix in (("Which view?", "Which   view?", ""), ("Undo", "Cancel", ", Keep / Undo"),
                                     (RUNNER.id, OWNER.id, f" to {RUNNER.name}, Keep / Undo"),
                                     ("The team updates the report.", "We check it.", ", Keep / Undo")):
                with self.subTest(new=new):
                    repeat = tuple(new if word == old else word for word in args)
                    self.assertEqual(self.command(*repeat), (0, f"{item.id} A1, already open{suffix}\n", ""))
                    self.assertEqual(path.read_bytes(), original_bytes)
        ask, = list_records.load(MORTY.id, item.id).asks
        self.assertEqual(ask.details, list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the report."))
        with patch.object(staff, "runtime_id", return_value=RUNNER.current_session):
            self.assertEqual(self.command("withdraw-ask", item.id, "--ask", "A1", "--reason", "The report changed."),
                             (0, f"withdrew {item.id} A1\n", ""))
        self.assertTrue(list_records.load(MORTY.id, item.id).asks[0].withdrawn)
        lines = path.read_text().splitlines(keepends=True)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session}):
            self.assertEqual(self.command(*args), (0, f"{item.id} A2\n", ""))
        index = next(i for i, line in enumerate(lines) if line.startswith("asks: "))
        original, = cast(list[dict[str, object]], json.loads(cast(str, json.loads(lines[index][6:]))))
        for key, value in (("kind", "approval"), ("answer", "Keep"), ("answers", ["Only"]), ("then", "a\nb"),
                           ("answers", ["A", "B\nC"]), ("answers", None), ("then", None)):
            with self.subTest(key=key, value=value):
                invalid = original.copy()
                if value is None:
                    del invalid[key]
                else:
                    invalid[key] = value
                lines[index] = "asks: " + json.dumps(json.dumps([invalid])) + "\n"
                _ = path.write_text("".join(lines))
                with self.assertRaises(list_records.ListError):
                    _ = list_records.load(MORTY.id, item.id)

    def test_old_go_requests_load_with_their_open_or_closed_state(self) -> None:
        item = self.add()
        first = self.open_go_request(item)
        second = self.open_go_request(item)
        third = self.open_go_request(item)
        _ = the_list.give_go(MORTY.id, item.id, second.ask_id, "a" * 32, source="nate")
        the_list.withdraw_ask(MORTY.id, item.id, third.ask_id, "The step can wait.", caller=MORTY)
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        lines = path.read_text().splitlines(keepends=True)
        for index, line in enumerate(lines):
            if line.startswith("asks: "):
                serialized = cast(str, json.loads(line.removeprefix("asks: ")))
                values = cast(list[dict[str, object]], json.loads(serialized))
                for value in values:
                    for name in ("state", "team", "stops", "command"):
                        del value[name]
                lines[index] = "asks: " + json.dumps(json.dumps(values)) + "\n"
        before = "".join(lines)
        _ = path.write_text(before)
        with patch.object(go_notice, "changed", autospec=True) as notice:
            asks = list_records.load(MORTY.id, item.id).asks
        self.assertEqual([(ask.ask_id, ask.state, ask.go_id) for ask in asks],
                         [(first.ask_id, "open", ""), (second.ask_id, "given", "a" * 32),
                          (third.ask_id, "withdrawn", "")])
        self.assertEqual([(ask.team, ask.stops, ask.command) for ask in asks], [(list_records.NoGoDetails.LEGACY, "", "")] * 3)
        self.assertEqual(path.read_text(), before)
        notice.assert_not_called()

    def test_picture_answer_keeps_the_legacy_go_reference_and_closes_the_go_request(self) -> None:
        image = "000000000001"
        for approved, status in ((True, list_records.GoClosedInTab(START)), (False, list_records.GoClosedNo(START))):
            with self.subTest(approved=approved):
                item = self.add()
                for details in (list_records.NoGoDetails.LEGACY, list_records.GoRequestDetails(RUNNER.id, "The merge waits.")):
                    _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                                         what=f"Check picture {image}.", why="The layout changed.", config=False,
                                         requester=MORTY.id, source="morty", details=details)
                key = "review:picture"
                _ = the_list.save_image_answer(MORTY.id, item.id, key, "Picture answer.", image_id=image,
                                                approved=approved)
                legacy, request = list_records.load(MORTY.id, item.id).asks
                self.assertEqual(legacy.status, list_records.AskGiven(START, key))
                self.assertEqual(request.status, status)

    def test_go_check_starts_one_go_and_respects_undo(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME})})
        ask = self.open_go_request(item)
        ledger = self.root / "reviews"

        def grant() -> str:
            entry = go_ledger.record(ledger, ask=ask, item=f"{MORTY.id}/{item.id}", recipients=(OWNER.id,),
                                     client="192.0.2.2", page="page", moment=START)
            _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, entry["go_id"], source="nate")
            return entry["go_id"]

        old = grant()
        self.assertEqual(go_ledger.check(ledger, old, OWNER.id),
                         {"ok": False, "text": "the Go Undo period is still open; try again after 10 seconds"})
        self.assertFalse(go_ledger.read(ledger, old)["used"])
        next_step = the_list.go_next_step_request(old)
        self.assertIn(next_step, the_list.feedback_requests(list_records.load(MORTY.id, item.id)))
        self.assertEqual(the_list.undo_go(MORTY.id, item.id, ask.ask_id, old, source="nate"), ask)
        self.assertNotIn(next_step, the_list.feedback_requests(list_records.load(MORTY.id, item.id)))
        go_id = grant()
        self.assertFalse(go_ledger.check(ledger, old, OWNER.id)["ok"])
        self.assertFalse(go_ledger.check(ledger, go_id, OTHER.id)["ok"])
        with patch.object(the_list, "now", return_value=START + timedelta(seconds=10)):
            with self.assertRaisesRegex(list_records.ListError, "Undo period has ended"):
                _ = the_list.undo_go(MORTY.id, item.id, ask.ask_id, go_id, source="nate")
            self.assertEqual(go_ledger.check(ledger, go_id, OWNER.id), {"ok": True, "text": "Merge."})
        self.assertTrue(go_ledger.read(ledger, go_id)["used"])
        self.assertEqual(go_ledger.check(ledger, go_id, OWNER.id), {"ok": False, "text": "this Go was already used."})
        self.assertEqual(list_records.load(MORTY.id, item.id).asks[0].status, list_records.GoRunning(START, go_id))

    def started_go(self, details: list_records.GoRequestDetails | list_records.NoGoDetails, ledger: Path
                   ) -> tuple[list_records.ListItem, str]:
        """Give one Go and use its check."""
        with patch.object(the_list, "now", return_value=START):
            item = self.add()
            ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                                   why="It needs nate.", config=False, requester=MORTY.id, source="morty", details=details)
            go_id = go_ledger.record(ledger, ask=ask, item=f"{MORTY.id}/{item.id}", recipients=(OWNER.id,),
                                     client="192.0.2.2", page="page", moment=START)["go_id"]
            _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, go_id, source="nate")
        if details is list_records.NoGoDetails.LEGACY:  # An older record does not track the request.
            path = ledger / go_ledger.LEDGER_FOLDER / f"{go_id}.json"
            fields = cast(dict[str, object], json.loads(path.read_text()))
            self.assertIs(fields.pop("tracks_request"), True)
            _ = path.write_text(json.dumps(fields))
        self.assertTrue(go_ledger.check(ledger, go_id, OWNER.id)["ok"])
        self.assertTrue(go_ledger.read(ledger, go_id)["used"])
        self.assertIs(list_records.load(MORTY.id, item.id).asks[0].state,
                      list_records.GoState.GIVEN if details is list_records.NoGoDetails.LEGACY else list_records.GoState.RUNNING)
        return the_list.mark_read(MORTY.id, item.id, source="morty"), go_id

    def test_a_go_that_did_not_start_returns_for_one_more_check(self) -> None:
        ledger = self.root / "reviews"
        _ = self.enterContext(patch.object(the_list, "now", return_value=START + timedelta(seconds=10)))
        for details in (list_records.GoRequestDetails(RUNNER.id, "The merge waits."), list_records.NoGoDetails.LEGACY):
            with self.subTest(details=details):
                item, go_id = self.started_go(details, ledger)
                give_back = partial(go_ledger.give_back, ledger, MORTY.id, item.id, "A1")
                for person in (RUNNER, OTHER):  # RUNNER is the team, not the target.
                    self.assertEqual(give_back(reason="The session stopped.", caller=person),
                                     {"ok": False, "text": f"only {OWNER.name}, the target of this Go, can return it"})
                self.assertFalse(give_back(reason="two\nlines", caller=OWNER)["ok"])
                self.assertTrue(go_ledger.read(ledger, go_id)["used"])
                self.assertEqual(list_records.load(MORTY.id, item.id), item)
                for _ in range(2):  # The second command repeats a return whose answer was lost.
                    self.assertEqual(give_back(reason="The session stopped.", caller=OWNER), {"ok": True, "text": "given"})
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual((saved.asks[0].status, saved.unread_since),
                                 (list_records.AskGiven(START, go_id), item.unread_since))
                self.assertEqual([change.what for change in saved.log[len(item.log):]],
                                 [list_records.GoReturned(saved.asks[0], "The session stopped.")])
                self.assertEqual(go_ledger.check(ledger, go_id, OWNER.id), {"ok": True, "text": "Merge."})
                self.assertEqual(go_ledger.check(ledger, go_id, OWNER.id), {"ok": False, "text": "this Go was already used."})

    def test_a_stop_during_a_go_return_keeps_the_go_and_permits_no_second_use(self) -> None:
        ledger = self.root / "reviews"
        _ = self.enterContext(patch.object(the_list, "now", return_value=START + timedelta(seconds=10)))
        item, go_id = self.started_go(list_records.GoRequestDetails(RUNNER.id, "The merge waits."), ledger)
        give_back = partial(go_ledger.give_back, ledger, MORTY.id, item.id, "A1", reason="The session stopped.", caller=OWNER)
        with patch.object(the_list, "return_go", side_effect=OSError("stopped")), self.assertRaisesRegex(OSError, "stopped"):
            _ = give_back()
        self.assertFalse(go_ledger.read(ledger, go_id)["used"])
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        self.assertEqual(go_ledger.check(ledger, go_id, OWNER.id), {"ok": False, "text": "this Go was already used."})
        self.assertEqual(give_back(), {"ok": True, "text": "given"})
        self.assertTrue(go_ledger.check(ledger, go_id, OWNER.id)["ok"])

    def test_only_a_running_go_returns(self) -> None:
        ledger = self.root / "reviews"
        _ = self.enterContext(patch.object(the_list, "now", return_value=START + timedelta(seconds=10)))
        for state in the_list.GoResultState:
            item, go_id = self.started_go(list_records.GoRequestDetails(RUNNER.id, "The merge waits."), ledger)
            _ = the_list.save_go_result(MORTY.id, item.id, "A1", state=state, result="Saved.", caller=OWNER)
            self.assertEqual(go_ledger.give_back(ledger, MORTY.id, item.id, "A1", reason="Again.", caller=OWNER),
                             {"ok": False, "text": f"A1 is {state}; only a running Go can wait for its start again"})
            self.assertTrue(go_ledger.read(ledger, go_id)["used"])
        for close in (partial(the_list.close_go_no, source="nate"), partial(the_list.close_go_in_tab, caller=OWNER),
                      partial(the_list.withdraw_ask, reason="The step can wait.", caller=MORTY), None):
            item = self.add()
            ask = self.open_go_request(item)
            if close is not None:
                _ = close(MORTY.id, item.id, ask.ask_id)
            before = list_records.load(MORTY.id, item.id)
            self.assertFalse(go_ledger.give_back(ledger, MORTY.id, item.id, ask.ask_id, reason="Again.", caller=OWNER)["ok"])
            self.assertEqual(list_records.load(MORTY.id, item.id), before)

    def test_a_return_of_an_approval_or_a_choice_names_the_kind_of_the_ask(self) -> None:
        ledger = self.root / "reviews"
        for details in (list_records.NoGoDetails.APPROVAL, list_records.ChoiceDetails(("Keep", "Undo"), "We continue.")):
            item = self.add()
            choice = isinstance(details, list_records.ChoiceDetails)
            ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE if choice else list_records.AskKind.APPROVAL,
                                   target=OWNER.id, what="Which view?", why="It has two.", config=False,
                                   requester=MORTY.id, source="morty", details=details)
            self.assertIsInstance(ask, list_records.AskOpened if choice else list_records.Ask)
            _ = the_list.give_go(MORTY.id, item.id, "A1", "d" * 32, source="nate", answer="Keep" if choice else "")
            before = list_records.load(MORTY.id, item.id)
            kind = "choice" if choice else "approval"
            self.assertEqual(go_ledger.give_back(ledger, MORTY.id, item.id, "A1", reason="Again.", caller=OWNER),
                             {"ok": False, "text": f"A1 is an ask of the kind {kind}; only a Go can wait for its start again"})
            self.assertEqual(list_records.load(MORTY.id, item.id), before)

    def test_a_returned_go_does_not_keep_the_item_unread_after_a_later_go(self) -> None:
        ledger = self.root / "reviews"
        _ = self.enterContext(patch.object(the_list, "now", return_value=START + timedelta(seconds=10)))
        item, _ = self.started_go(list_records.GoRequestDetails(RUNNER.id, "The merge waits."), ledger)
        self.assertTrue(go_ledger.give_back(ledger, MORTY.id, item.id, "A1", reason="The session stopped.", caller=OWNER)["ok"])
        ask = self.open_go_request(item)
        self.assertIsInstance(list_records.load(MORTY.id, item.id).unread_since, datetime)
        given = the_list.give_go(MORTY.id, item.id, ask.ask_id, "e" * 32, source="nate").item
        self.assertNotIsInstance(given.unread_since, datetime)

    def test_go_result_cli_saves_done_and_refused_once(self) -> None:
        for outcome in (list_records.GoDone, list_records.GoRefused):
            with self.subTest(state=outcome.state):
                item = self.add()
                ask = self.open_go_request(item)
                go_id = "b" * 32
                _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, go_id, source="nate")
                moment = START + timedelta(seconds=10)
                with patch.object(the_list, "now", return_value=moment):
                    _ = the_list.start_go(MORTY.id, item.id, ask.ask_id, go_id, caller=OWNER.id)
                    args = ("go-result", item.id, ask.ask_id, "--state", outcome.state, "--result")
                    with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": OTHER.current_session}):
                        self.assertEqual(self.command(*args, "Saved."),
                            (1, "", "the_list: only the Go team or target can change this request\n"))
                    with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session}),
                          patch.object(go_notice, "changed", autospec=True) as notice):
                        self.assertEqual(self.command(*args, "two\nlines"),
                                         (1, "", "the_list: Go result must have one nonempty line\n"))
                        self.assertEqual(self.command(*args, "Saved."), (0, f"{item.id} {ask.ask_id} {outcome.state}\n", ""))
                        self.assertEqual(self.command(*args, "Changed.")[0], 1)
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(saved.asks[0].status, outcome(START, go_id, "Saved.", moment))
                self.assertEqual(saved.log[-1].what, list_records.GoStateChanged(saved.asks[0]))
                notice.assert_called_once_with(f"{item.id}/{ask.ask_id}", saved.asks[0])

    def test_go_state_transitions_refuse_every_other_state(self) -> None:
        state = list_records.GoState
        for final in state:
            item = self.add()
            ask = self.open_go_request(item)
            keys = (MORTY.id, item.id, ask.ask_id)
            go_id = "c" * 32
            if final in (state.GIVEN, state.RUNNING, state.DONE, state.REFUSED):
                _ = the_list.give_go(*keys, go_id, source="nate")
            if final in (state.RUNNING, state.DONE, state.REFUSED):
                with patch.object(the_list, "now", return_value=START + timedelta(seconds=10)):
                    _ = the_list.start_go(*keys, go_id, caller=OWNER.id)
            if final in (state.DONE, state.REFUSED):
                _ = the_list.save_go_result(*keys, state=the_list.GoResultState(final), result="Saved.", caller=OWNER)
            elif final is state.CLOSED_IN_TAB:
                with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session}):
                    self.assertEqual(self.command("go-close-in-tab", item.id, ask.ask_id),
                                     (0, f"{item.id} {ask.ask_id} closed_in_tab\n", ""))
            elif final is state.CLOSED_NO:
                _ = the_list.close_go_no(*keys, source="nate")
            elif final is state.WITHDRAWN:
                the_list.withdraw_ask(*keys, "The step can wait.", caller=MORTY)
            saved = list_records.load(MORTY.id, item.id)
            self.assertIs(saved.asks[0].state, final)

            def press_no() -> list_records.Ask:
                return the_list.close_go_no(*keys, source="nate")

            actions: tuple[tuple[list_records.GoState, Callable[[], object]], ...] = (
                (state.OPEN, lambda: the_list.give_go(*keys, go_id, source="nate")),
                (state.GIVEN, lambda: the_list.undo_go(*keys, go_id, source="nate")),
                (state.GIVEN, lambda: the_list.start_go(*keys, go_id, caller=OWNER.id)),
                (state.RUNNING, lambda: the_list.save_go_result(*keys, state=the_list.GoResultState.DONE,
                                                               result="Saved.", caller=OWNER)),
                (state.OPEN, lambda: the_list.close_go_in_tab(*keys, caller=OWNER)),
                (state.OPEN, press_no),
                (state.OPEN, lambda: the_list.withdraw_ask(*keys, "The step can wait.", caller=MORTY)),
            )
            for required, action in actions:
                if required is not final:
                    with self.subTest(state=final, required=required), self.assertRaises(list_records.ListError) as error:
                        _ = action()
                    if final is state.WITHDRAWN and action is press_no:
                        self.assertEqual(str(error.exception), "This request is withdrawn. Your press needs an open request.")
            self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def test_go_notice_observes_each_saved_state_once_with_the_item_and_ask_key(self) -> None:
        seen: list[tuple[str, list_records.GoState]] = []

        def observe(key: str, ask: list_records.Ask) -> None:
            item_id, ask_id = key.split("/")
            self.assertEqual(ask_id, ask.ask_id)
            self.assertIn(ask, list_records.load(MORTY.id, item_id).asks)
            seen.append((key, ask.state))

        with patch.object(go_notice, "changed", autospec=True, side_effect=observe):
            item = self.add()
            ask = self.open_go_request(item)
            keys = (MORTY.id, item.id, ask.ask_id)
            go_id = "d" * 32
            _ = the_list.give_go(*keys, go_id, source="nate")
            _ = the_list.undo_go(*keys, go_id, source="nate")
            _ = the_list.give_go(*keys, go_id, source="nate")
            with patch.object(the_list, "now", return_value=START + timedelta(seconds=10)):
                _ = the_list.start_go(*keys, go_id, caller=OWNER.id)
            _ = the_list.save_go_result(*keys, state=the_list.GoResultState.REFUSED, result="Refused again.", caller=OWNER)
            with self.assertRaises(list_records.ListError):
                _ = the_list.undo_go(*keys, go_id, source="nate")
            other = self.add()
            for state in (list_records.GoState.CLOSED_IN_TAB, list_records.GoState.CLOSED_NO, list_records.GoState.WITHDRAWN):
                request = self.open_go_request(other)
                close = (MORTY.id, other.id, request.ask_id)
                if state is list_records.GoState.CLOSED_IN_TAB:
                    _ = the_list.close_go_in_tab(*close, caller=OWNER)
                elif state is list_records.GoState.CLOSED_NO:
                    _ = the_list.close_go_no(*close, source="nate")
                else:
                    the_list.withdraw_ask(*close, "The step can wait.", caller=MORTY)
            approval = the_list.add_ask(MORTY.id, other.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                what="Publish.", why="It needs nate.", config=False, requester=MORTY.id, source="morty")
            _ = the_list.give_go(MORTY.id, other.id, approval.ask_id, "e" * 32, source="nate")
        self.assertEqual(seen, [*((f"{item.id}/A1", state) for state in ("open", "given", "open", "given", "running", "refused")),
            (f"{other.id}/A1", "open"), (f"{other.id}/A1", "closed_in_tab"), (f"{other.id}/A2", "open"),
            (f"{other.id}/A2", "closed_no"), (f"{other.id}/A3", "open"), (f"{other.id}/A3", "withdrawn")])

    def test_ask_cli_accepts_only_the_item_producer_or_morty(self) -> None:
        item = self.add()
        args = ("ask", item.id, "--kind", "approval", "--target", OWNER.id, "--what", "Publish the key.",
                "--why", "A config change needs nate.")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": BOB.current_session}):
            refused = self.command(*args)
        self.assertEqual(refused, (1, "", "the_list: only the item's producer or the List producer can open an ask\n"))
        self.assertEqual(list_records.load(MORTY.id, item.id).asks, ())
        _ = the_list.move_open_producer(MORTY.id, item.id, MORTY.id, BOB.id, source="morty")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": BOB.current_session}):
            self.assertEqual(self.command(*args), (0, f"{item.id} A1\n", ""))
        self.assertEqual(self.command(*args), (0, f"{item.id} A2\n", ""))
        self.assertEqual([ask.ask_id for ask in list_records.load(MORTY.id, item.id).asks], ["A1", "A2"])

    def test_withdraw_ask_requires_the_producer_or_morty(self) -> None:
        item = self.add(changes={"producer": BOB.id})
        args = ("withdraw-ask", item.id, "--reason", "The merge is complete.", "--ask")
        for number, session in enumerate((BOB.current_session, MORTY.current_session), 1):
            ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                                   why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
            self.assertEqual(ask.ask_id, f"A{number}")
            with patch.object(staff, "runtime_id", return_value=OWNER.current_session):
                code, output, error = self.command(*args, ask.ask_id)
                self.assertEqual((code, output), (1, ""))
                self.assertEqual(len(error.splitlines()), 1)
            with patch.object(staff, "runtime_id", return_value=""):
                self.assertEqual(self.command(*args, ask.ask_id),
                                 (1, "", "the_list: the current session has no staff row\n"))
            self.assertEqual(the_list.open_asks(list_records.load(MORTY.id, item.id)), (ask,))
            with patch.object(staff, "runtime_id", return_value=session):
                self.assertEqual(self.command(*args, ask.ask_id), (0, f"withdrew {item.id} {ask.ask_id}\n", ""))
            self.assertEqual(the_list.open_asks(list_records.load(MORTY.id, item.id)), ())

    def test_withdraw_ask_appends_one_log_entry(self) -> None:
        item = self.add(changes={"producer": BOB.id})
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id, what="Publish.",
                               why="The release needs approval.", config=False, requester=BOB.id, source=BOB.name)
        before = list_records.load(MORTY.id, item.id)
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        earlier_log = path.read_bytes().split(b"## Log\n\n", 1)[1].splitlines()
        reason = "The release is complete."
        with patch.object(staff, "runtime_id", return_value=BOB.current_session):
            self.assertEqual(self.command("withdraw-ask", item.id, "--ask", ask.ask_id, "--reason", reason),
                             (0, f"withdrew {item.id} {ask.ask_id}\n", ""))
        saved = list_records.load(MORTY.id, item.id)
        closed = replace(ask, status=list_records.AskWithdrawnState(START))
        self.assertEqual(saved.asks, (closed,))
        self.assertEqual(saved.log, (*before.log, list_records.ItemChange(START, list_records.AskWithdrawn(closed, reason), BOB.name)))
        self.assertEqual(path.read_bytes().split(b"## Log\n\n", 1)[1].splitlines()[:-1], earlier_log)

    def test_withdraw_ask_on_a_closed_item_keeps_it_closed_and_removes_its_go(self) -> None:
        item = self.add()
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                               why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
        closed = the_list.close(MORTY.id, item.id, "The merge is complete.", source="morty")
        self.assertEqual(the_list.open_asks(closed), (ask,))
        with self.assertRaises(the_list.ActionChanged):
            _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, uuid4().hex, source=list_records.PAGE_SOURCE)
        with self.assertRaises(the_list.ActionChanged):
            _ = the_list.close_go_no(MORTY.id, item.id, ask.ask_id, source=list_records.PAGE_SOURCE)
        self.assertEqual(list_records.load(MORTY.id, item.id), closed)
        with patch.object(staff, "runtime_id", return_value=MORTY.current_session):
            self.assertEqual(self.command("withdraw-ask", item.id, "--ask", ask.ask_id, "--reason", "The merge is complete."),
                             (0, f"withdrew {item.id} {ask.ask_id}\n", ""))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.state, saved.closed, saved.closing_words),
                         (list_records.ItemState.CLOSED, closed.closed, closed.closing_words))
        self.assertEqual(the_list.open_asks(saved), ())
        reopened = the_list.reopen(MORTY.id, item.id, source="morty")
        self.assertEqual(the_list.answerable_asks(reopened, staff.snapshot()), ())

    def test_withdraw_ask_refuses_closed_unknown_and_empty_reason(self) -> None:
        item = self.add()
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                               why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
        closed = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                                  why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
        _ = the_list.give_go(MORTY.id, item.id, closed.ask_id, "0" * 32, source="nate")
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        before = path.read_bytes()
        with patch.object(staff, "runtime_id", return_value=MORTY.current_session):
            for ask_id, reason, expected in (
                (closed.ask_id, "The merge is complete.", f"{item.id} has no open ask {closed.ask_id}"),
                ("A3", "The merge is complete.", f"{item.id} has no open ask A3"),
                (ask.ask_id, "  ", "--reason must have one nonempty line"),
            ):
                with self.subTest(ask_id=ask_id):
                    self.assertEqual(self.command("withdraw-ask", item.id, "--ask", ask_id, "--reason", reason),
                                     (1, "", f"the_list: {expected}\n"))
                    self.assertEqual(path.read_bytes(), before)

    def test_answer_names_its_new_item_and_the_new_item_links_back(self) -> None:
        source = self.add("Why is the chart low?")
        made = self.add("Chart: show the memory of the row")
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, source.id, list_records.PageRequest("ask", "question", "Why?"), status)
        commands = (the_list.question_answer_command(MORTY.id, source.id, "Q1"),)
        self.assertEqual(self.command("answer", source.id, "--question", "Q1", "--text", "It is a new List item."),
                         (1, "", f"the_list: {new_item_answer.REFUSAL}\n"
                          + new_item_answer.refused_answer("It is a new List item.", commands) + "\n"))
        self.assertEqual(self.command("answer", source.id, "--question", "Q1", "--text", "Done.", "--new-item", "L999"),
                         (1, "", f"the_list: No List item L999.\n{new_item_answer.refused_answer('Done.', commands)}\n"))
        self.assertEqual(new_item_answer.answer_text("Open the New item window.", ""), "Open the New item window.")
        self.assertEqual(self.command("answer", source.id, "--question", "Q1", "--text", "It is a new item.",
                                      "--new-item", made.id), (0, f"answered {source.id}\n", ""))
        answer = list_records.load(MORTY.id, source.id).questions[0].answer
        assert answer is not None
        self.assertEqual(answer.text, f"It is a new item.\n\nNew item: {made.id}")
        _, sources = the_list.folder_links(MORTY.id)
        self.assertEqual((sources[made.number].number, sources[made.number].question), (source.number, "Why?"))
        links = list_page.ListLinks.loaded(MORTY.id)
        shown = list_page.answer_html(answer.text, list_page.AnswerLinks(MORTY.id, links, source.number))
        self.assertIn(f'New item: <a data-list-linked-card aria-haspopup="dialog" href=', shown)
        self.assertIn(f'>#{made.number} Chart: show the memory of the row</a>', shown)
        self.assertNotIn("New item: L", shown)
        back = list_page.from_question_html(list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, made.id)), links,
                                            START, staff_names.StaffNames(staff.snapshot()))
        self.assertIn("<h3>From question</h3>", back)
        self.assertIn(f">#{source.number} Why?</a> · answered by ", back)

    def test_go_keeps_other_unread_changes_unread(self) -> None:
        def go(item: list_records.ListItem) -> list_records.ListItem:
            ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                                   why="It needs nate.", config=False, requester=MORTY.id, source="morty")
            return the_list.give_go(MORTY.id, item.id, ask.ask_id, "0" * 32, source="nate").item

        def chip(item: list_records.ListItem) -> list_page.ListChip:
            return list_page.list_chip(item.state, parked=False, unread_answer=bool(list_records.unread_answer_ids(item)),
                                       open_ask=bool(the_list.answerable_asks(item, staff.snapshot())), marks=item.marks)
        read = go(the_list.mark_read(MORTY.id, self.add().id, source="morty"))
        self.assertNotIsInstance(read.unread_since, datetime)
        told = the_list.mark_read(MORTY.id, self.add().id, source="morty")
        _ = the_list.save_feedback(MORTY.id, told.id, list_records.PageFeedback("tell-1", "My own words."))
        told = go(list_records.load(MORTY.id, told.id))
        self.assertTrue(any(isinstance(change.what, list_records.PageFeedback) for change in told.log))
        self.assertNotIsInstance(told.unread_since, datetime)
        self.assertEqual(chip(told), list_page.ListChip.NEW)
        answered = the_list.mark_read(MORTY.id, self.add().id, source="morty")
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, answered.id, list_records.PageRequest("ask", "question", "Ready?"), status)
        self.assertEqual(self.command("answer", answered.id, "--question", "Q1", "--text", "Ready."),
                         (0, f"answered {answered.id}\n", ""))
        answered = go(list_records.load(MORTY.id, answered.id))
        self.assertEqual(the_list.open_asks(answered), ())
        self.assertIsInstance(answered.unread_since, datetime)
        self.assertEqual(list_records.unread_answer_ids(answered), frozenset({"Q1"}))
        self.assertEqual(chip(answered), list_page.ListChip.ANSWERED)
        updated = the_list.mark_read(MORTY.id, self.add().id, source="morty")
        _ = the_list.update(MORTY.id, updated.id, {"latest_status": "The gate passed."}, source="morty")
        updated = go(list_records.load(MORTY.id, updated.id))
        self.assertIsInstance(updated.unread_since, datetime)
        self.assertEqual(chip(updated), list_page.ListChip.NEW)

        with self.subTest(update="cleanup before the last Go"):
            live = self.register_list_picture("Keep this picture")
            item = self.add("Read /console/images.html#image=abcdef123456",
                            changes={"evidence": f"See {images.PAGE_PATH}#image={live['id']}"})
            _ = the_list.mark_read(MORTY.id, item.id, source="morty")
            ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                                   why="It needs nate.", config=False, requester=MORTY.id, source="morty")
            with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root / "reviews")}), redirect_stdout(io.StringIO()):
                self.assertEqual(images.main(["clean-links", "--write"]), 0)
            given = the_list.give_go(MORTY.id, item.id, ask.ask_id, "0" * 32, source="nate").item
            self.assertIs(the_list.unread_update(given), list_records.NoUnreadUpdate.ABSENT)

    def read_with_go_asks(self, state: list_records.ItemState, *targets: staff.StaffId,
                          marks: frozenset[list_records.ItemMark] = list_records.NO_ITEM_MARKS) -> tuple[list_records.ListItem, tuple[list_records.Ask, ...]]:
        """Add a read item in this state with one open Go ask for each target."""
        item = the_list.mark_read(MORTY.id, self.add(changes={"state": state, "marks": marks, "producer": BOB.id}).id, source="morty")
        asks = tuple(the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=target, what="Merge.",
                                      why="It needs nate.", config=False, requester=MORTY.id, source="morty")
                     for target in targets)
        return list_records.load(MORTY.id, item.id), asks

    def test_go_clears_a_separate_sentence_and_asks_for_the_next_step(self) -> None:
        item, (ask,) = self.read_with_go_asks(ItemState.WORKING, OWNER.id)
        _ = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                            "needs_me_sentence": "Which date?"}, source=BOB.name)
        given = the_list.give_go(MORTY.id, item.id, ask.ask_id, "a" * 32, source="nate").item
        self.assertNotIn(list_records.ItemMark.NEEDS_ME, given.marks)
        self.assertEqual(given.needs_me_sentence, "")
        notice, = the_list.feedback_requests(given).values()
        self.assertEqual((notice.recipient, notice.request), (BOB.id, the_list.go_next_step_request("a" * 32)))

    def test_go_keeps_the_reply_after_a_partial_mark_read(self) -> None:
        item, (ask,) = self.read_with_go_asks(list_records.ItemState.WORKING, OWNER.id,
                                            marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("ask-first", "question", "Ready?"), status)
        self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "Yes.")[0], 0)
        shown = list_records.load(MORTY.id, item.id)
        change_read = list_page.unread_item_replies(shown, list_page.ItemChangesSection()).read_data()
        request, token = list_page.signed_item_request(list_page.ListRecord(MORTY.id, shown),
                                                      list_page.form_secret(self.root), change_read=change_read)
        body = urlencode({"keeper": MORTY.id, "id": item.id, "request": request, "token": token,
                          "action": "read", "words": "", "until": "", "change_read": change_read})
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("ask-next", "question", "Checked?"), status)
        with patch.object(the_list, "now", return_value=START + timedelta(minutes=1)):
            self.assertEqual(self.command("answer", item.id, "--question", "Q2", "--text", "Checked.")[0], 0)
        _ = list_page.save_action(self.root, body, status)
        self.assertEqual(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)), {"Q2"})

        given = the_list.give_go(MORTY.id, item.id, ask.ask_id, "0" * 32, source="nate").item

        self.assertEqual(the_list.open_asks(given), ())
        self.assertEqual(list_records.unread_answer_ids(given), {"Q2"})

    def test_go_keeps_a_waiting_item_waiting_while_another_ask_stays_open(self) -> None:
        item, (first, second) = self.read_with_go_asks(list_records.ItemState.WORKING, OWNER.id, OWNER.id, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        given = the_list.give_go(MORTY.id, item.id, first.ask_id, "0" * 32, source="nate").item
        self.assertEqual((given.state, given.marks), (item.state, {list_records.ItemMark.NEEDS_ME}))
        self.assertEqual(the_list.answerable_asks(given, staff.snapshot()), (second,))
        self.assertIsInstance(given.unread_since, datetime)
        self.assertEqual(given.log[-1].what, list_records.GoGiven(given.asks[0]))
        self.assertEqual(the_list.feedback_requests(given), {})

    def test_go_keeps_the_state_of_an_item_in_another_state(self) -> None:
        for state, marks in ((list_records.ItemState.WORKING, list_records.NO_ITEM_MARKS),
                             (list_records.ItemState.WORKING, frozenset({list_records.ItemMark.BLOCKED})),
                             (list_records.ItemState.DELIVERED, list_records.NO_ITEM_MARKS)):
            with self.subTest(state=state.value, marks=marks):
                item, (ask,) = self.read_with_go_asks(state, OWNER.id, marks=marks)
                given = the_list.give_go(MORTY.id, item.id, ask.ask_id, "0" * 32, source="nate").item
                self.assertEqual((given.state, given.marks), (state, marks))
                self.assertNotIsInstance(given.unread_since, datetime)
                self.assertEqual(given.log[-1].what, list_records.GoGiven(given.asks[0]))
                self.assertEqual(the_list.feedback_requests(given), {})

    def test_a_go_after_a_go_that_cleared_needs_me_leaves_the_item_read(self) -> None:
        item, (first,) = self.read_with_go_asks(list_records.ItemState.WORKING, OWNER.id, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        working = the_list.give_go(MORTY.id, item.id, first.ask_id, "0" * 32, source="nate").item
        self.assertEqual((working.state, working.unread_since), (list_records.ItemState.WORKING, list_records.NoTimestamp.UNSET))
        marks, given, read, notice = (change.what for change in working.log[len(item.log):])
        self.assertEqual(marks, list_records.FieldChange("Updated", {"marks": list_records.NO_ITEM_MARKS}))
        self.assertIsInstance(given, list_records.GoGiven)
        self.assertEqual(read, list_records.MarkedRead())
        self.assertIsInstance(notice, list_records.PageFeedback)
        second = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Publish.",
                                  why="It needs nate.", config=False, requester=MORTY.id, source="morty")
        self.assertIsInstance(list_records.load(MORTY.id, item.id).unread_since, datetime)
        again = the_list.give_go(MORTY.id, item.id, second.ask_id, "1" * 32, source="nate").item
        self.assertEqual((again.state, again.unread_since), (list_records.ItemState.WORKING, list_records.NoTimestamp.UNSET))
        chip = list_page.list_chip(again.state, parked=False, unread_answer=bool(list_records.unread_answer_ids(again)),
                                   open_ask=bool(the_list.answerable_asks(again, staff.snapshot())))
        self.assertEqual(chip, list_page.ListChip.WORKING)

    def test_go_clears_the_unread_ask_after_tell_moves_the_item(self) -> None:
        item, _ = self.read_with_go_asks(list_records.ItemState.WORKING, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        old_update = the_list.unread_update(item)
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                               why="It needs nate.", config=False, requester=MORTY.id, source="morty")
        before_tell = list_records.load(MORTY.id, item.id)
        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback("tell-1", "My own words."))
        told = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE, update=old_update)
        self.assertEqual(told.state, list_records.ItemState.WORKING)
        self.assertIsInstance(told.unread_since, datetime)
        self.assertEqual(the_list.unread_update(told), the_list.unread_update(before_tell))
        self.assertEqual(the_list.open_asks(told), (ask,))

        given = the_list.give_go(MORTY.id, item.id, ask.ask_id, "0" * 32, source="nate").item
        self.assertEqual(the_list.open_asks(given), ())
        self.assertEqual(given.unread_since, list_records.NoTimestamp.UNSET)

    def test_an_open_ask_whose_target_has_no_staff_row_does_not_hold_a_waiting_item(self) -> None:
        gone = staff.StaffId("gone-session")
        item, _ = self.read_with_go_asks(list_records.ItemState.WORKING, gone, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        self.assertEqual((len(the_list.open_asks(item)), the_list.answerable_asks(item, staff.snapshot())), (1, ()))
        self.assertIsInstance(item.unread_since, datetime)
        read = self.page_read(item).item
        self.assertEqual(read.state, list_records.ItemState.WORKING)
        self.assertEqual(the_list.feedback_requests(read)["read"].recipient, BOB.id)
        item, (ask, _) = self.read_with_go_asks(list_records.ItemState.WORKING, OWNER.id, gone, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        given = the_list.give_go(MORTY.id, item.id, ask.ask_id, "0" * 32, source="nate").item
        self.assertEqual((given.state, given.unread_since), (list_records.ItemState.WORKING, list_records.NoTimestamp.UNSET))
        self.assertEqual(len(the_list.open_asks(given)), 1)
        notice = the_list.feedback_requests(given)[the_list.go_next_step_request("0" * 32)]
        self.assertEqual((notice.recipient, notice.state), (BOB.id, "pending"))
        self.assertIn(f"update --id {item.id} --source bob --next-step", notice.words)

    def test_old_records_without_asks_load_without_writes(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        self.assertNotIn("asks:", path.read_text())
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual(list_records.load(MORTY.id, item.id).asks, ())
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                             why="It needs nate.", config=False, requester=MORTY.id, source="morty")
        self.assertIn("asks:", path.read_text())
        self.assertEqual(len(list_records.load(MORTY.id, item.id).asks), 1)

    def test_review_commands_resolve_keys_and_refuse_ambiguous_shown_ids(self) -> None:
        _ = investigation.write_record(OWNER.id, "First review", "Read the result.", waiting_why='The owner must complete the investigation.')
        first = review_items.investigation_items(staff.snapshot())[0]
        second = replace(first, key="proposal/other/I1", type=review_items.ReviewType.PROPOSAL,
                         source=review_items.ProposalLedgerSource(self.root / "proposals.md"))
        ambiguous = (1, "", f"the_list: ambiguous review id: {first.id}; "
                     + f"{first.key} (investigation), {second.key} (proposal)\n")
        for option, identity, expected in (
                ("--review", first.id, ambiguous),
                ("--review", first.key, (1, "", "the_list: unknown review id: " + first.key + "\n")),
                ("--review-key", first.id, (1, "", "the_list: unknown review key: " + first.id + "\n")),
                ("--review-key", first.key, (0, "", ""))):
            with self.subTest(option=option, identity=identity):
                item = self.add()
                path = list_records.folder(MORTY.id) / f"{item.id}.md"
                before = path.read_bytes(), path.stat().st_mtime_ns
                with patch.object(review_items, "read", return_value=[first, second]):
                    self.assertEqual(self.command("link", item.id, option, identity, "--source", "morty"), expected)
                if expected[0]:
                    self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                else:
                    self.assertEqual(list_records.load(MORTY.id, item.id).reviews, (first.key,))
                    with patch.object(review_items, "read", return_value=[first, second]):
                        self.assertEqual(self.command("unlink", item.id, "--review", first.id, "--source", "morty"),
                                         ambiguous)
                    with patch.object(review_items, "read", return_value=[first]):
                        self.assertEqual(self.command("unlink", item.id, "--review", first.id, "--source", "morty"),
                                         (0, "", ""))
                    self.assertEqual(list_records.load(MORTY.id, item.id).reviews, ())

        third = replace(first, id="other/I2", key="investigation/other/I2")
        fourth = replace(first, id="other/I3", key="investigation/other/I3")
        item = self.add()
        with patch.object(review_items, "read", return_value=[first, second, third, fourth]) as read:
            self.assertEqual(self.command("link", item.id, "--review-key", second.key, "--review", third.id,
                "--review-key", first.key, "--review", fourth.id, "--review-key", second.key,
                "--source", "morty"), (0, "", ""))
        read.assert_called_once()
        linked_item = list_records.load(MORTY.id, item.id)
        self.assertEqual(linked_item.reviews, (second.key, third.key, first.key, fourth.key))
        self.assertEqual(linked_item.log[-1].what, list_records.ReviewLinksChanged("Linked reviews", linked_item.reviews))
        with patch.object(review_items, "read", return_value=[first, second, third, fourth]) as read:
            self.assertEqual(self.command("unlink", item.id, "--review", third.id, "--review-key", second.key,
                "--review", third.id, "--review-key", first.key, "--source", "morty"), (0, "", ""))
        read.assert_called_once()
        unlinked_item = list_records.load(MORTY.id, item.id)
        self.assertEqual(unlinked_item.reviews, (fourth.key,))
        self.assertEqual(unlinked_item.log[-1].what,
                         list_records.ReviewLinksChanged("Unlinked reviews", (third.key, second.key, first.key)))

    def test_review_options_keep_shown_ids_separate_from_exact_keys(self) -> None:
        _ = investigation.write_record(OWNER.id, "Review the result", "Read the result.", waiting_why='The owner must complete the investigation.')
        base = review_items.investigation_items(staff.snapshot())[0]
        first = replace(base, id="natedev/C1", key="natedev/C1")
        second = replace(base, id=first.id, key="hanadocs/C1", type=review_items.ReviewType.PROPOSAL,
                         source=review_items.ProposalLedgerSource(self.root / "proposals.md"))
        third = replace(base, id="natedev/C2", key="natedev/C2")
        ambiguous = (1, "", "the_list: ambiguous review id: natedev/C1; "
                     + "natedev/C1 (investigation), hanadocs/C1 (proposal)\n")
        cases = (
            ("link", "--review", first.id, (), ambiguous, ()),
            ("link", "--review", first.id, (first.key,), ambiguous, (first.key,)),
            ("link", "--review-key", first.key, (), (0, "", ""), (first.key,)),
            ("link", "--review-key", second.key, (), (0, "", ""), (second.key,)),
            ("unlink", "--review-key", second.key, (first.key, second.key), (0, "", ""), (first.key,)),
            ("unlink", "--review", first.id, (first.key, second.key), ambiguous, (first.key, second.key)),
            ("unlink", "--review", second.key, (second.key,),
             (1, "", f"the_list: unknown review id: {second.key}; use --review-key {second.key}\n"), (second.key,)),
            ("unlink", "--review", third.id, (first.key,),
             (1, "", f"the_list: review id is not linked to this item: {third.id}\n"), (first.key,)),
        )
        for command, option, value, linked, expected, keys in cases:
            with self.subTest(command=command, option=option, linked=linked):
                item = self.add()
                if linked:
                    item = the_list.link(MORTY.id, item.id, linked, source="morty")
                path = list_records.folder(MORTY.id) / f"{item.id}.md"
                before = path.read_bytes(), path.stat().st_mtime_ns
                reviews = [first, second, third]
                with (patch.object(review_items, "read", return_value=reviews),
                      patch.object(review_items, "records_by_key", return_value=[row for row in reviews if row.key == value])):
                    self.assertEqual(self.command(command, item.id, option, value, "--source", "morty"), expected)
                self.assertEqual(list_records.load(MORTY.id, item.id).reviews, keys)
                if expected[0]:
                    self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_page_events_only_mark_read_or_append_feedback(self) -> None:
        item = self.add(number=106)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": OWNER.current_session}):
            self.assertEqual(self.command("mark-read", "--id", item.id, "--source", "nate")[0], 1)
            read = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE)
        self.assertEqual(replace(read, unread_since=item.unread_since, log=item.log), item)
        self.assertEqual(read.log[-1].what, list_records.MarkedRead())
        words = 'Explain this simply.\nKeep "these" words.'
        self.assertEqual(the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback("request", words)),
                         list_records.PageFeedback("request", words))
        sent = list_records.load(MORTY.id, item.id)
        self.assertEqual(replace(sent, log=read.log), read)
        self.assertEqual(sent.log[-1].what, list_records.PageFeedback("request", words))
        self.assertEqual(the_list.feedback_notice_time(sent), START)
        self.assertIs(sent.unread_since, list_records.NoTimestamp.UNSET)
        again = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE)
        self.assertEqual(the_list.feedback_notice_time(again), START)
        with patch.object(the_list, "now", return_value=START + timedelta(minutes=1)):
            changed = the_list.update(MORTY.id, item.id, {"latest_status": "Morty acts."}, source="owner report")
        self.assertIs(the_list.feedback_notice_time(changed), list_records.NoTimestamp.UNSET)

        for others in ((OWNER.id,), (OWNER.id, BOB.id)):
            with self.subTest(others=others):
                saved = self.add()
                note = list_records.PageFeedback("copies", words, recipient=MORTY.id, additional_recipients=others)
                _ = the_list.save_feedback(MORTY.id, saved.id, note)
                path = list_records.folder(MORTY.id) / f"{saved.id}.md"
                value = json.dumps(others[0] if len(others) == 1 else others)
                self.assertIn(f'"additional_recipient": {value}', path.read_text())
                self.assertEqual(the_list.feedback_requests(list_records.load(MORTY.id, saved.id))["copies"], note)

        stale = "/console/images.html#image=abcdef123456"
        reviews = self.root / "reviews"
        directory = images.images_root(reviews)
        kept = self.register_list_picture("Keep this picture")
        _ = the_list.update(MORTY.id, item.id, {"evidence": f"See {images.PAGE_PATH}#image={kept['id']}"}, source="nate")
        first = self.register_list_picture("First picture")
        second = self.register_list_picture("Second picture")
        first_link = f"{images.PAGE_PATH}#image={first['id']}"
        for notice_id, words, saved_words in (
            ("picture-feedback", f"Check {stale}", "Check (picture deleted)"),
            ("partial-cleanup-feedback", f"Check {first_link} and {images.PAGE_PATH}#image={second['id']}.",
             f"Check {first_link} and (picture deleted)."),
        ):
            with self.subTest(notice=notice_id):
                feedback = list_records.PageFeedback(notice_id, words)
                _ = the_list.save_feedback(MORTY.id, item.id, feedback)

                def send(_item: list_records.ListItem, sent_notice: list_records.PageFeedback) -> list_records.PageFeedback:
                    if notice_id == "partial-cleanup-feedback":
                        shutil.rmtree(directory / second["id"])
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(images.main(["clean-links", "--write"]), 0)
                    if notice_id == "partial-cleanup-feedback":
                        shutil.rmtree(directory / first["id"])
                    pending = list_records.load(MORTY.id, item.id)
                    with self.subTest(check="pending notice time"):
                        self.assertEqual(the_list.feedback_notice_time(pending), START)
                    return replace(sent_notice, state="sent")

                the_list.deliver_feedback(MORTY.id, item.id, feedback.request, send)
                delivered = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[feedback.request]
                self.assertEqual((delivered.state, delivered.words), ("sent", saved_words))

        with self.subTest(notice="picture answers become unreadable during feedback delivery"):
            picture = self.register_list_picture("Delete during delivery")
            original = f"Check {images.PAGE_PATH}#image={picture['id']}."
            feedback = list_records.PageFeedback("unreadable-picture-feedback", original)
            _ = the_list.save_feedback(MORTY.id, item.id, feedback)
            sends: list[str] = []

            def send_and_delete(_item: list_records.ListItem, notice: list_records.PageFeedback) -> list_records.PageFeedback:
                sends.append(notice.words)
                image_store.write_answers(directory, image_store.new_answers(picture))
                shutil.rmtree(directory / picture["id"])
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(images.main(["clean-links", "--write"]), 0)
                answer_file, = directory.glob(f"*{picture['id']}.json")
                answer_file.unlink()
                answer_file.mkdir()
                return replace(notice, state="sent")

            def send_after_restart(_item: list_records.ListItem, notice: list_records.PageFeedback) -> list_records.PageFeedback:
                sends.append(notice.words)
                return replace(notice, state="sent")

            def recover_notice(delivery: list_page.ListFeedbackDelivery) -> None:
                if delivery.request == feedback.request:
                    the_list.deliver_feedback(delivery.keeper, delivery.identity, delivery.request, send_after_restart)

            the_list.deliver_feedback(MORTY.id, item.id, feedback.request, send_and_delete)
            list_page.recover_pending(reviews, send_notice=recover_notice)
            self.assertEqual(sends, [original])
            delivered = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[feedback.request]
            self.assertEqual((delivered.state, delivered.words), ("sent", "Check (picture deleted)."))

    def test_list_reply_review_runs_before_the_write_lock(self) -> None:
        item = self.add()
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("request", "question", "Which check passed?"), status)
        before = list_records.load(MORTY.id, item.id)
        reply = "Step B passed."
        failure = review.RuleFailure("console-standard-5", "Step B")
        original_lock = record_store.NumberedRecords.locked
        with (patch.object(record_store.NumberedRecords, "locked", autospec=True, side_effect=original_lock) as locked,
              patch.object(review, "review_question") as reader):
            def reject(*_args: object, **_kwargs: object) -> review.QuestionReviewFailed:
                locked.assert_not_called()
                return review.QuestionReviewFailed(reply, (), (failure,))

            reader.side_effect = reject
            result = self.command("answer", item.id, "--question", "Q1", "--text", reply)
            # List 2495: the failed reply still saves at the first call.
            self.assertEqual(result[0], 0, result[2])
            key = review.QuestionKey(f"reply/list/{MORTY.id}/{item.id}/Q1", "")
            reader.assert_any_call(key, reply, console_kind="reply")
            self.assertNotEqual(list_records.load(MORTY.id, item.id), before)

    def test_list_answer_saves_a_checked_rewrite_with_crlf_and_outer_whitespace(self) -> None:
        item = self.add()
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, item.id,
            list_records.PageRequest("request", "question", "Which check passed?"), status)
        body = "The report is ready.\nThe layout check passed."
        rewrite = "\r\n" + body.replace("\n", "\r\n") + "\r\n "
        runner = ConsoleEditingReviewer((
            {"title": "", "text": rewrite},
            {"verdict": "send", "title": "", "action": None, "body": rewrite, "questions": [],
             "failed_rules": [], "preserves_original": True},
        ))
        args = ("answer", item.id, "--question", "Q1", "--text")
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.root / "notify")}),
              using_console_reviewer(runner, self.root)):
            self.assertEqual(self.command(*args, "Read /tmp/report.txt."), (0, f"answered {item.id}\n", ""))
        self.assertEqual(len(runner.prompts), 2)
        answer = list_records.load(MORTY.id, item.id).questions[0].answer
        assert answer is not None
        self.assertEqual(answer.text, body)

    def test_answer_refusals_leave_the_record_unchanged(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        before = path.read_bytes()
        for identity, text, error in (("Q2", "The check passed.", "This item has no open question."),
                                      ("Q1", " \t ", "Enter an answer first.")):
            with self.subTest(identity=identity, text=text):
                self.assertEqual(self.command("answer", item.id, "--question", identity, "--text", text),
                                 (1, "", f"the_list: {error}\n{new_item_answer.refused_answer(text, ())}\n"))
                self.assertEqual(path.read_bytes(), before)
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("request-1", "question", "Which check passed?"), status)
        opened = list_records.load(MORTY.id, item.id)
        self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "The check passed."),
                         (0, f"answered {item.id}\n", ""))
        answered = list_records.load(MORTY.id, item.id)
        answer = answered.questions[0].answer
        assert isinstance(answer, question_record.Answer)
        self.assertEqual(answer.text, "The check passed.")
        self.assertEqual(answered.unread_since, START)
        self.assertEqual(answered.log[:len(opened.log)], opened.log)
        self.assertIn('"action": "Answered", "question_id": "Q1"', path.read_text())
        self.assertEqual([change.what for change in answered.log[len(opened.log):]], [
            list_records.QuestionAnswered("Q1"),
            list_records.FieldChange("Updated", {"marks": frozenset({list_records.ItemMark.NEW_ANSWER})}),
        ])
        before = path.read_bytes()
        self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "A second answer."),
                         (1, "", "the_list: This question already has an answer.\nThe answer is not saved. Your words were:\n"
                          + "A second answer.\nNo question waits for this answer.\n"))
        self.assertEqual(path.read_bytes(), before)

        # BOB is the new producer. The question goes to OTHER, and an old question goes to MORTY.
        # RUNNER owns the item, so it gets the first order and can answer.
        cases = ((MORTY.id, False, OTHER), (MORTY.id, False, MORTY), (MORTY.id, False, BOB), (MORTY.id, False, RUNNER),
                 (MORTY.id, True, MORTY), (BOB.id, False, OTHER))
        for keeper, legacy_question, answerer in cases:
            with self.subTest(keeper=keeper, legacy_question=legacy_question, answerer=answerer.name):
                assigned = (self.add(changes={"producer": OTHER.id}) if keeper == MORTY.id
                            else self.legacy_item(OTHER, list_records.ItemState.WORKING))
                words = "Which check passed?"
                args = ("answer", assigned.id, "--question", "Q1", "--text", "The check passed.")
                if legacy_question:
                    self.write_legacy_question(assigned, question_record.Question("Q1", START.isoformat(), words))
                else:
                    with patch.object(session_pane, "session_place", return_value=HerdrPlace("native", "w1:p1")) as place:
                        delivery = list_question_delivery.ask_question(keeper, assigned.id,
                            list_records.PageRequest("ask", "question", words), status)
                    place.assert_called_once_with(OTHER.current_session)
                    if keeper != MORTY.id:
                        assert isinstance(delivery, change_page.MessageDelivery)
                        self.assertEqual(delivery.recipients, (answerer.id,))
                        _, _, *command = shlex.split(delivery.message.splitlines()[-1].removeprefix(
                            "Answer with this command: "))
                        self.assertEqual(command[2:4], ["--keeper", keeper])
                        args = tuple("The check passed." if value == "<answer>" else value for value in command)
                reassigned = the_list.update(keeper, assigned.id, {"producer": BOB.id}, source="morty")
                # The old producer, or an agent with no part in the item, gets no order.
                refused = OTHER if legacy_question else OWNER
                with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": refused.current_session}):
                    self.assertEqual(self.command(*args),
                        (1, "", "the_list: Only the question recipient, the item producer or the List producer can answer.\n"
                         + new_item_answer.refused_answer("The check passed.", (
                             the_list.question_answer_command(keeper, assigned.id, "Q1"),)) + "\n"))
                self.assertEqual(list_records.load(keeper, assigned.id), reassigned)
                morty_item = list_records.load(MORTY.id, assigned.id)
                with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": answerer.current_session}):
                    self.assertEqual(self.command(*args), (0, f"answered {assigned.id}\n", ""))
                saved = list_records.load(keeper, assigned.id)
                self.assertEqual(saved.log[-1].source, answerer.name)
                self.assertEqual(saved.questions[0].recipient_id(keeper), keeper if legacy_question else OTHER.id)
                self.assertIsInstance(saved.questions[0].answer, question_record.Answer)
                if keeper != MORTY.id:
                    self.assertEqual(list_records.load(MORTY.id, assigned.id), morty_item)

    def test_legacy_keeper_and_saved_recipient_can_answer_without_morty(self) -> None:
        members = staff.snapshot()
        without_morty = replace(members, rows=tuple(row for row in members.rows if row.id != MORTY.id))
        status = change_page.DeliveryStatus(self.root / "reviews")
        for caller, route in ((BOB, ()), (OTHER, ("--keeper", BOB.id))):
            with self.subTest(caller=caller.name):
                item = self.legacy_item(OTHER, list_records.ItemState.WORKING)
                morty_item = list_records.load(MORTY.id, item.id)
                with patch.object(session_pane, "session_place", return_value=HerdrPlace("native", "w1:p1")):
                    _ = list_question_delivery.ask_question(BOB.id, item.id,
                        list_records.PageRequest("ask", "question", "Which check passed?"), status)
                with staff.supplied_snapshot(without_morty), patch.dict(
                        os.environ, {"CLAUDE_CODE_SESSION_ID": caller.current_session}):
                    self.assertEqual(self.command("answer", item.id, "--question", "Q1",
                                                  "--text", "The check passed.", *route),
                                     (0, f"answered {item.id}\n", ""))
                saved = list_records.load(BOB.id, item.id)
                self.assertEqual(saved.questions[0].recipient_id(BOB.id), OTHER.id)
                answer = saved.questions[0].answer
                assert isinstance(answer, question_record.Answer)
                self.assertEqual(answer.text, "The check passed.")
                self.assertEqual(saved.log[-1].source, caller.name)
                self.assertEqual(list_records.load(MORTY.id, item.id), morty_item)

    def test_answer_round_trips_unicode_separators(self) -> None:
        item = self.add()
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("ask", "question", "Which checks passed?"), status)
        text = "First result\u2028Second result\u2029Third result"
        self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", text),
                         (0, f"answered {item.id}\n", ""))
        saved = list_records.load(MORTY.id, item.id)
        answer = saved.questions[0].answer
        assert isinstance(answer, question_record.Answer)
        self.assertEqual(answer.text, text)
        self.assertEqual(saved.unread_since, START)

    def test_morty_can_select_the_keeper_when_list_ids_match(self) -> None:
        first = self.add(number=1)
        # Only morty's folder allocates numbers, so a legacy keeper's L1 is a copy of morty's record.
        copy_list_item(first.id, source_keeper=MORTY.id, destination_keeper=OTHER.id)
        second = list_records.load(OTHER.id, first.id)
        status = change_page.DeliveryStatus(self.root / "reviews")
        for keeper, item in ((MORTY.id, first), (OTHER.id, second)):
            _ = list_question_delivery.ask_question(keeper, item.id,
                                      list_records.PageRequest("ask", "question", "Which check passed?"), status)
        first_open = list_records.load(MORTY.id, first.id)
        self.assertEqual(self.command("answer", second.id, "--question", "Q1", "--text", "The second check.",
                                      "--keeper", OTHER.id),
                         (0, f"answered {second.id}\n", ""))
        self.assertEqual(list_records.load(MORTY.id, first.id), first_open)
        saved = list_records.load(OTHER.id, second.id)
        answer = saved.questions[0].answer
        assert isinstance(answer, question_record.Answer)
        self.assertEqual(answer.text, "The second check.")
        self.assertEqual(saved.log[-1].source, MORTY.name)

    def test_close_clears_unread_and_reopen_marks_a_new_update(self) -> None:
        item = self.add()
        self.assertIsInstance(the_list.unread_update(item), list_records.UnreadUpdate)
        closed = the_list.close(MORTY.id, item.id, "The report is retired.", source="nate")
        self.assertIs(closed.unread_since, list_records.NoTimestamp.UNSET)
        self.assertIs(the_list.unread_update(closed), list_records.NoUnreadUpdate.ABSENT)
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        self.assertIn('unread_since: ""\n', path.read_text())

        reopened_at = START + timedelta(minutes=1)
        with patch.object(the_list, "now", return_value=reopened_at):
            reopened = the_list.reopen(MORTY.id, item.id, source="nate")
        self.assertEqual(reopened.unread_since, reopened_at)
        self.assertIsInstance(the_list.unread_update(reopened), list_records.UnreadUpdate)

    def close_with_legacy_question(self, item: list_records.ListItem) -> None:
        _ = the_list.close(MORTY.id, item.id, "The report is retired.", source="nate")
        self.write_legacy_question(item, question_record.Question("Q1", START.isoformat(), "Which check passed?"))

    def write_legacy_question(self, item: list_records.ListItem, question: question_record.Question) -> None:
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        field = json.dumps(json.dumps([question_record.stored(question)]))
        _ = path.write_text(path.read_text().replace("\n---\n", f"\nquestions: {field}\n---\n", 1))

    def test_close_archives_open_questions_without_requesting_an_answer(self) -> None:
        for works in (False, True):
            with self.subTest(works=works):
                changes: the_list.ItemChanges = {"item_type": list_records.ItemType.BUG} if works else {}
                item = self.add(changes=changes)
                status = change_page.DeliveryStatus(self.root / "reviews")
                request = list_records.PageRequest("ask", "question", "Which check passed?")
                shown = the_list.ListQuestionReceiver(BOB.id, BOB.name).signature
                with self.assertRaises(the_list.ActionChanged):
                    _ = list_question_delivery.ask_question(MORTY.id, item.id, request, status, shown=shown)
                sent = list_question_delivery.ask_question(MORTY.id, item.id, request, status)
                self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "The page check."),
                                 (0, f"answered {item.id}\n", ""))
                pending = list_records.PageRequest("next", "question", "Which file changed?")
                claimed = list_question_delivery.ask_question(MORTY.id, item.id, pending, status)
                asked = list_records.load(MORTY.id, item.id)
                if works:
                    source = list_records.item_store(MORTY.id).path(item.id)
                    save = the_list._save  # pyright: ignore[reportPrivateUsage]

                    def check_save(*_args: object, **_kwargs: object) -> object:
                        with file_lock.exclusive(question_record.lock_path(source, "Q2"), wait=False) as lock:
                            self.assertIs(lock, file_lock.LockResult.BUSY)
                        return cast(object, mock.DEFAULT)

                    with patch.object(the_list, "_save", wraps=save, side_effect=check_save):
                        closed = the_list.check_report(MORTY.id, item.id, list_records.ReportVerdict.WORKS, "",
                                                       request="works", revision=asked.repair_revision)
                else:
                    closed = the_list.close(MORTY.id, item.id, "The report is retired.", source="nate")
                self.assertIs(closed.state, list_records.ItemState.CLOSED)
                self.assertEqual(list_records.load(MORTY.id, item.id), closed)
                self.assertEqual(closed.questions, asked.questions[:1])
                archived = list_records.QuestionClosed(asked.questions[1])
                if works:
                    self.assertEqual([entry.what for entry in closed.log[len(asked.log):]
                                      if isinstance(entry.what, list_records.QuestionClosed)], [archived])
                else:
                    self.assertEqual(closed.log[-2].what, archived)
                    self.assertEqual(the_list.close(MORTY.id, item.id, closed.closing_words, source="nate"), closed)
                self.assertEqual(self.command("answer", item.id, "--question", "Q2", "--text", "The report."),
                                 (0, f"answered {item.id}\n", ""))
                answered = list_records.load(MORTY.id, item.id)
                self.assertIs(answered.state, list_records.ItemState.CLOSED)
                self.assertIn("Q2", list_records.unread_answer_ids(answered))
                self.assertIsInstance(list_question_delivery.ask_question(MORTY.id, item.id, pending, status),
                                      change_page.NoMessageDelivery)
                with self.assertRaisesRegex(question_record.AnswerRefused, "This item is Closed") as refusal:
                    _ = list_question_delivery.ask_question(MORTY.id, item.id, replace(pending, request="unsaved"), status)
                self.assertIsInstance(refusal.exception, the_list.ActionChanged)
                with self.assertRaises(the_list.ActionChanged):
                    _ = list_question_delivery.ask_work(MORTY.id, item.id, "card", RUNNER.id, "Which file?", status)
                assert isinstance(sent, change_page.MessageDelivery) and isinstance(claimed, change_page.PageQuestionSend)
                with patch.object(change_page, "send_question") as send:
                    list_page.deliver(list_page.ListQuestionDelivery(sent, status))
                    change_page.deliver(claimed, status)
                    path = status.path(claimed.page, claimed.row)
                    closed_attempt = change_page.read_question_attempt(path)
                    self.assertIs(closed_attempt.state, delivery_state.QuestionSendState.UNKNOWN)
                    self.assertIsInstance(closed_attempt.owner, delivery_state.NoQuestionSendOwner)
                    self.assertEqual(closed_attempt.error, "")
                    change_page.recover_page_question(status, path, closed_attempt)
                    send.assert_not_called()
                _ = the_list.reopen(MORTY.id, item.id, source="nate")
                _ = list_question_delivery.ask_question(MORTY.id, item.id, replace(pending, request="new"), status)
                self.assertEqual([question.question_id for question in list_records.load(MORTY.id, item.id).questions],
                                 ["Q1", "Q2", "Q3"])

    def test_close_cannot_take_the_question_lock_during_a_send_and_preserves_the_result(self) -> None:
        status = change_page.DeliveryStatus(self.root / "reviews")
        state = delivery_state.QuestionSendState
        cases: tuple[tuple[send_result.Outcome, delivery_state.QuestionSendState], ...] = (
            ("sent", state.SENT), ("failed", state.FAILED), ("pending", state.UNKNOWN),
        )
        for outcome, expected in cases:
            with self.subTest(outcome=outcome):
                item = self.add()
                delivery = list_question_delivery.ask_question(MORTY.id, item.id,
                    list_records.PageRequest("ask", "question", "Which check passed?"), status)
                assert isinstance(delivery, change_page.PageQuestionSend)
                header = send_result.OutcomeHeader(outcome, "Test result", "")
                source = list_records.item_store(MORTY.id).path(item.id)
                locks: list[file_lock.LockResult] = []

                def check_lock(*_args: object) -> tuple[send_result.ConfirmedSendOutcome, str]:
                    with file_lock.exclusive(question_record.lock_path(source, "Q1"), wait=False) as lock:
                        locks.append(lock)
                    return send_result.ConfirmedSendOutcome(header), header.detail

                with (patch.object(change_page, "send_question", side_effect=check_lock) as send,
                      patch.object(status, "alert_studio_failure") as alert, redirect_stderr(io.StringIO())):
                    change_page.deliver(delivery, status)
                self.assertEqual(locks, [file_lock.LockResult.BUSY])
                send.assert_called_once()
                self.assertEqual(alert.call_count, int(outcome == "failed"))
                path = status.path(delivery.page, delivery.row)
                saved = change_page.read_question_attempt(path)
                self.assertEqual(saved.state, expected)
                self.assertIsInstance(saved.owner, delivery_state.NoQuestionSendOwner)
                self.assertFalse(saved.earlier_unconfirmed)
                self.assertEqual(saved.error, "" if outcome == "sent" else header.detail)

                def close_save(*_args: object, **_kwargs: object) -> object:
                    with file_lock.exclusive(question_record.lock_path(source, "Q1"), wait=False) as lock:
                        locks.append(lock)
                    return cast(object, mock.DEFAULT)

                save = the_list._save  # pyright: ignore[reportPrivateUsage]
                with patch.object(the_list, "_save", side_effect=close_save, wraps=save):
                    _ = the_list.close(MORTY.id, item.id, "The report is retired.", source="nate")
                self.assertEqual(locks, [file_lock.LockResult.BUSY] * 2)
                self.assertEqual(change_page.read_question_attempt(path), saved)
                self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.CLOSED)

    def test_refusal_alert_uses_the_saved_recipient_without_a_second_list_read(self) -> None:
        status = change_page.DeliveryStatus(self.root / "reviews")
        header = send_result.OutcomeHeader("failed", "The transport refused delivery.", "")
        item = self.add()
        delivery = list_question_delivery.ask_question(MORTY.id, item.id,
            list_records.PageRequest("ask", "question", "Which check passed?"), status)
        assert isinstance(delivery, change_page.PageQuestionSend)
        listing = record_store.NumberedRecords(MORTY.id, "list", "L", "list item", ValueError)
        with (patch.object(record_store.NumberedRecords, "read", side_effect=[listing.read(item.id)]) as read,
              patch.object(change_page, "send_question",
                           return_value=(send_result.ConfirmedSendOutcome(header), header.detail)) as send,
              patch.object(status, "alert_studio_failure") as alert, redirect_stderr(io.StringIO()) as log):
            change_page.deliver(delivery, status)
        saved = change_page.read_question_attempt(status.path(delivery.page, delivery.row))
        self.assertEqual(saved.state, delivery_state.QuestionSendState.FAILED)
        self.assertEqual(saved.error, header.detail)
        self.assertIn(header.detail, log.getvalue())
        read.assert_called_once()
        send.assert_called_once()
        alert.assert_called_once()

    def test_question_recovery_skips_a_legacy_closed_item(self) -> None:
        item = self.add()
        status = change_page.DeliveryStatus(self.root / "reviews")
        delivery = list_question_delivery.ask_question(MORTY.id, item.id,
            list_records.PageRequest("ask", "question", "Which check passed?"), status)
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        question, = list_records.load(MORTY.id, item.id).questions
        _ = the_list.close(MORTY.id, item.id, "The report is retired.", source="nate")
        self.write_legacy_question(item, question)
        delivery.job.release()
        path = status.path(delivery.page, delivery.row)
        with patch.object(change_page, "send_question") as send:
            change_page.recover_page_question(status, path, change_page.read_question_attempt(path))
        send.assert_not_called()
        self.assertEqual(list_records.load(MORTY.id, item.id).questions, (question,))

    def test_answer_marks_a_legacy_closed_item_unread_until_mark_read(self) -> None:
        item = self.add()
        self.close_with_legacy_question(item)
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        answered_at = START + timedelta(minutes=1)
        with patch.object(the_list, "now", return_value=answered_at):
            self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "The page check passed."),
                             (0, f"answered {item.id}\n", ""))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.state, list_records.ItemState.CLOSED)
        self.assertEqual(saved.updated, answered_at)
        self.assertIsInstance(saved.questions[0].answer, question_record.Answer)
        self.assertEqual(saved.unread_since, answered_at)
        self.assertIsInstance(the_list.unread_update(saved), list_records.UnreadUpdate)
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        self.assertIn(f'unread_since: {json.dumps(answered_at.isoformat())}\n', path.read_text())
        with patch.object(the_list, "now", return_value=answered_at):
            _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        read = list_records.load(MORTY.id, item.id)
        self.assertIs(read.state, list_records.ItemState.CLOSED)
        self.assertIs(the_list.unread_update(read), list_records.NoUnreadUpdate.ABSENT)
        self.assertIn('unread_since: ""\n', path.read_text())

    def test_item_type_reads_the_stored_type_the_report_kind_or_a_question(self) -> None:
        item = self.old_record()
        self.assertIs(list_records.item_type(item), list_records.NoItemType.ABSENT)
        stored = replace(item, item_type=list_records.ItemType.ENHANCEMENT,
                         report=list_records.ListReport(list_records.ReportKind.BUG, "key", "words"))
        self.assertIs(list_records.item_type(stored), list_records.ItemType.ENHANCEMENT)
        expected = {list_records.ReportKind.BUG: list_records.ItemType.BUG, list_records.ReportKind.CHANGE: list_records.ItemType.BUG,
                    list_records.ReportKind.ENHANCEMENT: list_records.ItemType.ENHANCEMENT,
                    list_records.ReportKind.FEATURE: list_records.ItemType.FEATURE,
                    list_records.ReportKind.INVESTIGATION: list_records.ItemType.INVESTIGATION,
                    list_records.ReportKind.VALIDATION: list_records.ItemType.TASK,
                    list_records.ReportKind.QUESTION: list_records.ItemType.QUESTION,
                    list_records.ReportKind.PROPOSAL: list_records.ItemType.PROPOSAL,
                    list_records.ReportKind.EFFICIENCY: list_records.ItemType.PROPOSAL,
                    list_records.ReportKind.TASK: list_records.ItemType.TASK}
        self.assertEqual(set(expected), set(list_records.ReportKind))
        for kind, shown in expected.items():
            report = list_records.ListReport(kind, "key", "words")
            self.assertIs(list_records.item_type(replace(item, report=report)), shown)
        question = list_records.NativeQuestionItem(list_records.QuestionItemKind.TO_NATE, "key")
        self.assertIs(list_records.item_type(replace(item, native_question=question)), list_records.ItemType.QUESTION)

    def test_title_type_reads_a_type_word_before_a_colon(self) -> None:
        cases = {"Bug: the page is slow": list_records.ItemType.BUG, "enhancement : a wider box": list_records.ItemType.ENHANCEMENT,
                 "Question: which plan?": list_records.ItemType.QUESTION, "Feature: a new page": list_records.ItemType.FEATURE,
                 "Goal: a new page": list_records.NoItemType.ABSENT,
                 "Bug fix without a colon": list_records.NoItemType.ABSENT, "List: Bug: two words": list_records.NoItemType.ABSENT}
        for title, expected in cases.items():
            with self.subTest(title=title):
                self.assertIs(list_records.title_type(title), expected)

    def test_stored_type_saves_reloads_and_logs(self) -> None:
        item = self.add(changes={"item_type": list_records.ItemType.BUG})
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        self.assertIn('item_type: "Bug"\n', path.read_text())
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        changed = the_list.update(MORTY.id, item.id, {"item_type": list_records.ItemType.PROPOSAL}, source="morty")
        loaded = list_records.load(MORTY.id, item.id)
        self.assertEqual((loaded, loaded.item_type), (changed, list_records.ItemType.PROPOSAL))
        old = self.old_record("No type yet")
        self.assertIs(old.item_type, list_records.NoItemType.ABSENT)
        self.assertNotIn("\nitem_type:", (list_records.folder(MORTY.id) / f"{old.id}.md").read_text())
        for kind, expected, owner, unit in (
            (the_list.WorkItemKind.BUG, list_records.ItemType.BUG, RUNNER, ""),
            (the_list.WorkItemKind.ENHANCEMENT, list_records.ItemType.ENHANCEMENT, RUNNER, ""),
            (the_list.WorkItemKind.INVESTIGATION, list_records.ItemType.INVESTIGATION, RUNNER, ""),
            (the_list.WorkItemKind.PROPOSAL, list_records.ItemType.PROPOSAL, RUNNER, ""),
            (the_list.WorkItemKind.EFFICIENCY, list_records.ItemType.PROPOSAL, RUNNER, ""),
            (the_list.WorkItemKind.TASK, list_records.ItemType.TASK, BOB, ""),
            (the_list.WorkItemKind.TASK, list_records.ItemType.TASK, OWNER, OWNER.name),
        ):
            with self.subTest(conversion=kind, owner=owner.name):
                key = f"submission/question/convert-{kind.value.lower()}-{owner.name}"
                exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
                    list_exchange.Direction.ANSWER_TO_NATE, "Which width?", START, list_exchange.Nate.USER, RUNNER.id,
                    list_exchange.ExchangeAnswer("Use 800 pixels.", START, list_exchange.AnswerRead.UNREAD))
                with the_list.lock_exchange_source(key) as source:
                    row = the_list.file_exchanges(source, (exchange,), exchange.question,
                        linked=the_list.NextNumber.AVAILABLE, owner=RUNNER.id, members=staff.snapshot())
                identity = f"L{row.number}"
                question = the_list.mark_read(row.keeper, identity, source="nate")
                self.assertIs(question.state, list_records.ItemState.CLOSED)
                if kind is the_list.WorkItemKind.TASK:
                    retiring = replace(staff.snapshot(), pending_retire=(BOB.id,))
                    for unavailable in (staff.StaffId("unknown"), BOB.id):
                        with (patch.object(staff, "snapshot", return_value=retiring),
                              self.assertRaisesRegex(list_records.ListError, "The assignee is unavailable")):
                            _ = the_list.make_work_item(row.keeper, identity, kind, source=list_records.PAGE_SOURCE,
                                                        assignment=the_list.TaskAssignment(unavailable, "missing"))
                        self.assertEqual(list_records.load(row.keeper, identity), question)
                    self.assertEqual(question.producer, MORTY.id)
                    mapping = producer_map.ProducerMapSnapshot({OWNER.id: BOB.id})
                    with patch.object(producer_map, "read_rows", return_value=mapping):
                        _ = the_list.make_work_item(row.keeper, identity, kind, source=list_records.PAGE_SOURCE,
                                                    assignment=the_list.TaskAssignment(owner.id, "assign"))
                else:
                    _ = the_list.make_work_item(row.keeper, identity, kind, source="nate")
                converted = list_records.load(row.keeper, identity)
                if kind is the_list.WorkItemKind.TASK:
                    self.assertEqual((converted.owner, converted.producer, converted.unit), (owner.id, question.producer, unit))
                    notice = the_list.feedback_requests(converted)["assign"]
                    self.assertEqual(notice.recipient, owner.id)
                    self.assertIn("You are the assignee.", notice.words)
                    self.assertIn("Use 800 pixels.", notice.words)
                self.assertEqual((converted.item_type, converted.state), (expected, list_records.ItemState.WORKING))
                self.assertIs(converted.closed, list_records.NoTimestamp.UNSET)
                self.assertEqual(converted.filed_exchanges, question.filed_exchanges)

    def test_make_plan_with_and_without_a_sequence(self) -> None:
        def container(kind: ItemType, state: ItemState) -> list_records.ListItem:
            if kind is not ItemType.QUESTION:
                return self.add("Improve the layout", changes={"item_type": kind, "state": state})
            key = "submission/question/layout"
            exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
                list_exchange.Direction.ANSWER_TO_NATE, "Which layout?", START, list_exchange.Nate.USER, RUNNER.id,
                list_exchange.ExchangeAnswer("Use the wide layout.", START, list_exchange.AnswerRead.UNREAD))
            with the_list.lock_exchange_source(key) as source:
                row = the_list.file_exchanges(source, (exchange,), exchange.question,
                                              linked=the_list.NextNumber.AVAILABLE, owner=RUNNER.id, members=staff.snapshot())
            return list_records.load(row.keeper, f"L{row.number}")

        for kind, state in ((ItemType.QUESTION, ItemState.ANSWERED), (ItemType.INVESTIGATION, ItemState.DELIVERED),
                            (ItemType.PROPOSAL, ItemState.QUEUED), (ItemType.ENHANCEMENT, ItemState.WORKING)):
            for with_items in (False, True):
                folder = self.root / f"{kind.name}-{with_items}"
                with (self.subTest(kind=kind, with_items=with_items),
                      patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(folder)})):
                    list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
                    source = container(kind, state)
                    working = self.add("Build the page", changes={"item_type": ItemType.BUG, "state": ItemState.WORKING})
                    waiting = self.add("Review the page", changes={"item_type": ItemType.BUG, "state": ItemState.WORKING})
                    _ = the_list.wait_after(MORTY.id, waiting.id, (working.number,), "", source="morty")
                    queued = self.add("Check the page", changes={"item_type": ItemType.BUG, "owner": source.producer})
                    _ = the_list.queue_item(MORTY.id, queued.id, top=False, source="nate")
                    _ = the_list.mark_read(MORTY.id, queued.id, source="nate")
                    delivered = self.add("Publish the page", changes={"item_type": ItemType.BUG,
                                                                      "state": ItemState.DELIVERED, "owner": OWNER.id})
                    closed = self.add("Read the page", changes={"item_type": ItemType.BUG})
                    _ = the_list.close(MORTY.id, closed.id, "Complete.", source="nate")
                    other = self.add("Other work", changes={"item_type": ItemType.BUG})
                    _ = the_list.queue_item(MORTY.id, other.id, top=False, source="nate")
                    if not with_items and state is ItemState.WORKING:
                        _ = the_list.wait_after(MORTY.id, waiting.id, (source.number,), "", source="morty")
                    members = tuple(list_records.load(MORTY.id, item.id)
                                    for item in (working, queued, waiting, delivered, closed))
                    numbers = tuple(item.number for item in members) if with_items else ()
                    queues = {queue_order.path(owner): queue_order.path(owner).read_bytes()
                              for owner in (RUNNER.id, MORTY.id)}
                    places = [row for row in self.queue_rows(source.producer) if row[0] is ItemState.QUEUED]
                    self.assertEqual(places, [(ItemState.QUEUED, 1, queued.id, None)])
                    plan = the_list.make_plan(MORTY.id, source.id, numbers, "convert")
                    self.assertEqual(plan, list_records.load(MORTY.id, source.id))
                    self.assertEqual((plan.number, plan.item_type, plan.owner), (source.number, ItemType.PLAN, source.producer))
                    if with_items:
                        self.assertIs(plan.state, ItemState.QUEUED)
                        self.assertEqual([row for row in self.queue_rows(source.producer) if row[0] is ItemState.QUEUED], places)
                        expected = tuple(replace(item, part_of=plan.number) for item in members)
                        count = plan_state.PlanCount(ItemState.WORKING, False, 1, 5)
                    else:
                        self.assertIs(plan.state, ItemState.NEW)
                        self.assertIsInstance(plan.design, list_records.DesignNeeded)
                        expected = members
                        count = plan_state.PlanCount(ItemState.NEW, False, 0, 0)
                    saved = tuple(list_records.load(MORTY.id, item.id) for item in members)
                    self.assertEqual(saved, expected)
                    self.assertEqual(plan_state.counted(plan, saved), count)
                    if with_items:
                        _ = the_list.close(MORTY.id, plan.id, "Complete.", source="nate")
                        self.assertEqual(tuple(list_records.load(MORTY.id, item.id) for item in members), expected)
                    self.assertEqual({path: path.read_bytes() for path in queues}, queues)

    def test_make_plan_removes_only_the_wait_for_its_own_plan(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        source = self.add("Improve the layout", changes={"item_type": ItemType.ENHANCEMENT})
        delivered = self.add("First draft", changes={"item_type": ItemType.BUG, "state": ItemState.DELIVERED})
        working = self.add("Second draft", changes={"item_type": ItemType.BUG, "state": ItemState.WORKING})
        blocked = frozenset({list_records.ItemMark.BLOCKED})

        def follower(before: list_records.ListItem) -> list_records.ListItem:
            return self.add(f"Review {before.title}", changes={
                "item_type": ItemType.BUG, "state": ItemState.QUEUED, "marks": blocked,
                "blocked_by": (list_records.ItemDependency(source.number, the_list.AFTER_CONDITION),
                               list_records.ItemDependency(before.number, the_list.AFTER_CONDITION)),
            })

        ready, held, waiting = follower(delivered), follower(delivered), follower(working)
        ready = the_list.update(MORTY.id, ready.id, {"marks": list_records.NO_ITEM_MARKS}, source="runner")
        active: list[list_records.ListItem] = []
        for kind in (ItemType.BUG, ItemType.QUESTION):
            active.append(self.add("Check the draft", changes={
                "item_type": kind, "state": ItemState.WORKING, "marks": blocked,
                "blocked_by": (list_records.ItemDependency(source.number, the_list.AFTER_CONDITION),),
            }))
        moment = START + timedelta(hours=1)
        with patch.object(the_list, "now", return_value=moment):
            numbers = tuple(item.number for item in (ready, held, waiting, *active))
            plan = the_list.make_plan(MORTY.id, source.id, numbers, "convert")
        for member, expected in zip(active, (ItemState.QUEUED, ItemState.WORKING), strict=True):
            with self.subTest(kind=member.item_type):
                saved = list_records.load(MORTY.id, member.id)
                self.assertEqual((saved.state, saved.marks, saved.blocked_by), (expected, list_records.NO_ITEM_MARKS, ()))
                self.assertEqual(saved.state_entered, moment if expected is ItemState.QUEUED else member.state_entered)
                change, removal = saved.log[len(member.log):]
                fields: list_records.LogFields = {"marks": list_records.NO_ITEM_MARKS}
                if expected is ItemState.QUEUED:
                    fields["state"] = expected
                self.assertEqual((change.time, change.what), (moment, list_records.FieldChange("Updated", fields)))
                self.assertIsInstance(removal.what, str)
                self.assertIn(f"After item {source.number}", str(removal.what))
        for member, before, marks in ((ready, delivered, list_records.NO_ITEM_MARKS),
                                      (held, delivered, list_records.NO_ITEM_MARKS), (waiting, working, blocked)):
            with self.subTest(before=before.state):
                saved = list_records.load(MORTY.id, member.id)
                self.assertEqual(saved.part_of, plan.number)
                self.assertIs(saved.state, ItemState.QUEUED)
                self.assertEqual(saved.marks, marks)
                self.assertEqual(saved.blocked_by, (list_records.ItemDependency(before.number, the_list.AFTER_CONDITION),))
                changes = (list_records.ItemChange(moment, list_records.FieldChange("Updated", {"marks": marks}),
                                                   saved.log[-1].source),) if marks != member.marks else ()
                self.assertEqual(saved.log[:-1], (*member.log, *changes))
                note = saved.log[-1].what
                assert isinstance(note, str)
                self.assertIn("removed", note.lower())
                self.assertIn(f"After item {source.number}", note)
                self.assertIn("part of", note)
                self.assertIn("Plan", note)
                if before.state is ItemState.DELIVERED:
                    result = readiness.readiness(saved, {before.number: before.state},
                                                 {saved.number: the_list.after_numbers(saved)},
                                                 saved.not_before, START, user_zone())
                    self.assertIsInstance(result, readiness.Ready)

    def test_make_plan_resumes_after_each_write(self) -> None:
        class Stopped(BaseException):
            """The process stopped after a durable List write."""

        save = the_list.save_item

        def convert(stop: int | Literal["queue"], *, queued: bool = False) -> tuple[list_records.ListItem, ...]:
            list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
            source = self.add("Improve the layout", changes={"item_type": ItemType.ENHANCEMENT})
            first = self.add("First result", changes={"item_type": ItemType.BUG})
            second = self.add("Second result", changes={"item_type": ItemType.BUG})
            if queued:
                _ = the_list.queue_item(MORTY.id, source.id, top=False, source="nate")
                self.assertEqual(queue_order.read(RUNNER.id), (source.id,))
            numbers = (second.number, first.number)
            writes: list[tuple[int, ItemState]] = []

            def save_then_stop(store: record_store.NumberedRecords, item: list_records.ListItem, *,
                               previous_producer: staff.StaffId | None = None) -> None:
                save(store, item, previous_producer=previous_producer)
                writes.append((item.number, item.state))
                if len(writes) == stop:
                    raise Stopped

            converted_at = START + timedelta(minutes=10)
            with (patch.object(the_list, "save_item", save_then_stop),
                  patch.object(the_list, "now", return_value=converted_at)):
                if stop == "queue":
                    with patch.object(queue_order, "write", side_effect=Stopped), self.assertRaises(Stopped):
                        _ = the_list.make_plan(MORTY.id, source.id, numbers, "convert")
                    self.assertIs(list_records.load(MORTY.id, source.id).state, ItemState.NEW)
                    self.assertEqual(queue_order.read(RUNNER.id), (source.id,))
                elif stop:
                    with self.assertRaises(Stopped):
                        _ = the_list.make_plan(MORTY.id, source.id, numbers, "convert")
                    partial = list_records.load(MORTY.id, source.id)
                    self.assertIs(partial.state, ItemState.NEW if stop < 4 else ItemState.QUEUED)
                plan = the_list.make_plan(MORTY.id, source.id, numbers, "convert")
            self.assertEqual(writes, [(source.number, ItemState.NEW), (second.number, ItemState.NEW),
                                      (first.number, ItemState.NEW), (source.number, ItemState.QUEUED)])
            self.assertEqual(plan, list_records.load(MORTY.id, source.id))
            self.assertEqual(plan.state_entered, converted_at)
            return tuple(list_records.load(MORTY.id, item.id) for item in (source, first, second))

        expected = convert(0)
        for stop in range(1, 5):
            with (self.subTest(stop=stop),
                  patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / f"stop-{stop}")})):
                self.assertEqual(convert(stop), expected)

        with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / "queued")}):
            complete = convert(0, queued=True)
            self.assertEqual(queue_order.read(RUNNER.id), ())
            order = queue_order.path(RUNNER.id).read_bytes()
        with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / "queue-stop")}):
            self.assertEqual(convert("queue", queued=True), complete)
            self.assertEqual(queue_order.path(RUNNER.id).read_bytes(), order)

    def test_make_plan_retry_after_another_edit(self) -> None:
        class Stopped(BaseException):
            """The first member now names the Plan."""

        save = the_list.save_item
        for edit in ("queue", "bug", "reopen"):
            with (self.subTest(edit=edit),
                  patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / edit)})):
                list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
                source = self.add("Improve the page", changes={"item_type": ItemType.ENHANCEMENT})
                first = self.add("First result", changes={"item_type": ItemType.BUG})
                second = self.add("Second result", changes={"item_type": ItemType.BUG})
                numbers = (first.number, second.number)

                def stop_after_member(store: record_store.NumberedRecords, item: list_records.ListItem, *,
                                      previous_producer: staff.StaffId | None = None) -> None:
                    save(store, item, previous_producer=previous_producer)
                    if item.number == first.number:
                        raise Stopped

                def records() -> tuple[list_records.ListItem, ...]:
                    return tuple(list_records.load(MORTY.id, item.id) for item in (source, first, second))

                if edit == "reopen":
                    _ = the_list.make_plan(MORTY.id, source.id, numbers, "convert")
                    _ = the_list.close(MORTY.id, source.id, "Complete.", source="nate")
                    _ = the_list.reopen(MORTY.id, source.id, source="nate")
                else:
                    with patch.object(the_list, "save_item", stop_after_member), self.assertRaises(Stopped):
                        _ = the_list.make_plan(MORTY.id, source.id, numbers, "convert")
                    if edit == "queue":
                        _ = the_list.queue_item(MORTY.id, source.id, top=False, source="nate")
                    else:
                        _ = the_list.update(MORTY.id, source.id, {"item_type": ItemType.BUG}, source="nate")
                before = records()
                retry = the_list.make_plan(MORTY.id, source.id, numbers, "convert")
                if edit == "queue":
                    self.assertEqual(records()[1:], (replace(first, part_of=source.number),
                                                     replace(second, part_of=source.number)))
                    self.assertIs(retry.state, ItemState.QUEUED)
                else:
                    self.assertEqual(retry, before[0])
                    self.assertEqual(records(), before)

    def test_every_new_item_gets_a_type(self) -> None:
        picked: the_list.ItemChanges = {"item_type": list_records.ItemType.TASK}
        none: the_list.ItemChanges = {}
        cases = (("Bug: the page is slow", none, list_records.ItemType.BUG),
                 ("Why is the gate slow", none, list_records.ItemType.INVESTIGATION),
                 ("A wider box", none, list_records.ItemType.ENHANCEMENT),
                 ("Bug: picked by its producer", picked, list_records.ItemType.TASK))
        for title, changes, expected in cases:
            with self.subTest(title=title):
                item = self.add(title, changes=changes)
                path = list_records.folder(MORTY.id) / f"{item.id}.md"
                self.assertIs(item.item_type, expected)
                self.assertIn(f'item_type: "{expected.value}"\n', path.read_text())
                self.assertIs(list_records.load(MORTY.id, item.id).item_type, expected)
        for kind, expected in list_records.TYPE_BY_REPORT.items():
            with self.subTest(report=kind):
                report = list_records.ListReport(kind, f"sdlc/{kind.value}", "Check the change.")
                destination = the_list.file_report(MORTY.id, report, "Check the change", owner=RUNNER.id,
                                                   producer=MORTY.id, unit="", source="nate")
                self.assertIs(list_records.item_type(list_records.load(destination.keeper, f"L{destination.number}")), expected)

    def test_cli_add_needs_a_type_and_update_sets_one(self) -> None:
        before = the_list.records(MORTY.id)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            _ = self.command("add", "--title", "No type", "--owner", RUNNER.id, "--source", "nate")
        self.assertEqual(the_list.records(MORTY.id), before)
        code, output, _ = self.command("add", "--item-type", "Investigation", "--title", "Why is it slow",
                                       "--owner", RUNNER.id, "--source", "nate")
        self.assertEqual(code, 0)
        identity = output.strip()
        self.assertIs(list_records.load(MORTY.id, identity).item_type, list_records.ItemType.INVESTIGATION)
        self.assertEqual(self.command("update", "--id", identity, "--item-type", "Bug", "--source", "morty")[0], 0)
        self.assertIs(list_records.load(MORTY.id, identity).item_type, list_records.ItemType.BUG)

    def test_a_closed_item_takes_a_type_and_stays_closed(self) -> None:
        item = self.add("Bug: the page is slow")
        closed = the_list.close(MORTY.id, item.id, "The check passed.", source="morty")
        code, _, error = self.command("update", "--id", item.id, "--item-type", "Task", "--source", "morty")
        self.assertEqual((code, error), (0, ""))
        typed = list_records.load(MORTY.id, item.id)
        self.assertIs(typed.item_type, list_records.ItemType.TASK)
        self.assertIs(typed.state, list_records.ItemState.CLOSED)
        self.assertEqual((typed.closed, typed.unread_since), (closed.closed, closed.unread_since))
        code, _, error = self.command("update", "--id", item.id, "--item-type", "Bug", "--title", "New words",
                                      "--source", "morty")
        self.assertNotEqual(code, 0)
        self.assertIn("reopen the Closed item", error)
        with self.assertRaisesRegex(list_records.ListError, "reopen the Closed item"):
            _ = the_list.update(MORTY.id, item.id, {"title": "New words"}, source="morty")
        self.assertEqual(list_records.load(MORTY.id, item.id), typed)

    def test_likely_type_reads_the_title_then_the_commit_lead(self) -> None:
        cases = {
            ("Bug: the page is slow", ()): list_records.ItemType.BUG,
            ("Unstable test: test_merge fails", ()): list_records.ItemType.BUG,
            ("Should the queue keep its place?", ()): list_records.ItemType.QUESTION,
            ("Why is the gate slow", ()): list_records.ItemType.INVESTIGATION,
            ("Assess the context window", ()): list_records.ItemType.INVESTIGATION,
            ("Test folders no longer go into memory", ()): list_records.ItemType.BUG,
            ("Mockup of the Owner filter", ()): list_records.ItemType.PROPOSAL,
            ("nate checks the new page", ()): list_records.ItemType.TASK,
            ("Remove the old chip", ()): list_records.ItemType.TASK,
            ("Remove the old chip: the page no longer shows it", ()): list_records.ItemType.BUG,
            ("The page no longer shows the owner", ()): list_records.ItemType.BUG,
            ("A test fixture for the queue", ()): list_records.ItemType.ENHANCEMENT,
            ("The Studio row", ("fix(studio): keep the row",)): list_records.ItemType.BUG,
            ("The Studio row", ("checkpoint(l1): x", "feat(studio): a row")): list_records.ItemType.ENHANCEMENT,
            ("A wider box", ()): list_records.ItemType.ENHANCEMENT,
        }
        for (title, subjects), expected in cases.items():
            with self.subTest(title=title, subjects=subjects):
                self.assertIs(the_list.likely_type(title, subjects), expected)

    def test_type_move_sets_the_likely_type_only_with_write(self) -> None:
        bug = self.old_record("Bug: the page is slow")
        enhancement = self.old_record("A wider box")
        typed = self.add("Bug: picked by its producer", changes={"item_type": list_records.ItemType.TASK})
        proposal = self.old_record("Plan the year")
        before = {entry.name: entry.read_bytes() for entry in list_records.folder(MORTY.id).iterdir()}
        expected = (
            "{heading}",
            "Bug: 1",
            "  L1 (morty) Bug: the page is slow",
            "Enhancement: 1",
            "  L2 (morty) A wider box",
            "Proposal: 1",
            "  L4 (morty) Plan the year",
        )
        dry = "\n".join(expected).format(heading="Item type move: 3 items change. Dry run: no record changes.")
        self.assertEqual(self.command("type-move"), (0, dry + "\n", ""))
        self.assertEqual({entry.name: entry.read_bytes() for entry in list_records.folder(MORTY.id).iterdir()}, before)
        written = "\n".join(expected).format(heading="Item type move: 3 items changed.")
        self.assertEqual(self.command("type-move", "--write"), (0, written + "\n", ""))
        self.assertEqual([list_records.load(MORTY.id, item.id).item_type for item in (bug, enhancement, typed, proposal)],
                         [list_records.ItemType.BUG, list_records.ItemType.ENHANCEMENT, list_records.ItemType.TASK,
                          list_records.ItemType.PROPOSAL])
        self.assertEqual(list_records.load(MORTY.id, bug.id).unread_since, bug.unread_since)
        self.assertEqual(self.command("type-move")[1].splitlines()[0],
                         "Item type move: 0 items change. Dry run: no record changes.")

    def test_mark_move_restores_old_states_and_keeps_reads_the_same(self) -> None:
        states = list_records.ItemState
        cases = (
            ("Waiting for nate", states.NEW, states.NEW, "Needs me", False),
            ("Paused", states.QUEUED, states.QUEUED, "Paused", False),
            ("Blocked", states.WORKING, states.WORKING, "Blocked", False),
            ("Blocked", states.NEW, states.WORKING, "Blocked", False),
            ("Answered", states.QUEUED, states.QUEUED, "New answer", False),
            ("Answered", states.NEW, states.NEW, "", True),
        )
        store = record_store.NumberedRecords(MORTY.id, "list", "L", "list item", list_records.ListError)
        expected: dict[str, tuple[str, list_records.ItemState, set[str]]] = {}
        for old_state, prior, restored, mark, answer_read in cases:
            item = self.add(f"Old {old_state} from {prior}", changes={"state": list_records.ItemState.NEW})
            if prior is states.QUEUED:
                item = the_list.queue_item(MORTY.id, item.id, top=False, source="nate")
            if prior is states.WORKING:
                item = the_list.update(MORTY.id, item.id, {"state": prior}, source="morty")
            if old_state == "Answered":
                status = change_page.DeliveryStatus(self.root / "reviews")
                _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("old", "question", "Ready?"), status)
                self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "Yes.")[0], 0)
                if answer_read:
                    _ = the_list.mark_read(MORTY.id, item.id, source="nate")
            fields, body = store.read(item.id)
            fields["state"] = old_state
            _ = fields.pop("marks", None)
            if old_state == "Blocked" and prior is states.NEW:
                self.assertIn('"state": "New"', body)
                body = body.replace('"state": "New"', '"state": "Blocked"', 1)
            else:
                entry = {"time": START.isoformat(), "source": "morty", "action": "Updated",
                         "fields": {"state": old_state}}
                body = body.rstrip() + "\n- " + json.dumps(entry) + "\n"
            store.write(item.id, fields, body)
            expected[item.id] = old_state, restored, {mark} if mark else set()

        plain = self.add("Unchanged item")

        def files() -> dict[str, bytes]:
            return {path.name: path.read_bytes() for path in list_records.folder(MORTY.id).glob("L*.md")}

        before = files()
        status, report, errors = self.command("mark-move")
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(files(), before)
        before_move: dict[str, list_records.ListItem] = {}
        for identity, (old_state, new_state, marks) in expected.items():
            with self.subTest(identity=identity):
                row, = (line for line in report.splitlines() if re.search(rf"\b{identity}\b", line))
                self.assertIn(old_state, row)
                self.assertIn(new_state.value, row)
                for mark in marks:
                    self.assertIn(mark, row)
                item = list_records.load(MORTY.id, identity)
                self.assertEqual((item.state, item.marks), (new_state, marks))
                before_move[identity] = item
        self.assertEqual(files(), before)

        self.assertEqual(self.command("mark-move", "--write")[0], 0)
        after = files()
        self.assertEqual({name for name in before if before[name] != after[name]},
                         {f"{identity}.md" for identity in expected})
        self.assertEqual(list_records.load(MORTY.id, plain.id), plain)
        for identity, old_read in before_move.items():
            with self.subTest(identity=identity):
                fields, _ = store.read(identity)
                self.assertEqual(fields["state"], old_read.state.value)
                self.assertEqual(list_records.load(MORTY.id, identity).marks, old_read.marks)
                self.assertEqual(list_records.load(MORTY.id, identity).needs_me_sentence, old_read.needs_me_sentence)
        status, report, errors = self.command("mark-move", "--write")
        self.assertEqual((status, errors), (0, ""))
        self.assertIn("unchanged", report.lower())
        self.assertEqual(files(), after)

    def test_needs_me_sentence_saves_reloads_and_logs(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        self.assertNotIn("needs_me_sentence", path.read_text())
        sentence = "Name the tags you want: speed, list page."
        changed = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                                                      "needs_me_sentence": sentence}, source="morty")
        loaded = list_records.load(MORTY.id, item.id)
        self.assertEqual((loaded.state, loaded.marks, loaded.needs_me_sentence), (item.state, {list_records.ItemMark.NEEDS_ME}, sentence))
        self.assertEqual(loaded, changed)
        cleared = the_list.update(MORTY.id, item.id, {"marks": list_records.NO_ITEM_MARKS},
                                  source="morty")
        self.assertEqual(list_records.load(MORTY.id, item.id), cleared)
        self.assertNotIn("needs_me_sentence", path.read_text().split("\n---\n", 1)[0])
        with self.assertRaisesRegex(list_records.ListError, "Needs me sentence must have one nonempty line"):
            _ = the_list.update(MORTY.id, item.id, {"needs_me_sentence": "Two\nlines"}, source="morty")

    def test_model_move_dry_run_lists_each_change_and_writes_nothing(self) -> None:
        waiting = self.add("Choose tags")
        path = list_records.folder(MORTY.id) / f"{waiting.id}.md"
        _ = path.write_text(path.read_text().replace(f'state: {json.dumps(waiting.state.value)}\n',
                                                     'state: "Waiting for nate"\n', 1))
        _ = self.add("Build it", changes={"state": list_records.ItemState.WORKING})
        _ = self.add("Ship it", changes={"state": list_records.ItemState.WORKING, "eta": START + timedelta(days=1)})
        _ = self.add("Wait", changes={"marks": frozenset({list_records.ItemMark.BLOCKED})})
        tagged = self.add("Tagged")
        _ = the_list.add_tag(MORTY.id, tagged.id, list_records.Tag("speed"), source="nate")
        # No ETA yet meets the Working rule, so the move omits this item.
        _ = self.add("Show the mockup", changes={"state": list_records.ItemState.WORKING,
                                                 "eta": list_records.EtaStatus.NO_ETA_YET})
        before = {entry.name: entry.read_bytes() for entry in list_records.folder(MORTY.id).iterdir()}
        self.assertEqual(self.command("model-move"), (0, "\n".join((
            "Item model move: dry run. No record changes.",
            "State renames:",
            "  Waiting for nate -> New: 1",
            "Needs me without a sentence (item 912 gives them): 1",
            "  L1 (morty) Choose tags",
            "Working without an owner or an ETA (its producer moves it to New, Blocked or Paused): 1",
            "  L2 (morty) Build it",
            "Blocked without item numbers: 1",
            "  L4 (morty) Wait",
            "Efficiency without the tag efficiency: 0",
            "Tags that go away: 1",
            "  L5 (morty) Tagged [speed]",
        )) + "\n", ""))
        self.assertEqual({entry.name: entry.read_bytes() for entry in list_records.folder(MORTY.id).iterdir()}, before)

    def test_eta_move_keeps_marks_and_log_history_and_groups_requests_by_owner(self) -> None:
        store = record_store.NumberedRecords(MORTY.id, "list", "L", "List item", list_records.ListError)

        def legacy_record(title: str, old: str, marks: frozenset[list_records.ItemMark], owner: list_records.ItemOwner,
                          state: list_records.ItemState) -> tuple[list_records.ListItem, str, str]:
            item = the_list.add(MORTY.id, title, owner=owner, source="nate",
                                changes={"eta": list_records.EtaStatus.NO_ETA_YET, "marks": marks})
            if state is list_records.ItemState.CLOSED:
                item = the_list.close(MORTY.id, item.id, "Done.", source="nate")
            elif state is list_records.ItemState.QUEUED:
                item = the_list.queue_item(MORTY.id, item.id, top=False, source="nate")
            else:
                item = the_list.update(MORTY.id, item.id, {"state": state}, source="nate")
            fields, body = store.read(item.id)
            body = body.replace('"value": "No ETA yet"', f'"value": "{old}"')
            fields["eta"] = old
            if old == "Paused":
                fields["eta_kind"] = "text"
                body = body.replace('"value": "Paused", "kind": "time or status"',
                                    '"value": "Paused", "kind": "text"')
            store.write(item.id, fields, body)
            expected = list_records.EtaStatus(old) if old in list_records.EtaStatus else list_records.EtaStatus.NO_ETA_YET
            self.assertIs(list_records.load(MORTY.id, item.id).eta, expected)
            return item, old, body

        def request_line(identity: str, title: str, keeper: staff.StaffId = MORTY.id) -> str:
            label = identity if keeper == MORTY.id else f"{keeper}/{identity}"
            return (f"{label} {title}\n`~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py "
                    + f'start {identity} --keeper {keeper} --eta "<Mon D HH:MM ZONE>"`')

        records = [legacy_record(title, old, marks, owner, state) for title, old, marks, owner, state in (
            ("Ask or estimate", "Waiting for nate", list_records.NO_ITEM_MARKS, RUNNER.id, list_records.ItemState.WORKING),
            ("Needs words", "Waiting for nate", frozenset({list_records.ItemMark.NEEDS_ME}), RUNNER.id, list_records.ItemState.WORKING),
            ("Set aside", "Paused", frozenset({list_records.ItemMark.PAUSED}), RUNNER.id, list_records.ItemState.WORKING),
            ("Another owner's work", "No time yet", list_records.NO_ITEM_MARKS, OWNER.id, list_records.ItemState.WORKING),
            ("Closed work", "Paused", list_records.NO_ITEM_MARKS, RUNNER.id, list_records.ItemState.CLOSED),
            ("New work", "No time yet", list_records.NO_ITEM_MARKS, RUNNER.id, list_records.ItemState.NEW),
            ("Queued work", "Waiting for nate", list_records.NO_ITEM_MARKS, RUNNER.id, list_records.ItemState.QUEUED),
        )]

        unchanged = self.add("An ETA already exists", changes={"eta": START})
        copy_list_item("L4", source_keeper=MORTY.id, destination_keeper=BOB.id)
        legacy_path = list_records.folder(BOB.id) / "L4.md"
        legacy_before = legacy_path.read_bytes()
        before = {path.name: path.read_bytes() for path in store.folder().glob("L*.md")}
        dry_code, dry, errors = self.command("eta-move")
        self.assertEqual((dry_code, errors, self.notices), (0, "", []))
        self.assertEqual(legacy_path.read_bytes(), legacy_before)
        self.assertEqual({path.name: path.read_bytes() for path in store.folder().glob("L*.md")}, before)
        self.assertEqual(dry.count("Request for "), 2)
        self.assertIn("L1  Waiting for nate -> No ETA yet", dry)
        self.assertNotIn("Closed work", dry)
        code, written, errors = self.command("eta-move", "--write")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(dry.splitlines()[1:], written.splitlines()[1:])
        for item, old, body in records:
            with self.subTest(identity=item.id, old=old):
                fields, stored = store.read(item.id)
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(saved.marks, item.marks)
                if item.state is list_records.ItemState.CLOSED:
                    self.assertEqual((fields["eta"], stored), (old, body))
                else:
                    self.assertEqual(fields["eta"], "No ETA yet")
                    self.assertEqual(stored.splitlines()[:-1], body.splitlines())
                    entry = saved.log[-1]
                    self.assertEqual(entry.source, "List 2233 ETA move")
                    self.assertEqual(entry.what, list_records.FieldChange("Updated", {"eta": list_records.EtaStatus.NO_ETA_YET}))
        self.assertEqual(list_records.load(MORTY.id, unchanged.id), unchanged)
        self.assertIn(b'eta: "No ETA yet"\n', legacy_path.read_bytes())
        self.assertEqual(self.notices, [
            (RUNNER.id, "name an ETA\n" + request_line("L2", "Needs words") + "\n"
             + "this item said Waiting for nate: if it waits for a word of nate, "
             + "file the question on the item; if not, name an ETA\n" + request_line("L1", "Ask or estimate")),
            (OWNER.id, "name an ETA\n" + request_line("L4", "Another owner's work") + "\n"
             + request_line("L4", "Another owner's work", BOB.id)),
        ])
        _, _, *args = shlex.split(self.notices[0][1].split("`")[1].replace("<Mon D HH:MM ZONE>", "Nov 20 12:30 EST"))
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session}):
            self.assertEqual(self.command(*args), (0, "L2 Working\n", ""))
        self.assertEqual(list_records.load(MORTY.id, "L2").eta, datetime(2026, 11, 20, 17, 30, tzinfo=UTC))
        self.assertEqual(self.command("eta-move", "--write"), (0, "ETA move.\nunchanged\n", ""))
        self.assertEqual(len(self.notices), 2)

        for scenario, old, failed_send in (
            ("retry after a failed send", "Waiting for nate", True),
            ("keep the retired ETA through a routine update", "Paused", False),
        ):
            with self.subTest(scenario=scenario):
                self.notices.clear()
                item, _, _ = legacy_record(scenario, old, list_records.NO_ITEM_MARKS, RUNNER.id, list_records.ItemState.WORKING)
                companion, _, _ = legacy_record("Set a date", "No time yet", list_records.NO_ITEM_MARKS,
                                                RUNNER.id, list_records.ItemState.WORKING)
                first_request = ""
                if failed_send:
                    with patch.object(the_list, "_send_assignment_notice", side_effect=OSError("offline")):
                        code, first, errors = self.command("eta-move", "--write")
                    self.assertEqual(code, 1)
                    self.assertIn("failed. offline", errors)
                    self.assertIn(f"{item.id}  {old} -> No ETA yet", first)
                    self.assertEqual(store.read(item.id)[0]["eta"], "No ETA yet")
                    self.assertEqual(store.read(companion.id)[0]["eta"], "No ETA yet")
                    self.assertEqual(self.notices, [])
                    first_request = first.partition("\nRequest for ")[2]
                self.assertEqual(self.command("update", "--id", item.id, "--source", "nate", "--latest-status",
                                              "Checked."), (0, "", ""))
                self.assertIs(list_records.load(MORTY.id, item.id).eta, list_records.EtaStatus.NO_ETA_YET)
                if not failed_send:
                    fields, _ = store.read(item.id)
                    self.assertEqual((fields["eta"], fields["eta_kind"]), (old, "text"))
                code, output, errors = self.command("eta-move", "--write")
                self.assertEqual((code, errors), (0, ""))
                if failed_send:
                    self.assertIn("unchanged\n", output)
                    self.assertEqual(output.partition("\nRequest for ")[2], first_request)
                    self.assertEqual(self.notices, [
                        (RUNNER.id, "name an ETA\n" + request_line(companion.id, "Set a date") + "\n"
                         + "this item said Waiting for nate: if it waits for a word of nate, "
                         + "file the question on the item; if not, name an ETA\n" + request_line(item.id, scenario)),
                    ])
                else:
                    self.assertIn(f"{item.id}  {old} -> No ETA yet", output)
                    self.assertEqual(self.notices, [(RUNNER.id, "name an ETA\n" + request_line(item.id, scenario)
                                                    + "\n" + request_line(companion.id, "Set a date"))])
                self.assertEqual(store.read(item.id)[0]["eta"], "No ETA yet")
                self.assertEqual(self.command("eta-move", "--write"), (0, "ETA move.\nunchanged\n", ""))
                self.assertEqual(len(self.notices), 1)

        for command in ("start", "update"):
            with self.subTest(explicit_eta=command):
                item, old, _ = legacy_record(command, "Paused", list_records.NO_ITEM_MARKS, RUNNER.id,
                                             list_records.ItemState.WORKING)
                self.assertEqual(store.read(item.id)[0]["eta"], old)
                if command == "start":
                    options, output = (item.id,), f"{item.id} Working\n"
                else:
                    options, output = ("--id", item.id, "--source", "nate"), ""
                self.assertEqual(self.command(command, *options, "--eta", "No ETA yet"),
                                 (0, output, ""))
                fields, _ = store.read(item.id)
                self.assertEqual((fields["eta"], fields["eta_kind"]), ("No ETA yet", "time or status"))
                saved = list_records.load(MORTY.id, item.id)
                change = saved.log[-1].what
                assert isinstance(change, list_records.FieldChange)
                self.assertEqual(change.fields.get("eta"), list_records.EtaStatus.NO_ETA_YET)

        deferred: tuple[tuple[list_records.ItemOwner, str, send_result.Outcome], ...] = (
            (list_records.UnassignedOwner.NOT_RECORDED, "Not asked", "queued"),
            (list_records.UnassignedOwner.NATE, "Pending", "held"),
            (staff.StaffId("11111111-1111-4111-8111-111111111111"), "Delivered", "pending"),
        )
        for owner, old, result in deferred:
            with self.subTest(owner=owner, result=result):
                item, _, _ = legacy_record("Producer fallback", old, list_records.NO_ITEM_MARKS, owner,
                                            list_records.ItemState.WORKING)
                response = subprocess.CompletedProcess([], send_result.EXIT[result], f"{result.upper()}: kept\n", "")
                _ = self.send_patch.stop()
                try:
                    with patch.object(subprocess, "run", return_value=response) as send:
                        code, written, errors = self.command("eta-move", "--write")
                        self.assertEqual((code, errors), (0, ""))
                        self.assertIn(f"Request for {MORTY.name}", written)
                        self.assertIn(f"start {item.id} --keeper {MORTY.id}", written)
                        self.assertEqual(self.command("eta-move", "--write"), (0, "ETA move.\nunchanged\n", ""))
                        send.assert_called_once()
                        command = cast(list[str], send.call_args.args[0])
                        self.assertEqual(command[command.index("--to") + 1], MORTY.id)
                finally:
                    _ = self.send_patch.start()
                fields, _ = store.read(item.id)
                self.assertEqual(fields["eta"], "No ETA yet")
                self.assertNotIn("eta_move_request", fields)

        for state, projected, old, sends in (
            ("Needs me", list_records.ItemState.WORKING, "Not asked", True),
            ("Waiting for nate", list_records.ItemState.WORKING, "Pending", True),
            ("Blocked", list_records.ItemState.WORKING, "Delivered", True),
            ("Paused", list_records.ItemState.WORKING, "Not asked", False),
            ("Needs me", list_records.ItemState.NEW, "Not asked", False),
        ):
            with self.subTest(legacy_state=state, projected=projected, eta=old):
                item, _, _ = legacy_record("Legacy wait state", old, list_records.NO_ITEM_MARKS, RUNNER.id, projected)
                fields, body = store.read(item.id)
                store.write(item.id, {**fields, "state": state}, body)
                before = list_records.load(MORTY.id, item.id)
                self.assertIs(before.state, projected)
                self.notices.clear()
                code, output, errors = self.command("eta-move", "--write")
                self.assertEqual((code, errors), (0, ""))
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual((saved.state, saved.marks), (before.state, before.marks))
                if projected is list_records.ItemState.WORKING:
                    self.assertIn(f"{item.id}  {old} -> No ETA yet", output)
                    self.assertIs(saved.eta, list_records.EtaStatus.NO_ETA_YET)
                else:
                    self.assertEqual(saved, before)
                self.assertEqual(self.notices, [(RUNNER.id, "name an ETA\n" + request_line(item.id, item.title))]
                                 if sends else [])

        missing = staff.StaffId("22222222-2222-4222-8222-222222222222")
        item, _, _ = legacy_record("Missing recipient", "Not asked", list_records.NO_ITEM_MARKS,
                                    missing, list_records.ItemState.WORKING)
        fields, body = store.read(item.id)
        store.write(item.id, {**fields, "producer": missing}, body)
        reachable, _, _ = legacy_record("Reachable recipient", "Pending", list_records.NO_ITEM_MARKS,
                                         RUNNER.id, list_records.ItemState.WORKING)
        self.notices.clear()
        for first_write in (True, False):
            with self.subTest(first_write=first_write):
                code, output, errors = self.command("eta-move", "--write")
                self.assertEqual(code, 0)
                self.assertIn(f"ETA move request for {missing} remains pending.", errors)
                self.assertIn(request_line(item.id, item.title), output)
                fields, body = store.read(item.id)
                self.assertEqual((fields["eta"], fields["eta_move_request"]),
                                 ("No ETA yet", list_records.EtaMoveRequest.NAME_ETA))
                if not first_write:
                    self.assertIn("unchanged\n", output)
                self.assertEqual(self.notices, [(RUNNER.id, "name an ETA\n" + request_line(reachable.id, reachable.title))])
        store.write(item.id, {**fields, "producer": MORTY.id}, body)
        code, _, errors = self.command("eta-move", "--write")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(self.notices[-1], (MORTY.id, "name an ETA\n" + request_line(item.id, item.title)))
        self.assertNotIn("eta_move_request", store.read(item.id)[0])

        bad, _, body = legacy_record("Unreadable ETA", "No time yet", list_records.NO_ITEM_MARKS, RUNNER.id,
                                     list_records.ItemState.WORKING)
        later, _, _ = legacy_record("Readable ETA", "No time yet", list_records.NO_ITEM_MARKS, RUNNER.id,
                                    list_records.ItemState.WORKING)
        fields, _ = store.read(bad.id)
        fields["eta_kind"] = "invalid"
        store.write(bad.id, fields, body)
        code, output, errors = self.command("eta-move", "--write")
        self.assertEqual(code, 1)
        self.assertIn(f"ETA move skipped {MORTY.id}/{bad.id}", errors)
        self.assertIn(f"{later.id}  No time yet -> No ETA yet", output)
        self.assertEqual(store.read(later.id)[0]["eta"], "No ETA yet")

    def test_state_commands_follow_the_item_model(self) -> None:
        item = self.add()
        sentence = "Choose the tag names."

        def refused(words: str, *options: str) -> None:
            self.assertEqual(self.command("update", "--id", item.id, *options, "--source", "nate"),
                             (1, "", f"the_list: {words}\n"))

        refused(the_list.WORKING_FIELDS, "--state", "Working")
        self.assertEqual(self.command("add", "--item-type", "Task", "--title", "Start", "--owner", RUNNER.id,
                                      "--state", "Working", "--source", "nate"),
                         (1, "", f"the_list: {the_list.WORKING_FIELDS}\n"))
        self.assertEqual(self.command("update", "--id", item.id, "--state", "Working", "--eta", "Nov 20",
                                      "--source", "nate"), (0, "", ""))
        refused(the_list.WORKING_FIELDS, "--eta", "Delivered")
        refused(the_list.WORKING_FIELDS, "--eta", "Delivered", "--mark", "Needs me",
                "--needs-me-sentence", sentence)
        self.assertEqual(self.command("update", "--id", item.id, "--eta", "No ETA yet", "--source", "nate"),
                         (0, "", ""))
        self.assertIs(list_records.load(MORTY.id, item.id).eta, list_records.EtaStatus.NO_ETA_YET)
        before = list_records.load(MORTY.id, item.id)
        for command in (("update", "--id", item.id),
                        ("add", "--item-type", "Task", "--title", "Wait", "--owner", RUNNER.id)):
            for word in ("Needs me", "Blocked", "Paused", "New answer"):
                with self.subTest(command=command[0], word=word):
                    output, errors = io.StringIO(), io.StringIO()
                    with redirect_stdout(output), redirect_stderr(errors), self.assertRaises(SystemExit) as refused_state:
                        _ = the_list.main([*command, "--state", word, "--source", "nate"])
                    self.assertEqual(refused_state.exception.code, 2)
                    self.assertEqual(output.getvalue(), "")
                    lines = errors.getvalue().splitlines()
                    self.assertTrue(lines, "The parser returned no diagnostic.")
                    self.assertIn(f'--mark "{word}"', lines[-1])
        refused(the_list.NEEDS_ME_SENTENCE, "--mark", "Needs me")
        refused(the_list.BLOCKED_NUMBERS, "--mark", "Blocked")
        self.assertEqual(list_records.load(MORTY.id, item.id), before)
        self.assertEqual(self.command("update", "--id", item.id, "--mark", "Needs me", "--needs-me-sentence",
                                      sentence, "--source", "nate"), (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).needs_me_sentence, sentence)
        refused(the_list.NEEDS_ME_SENTENCE, "--needs-me-sentence", "")
        self.assertEqual(self.command("update", "--id", item.id, "--clear-mark", "Needs me", "--source", "nate"),
                         (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).needs_me_sentence, "")
        refused(the_list.NEEDS_ME_SENTENCE, "--mark", "Needs me")

        for mark, options in (("Needs me", ("--needs-me-sentence", sentence)),
                              ("Blocked", ("--blocked-by", f"{item.id}:shipped")),
                              ("Paused", ())):
            with self.subTest(mark=mark):
                code, output, errors = self.command("add", "--item-type", "Task", "--title", "Wait",
                    "--owner", "Not recorded", "--state", "Working", "--mark", mark, *options, "--source", "nate")
                self.assertEqual((code, errors), (0, ""))
                identity = output.strip()
                saved = list_records.load(MORTY.id, identity)
                self.assertIs(saved.eta, list_records.EtaStatus.NO_ETA_YET)
                added = saved.log[0].what
                assert isinstance(added, list_records.FieldChange)
                self.assertIs(added.fields.get("eta"), list_records.EtaStatus.NO_ETA_YET)
                self.assertEqual(self.command("update", "--id", identity, "--eta", "Dec 5",
                                              "--source", "nate"), (0, "", ""))
                saved = list_records.load(MORTY.id, identity)
                self.assertEqual((saved.owner, saved.eta), (list_records.UnassignedOwner.NOT_RECORDED, date(2026, 12, 5)))
                self.assertEqual(self.command("update", "--id", identity, "--eta", "Delivered", "--source", "nate"),
                                 (1, "", f"the_list: {the_list.WORKING_FIELDS}\n"))
                self.assertEqual(list_records.load(MORTY.id, identity), saved)

        for final_state in (list_records.ItemState.DELIVERED, list_records.ItemState.CLOSED):
            with self.subTest(final_state=final_state):
                finished = self.add(changes={"state": list_records.ItemState.WORKING, "eta": before.eta})
                for mark in ("Paused", "New answer", "Blocked", "Needs me"):
                    fields = {"Blocked": ("--blocked-by", f"{item.id}:shipped"),
                              "Needs me": ("--needs-me-sentence", sentence)}.get(mark, ())
                    self.assertEqual(self.command("update", "--id", finished.id, "--mark", mark, *fields,
                                                  "--source", "nate"), (0, "", ""))
                marked = list_records.load(MORTY.id, finished.id)
                self.assertEqual(marked.marks, set(list_records.OFFERED_MARKS))
                all_marks = marked.marks | {list_records.ItemMark.WAITING_ON_QUESTION}
                the_list.save_item(list_records.item_store(MORTY.id), replace(marked, marks=all_marks))
                self.assertEqual(set(list_records.load(MORTY.id, finished.id).marks), set(list_records.ItemMark))
                if final_state is list_records.ItemState.CLOSED:
                    result = self.command("close", "--id", finished.id, "--source", "nate", "--words", "Done.")
                else:
                    result = self.command("deliver", "--id", finished.id, "--source", "nate",
                                          "--how", "Open the page.", "--where", "The console.",
                                          "--proof", "Nate opened the page.")
                output = f"{finished.id} Delivered\n" if final_state is list_records.ItemState.DELIVERED else ""
                self.assertEqual(result, (0, output, ""))
                saved = list_records.load(MORTY.id, finished.id)
                self.assertEqual((saved.state, saved.marks, saved.needs_me_sentence), (final_state, set(), ""))
                result, output, errors = self.command("update", "--id", finished.id, "--mark", "Paused",
                                                       "--source", "nate")
                self.assertNotEqual(result, 0)
                self.assertEqual(output, "")
                self.assertIn("Only a New, Queued or Working item can have a mark.", errors)
                self.assertEqual(list_records.load(MORTY.id, finished.id), saved)

    def test_filing_a_working_report_saves_no_eta_yet(self) -> None:
        state = list_records.ItemState.WORKING
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "sdlc/C1", "Check the change.")
        destination = the_list.file_report(MORTY.id, report, "Check the change", owner=RUNNER.id, producer=MORTY.id,
                                           unit="", source="nate", state=state)
        filed = list_records.load(destination.keeper, f"L{destination.number}")
        self.assertEqual((filed.state, filed.eta), (state, list_records.EtaStatus.NO_ETA_YET))

        report = replace(report, evidence_key="sdlc/C2")
        linked = self.add(changes={"state": list_records.ItemState.DELIVERED, "eta": list_records.EtaStatus.DELIVERED})
        _ = the_list.link(MORTY.id, linked.id, (report.evidence_key,), source="morty")
        destination = the_list.file_report(MORTY.id, report, linked.title, owner=RUNNER.id, producer=MORTY.id,
                                           unit="", source="nate")
        self.assertEqual(destination, list_destination.ListDestination(MORTY.id, linked.number))
        filed = list_records.load(MORTY.id, linked.id)
        self.assertEqual((filed.state, filed.eta), (state, list_records.EtaStatus.NO_ETA_YET))

        legacy = self.old_record(changes={"state": state})
        report = replace(report, evidence_key="sdlc/C3")
        _ = the_list.link(MORTY.id, legacy.id, (report.evidence_key,), source="morty")
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        filed_at = START + timedelta(hours=1)
        with patch.object(the_list, "now", return_value=filed_at):
            _ = the_list.file_report(MORTY.id, report, legacy.title, owner=RUNNER.id, producer=MORTY.id,
                                     unit="", source="runner")
        typed = list_records.load(MORTY.id, legacy.id)
        self.assertEqual([(entry.time, entry.source, entry.what.started, entry.what.step)
                          for entry in typed.log if isinstance(entry.what, StepStarted)],
                         [(filed_at, "runner", filed_at, WorkStep.WRITING)])

    def test_a_working_report_item_follows_the_item_model(self) -> None:
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "sdlc/C1", "Check the change.")
        destination = the_list.file_report(MORTY.id, report, "Check the change", owner=RUNNER.id, producer=MORTY.id,
                                           unit="", source="nate")
        identity = f"L{destination.number}"
        sentence = "Choose a mockup."

        def update(*options: str) -> tuple[int, str, str]:
            return self.command("update", "--id", identity, *options, "--source", "nate")

        self.assertEqual(update("--state", "Delivered", "--next-step", "Try it."),
                         (1, "", f"the_list: {the_list.REPORT_DELIVERED_FROM_WORKING}\n"))
        self.assertEqual(update("--state", "Working", "--eta", "No ETA yet"), (0, "", ""))
        self.assertEqual(update("--mark", "Needs me", "--needs-me-sentence", sentence), (0, "", ""))
        self.assertEqual(update("--mark", "Paused"), (0, "", ""))
        marked = list_records.load(destination.keeper, identity)
        self.assertEqual((marked.state, marked.marks),
                         (list_records.ItemState.WORKING, {list_records.ItemMark.NEEDS_ME, list_records.ItemMark.PAUSED}))
        self.assertEqual(self.command("deliver", "--id", identity, "--source", "nate",
                                      "--how", "Open the page.", "--where", "The console.",
                                      "--proof", "Nate opened the page."), (0, f"{identity} Delivered\n", ""))
        saved = list_records.load(destination.keeper, identity)
        self.assertEqual((saved.state, saved.marks), (list_records.ItemState.DELIVERED, set()))

    def test_load_reads_legacy_repaired_as_delivered_and_done_as_closed_at_its_update(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        stored = path.read_text()
        field = f'state: {json.dumps(item.state.value)}\n'
        _ = path.write_text(stored.replace(field, 'state: "Repaired"\n', 1))
        self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.DELIVERED)
        _ = path.write_text(stored.replace(field, 'state: "Done"\n', 1))
        done = list_records.load(MORTY.id, item.id)
        self.assertEqual((done.state, done.closed, done.closing_words),
                         (list_records.ItemState.CLOSED, item.updated, "Done"))

    def test_load_reads_a_legacy_closed_record_without_an_unread_update(self) -> None:
        item = self.add(changes={"latest_status": "The report is ready.", "next_step": "Review the report.",
                                 "evidence": "The page check passed.", "done_when": "The report closes."})
        self.close_with_legacy_question(item)
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        field = f'unread_since: {json.dumps(START.isoformat())}\n'
        stored = path.read_text().replace('unread_since: ""\n', field, 1)
        self.assertIn(field, stored)
        _ = path.write_text(stored)
        closed = list_records.load(MORTY.id, item.id)
        self.assertIs(closed.unread_since, list_records.NoTimestamp.UNSET)
        self.assertIs(the_list.unread_update(closed), list_records.NoUnreadUpdate.ABSENT)
        self.assertEqual(path.read_text(), stored)
        answered_at = START + timedelta(minutes=1)
        words = "The page check passed."
        with patch.object(the_list, "now", return_value=answered_at):
            self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", words),
                             (0, f"answered {item.id}\n", ""))
        saved = list_records.load(MORTY.id, item.id)
        self.assertIn(f'unread_since: {json.dumps(answered_at.isoformat())}\n', path.read_text())
        self.assertEqual(saved.log, (*closed.log, list_records.ItemChange(answered_at, list_records.QuestionAnswered("Q1"), "morty")))
        self.assertEqual(saved.updated, answered_at)
        answer = saved.questions[0].answer
        assert isinstance(answer, question_record.Answer)
        self.assertEqual(answer.text, words)
        self.assertEqual(saved.questions, (replace(closed.questions[0], answer=answer),))
        assert saved.conversation is not None
        question, reply = saved.conversation.messages
        self.assertEqual((question.local_question, question.words), ("Q1", closed.questions[0].words))
        self.assertEqual((reply.reply_to, reply.words, reply.time),
                         (question.id, words, datetime.fromisoformat(answer.answered_at)))
        self.assertEqual(list_records.unread_answer_ids(saved), {"Q1"})
        self.assertEqual(replace(saved, updated=closed.updated, unread_since=closed.unread_since,
                                 log=closed.log, questions=closed.questions, conversation=None), closed)

        for read, key, keys, unread in (
            (False, "runner/C11", ("runner/C11",), answered_at),
            (True, "runner/C12", ("runner/C11", "runner/C12"), list_records.NoTimestamp.UNSET),
        ):
            with self.subTest(action="publish a change", answer_read=read):
                with patch.object(the_list, "now", return_value=answered_at + timedelta(minutes=1)):
                    if read:
                        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
                    before_link = list_records.load(MORTY.id, item.id)
                    the_list.link_published_change(list_destination.ListDestination(MORTY.id, item.number), key)
                linked = list_records.load(MORTY.id, item.id)
                self.assertEqual((linked.reviews, linked.unread_since, linked.state), (keys, unread, saved.state))
                self.assertEqual((linked.questions, linked.filed_exchanges, linked.closed),
                                 (before_link.questions, before_link.filed_exchanges, saved.closed))

    def test_list_command_keeps_an_item_while_its_question_waits(self) -> None:
        item = self.add("Check the List")
        item = the_list.queue_item(MORTY.id, item.id, top=False, source="nate")
        status = change_page.DeliveryStatus(self.root / "reviews")
        shown = list_page.render(status.root, include_counts=False).decode()
        self.assertRegex(shown, r'<tbody data-list-item[^>]*data-waiting-for-answer="false"[^>]*">')
        request = list_records.PageRequest("ask", "question", "Which check passed?")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, request, status)
        waiting = list_page.render(status.root, include_counts=False, status=status).decode()
        self.assertRegex(waiting, r'<tbody data-list-item[^>]*data-waiting-for-answer="true"[^>]*">')
        self.assertIn('data-open-question="true"', waiting)
        result, output, errors = self.command("list")
        self.assertEqual((result, errors), (0, ""))
        self.assertIn(item.title, output)
        self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "The browser check."),
                         (0, f"answered {item.id}\n", ""))
        answered = list_records.load(MORTY.id, item.id)
        returned = list_page.render(status.root, include_counts=False).decode()
        self.assertRegex(returned, r'<tbody data-list-item[^>]*data-waiting-for-answer="false"[^>]*">')
        self.assertIn('data-open-question="false"', returned)
        self.assertEqual((answered.state, answered.marks, answered.unread_since),
                         (list_records.ItemState.QUEUED, {list_records.ItemMark.NEW_ANSWER}, START))
        self.assertEqual(self.queue_rows(RUNNER.id), [(item.state, 1, item.id, "New answer")])
        self.assertEqual(self.command("mark-read", "--id", item.id, "--source", "nate"), (0, "", ""))
        read = list_records.load(MORTY.id, item.id)
        self.assertEqual((read.state, read.marks), (item.state, set()))
        self.assertEqual(self.queue_rows(RUNNER.id), [(item.state, 1, item.id, None)])

    def test_studio_lines_name_the_studio_and_old_list_lines_still_read(self) -> None:
        # nate, List 503: the log says Studio, not List, for what nate does on the Studio. Old lines keep their name.
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        parked = the_list.park(MORTY.id, item.id, START + timedelta(days=1), source=list_records.PAGE_SOURCE)
        self.assertEqual(parked.log[-1].source, "nate via Studio")
        self.assertIn('"source": "nate via Studio"', path.read_text())
        feedback = {"request": "old", "action": "tell", "words": "Read this.", "state": "pending"}
        row = {"time": (START + timedelta(minutes=1)).isoformat(), "source": "nate via List", "feedback": feedback}
        _ = path.write_text(path.read_text().removesuffix("\n") + "\n- " + json.dumps(row) + "\n")
        old = list_records.load(MORTY.id, item.id)
        self.assertEqual(old.log[-1].source, "nate via List")
        self.assertEqual(set(the_list.feedback_requests(old)), {"old"})
        self.assertTrue(list_records.is_page_source(old.log[-1].source))
        self.assertFalse(list_records.is_page_source("nate via Review"))

    def test_typed_log_refuses_invalid_fields(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        before = path.read_text()
        activity = {"request": "request", "action": "tell", "words": "Read this.", "state": "pending"}
        cases: tuple[tuple[str, dict[str, object]], ...] = (
            ("added", {"action": "Added", "fields": {"title": "Only a title"}}),
            ("updated", {"action": "Updated", "fields": {}}),
            ("empty title", {"action": "Updated", "fields": {"title": ""}}),
            ("multiline title", {"action": "Updated", "fields": {"title": "First\nSecond"}}),
            ("mismatched ETA kind", {"action": "Updated", "fields":
                {"eta": {"kind": "time or status", "value": "After the check"}}}),
            ("spaced request ID", {"feedback": dict(activity, request="bad id")}),
            ("parked", {"action": "Parked", "fields": {"title": "Only a title"}}),
            ("closed", {"action": "Closed", "fields": {"state": "Closed"}}),
            ("blank closing words", {"action": "Closed", "fields": {"closing_words": " "}}),
            ("blank request", {"feedback": dict(activity, request="")}),
            ("blank feedback", {"feedback": dict(activity, words=" ")}),
            ("missing request", {"feedback": {key: value for key, value in activity.items() if key != "request"}}),
            ("missing feedback", {"feedback": {key: value for key, value in activity.items() if key != "words"}}),
            ("missing state", {"feedback": {key: value for key, value in activity.items() if key != "state"}}),
            ("missing action", {"feedback": {key: value for key, value in activity.items() if key != "action"}}),
            ("blank receipt request", {"receipt": {"request": "", "action": "read", "words": ""}}),
            ("blank question", {"receipt": {"request": "ask", "action": "question", "words": "", "question_id": "Q1"}}),
            ("wrong feedback source", {"source": "morty", "feedback": activity}),
            ("wrong receipt source", {"source": "morty", "receipt": {
                "request": "request", "action": "read", "words": ""}}),
            ("wrong question receipt source", {"source": "morty", "receipt": {
                "request": "ask", "action": "question", "words": "Which check?", "question_id": "Q1"}}),
            ("missing review keys", {"action": "Linked reviews", "keys": []}),
            ("invalid review key", {"action": "Unlinked reviews", "keys": [""]}),
            ("unknown Evidence copy", {"action": "Removed Evidence copy", "copy": "another copy"}),
            ("kept update past the log", {"action": "Marked read", "first_unseen": 9999}),
            ("kept update points to Added", {"action": "Marked read", "first_unseen": 0}),
            ("fingerprint on another change", {"note": "A note.", "seen_update": ""}),
            ("invalid update fingerprint", {"action": "Unparked", "seen_update": "bad id"}),
        )
        for label, entry in cases:
            with self.subTest(label=label):
                row = {"time": START.isoformat(), "source": list_records.PAGE_SOURCE, **entry}
                _ = path.write_text(before.removesuffix("\n") + "\n- " + json.dumps(row) + "\n")
                with self.assertRaises(list_records.ListError):
                    _ = list_records.load(MORTY.id, item.id)

    def test_log_reader_and_item_validator_refuse_the_same_field_values(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        before = path.read_text()
        gap = datetime(2026, 3, 8, 2, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
        cases: tuple[tuple[str, object, object], ...] = (
            ("title", "", ""),
            ("owner", "../owner", "../owner"),
            ("producer", "../producer", "../producer"),
            ("unit", "first\nsecond", "first\nsecond"),
            ("state", "Unknown", "Unknown"),
            ("next_check", list_records.CheckCondition("first\nsecond"), "first\nsecond"),
            ("eta", list_records.EtaDescription(""), {"kind": "text", "value": ""}),
            ("blocked_by", (list_records.ItemDependency(0, ""),), [[0, ""]]),
            ("blocked_by", (list_records.ItemDependency(item.number, "ready"),), [[item.number, "ready"]]),
            ("blocked_by", (list_records.ItemDependency(2, "one"), list_records.ItemDependency(2, "two")),
             [[2, "one"], [2, "two"]]),
            ("related_to", (0,), [0]),
            ("related_to", (item.number,), [item.number]),
            ("requested_by", "Unknown", "Unknown"),
            ("next_step", 1, 1),
            ("latest_status", 1, 1),
            ("evidence", 1, 1),
            ("done_when", 1, 1),
            ("description", 1, 1),
            ("schedule", "Invalid", {"start": START.isoformat(), "do": ""}),
            ("schedule", list_records.ScheduledRun(gap, "Check the figures."),
             {"start": "2026-03-08T02:30:00-08:00[America/Los_Angeles]", "do": "Check the figures."}),
            ("parked_until", START.replace(tzinfo=None), START.replace(tzinfo=None).isoformat()),
            ("closing_words", " ", " "),
            ("closer_name", None, "first\nsecond"),
            ("needs_me_sentence", "first\nsecond", "first\nsecond"),
            ("item_type", "Unknown", "Unknown"),
            ("work_group", "first\nsecond", "first\nsecond"),
            ("start_delay_hours", -1, -1),
            ("marks", frozenset({"Unknown"}), ["Unknown"]),
            ("part_of", replace(item, part_of=item.number), item.number),
            ("working_count", replace(item, working_count=-1), -1),
            ("design", replace(item, design=list_records.DesignStarted("", START)),
             {"value": "started", "run": "", "started": START.isoformat()}),
            ("not_before", replace(item, not_before=START.replace(tzinfo=None)), START.replace(tzinfo=None).isoformat()),
        )
        self.assertEqual({field for field, _, _ in cases}, set(list_records.LogFields.__annotations__))
        for field, native, stored in cases:
            action = {"parked_until": "Parked", "closing_words": "Closed"}.get(field, "Updated")
            fields = {field: stored}
            if field == "closer_name":
                action = "Closed"
                fields = {"closing_words": "Done.", "closer_name": stored}
            else:
                with self.subTest(field=field, value=stored, path="item"):
                    if action == "Parked":
                        assert isinstance(native, datetime)
                        with self.assertRaises(list_records.ListError):
                            _ = the_list.park(MORTY.id, item.id, native, source="nate")
                    elif action == "Closed":
                        assert isinstance(native, str)
                        with self.assertRaises(list_records.ListError):
                            _ = the_list.close(MORTY.id, item.id, native, source="nate")
                    elif isinstance(native, list_records.ListItem):
                        with self.assertRaises(list_records.ListError):
                            the_list.save_item(list_records.item_store(MORTY.id), native)
                        self.assertEqual(path.read_text(), before)
                    elif isinstance(native, list_records.ScheduledRun):
                        with self.assertRaisesRegex(list_records.ListError, "start does not exist"):
                            _ = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.SCHEDULED, "schedule": native},
                                                source="morty")
                    else:
                        changes = cast(the_list.ItemChanges, cast(object, {field: native}))
                        with self.assertRaises(list_records.ListError):
                            _ = the_list.update(MORTY.id, item.id, changes, source="morty")
            with self.subTest(field=field, value=stored, path="log"):
                row = {"time": START.isoformat(), "source": "morty", "action": action, "fields": fields}
                _ = path.write_text(before.removesuffix("\n") + "\n- " + json.dumps(row) + "\n")
                try:
                    refusal = (self.assertRaisesRegex(list_records.ListError, r"\bcloser_name must have one nonempty line\Z")
                               if field == "closer_name" else self.assertRaises(list_records.ListError))
                    with refusal:
                        _ = list_records.load(MORTY.id, item.id)
                finally:
                    _ = path.write_text(before)

    def test_every_log_writer_saves_a_typed_entry_that_reloads(self) -> None:
        evidence = ('Source checkins.json item:\n\n{"owner": "sdlc"}\n\n'
                    + "## 1. Former title\n\n**List state:** Working\n\n- **Owner:** sdlc\n")
        item = self.add(number=1, changes={"evidence": evidence})
        path = list_records.folder(MORTY.id) / "L1.md"
        seen = 0

        def check(*tags: str) -> None:
            nonlocal seen
            entries = list_records.load(MORTY.id, item.id).log
            _, marker, body = path.read_text().partition("## Log\n\n")
            self.assertTrue(marker)
            rows = [cast(dict[str, object], json.loads(line[2:])) for line in body.split("\n") if line]
            self.assertEqual(len(entries), len(rows))
            self.assertEqual(len(entries) - seen, len(tags))
            first, seen = seen, len(entries)
            for entry, row, tag in zip(entries[first:], rows[first:], tags, strict=True):
                with self.subTest(event=tag):
                    self.assertNotIsInstance(entry.what, str)
                    self.assertNotIn("note", row)
                    self.assertEqual(row.get("action", tag if tag in row else ""), tag)

        check("Added")
        _ = the_list.update(MORTY.id, item.id, {"title": "New title"}, source="morty")
        check("Updated")
        _ = the_list.link(MORTY.id, item.id, ("card-1",), source="morty")
        check("Linked reviews")
        _ = the_list.unlink(MORTY.id, item.id, ("card-1",), source="morty")
        check("Unlinked reviews")
        until = START + timedelta(days=1)
        _ = the_list.park(MORTY.id, item.id, until, source=list_records.PAGE_SOURCE,
                          notice=the_list.PageItemNotice("park", "Park this item.", "park"))
        check("Parked", "feedback")
        _ = the_list.park(MORTY.id, item.id, until, source=list_records.PAGE_SOURCE,
                          notice=the_list.PageItemNotice("park-again", "Keep it parked.", "park"))
        check("receipt")
        _ = the_list.close(MORTY.id, item.id, "Works.", source=list_records.PAGE_SOURCE,
                           notice=the_list.PageItemNotice("remove", "Remove this item.", "remove"))
        check("Closed", "feedback")
        _ = the_list.reopen(MORTY.id, item.id, source="morty")
        check("Reopened")
        _ = the_list.clean_evidence(MORTY.id, source="morty")
        check("Removed Evidence copy", "Removed Evidence copy")
        _ = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE,
                               page_request=list_records.PageRequest("read", "read", ""))
        check("receipt", "Marked read")
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("ask", "question", "Ready?"), status)
        check("receipt")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("ask-again", "question", "Ready?"), status)
        check("receipt")
        self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "Ready."),
                         (0, "answered L1\n", ""))
        check("Answered", "Updated")
        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback("tell", "Read this."))
        check("feedback")
        the_list.deliver_feedback(MORTY.id, item.id, "tell", lambda _, entry: replace(entry, state="sent"))
        check("feedback")
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id, what="Publish.",
                               why="It needs nate.", config=True, requester=MORTY.id, source="morty")
        check("Ask opened")
        _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, "0" * 32, source="nate")
        check("Go given")
        _ = the_list.log_go_not_delivered(MORTY.id, item.id, "0" * 32, OWNER.id)
        check("Go not delivered")

    def test_legacy_fields_keep_the_existing_unread_update_identity(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        before, marker, _ = path.read_text().partition("## Log\n\n")
        dependencies = ("(ItemDependency(number=105, condition='on main'), "
                        + "ItemDependency(number=106, condition='first page on main'))")
        note = f'Updated blocked_by: {json.dumps(dependencies)}; related_to: "(112, 113)"'
        _ = path.write_text(before + marker + f"- 2026-11-16 18:00:00+00:00 {note} — morty\n")
        previous = the_list.unread_update(replace(item, log=(list_records.ItemChange(START, note, "morty"),)))
        restored = list_records.load(MORTY.id, item.id)
        self.assertEqual(restored.log[0].what, list_records.LegacyFieldChange("Updated", {
            "blocked_by": (list_records.ItemDependency(105, "on main"), list_records.ItemDependency(106, "first page on main")),
            "related_to": (112, 113)}, note))
        self.assertEqual(the_list.unread_update(restored), previous)

        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback("legacy-request", "Read the log."))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.log[0], restored.log[0])
        self.assertEqual(the_list.unread_update(saved), previous)

    def test_feedback_refuses_invalid_request_ids_without_writing(self) -> None:
        for request in (" ", "bad id", "bad\tid"):
            with self.subTest(request=request):
                item = self.add()
                path = list_records.folder(MORTY.id) / f"{item.id}.md"
                before = path.read_bytes(), path.stat().st_mtime_ns
                with self.assertRaises(list_records.ListError):
                    _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(request, "Keep this result."))
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_feedback_keeps_its_original_update_target_across_delivery(self) -> None:
        item = self.add()
        target = the_list.unread_update(item)
        feedback = list_records.PageFeedback("request", "Keep this result.", read_update=target)
        _ = the_list.save_feedback(MORTY.id, item.id, feedback)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(the_list.feedback_requests(saved)["request"], feedback)
        self.assertEqual(the_list.unread_update(saved), target)
        send = Mock(return_value=replace(feedback, state="sent"))
        with patch.object(staff, "authority_snapshot", side_effect=staff.StaffUnreadable("fixture staff read failed")) as read:
            the_list.deliver_feedback(MORTY.id, item.id, "request", send)
            read.assert_not_called()
        the_list.deliver_feedback(MORTY.id, item.id, "request", send)
        send.assert_called_once_with(saved, feedback)
        sent = list_records.load(MORTY.id, item.id)
        self.assertEqual(the_list.feedback_requests(sent)["request"].state, "sent")
        self.assertEqual(the_list.feedback_requests(sent)["request"].read_update, target)
        self.assertEqual(the_list.unread_update(sent), target)

    def test_mark_read_keeps_the_answer_read_after_the_clock_moves_back(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING})
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("ask", "question", "Is it ready?"), status)
        with patch.object(the_list, "now", return_value=START + timedelta(minutes=1)):
            self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "Yes.")[0], 0)
        self.assertEqual(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)), {"Q1"})

        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        _ = the_list.update(MORTY.id, item.id, {"latest_status": "The next check passed."}, source="morty")
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.unread_since, START)
        self.assertEqual(list_records.unread_answer_ids(saved), set())

    def test_mark_read_checks_the_update_target_inside_the_store_lock(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING})
        target = the_list.unread_update(item)
        self.assertIsInstance(target, list_records.UnreadUpdate)
        assert isinstance(target, list_records.UnreadUpdate)
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("ask", "question", "Is it ready?"), status)
        self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "Yes.")[0], 0)
        newer = list_records.load(MORTY.id, item.id)
        self.assertEqual(newer.unread_since, item.unread_since)
        self.assertIn(list_records.ItemMark.NEW_ANSWER, newer.marks)
        self.assertNotEqual(the_list.unread_update(newer), target)
        unchanged = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE, update=target)
        self.assertEqual(unchanged, newer)
        current = the_list.unread_update(newer)
        assert isinstance(current, list_records.UnreadUpdate)
        read = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE, update=current)
        self.assertIs(read.unread_since, list_records.NoTimestamp.UNSET)
        self.assertEqual(read.log[-1].what, list_records.MarkedRead())

    def page_read(self, item: list_records.ListItem, request: str = "read") -> the_list.ListEdit:
        return the_list.mark_read_edit(MORTY.id, item.id, source=list_records.PAGE_SOURCE,
                                       update=the_list.ReadCurrentUpdate.CURRENT,
                                       page_request=list_records.PageRequest(request, "read", ""))

    def test_mark_read_refuses_question_words_without_calling_the_model(self) -> None:
        key = "question/check-the-layout"
        exchange = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which layout fits?", START, RUNNER.id, list_exchange.Nate.USER,
            list_exchange.ExchangeAnswer("Use the wide layout.", START, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=RUNNER.id, members=staff.snapshot())
        identity = f"L{row.number}"
        before = list_records.load(row.keeper, identity)
        request = list_records.PageRequest("read", "read", "Read /tmp/report.txt.")
        save = Mock()
        with (patch.object(review, "rewrite_console_text") as rewrite,
              patch.object(review, "review_question") as reviewer,
              self.assertRaisesRegex(list_records.ListError, "omit-file-path: /tmp/report.txt")):
            _ = the_list.mark_read_edit(row.keeper, identity, source=list_records.PAGE_SOURCE, page_request=request,
                update=the_list.ReadCurrentUpdate.CURRENT,
                prepare_reply_read=lambda _item: the_list.PreparedReplyRead(START, True, False, save))
        save.assert_not_called()
        rewrite.assert_not_called()
        reviewer.assert_not_called()
        self.assertEqual(list_records.load(row.keeper, identity), before)

    def test_page_mark_read_keeps_a_waiting_item_with_an_unread_answer(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME})})
        item = the_list.mark_read(MORTY.id, item.id, source="nate")
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("ask", "question", "Ready?"), status)
        self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "Yes.")[0], 0)
        answered = list_records.load(MORTY.id, item.id)
        self.assertEqual(list_records.unread_answer_ids(answered), {"Q1"})
        change_read = list_page.unread_item_replies(answered, list_page.ItemChangesSection()).read_data()
        request, token = list_page.signed_item_request(list_page.ListRecord(MORTY.id, answered),
                                                      list_page.form_secret(self.root), change_read=change_read)
        body = urlencode({"keeper": MORTY.id, "id": item.id, "request": request, "token": token,
                          "action": "read", "words": "", "until": "", "change_read": change_read})

        delivery, state = list_page.save_action(self.root, body, status, include_detail=True)

        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.state, saved.marks), (item.state, {list_records.ItemMark.NEEDS_ME}))
        self.assertEqual(list_records.unread_answer_ids(saved), set())
        self.assertEqual(saved.log[-1].what, list_records.MarkedRead())
        self.assertIsNotNone(state)
        assert state is not None
        self.assertEqual(state["item_state"], item.state.value)
        self.assertEqual(state.get("unread_answer"), "false")
        self.assertIs(list_page.list_chip(saved.state, parked=state["parked"] == "true",
                                          unread_answer=state.get("unread_answer") == "true", marks=saved.marks),
                      list_page.ListChip.NEEDS_ME)
        self.assertEqual(the_list.feedback_requests(saved), the_list.feedback_requests(answered))
        self.assertIsInstance(delivery, change_page.NoMessageDelivery)

    def test_page_mark_read_reads_the_answer_and_a_separate_update(self) -> None:
        status = change_page.DeliveryStatus(self.root / "reviews")
        for update_first in (True, False):
            with self.subTest(update_first=update_first):
                item = self.add(changes={"state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME})})
                _ = the_list.mark_read(MORTY.id, item.id, source="nate")
                _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("ask", "question", "Ready?"), status)
                changes: the_list.ItemChanges = {"latest_status": "Review the new result."}
                if update_first:
                    _ = the_list.update(MORTY.id, item.id, changes, source="morty")
                self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "Yes.")[0], 0)
                if not update_first:
                    _ = the_list.update(MORTY.id, item.id, changes, source="morty")
                answered = list_records.load(MORTY.id, item.id)
                self.assertEqual(list_records.unread_answer_ids(answered), {"Q1"})

                saved = self.page_read(answered).item

                self.assertEqual(list_records.load(MORTY.id, item.id), saved)
                self.assertEqual((saved.state, saved.marks), (item.state, {list_records.ItemMark.NEEDS_ME}))
                self.assertIs(saved.unread_since, list_records.NoTimestamp.UNSET)
                self.assertEqual(list_records.unread_answer_ids(saved), set())
                self.assertEqual(the_list.feedback_requests(saved), {})

    def test_page_mark_read_clears_needs_me_and_asks_its_producer_for_the_next_step(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME}), "producer": BOB.id})
        read = self.page_read(item).item
        self.assertEqual(read.state, list_records.ItemState.WORKING)
        self.assertIs(read.unread_since, list_records.NoTimestamp.UNSET)
        self.assertFalse(read.marks)
        self.assertEqual([entry.what for entry in read.log[len(item.log):-1]],
                         [list_records.FieldChange("Updated", {"marks": frozenset()}), list_records.MarkedRead()])
        notices = the_list.feedback_requests(read)
        self.assertEqual(list(notices), ["read"])
        notice = notices["read"]
        self.assertEqual((notice.action, notice.state), ("read", "pending"))
        self.assertEqual(notice.words.count("\n"), 0)
        self.assertIn(f"Write its next step: `~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py "
                      + f"update --id {item.id} --source bob --next-step", notice.words)
        self.assertEqual((notice.recipient, notice.recipient_id(MORTY.id)), (BOB.id, BOB.id))
        self.assertEqual(list_records.load(MORTY.id, item.id), read)
        retry = self.page_read(item)
        self.assertIsInstance(retry, the_list.UnchangedEdit)
        self.assertEqual(list_records.load(MORTY.id, item.id), read)

        for state in (list_records.ItemState.NEW, list_records.ItemState.QUEUED):
            with self.subTest(state=state):
                other = self.add(changes={"state": state, "marks": frozenset({list_records.ItemMark.NEEDS_ME})})
                current = self.page_read(other).item
                self.assertIn(f"now {state.value}", the_list.feedback_requests(current)["read"].words)

    def test_page_mark_read_notice_command_writes_the_next_step_for_each_producer(self) -> None:
        for producer in (MORTY, BOB):
            with self.subTest(producer=producer.name):
                item = self.add(changes={"state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME}), "producer": producer.id})
                notice = the_list.feedback_requests(self.page_read(item).item)["read"]
                launcher, script, *args = shlex.split(notice.words.split("`")[1].replace("<step>", "Check the page."))
                self.assertEqual((launcher, script), ("~/.claude/scripts/lib/py",
                                                      "~/.claude/scripts/production/the_list.py"))
                with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": producer.current_session}):
                    self.assertEqual(self.command(*args)[0], 0)
                self.assertEqual(list_records.load(MORTY.id, item.id).next_step, "Check the page.")

    def legacy_item(self, producer: staff.StaffRow, state: list_records.ItemState, *,
                    marks: frozenset[list_records.ItemMark] = list_records.NO_ITEM_MARKS) -> list_records.ListItem:
        """Add an item to morty's folder and copy it into bob's legacy folder."""
        # Only morty's folder allocates numbers, so morty keeps an item with the same number.
        item = self.add(changes={"state": state, "producer": producer.id, "marks": marks})
        copy_list_item(item.id, source_keeper=MORTY.id, destination_keeper=BOB.id)
        return list_records.load(BOB.id, item.id)

    def test_page_mark_read_notice_command_names_a_legacy_keeper(self) -> None:
        # bob is the legacy keeper. bob or dwight produces the item in bob's folder.
        for producer in (BOB, OTHER):
            with self.subTest(producer=producer.name):
                item = self.legacy_item(producer, list_records.ItemState.WORKING, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
                morty_item = list_records.load(MORTY.id, item.id)
                read = the_list.mark_read_edit(BOB.id, item.id, source=list_records.PAGE_SOURCE,
                                               update=the_list.ReadCurrentUpdate.CURRENT,
                                               page_request=list_records.PageRequest("read", "read", "")).item
                self.assertEqual(read.state, list_records.ItemState.WORKING)
                notice = the_list.feedback_requests(read)["read"]
                self.assertEqual(notice.recipient, producer.id)
                self.assertIn(f"update --id {item.id} --keeper {BOB.id} --source {producer.name} --next-step",
                              notice.words)
                _, _, *args = shlex.split(notice.words.split("`")[1].replace("<step>", "Check the page."))
                with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": producer.current_session}):
                    self.assertEqual(self.command(*args), (0, "", ""))
                self.assertEqual(list_records.load(BOB.id, item.id).next_step, "Check the page.")
                self.assertEqual(list_records.load(MORTY.id, item.id), morty_item)

    def test_update_keeper_refuses_an_item_that_the_producer_does_not_produce(self) -> None:
        item = self.legacy_item(BOB, list_records.ItemState.WORKING)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": OTHER.current_session}):
            self.assertEqual(self.command("update", "--id", item.id, "--keeper", BOB.id, "--next-step", "Check it."),
                             (1, "", f"the_list: {item.id} is assigned to another producer. "
                              + "A producer can change only its own items.\n"))
        self.assertEqual(list_records.load(BOB.id, item.id), item)
        self.assertEqual(self.command("update", "--id", item.id, "--keeper", BOB.id, "--next-step", "Check it.",
                                      "--source", "morty"), (0, "", ""))
        self.assertEqual(list_records.load(BOB.id, item.id).next_step, "Check it.")
        self.assertEqual(list_records.load(MORTY.id, item.id).next_step, item.next_step)

    def test_update_refuses_a_new_producer_or_owner_in_a_legacy_folder(self) -> None:
        item = self.legacy_item(BOB, list_records.ItemState.WORKING)
        refusal = (1, "", "the_list: move the item to the List producer's List before you change its producer or owner\n")
        for options in (("--producer", "dwight"), ("--owner", RUNNER.id)):
            with self.subTest(options=options):
                self.assertEqual(self.command("update", "--id", item.id, "--keeper", BOB.id, *options,
                                              "--source", "morty"), refusal)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": BOB.current_session}):
            self.assertEqual(self.command("update", "--id", item.id, "--keeper", BOB.id, "--owner", RUNNER.id),
                             refusal)
            self.assertEqual(self.command("update", "--id", item.id, "--keeper", BOB.id, "--producer", "dwight"),
                             refusal)
        self.assertEqual(list_records.load(BOB.id, item.id), item)
        self.assertEqual(self.notices, [])

    def test_update_help_describes_keeper_rules_for_each_caller(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as result:
            _ = the_list.main(["update", "--help"])
        self.assertEqual(result.exception.code, 0)
        help_text = " ".join(output.getvalue().split())
        self.assertIn("Producers and the List producer must supply --keeper for a legacy item.", help_text)
        self.assertIn("Owner updates refuse --keeper. They try a unique legacy folder "
                      + "if the item is absent from the configured List folder.", help_text)

        for command in ("add", "update"):
            with self.subTest(command=command):
                help_output = io.StringIO()
                with redirect_stdout(help_output), self.assertRaises(SystemExit):
                    _ = the_list.main([command, "--help"])
                self.assertIn("ask --kind choice", " ".join(help_output.getvalue().split()))

    def test_update_without_keeper_edits_mortys_item(self) -> None:
        # bob's own legacy folder holds a copy with the same number, and update still edits morty's item.
        item = self.legacy_item(BOB, list_records.ItemState.WORKING)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": BOB.current_session}):
            self.assertEqual(self.command("update", "--id", item.id, "--next-step", "Check it."), (0, "", ""))
            self.assertEqual(self.command("update", "--id", item.id, "--unit", "example"), (0, "", ""))
            updated = list_records.load(MORTY.id, item.id)
            self.assertEqual(updated.next_step, "Check it.")
            self.assertEqual(updated.unit, "example")
            # Item 941: a Working item needs an ETA with its owner.
            self.assertEqual(self.command("update", "--id", item.id, "--owner", "nate", "--eta", "Nov 20"), (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).owner, list_records.UnassignedOwner.NATE)
        self.assertEqual(list_records.load(BOB.id, item.id), item)
        configured = list_records.folder(MORTY.id) / f"{item.id}.md"
        configured.unlink()
        for caller, options in ((BOB, ()), (MORTY, ("--source", "morty"))):
            with self.subTest(caller=caller.name):
                with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller.current_session}):
                    self.assertEqual(self.command("update", "--id", item.id, "--next-step", "Check it.", *options),
                                     (1, "", f"the_list: {item.id}: no list item for owner {MORTY.id}\n"))
                self.assertEqual(list_records.load(BOB.id, item.id), item)
                self.assertFalse(configured.exists())

    def test_page_mark_read_notice_for_mortys_item_skips_the_producers_legacy_copy(self) -> None:
        item = self.legacy_item(BOB, list_records.ItemState.WORKING, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        read = self.page_read(list_records.load(MORTY.id, item.id)).item
        notice = the_list.feedback_requests(read)["read"]
        self.assertIn(f"update --id {item.id} --source bob --next-step", notice.words)
        _, _, *args = shlex.split(notice.words.split("`")[1].replace("<step>", "Check the page."))
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": BOB.current_session}):
            self.assertEqual(self.command(*args), (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).next_step, "Check the page.")
        self.assertEqual(list_records.load(BOB.id, item.id), item)

    def test_keeper_without_a_list_folder_is_refused_and_creates_no_folder(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        missing = staff.StaffId("no-such-keeper")
        cases = ((OTHER, ("update", "--id", item.id, "--keeper", missing, "--next-step", "Check it."), "update"),
                 (MORTY, ("answer", item.id, "--keeper", missing, "--question", "Q1", "--text", "Done."), "answer"))
        returned = {"update": "", "answer": new_item_answer.refused_answer("Done.") + "\n"}
        for caller, args, name in cases:
            with (self.subTest(command=name),
                  patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller.current_session})):
                self.assertEqual(self.command(*args), (1, "", f"the_list: no List folder for keeper {missing}\n" + returned[name]))
                self.assertFalse(list_records.folder(missing).parent.exists())

    def test_a_question_of_nate_takes_only_older_requests_out_of_needs_me(self) -> None:
        def at(minutes: int) -> datetime:
            return START + timedelta(minutes=minutes)

        def ask_for(kind: list_records.AskKind, item: list_records.ListItem, minutes: int) -> None:
            with patch.object(the_list, "now", return_value=at(minutes)):
                _ = the_list.add_ask(MORTY.id, item.id, kind=kind, target=OWNER.id, what="Publish the report.",
                                     why="The meeting needs it.", config=False, requester=MORTY.id, source="morty")

        def shown(item: list_records.ListItem) -> tuple[bool, int, int]:
            """Read the place in Needs me, its asks and its Go rows from the full record and from its published row."""
            full = list_records.load(MORTY.id, item.id)
            rows = the_list.display_projected_list_records(
                lambda row: row.studio.display,
                lambda _keeper, _item, _row: self.fail("The published row must be current."), only_keeper=MORTY.id)
            published, = (row for row in rows if row.id == item.id)
            self.assertTrue(published.display_only)
            members = staff.snapshot()
            results = {(the_list.needs_nate(row, members, parked=False, asked_after_park=False),
                        len(the_list.needs_me_asks(row, members)), len(the_list.go_requests(row, members)))
                       for row in (full, published)}
            result, = results
            return result

        status = change_page.DeliveryStatus(self.root / "reviews")
        marked = frozenset({list_records.ItemMark.NEEDS_ME})
        for name, kind, marks, before in (
            ("approval", list_records.AskKind.APPROVAL, list_records.NO_ITEM_MARKS, (True, 1, 0)),
            ("Go", list_records.AskKind.GO, list_records.NO_ITEM_MARKS, (False, 0, 1)),
            ("mark", None, marked, (True, 0, 0)),
            ("mark and Go", list_records.AskKind.GO, marked, (True, 0, 1)),
        ):
            with self.subTest(name):
                with patch.object(the_list, "now", return_value=START):
                    item = self.add(changes={"state": list_records.ItemState.WORKING})
                    if marks:
                        _ = the_list.update(MORTY.id, item.id, {"marks": marks, "needs_me_sentence": "Read the report."},
                                            source="morty")
                if kind is not None:
                    ask_for(kind, item, 1)
                self.assertEqual(shown(item), before)
                with patch.object(the_list, "now", return_value=at(2)):
                    _ = list_question_delivery.ask_question(
                        MORTY.id, item.id, list_records.PageRequest(f"ask-{item.id}", "question", "Which report?"), status)
                self.assertEqual(shown(item), (False, 0, 0))
                asked = list_records.load(MORTY.id, item.id)
                self.assertEqual((len(the_list.answerable_asks(asked, staff.snapshot())), asked.marks),
                                 (0 if kind is None else 1, marks))
                # A request that opens after his question shows at once.
                ask_for(list_records.AskKind.APPROVAL, item, 3)
                later = 1 if kind is list_records.AskKind.GO else 0
                self.assertEqual(shown(item), (True, 1 + (kind is list_records.AskKind.APPROVAL), later))
                with patch.object(the_list, "now", return_value=at(4)):
                    _ = list_question_delivery.ask_question(
                        MORTY.id, item.id, list_records.PageRequest(f"again-{item.id}", "question", "Which part?"), status)
                self.assertEqual(shown(item), (False, 0, 0))
                with patch.object(the_list, "now", return_value=at(5)):
                    for question in ("Q1", "Q2"):
                        code, _, error = self.command("answer", item.id, "--question", question, "--text", "The first one.")
                        self.assertEqual((code, error), (0, ""))
                self.assertEqual(shown(item)[1:], (1 + (kind is list_records.AskKind.APPROVAL), later))
                self.assertTrue(shown(item)[0])

    def test_the_last_ask_of_equal_words_takes_a_newer_request_out_of_needs_me(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        status = change_page.DeliveryStatus(self.root / "reviews")

        def at(minutes: int) -> datetime:
            return START + timedelta(minutes=minutes)

        def waits_after_ask(item: str, request: str, minutes: int,
                            route: the_list.OrdinaryQuestion | the_list.QuestionBack) -> bool:
            with patch.object(the_list, "now", return_value=at(minutes)):
                _ = list_question_delivery.ask_question(
                    MORTY.id, item, list_records.PageRequest(request, "question", "Which report?"), status, route=route)
            return the_list.nate_waits_for_team(list_records.load(MORTY.id, item))

        for back in (False, True):
            with self.subTest(question_back=back):
                route: the_list.OrdinaryQuestion | the_list.QuestionBack = the_list.OrdinaryQuestion.ASK
                with patch.object(the_list, "now", return_value=START):
                    item = self.add()
                    if back:
                        question = the_list.ask_question(MORTY.id, item.id, RUNNER, "Which view?", waits=True, request="view")
                        route = the_list.QuestionBack(question.question_id)
                self.assertTrue(waits_after_ask(item.id, "first", 1, route))
                with patch.object(the_list, "now", return_value=at(2)):
                    _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                                         what="Publish the report.", why="The meeting needs it.", config=False,
                                         requester=MORTY.id, source="morty")
                self.assertFalse(the_list.nate_waits_for_team(list_records.load(MORTY.id, item.id)))
                self.assertTrue(waits_after_ask(item.id, "again", 3, route))
                asked, = list_records.load(MORTY.id, item.id).questions
                self.assertEqual((asked.words, asked.answer), ("Which report?", None))

    def test_page_mark_read_keeps_a_waiting_item_with_an_open_question(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME})})
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("ask", "question", "Ready?"), status)
        asked = list_records.load(MORTY.id, item.id)
        self.assertTrue(the_list.has_open_question(asked))
        read = self.page_read(asked).item
        self.assertEqual((read.state, read.marks), (item.state, {list_records.ItemMark.NEEDS_ME}))
        self.assertEqual(read.log[-1].what, list_records.MarkedRead())
        self.assertEqual(the_list.feedback_requests(read), {})

        with self.subTest(update="picture link removed"):
            link = "/console/images.html#image=abcdef123456"
            live = self.register_list_picture("Keep this picture")
            asked = the_list.update(MORTY.id, item.id, {"next_step": link,
                                   "evidence": f"See {images.PAGE_PATH}#image={live['id']}"}, source="morty")
            with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(status.root)}), redirect_stdout(io.StringIO())):
                self.assertEqual(images.main(["clean-links", "--write"]), 0)
            cleaned = list_records.load(MORTY.id, item.id)
            self.assertEqual(cleaned.questions, asked.questions)
            self.assertEqual(cleaned.next_step, "(picture deleted)")
            read = self.page_read(cleaned, request="read-after-cleanup").item
            self.assertEqual(read.log[-1].what, list_records.MarkedRead())

    def test_page_mark_read_keeps_a_waiting_item_with_an_open_ask(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME})})
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                             why="It needs nate.", config=False, requester=MORTY.id, source="morty")
        asked = list_records.load(MORTY.id, item.id)
        self.assertTrue(the_list.open_asks(asked))
        read = self.page_read(asked).item
        self.assertEqual((read.state, read.marks), (item.state, {list_records.ItemMark.NEEDS_ME}))
        self.assertEqual(read.log[-1].what, list_records.MarkedRead())
        self.assertEqual(the_list.feedback_requests(read), {})
        self.assertEqual(read.asks, asked.asks)

    def test_mark_read_leaves_the_state_of_other_items_unchanged(self) -> None:
        cases = (("working page read", list_records.ItemState.WORKING, list_records.NO_ITEM_MARKS, False, True),
                 ("delivered page read", list_records.ItemState.DELIVERED, list_records.NO_ITEM_MARKS, False, True),
                 ("parked waiting page read", list_records.ItemState.WORKING,
                  frozenset({list_records.ItemMark.NEEDS_ME}), True, True),
                 ("waiting read outside the page", list_records.ItemState.WORKING,
                  frozenset({list_records.ItemMark.NEEDS_ME}), False, False))
        for name, state, marks, parked, page in cases:
            with self.subTest(name):
                item = self.add(changes={"state": state, "marks": marks})
                if parked:
                    item = the_list.park(MORTY.id, item.id, START + timedelta(days=1), source="nate")
                read = (self.page_read(item).item if page
                        else the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE))
                self.assertEqual((read.state, read.marks), (state, marks))
                self.assertIs(read.unread_since, list_records.NoTimestamp.UNSET)
                self.assertEqual(read.log[-1].what, list_records.MarkedRead())
                self.assertEqual(the_list.feedback_requests(read), {})
                if page:
                    receipt = list_records.load(MORTY.id, item.id).log[-2].what
                    self.assertEqual(receipt, list_records.PageRequest("read", "read", ""))

        key = "question/check-the-layout"
        exchange = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which layout fits?", START, RUNNER.id, list_exchange.Nate.USER,
            list_exchange.ExchangeAnswer("Use the wide layout.", START, list_exchange.AnswerRead.READ))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=RUNNER.id, members=staff.snapshot())
        identity = f"L{row.number}"
        path = list_records.folder(row.keeper) / f"{identity}.md"
        working = re.sub(r'^eta: .+$', 'eta: "Waiting for nate"', path.read_text(), count=1, flags=re.MULTILINE)
        updates = (
            (RUNNER, "--latest-status", "The layout fits.", ()),
            (MORTY, "--latest-status", "The labels fit.", ("--source", "morty")),
            (MORTY, "--owner", OWNER.id, ("--source", "morty")),
        )
        for state in (list_records.ItemState.WORKING, list_records.ItemState.ANSWERED):
            # Retain the old Answered state of a record with a read reply.
            stored = working.replace('state: "Working"\n', f'state: "{state.value}"\n', 1)
            for caller, option, value, source_options in updates:
                with self.subTest(state=state.value, caller=caller.name, option=option):
                    _ = path.write_text(stored)
                    before = list_records.load(row.keeper, identity)
                    self.assertIs(before.state, state)
                    self.assertIs(the_list.unread_update(before), list_records.NoUnreadUpdate.ABSENT)
                    with patch.dict(os.environ, {"CODEX_THREAD_ID": caller.current_session}):
                        self.assertEqual(self.command("update", "--id", identity, option, value, *source_options),
                                         (0, "", ""))
                    saved = list_records.load(row.keeper, identity)
                    self.assertEqual((saved.state, saved.latest_status, saved.owner),
                                     (state, value if option == "--latest-status" else before.latest_status,
                                      OWNER.id if option == "--owner" else before.owner))
                    self.assertIs(the_list.unread_update(saved), list_records.NoUnreadUpdate.ABSENT)

        # Start each legacy case from a Working record that nate has read. Mark read closes a Question now.
        _ = path.write_text(working.replace('state: "Working"\n', 'state: "Answered"\n', 1))
        _ = the_list.mark_read(row.keeper, identity, source=list_records.PAGE_SOURCE)
        legacy = path.read_text().replace('state: "Closed"\n', 'state: "Working"\n', 1)
        _ = path.write_text(re.sub(r'^(closed|closing_words): .+$', r'\1: ""', legacy, count=2, flags=re.MULTILINE))
        self.assertIs(list_records.load(row.keeper, identity).state, list_records.ItemState.WORKING)
        status = "The gate passed."
        updated = the_list.update(row.keeper, identity, {"latest_status": status}, source="nate")
        before_update = path.read_text().rpartition("\n- ")[0]
        stamp = updated.log[-1].time.isoformat(sep=" ")
        for source, keeps_unread in (("nate", True), ("nate 13:20", True), ("nate via Studio", True),
                                     ("nate via Studio 13:20", True), ("natemerge", False)):
            with self.subTest(legacy_source=source):
                _ = path.write_text(f'{before_update}\n- {stamp} Updated latest_status: "{status}" — {source}\n')
                ask = the_list.add_ask(row.keeper, identity, kind=list_records.AskKind.GO, target=OWNER.id, what="Merge.",
                                       why="It needs nate.", config=False, requester=row.keeper, source="morty")
                given = the_list.give_go(row.keeper, identity, ask.ask_id, "0" * 32, source="nate").item
                self.assertEqual(the_list.open_asks(given), ())
                self.assertEqual(isinstance(given.unread_since, datetime), keeps_unread)

    def test_page_item_actions_save_the_notice_in_the_same_write(self) -> None:
        cases: tuple[tuple[Literal["remove", "park"], list_records.Parking], ...] = (
            ("remove", list_records.NoTimestamp.UNSET),
            ("remove", list_records.ParkUntilDelivered.DELIVERED),
            ("park", list_records.NoTimestamp.UNSET),
        )
        for action, parking in cases:
            with self.subTest(action=action, parking=parking):
                item = self.add("One write for " + action)
                if parking is not list_records.NoTimestamp.UNSET:
                    _ = the_list.park(MORTY.id, item.id, parking, source="nate")
                notice = the_list.PageItemNotice("request-" + action, "The item action is complete.", action)
                with patch.object(record_store, "write_text_atomic", wraps=atomic_file.write_text_atomic) as save:
                    if action == "remove":
                        saved = the_list.close(MORTY.id, item.id, "Removed by nate.", source=list_records.PAGE_SOURCE, notice=notice)
                    else:
                        saved = the_list.park(MORTY.id, item.id, START + timedelta(days=1), source=list_records.PAGE_SOURCE, notice=notice)
                save.assert_called_once()
                if action == "remove":
                    self.assertIs(list_records.load(MORTY.id, item.id).parked_until, list_records.NoTimestamp.UNSET)
                feedback = the_list.feedback_requests(saved)[notice.request]
                self.assertEqual((feedback.action, feedback.words, feedback.state), (action, notice.words, "pending"))
                self.assertEqual(saved.log[-1].time, saved.log[-2].time)

    def test_repeated_remove_request_does_not_close_a_reopened_item(self) -> None:
        item = self.add()
        notice = the_list.PageItemNotice("request", "The item was removed.", "remove")
        _ = the_list.close(MORTY.id, item.id, "Removed by nate.", source=list_records.PAGE_SOURCE, notice=notice)
        reopened = the_list.reopen(MORTY.id, item.id, source="morty")
        with patch.object(record_store, "write_text_atomic", wraps=atomic_file.write_text_atomic) as save:
            repeated = the_list.close(MORTY.id, item.id, "Removed by nate.", source=list_records.PAGE_SOURCE, notice=notice)
        save.assert_not_called()
        self.assertEqual(repeated, reopened)

    def test_parking_hides_the_item_until_its_time_without_changing_state(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING, "producer": BOB.id})
        self.assertEqual(self.command("park", "--id", item.id, "--until", "2026-11-17", "--source", "nate"), (0, "", ""))
        item = list_records.load(MORTY.id, item.id)
        self.assertEqual(item.parked_until, datetime(2026, 11, 17, 5, tzinfo=UTC))
        self.assertEqual(item.state, list_records.ItemState.WORKING)
        self.assertNotIn("| 1 |", self.command("list")[1])
        self.assertIn("| 1 |", self.command("list", "--include-parked")[1])
        self.assertIn("parked until 2026-11-17 |", self.command("list", "--include-parked")[1])
        with patch.object(the_list, "now", return_value=datetime(2026, 11, 17, 5, tzinfo=UTC)):
            self.assertIn("| 1 |", self.command("list")[1])
        self.assertEqual(self.command("park", "--id", item.id, "--until", "", "--source", "nate"), (0, "", ""))
        self.assertIs(list_records.load(MORTY.id, item.id).parked_until, list_records.NoTimestamp.UNSET)
        _ = the_list.park(MORTY.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source="morty")
        self.assertEqual(self.command("unpark", "--id", item.id, "--source", "morty"), (0, "", ""))
        self.assertIn(item.title, self.command("list")[1])

    def test_deliver_writes_a_fixed_status_that_the_cli_cannot_change(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING, "next_step": "Build the button."})
        live = START + timedelta(hours=1)
        self.assertEqual(self.command("add", "--item-type", "Task", "--title", "Ship it", "--owner", RUNNER.id, "--state", "Delivered",
                                      "--source", "nate"), (1, "", f"the_list: {the_list.DELIVER_COMMAND}\n"))
        self.assertEqual(self.command("update", "--id", item.id, "--state", "Delivered", "--source", "nate"),
                         (1, "", f"the_list: {the_list.DELIVER_COMMAND}\n"))
        self.assertEqual(self.command("deliver", "--id", item.id, "--how", "Open New item", "--where", " ",
                                      "--proof", "x", "--source", "nate"), (1, "", "the_list: --where needs one sentence.\n"))
        with patch.object(the_list, "now", return_value=live):
            self.assertEqual(self.command("deliver", "--id", item.id, "--how", "Open  New item at any scroll position.",
                                          "--where", "Each console page, top right", "--source", "nate"),
                             (0, f"{item.id} Working\n", ""))
        when = shown_time(live, labeled=True)
        lines = ("How: Open New item at any scroll position.", "Where: Each console page, top right.",
                 f"When: Delivered {when}.")
        unproved = list_records.load(MORTY.id, item.id)
        self.assertEqual((unproved.state, unproved.latest_status, unproved.next_step),
                         (list_records.ItemState.WORKING, "\n".join((the_list.NOT_PROVED, *lines)), "Build the button."))
        self.assertEqual(the_list.delivered_status_lines(unproved), ())
        self.assertEqual(unproved.proofs, ())
        with patch.object(the_list, "now", return_value=live):
            self.assertEqual(self.command("deliver", "--id", item.id, "--how", "Open New item at any scroll position.",
                                          "--where", "Each console page, top right.", "--proof",
                                          "morty scrolled the live List page and saw the button.", "--source", "nate"),
                             (0, f"{item.id} Delivered\n", ""))
        delivered = list_records.load(MORTY.id, item.id)
        proof = "Proof: morty scrolled the live List page and saw the button."
        self.assertEqual((delivered.state, delivered.latest_status, delivered.next_step, delivered.eta),
                         (list_records.ItemState.DELIVERED, "\n".join(("Done.", *lines, proof)), "Nothing is open.",
                          list_records.EtaStatus.DELIVERED))
        self.assertEqual(the_list.delivered_status_lines(delivered), (*lines, proof))
        for change in (("--latest-status", "Shipped."), ("--next-step", "Watch it."),
                       ("--state", "Delivered", "--latest-status", "Shipped.")):
            with self.subTest(change=change):
                self.assertEqual(self.command("update", "--id", item.id, *change, "--source", "nate"),
                                 (1, "", f"the_list: {the_list.FIXED_DELIVERY}\n"))
        self.assertEqual(self.command("deliver", "--id", item.id, "--how", "a", "--where", "b", "--proof", "c",
                                      "--source", "nate"), (1, "", f"the_list: {the_list.FIXED_DELIVERY}\n"))
        self.assertEqual(self.command("update", "--id", item.id, "--state", "Delivered", "--source", "nate"),
                         (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id), delivered)
        self.assertEqual(self.command("update", "--id", item.id, "--state", "Working", "--eta", "Nov 20",
                                      "--latest-status", "Reopened.", "--source", "nate"), (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, item.id).latest_status, "Reopened.")

    def test_deliver_writes_the_fixed_status_once_on_an_item_delivered_before_it(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING, "eta": START + timedelta(days=1)})
        first = START + timedelta(hours=2)
        with patch.object(the_list, "now", return_value=first):
            _ = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.DELIVERED,
                                                    "latest_status": "Ready for you"}, source="morty")
        with patch.object(the_list, "now", return_value=first + timedelta(hours=5)):
            _ = the_list.update(MORTY.id, item.id, {"title": "Deliver the page again"}, source="morty")
        for change in (("--latest-status", "Shipped."), ("--next-step", "Watch it.")):
            with self.subTest(change=change):
                self.assertEqual(self.command("update", "--id", item.id, *change, "--source", "morty"),
                                 (1, "", f"the_list: {the_list.FIXED_DELIVERY}\n"))
        self.assertEqual(self.command("deliver", "--id", item.id, "--how", "Open the page.", "--where", "The console.",
                                      "--source", "morty"), (1, "", f"the_list: {the_list.CONVERSION_PROOF}\n"))
        with patch.object(the_list, "now", return_value=first + timedelta(days=1)):
            self.assertEqual(self.command("deliver", "--id", item.id, "--how", "Open the page.", "--where",
                                          "The console.", "--proof", "nate opened it.", "--source", "morty"),
                             (0, f"{item.id} Delivered\n", ""))
        converted = list_records.load(MORTY.id, item.id)
        lines = ("How: Open the page.", "Where: The console.", f"When: Delivered {shown_time(first, labeled=True)}.",
                 "Proof: nate opened it.")
        self.assertEqual((converted.state, converted.latest_status, converted.next_step, converted.eta),
                         (list_records.ItemState.DELIVERED, "\n".join(("Done.", *lines)), "Nothing is open.",
                          list_records.EtaStatus.DELIVERED))
        self.assertEqual(the_list.delivered_status_lines(converted), lines)
        self.assertEqual(self.command("deliver", "--id", item.id, "--how", "a", "--where", "b", "--proof", "c",
                                      "--source", "morty"), (1, "", f"the_list: {the_list.FIXED_DELIVERY}\n"))
        self.assertEqual(self.command("update", "--id", item.id, "--latest-status", "Shipped.", "--source", "morty"),
                         (1, "", f"the_list: {the_list.FIXED_DELIVERY}\n"))
        self.assertEqual(list_records.load(MORTY.id, item.id), converted)

    def test_not_fixed_sets_a_delivered_report_item_to_working_with_nates_words(self) -> None:
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "sdlc/C7", "Check the scroll.")
        destination = the_list.file_report(MORTY.id, report, "Check the scroll", owner=RUNNER.id, producer=MORTY.id,
                                           unit="", source="nate")
        identity = f"L{destination.number}"
        plain = self.add(changes={"state": list_records.ItemState.DELIVERED})
        self.assertEqual(self.command("not-fixed", "--id", plain.id, "--words", "No.", "--reason", "It fails.",
                                      "--source", "morty"), (1, "", f"the_list: {the_list.NOT_FIXED_STATES}\n"))
        _ = the_list.update(MORTY.id, identity, {"state": list_records.ItemState.WORKING}, source="morty")
        self.assertEqual(self.command("not-fixed", "--id", identity, "--words", "No.", "--reason", "It fails.",
                                      "--source", "morty"), (1, "", f"the_list: {the_list.NOT_FIXED_STATES}\n"))
        # Item 941: Works closes a report, so not-fixed reopens a Delivered report before its check.
        delivered = the_list.update(MORTY.id, identity, {"state": list_records.ItemState.DELIVERED,
                                                         "next_step": "Scroll the List page.",
                                                         "eta": list_records.EtaStatus.DELIVERED}, source="morty")
        self.assertEqual((delivered.state, delivered.eta), (list_records.ItemState.DELIVERED, list_records.EtaStatus.DELIVERED))
        words = "doesn't work - i can't even scroll to try the functionality - don't mark it as delivered"
        for missing in (("--words", " ", "--reason", "It fails."), ("--words", words, "--reason", " ")):
            with self.subTest(missing=missing):
                self.assertEqual(self.command("not-fixed", "--id", identity, *missing, "--source", "morty")[0], 1)
        moment = START + timedelta(days=2)
        with patch.object(the_list, "now", return_value=moment):
            self.assertEqual(self.command("not-fixed", "--id", identity, "--words", words, "--reason",
                                          "nate said it on the Review page", "--source", "morty"),
                             (0, f"{identity} Working\n", ""))
        reopened = list_records.load(MORTY.id, identity)
        status = f'Not fixed: "{words}" nate said it on the Review page.'
        self.assertEqual((reopened.state, reopened.latest_status, reopened.next_step, reopened.eta),
                         (list_records.ItemState.WORKING, status, "", list_records.EtaStatus.NO_ETA_YET))
        change = reopened.log[-1]
        self.assertEqual((change.time, change.source, change.what), (moment, "morty", list_records.FieldChange(
            "Updated", {"state": list_records.ItemState.WORKING, "latest_status": status, "next_step": "",
                        "eta": list_records.EtaStatus.NO_ETA_YET})))
        self.assertEqual(self.command("not-fixed", "--id", identity, "--words", words, "--reason", "Again.",
                                      "--source", "morty"), (1, "", f"the_list: {the_list.NOT_FIXED_STATES}\n"))

        cases = ((list_records.EtaStatus.NOT_ASKED, words), (list_records.EtaStatus.PENDING, words),
                 (list_records.EtaStatus.DELIVERED, words), (START, words),
                 (list_records.EtaStatus.DELIVERED, "Cannot scroll. ".ljust(12000, "x")))
        for index, (eta, feedback) in enumerate(cases):
            with self.subTest(action="Studio Not fixed", eta=eta, length=len(feedback)):
                delivered = the_list.update(MORTY.id, identity, {"state": list_records.ItemState.DELIVERED,
                                            "next_step": "Scroll the List page.", "eta": eta}, source="morty")
                saved = the_list.check_report(MORTY.id, identity, list_records.ReportVerdict.NOT_FIXED, feedback,
                                              request=f"not-fixed-{index}", revision=delivered.repair_revision)
                expected = START if eta is START else list_records.EtaStatus.NO_ETA_YET
                self.assertEqual((saved.state, saved.eta), (list_records.ItemState.WORKING, expected))
                current = list_records.load(MORTY.id, identity)
                self.assertEqual(current.eta, expected)
                request = f"not-fixed-{index}"
                self.assertEqual(the_list.feedback_requests(current)[request].words, feedback)
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
                    list_page.deliver(list_page.RepairFeedbackDelivery(MORTY.id, identity, request))
                messages = [call.args[2] for call in sent.call_args_list if call.args[0] == MORTY.id]
                self.assertEqual(messages, [f"Studio: Not fixed for item {current.number}\n{feedback}"])

    def test_park_until_delivered_through_the_cli(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING})
        self.assertEqual(self.command("park", "--id", item.id, "--until", "delivered", "--source", "morty"),
                         (0, "", ""))
        parked = list_records.load(MORTY.id, item.id)
        self.assertIs(parked.parked_until, list_records.ParkUntilDelivered.DELIVERED)
        self.assertEqual(parked.log[-1].what, list_records.FieldChange("Parked", {"parked_until": parked.parked_until}))
        with patch.object(the_list, "now", return_value=START + timedelta(days=30)):
            self.assertNotIn(item.title, self.command("list")[1])
            self.assertIn("parked until delivered", self.command("list", "--include-parked")[1])
            self.assertEqual(self.command("deliver", "--id", item.id, "--how", "Open the page.", "--where", "The console.", "--proof", "nate opened it.", "--source", "morty"),
                             (0, f"{item.id} Delivered\n", ""))
            delivered = list_records.load(MORTY.id, item.id)
            self.assertIs(delivered.state, list_records.ItemState.DELIVERED)
            self.assertIs(delivered.parked_until, list_records.NoTimestamp.UNSET)
            notice = the_list.PageItemNotice("late", "Wait for delivery.", "park")
            with self.assertRaises(the_list.ActionChanged):
                _ = the_list.park(MORTY.id, item.id, list_records.ParkUntilDelivered.DELIVERED,
                                  source=list_records.PAGE_SOURCE, notice=notice)
            self.assertEqual(delivered.unread_since, START + timedelta(days=30))
            self.assertEqual(delivered.log[-1].what, list_records.UnparkedForDelivery(list_records.ItemDelivered.RECORDED))
            self.assertIn(item.title, self.command("list")[1])
            self.assertEqual(self.command("update", "--id", item.id, "--state", "Delivered", "--source", "morty"),
                             (0, "", ""))
            self.assertEqual(list_records.load(MORTY.id, item.id), delivered)

    def test_parking_reads_the_old_answer_and_a_new_answer_returns_to_answered(self) -> None:
        status = change_page.DeliveryStatus(self.root / "reviews")

        def answer(item_id: str, question_id: str, moment: datetime) -> None:
            with patch.object(the_list, "now", return_value=moment):
                request = list_records.PageRequest(f"ask-{question_id}", "question", "Is it ready?")
                _ = list_question_delivery.ask_question(MORTY.id, item_id, request, status)
                self.assertEqual(self.command("answer", item_id, "--question", question_id, "--text", "Yes.")[0], 0)

        def check(item_id: str, answers: set[str], chip: list_page.ListChip) -> None:
            saved = list_records.load(MORTY.id, item_id)
            unread = list_records.unread_answer_ids(saved)
            self.assertEqual(unread, answers)
            self.assertEqual(saved.marks, {list_records.ItemMark.NEW_ANSWER} if answers else set())
            self.assertIs(list_page.list_chip(saved.state, parked=the_list.parking_active(saved.parked_until, START),
                                              unread_answer=bool(unread), marks=saved.marks), chip)

        for until in (list_records.ParkUntilDelivered.DELIVERED, START + timedelta(days=1)):
            with self.subTest(until=until):
                item = self.add(changes={"state": list_records.ItemState.WORKING})
                answer(item.id, "Q1", START)
                check(item.id, {"Q1"}, list_page.ListChip.ANSWERED)
                with patch.object(the_list, "now", return_value=START + timedelta(minutes=1)):
                    _ = the_list.park(MORTY.id, item.id, until, source="nate")
                check(item.id, set(), list_page.ListChip.PARKED)
                answer(item.id, "Q2", START + timedelta(minutes=2))
                check(item.id, {"Q2"}, list_page.ListChip.ANSWERED)

    def test_legacy_park_receipt_reads_an_older_answer(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING})
        until = START + timedelta(days=1)
        _ = the_list.park(MORTY.id, item.id, until, source="nate")
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = list_question_delivery.ask_question(MORTY.id, item.id, list_records.PageRequest("ask", "question", "Is it ready?"), status)
        with patch.object(the_list, "now", return_value=START + timedelta(minutes=1)):
            self.assertEqual(self.command("answer", item.id, "--question", "Q1", "--text", "Yes.")[0], 0)
        self.assertEqual(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)), {"Q1"})

        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        receipt = {"time": (START + timedelta(minutes=2)).isoformat(), "source": list_records.PAGE_SOURCE,
                   "receipt": {"request": "park-again", "action": "park", "words": "Parked until tomorrow."}}
        with path.open("a", encoding="utf-8") as log:
            _ = log.write(f"\n- {json.dumps(receipt)}\n")
        saved = list_records.load(MORTY.id, item.id)
        self.assertTrue(the_list.has_park_receipt(saved, "park-again"))
        self.assertEqual(saved.parked_until, until)
        self.assertEqual(list_records.unread_answer_ids(saved), set())

    def test_delivery_does_not_clear_a_saved_date(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING})
        date = "2026-11-17"
        zone = ZoneInfo("America/New_York")
        with (patch.object(the_list, "user_zone", return_value=zone),
              patch.object(list_records, "user_zone", return_value=zone)):
            moment = datetime(2026, 11, 17, tzinfo=zone)
            parked = the_list.park(MORTY.id, item.id, moment, source="morty")
            path = list_records.folder(MORTY.id) / f"{item.id}.md"
            encoded = path.read_text()
            old = encoded.replace(moment.isoformat(), date)
            self.assertNotEqual(encoded, old)
            _ = path.write_text(old)
            self.assertEqual(list_records.load(MORTY.id, item.id), parked)
            delivered = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
            self.assertEqual(delivered.parked_until, moment)
            self.assertNotIn(item.title, self.command("list")[1])
            self.assertFalse(any(isinstance(entry.what, list_records.Unparked) for entry in delivered.log))

    def test_load_decodes_an_item_again_only_after_a_change(self) -> None:
        item = self.add("Keep the decoded item")
        first = list_records.load(MORTY.id, item.id)
        with patch.object(list_records, "decode_item", side_effect=AssertionError("an unchanged item was decoded again")):
            self.assertIs(list_records.load(MORTY.id, item.id), first)
            self.assertIs(next(row for row in the_list.records(MORTY.id) if row.id == item.id), first)
        _ = the_list.update(MORTY.id, item.id, {"title": "Keep the new title"}, source="nate")
        self.assertEqual(list_records.load(MORTY.id, item.id).title, "Keep the new title")
        # A date with no time takes the user zone, so a new zone decodes the item again.
        with (patch.object(list_records, "user_zone", return_value=ZoneInfo("Asia/Tokyo")),
              patch.object(list_records, "decode_item", side_effect=AssertionError("decoded again")),
              self.assertRaisesRegex(AssertionError, "decoded again")):
            _ = list_records.load(MORTY.id, item.id)

    def test_load_reads_an_item_when_the_zone_setting_cannot_be_read(self) -> None:
        item = self.add("Read without a zone")
        unusable = conf.Unusable("user_zone.conf: zone='<missing>'")
        with patch.object(list_records, "user_zone", side_effect=unusable):
            first = list_records.load(MORTY.id, item.id)
            self.assertEqual(first.title, "Read without a zone")
            # With no zone to compare, the item is not kept, so each load decodes it again.
            self.assertIsNot(list_records.load(MORTY.id, item.id), first)

    def test_legacy_repeat_reads_its_allowance_at_each_load(self) -> None:
        code, output, errors = self.add_scheduled(datetime(2026, 11, 30, 17, tzinfo=UTC).isoformat(),
                                                  "--repeat", "FREQ=DAILY;COUNT=4")
        self.assertEqual((code, errors), (0, ""))
        identity = output.splitlines()[-1]
        store = record_store.NumberedRecords(MORTY.id, "list", "L", "list item", list_records.ListError)
        fields, body = store.read(identity)
        legacy = cast(dict[str, object], json.loads(fields["schedule"]))
        del legacy["run_allowance"]
        fields["schedule"] = json.dumps(legacy)
        store.write(identity, fields, body)
        allowances: list[int] = []
        settings = self.list_config.read_text()
        for limit in (4, 2):
            _ = self.list_config.write_text(settings.replace("series_run_limit=730", f"series_run_limit={limit}"))
            series = list_records.load(MORTY.id, identity).schedule
            assert isinstance(series, list_records.ScheduledSeries)
            allowances.append(series.run_allowance)
        # The text stays the same, so only a fresh decode reads the new setting.
        self.assertEqual(allowances, [4, 2])

    def test_unpark_clears_active_parking_and_saves_one_notice(self) -> None:
        item = self.add(changes={"state": list_records.ItemState.WORKING})
        parked = the_list.park(MORTY.id, item.id, START + timedelta(days=1), source="nate")
        words = "List page: nate unparked item 1."
        notice = the_list.PageItemNotice("unpark-1", words, "unpark")
        with patch.object(record_store, "write_text_atomic", wraps=atomic_file.write_text_atomic) as save:
            result = the_list.unpark(MORTY.id, item.id, source=list_records.PAGE_SOURCE, notice=notice)
        save.assert_called_once()
        self.assertEqual(result, the_list.SavedEdit(parked, list_records.load(MORTY.id, item.id)))
        saved = result.item
        self.assertIs(saved.parked_until, list_records.NoTimestamp.UNSET)
        self.assertEqual(saved.state, parked.state)
        self.assertEqual(saved.log[-2].what, list_records.Unparked())
        self.assertEqual(saved.log[-1].what, list_records.PageFeedback("unpark-1", words, action="unpark"))
        self.assertEqual(len(saved.log), len(parked.log) + 2)
        self.assertEqual(the_list.unpark(MORTY.id, item.id, source=list_records.PAGE_SOURCE, notice=notice),
                         the_list.UnchangedEdit(saved))

        parked_again = the_list.park(MORTY.id, item.id, START + timedelta(days=2), source="nate")
        self.assertEqual(the_list.unpark(MORTY.id, item.id, source=list_records.PAGE_SOURCE, notice=notice),
                         the_list.UnchangedEdit(parked_again))

    def test_unpark_without_active_parking_changes_nothing(self) -> None:
        item = self.add()
        expired = the_list.park(MORTY.id, item.id, START, source="nate")
        plain = self.add()
        with patch.object(record_store, "write_text_atomic", wraps=atomic_file.write_text_atomic) as save:
            for current in (expired, plain):
                with self.subTest(item=current.id):
                    self.assertEqual(the_list.unpark(MORTY.id, current.id, source="nate"), the_list.UnchangedEdit(current))
                    self.assertEqual(list_records.load(MORTY.id, current.id), current)
        save.assert_not_called()

    def test_unpark_replays_a_receipt_without_a_saved_reason(self) -> None:
        item = self.add()
        _ = the_list.park(MORTY.id, item.id, START, source="nate")
        notice = the_list.PageItemNotice("unpark-1", "List page: nate unparked item 1.", "unpark")
        _ = the_list.unpark(MORTY.id, item.id, source=list_records.PAGE_SOURCE, notice=notice)
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        text = path.read_text()
        reason = ', "unpark_no_change": "expired"'
        self.assertIn(reason, text)
        _ = path.write_text(text.replace(reason, "", 1))

        parked = the_list.park(MORTY.id, item.id, START + timedelta(days=1), source="nate")
        replayed = the_list.unpark(MORTY.id, item.id, source=list_records.PAGE_SOURCE, notice=notice)
        self.assertEqual(replayed, the_list.UnchangedEdit(parked))
        self.assertEqual(the_list.unpark_no_change_reason(replayed.item, notice.request),
                         list_records.UnparkNoChangeReason.NO_ACTIVE_PARKING)

    def test_default_order_uses_waiting_unread_then_next_check(self) -> None:
        first = self.add("Later check", changes={"next_check": START + timedelta(hours=2)})
        second = self.add("Earlier check", changes={"next_check": START + timedelta(hours=1)})
        waiting = self.add("Needs nate", changes={"state": list_records.ItemState.WORKING, "marks": frozenset({list_records.ItemMark.NEEDS_ME})})
        _ = the_list.mark_read(MORTY.id, waiting.id, source="nate")
        read = self.add("Read check", changes={"next_check": START - timedelta(minutes=1)})
        _ = the_list.mark_read(MORTY.id, read.id, source="nate")
        output = self.command("list")[1]
        numbers = [int(line.split("|")[1].strip()) for line in output.splitlines()[2:]]
        self.assertEqual(numbers, [waiting.number, second.number, first.number, read.number])
        self.assertIn("check overdue", output)
        self.assertIn("●", output)
        self.assertIn("—", output)
        for check in (START - timedelta(minutes=1), START + timedelta(hours=1), list_records.CheckCondition("The review ends")):
            closed = self.add("Closed check", changes={"next_check": check})
            _ = the_list.close(MORTY.id, closed.id, "The user removed it", source="nate")
            row = next(line for line in self.command("list", "--all")[1].splitlines()
                       if line.startswith(f"| {closed.number} |"))
            self.assertEqual(row.split("|")[5].strip(), "Closed")

    def test_item_links_keep_conditions_and_refuse_cycles(self) -> None:
        first, second, third = self.add("First"), self.add("Second"), self.add("Third")
        self.assertEqual(self.command("update", "--id", second.id, "--blocked-by", "L1:Proof is available",
            "--related-to", "L3", "--source", "morty"), (0, "", ""))
        item = list_records.load(MORTY.id, second.id)
        self.assertEqual(item.blocked_by, (list_records.ItemDependency(first.number, "Proof is available"),))
        self.assertEqual(item.related_to, (third.number,))
        _ = the_list.update(MORTY.id, third.id, {"blocked_by": (list_records.ItemDependency(second.number, "Delivered"),)}, source="morty")
        for identity, dependency in ((first.id, "L3:Available"), (second.id, "L2:Available"),
                                     (first.id, "L999:Available"), (first.id, "L3:")):
            with self.subTest(identity=identity, dependency=dependency):
                path = list_records.folder(MORTY.id) / f"{identity}.md"
                before = path.read_bytes()
                self.assertEqual(self.command("update", "--id", identity, "--blocked-by", dependency, "--source", "morty")[0], 1)
                self.assertEqual(path.read_bytes(), before)
        item_path = list_records.folder(MORTY.id) / f"{second.id}.md"
        original_item = item_path.read_bytes()
        for target in (first, third):
            target_path = item_path.with_name(f"{target.id}.md")
            original_target = target_path.read_bytes()
            for data in (b"bad record", b"\xff", None):
                with self.subTest(target=target.id, data=data):
                    if data is None:
                        target_path.unlink()
                    else:
                        _ = target_path.write_bytes(data)
                    with patch.object(list_records, "load", wraps=list_records.load) as reads:
                        self.assertEqual(self.command("mark-read", "--id", second.id, "--source", "nate"), (0, "", ""))
                    self.assertEqual([call.args for call in reads.call_args_list], [(MORTY.id, second.id)])
                    self.assertIs(list_records.load(MORTY.id, second.id).unread_since, list_records.NoTimestamp.UNSET)
                    _ = the_list.update(MORTY.id, second.id, {"latest_status": "References need repair"}, source="morty")
                    links: the_list.ItemChanges = ({"blocked_by": item.blocked_by} if target == first
                                                   else {"related_to": item.related_to})
                    before = item_path.read_bytes()
                    with self.assertRaises(list_records.ListError):
                        _ = the_list.update(MORTY.id, second.id, links, source="morty")
                    self.assertEqual(item_path.read_bytes(), before)
                    with self.assertRaises(list_records.ListError):
                        _ = self.add("Invalid reference", changes=links)
                    self.assertFalse(item_path.with_name("L4.md").exists())
                    _ = target_path.write_bytes(original_target)
                    _ = item_path.write_bytes(original_item)
        _ = the_list.close(MORTY.id, first.id, "Stop tracking", source="nate")
        self.assertEqual(list_records.load(MORTY.id, second.id).blocked_by, item.blocked_by)
        self.assertEqual(self.command("update", "--id", second.id, "--blocked-by", "--related-to", "--source", "morty"), (0, "", ""))
        self.assertEqual(list_records.load(MORTY.id, second.id).blocked_by, ())

    def test_concurrent_writers_keep_numbers_and_all_changes(self) -> None:
        def create(number: int) -> int:
            return self.add(f"Item {number}").number
        with ThreadPoolExecutor(max_workers=4) as writers:
            numbers = list(writers.map(create, range(12)))
        self.assertEqual(set(numbers), set(range(1, 13)))

        def change(number: int) -> None:
            _ = the_list.update(MORTY.id, "L1", {"latest_status": f"Report {number}"}, source=f"owner {number}")
        with ThreadPoolExecutor(max_workers=4) as writers:
            _ = list(writers.map(change, range(12)))
        item = list_records.load(MORTY.id, "L1")
        self.assertEqual(len(item.log), 13)
        self.assertEqual({entry.source for entry in item.log[1:]}, {f"owner {number}" for number in range(12)})
        self.assertFalse(list(list_records.folder(MORTY.id).glob("*.tmp")))

    def test_atomic_failure_keeps_the_previous_record(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        before = path.read_bytes()
        with patch.object(os, "replace", side_effect=OSError("The disk refused replacement")):
            result, output, error = self.command("update", "--id", item.id, "--state", "Working", "--source", "morty")
        self.assertEqual((result, output), (1, ""))
        self.assertEqual(len(error.splitlines()), 1)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(list(path.parent.glob("*.tmp")))

    def test_invalid_records_keep_their_numbers_and_cache_sources(self) -> None:
        sources: list[Path] = []
        self.assertEqual(the_list.records(MORTY.id, sources=sources), [])
        self.assertEqual(sources, [list_records.folder(MORTY.id)])
        item = self.add()
        path = list_records.folder(MORTY.id) / "L2.md"
        for next_number, data in enumerate((b"bad", b"\xff"), start=3):
            with self.subTest(data=data):
                _ = path.write_bytes(data)
                sources.clear()
                errors = io.StringIO()
                with redirect_stderr(errors):
                    self.assertEqual(the_list.records(MORTY.id, sources=sources, tolerate_read_errors=True), [item])
                self.assertEqual(set(sources), {path.parent, path, path.parent / "L1.md"})
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertIn(str(path), errors.getvalue())
                with self.assertRaisesRegex(list_records.ListError, "L2"):
                    _ = the_list.records(MORTY.id)
                with self.assertRaises(list_records.ListError):
                    _ = list_records.load(MORTY.id, "L2")
                self.assertEqual(self.add().number, next_number)
                self.assertEqual(path.read_bytes(), data)
                (path.parent / f"L{next_number}.md").unlink()

    def test_display_scans_report_a_damaged_row_and_keep_its_neighbors(self) -> None:
        first = self.add("First item")
        damaged = self.add("Damaged item")
        last = self.add("Last item")
        path = list_records.folder(MORTY.id) / f"{damaged.id}.md"
        _ = path.write_text(path.read_text().replace('requested_by: "nate"', 'requested_by: "invalid requester"'))
        for review in (False, True):
            with self.subTest(review=review), redirect_stderr(io.StringIO()) as stderr:
                failures = record_store.RecordReadFailures()
                reported: list[Path] = []

                def report(row: Path, error: Exception) -> None:
                    self.assertIn("invalid requester", str(error))
                    reported.append(row)

                rows = (the_list.display_list_review_rows(sources=failures, aliases={}, on_read_error=report)
                        if review else the_list.display_list_records(include_closed=True, sources=failures,
                                                                    on_read_error=report))
                self.assertEqual([row.item.id for row in rows], [first.id, last.id])
                self.assertEqual(reported, [path])
                self.assertEqual(failures.unavailable, {path})
                self.assertEqual(stderr.getvalue(), "")
        with self.assertRaisesRegex(list_records.ListError, "invalid requester"):
            _ = list_records.load(MORTY.id, damaged.id)

    def test_report_reservation_and_filing_require_a_complete_list_scan(self) -> None:
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "sdlc/C1", "Check the change.")
        path = self.root / "report-number"
        destination = the_list.file_report(MORTY.id, report, "Check the change", owner=RUNNER.id, producer=MORTY.id,
                                           unit="", source="nate")
        folder = list_records.folder(destination.keeper)
        row = folder / f"L{destination.number}.md"
        before = row.read_bytes()
        counter = (folder / ".next-number").read_bytes()
        with patch.object(list_records, "load", side_effect=PermissionError("The row read failed.")):
            with self.assertRaisesRegex(list_records.IncompleteListScan, "The row read failed"):
                _ = the_list.moved_report_candidate(MORTY.id, report.evidence_key)
            with self.assertRaisesRegex(list_records.IncompleteListScan, "The row read failed"):
                _ = the_list.file_report(MORTY.id, report, "Check the change", owner=RUNNER.id, producer=MORTY.id,
                                         unit="", source="nate", reservation=path)
        self.assertEqual(row.read_bytes(), before)
        self.assertEqual((folder / ".next-number").read_bytes(), counter)
        self.assertEqual(list(folder.glob("L*.md")), [row])
        self.assertFalse(path.exists())
        self.assertEqual(self.notices, [])
        self.assertEqual(the_list.moved_report_candidate(MORTY.id, report.evidence_key), destination)
        self.assertEqual(the_list.file_report(MORTY.id, report, "Check the change", owner=RUNNER.id, producer=MORTY.id,
                                              unit="", source="nate", reservation=path), destination)
        self.assertEqual(the_list.review_reservation(path), destination)
        self.assertEqual((folder / ".next-number").read_bytes(), counter)

    def test_report_retry_keeps_the_former_keeper_after_the_native_write_stops(self) -> None:
        for case in ("typed reservation", "numeric reservation"):
            with (self.subTest(case=case),
                  patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / case)})):
                config = self.list_config.with_name("console.conf")
                _ = config.write_text(f"page.list.owner={MORTY.id}\n")
                native = investigation.write_record(RUNNER.id, "Check the report", "Keep the report.",
                                            waiting_why="The owner checks the report.")
                source = investigation.review_record_path(native.owner, native.id)
                evidence = f"investigation/{native.owner}/{native.id}"
                report = the_list.report_from_investigation(native, list_records.ReportKind.INVESTIGATION, evidence)

                def file_report(keeper: staff.StaffId, reservation: Path | the_list.NextNumber
                                ) -> list_destination.ListDestination:
                    return the_list.file_report(keeper, report, native.title, owner=RUNNER.id, producer=MORTY.id,
                                                unit="", source="nate", reservation=reservation)

                destination = file_report(MORTY.id, the_list.NextNumber.AVAILABLE)
                _ = config.write_text(f"page.list.owner={BOB.id}\n")
                reservation = self.root / case / "list-number"
                route = reservation.with_name("list-filing.json")
                _ = route.write_text(json.dumps({"keeper": BOB.id}))
                with patch.object(investigation, "_save", side_effect=OSError("The native write stopped.")):
                    with self.assertRaisesRegex(OSError, "The native write stopped"):
                        _ = investigation.file_on_list(source, lambda _: file_report(BOB.id, reservation))
                self.assertEqual(the_list.review_reservation(reservation), destination)
                self.assertIs(investigation.load(native.owner, native.id).list_destination,
                              investigation.NoListDestination.ABSENT)
                if case == "numeric reservation":
                    _ = reservation.write_text(f"{destination.number}\n")
                saved = investigation.file_on_list(source, lambda _: file_report(BOB.id, reservation))
                self.assertEqual(saved.list_destination, destination)
                self.assertEqual(the_list.review_reservation(reservation), destination)
                self.assertEqual(the_list.records(BOB.id, include_closed=True), [])
                row, = the_list.records(MORTY.id, include_closed=True)
                self.assertEqual((row.number, row.report), (destination.number, report))

    def test_numeric_review_reservation_recovers_the_saved_route_after_a_keeper_change(self) -> None:
        reservation = self.root / "list-number"
        route = reservation.with_name("list-filing.json")
        route_text = json.dumps({"keeper": MORTY.id})
        _ = route.write_text(route_text)

        def file(keeper: staff.StaffId) -> list_destination.ListDestination:
            return the_list.file_review_item(keeper, "Check the change", owner=RUNNER.id, producer=MORTY.id,
                                             unit="", words="", evidence="", review_key="sdlc/C1",
                                             source="nate", reservation=reservation, item_type=list_records.ItemType.TASK)

        with patch.object(the_list, "_save", side_effect=OSError("The List write stopped.")):
            with self.assertRaisesRegex(OSError, "The List write stopped"):
                _ = file(MORTY.id)
        destination = the_list.review_reservation(reservation)
        assert isinstance(destination, list_destination.ListDestination)
        _ = reservation.write_text(f"{destination.number}\n")
        _ = self.list_config.with_name("console.conf").write_text(f"page.list.owner={BOB.id}\n")
        route.unlink()
        with self.assertRaisesRegex(list_records.ListError, "cannot verify the keeper"):
            _ = file(BOB.id)
        self.assertEqual(the_list.records(MORTY.id, include_closed=True), [])
        self.assertEqual(the_list.records(BOB.id, include_closed=True), [])
        self.assertEqual(reservation.read_text(), f"{destination.number}\n")
        _ = route.write_text(route_text)
        self.assertEqual(file(BOB.id), destination)
        self.assertEqual(the_list.review_reservation(reservation), destination)
        self.assertEqual(the_list.records(BOB.id, include_closed=True), [])
        saved, = the_list.records(MORTY.id, include_closed=True)
        self.assertEqual((saved.number, saved.reviews), (destination.number, ("sdlc/C1",)))

    def test_invalid_fields_and_inputs_refuse_without_writing(self) -> None:
        item = self.add()
        path = list_records.folder(MORTY.id) / "L1.md"
        before = path.read_text()
        for field, old, new in (("state", "New", "Parked"), ("number", "1", "2"),
                                ("opened", START.isoformat(), "bad"), ("eta", "Not asked", "Tomorrow\nInvalid"),
                                ("closed", "", START.isoformat()), ("blocked_by", "[]", "[true]"),
                                ("reviews", "[]", "[true]"), ("reviews", "[]", '["C1", "C1"]')):
            with self.subTest(field=field):
                _ = path.write_text(before.replace(f"{field}: {json.dumps(old)}", f"{field}: {json.dumps(new)}"))
                with self.assertRaises(list_records.ListError):
                    _ = list_records.load(MORTY.id, item.id)
                _ = path.write_text(before)
        base, _, _ = before.partition("## Log\n\n")
        future = {"time": START.isoformat(), "source": "nate", "action": "Updated", "fields": {"unknown": "value"}}
        _ = path.write_text(base + "## Log\n\n- " + json.dumps(future) + "\n")
        the_list.save_item(list_records.item_store(MORTY.id), list_records.load(MORTY.id, item.id))
        self.assertEqual(json.loads(path.read_text().splitlines()[-1].removeprefix("- ")), future)
        _ = path.write_text(before)
        for fields in ({"eta": 1}, {"state": "Parked"}, {"working_count": "value"}, {"related_to": [True]}):
            with self.subTest(log_fields=fields):
                base, _, _ = before.partition("## Log\n\n")
                entry = {"time": START.isoformat(), "source": "nate", "action": "Updated", "fields": fields}
                _ = path.write_text(base + "## Log\n\n- " + json.dumps(entry) + "\n")
                with self.assertRaises(list_records.ListError):
                    _ = list_records.load(MORTY.id, item.id)
                _ = path.write_text(before)
        for args in (("add", "--item-type", "Task", "--title", "Bad\ntitle", "--owner", RUNNER.id, "--source", "nate"),
                     ("add", "--item-type", "Task", "--title", "Title", "--owner", "4bd6593c-bd3b-4de7-ae06-bd5186db2f4a", "--source", "nate"),
                     ("add", "--item-type", "Task", "--title", "Title", "--owner", RUNNER.id, "--number", "1", "--source", "nate"),
                     ("add", "--item-type", "Task", "--title", "Title", "--owner", RUNNER.id, "--producer", RUNNER.id, "--source", "nate"),
                     ("update", "--id", "L1", "--producer", "show", "--source", "morty"),
                     ("update", "--id", "L1", "--producer", "nobody", "--source", "morty"),
                     ("update", "--id", "../L1", "--title", "Title", "--source", "nate"),
                     ("update", "--id", "L1", "--next-check", "2026-11-16T19:00:00", "--source", "morty"),
                     ("update", "--id", "L1", "--eta", "2026-11-17T00:00:00+00:00/2026-11-16T00:00:00+00:00", "--source", "morty"),
                     ("update", "--id", "L1", "--title", "Changed", "--source", ""),
                     ("close", "--id", "L1", "--words", "", "--source", "nate")):
            with self.subTest(args=args):
                result, output, error = self.command(*args)
                self.assertEqual((result, output), (1, ""))
                self.assertEqual(len(error.splitlines()), 1)
                self.assertEqual(path.read_text(), before)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "missing"}):
            self.assertEqual(self.command("list"), (1, "", "the_list: the current session has no staff row\n"))
        with patch.dict(os.environ, {"CODEX_THREAD_ID": RUNNER.current_session}):
            self.assertEqual(self.command("list"), (1, "", "the_list: the current session must be a producer\n"))
        unit_item = self.add(changes={"owner": OWNER.id})
        for caller, foreign_item in ((OWNER, item), (RUNNER, unit_item)):
            with self.subTest(caller=caller.name), patch.dict(os.environ, {"CODEX_THREAD_ID": caller.current_session}):
                self.assertEqual(self.command("update", "--id", foreign_item.id, "--latest-status", "The plan is ready."),
                                 (1, "", f"the_list: {foreign_item.id} belongs to another owner. "
                                         + "An owner can change only its own items.\n"))
                self.assertEqual(list_records.load(MORTY.id, foreign_item.id), foreign_item)

    def test_shared_records_preserve_investigation_format_and_separate_folders(self) -> None:
        investigation_item = investigation.write_record(MORTY.id, "Find the cause", "Why?\n\n## Answer\n\nKeep this text.", waiting_why='The owner must complete the investigation.')
        item = self.add()
        self.assertEqual((investigation_item.id, item.id), ("I1", "L1"))
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        self.assertEqual(investigation.load(MORTY.id, investigation_item.id), investigation_item)
        path = investigation.folder(MORTY.id) / "I1.md"
        self.assertEqual(path.read_text().split("\n---\n\n", 1)[1], investigation_item.question + "\n\n## Answer\n\n")
        with patch.object(record_store, "write_text_atomic", wraps=atomic_file.write_text_atomic) as writes:
            _ = investigation.answer(MORTY.id, "I1", "Found it.")
            _ = the_list.update(MORTY.id, "L1", {"state": list_records.ItemState.WORKING}, source="morty")
        self.assertEqual({cast(Path, call.args[0]).parent for call in writes.call_args_list},
                         {investigation.folder(MORTY.id), list_records.folder(MORTY.id)})

    def test_create_records_refuses_an_absent_producer_on_a_closed_item(self) -> None:
        item = self.add(changes={"producer": OTHER.id})
        closed = the_list.close(MORTY.id, item.id, "Done", source="fixture")
        _ = staff.record_path().write_text(staff.StaffSnapshot((MORTY, RUNNER)).encode(), encoding="utf-8")
        with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / "migration")}):
            with self.assertRaisesRegex(list_records.ListError, f"{OTHER.id}:.*no current producer staff row"):
                the_list.create_records(MORTY.id, [closed])
            self.assertEqual(the_list.records(MORTY.id, include_closed=True), [])

    def test_create_records_validates_and_reserves_mortys_batch(self) -> None:
        item = self.add()
        self.enterContext(patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / "migration")}))
        typed = replace(item, number=50, owner=list_records.UnassignedOwner.NATE,
                        opened=list_records.NoTimestamp.UNSET, updated=list_records.NoTimestamp.UNSET,
                        eta=list_records.EtaDescription("About November 19; approval required"),
                        next_check=list_records.CheckCondition("After the owner supplies proof"))
        dependent = replace(typed, number=51, owner=list_records.UnassignedOwner.NOT_RECORDED,
                            related_to=(50,), blocked_by=(list_records.ItemDependency(50, "Proof is available"),))
        with self.assertRaisesRegex(list_records.ListError, "only morty's List folder"):
            the_list.create_records(OTHER.id, [dependent, typed])
        self.assertFalse(list_records.folder(OTHER.id).exists())
        with self.assertRaisesRegex(list_records.ListError, "only morty's List folder"):
            _ = the_list.add(OTHER.id, "Wrong keeper", owner=RUNNER.id, source="fixture", changes={})
        self.assertFalse(list_records.folder(OTHER.id).exists())
        with self.assertRaises(list_records.ListError):
            the_list.create_records(MORTY.id, [typed, replace(dependent, related_to=(999,))])
        self.assertEqual(the_list.records(MORTY.id), [])
        with self.assertRaisesRegex(list_records.ListError, "item numbers must be unique"):
            the_list.create_records(MORTY.id, [typed, typed])
        self.assertEqual(the_list.records(MORTY.id), [])
        _ = legacy_producer_fixture(OTHER.id, "claude:sonnet:high")
        with self.assertRaisesRegex(list_records.ListError, f"{OTHER.name}: retired producer"):
            the_list.create_records(MORTY.id, [typed, replace(dependent, producer=OTHER.id)])
        self.assertEqual(the_list.records(MORTY.id), [])
        the_list.create_records(MORTY.id, [dependent, typed])
        self.assertEqual(the_list.records(MORTY.id), [typed, dependent])
        self.assertEqual(self.add().number, 52)
        with self.assertRaisesRegex(list_records.ListError, "the next available number is L53"):
            the_list.create_records(MORTY.id, [replace(typed, number=49)])
        self.assertFalse((list_records.folder(MORTY.id) / "L49.md").exists())
        text = the_list.table(MORTY.id)
        self.assertIn("| nate |", text)
        self.assertIn("| Not recorded |", text)
        self.assertIn("About November 19; approval required", text)
        self.assertIn("check: After the owner supplies proof", text)
        for text_eta in ("2026-11-20/2026-11-19", "2026-11-99/2026-11-19", "Paused for review"):
            with self.subTest(text_eta=text_eta):
                changed = the_list.update(MORTY.id, "L50", {"eta": list_records.EtaDescription(text_eta)}, source="morty")
                self.assertEqual(list_records.load(MORTY.id, "L50"), changed)
                self.assertIn('eta_kind: "text"', (list_records.folder(MORTY.id) / "L50.md").read_text())
        for eta, expected in (("2026-11-19 (planned)", "2026-11-19 (planned)"),
                              ("Pending (check 18:00 EST)", "Pending (check 18:00 EST)"),
                              ("Paused", "No ETA yet")):
            with self.subTest(eta=eta):
                self.assertEqual(list_records.eta_text(list_records.eta_value(eta)), expected)
        with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": ""}):
            self.assertEqual(list_records.folder(MORTY.id), self.root / ".local/state/showrunner" / MORTY.id / "list")
            self.assertEqual(update_registration.outstanding_path(update_registration.ProducerQuestions(MORTY)),
                             record_store.state_root() / "outstanding" / f"{MORTY.id}.json")
            self.assertEqual(investigation.state_root(), record_store.state_root())

    def queue_rows(self, owner: staff.StaffId) -> list[tuple[list_records.ItemState, int | None, str, str | None]]:
        rows = the_list.owner_queue(owner, the_list.records(MORTY.id), staff.snapshot())
        return [(row.part, row.place, row.item.id, row.mark) for row in rows]

    def test_reserved_numbers_survive_a_stop_before_add(self) -> None:
        self.assertEqual(the_list.reserve_numbers(MORTY.id, 0), ())
        first, second, unused = the_list.reserve_numbers(MORTY.id, 3)
        self.assertEqual((first.number, second.number, unused.number), (1, 2, 3))
        self.assertEqual(the_list.records(MORTY.id), [])
        with self.assertRaisesRegex(list_records.ListError, "not reserved"):
            _ = self.add(number=the_list.ReservedNumber(4))
        with patch.object(record_store.NumberedRecords, "write", side_effect=OSError("stop")), self.assertRaises(OSError):
            _ = self.add(number=second)
        self.assertEqual(self.add(number=the_list.ReservedNumber(2)).number, 2)
        with self.assertRaisesRegex(list_records.ListError, "already exists"):
            _ = self.add(number=second)
        self.assertEqual(self.add(number=first).number, 1)
        self.assertEqual(self.add().number, 4)
        self.assertEqual([item.number for item in the_list.records(MORTY.id)], [1, 2, 4])

    def test_wait_after_saves_all_links_once(self) -> None:
        words = "After unit/phase"
        for state in (list_records.ItemState.QUEUED, list_records.ItemState.WORKING):
            with self.subTest(state=state):
                first, second = self.add(), self.add()
                item = self.add(changes={"state": state, "next_step": "Check the plan."})
                numbers = (first.number, second.number, first.number)
                linked = the_list.wait_after(MORTY.id, item.id, numbers, "", source="runner")
                self.assertEqual(the_list.after_numbers(linked), numbers[:2])
                self.assertEqual(len(linked.log), len(item.log) + 1)
                self.assertEqual(list_records.ItemMark.BLOCKED in linked.marks, state is list_records.ItemState.WORKING)
                for target in (first, item):
                    with self.assertRaisesRegex(list_records.ListError, "circle"):
                        _ = the_list.wait_after(MORTY.id, target.id, (item.number,), "", source="runner")
                updated = the_list.wait_after(MORTY.id, item.id, numbers, words, source="runner")
                self.assertEqual(updated.next_step, "Check the plan.\n" + words)
                event = updated.log[-1].what
                assert isinstance(event, list_records.FieldChange)
                self.assertEqual(event.fields.get("next_step"), updated.next_step)
                self.assertIn(list_records.ItemMark.BLOCKED, updated.marks)
                self.assertEqual(the_list.wait_after(MORTY.id, item.id, numbers, words, source="runner"), updated)
        before, queued = self.add(), self.add(changes={"state": list_records.ItemState.QUEUED})
        _ = the_list.wait_after(MORTY.id, queued.id, (before.number,), "", source="runner")
        _ = the_list.close(MORTY.id, before.id, "Done.", source="runner")
        self.assertIs(list_records.load(MORTY.id, queued.id).state, list_records.ItemState.QUEUED)
        queued = self.add(changes={"state": list_records.ItemState.QUEUED})
        held = the_list.wait_after(MORTY.id, queued.id, (), words, source="runner")
        self.assertIn(list_records.ItemMark.BLOCKED, held.marks)
        self.assertEqual(held.next_step, words)

        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        target = self.add(changes={"item_type": ItemType.BUG})
        for extra in ("", words):
            with self.subTest(extra=extra):
                item = self.add(changes={"item_type": ItemType.BUG, "state": ItemState.WORKING})
                linked = the_list.wait_after(MORTY.id, item.id, (target.number,), extra, source="runner")
                self.assertEqual(list_records.load(MORTY.id, item.id), linked)
                self.assertEqual(the_list.after_numbers(linked), (target.number,))
                self.assertIs(linked.state, ItemState.QUEUED)
                self.assertEqual(list_records.ItemMark.BLOCKED in linked.marks, bool(extra))
                self.assertEqual(linked.next_step, extra)

    def test_queue_row_end_by_state_owner_and_origin(self) -> None:
        state = list_records.ItemState
        for end in the_list.QueueRowEnd:
            for initial in state:
                for owner in (RUNNER.id, OWNER.id):
                    for made in (True, False):
                        with self.subTest(end=end, initial=initial, owner=owner, made=made):
                            changes: the_list.ItemChanges = {"state": initial}
                            if initial is state.SCHEDULED:
                                changes["schedule"] = list_records.ScheduledRun(START, "Check the plan.")
                            if initial is state.ANSWERED:
                                changes["item_type"] = list_records.ItemType.QUESTION
                            if initial is state.CLOSED:
                                changes["state"] = state.NEW
                            item = self.add(changes=changes)
                            if initial is state.CLOSED:
                                item = the_list.close(MORTY.id, item.id, "Finished.", source="runner")
                            if initial is state.QUEUED:
                                item = the_list.queue_item(MORTY.id, item.id, top=False, source="runner")
                            row = f"{owner}/{item.number}"

                            def finish() -> list_records.ListItem:
                                return the_list.end_queue_row(MORTY.id, item.id, row, end, owner=owner,
                                                              made=made, source="runner")

                            ended = finish()
                            self.assertEqual(ended.log[-1].what, list_records.QueueDone(row))
                            self.assertEqual(finish(), ended)
                            if owner == RUNNER.id and end is the_list.QueueRowEnd.OPENED and initial is state.QUEUED:
                                self.assertEqual((ended.state, ended.eta, ended.working_count),
                                                 (state.WORKING, list_records.EtaStatus.NO_ETA_YET, item.working_count))
                            elif (owner == RUNNER.id and end is the_list.QueueRowEnd.REMOVED and made
                                  and initial in (state.NEW, state.QUEUED)):
                                self.assertEqual((ended.state, ended.closing_words, ended.closed_by),
                                                 (state.CLOSED, "Removed with /unit:queue clear", "runner"))
                            else:
                                self.assertEqual(replace(ended, log=ended.log[:-1]), item)
                            self.assertEqual(item.id in queue_order.read(RUNNER.id), ended.state is state.QUEUED)

    def test_queue_row_start_keeps_the_eta_and_working_count(self) -> None:
        item = replace(self.add(), working_count=3)
        the_list.save_item(list_records.item_store(MORTY.id), item)
        started = the_list.start_item(MORTY.id, item.id, {"eta": START}, source="runner")
        self.assertEqual(started.working_count, item.working_count)
        _ = the_list.queue_item(MORTY.id, item.id, top=False, source="runner")
        for _ in range(2):
            opened = the_list.end_queue_row(MORTY.id, item.id, f"{RUNNER.id}/1", the_list.QueueRowEnd.OPENED,
                                            owner=RUNNER.id, made=False, source="runner")
            self.assertEqual((opened.eta, opened.working_count), (START, item.working_count))

    def test_queue_row_end_of_a_task_in_the_new_model(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        state = list_records.ItemState
        for end, after in ((the_list.QueueRowEnd.OPENED, state.WORKING), (the_list.QueueRowEnd.REMOVED, state.CLOSED)):
            with self.subTest(end=end):
                item = self.add(changes={"item_type": list_records.ItemType.TASK})
                _ = the_list.queue_item(MORTY.id, item.id, top=False, source="runner")
                self.assertEqual(queue_order.read(RUNNER.id), (item.id,))
                ended = the_list.end_queue_row(MORTY.id, item.id, f"{RUNNER.id}/{item.number}", end,
                                               owner=RUNNER.id, made=True, source="runner")
                self.assertIs(ended.state, after)
                self.assertEqual(queue_order.read(RUNNER.id), ())

    def test_queue_row_retry_repairs_the_order_once(self) -> None:
        item = the_list.queue_item(MORTY.id, self.add().id, top=False, source="runner")
        row = f"{RUNNER.id}/1"

        def finish() -> list_records.ListItem:
            return the_list.end_queue_row(MORTY.id, item.id, row, the_list.QueueRowEnd.OPENED,
                                          owner=RUNNER.id, made=True, source="runner")

        with patch.object(queue_order, "write", side_effect=OSError("stop")), self.assertRaises(OSError):
            _ = finish()
        saved = list_records.load(MORTY.id, item.id)
        self.assertTrue(the_list.queue_row_ended(saved, row))
        self.assertIs(saved.state, list_records.ItemState.WORKING)
        self.assertEqual(finish(), saved)
        self.assertEqual(queue_order.read(RUNNER.id), ())
        queued = the_list.queue_item(MORTY.id, item.id, top=False, source="runner")
        self.assertEqual(finish(), queued)
        self.assertEqual(queue_order.read(RUNNER.id), (item.id,))

    def test_concurrent_queue_row_ends_write_one_entry(self) -> None:
        for owner in (RUNNER.id, OWNER.id):
            item = the_list.queue_item(MORTY.id, self.add().id, top=False, source="runner")
            row = f"{owner}/1"

            def finish() -> list_records.ListItem:
                return the_list.end_queue_row(MORTY.id, item.id, row, the_list.QueueRowEnd.OPENED,
                                              owner=owner, made=True, source="runner")

            with ThreadPoolExecutor(max_workers=2) as writers:
                first, second = writers.submit(finish), writers.submit(finish)
                self.assertEqual(first.result(), second.result())
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual([entry.what for entry in saved.log].count(list_records.QueueDone(row)), 1)

    def test_queue_keeps_one_order_for_each_owner(self) -> None:
        first, second, third, fresh = (self.add(title) for title in ("First", "Second", "Third", "Fresh"))
        other = the_list.add(MORTY.id, "Other owner", owner=OWNER.id, source="nate", changes={})
        for item in (first, second, other):
            self.assertIs(the_list.queue_item(MORTY.id, item.id, top=False, source="runner").state,
                          list_records.ItemState.QUEUED)
        _ = the_list.queue_item(MORTY.id, third.id, top=True, source="runner")
        the_list.move_before(MORTY.id, second.id, third.id)
        changes: the_list.ItemChanges = {"eta": START.date() + timedelta(days=1), "work_group": "phases-l1103"}
        started = the_list.start_item(MORTY.id, first.id, changes, source="runner")
        self.assertEqual((started.state, started.work_group), (list_records.ItemState.WORKING, "phases-l1103"))
        working, queued, new = list_records.ItemState.WORKING, list_records.ItemState.QUEUED, list_records.ItemState.NEW
        self.assertEqual(self.queue_rows(RUNNER.id), [(working, None, first.id, None), (queued, 1, second.id, None),
                                                      (queued, 2, third.id, None), (new, None, fresh.id, None)])
        self.assertEqual(self.queue_rows(OWNER.id), [(queued, 1, other.id, None)])
        # The item goes back to the queue: it drops its work group and goes to the bottom.
        _ = the_list.queue_item(MORTY.id, first.id, top=False, source="runner")
        self.assertEqual(list_records.load(MORTY.id, first.id).work_group, "")
        self.assertEqual([row[2] for row in self.queue_rows(RUNNER.id)], [second.id, third.id, first.id, fresh.id])

        for model in list_settings.Model:
            list_settings.write_model(list_records.folder(MORTY.id), model)
            for unit in (OWNER.name, "unknown-unit", ""):
                with self.subTest(model=model, unit=unit):
                    item = self.add("Release notes", changes={"unit": unit, "state": queued, "item_type": ItemType.BUG})
                    self.assertIn(item.id, [row[2] for row in self.queue_rows(RUNNER.id)])
                    self.assertEqual(self.queue_rows(OWNER.id), [(queued, 1, other.id, None)])
                    self.assertEqual(list_records.load(MORTY.id, item.id).unit, unit)

    def test_queue_json_has_the_fixed_read_format(self) -> None:
        queued, fresh = self.add("Queued item"), self.add("New item")
        _ = the_list.queue_item(MORTY.id, queued.id, top=False, source="runner")
        _ = the_list.make_top_priority(MORTY.id, fresh.id)
        self.assertEqual(self.command("queue", "--owner", RUNNER.id, "--json")[0], 0)
        read = cast(object, json.loads(self.command("queue", "--owner", RUNNER.id, "--json")[1]))
        self.assertEqual(read, {"owner": RUNNER.id, "items": [
            {"id": queued.id, "title": "Queued item", "state": "Queued", "place": 1, "work_group": None,
             "mark": None, "top": False},
            {"id": fresh.id, "title": "New item", "state": "New", "place": None, "work_group": None,
             "mark": None, "top": True}]})
        self.assertEqual(self.command("queue", "--owner", OWNER.id), (0, "The queue is empty.\n", ""))

    def test_queue_read_uses_the_model_after_admission(self) -> None:
        item = self.add()
        _ = the_list.queue_item(MORTY.id, item.id, top=False, source="runner")

        @contextmanager
        def switch_before_entry() -> Generator[admission.Admission]:
            list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
            yield admission.Admission.ADMITTED

        with patch.object(admission, "operation", switch_before_entry):
            code, output, errors = self.command("queue", "--owner", RUNNER.id, "--json")
        self.assertEqual((code, errors), (0, ""))
        result = cast(dict[str, list[dict[str, str]]], json.loads(output))
        self.assertEqual([(row["id"], row["action"]) for row in result["items"]], [(item.id, "take")])

    def test_queue_read_leaves_out_question_items(self) -> None:
        task = self.add("A task")
        _ = self.add("Question: why is a unit paused", changes={"item_type": list_records.ItemType.QUESTION})
        self.assertEqual(self.queue_rows(RUNNER.id), [(list_records.ItemState.NEW, None, task.id, None)])

    def test_queue_keeps_the_state_and_place_when_commands_set_and_clear_marks(self) -> None:
        send = self.enterContext(patch.object(list_page, "deliver_studio_notice"))
        existing = self.add("Already queued")
        _ = the_list.queue_item(MORTY.id, existing.id, top=False, source="nate")
        for state, place in ((list_records.ItemState.NEW, None), (list_records.ItemState.QUEUED, 2),
                             (list_records.ItemState.WORKING, None)):
            with self.subTest(state=state):
                if state is list_records.ItemState.NEW:
                    before = {item.id for item in the_list.records(MORTY.id)}
                    self.assertEqual(self.command("add", "--item-type", "Task", "--title", "Needs approval",
                                                  "--owner", RUNNER.id, "--mark", "Paused", "--source", "nate")[0], 0)
                    item, = (item for item in the_list.records(MORTY.id) if item.id not in before)
                    self.assertEqual((item.state, item.marks), (state, {"Paused"}))
                    self.assertEqual(self.command("update", "--id", item.id, "--clear-mark", "Paused",
                                                  "--source", "nate"), (0, "", ""))
                else:
                    item = self.add(changes={"state": list_records.ItemState.WORKING,
                                             "eta": list_records.EtaStatus.NO_ETA_YET})
                    if state is list_records.ItemState.QUEUED:
                        item = the_list.queue_item(MORTY.id, item.id, top=False, source="nate")
                prior = self.queue_rows(RUNNER.id)
                marks = ("Paused", "Blocked", "New answer", "Needs me")
                for index, mark in enumerate(marks, 1):
                    fields = {"Blocked": ("--blocked-by", f"{existing.id}:shipped"),
                              "Needs me": ("--needs-me-sentence", "Choose the tags.")}.get(mark, ())
                    self.assertEqual(self.command("update", "--id", item.id, "--mark", mark, *fields,
                                                  "--source", "nate"), (0, "", ""))
                    saved = list_records.load(MORTY.id, item.id)
                    self.assertEqual((saved.state, saved.marks), (state, set(marks[:index])))
                    self.assertIn((state, place, item.id, mark), self.queue_rows(RUNNER.id))
                for index in range(len(marks) - 1, -1, -1):
                    self.assertEqual(self.command("update", "--id", item.id, "--clear-mark", marks[index],
                                                  "--source", "nate"), (0, "", ""))
                    saved = list_records.load(MORTY.id, item.id)
                    self.assertEqual((saved.state, saved.marks), (state, set(marks[:index])))
                    visible = marks[index - 1] if index else None
                    self.assertIn((state, place, item.id, visible), self.queue_rows(RUNNER.id))
                self.assertEqual(self.queue_rows(RUNNER.id), prior)
        self.assertEqual(send.call_count, 4)

        for keeper, producer, options, expected, receives in (
            (MORTY, MORTY, (), list_records.EtaStatus.NO_ETA_YET, True),
            (MORTY, MORTY, ("--eta", "Nov 20"), date(2026, 11, 20), False),
            (MORTY, MORTY, ("--eta", "No ETA yet"), list_records.EtaStatus.NO_ETA_YET, False),
            (BOB, OTHER, (), list_records.EtaStatus.NO_ETA_YET, True),
        ):
            with self.subTest(keeper=keeper.name, producer=producer.name, options=options):
                send.reset_mock()
                item = self.add(changes={"state": list_records.ItemState.WORKING, "eta": START,
                                         "producer": producer.id,
                                         "marks": frozenset({list_records.ItemMark.PAUSED})})
                if keeper is not MORTY:
                    copy_list_item(item.id, source_keeper=MORTY.id, destination_keeper=keeper.id)
                command = ("update", "--keeper", keeper.id, "--id", item.id, "--clear-mark", "Paused", "--source", "nate")
                self.assertEqual(self.command(*command, *options), (0, "", ""))
                saved = list_records.load(keeper.id, item.id)
                self.assertEqual((saved.state, saved.marks, saved.eta), (item.state, set(), expected))
                notices = the_list.feedback_requests(saved)
                if receives:
                    [notice] = notices.values()
                    self.assertEqual(notice.recipient, producer.id)
                    self.assertIs(notice.origin, list_records.PageNoticeOrigin.CLI)
                    self.assertEqual(saved.log[-1].source, MORTY.name)
                    self.assertEqual(notice.words, f"{item.id} left Paused. Ask {RUNNER.name} for the new ETA. "
                                     + "`~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py update "
                                     + f'--keeper {keeper.id} --id {item.id} --eta "<Mon D HH:MM ZONE>" '
                                     + f"--source {producer.name}`")
                    send.assert_called_once_with(keeper.id, item.id, notice.request)
                else:
                    self.assertEqual(notices, {})
                    send.assert_not_called()
                self.assertEqual(self.command(*command, *options), (0, "", ""))
                self.assertEqual(the_list.feedback_requests(list_records.load(keeper.id, item.id)), notices)
                self.assertEqual(send.call_count, int(receives))
                if receives:
                    [notice] = notices.values()
                    _, _, *args = shlex.split(notice.words.split("`")[1].replace("<Mon D HH:MM ZONE>", "Nov 20 12:30 EST"))
                    with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": producer.current_session}):
                        self.assertEqual(self.command(*args), (0, "", ""))
                    self.assertEqual(list_records.load(keeper.id, item.id).eta,
                                     datetime(2026, 11, 20, 17, 30, tzinfo=UTC))
                    if keeper is not MORTY:
                        self.assertEqual(list_records.load(MORTY.id, item.id), item)

        with self.subTest(action="Studio Unpause"):
            item = self.add(changes={"state": list_records.ItemState.WORKING, "eta": START, "producer": BOB.id,
                                     "marks": frozenset({list_records.ItemMark.PAUSED})})
            saved = the_list.unpause_item(MORTY.id, item.id, "unpause")
            self.assertEqual((saved.eta, saved.marks), (list_records.EtaStatus.NO_ETA_YET, set()))
            notice = the_list.feedback_requests(saved)["unpause"]
            self.assertEqual(notice.recipient, BOB.id)
            self.assertEqual(the_list.unpause_item(MORTY.id, item.id, "unpause"), saved)

        for owner in (list_records.UnassignedOwner.NOT_RECORDED, list_records.UnassignedOwner.NATE):
            with self.subTest(action="unpause without a staff owner", owner=owner):
                item = the_list.add(MORTY.id, "Resume work without a staff owner", owner=owner, source="nate",
                                    changes={"state": list_records.ItemState.WORKING, "eta": START,
                                             "marks": frozenset({list_records.ItemMark.PAUSED})})
                saved = the_list.unpause_item(MORTY.id, item.id, "unpause")
                self.assertEqual((saved.eta, saved.marks, saved.owner), (list_records.EtaStatus.NO_ETA_YET, set(), owner))

        with self.subTest(action="unpause from a producer session"):
            item = self.add(changes={"state": list_records.ItemState.WORKING, "eta": START, "producer": OTHER.id,
                                     "marks": frozenset({list_records.ItemMark.PAUSED})})
            with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": OTHER.current_session}):
                self.assertEqual(self.command("update", "--id", item.id, "--clear-mark", "Paused"), (0, "", ""))
            event = list_records.load(MORTY.id, item.id).log[-1]
            self.assertEqual(event.source, OTHER.name)
            assert isinstance(event.what, list_records.PageFeedback)
            self.assertIs(event.what.origin, list_records.PageNoticeOrigin.CLI)

    def test_queue_commands_refuse_moves_outside_the_queue_rules(self) -> None:
        queued, fresh = self.add("Queued item"), self.add("New item")
        _ = the_list.queue_item(MORTY.id, queued.id, top=False, source="runner")
        with self.assertRaisesRegex(list_records.ListError, f"Both items must be Queued for {RUNNER.id}. {fresh.id} is New"):
            the_list.move_before(MORTY.id, queued.id, fresh.id)
        move = list_records.PageRequest(uuid4().hex, "queue-move", fresh.id)
        with self.assertRaises(the_list.ActionChanged):
            the_list.move_before(MORTY.id, queued.id, fresh.id, request=move)
        code, _, errors = self.command("update", "--id", fresh.id, "--state", "Queued", "--source", "morty")
        self.assertEqual((code, errors.strip()), (1, "the_list: " + the_list.QUEUE_COMMAND))
        with self.assertRaisesRegex(list_records.ListError, "A Working item needs an owner and an ETA"):
            _ = the_list.start_item(MORTY.id, fresh.id, {}, source="runner")
        _ = the_list.close(MORTY.id, fresh.id, "Not needed.", source="nate")
        with self.assertRaisesRegex(list_records.ListError, "reopen the Closed item"):
            _ = the_list.queue_item(MORTY.id, fresh.id, top=False, source="runner")

        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        for kind in (ItemType.TASK, ItemType.QUESTION):
            with self.subTest(kind=kind):
                item = the_list.add(MORTY.id, "Check the draft", owner=RUNNER.id, source="nate",
                                    changes={"item_type": kind, "state": ItemState.QUEUED}, from_unit_queue=True)
                reason = f"Work on now and Add to queue are unavailable for {item.id} with this type or model."
                with self.assertRaises(the_list.ActionChanged) as error:
                    _ = the_list.work_on_now(MORTY.id, item.id, uuid4().hex)
                self.assertEqual(str(error.exception), reason)
                self.assertEqual(list_records.load(MORTY.id, item.id), item)

    def test_a_showrunner_session_queues_and_starts_its_items(self) -> None:
        item = self.add()
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session}):
            self.assertEqual(self.command("queue", str(item.number), "--top"), (0, f"{item.id} Queued for {RUNNER.id}\n", ""))
            self.assertEqual(self.command("start", item.id, "--eta", "No ETA yet", "--work-group", "phases-l1103"),
                             (0, f"{item.id} Working\n", ""))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.state, saved.work_group, saved.log[-1].source),
                         (list_records.ItemState.WORKING, "phases-l1103", RUNNER.name))
        self.assertEqual(queue_order.read(RUNNER.id), ())


    def test_start_and_update_take_no_eta_yet(self) -> None:
        started, updated = self.add("Started item"), self.add("Updated item")
        no_time: the_list.ItemChanges = {"eta": list_records.EtaStatus.NO_ETA_YET}
        saved = the_list.start_item(MORTY.id, started.id, no_time, source="runner")
        self.assertEqual((saved.state, saved.eta), (list_records.ItemState.WORKING, list_records.EtaStatus.NO_ETA_YET))
        self.assertEqual(self.command("update", "--id", updated.id, "--state", "Working", "--eta", "No ETA yet",
                                      "--source", "morty"), (0, "", ""))
        saved = list_records.load(MORTY.id, updated.id)
        self.assertEqual((saved.state, saved.eta), (list_records.ItemState.WORKING, list_records.EtaStatus.NO_ETA_YET))

        with self.subTest(action="start with a Needs me mark"):
            item = self.add("Ask for a choice")
            self.assertEqual(self.command("update", "--id", item.id, "--state", "Working", "--mark", "Needs me",
                                          "--needs-me-sentence", "Choose the message.", "--source", "morty"), (0, "", ""))
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual((saved.state, saved.eta, saved.marks),
                             (list_records.ItemState.WORKING, list_records.EtaStatus.NO_ETA_YET, {list_records.ItemMark.NEEDS_ME}))

        with self.subTest(action="keep a legacy ETA description"):
            eta = list_records.EtaDescription("Nov 26")
            item = self.add(changes={"state": list_records.ItemState.WORKING, "eta": eta})
            self.assertEqual(self.command("update", "--id", item.id, "--owner", OWNER.id, "--source", "morty"),
                             (0, "", ""))
            self.assertEqual(self.command("start", item.id), (0, f"{item.id} Working\n", ""))
            self.assertEqual(list_records.load(MORTY.id, item.id).eta, eta)

        for eta in (list_records.EtaStatus.NOT_ASKED, list_records.EtaStatus.PENDING, list_records.EtaStatus.DELIVERED):
            with self.subTest(saved_working_eta=eta):
                item = self.add(f"Saved Working ETA {eta}", changes={"state": list_records.ItemState.WORKING, "eta": eta})
                code, output, errors = self.command("list")
                self.assertEqual((code, errors), (0, ""))
                [row] = [line for line in output.splitlines() if line.startswith(f"| {item.number} |")]
                self.assertEqual(row.split("|")[7].strip(), "No ETA yet")
                card = io.StringIO()
                with redirect_stdout(card):
                    self.assertEqual(the_list.goal_main(["set", item.id]), 0)
                self.assertIn("\nETA: No ETA yet\n", card.getvalue())
                self.assertEqual(list_records.load(MORTY.id, item.id), item)

if __name__ == "__main__":
    _ = unittest.main()
