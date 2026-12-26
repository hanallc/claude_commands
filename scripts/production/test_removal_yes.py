"""Test nate's typed yes for one removal kind (List 6245)."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import io
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import cast, override
import unittest
from unittest import mock

from scripts.lib import conf, finished_output, prompt_ledger, removal_approval, removal_guard, target_leftovers, transcripts
from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, write_text_atomic
from scripts.lib.removal_approval import ApprovalPlace, RemovalKind
from scripts.lib.removal_bwrap_test_support import PRODUCER, SHOWRUNNER, UNIT, ProducerTab, staff_text
from scripts.lint import session_sweep, sweep
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import send_budget
from scripts.production import duty_alert, removal_yes, staff
from scripts.production.removal_yes import ShownList, YesRecord
from scripts.review_links.public_yes import YesRefused
from scripts.worktree.worktree_links import project_folder

BUILD = RemovalKind.BUILD_OUTPUT
SCRATCH = RemovalKind.SCRATCH
PLAIN_YES = ("yes", "yes for sure", "yes to all", "yes that's fine", "yes that’s fine", "yes, delete all", "ok", "okay",
             "approve", "approved", "yes, go ahead", "yes, delete them, thanks", "ok, thanks", "yes (all)\nplease")
NOT_PLAIN = ("thanks, that's ok", "it's ok, thanks", "ok, no thanks", "yes to scratch only", "yes, scratch that",
             "yes, but not all", "yes?", "yes!", "that's fine", "sure", "", "yes 👍")


def shown(kind: RemovalKind, *names: str) -> ShownList:
    return ShownList(kind, "/lists/sweep-1a.jsonl", tuple(f"row {name}" for name in names or ("one", "two")))


@unittest.skipUnless(sys.platform == "linux", "a yes record counts only on natedev")
class YesCase(unittest.TestCase):
    home: Path = Path()
    place: ApprovalPlace = ApprovalPlace(Path(), 0, Path())

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="removal-yes-"))).resolve()
        self.home.chmod(0o755)
        self.place = ApprovalPlace(self.home / "approvals", os.getuid(), self.home)
        _ = write_config_fixture(self.home / "config/prompt_ledger.conf",
                                 f"directory={self.home / 'ledger'}\nmatch_seconds=10\n")
        _ = (self.home / "staff.json").write_text(staff_text(self.home / "checkout"))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.home), "CONF_DIR": str(self.home / "config"), "STAFF_FILE": str(self.home / "staff.json"),
            "CLAUDE_CODE_SESSION_ID": PRODUCER, "CODEX_THREAD_ID": "", "CLAUDE_CONFIG_DIR": ""})))
        _ = self.enterContext(mock.patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.home))))
        _ = self.enterContext(mock.patch.object(removal_approval, "approval_place", return_value=self.place))
        self.forget()

    def forget(self) -> None:
        """Start as a new process that has checked no record."""
        removal_yes.evidence_fault.cache_clear()

    def tab(self, session: str = PRODUCER, checkout: str = "checkout") -> ProducerTab:
        folder = self.home / ".claude7/projects" / project_folder(self.home / checkout)
        return ProducerTab(folder / f"{session}.jsonl", self.home / "ledger")

    def fault(self, kind: RemovalKind = BUILD) -> str:
        self.forget()
        return removal_approval.approval_fault(kind)

    def check_refused(self, tab: ProducerTab, words: str, moment: datetime, *lists: ShownList, reason: str = "") -> None:
        """The command refuses the words. A record that a program writes for them does not count either."""
        lists = lists or (shown(BUILD),)
        with self.assertRaises((YesRefused, OSError)) as refused:
            _ = removal_yes.approve(tab.session, words, lists)
        self.assertIn(reason, str(refused.exception))
        for item in lists:
            self.assertFalse(removal_approval.yes_path(item.kind).exists())
        size = tab.transcript.stat().st_size
        forged = YesRecord(lists[0], words, moment, tab.session, staff.StaffId(PRODUCER), transcripts.ByteRange(0, size))
        path = forged.save()
        fault = self.fault(lists[0].kind)
        self.assertIn("does not count", fault)
        self.assertIn(reason, fault)
        path.unlink()

    def write_root_record(self, kind: RemovalKind, approved_at: str = "") -> None:
        self.place.folder.mkdir(mode=0o755, exist_ok=True)
        path = self.place.folder / f"{kind.value}.json"
        _ = path.write_text(json.dumps({"kind": kind.value, "words": "yes", "first_run_sha256": "0" * 64,
                                        **({"approved_at": approved_at} if approved_at else {})}))
        path.chmod(0o644)


class YesTests(YesCase):
    def test_a_yes_starts_each_kind_but_the_mac(self) -> None:
        """A new RemovalKind needs no change in removal_yes."""
        for kind in RemovalKind:
            with self.subTest(kind=kind):
                tab = self.tab()
                item = shown(kind)
                _ = tab.show(f"{kind.words}: 2 rows, 0.00 GiB {item.mark}")
                moment = tab.typed("Yes, delete all")
                [path] = removal_yes.approve(PRODUCER, "Yes, delete all", [item])
                saved = cast(dict[str, object], json.loads(path.read_text()))
                self.assertEqual(saved, saved | {
                    "kind": kind.value, "words": "Yes, delete all", "session": PRODUCER, "producer": PRODUCER,
                    "time": moment.isoformat(), "report": item.report, "first_run_sha256": item.digest,
                    "rows": list(item.rows)})
                waits = "" if kind is not RemovalKind.MAC else "mac (the Mac) waits for nate's approval"
                self.assertIn(waits, self.fault(kind))
                self.assertEqual(self.fault(kind) == "", kind is not RemovalKind.MAC)
                path.unlink()
                self.assertNotEqual(self.fault(kind), "")

    def test_a_plain_yes_counts(self) -> None:
        for form in PLAIN_YES:
            for words in (form, form.upper(), form.capitalize(), f"{form}."):
                with self.subTest(words=words):
                    tab = self.tab()
                    _ = tab.show(shown(SCRATCH).mark)
                    _ = tab.typed(words)
                    [path] = removal_yes.approve(PRODUCER, words, [shown(SCRATCH)])
                    self.assertEqual(self.fault(SCRATCH), "")
                    path.unlink()

    def test_all_other_text_is_no_yes(self) -> None:
        for words in NOT_PLAIN:
            with self.subTest(words=words):
                self.assertNotEqual(removal_yes.plain_yes_problem(words), "")
                tab = self.tab()
                _ = tab.show(shown(SCRATCH).mark)
                self.check_refused(tab, words, tab.typed(words), shown(SCRATCH))

    def test_a_refusal_names_the_words_and_stays_short(self) -> None:
        tab = self.tab()
        _ = tab.show(shown(BUILD).mark)
        self.check_refused(tab, "ok, keep them", tab.typed("ok, keep them"),
                           reason="The words are not a plain yes: 'keep'. Ask nate for a plain yes.")
        for words in ("yes " + "keep them " * 20_000, "yes " + "k" * 200_000):
            self.assertLess(len(removal_yes.plain_yes_problem(words)), 120)

    def test_other_words_than_the_prompt_do_not_count(self) -> None:
        tab = self.tab()
        _ = tab.show(shown(BUILD).mark)
        moment = tab.typed("Yes, delete all")
        for words in ("yes", "Yes, delete all of it", "yes, delete all", "ok", " "):
            with self.subTest(words=words):
                self.check_refused(tab, words, moment, reason="no prompt that nate typed")

    def test_a_failed_save_leaves_no_record(self) -> None:
        tab = self.tab()
        lists = [shown(BUILD), shown(SCRATCH)]
        _ = tab.show(" ".join(item.mark for item in lists))
        _ = tab.typed("yes")
        removal_approval.yes_path(SCRATCH).mkdir(parents=True)
        with self.assertRaises(OSError):
            _ = removal_yes.approve(PRODUCER, "yes", lists)
        self.assertFalse(removal_approval.yes_path(BUILD).exists())

    def test_a_save_that_fails_after_the_replacement_leaves_no_record(self) -> None:
        tab = self.tab()
        lists = [shown(BUILD), shown(SCRATCH)]
        _ = tab.show(" ".join(item.mark for item in lists))
        _ = tab.typed("yes")

        def unconfirmed(path: Path, content: str, *, new_file_mode: int) -> None:
            write_text_atomic(path, content, new_file_mode=new_file_mode)
            if path == removal_approval.yes_path(SCRATCH):
                raise AtomicDurabilityUnconfirmed("no folder sync")

        with (mock.patch.object(removal_yes, "write_text_atomic", side_effect=unconfirmed),
              self.assertRaises(AtomicDurabilityUnconfirmed)):
            _ = removal_yes.approve(PRODUCER, "yes", lists)
        self.assertEqual([removal_approval.yes_path(item.kind).exists() for item in lists], [False, False])

    def test_a_queued_prompt_with_no_readable_time_is_a_turn(self) -> None:
        tab = self.tab()
        _ = tab.show(shown(BUILD).mark)
        _ = tab.add({"type": "attachment", "attachment": {
            "type": "queued_command", "prompt": "no, wait", "commandMode": "prompt", "origin": {"kind": "human"},
            "humanTurn": True, "timestamp": "soon"}})
        self.check_refused(tab, "yes", tab.typed("yes"), reason="does not show (build-output ")

    def test_words_that_nate_did_not_type_do_not_count(self) -> None:
        def row(fields: dict[str, object], content: object = "yes") -> Callable[[ProducerTab], datetime]:
            return lambda tab: tab.add({"type": "user", "message": {"role": "user", "content": content}, **fields})

        human = {"origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "typed"}
        paste = '<pasted_content id="a1">\nyes\n</pasted_content>'
        cases: dict[str, Callable[[ProducerTab], datetime]] = {
            "peer message": row({"origin": {"kind": "peer"}, "turnOrigin": "peer"}),
            "hook text": row({**human, "isMeta": True}),
            "subagent row": row({**human, "isSidechain": True}),
            "tool result": row({**human, "toolUseResult": "yes"}, [{"type": "tool_result", "content": "yes"}]),
            "script line": lambda tab: tab.typed("yes", source="script"),
            "no prompt record": lambda tab: tab.typed("yes", source=None),
            "pasted block": lambda tab: tab.typed(paste),
        }
        for name, add in cases.items():
            with self.subTest(name):
                tab = self.tab()
                _ = tab.show(shown(BUILD).mark)
                self.check_refused(tab, "yes", add(tab), reason="no prompt that nate typed")
        for words in (f"yes\n{paste}", "<command-name>/next</command-name>\n<command-args>yes</command-args>"):
            with self.subTest(words=words):
                tab = self.tab()
                _ = tab.show(shown(BUILD).mark)
                self.check_refused(tab, words, tab.typed(words))

    def test_the_list_must_be_between_the_last_prompt_and_the_yes(self) -> None:
        mark = shown(BUILD).mark
        absent = "does not show (build-output "
        with self.subTest("the yes is before the list"):
            tab = self.tab()
            moment = tab.typed("yes")
            _ = tab.show(mark)
            self.check_refused(tab, "yes", moment, reason=absent)
        with self.subTest("another prompt is between the list and the yes"):
            tab = self.tab()
            _ = tab.show(mark)
            _ = tab.typed("what time is it")
            _ = tab.show("It is noon.")
            self.check_refused(tab, "yes", tab.typed("yes"), reason=absent)
        turns: tuple[tuple[str, str, prompt_ledger.Source | None], ...] = (
            ("a command with no arguments", "<command-name>/next</command-name>\n<command-args></command-args>", "typed"),
            ("only a paste", '<pasted_content id="a1">\nnotes\n</pasted_content>', "typed"),
            ("no line in the prompt record", "no, wait", None))
        for name, words, source in turns:
            with self.subTest(name):
                tab = self.tab()
                _ = tab.show(mark)
                _ = tab.typed(words, source=source)
                _ = tab.show("Merge the docs change?")
                self.check_refused(tab, "yes", tab.typed("yes"), reason=absent)
        with self.subTest("a queued paste"):
            tab = self.tab()
            _ = tab.show(mark)
            _ = tab.add({"type": "attachment", "attachment": {
                "type": "queued_command", "prompt": '<pasted_content id="a1">\nnotes\n</pasted_content>',
                "commandMode": "prompt", "origin": {"kind": "human"}, "humanTurn": True}})
            self.check_refused(tab, "yes", tab.typed("yes"), reason=absent)
        with self.subTest("the text shows another list"):
            tab = self.tab()
            _ = tab.show(shown(BUILD, "other").mark)
            self.check_refused(tab, "yes", tab.typed("yes"), reason=absent)
        with self.subTest("one kind of two is not in the text"):
            tab = self.tab()
            _ = tab.show(mark)
            self.check_refused(tab, "yes", tab.typed("yes"), shown(SCRATCH), shown(BUILD), reason="does not show (scratch ")
        with self.subTest("a command without promptSource waits in the queue"):
            tab = self.tab()
            _ = tab.show(mark)
            command = self.wait_in_queue(tab, with_words=False)
            typed = self.wait_in_queue(tab, with_words=False)
            _ = tab.typed("<command-name>/next</command-name>\n<command-args></command-args>", source=None)
            del tab.rows[-1]["promptSource"]
            tab.rows[-1]["sentAtMs"] = round(command.timestamp() * 1000)
            _ = self.deliver(tab, typed)
            self.check_refused(tab, "yes", typed, reason=absent)

    def test_one_yes_approves_each_kind_in_the_text(self) -> None:
        tab = self.tab()
        lists = [shown(BUILD), shown(SCRATCH)]
        _ = tab.show("\n".join(item.mark for item in lists))
        _ = tab.typed("yes to all")
        self.assertEqual(len(removal_yes.approve(PRODUCER, "yes to all", lists)), 2)
        self.assertEqual((self.fault(BUILD), self.fault(SCRATCH)), ("", ""))
        self.assertNotEqual(self.fault(RemovalKind.SESSION), "")

    def test_a_different_question_after_the_list_takes_the_yes(self) -> None:
        tab = self.tab()
        _ = tab.show(shown(BUILD).mark)
        _ = tab.show("Merge the docs change?")
        self.check_refused(tab, "yes", tab.typed("yes"), reason="last text before the yes does not show (build-output ")

    def test_a_message_of_a_unit_does_not_hide_a_later_question(self) -> None:
        tab = self.tab()
        _ = tab.show(shown(BUILD).mark)
        _ = tab.add({"type": "user", "origin": {"kind": "peer"}, "turnOrigin": "peer",
                     "message": {"role": "user", "content": "The docs change is ready."}})
        _ = tab.show("Merge the docs change?")
        self.check_refused(tab, "yes", tab.typed("yes"), reason="last text before the yes does not show (build-output ")

    def test_two_kinds_in_two_texts_do_not_count(self) -> None:
        tab = self.tab()
        _ = tab.show(shown(BUILD).mark)
        _ = tab.show(shown(SCRATCH).mark)
        self.check_refused(tab, "yes", tab.typed("yes"), shown(BUILD), shown(SCRATCH),
                           reason="last text before the yes does not show (build-output ")

    def test_a_text_with_no_words_after_the_list_does_not_count(self) -> None:
        for text in ("—", " —\n", "", " \n"):
            with self.subTest(text=text):
                tab = self.tab()
                _ = tab.show(shown(BUILD).mark)
                _ = tab.show("Merge the docs change?")
                start = tab.transcript.stat().st_size
                _ = tab.show(shown(BUILD).mark)
                _ = tab.show(text)
                _ = tab.typed("yes")
                _ = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])
                self.assertEqual(removal_yes.read_record(BUILD).place,
                                 transcripts.ByteRange(start, tab.transcript.stat().st_size))
                self.assertEqual(self.fault(), "")

    def test_the_time_and_then_the_place_in_the_file_give_the_last_text(self) -> None:
        mark, question = shown(BUILD).mark, "Merge the docs change?"
        for name, texts, counts in (("same time, list last", ((question, 0), (mark, 0)), True),
                                    ("same time, question last", ((mark, 0), (question, 0)), False),
                                    ("list later, question last in the file", ((mark, 1), (question, 0)), True),
                                    ("question later, list last in the file", ((question, 1), (mark, 0)), False)):
            with self.subTest(name):
                tab = self.tab()
                for text, seconds in texts:
                    _ = tab.show(text)
                    tab.rows[-1]["timestamp"] = (tab.clock.replace(second=0) + timedelta(seconds=seconds)).isoformat()
                    tab.clock -= timedelta(minutes=1)
                tab.clock += timedelta(minutes=2)
                moment = tab.typed("yes")
                if not counts:
                    self.check_refused(tab, "yes", moment, reason="does not show (build-output ")
                    continue
                [path] = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])
                with mock.patch.object(transcripts, "open_transcript", side_effect=AssertionError("a whole read")):
                    self.assertEqual(self.fault(), "")
                path.unlink()

    def wait_in_queue(self, tab: ProducerTab, *, with_words: bool = True) -> datetime:
        tab.clock = tab.clock.replace(microsecond=123000)
        return tab.add({"type": "queue-operation", "operation": "enqueue", **({"content": "yes"} if with_words else {})})

    def deliver(self, tab: ProducerTab, sent: datetime | int | str | float | None = None, *,
                words: str = "yes") -> datetime:
        moment = tab.typed(words)
        tab.rows[-1]["promptSource"] = "queued"
        if sent is not None:
            tab.rows[-1]["sentAtMs"] = round(sent.timestamp() * 1000) if isinstance(sent, datetime) else sent
        tab.save()
        return moment

    def test_a_queued_yes_typed_before_the_list_does_not_count(self) -> None:
        for with_words in (True, False):
            with self.subTest(with_words=with_words):
                tab = self.tab()
                _ = tab.show("Merge the docs change?")
                typed = self.wait_in_queue(tab, with_words=with_words)
                _ = tab.show(shown(BUILD).mark)
                delivered = self.deliver(tab, None if with_words else typed)
                self.check_refused(tab, "yes", typed, reason="last text before the yes does not show (build-output ")
                self.check_refused(tab, "yes", delivered)

        with self.subTest("another prompt has an invalid time and arrives when the user types yes"):
            tab = self.tab()
            tab.clock = tab.clock.replace(microsecond=123000)
            typed = self.deliver(tab, -1, words="continue")
            _ = tab.show(shown(BUILD).mark)
            _ = self.deliver(tab, typed)
            self.check_refused(tab, "yes", typed, reason="last text before the yes does not show (build-output ")

    def test_a_queued_yes_typed_after_the_list_counts(self) -> None:
        for delay in (None, timedelta(milliseconds=15), timedelta(seconds=194), timedelta(0)):
            with self.subTest(delay=delay):
                tab = self.tab()
                _ = self.wait_in_queue(tab)
                _ = self.deliver(tab)
                start = tab.transcript.stat().st_size
                _ = tab.show(shown(BUILD).mark)
                typed = self.wait_in_queue(tab, with_words=delay is None)
                if delay is None or delay > timedelta(minutes=2):
                    _ = tab.show("—")
                    _ = tab.show("The docs change is merged.")
                if delay is not None:
                    tab.clock = typed + delay - timedelta(minutes=1)
                _ = self.deliver(tab, None if delay is None else typed)
                end = tab.transcript.stat().st_size
                _ = tab.show("Done.")
                _ = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])
                record = removal_yes.read_record(BUILD)
                self.assertEqual((record.time, record.place), (typed, transcripts.ByteRange(start, end)))
                with mock.patch.object(transcripts, "open_transcript", side_effect=AssertionError("a whole read")):
                    self.assertEqual(self.fault(), "")

    def test_a_queued_yes_needs_its_own_queue_row(self) -> None:
        used: dict[str, Callable[[ProducerTab], object]] = {
            "no row": lambda tab: tab.show("—"),
            "a row with no words": lambda tab: self.wait_in_queue(tab, with_words=False),
            "a row that another delivery used": lambda tab: (self.wait_in_queue(tab), self.deliver(tab)),
            "a delivery with sentAtMs": lambda tab: self.deliver(tab, self.wait_in_queue(tab)),
            "a prompt that left the queue": lambda tab: (self.wait_in_queue(tab), tab.add({
                "type": "queue-operation", "operation": "remove", "content": "yes"})),
        }
        for name, add in used.items():
            with self.subTest(name):
                tab = self.tab()
                _ = add(tab)
                _ = tab.show(shown(BUILD).mark)
                self.check_refused(tab, "yes", self.deliver(tab), reason="nate must type the yes again")

        for sent in ("late", "123", -1, 1.5, True, 10**100):
            with self.subTest(sent=sent):
                tab = self.tab()
                _ = tab.show(shown(BUILD).mark)
                typed = self.wait_in_queue(tab)
                value = typed + timedelta(minutes=1, milliseconds=1) if sent == "late" else sent
                self.check_refused(tab, "yes", self.deliver(tab, value), reason="nate must type the yes again")

        for first in ("continue", "yes"):
            for invalid in (True, False):
                with self.subTest(first=first, invalid=invalid):
                    tab = self.tab()
                    before = self.wait_in_queue(tab, with_words=False)
                    _ = tab.show(shown(BUILD).mark)
                    after = self.wait_in_queue(tab, with_words=False)
                    times: dict[str, datetime | int] = {"yes": -1 if invalid else before, "continue": after}
                    second = "yes" if first == "continue" else "continue"
                    _ = self.deliver(tab, times[first], words=first)
                    tab.clock -= timedelta(minutes=1)
                    delivered = self.deliver(tab, times[second], words=second)
                    self.check_refused(tab, "yes", delivered, reason="nate must type the yes again")

    def test_a_queued_yes_typed_before_a_stop_does_not_count(self) -> None:
        tab = self.tab()
        _ = tab.show(shown(BUILD).mark)
        _ = self.wait_in_queue(tab)
        _ = removal_approval.write_stop(BUILD)
        tab.catch_up()
        _ = self.deliver(tab)
        with self.assertRaisesRegex(YesRefused, "stopped build-output after this yes"):
            _ = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])

    def test_only_a_transcript_of_a_producer_counts(self) -> None:
        reason = "is not in the tab of a producer"
        for name, tab in (("unit worktree", self.tab(UNIT, "unit-checkout")),
                          ("unit session in the producer folder", self.tab(UNIT)),
                          ("showrunner session in the producer folder", self.tab(SHOWRUNNER)),
                          ("unknown worktree", self.tab("44444444-4444-4444-8444-444444444444", "elsewhere"))):
            with self.subTest(name):
                _ = tab.show(shown(BUILD).mark)
                self.check_refused(tab, "yes", tab.typed("yes"), reason=reason)
                tab.transcript.unlink()
        producer = self.tab()
        agent = ProducerTab(producer.transcript.with_suffix("") / "subagents/agent-1.jsonl", producer.ledger)
        _ = agent.show(shown(BUILD).mark)
        with self.assertRaisesRegex(YesRefused, "No session record"):
            _ = removal_yes.approve(agent.session, "yes", [shown(BUILD)])


class RecordTests(YesCase):
    path: Path = Path()
    session: ProducerTab = ProducerTab(Path(), Path())

    @override
    def setUp(self) -> None:
        super().setUp()
        self.session = self.tab()
        _ = self.session.typed("clean the disk")
        _ = self.session.show(shown(BUILD).mark)
        _ = self.session.typed("yes")
        [self.path] = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])
        self.assertEqual(self.fault(), "")

    def test_a_changed_record_approves_nothing(self) -> None:
        text = self.path.read_text()
        saved = cast(dict[str, object], json.loads(text))
        other = shown(BUILD, "one", "changed")
        cases: dict[str, dict[str, object]] = {
            "kind": {"kind": "scratch"}, "rows": {"rows": list(other.rows)}, "digest": {"first_run_sha256": other.digest},
            "rows and digest": {"rows": list(other.rows), "first_run_sha256": other.digest},
            "time": {"time": datetime.now(UTC).isoformat()}, "time with no zone": {"time": "2026-12-24T10:00:00"},
            "session": {"session": UNIT}, "words": {"words": "ok"}, "no words": {"words": None},
            "range": {"transcript_bytes": [9, 3]}, "row type": {"rows": [1]}}
        for name, fields in cases.items():
            with self.subTest(name):
                _ = self.path.write_text(json.dumps(saved | fields))
                self.assertIn(f"the yes record {self.path} does not count: ", self.fault())
        for damaged in ("", "[]", "{", "[" * 100_000, "\x00"):
            with self.subTest(damaged=damaged[:3]):
                _ = self.path.write_text(damaged)
                self.assertIn("does not count: ", self.fault())
        _ = self.path.write_text(text)
        self.assertEqual(self.fault(), "")
        scratch = self.path.with_name("scratch.json")
        _ = scratch.write_text(text)
        self.assertIn("it is for the kind 'build-output'", self.fault(SCRATCH))

    def test_a_missing_source_approves_nothing(self) -> None:
        for path in (self.session.transcript, self.home / "staff.json", self.home / "ledger"):
            with self.subTest(path=path.name):
                away = path.rename(path.with_name("away"))
                self.assertIn("does not count: ", self.fault())
                _ = away.rename(path)
                self.assertEqual(self.fault(), "")
        with mock.patch.object(removal_yes, "producer_transcript", side_effect=RecursionError):
            self.assertIn("does not count: RecursionError", self.fault())

    def test_a_later_check_reads_only_the_recorded_bytes(self) -> None:
        for _ in range(3):
            _ = self.session.show("more work")
        record = removal_yes.read_record(BUILD)
        lines = self.session.transcript.read_bytes().splitlines(keepends=True)
        self.assertEqual(record.place, transcripts.ByteRange(len(lines[0]), sum(map(len, lines[:3]))))
        with mock.patch.object(transcripts, "open_transcript", side_effect=AssertionError("a whole read")):
            self.assertEqual(self.fault(), "")

    def test_a_moved_or_compressed_transcript_still_proves_the_yes(self) -> None:
        self.session.rows.insert(0, {"type": "system", "text": "a new first row"})
        self.session.save()
        self.assertEqual(self.fault(), "")
        _ = subprocess.run(["zstd", "-q", "--rm", str(self.session.transcript)], check=True, timeout=30)
        self.assertEqual(self.fault(), "")
        archive = transcripts.transcript_source(self.session.transcript)
        lines = list(transcripts.transcript_lines(archive))
        start = len(lines[0])
        self.assertEqual(list(transcripts.transcript_lines(archive, offset=start, end=start + len(lines[1]))), lines[1:2])

    def test_one_process_checks_a_record_one_time_and_reads_each_stop(self) -> None:
        self.forget()
        with mock.patch.object(removal_yes, "find_yes", wraps=removal_yes.find_yes) as find:
            self.assertEqual([removal_approval.approval_fault(BUILD) for _ in range(3)], ["", "", ""])
            self.assertEqual(find.call_count, 1)
            _ = removal_approval.write_stop(BUILD)
            self.assertIn("is stopped since", removal_approval.approval_fault(BUILD))
            self.assertEqual(find.call_count, 1)

    def test_a_queued_yes_counts_in_either_row_order(self) -> None:
        command = "55555555-5555-4555-8555-555555555555"
        for order in ("attachment first", "queue row first"):
            with self.subTest(order):
                tab = self.tab()
                _ = tab.show(shown(BUILD).mark)
                removal: dict[str, object] = {"type": "queue-operation", "operation": "remove",
                                              "reason": "absorbed_mid_turn", "commandUuid": command}
                if order == "queue row first":
                    _ = tab.add(removal)
                moment = tab.clock + timedelta(seconds=30)
                _ = tab.add({"type": "attachment", "attachment": {
                    "type": "queued_command", "prompt": "yes", "source_uuid": command, "commandMode": "prompt",
                    "origin": {"kind": "human"}, "humanTurn": True, "timestamp": moment.isoformat()}})
                if order == "attachment first":
                    _ = tab.add(removal)
                prompt_ledger.append(PRODUCER, "yes", moment, tab.ledger, "queued")
                _ = tab.show("Done.")
                _ = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])
                lines = tab.transcript.read_bytes().splitlines(keepends=True)
                self.assertEqual(removal_yes.read_record(BUILD).place,
                                 transcripts.ByteRange(0, sum(map(len, lines[:3]))))
                with mock.patch.object(transcripts, "open_transcript", side_effect=AssertionError("a whole read")):
                    self.assertEqual(self.fault(), "")


class StopTests(YesCase):
    def approve(self) -> None:
        tab = self.tab()
        tab.catch_up()
        _ = tab.show(shown(BUILD).mark)
        _ = tab.typed("yes")
        _ = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])

    def test_a_stop_switches_off_older_approvals_and_a_newer_yes_starts_the_kind(self) -> None:
        tab = self.tab()
        _ = tab.show(shown(BUILD).mark)
        _ = tab.typed("yes")
        [path] = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(sweep.main(["stop", "build-output", "scratch"]), 0)
        self.assertIn("is stopped since", self.fault())
        self.assertIn("is stopped since", self.fault(SCRATCH))
        path.unlink()
        with self.assertRaisesRegex(YesRefused, "stopped build-output after this yes"):
            _ = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])
        self.approve()
        self.assertEqual(self.fault(), "")

    def test_a_stop_also_switches_off_an_older_root_record(self) -> None:
        now = datetime.now(UTC)
        self.write_root_record(BUILD)
        self.assertEqual(self.fault(), "")
        _ = removal_approval.write_stop(BUILD)
        for approved_at, valid in (("", False), ("yesterday", False), ("2099-01-01T00:00:00", False),
                                   ((now - timedelta(hours=1)).isoformat(), False),
                                   ((now + timedelta(hours=1)).isoformat(), True)):
            with self.subTest(approved_at=approved_at):
                self.write_root_record(BUILD, approved_at)
                self.assertEqual(self.fault() == "", valid)
        self.write_root_record(BUILD)
        self.approve()
        self.assertEqual(self.fault(), "")

    def test_an_unreadable_stop_file_keeps_the_kind_off(self) -> None:
        self.approve()
        self.write_root_record(BUILD)
        stop = removal_approval.stop_path(BUILD)
        for text in ("", "soon", "2026-12-24T10:00:00", "\xff"):
            with self.subTest(text=text):
                _ = stop.write_text(text)
                self.assertIn("cannot read the stop file", self.fault())
        stop.unlink()
        stop.mkdir()
        self.assertIn("cannot read the stop file", self.fault())

    def test_a_root_record_alone_loads_no_evidence_code(self) -> None:
        self.write_root_record(BUILD)
        with mock.patch.object(removal_approval, "import_module", side_effect=AssertionError("evidence code")):
            self.assertEqual(self.fault(), "")
            missing = f"scratch ({SCRATCH.words}) waits for nate's approval: {self.place.folder / 'scratch.json'} is missing or not valid"
            self.assertEqual(self.fault(SCRATCH), missing)

    def test_a_stop_during_a_sweep_keeps_the_next_rows(self) -> None:
        """Each loop reads the stop before its next row. The first removal of each kind writes the stop."""
        kinds = (RemovalKind.FINISHED_WORKTREE, RemovalKind.SESSION, RemovalKind.IDLE_COPY, RemovalKind.RETIRED_UNIT_BUILD)
        for kind in kinds:
            self.write_root_record(kind)
        removed: list[object] = []

        def remove(kind: RemovalKind, result: object) -> Callable[..., object]:
            def one(row: object, *_arguments: object, **_options: object) -> object:
                removed.append(row)
                _ = removal_approval.write_stop(kind)
                return result
            return one

        paths = (Path("/build/a"), Path("/build/b"))
        worktrees = [sweep.FinishedWorktree(path, path, path) for path in paths]
        sessions = session_sweep.SessionRows(folders=list(paths))
        copies = finished_output.FinishedBuildFolders(numbered_copies=tuple(map(finished_output.FinishedNumberedCopy, paths)))
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        with (mock.patch.object(sweep, "unfinished_worktree_ends", return_value=[]),
              mock.patch.object(sweep, "finished_worktree_rows", return_value=worktrees),
              mock.patch.object(sweep, "remove_finished_worktree", side_effect=remove(kinds[0], 0)),
              mock.patch.object(plan, "publish"),
              mock.patch.object(session_sweep, "remove_ended_folder", side_effect=remove(kinds[1], "kept")),
              mock.patch.object(type(session_sweep.SESSION_RULE), "proved", return_value=True),
              mock.patch.object(finished_output, "remove_finished_numbered_copy", side_effect=remove(kinds[2], 0)),
              redirect_stdout(io.StringIO()) as printed):
            self.assertEqual(sweep.end_finished_worktrees(plan, finished_output.ALL_SWEEP_FOLDERS, sweep.StepTimes(),
                                                          removing=True), 0)
            self.assertEqual(sweep.remove_finished_kinds(copies, sessions, 0, sweep.SweepNotices(),
                                                         sweep.StepTimes(), remove_copies=True), 0)
        self.assertEqual(removed, [worktrees[0], paths[0], copies.numbered_copies[0]])
        self.assertEqual(printed.getvalue().count("is stopped since"), 3)
        removed.clear()
        retired = sweep.RetiredBuildSweep(self.home, frozenset({"unit"}), sweep.SweepNotices())
        retired.rows.update(dict.fromkeys(paths, sweep.RetiredBuildStep.OUTPUT))
        with (mock.patch.object(retired, "remove_one", side_effect=remove(kinds[3], 0)),
              mock.patch.object(retired, "guard"), redirect_stdout(io.StringIO()) as printed):
            self.assertEqual(retired.remove(finished_output.ALL_SWEEP_FOLDERS), 0)
        self.assertEqual(removed, [paths[0]])
        self.assertIn("is stopped since", printed.getvalue())

    def test_a_stop_of_one_kind_of_finished_worktree_keeps_the_rows_of_the_other_kind_going(self) -> None:
        plain, equal = RemovalKind.FINISHED_WORKTREE, RemovalKind.FINISHED_WORKTREE_EQUAL
        rows = [sweep.FinishedWorktree(path, path, path, kind)
                for kind in (plain, equal) for path in (Path(f"/build/{kind.value}/{name}") for name in "ab")]
        plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
        for stopped, left in ((plain, rows[1]), (equal, rows[3])):
            with self.subTest(stopped=stopped.value):
                for kind in (plain, equal):
                    self.write_root_record(kind)
                    removal_approval.stop_path(kind).unlink(missing_ok=True)
                removed: list[sweep.FinishedWorktree] = []

                def remove(row: sweep.FinishedWorktree, _hung: set[Path], stop: RemovalKind = stopped) -> int:
                    removed.append(row)
                    if row.kind is stop:
                        _ = removal_approval.write_stop(stop)
                    return 0

                with (mock.patch.object(sweep, "unfinished_worktree_ends", return_value=[]),
                      mock.patch.object(sweep, "finished_worktree_rows", return_value=rows),
                      mock.patch.object(sweep, "remove_finished_worktree", remove), mock.patch.object(plan, "publish"),
                      redirect_stdout(io.StringIO()) as printed):
                    self.assertEqual(sweep.end_finished_worktrees(plan, finished_output.ALL_SWEEP_FOLDERS, sweep.StepTimes(),
                                                                  removing=True), 0)
                self.assertEqual(removed, [row for row in rows if row is not left])
                self.assertEqual(printed.getvalue().count(f"{stopped.value} ({stopped.words}) is stopped since"), 1)


class NoticeTests(YesCase):
    def report(self, *, status: int = 0) -> tuple[list[list[str]], str]:
        """Report as one new sweep process. Give the send commands and the printed text."""
        self.forget()
        sent: list[list[str]] = []

        def run(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            sent.append(argv)
            return subprocess.CompletedProcess(argv, status, "", "refused")

        with (mock.patch.object(subprocess, "run", side_effect=run), mock.patch.object(send_budget, "seconds", return_value=1),
              redirect_stdout(io.StringIO()) as printed, redirect_stderr(printed)):
            removal_yes.report_broken()
        return sent, printed.getvalue()

    def test_a_broken_yes_gives_one_notice_for_each_new_fault(self) -> None:
        self.assertEqual(self.report(), ([], ""))
        settings = conf.read("lint")
        self.assertFalse(hasattr(sweep, "removal_yes"), "the sweep loads the evidence module at its start")
        with (mock.patch.dict(os.environ, {"LINT_SWEEP_STATE_DIR": str(self.home / "sweep")}),
              mock.patch.object(sweep, "build_hold_stops_sweep", return_value=False),
              mock.patch.object(sweep, "assess_unused_folders", return_value=0)):
            # Start without the evidence module that this test imports.
            production = sys.modules["scripts.production"]
            with mock.patch.dict(sys.modules), mock.patch.object(production, "removal_yes", removal_yes):
                del sys.modules[removal_yes.__name__]
                delattr(production, "removal_yes")
                self.assertEqual(sweep.sweep_unused_folders(False, now=time.time(), lint_settings=settings), 0)
                self.assertNotIn(removal_yes.__name__, sys.modules)

            told = removal_approval.told_path(BUILD)
            told.parent.mkdir(parents=True, exist_ok=True)
            _ = told.write_text("old fault")
            self.assertEqual(sweep.sweep_unused_folders(False, now=time.time(), lint_settings=settings), 0)
            self.assertEqual(list(told.parent.glob("*.told")), [])

            # A folder that cannot be read needs the report, so the fault shows.
            with mock.patch.object(removal_approval, "YES_DIRECTORY", told.relative_to(self.home) / "under-a-file"):
                self.assertFalse(removal_approval.needs_yes_report())
                _ = told.write_text("a file in place of the folder")
                self.assertTrue(removal_approval.needs_yes_report())
            told.unlink()

        tab = self.tab()
        _ = tab.show(shown(BUILD).mark)
        _ = tab.typed("yes")
        [path] = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])
        self.assertEqual(self.report(), ([], ""))

        away = tab.transcript.rename(tab.transcript.with_name("away"))
        sent, printed = self.report(status=2)
        self.assertEqual(len(sent), 1)
        self.assertIn("notice failed for build-output", printed)
        [command], printed = self.report()
        self.assertEqual(command[command.index("--to") + 1], f"staff:{PRODUCER}")
        self.assertNotIn("--key", command)
        message = command[command.index("--text") + 1]
        self.assertIn("The cleanup of old build output on the build disk is off.", message)
        self.assertIn(f"No session record for {PRODUCER}", message)
        self.assertIn("lint sweep: build-output (old build output on the build disk) waits", printed)
        sent, printed = self.report()
        self.assertEqual(sent, [])
        self.assertIn("No session record", printed)

        text = path.read_text()
        _ = path.write_text("{")
        holder = duty_alert.Recipient(staff.StaffId(SHOWRUNNER))
        with mock.patch.object(duty_alert, "recipient", return_value=holder):
            [command], _ = self.report()
        self.assertEqual(command[command.index("--to") + 1], f"staff:{SHOWRUNNER}")

        _ = path.write_text(text)
        _ = away.rename(tab.transcript)
        self.assertEqual(self.report(), ([], ""))
        self.assertEqual(list(path.parent.glob("*.told")), [])
        tab.transcript.unlink()
        self.assertEqual(len(self.report()[0]), 1, "the same fault came back")

    def test_a_stopped_kind_gives_no_notice(self) -> None:
        tab = self.tab()
        _ = tab.show(shown(BUILD).mark)
        _ = tab.typed("yes")
        [path] = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])
        _ = removal_approval.write_stop(BUILD)
        tab.transcript.unlink()
        self.assertEqual(self.report(), ([], ""))
        _ = path.write_text("{")
        os.utime(path, (1, 1))
        self.assertEqual(self.report(), ([], ""))

    def test_a_yes_record_damaged_after_an_old_stop_gives_a_notice(self) -> None:
        _ = removal_approval.write_stop(BUILD)
        tab = self.tab()
        tab.catch_up()
        _ = tab.show(shown(BUILD).mark)
        _ = tab.typed("yes")
        [path] = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])
        self.assertEqual(self.report(), ([], ""))
        _ = path.write_text("{")
        holder = duty_alert.Recipient(staff.StaffId(PRODUCER))
        with mock.patch.object(duty_alert, "recipient", return_value=holder):
            sent, printed = self.report()
        self.assertEqual(len(sent), 1)
        self.assertIn(f"the yes record {path} does not count: ", printed)


class CommandTests(YesCase):
    listing: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.listing = self.publish("1a", target_leftovers.Kind.OLD_UNIT.value, finished_output.FINISHED_REASON)
        _ = self.enterContext(mock.patch.object(sweep, "proof_state", return_value=("proof", True)))

    def publish(self, name: str, *reasons: str) -> Path:
        path = self.home / removal_guard.LIST_DIRECTORY / f"sweep-{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [removal_guard.ListedEntry(removal_guard.Tool.BUILD, Path(f"/build/p/u/{index}"), Path("/build/p/u"), 2**30,
                                          removal_guard.UnknownMaker.NO_EVIDENCE, reason, "", 1).line()
                for index, reason in enumerate(reasons)]
        _ = path.write_text("\n".join(rows) + "\n")
        _ = path.with_name(sweep.FULL_SWEEP_REPORT).write_text(f"{path.name}\n")
        return path

    def run_sweep(self, *arguments: str) -> tuple[int, str]:
        self.forget()
        with redirect_stdout(io.StringIO()) as printed, redirect_stderr(printed):
            try:
                status = sweep.main(list(arguments))
            except SystemExit as stop:
                status = cast(int, stop.code)
        return status, printed.getvalue()

    def show(self, *kinds: str) -> tuple[ProducerTab, list[str]]:
        """Show nate the last line of first-run for each kind in one text. Give the KIND=LIST arguments that it printed."""
        tab, lists, marked = self.tab(), list[str](), list[str]()
        for kind in kinds:
            status, printed = self.run_sweep("first-run", kind)
            self.assertEqual(status, 0, printed)
            lines = printed.splitlines()
            [command] = [line for line in lines if line.startswith("after nate's yes: ")]
            lists.append(shlex.split(command.partition("yes: ")[2])[-1])
            self.assertEqual(lines[-2], "A yes also covers later rows of this kind.")
            marked.append(lines[-1])
        _ = tab.show("\n".join(marked))
        return tab, lists

    def test_the_printed_command_records_the_yes_for_the_list_that_nate_saw(self) -> None:
        tab, lists = self.show("old-unit", "build-output")
        text = json.dumps(tab.rows)
        self.assertRegex(text, r"old build parts: 1 rows, 1\.00 GiB \(old-unit [0-9a-f]{12}\)")
        self.assertEqual(lists, [f"old-unit={self.listing}", f"build-output={self.listing}"])
        # A newer list does not replace the list that nate saw.
        _ = self.publish("2a", target_leftovers.Kind.OLD_UNIT.value, target_leftovers.Kind.OLD_UNIT.value)
        _ = tab.typed("Yes, delete all")
        status, printed = self.run_sweep("approve", "--words", "Yes, delete all", *lists)
        self.assertEqual(status, 0, printed)
        self.listing.unlink()
        self.assertEqual((self.fault(BUILD), self.fault(RemovalKind.OLD_UNIT)), ("", ""))

    def test_a_yes_starts_idle_worktree_output_and_cargo_berth_output(self) -> None:
        for kind in (RemovalKind.IDLE_WORKTREE_OUTPUT, RemovalKind.CARGO_BERTH_OUTPUT,
                     RemovalKind.UNUSED_PICTURE, RemovalKind.LEFT_LIST_BASE, RemovalKind.AWS_TEST_PACKAGE):
            with self.subTest(kind=kind):
                reasons = sorted(sweep.proof_rules()[kind].reasons)
                listing = self.publish("3a", *reasons)
                printed = self.run_sweep("first-run", kind.value)[1]
                for index, reason in enumerate(reasons):
                    self.assertRegex(printed, rf"/build/p/u/{index}\b.*{re.escape(reason)}")
                self.assertRegex(printed.splitlines()[-1],
                                 rf"^{re.escape(kind.words)}: {len(reasons)} rows, .* \({kind.value} [0-9a-f]{{12}}\)$")
                tab, lists = self.show(kind.value)
                self.assertEqual(lists, [f"{kind.value}={listing}"])
                self.assertNotEqual(self.fault(kind), "")
                _ = tab.typed("yes")
                status, printed = self.run_sweep("approve", "--words", "yes", *lists)
                self.assertEqual(status, 0, printed)
                self.assertTrue(removal_approval.yes_path(kind).is_file())
                self.assertEqual(self.fault(kind), "")

    def test_a_yes_for_finished_worktrees_counts_and_reads_no_worktree(self) -> None:
        for kind, rule in sweep.FINISHED_WORKTREE_RULES.items():
            with self.subTest(kind=kind.value):
                listing = self.publish("4a", *rule.reasons)
                tab, lists = self.show(kind.value)
                mark = removal_approval.list_mark(kind, removal_approval.list_digest(listing.read_text().splitlines()))
                self.assertIn(f"{kind.words}: 1 rows, 0 go now and 1 stay, no build folders to remove {mark}", json.dumps(tab.rows))
                self.assertNotEqual(self.fault(kind), "")
                _ = tab.typed("yes")
                with mock.patch.object(sweep, "judge_finished_worktree",
                                       side_effect=AssertionError("approve reads no worktree")):
                    status, printed = self.run_sweep("approve", "--words", "yes", *lists)
                self.assertEqual(status, 0, printed)
                self.assertEqual(self.fault(kind), "")
                self.assertEqual(self.run_sweep("stop", kind.value)[0], 0)
                self.assertIn("is stopped since", self.fault(kind))

    def test_one_fault_records_no_kind(self) -> None:
        tab, lists = self.show("build-output", "old-unit")
        _ = tab.typed("yes")
        folder = self.home / removal_approval.YES_DIRECTORY
        outside = self.home / self.listing.name
        _ = outside.write_bytes(self.listing.read_bytes())
        cases = (
            (lists[0], f"old-unit={outside}"), (lists[0], f"session={self.listing}"), (lists[0], "mac=/x"),
            (lists[0], "outside=/x"), (lists[0], f"old-unit={self.listing.with_name('sweep-9f.jsonl')}"),
        )
        for case in cases:
            with self.subTest(case=case):
                status, printed = self.run_sweep("approve", "--words", "yes", *case)
                self.assertEqual(status, 1, printed)
                self.assertIn("approve: no kind is approved", printed)
                self.assertFalse(folder.exists())
        for case in ((), ("build-output",), ("unknown=/x",), (lists[0], lists[0])):
            with self.subTest(case=case):
                self.assertEqual(self.run_sweep("approve", "--words", "yes", *case)[0], 2)
        with mock.patch.object(sweep, "proof_state", side_effect=[("proof", True), ("proof", False)]):
            status, printed = self.run_sweep("approve", "--words", "yes", *lists)
        self.assertEqual(status, 1)
        self.assertIn("old-unit has no valid proof record", printed)
        with mock.patch.object(os, "geteuid", return_value=0):
            self.assertEqual(self.run_sweep("approve", "--words", "yes", *lists)[0], 1)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": UNIT}):
            self.assertEqual(self.run_sweep("approve", "--words", "yes", *lists)[0], 1)
            self.assertFalse(folder.exists())
            self.assertEqual(self.run_sweep("approve", "--words", "yes", "--session", PRODUCER, *lists)[0], 0)

    def test_the_mac_keeps_only_the_sudo_command(self) -> None:
        needs = "sudo ~/.claude/scripts/lib/py ~/.claude/scripts/lint/sweep.py approve mac"
        with mock.patch.object(sys, "platform", "darwin"):
            status, printed = self.run_sweep("first-run", "mac")
            stopped = self.run_sweep("stop", "mac")[1]
        self.assertEqual(status, 0, printed)
        self.assertTrue(printed.endswith(f"{needs}\n"), printed)
        self.assertNotIn("--words", printed)
        self.assertIn(needs, self.run_sweep("approve", "--words", "yes", f"mac={self.listing}")[1])
        starts = "only a newer `sudo sweep.py approve mac` of nate starts it again"
        self.assertIn(starts, stopped)
        self.assertIn(starts, self.fault(RemovalKind.MAC))

    def test_stop_needs_known_kinds(self) -> None:
        self.assertEqual(self.run_sweep("stop")[0], 2)
        self.assertEqual(self.run_sweep("stop", "build-output", "unknown")[0], 2)
        self.assertFalse((self.home / removal_approval.YES_DIRECTORY).exists())

    def check_stop_refuses(self, own: str, other: str, machine: str) -> None:
        """One kind of the other machine writes no stop file. The outside kind runs on each machine."""
        status, printed = self.run_sweep("stop", own, "outside", other)
        self.assertEqual((status, printed), (1, f"stop: run {other} on {machine}\nstop: no kind is stopped\n"))
        self.assertFalse((self.home / removal_approval.YES_DIRECTORY).exists())
        self.assertEqual(self.run_sweep("stop", own, "outside")[0], 0)
        self.assertTrue(removal_approval.stop_path(RemovalKind.OUTSIDE).exists())

    def test_stop_on_natedev_refuses_the_mac_kind(self) -> None:
        self.check_stop_refuses("build-output", "mac", "the Mac")

    def test_stop_on_the_mac_refuses_a_natedev_kind(self) -> None:
        with mock.patch.object(sys, "platform", "darwin"):
            self.check_stop_refuses("mac", "build-output", "natedev")


def measure(megabytes: int) -> None:
    """Print the read time of the recorded bytes and of the whole of one large made transcript."""
    case = YesCase()
    case.setUp()
    try:
        tab = case.tab()
        filler = {"type": "assistant", "timestamp": tab.clock.isoformat(),
                  "message": {"role": "assistant", "content": [{"type": "text", "text": "work " * 800}]}}
        _ = tab.show(shown(BUILD).mark)
        _ = tab.typed("yes")
        proof = tab.transcript.read_bytes()
        half = (json.dumps(filler) + "\n").encode() * (megabytes * 2**20 // 2 // (len(json.dumps(filler)) + 1))
        with tab.transcript.open("wb") as output:
            output.writelines((half, proof, half))
        started = time.perf_counter()
        _ = removal_yes.approve(PRODUCER, "yes", [shown(BUILD)])
        approved = time.perf_counter()
        record = removal_yes.read_record(BUILD)
        for name, checked in (("recorded bytes", record), ("whole file", replace(record, place=transcripts.ByteRange(0, 1)))):
            begin = time.perf_counter()
            fault = removal_yes.evidence_fault(checked)
            print(f"{name}: {time.perf_counter() - begin:.3f} s {fault}")
        print(f"approve: {approved - started:.3f} s; transcript: {tab.transcript.stat().st_size / 2**20:.0f} MiB")
    finally:
        case.doCleanups()


if __name__ == "__main__":
    if sys.argv[1:2] == ["measure"]:
        measure(int(sys.argv[2]))
    else:
        _ = unittest.main()
