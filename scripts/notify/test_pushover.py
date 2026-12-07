#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Tests for pushover.py: keys, request fields, and outcomes, with no network."""

from __future__ import annotations

import io
import json
import os
import platform
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib import conf
from scripts.notify import pushover
from scripts.notify.phone_footer import MESSAGE_MAX
from scripts.notify import review
from scripts.notify import push_texts
from scripts.notify import push_reference
from scripts.notify import question_pushes
from scripts.message import escalate, send
from scripts.production import staff, the_list
from scripts.notify import silence
from scripts.notify.test_review import FakeReviewer, verdict, with_footer
from scripts.production import record_store
from scripts.notify.user_action import (FIX, REFUSED_BEFORE_SENDING, ActionAllowed, ActionRefused, ActionRequired, ActionUnstated,
                         NoActionRequired, SessionLine, NO_SESSION_LINE, split_session, notification_header, parse_user_action, refused_at)
from scripts.whoami import agent_accounts

REAL_REVIEW = review.review
REAL_PARENT_SOURCE = pushover.parent_source
PARENT = "python test_pushover.py"

from scripts.notify.push_test_support import registered_send


KEPT_NOTE = push_texts.PushText(
    "fixture.admitted", PARENT, "note", "{title}", push_texts.NoActionNeeded(), "{body}",
    (push_texts.PushExample("fixture", {"title": "Build done", "body": "The build passed."}),),
    purpose="Test kept notes.",
)


def footed(message: str, sender: str = PARENT, template: str = "fixture.admitted") -> str:
    return with_footer(message, sender, template)


def approve(draft: review.Draft, revision: bool, *, text_id: str = "") -> review.ReviewOutcome:
    del revision, text_id
    return review.Approved(draft)


class UserActionTests(unittest.TestCase):
    def test_parse_each_action_state(self) -> None:
        self.assertEqual(parse_user_action(" Run the repair ", False), ActionRequired("Run the repair"))
        self.assertEqual(parse_user_action(None, True), NoActionRequired())
        self.assertEqual(parse_user_action(None, False), ActionUnstated())
        self.assertIsInstance(parse_user_action("run it", True), ActionRefused)

    def test_empty_and_placeholder_actions_are_refused(self) -> None:
        for text in ("", "   ", "none", "NONE", "n/a", "Nothing", "no action", "-"):
            with self.subTest(text=text):
                self.assertIsInstance(parse_user_action(text, False), ActionRefused)

    def test_action_policy_returns_named_allowed_and_refused_states(self) -> None:
        none = NoActionRequired()
        required = ActionRequired("reset Codex")
        self.assertEqual(refused_at(none, 0), ActionAllowed())
        self.assertIsInstance(refused_at(none, 1), ActionRefused)
        self.assertIsInstance(refused_at(none, 2), ActionRefused)
        for priority in (0, 1, 2):
            self.assertEqual(refused_at(required, priority), ActionAllowed())

    def test_session_header_is_parsed_and_kept_above_the_action(self) -> None:
        self.assertEqual(split_session("Session: Owner\nReason: stopped"), (SessionLine("Owner"), "Reason: stopped"))
        self.assertEqual(split_session("Reason: stopped"), (NO_SESSION_LINE, "Reason: stopped"))
        self.assertEqual(notification_header(ActionRequired("run it"), SessionLine("Owner")), "Session: Owner\nAction: run it")

    def test_messages_without_session_share_the_explicit_absence_state(self) -> None:
        entry = push_texts.PushText("test", "script", "note", "Done", push_texts.NoActionNeeded(),
                                   "The check passed.", (push_texts.PushExample("typical", {}),), purpose="Test.")
        rendered = push_texts.render_entry(entry, {})
        draft = review.Draft("script", "0", rendered.title, rendered.action, rendered.body, False)
        parsed = pushover.parse(["--no-action", rendered.title, rendered.body])
        assert parsed is not None
        self.assertIs(entry.session, NO_SESSION_LINE)
        self.assertIs(rendered.session, NO_SESSION_LINE)
        self.assertIs(push_texts.RenderedPush("test", "script", "note", rendered.title,
                                            rendered.action, rendered.body, {}).session, NO_SESSION_LINE)
        self.assertIs(draft.session, NO_SESSION_LINE)
        self.assertIs(review._draft(dict(review.draft_record(draft))).session, NO_SESSION_LINE)  # pyright: ignore[reportPrivateUsage]
        self.assertIs(parsed["session"], NO_SESSION_LINE)
        self.assertIs(split_session(rendered.body)[0], NO_SESSION_LINE)

    def test_notification_header_states_the_action(self) -> None:
        self.assertEqual(notification_header(ActionRequired("choose a branch")), "Action: choose a branch")
        self.assertEqual(notification_header(NoActionRequired()), "")


class ParentSourceTests(unittest.TestCase):
    def test_parent_source_reads_and_limits_the_parent_command(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(root)})))
        command = "python3 a-very-long-parent-command " + "x" * 100
        completed = subprocess.CompletedProcess(["ps"], 0, stdout=command + "\n", stderr="")
        with mock.patch("scripts.notify.pushover.subprocess.run", return_value=completed) as run:
            for limit in (80, 12):
                with self.subTest(limit=limit):
                    _ = write_config_fixture(root / "notify.conf", f"pushover.max_source_chars={limit}\n")
                    self.assertEqual(pushover.parent_source(), command[:limit])
        self.assertEqual(run.call_args.args[0][:3], ["ps", "-o", "args="])


class MacDeliveryTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment = {key: value for key, value in os.environ.items() if key != "NOTIFY_STATE_DIR"}
        environment["HOME"] = str(folder)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment, clear=True)))
        _ = self.enterContext(mock.patch.object(platform, "system", return_value="Darwin"))
        _ = self.enterContext(mock.patch.object(pushover, "LOG_FILE", folder / "log"))
        _ = self.enterContext(mock.patch.object(pushover, "parent_source", return_value="Mac unit"))
        _ = self.enterContext(mock.patch.object(pushover, "read_keys", side_effect=AssertionError("Mac read keys")))
        _ = self.enterContext(mock.patch.object(pushover, "post_message", side_effect=AssertionError("Mac posted locally")))
        _ = self.enterContext(mock.patch.object(silence, "keep_here", side_effect=AssertionError("Mac checked silence locally")))

    def test_deliver_asks_natedev_for_normal_and_blocked_pushes(self) -> None:
        replies = (("0", 0, "pushover: sent\n", ""),
                   ("2", 0, "pushover: sent, receipt fixture\n", ""),
                   ("2", 1, "", "pushover: refused: fixture refusal\n"))
        for priority, status, out, error in replies:
            with self.subTest(priority=priority, status=status):
                asked: list[tuple[list[str], str]] = []

                def asker(argv: Sequence[str], text: str) -> subprocess.CompletedProcess[str]:
                    asked.append((list(argv), text))
                    return subprocess.CompletedProcess(argv, status, stdout=out, stderr=error)

                draft = review.Draft("Mac unit", priority, "Build done", ActionRequired("Check the build"), "The build passed.", False)
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    code = pushover.deliver(draft, detail="reviewed", key="build", text_id="fixture.admitted", asker=asker)
                self.assertEqual((code, output.getvalue(), errors.getvalue()), (status, out, error))
                self.assertEqual(asked[0][0], [*silence.SSH, pushover.REMOTE + " deliver"])
                self.assertEqual(json.loads(asked[0][1]), {
                    "source": "Mac unit", "priority": priority, "title": "Build done",
                    "message": "Action: Check the build\nThe build passed.", "detail": "reviewed",
                    "key": "build", "text_id": "fixture.admitted", "due": "",
                    "header": "Action: Check the build",
                    "need": "blocked" if priority == "2" else "note", "reference": push_reference.NO_REFERENCE})
                asked.clear()
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    code = pushover.deliver(draft, detail="reviewed", key="build", text_id="fixture.admitted", asker=asker,
                                            silence_policy=silence.SilencePolicy.SEND_THROUGH_SILENCE)
                self.assertEqual(code, status)
                forwarded = cast(dict[str, str], json.loads(asked[0][1]))
                self.assertEqual(forwarded["silence_policy"], "send_through_silence")
                self.assertEqual(forwarded["priority"], priority)
        argv = ["--text-id", "session.needs_go", "--source", "Mac unit", "--value", "sender=Mac unit",
                "--value", "session=trunk", "--value", "item=412", "--value", "ask=A2", "--through-silence"]
        response = subprocess.CompletedProcess(argv, 0, stdout="pushover: sent\n", stderr="")
        with (self.subTest(template="session.needs_go"),
              mock.patch.object(the_list, "load", side_effect=AssertionError("Mac read the List")),
              mock.patch.object(pushover, "ask_natedev", return_value=response) as ask,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(pushover.send(argv), 0)
            self.assertEqual(output.getvalue(), "pushover: sent\n")
            ask.assert_called_once_with([*silence.SSH, pushover.REMOTE + " " + shlex.join(argv)], "")
        payload = {"source": "Mac unit", "priority": "0", "title": "trunk waits for your go",
                   "message": "Action: Press Go on List item 412: archive the logs",
                   "detail": "", "key": "", "text_id": "session.needs_go"}
        with (self.subTest(template="session.needs_go", legacy=True),
              mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(pushover.main(["deliver"]), 2)
            self.assertIn("Send session.needs_go with the List item number.", errors.getvalue())

    def test_cancel_asks_natedev_and_preserves_its_reply(self) -> None:
        for status, out, error in ((0, "pushover: cancelled 1\n", ""), (2, "", "pushover: fixture refusal\n")):
            with self.subTest(status=status):
                asked: list[tuple[list[str], str]] = []

                def asker(argv: Sequence[str], text: str) -> subprocess.CompletedProcess[str]:
                    asked.append((list(argv), text))
                    return subprocess.CompletedProcess(argv, status, stdout=out, stderr=error)

                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    code = pushover.cancel(["--source", "Mac unit", "power supply"], asker=asker)
                self.assertEqual((code, output.getvalue(), errors.getvalue()), (status, out, error))
                self.assertEqual(asked, [([*silence.SSH,
                    pushover.REMOTE + " cancel --exact-tag-key --source 'Mac unit' 'power supply'"], "")])

    def test_unreachable_natedev_logs_the_cause_without_a_local_post(self) -> None:
        failures = ((255, "ssh: connection refused\n", "connection refused"),
                    (0, "", "no answer"),
                    (OSError("ssh unavailable"), "", "ssh unavailable"),
                    (TimeoutError("ssh timed out"), "", "ssh timed out"))
        count = 0
        for operation in ("deliver", "cancel"):
            for status, error, cause in failures:
                with self.subTest(operation=operation, cause=cause):
                    def asker(argv: Sequence[str], text: str) -> subprocess.CompletedProcess[str]:
                        del text
                        if isinstance(status, Exception):
                            raise status
                        return subprocess.CompletedProcess(argv, status, stdout="", stderr=error)

                    with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                        if operation == "deliver":
                            draft = review.Draft("Mac unit", "0", "Build done", NoActionRequired(), "The build passed.", False)
                            code = pushover.deliver(draft, asker=asker)
                        else:
                            code = pushover.cancel(["power"], asker=asker)
                    self.assertEqual((code, output.getvalue()), (1, ""))
                    self.assertIn(cause, errors.getvalue())
                    records = [cast(pushover.PushLogRecord, json.loads(line))
                               for line in pushover.LOG_FILE.read_text().splitlines()]
                    count += 1
                    self.assertEqual(len(records), count)
                    self.assertIn(cause, records[-1]["outcome"])
                    self.assertEqual(records[-1]["source"], "Mac unit")


class PushoverTests(unittest.TestCase):
    keys: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(folder / "notify.conf", "pushover.max_source_chars=80\n")
        _ = write_config_fixture(folder / "user_zone.conf")
        _ = write_config_fixture(folder / "send.conf")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(folder)})))
        binary = folder / "bin"
        binary.mkdir()
        claude = binary / "claude"
        _ = claude.write_text("#!/bin/sh\nexit 99\n")
        claude.chmod(0o700)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")})))
        self.keys = folder / "env"
        _ = self.keys.write_text("# comment\nPUSHOVER_USER=u123\nPUSHOVER_TOKEN='a456'\n")
        _ = self.enterContext(mock.patch.object(pushover, "LOG_FILE", folder / "log"))
        _ = self.enterContext(mock.patch.object(pushover, "parent_source", return_value="python test_pushover.py"))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(folder / "state")})))
        _ = self.enterContext(mock.patch.object(send, "STATE", folder / "message"))
        _ = self.enterContext(mock.patch.object(review, "review", side_effect=approve))
        _ = self.enterContext(mock.patch.object(review, "schedule"))
        _ = self.enterContext(mock.patch.object(pushover, "request_template_fix"))
        _ = self.enterContext(mock.patch.object(review, "run_process", side_effect=AssertionError("real reviewer")))
        _ = self.enterContext(mock.patch.object(pushover, "http_post", side_effect=AssertionError("real post")))

    def run_send(self, argv: list[str], status: int = 200, body: bytes = b'{"status":1}') -> tuple[int, dict[str, list[str]]]:
        sent: list[bytes] = []

        def post(_url: str, data: bytes) -> tuple[int, bytes]:
            sent.append(data)
            return status, body

        code = registered_send(argv, self.keys, post)
        return code, urllib.parse.parse_qs(sent[0].decode()) if sent else {}

    def go_item(self) -> the_list.ListItem:
        keeper = staff.StaffId("morty-fixture")
        member = staff.StaffRow(keeper, "producer", "morty", staff.StaffRoot(), current_session=keeper)
        members = staff.StaffSnapshot((member,))
        for reader in ("snapshot", "authority_snapshot"):
            _ = self.enterContext(mock.patch.object(staff, reader, return_value=members))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.keys.parent / "list-state")})))
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "console.conf", f"page.list.owner={keeper}\n")
        return the_list.add(keeper, "Check the phase files", owner=the_list.UnassignedOwner.NATE, source="morty",
                            changes={}, number=412)

    def add_go_ask(self, item: the_list.ListItem, what: str) -> the_list.Ask:
        return the_list.add_ask(item.producer, item.id, kind=the_list.AskKind.GO, target=item.producer,
                                what=what, why="The phases share a folder.", config=False, requester=item.producer, source="morty")

    def test_direct_free_text_is_refused_before_review_credentials_or_posting(self) -> None:
        for priority in ("0", "1", "2"):
            with (self.subTest(priority=priority), redirect_stderr(errors := io.StringIO()),
                  mock.patch.object(pushover, "read_keys") as keys,
                  mock.patch.object(review, "review") as read,
                  mock.patch.object(review, "claim") as claim):
                code = pushover.send(["--priority", priority, "--action", "Choose retry", "Title", "Body"],
                                     self.keys, mock.Mock(side_effect=AssertionError("posted")))
            self.assertEqual(code, 2)
            self.assertEqual(errors.getvalue(), "pushover: " + push_texts.TEMPLATE_REQUIRED + "\n")
            keys.assert_not_called()
            read.assert_not_called()
            claim.assert_not_called()

    def test_ineligible_template_is_refused_before_credentials_or_posting(self) -> None:
        for argv, error in (
            (["--text-id", "unknown"], pushover.USAGE),
            (["--user-asked", "--text-id", "nixos.ups_battery", "--value", "charge=80", "--value", "minutes=20"],
             f"pushover: {REFUSED_BEFORE_SENDING}: --user-asked requires --text-id nate.adhoc\n"),
        ):
            with (self.subTest(argv=argv), redirect_stderr(io.StringIO()) as errors,
                  mock.patch.object(pushover, "read_keys") as keys, mock.patch.object(review, "review") as read):
                code = pushover.send(argv, self.keys, mock.Mock(side_effect=AssertionError("posted")))
            self.assertEqual(code, 2)
            self.assertIn(error, errors.getvalue())
            keys.assert_not_called()
            read.assert_not_called()

    def test_kept_questions_drop_closed_and_reopened_but_post_open_or_unreadable_records(self) -> None:
        cases = (
            ("closed", False),
            ("closed", True),
            ("reopened", False),
            ("open", False),
            ("missing", False),
            ("unreadable", False),
        )
        for status, keep_notice in cases:
            with self.subTest(status=status, keep_notice=keep_notice):
                path = self.keys.parent / "question-release.md"
                since = "2026-11-03T12:01" if status == "reopened" else "2026-11-03T12:00"
                _ = path.write_text("---\nrecord_type: question\nstatus: " + ("closed" if status == "closed" else "open")
                                    + '\nregistration: ' + json.dumps({"since": since}) + "\n---\n")
                if status == "missing":
                    path.unlink()
                elif status == "unreadable":
                    _ = path.write_bytes(b"\xff")
                reference = push_reference.QuestionReference(kind="question", path=str(path), since="2026-11-03T12:00")
                push: silence.KeptPush = {"source": "hana", "priority": "0", "title": "Choose", "message": "Choice details",
                    "detail": "", "key": "question-key", "text_id": "decision.choices", "reference": reference}
                posted: list[bytes] = []
                def post(_url: str, data: bytes) -> tuple[int, bytes]:
                    posted.append(data)
                    return 200, b'{"status":1}'
                self.silence_on()
                if keep_notice:
                    notice: silence.KeptPush = {
                        "source": "hana", "priority": "0", "title": "Build done", "message": "The build passed.",
                        "detail": "", "key": "build-done", "text_id": "",
                    }
                    self.assertIsInstance(silence.keep_here(notice), silence.Kept)
                self.assertIsInstance(silence.keep_here(push), silence.Kept)
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post)), 0)
                self.assertEqual(silence.read_kept(), [])
                if status in ("closed", "reopened"):
                    if keep_notice:
                        titles = [urllib.parse.parse_qs(data.decode())["title"][0] for data in posted]
                        self.assertEqual(titles, ["Build done"])
                        self.assertEqual(output.getvalue().splitlines()[-1], "silence off; 1 kept push delivered; 1 dropped")
                    else:
                        self.assertEqual(posted, [])
                        self.assertIn("0 kept pushes delivered; 1 dropped", output.getvalue())
                    row = self.log_lines()[-1]
                    self.assertEqual((row["outcome"], row["key"], row["template"], row["reference"]),
                                     ("dropped: question " + status, "question-key", "decision.choices", reference))
                else:
                    self.assertEqual(len(posted), 1)
                    self.assertIn("1 kept push delivered", output.getvalue())
                    if status != "open":
                        anomaly = self.log_lines()[-2]
                        self.assertIn("anomaly: question record " + str(path), str(anomaly["outcome"]))
                        self.assertEqual(anomaly["reference"], reference)

    def test_answer_during_release_drops_only_the_bound_opening(self) -> None:
        path = self.keys.parent / "question.md"
        def write_question(status: str, since: str) -> None:
            _ = path.write_text(f'---\nrecord_type: question\nstatus: {status}\n' +
                                f'registration: {{"since":"{since}"}}\n---\n')

        def push(source: str, reference: push_reference.PushReference) -> silence.KeptPush:
            return {"source": source, "priority": "0", "title": source, "message": "Details", "detail": "",
                    "key": "same-key", "text_id": "decision.choices", "reference": reference}

        posted: list[str] = []
        def post(_url: str, body: bytes) -> tuple[int, bytes]:
            posted.append(urllib.parse.parse_qs(body.decode())["title"][0])
            return 200, b'{"status":1}'

        self.silence_on()
        with (mock.patch.object(send, "STATE", self.keys.parent / "message"),
              mock.patch.object(send, "cancel_user_push", side_effect=AssertionError("normal push cancellation")),
              mock.patch.dict(os.environ, {"NOTIFIER_STATE_DIR": str(self.keys.parent / "notifier")})):
            write_question("open", "first")
            first = push("override", push_reference.admission_reference("decision.choices", str(path)))
            self.assertEqual(pushover.deliver_here(first, self.keys, post), 0)
            unrelated = push("unrelated", push_reference.NO_REFERENCE)
            self.assertEqual(pushover.deliver_here(unrelated, self.keys, post), 0)
            write_question("open", "second")
            newer = push("override", push_reference.admission_reference("decision.choices", str(path)))
            self.assertEqual(pushover.deliver_here(newer, self.keys, post), 0)
            self.assertEqual(pushover.deliver_here(first, self.keys, post), 5)
            question_pushes.answer_saved(path)
            self.assertCountEqual(silence.read_kept(), [unrelated, newer])

            def release(held: silence.KeptPush) -> int:
                if held == newer:
                    write_question("closed", "second")
                    question_pushes.answer_saved(path)
                return pushover.post_kept(held, self.keys, post)

            self.assertEqual(silence.off(lambda _argv: 0, release), 0)
            self.assertEqual(question_pushes.drain(), 0)
            self.assertEqual(silence.read_kept(), [])
            self.assertEqual(posted, ["unrelated"])

    def test_remote_answer_retires_only_the_bound_emergency_and_its_queue(self) -> None:
        path = self.keys.parent / "question on mac.md"
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening", machine="mac")
        push: silence.KeptPush = {"source": "drawer", "key": "same key", "priority": "2", "title": "Decision",
                                  "message": "Details", "detail": "", "text_id": "decision.choices", "reference": reference}
        binding_path = question_pushes.binding_path(push["source"], push["key"])
        expected = question_pushes.Binding(push_reference.PushIdentity(push["source"], push["key"], reference), True)
        posts: list[str] = []

        def post(url: str, body: bytes) -> tuple[int, bytes]:
            self.assertEqual(question_pushes.read_binding(binding_path), expected)
            posts.append(url)
            if url == pushover.API_URL:
                self.assertEqual(urllib.parse.parse_qs(body.decode())["tags"], [pushover.push_tag(expected.identity.tag_key)])
            return 200, b'{"status":1}'

        def cancel(identity: push_reference.PushIdentity) -> tuple[int, str]:
            return pushover.cancel(["--exact-tag-key", "--source", identity.sender, identity.tag_key],
                                   self.keys, post), "cancelled"

        status = "open"

        def ssh(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv[:4], ["ssh", "-o", "BatchMode=yes", "mac"])
            self.assertIn("question-opening", argv[-1])
            return subprocess.CompletedProcess(argv, 0, json.dumps({"status": status, "since": "opening"}), "")

        with (mock.patch.object(sys, "platform", "linux"),
              mock.patch.object(subprocess, "run", side_effect=ssh) as remote,
              mock.patch.object(send, "cancel_user_push", side_effect=cancel),
              mock.patch.dict(os.environ, {"NOTIFIER_STATE_DIR": str(self.keys.parent / "notifier")})):
            self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)
            queued = send.queue_path(send.USER)
            queued.parent.mkdir(parents=True)
            row = {"time": "now", "from": push["source"], "to": send.USER, "key": push["key"],
                   "summary": "", "text": "Details", "reason": "fixture copy", "reference": reference}
            unrelated = {**row, "from": "different sender"}
            _ = queued.write_text(json.dumps(row) + "\n" + json.dumps(unrelated) + "\n")
            question_pushes.answer_saved(path)
            remote.assert_called_once()
            status = "closed"
            self.assertEqual(question_pushes.drain(), 0)
            self.assertEqual(question_pushes.drain(), 0)
        self.assertFalse(binding_path.exists())
        self.assertEqual(send.read_queue(queued), [unrelated])
        self.assertEqual(posts, [pushover.API_URL, pushover.CANCEL_URL.format(tag=pushover.push_tag(expected.identity.tag_key))])

    def test_old_question_retire_paths_preserve_the_new_opening(self) -> None:
        path = self.keys.parent / "question.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"old"}\n---\n')
        old = push_reference.QuestionReference(kind="question", path=str(path), since="old")
        new = push_reference.QuestionReference(kind="question", path=str(path), since="new")
        key = escalate.user_key("choice")
        source = escalate.JOB
        queue = send.queue_path(send.USER)
        queue.parent.mkdir(parents=True)
        old_row = {"time": "now", "from": source, "to": send.USER, "key": key, "summary": "", "text": "Details",
                   "reason": "fixture", "reference": old}
        new_row = {**old_row, "reference": new}
        unbound_row = {field: value for field, value in old_row.items() if field != "reference"}
        old_kept: silence.KeptPush = {"source": source, "key": key, "priority": "0", "title": "Choose",
            "message": "Details", "detail": "", "text_id": "decision.choices", "reference": old}
        new_kept: silence.KeptPush = {**old_kept, "reference": new}

        def keep_copies() -> None:
            _ = queue.write_text("".join(json.dumps(row) + "\n" for row in [old_row, new_row, unbound_row]))
            _ = silence.kept_file().write_text("".join(json.dumps(row) + "\n" for row in [old_kept, new_kept]))

        def run_send(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                code = send.main(argv[2:])
            return subprocess.CompletedProcess(argv, code, output.getvalue(), errors.getvalue())

        with (mock.patch.object(escalate, "STATE", self.keys.parent / "escalate"),
              mock.patch.object(escalate, "schedule"),
              mock.patch.object(send, "cancel_user_push", return_value=(0, "cancelled")) as cancel,
              mock.patch.dict(os.environ, {"NOTIFIER_STATE_DIR": str(self.keys.parent / "notifier")})):
            push = push_texts.render("alert.blocked", sender=source, title="Choose the layout",
                                     body="Choose a layout.", action="Select a layout")
            self.assertTrue(escalate.hold("choice", push, question=str(path)))
            held = escalate.read(escalate.held_path("choice"))
            assert isinstance(held, escalate.RegisteredHold)
            escalate.write(escalate.held_path("choice"), replace(held, outcome="sent"))
            with silence.locked():
                binding = question_pushes.bind_locked(push_reference.PushIdentity(source, key, old), emergency=True)
            _ = path.write_text(path.read_text().replace('"old"', '"new"'))
            keep_copies()
            self.assertEqual(question_pushes.drain(), 0)
            self.assertEqual(send.read_queue(queue), [new_row, unbound_row])
            self.assertEqual(silence.read_kept(), [new_kept])
            cancel.assert_called_once_with(binding.identity)
            with silence.locked():
                newer = question_pushes.bind_locked(push_reference.PushIdentity(source, key, new), emergency=True)

            keep_copies()
            self.assertEqual(send.retire_recorded_question(push_reference.PushIdentity(source, key, old))[0], 0)
            self.assertEqual(send.read_queue(queue), [new_row, unbound_row])
            self.assertEqual(silence.read_kept(), [new_kept])
            keep_copies()
            with mock.patch.object(subprocess, "run", side_effect=run_send):
                self.assertTrue(escalate.close("choice"))
            self.assertEqual(send.read_queue(queue), [new_row, unbound_row])
            self.assertEqual(silence.read_kept(), [new_kept])
            self.assertEqual(question_pushes.read_binding(question_pushes.binding_path(source, key)), newer)
            self.assertEqual(cancel.call_args_list, [mock.call(binding.identity), mock.call(binding.identity)])

    def test_unbound_push_does_not_wait_for_question_cancellation(self) -> None:
        path = self.keys.parent / "question.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        with silence.locked():
            binding = question_pushes.bind_locked(push_reference.PushIdentity("drawer", "same key", reference), emergency=True)
        push: silence.KeptPush = {"source": binding.identity.sender, "key": binding.identity.key, "priority": "2", "title": "Alert",
            "message": "Details", "detail": "", "text_id": "alert.blocked"}
        with mock.patch.object(send, "cancel_user_push", return_value=(3, "cancel failed")) as cancel:
            post = mock.Mock(return_value=(200, b'{"status":1}'))
            self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)
            post.assert_called_once()
            cancel.assert_not_called()
        self.assertEqual(question_pushes.read_binding(question_pushes.binding_path(binding.identity.sender, binding.identity.key)), binding)

    def test_unbound_clear_check_cancels_the_tag_it_posted(self) -> None:
        path = self.keys.parent / "question.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        push: silence.KeptPush = {"source": "drawer", "key": "same key", "priority": "2", "title": "Alert",
            "message": "Details", "detail": "", "text_id": "alert.blocked"}
        calls: list[tuple[str, dict[str, list[str]]]] = []

        def post(url: str, body: bytes) -> tuple[int, bytes]:
            calls.append((url, urllib.parse.parse_qs(body.decode())))
            return 200, b'{"status":1}'

        def channel(argv: list[str], _stdin: str, _timeout: float) -> tuple[int, str, str]:
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                if argv[0] == "ssh":
                    code = send.main(shlex.split(argv[-1].removeprefix(send.REMOTE + " ")))
                else:
                    self.assertEqual(argv[1:3], [str(send.USER_CHANNEL), "cancel"])
                    code = pushover.cancel(argv[3:], self.keys, post)
            return code, output.getvalue(), errors.getvalue()

        self.assertEqual(pushover.deliver_here({**push, "reference": reference}, self.keys, post), 0)
        self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)
        binding = question_pushes.Binding(push_reference.PushIdentity(push["source"], push["key"], reference), True)
        self.assertEqual([fields["tags"] for _url, fields in calls],
                         [[pushover.push_tag(binding.identity.tag_key)], [pushover.push_tag(push["key"])]])
        tag = calls[-1][1]["tags"][0]
        for host in (send.machine(), "other-host"):
            with self.subTest(host=host), mock.patch.object(send, "run", side_effect=channel):
                at = send.now()
                send.record_emergency(send.Emergency(key=push["key"], sender=push["source"], check="true",
                    machine=host, sent=at.isoformat(), expires=(at + send.emergency_lifetime()).isoformat()))
                self.assertEqual(send.clear_check()[0], 0)
                self.assertEqual(calls[-1][0], pushover.CANCEL_URL.format(tag=tag))
                self.assertEqual(send.read_emergencies(), [])
        self.assertEqual(len(calls), 4)
        self.assertEqual(question_pushes.read_binding(question_pushes.binding_path(binding.identity.sender, binding.identity.key)), binding)

    def test_manual_retire_cancels_the_unbound_tag_beside_a_question(self) -> None:
        path = self.keys.parent / "question.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        push: silence.KeptPush = {"source": "drawer", "key": "same key", "priority": "2", "title": "Alert",
            "message": "Details", "detail": "", "text_id": "alert.blocked"}
        active: set[str] = set()

        def post(url: str, body: bytes) -> tuple[int, bytes]:
            if url == pushover.API_URL:
                active.update(urllib.parse.parse_qs(body.decode())["tags"])
            else:
                active.discard(url.split("/")[-1].removesuffix(".json"))
            return 200, b'{"status":1}'

        def channel(argv: list[str], _stdin: str, _timeout: float) -> tuple[int, str, str]:
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                code = pushover.cancel(argv[3:], self.keys, post)
            return code, output.getvalue(), errors.getvalue()

        self.assertEqual(pushover.deliver_here({**push, "reference": reference}, self.keys, post), 0)
        self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)
        legacy_question_tag = pushover.push_tag(json.dumps([push["source"], push["key"], reference], sort_keys=True))
        self.assertEqual(active, {legacy_question_tag, pushover.push_tag(push["key"])})
        with mock.patch.object(send, "run", side_effect=channel), redirect_stdout(io.StringIO()):
            self.assertEqual(send.main(["retire", "--to", "user", "--from", push["source"], "--key", push["key"]]), 0)
        self.assertEqual(active, {legacy_question_tag})

    def kept_question(self) -> tuple[Path, silence.KeptPush]:
        path = self.keys.parent / "question.md"
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        push: silence.KeptPush = {"source": "drawer", "key": "question key", "priority": "1", "title": "Choose",
            "message": "Details", "detail": "", "text_id": "decision.choices", "reference": reference}
        self.silence_on()
        return path, push

    def test_release_posts_when_a_bound_question_becomes_unreadable(self) -> None:
        path, push = self.kept_question()
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        post = mock.Mock(return_value=(200, b'{"status":1}'))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)
            path.unlink()
            release = silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post))
        self.assertEqual((release, post.call_count), (0, 1))
        self.assertEqual(silence.read_kept(), [])

    def test_release_posts_after_a_later_send_reads_the_same_question(self) -> None:
        path, push = self.kept_question()
        identity = silence.push_identity(push)
        binding_path = question_pushes.binding_path(identity.sender, identity.key)
        post = mock.Mock(return_value=(200, b'{"status":1}'))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)
            self.assertIsNone(question_pushes.read_binding(binding_path))
            _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
            replacement: silence.KeptPush = {**push, "title": "New title"}
            self.assertEqual(pushover.deliver_here(replacement, self.keys, post), 0)
            self.assertEqual(question_pushes.read_binding(binding_path), question_pushes.Binding(identity, emergency=False))
            self.assertEqual(silence.read_kept(), [replacement])
            path.unlink()
            release = silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post))
        self.assertEqual((release, post.call_count), (0, 1))
        self.assertEqual(errors.getvalue(), "")
        body = cast(bytes, post.call_args.args[1])
        self.assertEqual(urllib.parse.parse_qs(body.decode())["title"], ["New title"])
        self.assertEqual(silence.read_kept(), [])

    def test_release_posts_while_the_question_publication_lock_is_held(self) -> None:
        path, push = self.kept_question()
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        push["need"] = "blocked"
        post = mock.Mock(return_value=(200, b'{"status":1}'))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)
            with record_store.record_number_lock(record_store.RecordKind.QUESTION):
                release = silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post))
        self.assertEqual((release, post.call_count), (0, 1))
        self.assertEqual(silence.read_kept(), [])
        identity = silence.push_identity(push)
        self.assertEqual(question_pushes.read_binding(question_pushes.binding_path(identity.sender, identity.key)),
                         question_pushes.Binding(identity, emergency=True))
        _ = path.write_text(path.read_text().replace("status: open", "status: closed"))
        with (mock.patch.object(send, "cancel_user_push", return_value=(0, "cancelled")) as cancel,
              mock.patch.dict(os.environ, {"NOTIFIER_STATE_DIR": str(self.keys.parent / "notifier")})):
            self.assertEqual(question_pushes.drain(path), 0)
        cancel.assert_called_once_with(identity)

    def test_release_posts_an_emergency_when_binding_read_is_denied(self) -> None:
        path, push = self.kept_question()
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        push["need"] = "blocked"
        binding_path = question_pushes.binding_path(push["source"], push["key"])
        post = mock.Mock(return_value=(200, b'{"status":1}'))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)
            saved = binding_path.read_bytes()
            path.unlink()
            with mock.patch.object(question_pushes, "read_binding", side_effect=PermissionError("fixture")) as read:
                release = silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post))
        read.assert_called_once_with(binding_path)
        self.assertEqual((release, post.call_count), (0, 1))
        body = cast(bytes, post.call_args.args[1])
        self.assertEqual(urllib.parse.parse_qs(body.decode())["priority"], ["2"])
        self.assertEqual(binding_path.read_bytes(), saved)
        self.assertEqual(silence.read_kept(), [])

    def test_release_posts_both_pushes_when_binding_json_is_malformed(self) -> None:
        path, push = self.kept_question()
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        push["need"] = "blocked"
        binding_path = question_pushes.binding_path(push["source"], push["key"])
        notice: silence.KeptPush = {
            "source": "drawer", "key": "build done", "priority": "0", "title": "Build done",
            "message": "The build passed.", "detail": "", "text_id": "",
        }
        posted: list[tuple[list[str], list[str]]] = []

        def post(_url: str, body: bytes) -> tuple[int, bytes]:
            fields = urllib.parse.parse_qs(body.decode())
            posted.append((fields["title"], fields["priority"]))
            return 200, b'{"status":1}'

        with redirect_stdout(io.StringIO()):
            self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)
            self.assertIsInstance(silence.keep_here(notice), silence.Kept)
            _ = binding_path.write_bytes(b"{")
            path.unlink()
            self.assertEqual(silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post)), 0)
        self.assertEqual(posted, [(["Choose"], ["2"]), (["Build done"], ["0"])])
        self.assertEqual(binding_path.read_bytes(), b"{")
        self.assertEqual(silence.read_kept(), [])

    def test_releasing_an_older_question_emergency_preserves_the_newer_one(self) -> None:
        old_path, older = self.kept_question()
        older["need"] = "blocked"
        new_path = old_path.with_name("new-question.md")
        open_question = '---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n'
        _ = old_path.write_text(open_question)
        _ = new_path.write_text(open_question)
        reference = push_reference.QuestionReference(kind="question", path=str(new_path), since="opening")
        newer: silence.KeptPush = {**older, "priority": "2", "title": "New question", "reference": reference}
        old_identity, new_identity = silence.push_identity(older), silence.push_identity(newer)
        binding_path = question_pushes.binding_path(new_identity.sender, new_identity.key)
        expected_binding = question_pushes.Binding(new_identity, emergency=True)
        calls: list[tuple[str, dict[str, list[str]]]] = []

        def post(url: str, body: bytes) -> tuple[int, bytes]:
            calls.append((url, urllib.parse.parse_qs(body.decode())))
            return 200, b'{"status":1}'

        def cancel(identity: push_reference.PushIdentity) -> tuple[int, str]:
            code = pushover.cancel(["--exact-tag-key", "--source", identity.sender, identity.tag_key],
                                   self.keys, post)
            return code, "cancelled"

        with (mock.patch.object(send, "cancel_user_push", side_effect=cancel),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(pushover.deliver_here(older, self.keys, post), 0)
            self.assertEqual(silence.read_kept(), [older])
            self.assertEqual(pushover.deliver_here(newer, self.keys, post), 0)
            # Restore a kept copy from before replacement.
            self.assertIsInstance(silence.keep_here(older), silence.Kept)
            saved_at = send.now().isoformat()
            with send.key_states() as states:
                states[new_identity.key] = {"last": {new_identity.state_slot: saved_at}}
            release = silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post))
        self.assertEqual(release, 0)
        self.assertEqual([(url, fields.get("tags")) for url, fields in calls], [
            (pushover.API_URL, [pushover.push_tag(new_identity.tag_key)]),
            (pushover.API_URL, [pushover.push_tag(old_identity.tag_key)]),
        ])
        self.assertEqual(question_pushes.read_binding(binding_path), expected_binding)
        with send.key_states() as states:
            self.assertEqual(states[new_identity.key]["last"], {new_identity.state_slot: saved_at})
        self.assertEqual(silence.read_kept(), [])

        with (mock.patch.object(send, "cancel_user_push", side_effect=cancel),
              mock.patch.dict(os.environ, {"NOTIFIER_STATE_DIR": str(self.keys.parent / "notifier")}),
              redirect_stdout(io.StringIO())):
            _ = old_path.write_text(open_question.replace("status: open", "status: closed"))
            self.assertEqual(question_pushes.drain(old_path), 0)
            self.assertEqual(question_pushes.read_binding(binding_path), expected_binding)
            self.assertEqual(calls[-1][0], pushover.CANCEL_URL.format(tag=pushover.push_tag(old_identity.tag_key)))
            with send.key_states() as states:
                self.assertEqual(states[new_identity.key]["last"], {new_identity.state_slot: saved_at})
            _ = new_path.write_text(open_question.replace("status: open", "status: closed"))
            self.assertEqual(question_pushes.drain(new_path), 0)
        self.assertEqual(calls[-1][0], pushover.CANCEL_URL.format(tag=pushover.push_tag(new_identity.tag_key)))
        self.assertIsNone(question_pushes.read_binding(binding_path))

    def test_silence_retries_release_after_the_question_lock_is_free(self) -> None:
        path = self.keys.parent / "question.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        push: silence.KeptPush = {"source": "drawer", "key": "question key", "priority": "1", "title": "Choose",
            "message": "Details", "detail": "", "text_id": "decision.choices", "reference": reference}
        self.silence_on()
        post = mock.Mock(return_value=(200, b'{"status":1}'))
        self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)
        record = silence.read_state()
        assert record is not None
        with silence.locked():
            silence.write_state({**record, "timer": "fixture"})
        with (record_store.record_number_lock(record_store.RecordKind.QUESTION),
              redirect_stdout(io.StringIO())):
            self.assertEqual(silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post),
                                        timer="fixture"), 0)
        post.assert_called_once()
        self.assertIsNone(silence.read_state())
        self.assertEqual(silence.read_kept(), [])

        def deliver(kept: silence.KeptPush) -> int:
            return pushover.post_kept(kept, self.keys, post)

        with mock.patch.object(silence, "post_kept", side_effect=deliver):
            self.assertEqual(send.main(["question-push-release"]), 0)
            self.assertEqual(send.main(["question-push-release"]), 0)
        post.assert_called_once()
        self.assertEqual(silence.read_kept(), [])

    def test_unbound_clear_check_preserves_question_copies_with_the_same_key(self) -> None:
        path = self.keys.parent / "question.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        push: silence.KeptPush = {"source": "drawer", "key": "same key", "priority": "1", "title": "Choose",
            "message": "Details", "detail": "", "text_id": "decision.choices", "reference": reference}
        unbound: silence.KeptPush = {**push, "reference": push_reference.NO_REFERENCE}
        other_opening: silence.KeptPush = {**push, "reference": {**reference, "since": "earlier"}}
        queue = send.queue_path(send.USER)
        queue.parent.mkdir(parents=True)
        row = {"time": "now", "from": push["source"], "to": send.USER, "key": push["key"],
               "summary": "", "text": "Details", "reason": "fixture"}
        bound_row = {**row, "reference": reference}
        self.silence_on()

        def channel(argv: list[str], _stdin: str, _timeout: float) -> tuple[int, str, str]:
            if argv[0] == "ssh":
                with redirect_stdout(io.StringIO()) as output:
                    code = send.main(shlex.split(argv[-1].removeprefix(send.REMOTE + " ")))
                return code, output.getvalue(), ""
            self.assertEqual(argv[1:], [str(send.USER_CHANNEL), "cancel", "--exact-tag-key", "--source",
                                        push["source"], push["key"]])
            return 0, "pushover: cancelled\n", ""

        for host in (send.machine(), "other-host"):
            with self.subTest(host=host), mock.patch.object(send, "run", side_effect=channel):
                _ = silence.kept_file().write_text("".join(json.dumps(item) + "\n"
                    for item in (push, other_opening, unbound)))
                _ = queue.write_text("".join(json.dumps(item) + "\n" for item in (bound_row, row)))
                at = send.now()
                send.record_emergency(send.Emergency(key=push["key"], sender=push["source"], check="true",
                    machine=host, sent=at.isoformat(), expires=(at + send.emergency_lifetime()).isoformat()))
                self.assertEqual(send.clear_check()[0], 0)
                self.assertEqual(send.read_emergencies(), [])
                self.assertEqual(silence.read_kept(), [push, other_opening])
                self.assertEqual(send.read_queue(queue), [bound_row])
        self.assertIsInstance(silence.keep_here(unbound), silence.Kept)
        self.assertEqual(silence.read_kept(), [push, other_opening, unbound])

    def test_kept_question_post_stays_saved_without_a_retry_after_timeout(self) -> None:
        path = self.keys.parent / "question.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        push: silence.KeptPush = {"source": "drawer", "key": "question key", "priority": "1", "title": "Choose",
            "message": "Details", "detail": "", "text_id": "decision.choices", "reference": reference}
        self.silence_on()
        accepted: list[bytes] = []

        def post(url: str, data: bytes) -> tuple[int, bytes]:
            self.assertEqual(url, pushover.API_URL)
            accepted.append(data)
            if len(accepted) == 1:
                raise TimeoutError("reply lost after acceptance")
            return 200, b'{"status":1}'

        def deliver(kept: silence.KeptPush) -> int:
            return pushover.post_kept(kept, self.keys, post)

        self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)
        with redirect_stdout(io.StringIO()), mock.patch.object(silence, "post_kept", side_effect=deliver):
            self.assertEqual(silence.off(lambda _argv: 0), 1)
            self.assertEqual(send.main(["question-push-release"]), 0)
            self.assertEqual(silence.off(lambda _argv: 0), 0)
        self.assertEqual(len(accepted), 1)
        saved, = silence.read_kept()
        attempt = saved.get("post_started", False)
        self.assertTrue(attempt)
        self.assertEqual(saved, {**push, "post_started": attempt})
        self.assertEqual(self.log_lines()[-1]["outcome"], "kept push post unconfirmed")
        self.assertEqual(send.retire_recorded_question(silence.push_identity(push))[0], 0)
        self.assertEqual(silence.read_kept(), [])

    def test_malformed_post_reply_keeps_the_question_unconfirmed(self) -> None:
        path = self.keys.parent / "question.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        for status, body in ((200, b'{"status":true}'), (200, b'broken'), (500, b'{"status":0}')):
            with self.subTest(status=status, body=body), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                silence.kept_file().unlink(missing_ok=True)
                push: silence.KeptPush = {"source": "drawer", "key": "question key", "priority": "1",
                    "title": "Choose", "message": "Details", "detail": "", "text_id": "decision.choices",
                    "reference": reference}
                self.silence_on()
                post = mock.Mock(return_value=(status, body))
                self.assertEqual(pushover.deliver_here(push, self.keys, post), 0)

                def deliver(kept: silence.KeptPush) -> int:
                    return pushover.post_kept(kept, self.keys, post)

                self.assertEqual(silence.off(lambda _argv: 0, deliver), 1)
                self.assertEqual(silence.end_if_past(deliver=deliver), 0)
                post.assert_called_once()
                saved, = silence.read_kept()
                attempt = saved.get("post_started", False)
                self.assertTrue(attempt)
                self.assertEqual(saved, {**push, "post_started": attempt})
                self.assertEqual(self.log_lines()[-2]["outcome"], f"unconfirmed: HTTP {status}, kept during silence")

    def test_question_drain_counts_inventory_time_against_the_budget(self) -> None:
        path = self.keys.parent / "question.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        with silence.locked():
            for index in range(13):
                _ = question_pushes.bind_locked(push_reference.PushIdentity("drawer", f"key {index}", reference), emergency=False)
        budget = conf.read("send").number("user_cancel_timeout")
        clock = 0.0
        read_binding = question_pushes.read_binding

        def read(path: Path) -> question_pushes.Binding | None:
            nonlocal clock
            clock += budget / 6
            return read_binding(path)

        def kept(*, strict: bool) -> list[silence.KeptPush]:
            nonlocal clock
            self.assertTrue(strict)
            clock += budget / 3
            return []

        with (mock.patch.object(time, "monotonic", side_effect=lambda: clock),
              mock.patch.object(question_pushes, "read_binding", side_effect=read) as bindings,
              mock.patch.object(silence, "read_kept", side_effect=kept),
              mock.patch.dict(os.environ, {"NOTIFIER_STATE_DIR": str(self.keys.parent / "notifier")})):
            self.assertEqual(question_pushes.drain(), 1)
        self.assertLessEqual(clock, budget)
        self.assertEqual(bindings.call_count, 4)

    def test_question_retry_gives_the_next_binding_a_turn_after_timeout(self) -> None:
        path = self.keys.parent / "question.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"opening"}\n---\n')
        local = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        remote: push_reference.QuestionReference = {**local, "machine": "mac"}
        with silence.locked():
            with mock.patch.object(question_pushes, "opening", return_value=push_reference.QuestionOpening("open", "opening")):
                _ = question_pushes.bind_locked(push_reference.PushIdentity("a", "key", remote), emergency=False)
            _ = question_pushes.bind_locked(push_reference.PushIdentity("z", "key", local), emergency=False)
        _ = path.write_text(path.read_text().replace("status: open", "status: closed"))
        clock = 0.0

        def time_out(argv: list[str], *, timeout: float, **_options: object) -> subprocess.CompletedProcess[str]:
            nonlocal clock
            self.assertEqual(argv[0], "ssh")
            clock += timeout
            raise subprocess.TimeoutExpired(argv, timeout)

        with (mock.patch.object(time, "monotonic", side_effect=lambda: clock),
              mock.patch.object(subprocess, "run", side_effect=time_out) as ssh,
              mock.patch.dict(os.environ, {"NOTIFIER_STATE_DIR": str(self.keys.parent / "notifier")})):
            self.assertEqual(question_pushes.drain(), 1)
            self.assertTrue(question_pushes.binding_path("z", "key").exists())
            self.assertEqual(question_pushes.drain(), 1)
            self.assertFalse(question_pushes.binding_path("z", "key").exists())
            self.assertTrue(question_pushes.binding_path("a", "key").exists())
            self.assertEqual(ssh.call_count, 2)

    def test_closed_legacy_question_drops_its_kept_copy_without_a_binding(self) -> None:
        path = self.keys.parent / "question.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: closed\nregistration: {"since":"opening"}\n---\n')
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        push: silence.KeptPush = {"source": "drawer", "key": "same key", "priority": "0", "title": "Choose",
            "message": "Details", "detail": "", "text_id": "decision.choices", "reference": reference}
        unrelated: silence.KeptPush = {**push, "reference": push_reference.NO_REFERENCE}
        self.silence_on()
        with (mock.patch.dict(os.environ, {"NOTIFIER_STATE_DIR": str(self.keys.parent / "notifier")}),
              mock.patch.object(send, "cancel_user_push", side_effect=AssertionError("legacy kept copy cancelled")),
              mock.patch.object(subprocess, "run", side_effect=AssertionError("remote call"))):
            for answer in (True, False):
                with self.subTest(answer=answer):
                    _ = silence.kept_file().write_text(json.dumps(push) + "\n" + json.dumps(unrelated) + "\n")
                    if answer:
                        question_pushes.answer_saved(path)
                    else:
                        self.assertEqual(question_pushes.drain(), 0)
                    self.assertEqual(silence.read_kept(), [unrelated])
        self.assertFalse(question_pushes.binding_path(push["source"], push["key"]).exists())

    def test_failed_drop_log_preserves_the_full_drop_on_stderr_and_removes_the_push(self) -> None:
        path = self.keys.parent / "question-closed.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: closed\nregistration: {"since":"opening"}\n---\n')
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        push: silence.KeptPush = {"source": "hana", "priority": "0", "title": "Choose", "message": "Details",
            "detail": "", "key": "question-key", "text_id": "decision.choices", "reference": reference}
        self.silence_on()
        self.assertIsInstance(silence.keep_here(push), silence.Kept)
        folder = self.keys.parent / "log-directory"
        folder.mkdir()
        with (mock.patch.object(pushover, "LOG_FILE", folder), redirect_stderr(io.StringIO()) as errors,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys,
                mock.Mock(side_effect=AssertionError("settled push posted")))), 0)
        self.assertEqual(silence.read_kept(), [])
        self.assertIn("1 dropped", output.getvalue())
        prefix, line = errors.getvalue().strip().split("; record: ", 1)
        self.assertIn("could not write log:", prefix)
        self.assertIn("directory", prefix.lower())
        record = cast(dict[str, object], json.loads(line))
        self.assertEqual((record["key"], record["template"], record["reference"], record["outcome"]),
                         ("question-key", "decision.choices", reference, "dropped: question closed"))

    def test_unreadable_forwarded_question_posts_without_a_binding(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "decision.choices")
        path = self.keys.parent / "question-unreadable.md"
        _ = path.write_bytes(b"\xff")
        reference = push_reference.QuestionReference(kind="question", path=str(path), since="opening")
        argv = ["--source", PARENT, "--text-id", entry.id, "--push-reference", json.dumps(reference),
                *(item for key, value in entry.examples[0].values.items() for item in ("--value", f"{key}={value}"))]
        with redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()):
            code, form = self.run_send(argv)
        self.assertEqual(code, 0)
        self.assertIn("message", form)
        self.assertEqual(errors.getvalue(), "")
        binding_path = question_pushes.binding_path(PARENT, "question:" + str(path))
        self.assertIsNone(question_pushes.read_binding(binding_path))

    def test_direct_forwarded_reference_refuses_a_closed_question(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "decision.choices")
        path = self.keys.parent / "question-local.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: closed\nregistration: {"since":"opening"}\n---\n')
        values = [item for key, value in entry.examples[0].values.items() for item in ("--value", f"{key}={value}")]
        reference = {"kind": "question", "path": str(path), "since": "opening"}
        with (mock.patch.object(review, "review") as read, mock.patch.object(pushover, "read_keys") as keys,
              redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO())):
            code = pushover.send(["--text-id", entry.id, "--push-reference", json.dumps(reference), *values],
                self.keys, mock.Mock(side_effect=AssertionError("closed Question posted")))
        self.assertEqual(code, 2)
        self.assertIn(f"question closed: {path}", errors.getvalue())
        read.assert_not_called()
        keys.assert_not_called()

    def test_reference_survives_admission_review_and_silence_without_an_immediate_release_check(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "decision.choices")
        path = self.keys.parent / "question-admission.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"2026-11-03T12:00"}\n---\n')
        argv = ["--text-id", entry.id, "--question", str(path),
                *(item for key, value in entry.examples[0].values.items() for item in ("--value", f"{key}={value}"))]
        self.silence_on()
        with redirect_stdout(io.StringIO()) as output:
            code, form = self.run_send(argv)
        self.assertEqual((code, form), (0, {}))
        expected = {"kind": "question", "path": str(path), "since": "2026-11-03T12:00"}
        kept = silence.read_kept()[0]
        self.assertEqual(kept.get("reference"), expected)
        self.assertEqual(kept["key"], "question:" + str(path))
        record_line = next(line for line in output.getvalue().splitlines() if line.startswith("pushover: reviewed JSON: "))
        record = cast(dict[str, object], json.loads(record_line.removeprefix("pushover: reviewed JSON: ")))
        self.assertEqual(record["reference"], expected)

        _ = question_pushes.retire_matching(silence.push_identity(kept))
        path.unlink()
        remote = {**expected, "machine": "mac"}
        forwarded = ["--ssh-forwarded-reference", "--text-id", entry.id, "--push-reference", json.dumps(remote), *argv[4:]]
        with (mock.patch.dict(os.environ, {"SSH_CONNECTION": "origin 1 receiver 2"}),
              mock.patch.object(push_reference, "read_question", side_effect=AssertionError("read on the wrong machine")),
              mock.patch.object(question_pushes, "opening", side_effect=OSError("Question owner unavailable")) as opening,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            code, form = self.run_send(forwarded)
        self.assertEqual((code, form), (0, {}))
        self.assertEqual(errors.getvalue(), "")
        opening.assert_called_once_with(remote)
        saved, = silence.read_kept()
        self.assertEqual(saved.get("reference"), remote)
        identity = silence.push_identity(saved)
        self.assertIsNone(question_pushes.read_binding(question_pushes.binding_path(identity.sender, identity.key)))

    def test_legacy_kept_free_text_still_releases_without_new_admission(self) -> None:
        posted: list[str] = []
        push: silence.KeptPush = {"source": "legacy-owner", "priority": "0", "title": "Legacy notice",
            "message": "No action needed.\nThe old notice.", "detail": "", "key": "legacy", "text_id": ""}
        def post(_url: str, data: bytes) -> tuple[int, bytes]:
            posted.append(urllib.parse.parse_qs(data.decode())["message"][0])
            return 200, b'{"status":1}'
        self.silence_on()
        self.assertIsInstance(silence.keep_here(push), silence.Kept)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post)), 0)
        self.assertEqual(silence.read_kept(), [])
        self.assertEqual(posted, [footed("The old notice.", "legacy-owner", "none (free text)")])

    def test_silence_release_logs_the_action_from_an_older_priority_zero_push(self) -> None:
        header = "Action: In a terminal on natedev, run github-warmup"
        message = header + "\nWhy: GitHub credentials are cold.\nNext run: Tue 11-24 00:53 PST."
        push: silence.KeptPush = {"source": "nightly", "priority": "0", "title": "Nightly check did not run",
            "message": message, "detail": "", "key": "", "text_id": "nightly.not_run"}
        post = mock.Mock(return_value=(200, b'{"status":1}'))
        self.silence_on()
        self.assertIsInstance(silence.keep_here(push), silence.Kept)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post)), 0)
        form = urllib.parse.parse_qs(cast(bytes, post.call_args.args[1]).decode())
        self.assertEqual(form["message"], [footed(header + "\n\n" + message.removeprefix(header + "\n"), "nightly", "nightly.not_run")])
        self.assertEqual(self.log_lines()[-1]["priority"], "0")
        self.assertEqual(self.log_lines()[-1]["header"], header)

    def test_silence_drops_old_restart_failure_without_resume_values(self) -> None:
        push: silence.KeptPush = {"source": "shutdown", "priority": "0", "title": "Claude coding work remains stopped",
            "message": "Action: In the Claude session named natedev on the natedev computer, run /agents restart claude4.\n"
                       + "After your restart request, 5 sessions on Claude account claude4 did not restart on natedev.",
            "detail": "", "key": "resume-ended:old", "text_id": "shutdown.restart_failed"}
        post = mock.Mock(side_effect=AssertionError("posted an old restart action"))
        self.silence_on()
        self.assertIsInstance(silence.keep_here(push), silence.Kept)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post)), 0)
        self.assertEqual(silence.read_kept(), [])
        self.assertIn("0 kept pushes delivered; 1 dropped", output.getvalue())
        post.assert_not_called()
        entries = pushover.LOG_FILE.read_text().splitlines()
        self.assertEqual(len(entries), 1)
        self.assertEqual(json.loads(entries[0])["outcome"], "dropped: restart failure lacks saved resume values")

    def test_silence_renders_a_named_old_restart_failure_again(self) -> None:
        push: silence.KeptPush = {"source": "shutdown", "priority": "0", "title": "Claude coding work remains stopped",
            "message": "Action: In the Claude session named natedev on the natedev computer, run /agents restart claude4.\n"
                       + "After your restart request, trunk on Claude account claude4 did not restart on natedev.",
            "detail": "", "key": "resume-ended:old", "text_id": "shutdown.restart_failed"}
        posted: list[dict[str, list[str]]] = []

        def post(_url: str, data: bytes) -> tuple[int, bytes]:
            posted.append(urllib.parse.parse_qs(data.decode()))
            return 200, b'{"status":1}'

        self.silence_on()
        self.assertIsInstance(silence.keep_here(push), silence.Kept)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(silence.off(lambda _argv: 0, lambda kept: pushover.post_kept(kept, self.keys, post)), 0)
        self.assertEqual(silence.read_kept(), [])
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["title"], ["trunk did not start on claude4"])
        action = "Action: In the natedev session, run: /agents resume trunk --to claude4"
        self.assertEqual(posted[0]["message"], [footed(action, "shutdown", "shutdown.restart_failed")])

    def test_decision_template_reviews_agent_values_at_each_send(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "decision.choices")
        path = self.keys.parent / "question-example.md"
        _ = path.write_text('---\nrecord_type: question\nstatus: open\nregistration: {"since":"2026-11-03T12:00"}\n---\n')
        argv = ["--text-id", entry.id, "--question", str(path),
                *(item for key, value in entry.examples[0].values.items() for item in ("--value", f"{key}={value}"))]
        with (mock.patch.object(review, "review", side_effect=approve) as read,
              redirect_stdout(io.StringIO())):
            code, form = self.run_send(argv)
        self.assertEqual(code, 0)
        read.assert_called_once()
        self.assertIn(f"Template: {entry.id}", form["message"][0])

    def test_catalog_session_reaches_the_post_and_review_record(self) -> None:
        entry = push_texts.PushText("test", "shutdown", "decision", "Owner is blocked",
            push_texts.ActionTemplate("stop Owner"), "Reason: waiting.",
            (push_texts.PushExample("typical", {}),), purpose="Test.", session=push_texts.SessionTemplate("Owner"))
        needs_go = next(text for text in push_texts.catalog() if text.id == "session.needs_go")
        item = self.go_item()
        _ = self.add_go_ask(item, "remove arrange_jacks/  from\tphases/130/files; 140 owns it  ")
        for template, extra, session, sender, title, message in (
            (entry, [], "Owner", "shutdown", "Owner is blocked", "Session: Owner\nAction: stop Owner\n\nReason: waiting."),
            (needs_go, [], "trunk", "natedev", "trunk waits for your go", "Session: trunk\n"
             + "Action: Press Go on List item 412: remove arrange_jacks/ from phases/130/files; 140 owns it"),
            (needs_go, ["--value", "ask=A2"], "trunk", "natedev", "trunk waits for your go", "Session: trunk\n"
             + "Action: Press Go on List item 412: archive the logs"),
        ):
            argv = ["--text-id", template.id,
                    *(arg for key, value in template.examples[0].values.items() if key != "what"
                      for arg in ("--value", f"{key}={value}"))]
            if extra:
                _ = self.add_go_ask(item, "archive the logs")
                with (redirect_stderr(io.StringIO()) as errors,
                      mock.patch.object(pushover, "read_keys", side_effect=AssertionError("read keys"))):
                    self.assertEqual(self.run_send(argv), (2, {}))
                    self.assertIn("--value ask=<ask id>. Available IDs: A1, A2", errors.getvalue())
            with (self.subTest(template=template.id, extra=extra), mock.patch.object(push_texts, "catalog", return_value=(template,)),
                  redirect_stdout(io.StringIO()) as output):
                code, form = self.run_send([*argv, *extra])
                self.assertEqual(code, 0)
                self.assertEqual(form["title"], [title])
                self.assertEqual(form["message"], [footed(message, sender, template.id)])
                self.assertIn(f'"session": "{session}"', output.getvalue())

    def test_unit_suffix_leaves_per_unit_and_other_free_text_as_written(self) -> None:
        body = "Session: style\nCounts are per-unit now. Read the trunk plan first."
        code, form = self.run_send(["--action", "open the herdr pane", "messaging stopped", body])
        self.assertEqual(code, 0)
        self.assertEqual(form["title"], ["messaging stopped"])
        self.assertEqual(form["message"], [footed("Session: style\nAction: open the herdr pane\n\n"
                                                  + "Counts are per-unit now. Read the trunk plan first.")])
        entry = push_texts.PushText("test", "{sender}", "decision", "{sender}: {session} is blocked",
            push_texts.ActionTemplate("stop {session}"), "Reason: {why}. Next: {next}.",
            (push_texts.PushExample("typical", {"sender": "x", "session": "y", "why": "z", "next": "w"}),),
            purpose="Test.", session=push_texts.SessionTemplate("{session}"))
        pushover.LOG_FILE.unlink()
        with mock.patch.object(push_texts, "catalog", return_value=(entry,)), redirect_stdout(io.StringIO()):
            code, form = self.run_send(["--text-id", "test", "--value", "sender=cargo-liner", "--value", "session=types",
                                        "--value", "why=counts are per-unit and the trunk plan waits", "--value", "next=style"])
        self.assertEqual(code, 0)
        self.assertEqual(form["title"], ["cargo-liner: types is blocked"])
        self.assertEqual(form["message"], [footed("Session: types\nAction: stop types\n\n"
                                                  + "Reason: counts are per-unit and the trunk plan waits. Next: style.",
                                                  "cargo-liner", "test")])


    def test_session_header_counts_toward_the_post_limit_without_truncation(self) -> None:
        code, form = self.run_send(["--action", "stop Owner", "Owner is blocked", "Session: Owner\n" + "x" * 1200])
        self.assertEqual(code, 0)
        message = form["message"][0]
        self.assertEqual(len(message), MESSAGE_MAX)
        self.assertTrue(message.startswith("Session: Owner\nAction: stop Owner\n"))

    def test_session_cannot_push_the_action_past_the_message_limit(self) -> None:
        with redirect_stderr(io.StringIO()):
            code, form = self.run_send(["--action", "x" * pushover.ACTION_TEXT_MAX,
                "Owner is blocked", "Session: Owner\nReason: waiting."])
        self.assertEqual(code, 2)
        self.assertEqual(form, {})

    def log_lines(self) -> list[dict[str, object]]:
        return [cast(dict[str, object], json.loads(line)) for line in pushover.LOG_FILE.read_text().splitlines()]

    def assert_log(self, priority: str, title: str, message: str, outcome: str,
                   source: str = "python test_pushover.py", *, header: str | None = None) -> None:
        entries = self.log_lines()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.pop("header", None), header)
        self.assertEqual(set(entry), {"time", "source", "priority", "title", "message", "outcome"})
        self.assertEqual((entry["source"], entry["priority"], entry["title"], entry["message"], entry["outcome"]),
                         (source, priority, title, message, outcome))
        stamp = datetime.fromisoformat(str(entry["time"]))
        self.assertIsNotNone(stamp.utcoffset())
        self.assertEqual(stamp.microsecond, 0)
        self.assertNotIn("u123", pushover.LOG_FILE.read_text())
        self.assertNotIn("a456", pushover.LOG_FILE.read_text())

    def test_normal_send_carries_keys_title_and_message(self) -> None:
        code, form = self.run_send(["--no-action", "Hana: unit", "merged"])
        self.assertEqual(code, 0)
        self.assertEqual(form["user"], ["u123"])
        self.assertEqual(form["token"], ["a456"])
        self.assertEqual(form["priority"], ["0"])
        self.assertEqual(form["message"], [footed("merged")])
        self.assertNotIn("retry", form)

    def test_ups_templates_follow_the_alert_switch(self) -> None:
        config = self.keys.parent / "alerts.conf"
        cases = (
            ("nixos.ups_battery", "1", ("charge=80", "minutes=20"),
             "Power out: natedev on battery, 20 min left", "2"),
            ("nixos.ups_power_back", "0", ("charge=80",), "Power is back on natedev", "0"),
            ("nixos.ups_shutdown", "1", (), "Power out: natedev shuts down", "2"),
            ("nixos.ups_replace_battery", "0", (), "natedev UPS battery is worn out", "0"),
            ("nixos.ups_no_contact", "0", (), "natedev lost contact with its UPS", "0"),
        )
        for state in ("off", "on", "unreadable"):
            if state == "unreadable":
                config.unlink()
                config.mkdir()
            else:
                _ = write_config_fixture(config, "off=6 7\n" if state == "off" else "off=7\n")
            for text_id, priority, values, title, posted_priority in cases:
                arguments = ["--priority", priority, "--text-id", text_id,
                             *(part for value in values for part in ("--value", value))]
                with self.subTest(state=state, text_id=text_id), redirect_stdout(io.StringIO()) as output:
                    code, form = self.run_send(arguments)
                    self.assertEqual(code, 0)
                    if state == "off":
                        self.assertEqual(form, {})
                        line, = output.getvalue().splitlines()
                        self.assertRegex(line, r"(?i)\b(?:UPS|alert 6)\b")
                    else:
                        self.assertEqual(form["title"], [title])
                        self.assertEqual(form["priority"], [posted_priority])

    def test_another_nixos_template_sends_with_both_alerts_off(self) -> None:
        _ = write_config_fixture(self.keys.parent / "alerts.conf", "off=6 7\n")
        with redirect_stdout(io.StringIO()):
            code, form = self.run_send(["--text-id", "nixos.disk_low", "--value", "free=149", "--value", "shortfall=1"])
        self.assertEqual(code, 0)
        self.assertEqual(form["title"], ["Builds need more disk space"])

    def test_no_action_send_with_session_posts_session_and_body(self) -> None:
        code, form = self.run_send(["--no-action", "Owner is ready", "Session: Owner\nThe check passed."])
        self.assertEqual(code, 0)
        self.assertEqual(form["message"], [footed("Session: Owner\n\nThe check passed.")])

    def test_note_posts_without_leading_blank_lines(self) -> None:
        code, form = self.run_send(["--no-action", "Build done", " \n\t\r\n  The build passed.\n\nThe logs are ready."])
        self.assertEqual(code, 0)
        self.assertEqual(form["message"], [footed("  The build passed.\n\nThe logs are ready.")])

    def test_title_only_note_starts_its_message_with_the_footer(self) -> None:
        code, form = self.run_send(["--text-id", "nixos.ups_power_back", "--value", "charge=80"])
        self.assertEqual(code, 0)
        self.assertEqual(form["title"], ["Power is back on natedev"])
        self.assertEqual(form["message"], ["Sent by: ups · Template: nixos.ups_power_back"])

    def test_aws_refused_read_posts_the_approved_text_with_one_empty_line(self) -> None:
        url = "http://console.test:8769/console/?page=for-you"
        code, form = self.run_send([
            "--text-id", "aws.snapshot_failed",
            "--value", 'failures=[{"region": "us-east-2", "read": "price"}]',
            "--value", f"for_you_url={url}",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(form["title"], ["AWS refused a price read"])
        self.assertEqual(form["message"], [footed(
            "Action: Do the step under For you on the console.\n\n"
            + "AWS refused the us-east-2 price read, because our AWS setup does not allow it yet. "
            + "The step adds the permission. After 2 hours without the read, "
            + "test runs on AWS can pick a region that costs more.\n"
            + f"For you: {url}",
            "buildlog", "aws.snapshot_failed",
        )])

    def test_emergency_repeats_until_acknowledged(self) -> None:
        code, form = self.run_send(["--priority", "2", "--action", "run github-warmup", "Hana: blocked",
                                    "GitHub credentials are cold."], body=b'{"status":1,"receipt":"r1"}')
        self.assertEqual(code, 0)
        self.assertEqual(form["retry"], [str(pushover.RETRY_S)])
        self.assertEqual(form["expire"], [str(pushover.EXPIRE_S)])
        posted = footed("Action: run github-warmup\n\nGitHub credentials are cold.")
        self.assertEqual(form["message"], [posted])
        self.assert_log("2", "Hana: blocked", posted, "sent, receipt r1", header="Action: run github-warmup")

    def test_keyed_emergency_carries_the_tag_of_its_key(self) -> None:
        code, form = self.run_send(["--priority", "2", "--key", "handler-prompt", "--action", "answer the prompt",
                                    "handler needs your answer", "The prompt waits."])
        self.assertEqual(code, 0)
        self.assertEqual(form["tags"], [pushover.push_tag("handler-prompt")])
        self.assertRegex(pushover.push_tag("handler prompt/1"), r"^[A-Za-z0-9_-]+$")
        self.assertEqual(pushover.push_tag("a"), pushover.push_tag("a"))
        self.assertNotEqual(pushover.push_tag("a"), pushover.push_tag("b"))

    def test_no_tag_without_a_key_or_below_emergency(self) -> None:
        for argv in (["--priority", "2", "--action", "check the UPS", "Power is out", "The UPS is on battery."],
                     ["--priority", "1", "--key", "k", "--action", "choose a branch", "Build stopped", "Choose."],
                     ["--key", "k", "--no-action", "Build done", "The build passed."]):
            with self.subTest(argv=argv), redirect_stdout(io.StringIO()):
                code, form = self.run_send(argv)
            self.assertEqual(code, 0)
            self.assertNotIn("tags", form)

    def run_cancel(self, argv: list[str], status: int = 200,
                   body: bytes = b'{"status":1,"canceled":1}') -> tuple[int, list[tuple[str, dict[str, list[str]]]], str]:
        posted: list[tuple[str, dict[str, list[str]]]] = []

        def post(url: str, data: bytes) -> tuple[int, bytes]:
            posted.append((url, urllib.parse.parse_qs(data.decode())))
            return status, body

        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
            code = pushover.cancel(argv, self.keys, post)
        return code, posted, output.getvalue()

    def test_cancel_posts_cancel_by_tag_with_the_token_and_logs(self) -> None:
        tag = pushover.push_tag("handler-prompt")
        cases = (
            (("--source", "stall_watch"), 80, "stall_watch"),
            ((), 0, f"parent pid {os.getppid()}"),
        )
        for options, limit, source in cases:
            with self.subTest(source=source):
                pushover.LOG_FILE.unlink(missing_ok=True)
                _ = write_config_fixture(self.keys.parent / "notify.conf", f"pushover.max_source_chars={limit}\n")
                post = mock.Mock(return_value=(200, b'{"status":1,"canceled":1}'))
                with (mock.patch.object(pushover, "parent_source", REAL_PARENT_SOURCE),
                      mock.patch.object(silence, "on_mac", return_value=False),
                      redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                    code = pushover.main(["cancel", *options, "handler-prompt"], self.keys, post)
                self.assertEqual(code, 0)
                post.assert_called_once_with(f"https://api.pushover.net/1/receipts/cancel_by_tag/{tag}.json", b"token=a456")
                self.assertEqual(output.getvalue(), "pushover: cancelled 1\n")
                if not options:
                    self.assertIn("pushover.max_source_chars='0'", errors.getvalue())
                self.assert_log("2", "cancel emergency push", f"key handler-prompt, tag {tag}", "cancel: cancelled 1",
                                source=source)

    def test_cancel_with_nothing_repeating_says_so(self) -> None:
        code, _posted, output = self.run_cancel(["k"], body=b'{"status":1,"canceled":0}')
        self.assertEqual((code, output), (0, "pushover: nothing to cancel\n"))
        self.assertEqual(self.log_lines()[-1]["outcome"], "cancel: nothing to cancel")

    def test_cancel_failure_exits_one_and_bad_usage_two(self) -> None:
        code, _posted, _output = self.run_cancel(["k"], status=400, body=b'{"status":0,"errors":["application token is invalid"]}')
        self.assertEqual(code, 1)
        self.assertEqual(self.log_lines()[-1]["outcome"], "cancel: refused: application token is invalid")
        for argv in ([], ["--source", "x"], ["a", "b"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cancel(argv)[:2], (2, []))
        _ = self.keys.write_text("PUSHOVER_USER=u123\n")
        self.assertEqual(self.run_cancel(["k"])[:2], (2, []))

    def test_missing_keys_send_nothing(self) -> None:
        _ = self.keys.write_text("PUSHOVER_USER=u123\nPUSHOVER_TOKEN=\n")
        with redirect_stderr(io.StringIO()) as errors:
            code, form = self.run_send(["--no-action", "t", "m"])
        self.assertEqual((code, form), (2, {}))
        self.assertIn("pushover: refused before sending: keys missing", errors.getvalue())
        self.assert_log("0", "t", footed("m"), "refused before sending: keys missing", header="")

    def test_bad_usage_sends_nothing(self) -> None:
        for argv in (["--priority", "3", "t", "m"], ["only title"], ["t", " "]):
            self.assertEqual(self.run_send(argv), (2, {}))
        self.assertFalse(pushover.LOG_FILE.exists())

    def test_refusal_reports_pushover_errors(self) -> None:
        code, _ = self.run_send(["--no-action", "t", "m"], status=400,
                                body=b'{"status":0,"errors":["application token is invalid"]}')
        self.assertEqual(code, 1)
        self.assert_log("0", "t", footed("m"), "refused: application token is invalid", header="")

    def test_array_reply_logs_http_refusal(self) -> None:
        code, _ = self.run_send(["--no-action", "t", "m"], body=b"[]")
        self.assertEqual(code, 1)
        self.assert_log("0", "t", footed("m"), "unconfirmed: HTTP 200", header="")

    def test_null_reply_logs_http_refusal(self) -> None:
        code, _ = self.run_send(["--no-action", "t", "m"], body=b"null")
        self.assertEqual(code, 1)
        self.assert_log("0", "t", footed("m"), "unconfirmed: HTTP 200", header="")

    def test_sent_log_keeps_multiline_text_after_limits(self) -> None:
        message = "first line\nsecond line"
        code, form = self.run_send(["--no-action", "Hana: unit", message])
        self.assertEqual(code, 0)
        posted = footed(message)
        self.assertEqual(form["message"], [posted])
        self.assert_log("0", "Hana: unit", posted, "sent", header="")

    def test_overlong_title_and_message_log_the_posted_values(self) -> None:
        title = "T" * (pushover.TITLE_MAX + 3)
        message = "M" * (MESSAGE_MAX + 3)
        code, form = self.run_send(["--no-action", title, message])
        self.assertEqual(code, 0)
        self.assertEqual(form["title"], [title[:pushover.TITLE_MAX]])
        footer = footed("")
        posted = message[:MESSAGE_MAX - len(footer)] + footer
        self.assertEqual(len(posted), MESSAGE_MAX)
        self.assertEqual(form["message"], [posted])
        self.assert_log("0", title[:pushover.TITLE_MAX], posted, "sent", header="")

    def test_unreachable_log_keeps_text(self) -> None:
        def unavailable(_url: str, _data: bytes) -> tuple[int, bytes]:
            raise urllib.error.URLError("offline")

        with mock.patch("sys.stderr"):
            code = registered_send(["--no-action", "t", "first\nsecond"], self.keys, unavailable)
        self.assertEqual(code, 1)
        self.assert_log("0", "t", footed("first\nsecond"), "unreachable: <urlopen error offline>", header="")

    def test_unwritable_log_does_not_change_exit_status(self) -> None:
        folder = pushover.LOG_FILE.parent / "directory"
        folder.mkdir()
        errors = io.StringIO()
        with (mock.patch.object(pushover, "LOG_FILE", folder),
              redirect_stderr(errors)):
            code, _ = self.run_send(["--no-action", "t", "m"])
        self.assertEqual(code, 0)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)

    def test_unregistered_unstated_action_is_refused_before_logging(self) -> None:
        errors = io.StringIO()
        with redirect_stderr(errors):
            code = pushover.send(["--source", "legacy caller", "legacy title", "legacy body"],
                                 self.keys, mock.Mock(side_effect=AssertionError("posted")))
        self.assertEqual(code, 2)
        self.assertEqual(errors.getvalue(), "pushover: " + push_texts.TEMPLATE_REQUIRED + "\n")
        self.assertFalse(pushover.LOG_FILE.exists())

    def test_wrong_action_is_refused_before_posting_and_logged(self) -> None:
        errors = io.StringIO()
        with redirect_stderr(errors):
            code, form = self.run_send(["--source", "live check", "--action", "none", "title", "body"])
        self.assertEqual((code, form), (2, {}))
        self.assertIn("refused before sending", errors.getvalue())
        self.assertIn(FIX, errors.getvalue())
        outcome = 'refused before sending: --action "none" does not state an action; ' + "use --no-action"
        self.assert_log("0", "title", "body", outcome, "live check")

    def test_action_free_emergency_is_refused(self) -> None:
        code, form = self.run_send(["--priority", "2", "--no-action", "title", "body"])
        self.assertEqual((code, form), (2, {}))
        self.assert_log("2", "title", "body", "refused before sending: priority 2 requires --action")

    def test_normal_priority_decision_still_requires_an_action(self) -> None:
        code, form = self.run_send(["--priority", "1", "--no-action", "title", "body"])
        self.assertEqual((code, form), (2, {}))
        self.assert_log("0", "title", "body", "refused before sending: priority 1 requires --action")

    def test_cut_keeps_the_action_line_and_cuts_only_the_body(self) -> None:
        body = "B" * (MESSAGE_MAX + 20)
        _, form = self.run_send(["--action", "restart the service", "title", body])
        posted = form["message"][0]
        self.assertEqual(len(posted), MESSAGE_MAX)
        self.assertTrue(posted.startswith("Action: restart the service\n"))
        self.assertTrue(posted.endswith("B\n\nSent by: python test_pushover.py · Template: fixture.admitted"))

    def test_action_too_long_for_its_line_is_refused_without_posting(self) -> None:
        action = "A" * MESSAGE_MAX
        errors = io.StringIO()
        with redirect_stderr(errors):
            code, form = self.run_send(["--action", action, "title", "body"])
        self.assertEqual((code, form), (2, {}))
        reason = f"--action may hold at most {pushover.ACTION_TEXT_MAX} characters"
        self.assertIn(reason, errors.getvalue())
        self.assert_log("0", "title", "body", f"refused before sending: {reason}")

    def test_source_option_and_parent_command_are_logged(self) -> None:
        _ = self.run_send(["--source", "watcher", "--no-action", "explicit", "body"])
        self.assertEqual(self.log_lines()[0]["source"], "watcher")
        pushover.LOG_FILE.unlink()
        _ = self.run_send(["--no-action", "inferred", "body"])
        self.assertEqual(self.log_lines()[0]["source"], "python test_pushover.py")

    def assert_footer(self, message: str, sender: str, template: str) -> None:
        self.assertEqual(message.splitlines()[-2:], ["", f"Sent by: {sender} · Template: {template}"])

    def test_registered_templates_post_the_expected_title_and_message(self) -> None:
        for text_id, example_name, sender, priority, title, message in (
                ("github.keys_cold", "typical", "hana", "2", "GitHub keys locked on natedev",
                 "Action: Run github-warmup in a terminal on natedev"),
                ("nightly.unassigned", "tests_failed", "nightly", "0", "Nightly check failed: no fix assigned",
                 "No unit took the fix in 30 minutes.\nType check: passed.\nTests: failed in production/test_staff.py."),
                ("nightly.unassigned", "types_failed", "nightly", "0", "Nightly check failed: no fix assigned",
                 "No unit took the fix in 30 minutes.\nType check: failed with 3 errors, 0 warnings, 0 notes.\nTests: passed."),
                ("nightly.incomplete", "runner_failed", "nightly", "0", "Nightly check did not finish",
                 "Type check: did not run.\nTests: did not finish."),
                ("nightly.incomplete", "tests_stopped", "nightly", "0", "Nightly check did not finish",
                 "Type check: passed.\nTests: did not finish."),
                ("nightly.not_run", "fetch_failed", "nightly", "0", "Nightly check did not run",
                 "Why: git fetch of main failed: ssh connection timed out.\nNext run: Tue 11-24 00:53 PST."),
                ("nightly.not_run", "cold_credentials", "nightly", "0", "Nightly check did not run",
                 "Action: In a terminal on natedev, run github-warmup\n\n"
                 + "Why: GitHub credentials are cold.\nNext run: Tue 11-24 00:53 PST.")):
            with self.subTest(text_id=text_id, example=example_name):
                entry = next(item for item in push_texts.catalog() if item.id == text_id)
                values = next(example.values for example in entry.examples if example.name == example_name)
                argv = ["--text-id", text_id, *(item for key, value in values.items() for item in ("--value", f"{key}={value}"))]
                code, form = self.run_send(argv)
                self.assertEqual(code, 0)
                self.assertEqual(form["priority"], [priority])
                self.assertEqual(form["title"], [title])
                self.assertEqual(form["message"], [footed(message, sender, text_id)])

    def test_action_only_templates_keep_their_approved_text(self) -> None:
        entries = {entry.id: entry for entry in push_texts.catalog()}
        for template, values, title, message in (
            ("auto_mode.refused", entries["auto_mode.refused"].examples[0].values,
             "modules: 2 commands refused; its build waits",
             "Session: modules\nAction: On natedev, in the modules pane, type: Go: run the refused commands"),
        ):
            with self.subTest(template=template):
                argv = ["--text-id", template, *(item for key, value in values.items()
                                                for item in ("--value", f"{key}={value}"))]
                code, form = self.run_send(argv)
                self.assertEqual(code, 0)
                self.assertEqual(form["title"], [title])
                self.assertEqual(form["message"], [footed(message, values["sender"], template)])

    def test_emergency_agent_text_is_withheld_when_review_names_a_fixed_template(self) -> None:
        failure = review.RuleFailure("use-registered-template:mac.locked", "Every Mac screenshot is black.")
        draft = review.Draft("hana", "2", "Mac shots stopped", ActionRequired("Unlock the Mac."),
                             "Every Mac screenshot is black.", False)
        with mock.patch.object(review, "review", return_value=review.Withheld(draft, "Use mac.locked", failures=(failure,))):
            code, form = self.run_send(["--text-id", "alert.blocked", "--value", "sender=hana",
                                        "--value", "title=Mac shots stopped", "--value", "action=Unlock the Mac.",
                                        "--value", "body=Every Mac screenshot is black."])
        self.assertEqual((code, form), (6, {}))

    def test_every_post_ends_with_its_sender_then_its_template(self) -> None:
        registered = ["--text-id", "nixos.ups_battery", "--value", "charge=30", "--value", "minutes=5"]
        for argv, sender, template in (
                (registered, "ups", "nixos.ups_battery"),
                (["--no-action", "Build done", "The build passed."], PARENT, "fixture.admitted"),
                (["--priority", "2", "--action", "run github-warmup", "GitHub keys cold", "No pushes."], PARENT, "fixture.admitted"),
                (["--source", "send.py in hana", "--priority", "2", "--action", "run github-warmup", "GitHub keys cold",
                  "No pushes."], "hana", "fixture.admitted"),
                (["--source", "stall-watch", "--no-action", "Unit idle", "The unit waits."], "stall-watch", "fixture.admitted")):
            with self.subTest(sender=sender, template=template, argv=argv[:3]), redirect_stdout(io.StringIO()):
                code, form = self.run_send(argv)
            self.assertEqual(code, 0)
            self.assert_footer(form["message"][0], sender, template)
            self.assertEqual(self.log_lines()[-1]["message"], form["message"][0])

    def test_a_push_released_from_silence_keeps_its_sender_and_template(self) -> None:
        entry = push_texts.PushText("test.kept", "build-followups", "note", "Build done", push_texts.NoActionNeeded(),
                                   "The build passed.", (push_texts.PushExample("typical", {}),), purpose="Test.")
        self.silence_on()
        with mock.patch.object(push_texts, "catalog", return_value=(entry,)), redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_send(["--text-id", "test.kept"]), (0, {}))
        self.assertEqual(self.log_lines()[-1]["message"], "The build passed.")
        posted: list[str] = []

        def post(_url: str, data: bytes) -> tuple[int, bytes]:
            posted.append(urllib.parse.parse_qs(data.decode())["message"][0])
            return 200, b'{"status":1}'

        with (mock.patch.object(push_texts, "catalog", return_value=(entry,)),
              redirect_stdout(io.StringIO())):
            self.assertEqual(silence.off(lambda _argv: 0, lambda push: pushover.post_kept(push, self.keys, post)), 0)
        self.assertEqual(posted, [footed("The build passed.", "build-followups", "test.kept")])

        action = "Action: To stop it, run in a natedev Claude session: /tune accounts codex_credit_accounts "
        for text_id, account, read_fails, legacy, expected in (
                ("quota.paid_credits", "codex2", False, False, "codex3"),
                ("quota.paid_credits_queued", "codex2", False, True, "codex3"),
                ("quota.paid_credits_queued", "codex2", True, False, "none"),
                ("quota.paid_credits_queued", "codex12345678901234567890", False, False, "codex3")):
            with self.subTest(text_id=text_id, account=account, read_fails=read_fails, legacy=legacy):
                posted.clear()
                self.silence_on()
                argv = ["--text-id", text_id, "--value", "sender=quota_alert", "--value", f"account={account}",
                        "--value", "machine=natedev", "--value", "credits=25,345", "--value", "refill=Tue 02:33 AST"]
                if text_id == "quota.paid_credits":
                    argv.extend(["--value", "next_reset=Sat 16:40 AST"])
                with (mock.patch.object(agent_accounts, "codex_credit_accounts", return_value=frozenset({account})) as read,
                      redirect_stdout(io.StringIO())):
                    self.assertEqual(self.run_send(argv), (0, {}))
                    kept = silence.read_kept()
                    self.assertEqual([push["message"].strip() for push in kept], [action + "none"])
                    if legacy:
                        saved = {**kept[0], "detail": "registered text"}
                        _ = saved.pop("header", None)
                        _ = silence.kept_file().write_text(json.dumps(saved) + "\n")
                    before_release = len(self.log_lines())
                    read.reset_mock()
                    read.return_value = frozenset({account, "codex3"})
                    read.side_effect = conf.Unusable("accounts config unavailable") if read_fails else None
                    self.assertEqual(silence.off(lambda _argv: 0, lambda push: pushover.post_kept(push, self.keys, post)), 0)
                    read.assert_called_once_with()
                self.assertEqual(posted, [footed(action + expected, "quota_alert", text_id)])
                outcomes = [str(line["outcome"]) for line in self.log_lines()[before_release:]]
                self.assertTrue(outcomes[-1].startswith("sent, kept during silence"))
                warning = "anomaly: kept paid-credit action uses the saved account list: accounts config unavailable"
                self.assertEqual(outcomes[:-1], [warning] if read_fails else [])

    def test_silence_releases_a_note_with_action_text_in_its_body(self) -> None:
        body = "Action: backup complete.\nThe logs are ready."
        draft = review.Draft("writer", "0", "Backup complete", NoActionRequired(), body, False, SessionLine("Owner"))
        post = mock.Mock(return_value=(200, b'{"status":1}'))
        self.silence_on()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pushover.deliver(draft, self.keys, post), 0)
        self.assertEqual(silence.read_kept()[0].get("header"), "Session: Owner")
        post.assert_not_called()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(silence.off(lambda _argv: 0, lambda push: pushover.post_kept(push, self.keys, post)), 0)
        form = urllib.parse.parse_qs(cast(bytes, post.call_args.args[1]).decode())
        self.assertEqual(form["message"], [footed("Session: Owner\n\n" + body, "writer", "none (free text)")])
        self.assertEqual(self.log_lines()[-1]["header"], "Session: Owner")

    def test_an_empty_sender_is_refused_and_nothing_is_posted(self) -> None:
        for source in ("", "  ", "send.py in ", None):
            with (self.subTest(source=source), redirect_stderr(io.StringIO()) as errors,
                  redirect_stdout(io.StringIO()), mock.patch.object(silence, "on_mac", return_value=False)):
                if source is None:
                    code, form = self.run_send(["--text-id", "nate.adhoc", "--user-asked",
                                                "--value", "sender=", "--value", "title=Ready",
                                                "--value", "description=The build passed."])
                    self.assertEqual((code, form), (2, {}))
                else:
                    code = pushover.post_message(source, "2", "t", "Action: run it\nm", self.keys,
                                                 mock.Mock(side_effect=AssertionError("posted without a sender")), "")
                    self.assertEqual(code, 2)
                self.assertIn("refused before sending: no sender", errors.getvalue())
                self.assertEqual(self.log_lines()[-1]["outcome"],
                                 "refused before sending: no sender" if source is not None
                                 else "refused before sending: no sender, user asked")

    def test_an_unusable_sender_limit_is_logged_and_refused(self) -> None:
        _ = write_config_fixture(self.keys.parent / "notify.conf", "pushover.max_source_chars=0\n")
        with redirect_stderr(io.StringIO()) as errors:
            code = pushover.post_message(PARENT, "0", "t", "m", self.keys,
                                         mock.Mock(side_effect=AssertionError("posted with an unusable sender limit")),
                                         "fixture detail")
        self.assertEqual(code, 2)
        diagnostic, = errors.getvalue().splitlines()
        prefix = f"pushover: {REFUSED_BEFORE_SENDING}: "
        self.assertTrue(diagnostic.startswith(prefix))
        self.assertIn("pushover.max_source_chars='0'", diagnostic)
        self.assertIn("no usable committed value", diagnostic)
        self.assert_log("0", "t", "m", diagnostic.removeprefix("pushover: ") + ", fixture detail")

    def test_a_long_body_is_cut_so_the_footer_fits(self) -> None:
        sent: list[str] = []

        def post(_url: str, data: bytes) -> tuple[int, bytes]:
            sent.append(urllib.parse.parse_qs(data.decode())["message"][0])
            return 200, b'{"status":1}'

        with redirect_stdout(io.StringIO()):
            code = pushover.post_message("send.py in hana", "0", "t", "B" * 2000, self.keys, post,
                                         "", text_id="auto_mode.refused")
        self.assertEqual(code, 0)
        self.assertEqual(len(sent[0]), MESSAGE_MAX)
        self.assertTrue(sent[0].startswith("BBB"))
        self.assert_footer(sent[0], "hana", "auto_mode.refused")

    def test_the_configured_sender_limit_leaves_room_for_the_footer(self) -> None:
        sent: list[str] = []
        sender = "hana" * 100

        def post(_url: str, data: bytes) -> tuple[int, bytes]:
            sent.append(urllib.parse.parse_qs(data.decode())["message"][0])
            return 200, b'{"status":1}'

        for limit in (256, 12):
            with self.subTest(limit=limit), redirect_stdout(io.StringIO()):
                _ = write_config_fixture(self.keys.parent / "notify.conf", f"pushover.max_source_chars={limit}\n")
                self.assertEqual(pushover.post_message(
                    f"send.py in {sender}", "0", "t", "No action needed.\n" + "B" * 2000,
                    self.keys, post, "", text_id="auto_mode.refused"), 0)
            self.assertEqual(len(sent[-1]), MESSAGE_MAX)
            self.assertTrue(sent[-1].startswith("BBB"), sent[-1][:40])
            self.assert_footer(sent[-1], sender[:limit], "auto_mode.refused")

    def draft(self, *, answerable: bool = False) -> review.Draft:
        return review.Draft("writer", "0", "Build stopped", ActionRequired("Choose in the natedev terminal."),
                            "Choose whether to retry the build.", answerable)

    def arguments(self, *, answerable: bool = False) -> list[str]:
        draft = self.draft(answerable=answerable)
        assert isinstance(draft.action, ActionRequired)
        return ["--source", draft.source, "--priority", draft.priority, "--action", draft.action.text,
                *(["--answerable"] if answerable else []), draft.title, draft.body]

    def reviews(self) -> list[dict[str, object]]:
        path = self.keys.parent / "state/review.jsonl"
        return [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()]

    def test_rewrite_posts_exact_version_and_prints_all_sent_text(self) -> None:
        draft = self.draft()
        version = replace(draft, title="Build needs your decision", body="Retry or stop in the natedev terminal.")
        with (mock.patch.object(review, "review", return_value=review.Rewritten(version, ["reader-starts-cold"])) as read,
              redirect_stdout(io.StringIO()) as output):
            code, form = self.run_send(self.arguments())
        self.assertEqual(code, 0)
        read.assert_called_once_with(draft, revision=False)
        self.assertEqual(form["title"], [version.title])
        self.assertEqual(form["message"], [footed(notification_header(version.action) + "\n\n" + version.body, draft.source)])
        self.assertEqual(form["priority"], ["0"])
        self.assertIn("pushover: sent as rewritten:\n" + version.title + "\n" +
                      notification_header(version.action) + "\n" + version.body + "\n", output.getvalue())
        self.assertEqual(self.reviews()[0]["verdict"], "rewrite")
        self.assertEqual(cast(dict[str, object], self.reviews()[0]["sent"])["body"], version.body)

    def test_failed_delivery_prints_the_exact_reviewed_fallback(self) -> None:
        draft = self.draft()
        version = replace(draft, title="Build needs your decision", action=ActionRequired("Choose retry.\nUse natedev."),
                          body="The build stopped.\nChoose retry or stop.")
        for failure in ("post", "keys", "timeout"):
            with (self.subTest(failure=failure), mock.patch.object(review, "review", return_value=review.Rewritten(version, [])),
                  redirect_stdout(io.StringIO()) as printed, redirect_stderr(io.StringIO())):
                if failure == "keys":
                    code = registered_send(self.arguments(), self.keys.parent / "missing", lambda _u, _d: (200, b'{"status":1}'))
                elif failure == "timeout":
                    def post(_url: str, _data: bytes) -> tuple[int, bytes]:
                        raise TimeoutError("post timed out")
                    code = registered_send(self.arguments(), self.keys, post)
                else:
                    code, _ = self.run_send(self.arguments(), status=500, body=b'{"status":0}')
            self.assertIn(code, (1, 2))
            text = printed.getvalue()
            self.assertIn("pushover: reviewed JSON: " + json.dumps(review.message_record(version) | {"reviewed": True, "text_id": "fixture.admitted"}) + "\n", text)
            self.assertIn(version.body.replace("\n", "\\n"), text)

    def test_failed_revision_prints_its_restored_hold_source(self) -> None:
        """F004: send.py needs the held source before posting can fail."""
        draft = self.draft(answerable=True)
        held = review.Held(draft.source, 1000, draft, draft, ["Which build stopped?"])
        review.hold(held)
        with redirect_stdout(io.StringIO()) as output:
            code, _ = self.run_send(self.arguments(answerable=True), status=500, body=b'{"status":0}')
        self.assertEqual(code, 1)
        line = output.getvalue().splitlines()[0]
        record = cast(dict[str, object], json.loads(line.removeprefix("pushover: reviewed JSON: ")))
        self.assertEqual(record["held_source"], draft.source)
        self.assertEqual(record["held_identity"], review.hold_identity(held))
        self.assertIsInstance(review.held_for(draft.source), review.LiveHold)

    def test_session_ask_never_reads_keys_or_schedules_expiry_delivery(self) -> None:
        draft = self.draft(answerable=True)
        questions = review.Questions(draft, ["Which build stopped?"], ["reader-starts-cold"])
        with (mock.patch.object(review, "review", return_value=questions),
              mock.patch.object(pushover, "read_keys", side_effect=AssertionError("held read keys")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(self.run_send(self.arguments(answerable=True)), (6, {}))
        self.assertIn("not sent: reader-starts-cold", errors.getvalue())
        self.assertIsInstance(review.held_for(draft.source), review.NoHold)
        self.assertIsNone(self.reviews()[0]["sent"])

    def test_failed_revision_is_retired_and_cannot_post_on_expiry(self) -> None:
        draft = self.draft(answerable=True)
        held = review.Held(draft.source, 1000, draft, draft, ["Which build stopped?"])
        review.hold(held)
        revised = replace(draft, body="The nightly build stopped. Choose whether to retry.")
        replies = iter((verdict(draft, "rewrite", body=revised.body, failed_rules=[{"rule": "reader-starts-cold", "quote": draft.body}]),
                        verdict(revised, "rewrite", body="Choose retry.", failed_rules=[{"rule": "reader-starts-cold", "quote": revised.body}])))
        def runner(argv: list[str], *, timeout: float, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            value = next(replies) if Path(argv[0]).name == "claude" else verdict(draft)
            return FakeReviewer(value)(argv, timeout=timeout, env=env)
        def read(draft: review.Draft, revision: bool) -> review.ReviewOutcome:
            return REAL_REVIEW(draft, revision, runner=runner)
        with (mock.patch.object(review, "GUIDE", self.keys.parent),
              mock.patch.object(review, "reviewer_environment", return_value=({}, "default")),
              mock.patch.object(review, "review", side_effect=read)):
            self.assertEqual(self.run_send(self.arguments(answerable=True)), (6, {}))
        with mock.patch.object(time, "time", return_value=time.time() + review.claim_stale_seconds() + 600):
            self.assertEqual(review.due(post=mock.Mock(side_effect=AssertionError("retired claim posted")), keys_file=self.keys), 0)
        self.assertIsInstance(review.held_for(draft.source), review.NoHold)
        self.assertIsNone(self.reviews()[0]["sent"])
        self.assertEqual(review.held_path(draft.source).with_suffix(".held").read_text(), review.hold_identity(held))

    def test_held_result_is_published_only_after_its_claim_is_retired(self) -> None:
        draft = self.draft(answerable=True)
        held = review.Held(draft.source, 1000, draft, draft, ["Which build stopped?"])
        review.hold(held)
        retire = review.retire_claim
        with redirect_stdout(io.StringIO()) as output:
            def retire_before_output(held: review.Held) -> None:
                self.assertNotIn("pushover: reviewed JSON:", output.getvalue())
                retire(held)
            with (mock.patch.object(review, "review", return_value=review.Failed(draft, ["reader-starts-cold"])),
                  mock.patch.object(review, "retire_claim", side_effect=retire_before_output)):
                self.assertEqual(self.run_send(self.arguments(answerable=True)), (6, {}))
        self.assertIn('"held": true', output.getvalue())

    def test_withheld_session_note_is_not_posted_but_approved_finished_plan_note_is(self) -> None:
        with mock.patch.object(review, "review", return_value=review.Withheld(self.draft(), "No user action or timely information.")):
            self.assertEqual(self.run_send(["--no-action", "Still working", "The tests are running."]), (6, {}))
            self.assertEqual(self.run_send(["--through-silence", "--text-id", "nate.adhoc", "--value", "sender=Build",
                "--value", "title=still working", "--value", "description=The tests are running."]), (6, {}))
        self.assertEqual(self.run_send(["--no-action", "Plan finished", "The whole plan finished and merged."])[0], 0)

    def test_blocked_review_failure_is_posted_and_reported(self) -> None:
        draft = self.draft()
        failed = review.Failed(replace(draft, priority="2"), ["reader-starts-cold"])
        with (mock.patch.object(review, "review", return_value=failed), redirect_stdout(io.StringIO()) as output):
            code, form = self.run_send(["--priority", "2", "--action", "Choose retry.", draft.title, draft.body])
        self.assertEqual(code, 0)
        self.assertEqual(form["priority"], ["2"])
        self.assertIn("sent despite failed review: reader-starts-cold", output.getvalue())
        self.assertIn("sent despite failed review", str(self.reviews()[0]["detail"]))

    def test_registry_review_failure_sends_rendered_text_and_logs_its_id(self) -> None:
        rendered = push_texts.RenderedPush("test", "script", "decision", "Choose retry", ActionRequired("Choose retry."), "The build stopped.", {})
        wrong = review.Draft("script", "1", "Different title", rendered.action, "Different body", False)
        with (mock.patch.object(push_texts, "render", return_value=rendered),
              mock.patch.object(review, "held_for", side_effect=AssertionError("registry push used session hold")),
              mock.patch.object(pushover, "request_template_fix") as fix,
              mock.patch.object(review, "review", return_value=review.Failed(wrong, ["reader-starts-cold"]))):
            code, form = self.run_send(["--text-id", "test"])
        self.assertEqual(code, 0)
        self.assertEqual(form["title"], [rendered.title])
        self.assertEqual(form["message"], [footed(notification_header(rendered.action) + "\n\n" + rendered.body, "script", "test")])
        self.assertEqual(self.reviews()[0]["text_id"], "test")
        self.assertIn("sent despite failed review", str(self.reviews()[0]["detail"]))
        fix.assert_called_once()
        record = cast(pushover.ReviewedPushRecord, fix.call_args.args[0])
        self.assertEqual(record.get("text_id"), "test")
        self.assertEqual(record.get("failed_rules"), ["reader-starts-cold"])

    def test_registry_rewrite_is_logged_but_the_rendered_text_is_sent(self) -> None:
        rendered = push_texts.RenderedPush("test", "script", "decision", "Choose retry", ActionRequired("Choose retry."), "The build stopped.", {})
        rewrite = review.Draft("script", "1", "Different title", rendered.action, "Different body", False)
        with (mock.patch.object(push_texts, "render", return_value=rendered),
              mock.patch.object(review, "review", return_value=review.Rewritten(rewrite, ["reader-starts-cold"])),
              redirect_stdout(io.StringIO()) as output):
            code, form = self.run_send(["--text-id", "test"])
        self.assertEqual(code, 0)
        self.assertEqual(form["title"], [rendered.title])
        self.assertEqual(form["message"], [footed(notification_header(rendered.action) + "\n\n" + rendered.body, "script", "test")])
        self.assertNotIn("sent as rewritten", output.getvalue())
        self.assertEqual(self.reviews()[0]["verdict"], "rewrite")
        self.assertEqual(cast(dict[str, object], self.reviews()[0]["sent"])["body"], rendered.body)

    def test_approved_registered_text_skips_the_live_review(self) -> None:
        approved = push_texts.approval_date("nixos.ups_battery")
        self.assertRegex(approved, r"^\d{4}-\d{2}-\d{2}$")
        entry = next(item for item in push_texts.catalog() if item.id == "nixos.ups_battery")
        values = entry.examples[0].values
        argv = ["--text-id", entry.id, *(item for key, value in values.items() for item in ("--value", f"{key}={value}"))]
        with (mock.patch.object(review, "review", side_effect=AssertionError("live review of an approved text")),
              redirect_stdout(io.StringIO()) as output):
            code, form = self.run_send(argv)
        self.assertEqual(code, 0)
        self.assertEqual(form["priority"], ["2"])
        detail = f"registered text, approved {approved}"
        self.assertEqual(push_texts.render_entry(entry, values).values, {"charge": "80", "minutes": "20"})
        self.assertEqual(form["title"], ["Power out: natedev on battery, 20 min left"])
        self.assertEqual(form["message"], [footed("Action: Save your open work on natedev now.", "ups", entry.id)])
        self.assertEqual(self.reviews()[0]["detail"], detail)
        self.assertEqual(self.log_lines()[-1]["outcome"], "sent, " + detail)
        self.assertNotIn("failed review", output.getvalue())

    def test_one_line_text_posts_no_title_and_only_its_line(self) -> None:
        entry = push_texts.PushText("test", "script", "note", "codex1 has {left} left; units work alone next",
                                    push_texts.NoActionNeeded(), "", (push_texts.PushExample("typical", {"left": "1%"}),),
                                    purpose="Test.", one_line=True)
        with (mock.patch.object(push_texts, "catalog", return_value=(entry,)),
              mock.patch.object(review, "review", side_effect=approve) as read,
              redirect_stdout(io.StringIO())):
            code, form = self.run_send(["--text-id", "test", "--value", "left=1%"])
        self.assertEqual(code, 0)
        self.assertEqual(cast(review.Draft, read.call_args.args[0]).title, "")
        self.assertNotIn("title", form)
        self.assertEqual(form["message"], [footed("codex1 has 1% left; units work alone next", "script", "test")])
        self.assertEqual(self.log_lines()[-1]["title"], "")

    def test_unapproved_registered_text_is_still_reviewed(self) -> None:
        entry = push_texts.PushText("test", "script", "decision", "Choose retry", push_texts.ActionTemplate("Choose retry."),
                                   "The build stopped.", (push_texts.PushExample("typical", {}),), purpose="Test.")
        with (mock.patch.object(push_texts, "catalog", return_value=(entry,)),
              mock.patch.object(review, "review", side_effect=approve) as read,
              redirect_stdout(io.StringIO())):
            code, _form = self.run_send(["--text-id", "test"])
        self.assertEqual(code, 0)
        read.assert_called_once()
        self.assertEqual(push_texts.approval_date("test"), "")

    def test_fixed_registered_text_still_sends_when_live_review_names_a_template(self) -> None:
        entry = push_texts.PushText("test", "script", "decision", "Choose retry", push_texts.ActionTemplate("Choose retry."),
                                   "The build stopped.", (push_texts.PushExample("typical", {}),), purpose="Test.")
        draft = review.Draft("script", "1", entry.title, ActionRequired("Choose retry."), entry.body, False)
        failure = review.RuleFailure("use-registered-template:test", draft.body)
        with (mock.patch.object(push_texts, "catalog", return_value=(entry,)),
              mock.patch.object(review, "review", return_value=review.Withheld(draft, "Use test", failures=(failure,))) as read,
              redirect_stdout(io.StringIO())):
            code, form = self.run_send(["--text-id", "test"])
        self.assertEqual(code, 0)
        self.assertEqual(read.call_args.kwargs["text_id"], "test")
        self.assertEqual(form["message"], [footed("Action: Choose retry.\n\nThe build stopped.", "script", "test")])
        self.assertIn("sent despite failed review", cast(str, self.log_lines()[-1]["outcome"]))

    def adhoc(self) -> tuple[review.Draft, list[str]]:
        description = "You asked to be told when the /nate skill is ready. It is ready now."
        values = {"sender": "natedev", "title": "the /nate skill is ready", "description": description}
        argv = ["--text-id", "nate.adhoc", *(item for key, value in values.items() for item in ("--value", f"{key}={value}"))]
        draft = review.Draft("natedev", "0", "natedev the /nate skill is ready", NoActionRequired(), description, False)
        return draft, argv

    def test_nate_adhoc_posts_the_draft_with_its_template_footer(self) -> None:
        draft, argv = self.adhoc()
        self.assertRegex(push_texts.approval_date("nate.adhoc"), r"^\d{4}-\d{2}-\d{2}$")
        cases = ((), "send"), (("--user-asked",), "unreviewed: user asked")
        for record_count, (extra, verdict) in enumerate(cases, start=1):
            with (self.subTest(extra=extra), mock.patch.object(review, "review", side_effect=approve) as read,
                  mock.patch.object(review, "held_for", wraps=review.held_for) as lookup,
                  redirect_stdout(io.StringIO()) as output):
                code, form = self.run_send([*argv, *extra])
            records = self.reviews()
            self.assertEqual(len(records), record_count)
            record = records[-1]
            if extra:
                read.assert_not_called()
                lookup.assert_not_called()
                self.assertIn('"reviewed": false', output.getvalue())
                self.assertEqual(record["detail"], "user asked")
            else:
                read.assert_called_once_with(draft, revision=False)
            self.assertEqual(code, 0)
            self.assertEqual(form["title"], [draft.title])
            self.assertEqual(form["message"], [footed(draft.body, draft.source, "nate.adhoc")])
            self.assertIn('"text_id": "nate.adhoc"', output.getvalue())
            self.assertEqual(record["text_id"], "nate.adhoc")
            self.assertEqual(record["verdict"], verdict)

    def test_failed_nate_adhoc_is_held_and_records_its_text_id(self) -> None:
        draft, argv = self.adhoc()
        for outcome in (review.Failed(draft, ["reader-starts-cold"]), review.Withheld(draft, "No timely information.")):
            with (self.subTest(outcome=type(outcome).__name__),
                  mock.patch.object(review, "review", return_value=outcome),
                  mock.patch.object(pushover, "read_keys", side_effect=AssertionError("held push read keys")),
                  mock.patch.object(pushover, "request_template_fix") as fix,
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(self.run_send(argv), (6, {}))
            record = cast(pushover.ReviewedPushRecord, json.loads(output.getvalue().splitlines()[0].removeprefix("pushover: reviewed JSON: ")))
            self.assertIs(record.get("held"), True)
            self.assertEqual(record.get("text_id"), "nate.adhoc")
            self.assertIn("pushover: not sent: ", errors.getvalue())
            self.assertEqual(self.reviews()[-1]["text_id"], "nate.adhoc")
            self.assertIsNone(self.reviews()[-1]["sent"])
            fix.assert_not_called()

    def test_nate_adhoc_sends_and_reports_the_reviewers_rewrite(self) -> None:
        draft, argv = self.adhoc()
        rewrite = replace(draft, title="The /nate skill is ready", body="Rewritten body")
        with (mock.patch.object(review, "review", return_value=review.Rewritten(rewrite, ["reader-starts-cold"])),
              redirect_stdout(io.StringIO()) as output):
            code, form = self.run_send(argv)
        self.assertEqual(code, 0)
        self.assertEqual(form["title"], [rewrite.title])
        self.assertEqual(form["message"], [footed(rewrite.body, draft.source, "nate.adhoc")])
        self.assertIn("pushover: sent as rewritten:\n" + rewrite.title, output.getvalue())
        self.assertIn(rewrite.body, output.getvalue())
        self.assertEqual(self.reviews()[0]["text_id"], "nate.adhoc")
        self.assertEqual(cast(dict[str, object], self.reviews()[0]["sent"])["body"], rewrite.body)

    def test_nate_adhoc_looks_up_and_claims_its_sources_hold(self) -> None:
        draft, argv = self.adhoc()
        held = review.Held(draft.source, 1000, draft, draft, ["Which update?"])
        review.hold(held)
        with (mock.patch.object(review, "held_for", wraps=review.held_for) as lookup,
              mock.patch.object(review, "review", side_effect=approve) as read,
              redirect_stdout(io.StringIO()) as output):
            code, _form = self.run_send(argv)
        self.assertEqual(code, 0)
        self.assertEqual(lookup.call_args_list, [mock.call(draft.source), mock.call(draft.source)])
        read.assert_called_once_with(draft, revision=True)
        self.assertIn('"held_source": "natedev"', output.getvalue())

    def test_cancelled_revision_drops_its_claim_without_posting_or_reporting_a_rewrite(self) -> None:
        draft = self.draft(answerable=True)
        held = review.Held(draft.source, 1000, draft, draft, ["Which build stopped?"])
        review.hold(held)

        def read(revised: review.Draft, revision: bool) -> review.ReviewOutcome:
            self.assertTrue(revision)
            # The reviewer resumes after the gate has cancelled its stale claim.
            sending = review.held_path(held.source).with_suffix(".sending")
            stamp = time.time() - review.claim_stale_seconds()
            os.utime(sending, (stamp, stamp))
            self.assertEqual(review.release_if_matches(held.source, review.hold_identity(held)),
                             review.ReleaseOutcome.RELEASED)
            return review.Rewritten(replace(revised, body="Choose whether to retry the nightly build."),
                                    ["reader-starts-cold"])

        with (mock.patch.object(review, "review", side_effect=read),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(self.run_send(self.arguments(answerable=True)), (5, {}))
        self.assertIn("pushover: replaced: a newer version replaced this push; nothing was sent", output.getvalue())
        self.assertNotIn("pushover: sent", output.getvalue())
        self.assertNotIn("sent as rewritten:", output.getvalue())
        self.assertIsNone(self.reviews()[0]["sent"])
        self.assertEqual(self.reviews()[0]["detail"], "claim cancelled before posting")
        self.assertIsInstance(review.held_for(held.source), review.NoHold)

    def test_successful_revision_records_delivery_before_a_fallback_can_release_it(self) -> None:
        draft = self.draft(answerable=True)
        held = review.Held(draft.source, 1000, draft, draft, ["Which build stopped?"])
        review.hold(held)
        self.assertEqual(self.run_send(self.arguments(answerable=True))[0], 0)
        self.assertEqual(review.release_if_matches(held.source, review.hold_identity(held)),
                         review.ReleaseOutcome.DELIVERED)

    def test_failed_revision_restores_the_previous_hold(self) -> None:
        draft = self.draft(answerable=True)
        held = review.Held(draft.source, 1000, draft, draft, ["Which build stopped?"])
        review.hold(held)
        code, _ = self.run_send(self.arguments(answerable=True), status=500, body=b'{"status":0}')
        self.assertEqual(code, 1)
        found = review.held_for(draft.source)
        self.assertIsInstance(found, review.LiveHold)
        assert isinstance(found, review.LiveHold)
        self.assertEqual(found.hold, held)
        self.assertIsNone(self.reviews()[0]["sent"])

    def test_expiry_claim_prevents_a_revision_from_posting_twice(self) -> None:
        draft = self.draft(answerable=True)
        review.hold(review.Held(draft.source, 1000, draft, draft, ["Which build stopped?"]))
        self.assertTrue(review.claim(draft.source))
        with mock.patch.object(review, "review", side_effect=AssertionError("review during delivery")):
            self.assertEqual(self.run_send(self.arguments(answerable=True)), (4, {}))


    def test_switch_off_skips_reviewer_and_logs_original(self) -> None:
        with redirect_stdout(io.StringIO()):
            _ = review.switch("off")
        with mock.patch.object(review, "review", side_effect=AssertionError("review while off")):
            code, form = self.run_send(self.arguments())
        self.assertEqual(code, 0)
        self.assertEqual(form["message"], [footed(notification_header(self.draft().action) + "\n\n" + self.draft().body, "writer")])
        self.assertIn("review: off", str(self.log_lines()[0]["outcome"]))

    def test_review_off_preserves_multiline_and_single_line_actions(self) -> None:
        with redirect_stdout(io.StringIO()):
            _ = review.switch("off")
        for action in ("Choose A\nor B", "Choose A or B"):
            for body in ("Choose in the natedev terminal.", "B" * 1100):
                with (self.subTest(action=action, body_length=len(body)),
                      mock.patch.object(review, "review", side_effect=AssertionError("review while off"))):
                    code, form = self.run_send(["--action", action, "Build stopped", body])
                expected_body = body[:1024 - len("Action: " + action + "\n")]
                footer = footed("")
                self.assertEqual(code, 0)
                self.assertEqual(form["message"], [("Action: " + action + "\n\n" + expected_body)[:1024 - len(footer)] + footer])
                self.assertEqual(cast(dict[str, object], self.reviews()[-1]["draft"])["body"], expected_body)

    def test_unreviewed_preserves_multiline_and_single_line_actions(self) -> None:
        for action in ("Choose A\nor B", "Choose A or B"):
            for body in ("Choose in the natedev terminal.", "B" * 1100):
                with (self.subTest(action=action, body_length=len(body)),
                      mock.patch.object(review, "review", return_value=review.Unreviewed("timeout"))):
                    code, form = self.run_send(["--action", action, "Build stopped", body])
                expected_body = body[:1024 - len("Action: " + action + "\n")]
                footer = footed("")
                self.assertEqual(code, 0)
                self.assertEqual(form["message"], [("Action: " + action + "\n\n" + expected_body)[:1024 - len(footer)] + footer])
                self.assertEqual(cast(dict[str, object], self.reviews()[-1]["draft"])["body"], expected_body)

    def test_action_refusal_happens_before_review(self) -> None:
        with mock.patch.object(review, "review", side_effect=AssertionError("review refused action")):
            self.assertEqual(self.run_send(["--action", "none", "title", "body"]), (2, {}))

    def test_unreviewed_failures_send_original_and_log_why(self) -> None:
        draft = self.draft()
        for why in ("timeout", "bad JSON", "reviewer exit 1", "no guide", "no quota"):
            with self.subTest(why=why), mock.patch.object(review, "review", return_value=review.Unreviewed(why)):
                code, form = self.run_send(self.arguments())
            self.assertEqual(code, 0)
            self.assertEqual(form["message"], [footed(notification_header(draft.action) + "\n\n" + draft.body, "writer")])
            self.assertIn("unreviewed: " + why, str(self.log_lines()[-1]["outcome"]))
            self.assertEqual(self.reviews()[-1]["verdict"], "unreviewed: " + why)

    def test_configured_reviewer_timeout_still_posts_inside_the_derived_sender_wait(self) -> None:
        draft = self.draft()
        runner = FakeReviewer(verdict(draft))
        elapsed = [0.0]

        def process(argv: list[str], *, timeout: float, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            if Path(argv[0]).name == "claude":
                self.assertLessEqual(timeout, 90)
                elapsed[0] += timeout
                raise subprocess.TimeoutExpired(argv, timeout)
            return runner(argv, timeout=timeout, env=env)

        def read(draft: review.Draft, revision: bool) -> review.ReviewOutcome:
            return REAL_REVIEW(draft, revision, runner=process)

        posted: list[bytes] = []

        def post(_url: str, data: bytes) -> tuple[int, bytes]:
            elapsed[0] += pushover.TIMEOUT_S
            posted.append(data)
            return 200, b'{"status":1}'

        with (mock.patch.object(review, "GUIDE", self.keys.parent),
              mock.patch.object(review, "reviewer_environment", return_value=({}, "default")),
              mock.patch.object(time, "monotonic", side_effect=lambda: elapsed[0]),
              mock.patch.object(review, "review", side_effect=read),
              mock.patch.object(review, "review_timeout_seconds", return_value=90)):
            self.assertEqual(registered_send(self.arguments(), self.keys, post), 0)
            self.assertLess(elapsed[0], review.user_send_seconds())
        self.assertEqual(len(posted), 1)
        self.assertEqual(elapsed[0], 105)
        self.assertEqual(urllib.parse.parse_qs(posted[0].decode())["message"],
                         [footed(notification_header(draft.action) + "\n\n" + draft.body, "writer")])
        self.assertIn("unreviewed: timeout", str(self.log_lines()[0]["outcome"]))

    def silence_on(self) -> None:
        with redirect_stdout(io.StringIO()):
            self.assertEqual(silence.on(None, lambda _argv: 1), 0)

    def test_silence_keeps_a_push_and_exits_zero_without_posting(self) -> None:
        arguments = ["--text-id", "nate.adhoc", "--value", "sender=Build", "--value", "title=done",
                     "--value", "description=You asked to be told when the build passed. The build passed."]
        for extra, outcome in (
            ([], "kept: silence until off"),
            (["--user-asked"], "kept: silence until off, user asked"),
        ):
            state = self.keys.parent / ("user-asked" if extra else "agent-note")
            with self.subTest(extra=extra), mock.patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(state)}):
                self.silence_on()
                with redirect_stdout(io.StringIO()) as output:
                    code, form = self.run_send([*arguments, *extra])
                self.assertEqual((code, form), (0, {}))
                self.assertIn("pushover: kept: silence until off\n", output.getvalue())
                self.assertEqual([push["title"] for push in silence.read_kept()], ["Build done"])
                self.assertEqual(self.log_lines()[-1]["outcome"], outcome)
                with redirect_stdout(io.StringIO()):
                    code, form = self.run_send(["--through-silence", *arguments, *extra])
                self.assertEqual(code, 0)
                self.assertEqual(form["priority"], ["0"])
                self.assertTrue({"retry", "expire", "tags"}.isdisjoint(form))
                self.assertEqual([push["title"] for push in silence.read_kept()], ["Build done"])

    def test_natedev_delivery_command_keeps_or_posts_the_reviewed_push(self) -> None:
        for silent, priority, policy in (
            (False, "0", silence.SilencePolicy.KEEP_DURING_SILENCE),
            (True, "0", silence.SilencePolicy.KEEP_DURING_SILENCE),
            (True, "2", silence.SilencePolicy.KEEP_DURING_SILENCE),
            (True, "0", silence.SilencePolicy.SEND_THROUGH_SILENCE),
        ):
            with (self.subTest(silent=silent, priority=priority, policy=policy),
                  mock.patch.dict(os.environ, {"HOME": str(self.keys.parent),
                      "NOTIFY_STATE_DIR": str(self.keys.parent / f"state-{silent}-{priority}-{policy.value}")})):
                if silent:
                    self.silence_on()
                push: silence.KeptPush = {"source": "Mac unit", "priority": priority, "title": "Build done",
                    "message": "Action: Check the build\nThe build passed.", "detail": "reviewed",
                    "key": "build", "text_id": "fixture.admitted", "due": "",
                    "need": "blocked" if priority == "2" else "note", "reference": push_reference.NO_REFERENCE}
                if policy == silence.SilencePolicy.SEND_THROUGH_SILENCE:
                    push["silence_policy"] = policy
                posted: list[dict[str, list[str]]] = []

                def post(_url: str, data: bytes) -> tuple[int, bytes]:
                    posted.append(urllib.parse.parse_qs(data.decode()))
                    return 200, b'{"status":1}'

                with (mock.patch("sys.stdin", io.StringIO(json.dumps(push))),
                      redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                    code = pushover.main(["deliver"], self.keys, post)
                self.assertEqual(code, 0, errors.getvalue())
                self.assertEqual(errors.getvalue(), "")
                if silent and priority != "2" and policy == silence.SilencePolicy.KEEP_DURING_SILENCE:
                    self.assertEqual(output.getvalue(), "pushover: kept: silence until off\n")
                    self.assertEqual(posted, [])
                    self.assertEqual(silence.read_kept(), [push])
                else:
                    self.assertEqual(output.getvalue(), "pushover: sent\n")
                    self.assertEqual(len(posted), 1)
                    self.assertEqual(posted[0]["priority"], [priority])
                    self.assertEqual(posted[0]["message"], [footed("Action: Check the build\n\nThe build passed.", "Mac unit")])
                    self.assertEqual(silence.read_kept(), [])

    def test_key_reaches_the_kept_push_and_a_newer_push_with_it_replaces_the_older(self) -> None:
        self.silence_on()
        with redirect_stdout(io.StringIO()):
            for title in ("Old note", "New note"):
                code, _form = self.run_send(["--source", "hana", "--key", "subject", "--no-action", title, f"{title} body."])
                self.assertEqual(code, 0)
        self.assertEqual([(push["title"], push["key"]) for push in silence.read_kept()], [("New note", "subject")])

    def test_silence_never_keeps_a_blocked_push(self) -> None:
        self.silence_on()
        with redirect_stdout(io.StringIO()):
            code, form = self.run_send(["--priority", "2", "--action", "check the UPS", "Power is out", "The UPS is on battery."])
        self.assertEqual(code, 0)
        self.assertEqual(form["title"], ["Power is out"])
        self.assertEqual(silence.read_kept(), [])

    def test_silence_off_posts_the_kept_pushes_oldest_first_as_they_would_have_gone_out(self) -> None:
        self.silence_on()
        with redirect_stdout(io.StringIO()):
            for title in ("First", "Second"):
                _ = self.run_send(["--no-action", title, f"{title} body."])
        posted: list[dict[str, list[str]]] = []

        def post(_url: str, data: bytes) -> tuple[int, bytes]:
            posted.append(urllib.parse.parse_qs(data.decode()))
            return 200, b'{"status":1}'

        with (mock.patch.object(push_texts, "catalog", return_value=(*push_texts.catalog(), KEPT_NOTE)),
              redirect_stdout(io.StringIO()) as output):
            code = silence.off(lambda _argv: 0, lambda push: pushover.post_kept(push, self.keys, post))
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), "pushover: sent\n" * 2 + "silence off; 2 kept pushes delivered\n")
        self.assertEqual([(form["title"], form["message"]) for form in posted],
                         [(["First"], [footed("First body.")]),
                          (["Second"], [footed("Second body.")])])
        self.assertEqual(self.log_lines()[-1]["outcome"], "sent, kept during silence")
        with redirect_stdout(io.StringIO()):
            code, form = self.run_send(["--no-action", "Third", "Third body."])
        self.assertEqual(form["title"], ["Third"])

    def test_ups_push_kept_during_silence_is_dropped_if_the_alert_is_off_at_release(self) -> None:
        config = self.keys.parent / "alerts.conf"
        _ = write_config_fixture(config, "off=none\n")
        self.silence_on()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_send(["--text-id", "nixos.ups_no_contact"]), (0, {}))
        self.assertEqual([push["text_id"] for push in silence.read_kept()], ["nixos.ups_no_contact"])

        _ = write_config_fixture(config, "off=6\n")

        def post(_url: str, _data: bytes) -> tuple[int, bytes]:
            self.fail("The UPS push posted after its alert switched off.")

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(silence.off(lambda _argv: 0, lambda push: pushover.post_kept(push, self.keys, post)), 0)
        self.assertEqual(silence.read_kept(), [])
        self.assertIn("0 kept pushes delivered; 1 dropped", output.getvalue())


    def test_silence_release_discards_saved_repeat_flood_pushes_and_posts_other_pushes(self) -> None:
        for template, reason in (("message.repeat_flood", "retired template message.repeat_flood"),
                                 ("session.needs_go", "Go ask L412/A1 closed or unavailable")):
            with self.subTest(template=template):
                self.silence_on()
                with redirect_stdout(io.StringIO()):
                    if template == "message.repeat_flood":
                        kept = silence.keep_here({"source": "send-repeat-guard", "priority": "0",
                            "title": "Repeated messages held", "message": "No action needed.",
                            "detail": "", "key": "old-flood", "text_id": template})
                        self.assertIsInstance(kept, silence.Kept)
                    else:
                        item = self.go_item()
                        ask = self.add_go_ask(item, "Check the phase files")
                        open_ask = self.add_go_ask(item, ask.what)
                        self.assertEqual(self.run_send(["--text-id", template, "--value", "sender=trunk",
                            "--value", "session=trunk", "--value", "item=412", "--value", f"ask={ask.ask_id}"]), (0, {}))
                        _ = the_list.give_go(item.producer, item.id, ask.ask_id, "go-fixture", source="test")
                        self.assertEqual(self.run_send(["--text-id", template, "--value", "sender=herdr",
                            "--value", "session=herdr", "--value", "item=412", "--value", f"ask={open_ask.ask_id}"]), (0, {}))
                    code, form = self.run_send(["--no-action", "Build done", "The build passed."])
                self.assertEqual((code, form), (0, {}))
                posted: list[str] = []

                def post(_url: str, data: bytes) -> tuple[int, bytes]:
                    posted.append(urllib.parse.parse_qs(data.decode())["title"][0])
                    return 200, b'{"status":1}'

                with (mock.patch.object(push_texts, "catalog", return_value=(*push_texts.catalog(), KEPT_NOTE)),
                      redirect_stdout(io.StringIO()) as output):
                    self.assertEqual(silence.off(lambda _argv: 0, lambda push: pushover.post_kept(push, self.keys, post)), 0)
                self.assertEqual(posted, ["Build done"] if template == "message.repeat_flood"
                                 else ["herdr waits for your go", "Build done"])
                self.assertEqual(silence.read_kept(), [])
                self.assertIn("1 kept push delivered; 1 dropped" if template == "message.repeat_flood"
                              else "2 kept pushes delivered; 1 dropped", output.getvalue())
                drops = [line for line in self.log_lines() if line["outcome"] == "dropped: " + reason]
                self.assertEqual(len(drops), 1)
                self.assertEqual(drops[0]["template"], template)
                if template == "message.repeat_flood":
                    self.assertEqual([line["outcome"] for line in self.log_lines()
                                      if line["source"] == "send-repeat-guard"],
                                     ["dropped: retired template message.repeat_flood"])

    def test_silence_release_drops_a_kept_codex_reset_push(self) -> None:
        self.silence_on()
        push: silence.KeptPush = {
            "source": "codex", "priority": "0", "title": "Codex is ready for your reset",
            "message": "Action: Redeem your reset.", "detail": "", "key": "reset",
            "text_id": "codex.reset_ready",
        }
        self.assertIsInstance(silence.keep_here(push), silence.Kept)
        post = mock.Mock(side_effect=AssertionError("Retired push posted"))
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(silence.off(lambda _argv: 0,
                lambda kept: pushover.post_kept(kept, self.keys, post)), 0)
        post.assert_not_called()
        self.assertEqual(silence.read_kept(), [])
        self.assertIn("0 kept pushes delivered; 1 dropped", output.getvalue())
        self.assertEqual(self.log_lines()[-1]["outcome"], f"dropped: retired template {push['text_id']}")

    def test_silence_release_drops_all_kept_rca_follow_up_pushes(self) -> None:
        self.silence_on()
        text_ids = ("permission.rca_started", "permission.rca_fixed", "permission.rca_fixed_rewritten")
        for number, text_id in enumerate(text_ids, start=1):
            push: silence.KeptPush = {
                "source": "builds", "priority": "0", "title": "Permission case",
                "message": "No action needed.", "detail": "", "key": f"rca-261124-{number}", "text_id": text_id,
            }
            self.assertIsInstance(silence.keep_here(push), silence.Kept)
        self.assertEqual([push["text_id"] for push in silence.read_kept()], list(text_ids))
        post = mock.Mock(side_effect=AssertionError("Retired RCA push posted"))
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(silence.off(lambda _argv: 0,
                lambda push: pushover.post_kept(push, self.keys, post)), 0)
        post.assert_not_called()
        self.assertEqual(silence.read_kept(), [])
        self.assertIn("0 kept pushes delivered; 3 dropped", output.getvalue())
        self.assertEqual([line["outcome"] for line in self.log_lines()],
                         [f"dropped: retired template {text_id}" for text_id in text_ids])

    def test_a_push_after_a_missed_end_posts_the_kept_pushes_first(self) -> None:
        self.silence_on()
        with redirect_stdout(io.StringIO()):
            _ = self.run_send(["--no-action", "First", "First body."])
        record = silence.read_state()
        assert record is not None
        past = (datetime.now().astimezone() - timedelta(minutes=5)).isoformat()
        _ = silence.state_file().write_text(json.dumps({**record, "until": past}))
        posted: list[str] = []

        def post(_url: str, data: bytes) -> tuple[int, bytes]:
            posted.append(urllib.parse.parse_qs(data.decode())["title"][0])
            return 200, b'{"status":1}'

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(registered_send(["--no-action", "Second", "Second body."], self.keys, post), 0)
        self.assertEqual(posted, ["First", "Second"])
        self.assertIn("silence ended at its end time; 1 kept push delivered", errors.getvalue())
        self.assertIsNone(silence.read_state())


if __name__ == "__main__":
    _ = unittest.main()
