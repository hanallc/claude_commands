"""Check the Studio decisions in the existing List table."""
from __future__ import annotations

import io
import json
import os
import runpy
from contextlib import redirect_stderr, redirect_stdout
import re
import shutil
import unittest
from dataclasses import replace
from datetime import timedelta
from typing import cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode

from scripts.lib import conf
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import list_destination, list_exchange, list_records, list_settings, staff, the_list
from scripts.review_links import change_page, go_ledger, list_page, needs_me_items, page_frame, staff_names
from scripts.review_links.browser_test_support import firefox_probe_results
from scripts.review_links.test_page_question import question_outcome
from scripts.review_links.list_page_test_support import DWIGHT, ListPageFixture, MORTY, NOW, OTHER, OWNER


class NeedsMeItemsTests(ListPageFixture):
    def request(self, number: int) -> list_records.Ask:
        return the_list.add_ask(MORTY.id, f"L{number}", kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                                what="Publish the report.", why="The team needs the totals.",
                                config=False, requester=MORTY.id, source=MORTY.name)

    def mark(self, number: int) -> None:
        _ = the_list.update(MORTY.id, f"L{number}", {"marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                            "needs_me_sentence": "Check the totals."}, source=OTHER.name)

    def test_published_item_keeps_both_decisions_and_the_original_wait(self) -> None:
        with patch.object(the_list, "now", return_value=NOW-timedelta(days=20)):
            _ = self.add("Report <totals>", number=5, owner=OTHER.id)
        with patch.object(the_list, "now", return_value=NOW-timedelta(days=17)):
            self.mark(5)
        with patch.object(the_list, "now", return_value=NOW-timedelta(hours=3)):
            _ = self.request(5)
        _ = self.add("Ordinary task")
        page = list_page.render(self.root / "reviews", rows_from=list_page.StudioRows.PUBLISHED).decode()
        approval, sentence = (match.group() for match in re.finditer(r'<article class="stop-row wait-item".*?</article>', page, re.S))
        for row, who, age, outcome in ((approval, OWNER.name, "3 h", "continues the work"),
                                       (sentence, OTHER.name, "17 days", "reads your answer")):
            words = " ".join(re.sub(r"<[^>]+>", " ", row).split())
            self.assertIn("Report &lt;totals&gt; Your answer", words)
            self.assertIn(f"Item #5 Asked by {who} Waits {age} Then {who} {outcome}", words)
        self.assertIn("Publish the report. The team needs the totals.", approval)
        self.assertIn("Approved</button>", approval)
        self.assertIn("Check the totals.", sentence)
        self.assertIn("Answer</button>", sentence)
        self.assertIn('class="stop-waits old-request">17 days', sentence)
        self.assertNotIn('class="stop-waits old-request"', approval)
        self.assertEqual(page.count(' data-wait-cell>'), 1)

    def test_published_question_and_unpark_preview(self) -> None:
        item = self.add("Check the window", number=1, owner=OTHER.id)
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f"question/{OWNER.id}/window.md",
            "initial", list_exchange.Direction.QUESTION_TO_NATE, "Which width?", NOW-timedelta(hours=7),
            OWNER.id, list_exchange.Nate.USER, list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (prompt,), prompt.question,
                linked=list_destination.ListDestination(MORTY.id, item.number), owner=OWNER.id, members=staff.snapshot())
        with patch.object(the_list, "now", return_value=NOW-timedelta(days=2)):
            marked = self.add("Check the edges", number=2, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        _ = the_list.park(MORTY.id, marked.id, NOW + timedelta(days=2), source="nate")
        _ = self.add("Ordinary task", number=3)
        for sentence, count in (("", 1), (prompt.question, 1), ("Check the button too.", 2)):
            with self.subTest(sentence=sentence):
                if sentence:
                    _ = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                                        "needs_me_sentence": sentence}, source=OTHER.name)
                page = list_page.render(self.root / "reviews", rows_from=list_page.StudioRows.PUBLISHED).decode()
                rows = {match[1]: match[2] for match in re.finditer(r'<tbody data-list-item[^>]*data-number="(\d+)"(.*?)</tbody>', page, re.S)}
                self.assertEqual(rows["1"].count('class="stop-row wait-item"'), count)
                question = rows["1"].split(' data-wait-cell>')[1].split('</article>')[0]
                words = " ".join(re.sub(r"<[^>]+>", " ", question).split())
                self.assertIn("Which width? Answer Ask a question", words)
                self.assertIn(f"Asked by {OWNER.name} Waits 7 h Then {OWNER.name} reads your answer", words)
                self.assertIn('data-needs-me="false" data-unpark-needs-me="true"', rows["2"])
                preview = " ".join(re.sub(r"<[^>]+>", " ", rows["2"]).split())
                self.assertIn("This item has no question text. Open it to read it. Open Ask a question", preview)
                self.assertIn("Waits 2 days", preview)
                self.assertNotIn("data-wait-cell", rows["3"])

    def test_row_shows_a_question_in_its_title_once(self) -> None:
        question = self.studio_team_question()
        _ = self.add("Check the totals.", number=2)
        self.mark(2)
        _ = self.add("Publish the report.", number=3)
        _ = self.request(3)
        _ = self.add("Check the totals.", number=4)
        _ = self.choice(4)
        page = list_page.render(self.root / "reviews", rows_from=list_page.StudioRows.PUBLISHED).decode()
        rows = [match.group() for match in re.finditer(r'<article class="stop-row wait-item".*?</article>', page, re.S)]
        self.assertEqual(len(rows), 4)
        for title, left in ((question.title, "Both layouts fit the list."), ("Publish the report.", "The team needs the totals."),
                            ("Check the totals.", "The report needs a check."), ("Check the totals.", "")):
            with self.subTest(title=title, left=left):
                row = next(row for row in rows if title in row and left in row)
                self.assertEqual(row.count(title), 1)
                rows.remove(row)

    def choice(self, number: int, question: str = "Check the totals.", *, requester: staff.StaffRow = OWNER) -> list_records.Ask:
        return the_list.add_ask(MORTY.id, f"L{number}", kind=list_records.AskKind.CHOICE, target=OWNER.id,
            what=question, why="The report needs a check.", config=False, requester=requester.id,
            source=requester.name, details=list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the report.")).ask

    def test_parked_asks_keep_the_mark_without_a_next_step(self) -> None:
        mark = list_records.ItemMark.NEEDS_ME
        for number, action in enumerate(("go", "answer", "no", "withdraw"), 1):
            with self.subTest(action=action):
                item = self.add("Review totals", number=number)
                if action in ("answer", "withdraw"):
                    self.mark(number)
                    ask = self.choice(number)
                else:
                    _ = the_list.update(MORTY.id, item.id, {"marks": frozenset({mark})}, source=MORTY.name)
                    ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                        what="Publish.", why="The report is ready.", config=False, requester=MORTY.id, source=MORTY.name)
                _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source="nate")
                if action == "withdraw":
                    the_list.withdraw_ask(MORTY.id, item.id, ask.ask_id, "No longer needed.", caller=MORTY)
                elif action == "no":
                    _ = the_list.close_go_no(MORTY.id, item.id, ask.ask_id, source="nate")
                else:
                    _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, "a" * 32, source="nate",
                                         answer="Keep" if action == "answer" else "")
                saved = list_records.load(MORTY.id, item.id)
                self.assertIn(mark, saved.marks)
                # Only No can save a notice, and only the notice that tells the team to drop the request.
                drop = {f"{ask.ask_id}-no"} if action == "no" else set[str]()
                self.assertFalse(set(the_list.feedback_requests(saved)) - drop)
                if action in ("answer", "withdraw"):
                    shown = the_list.settled_item(replace(saved, needs_me_sentence=ask.what))
                    self.assertEqual(shown.needs_me_sentence, "")
                    self.assertIn(mark, shown.marks)
                    later = the_list.update(MORTY.id, item.id, {"needs_me_sentence": ask.what}, source=MORTY.name)
                    self.assertEqual(the_list.separate_needs_me_sentence(later, staff.snapshot()), ask.what)

    def test_choice_keeps_only_unanswered_sentences(self) -> None:
        names = staff_names.StaffNames(staff.snapshot())
        cases: tuple[tuple[int, str, bool, bool, list[str]], ...] = (
            (1, "Which date?", False, False, ["Which date?"]),
            (2, "Check the totals.", True, False, []),
            (3, "Check the totals.", False, True, []),
            (4, "Check the totals.", False, False, []),
            (5, "Check   the totals.", False, False, []),
            (6, "Check the totals.", False, False, ["Check the totals."]),
            (7, "Which date?", False, True, ["Which date?"]),
        )
        for number, sentence, another, withdrawn, expected in cases:
            with self.subTest(number=number):
                item = self.add("Review totals", number=number)
                self.mark(number)
                if number == 1:
                    with self.assertRaisesRegex(list_records.ListError, "Check the totals.*--what.*update"):
                        _ = self.choice(number, "Which date?", requester=MORTY)
                    with self.assertRaisesRegex(list_records.ListError, f"--what.*ask the item producer {MORTY.name}"):
                        _ = self.choice(number, "Which date?")
                if number == 5:
                    _ = the_list.update(MORTY.id, item.id, {"needs_me_sentence": sentence}, source=OWNER.name)
                ask = self.choice(number)
                if number in (1, 7):
                    _ = the_list.update(MORTY.id, item.id, {"needs_me_sentence": sentence}, source=OWNER.name)
                if another:
                    _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=OWNER.id,
                        what="Which date?", why="The report needs a date.", config=False, requester=OWNER.id,
                        source=OWNER.name, details=list_records.ChoiceDetails(("Today", "Tomorrow"), "We set the date."))
                if withdrawn:
                    the_list.withdraw_ask(MORTY.id, item.id, ask.ask_id, "The report changed.", caller=OWNER)
                else:
                    _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, "a"*32, source="nate", answer="Keep")
                if number == 6:
                    self.mark(number)
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(list_records.ItemMark.NEEDS_ME in saved.marks, bool(expected) or another)
                waits = needs_me_items.decisions(MORTY.id, saved, names)
                self.assertEqual([w.sentence for w in waits if isinstance(w, needs_me_items.YourAnswer)], expected)
                if not withdrawn:
                    self.assertNotIn("Keep / Undo", the_list.table(MORTY.id))

                if another:
                    the_list.withdraw_ask(MORTY.id, item.id, "A2", "Already settled.", caller=OWNER)
                    self.assertNotIn(list_records.ItemMark.NEEDS_ME, list_records.load(MORTY.id, item.id).marks)

        old = self.add("Check the report", number=8)
        self.mark(8)
        _ = self.choice(8)
        item = self.add("Check totals and publish", number=9)
        self.mark(9)
        choice = self.choice(9)
        approval = self.request(9)
        _ = the_list.give_go(MORTY.id, item.id, choice.ask_id, "b"*32, source="nate", answer="Keep")
        saved = list_records.load(MORTY.id, item.id)
        self.assertIn(list_records.ItemMark.NEEDS_ME, saved.marks)
        legacy = replace(saved, needs_me_sentence=choice.what)
        self.assertEqual(the_list.separate_needs_me_sentence(legacy, names.members), "")
        self.assertEqual(list_page.needs_me_html(legacy), "")
        store = list_records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, legacy)
        self.mark(9)
        reopened = list_records.load(MORTY.id, item.id)
        self.assertEqual(the_list.separate_needs_me_sentence(reopened, names.members), choice.what)
        self.mark(9)
        self.assertEqual(list_records.load(MORTY.id, item.id), reopened)
        with store.locked():
            the_list.save_item(store, legacy)
        tags = (list_records.Tag("build"),)
        tagged = the_list.update(MORTY.id, item.id, {"marks": legacy.marks, "needs_me_sentence": choice.what,
                                                    "tags": tags}, source=OTHER.name)
        self.assertEqual(the_list.separate_needs_me_sentence(tagged, names.members), choice.what)
        self.assertEqual(tagged.log[-1].what, list_records.TagsChanged(tags))
        with store.locked():
            the_list.save_item(store, saved)
        the_list.withdraw_ask(MORTY.id, item.id, approval.ask_id, "Already published.", caller=MORTY)
        self.assertNotIn(list_records.ItemMark.NEEDS_ME, list_records.load(MORTY.id, item.id).marks)

        item = old
        _ = self.add("Select a date", number=10)
        self.mark(10)
        self.write_members(OWNER, OTHER)
        with self.assertRaisesRegex(list_records.ListError, r"ask the item producer to change the sentence\.$"):
            _ = self.choice(10, "Which date?")
        self.write_members(MORTY, OTHER)
        names = staff_names.StaffNames(staff.snapshot())
        waits = needs_me_items.decisions(MORTY.id, list_records.load(MORTY.id, item.id), names)
        self.assertEqual([w.sentence for w in waits if isinstance(w, needs_me_items.YourAnswer)], ["Check the totals."])
        with self.assertRaisesRegex(list_records.ListError, "Check the totals.*--what"):
            _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=OTHER.id,
                what="Which date?", why="Set a date.", config=False, requester=MORTY.id, source=MORTY.name,
                details=list_records.ChoiceDetails(("Today", "Tomorrow"), "We set the date."))

    def write_members(self, *members: staff.StaffRow) -> None:
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [row.to_json() for row in members]}))

    def test_choice_delivery_replay_and_recovery(self) -> None:
        root = self.root / "reviews"
        item = self.add("Review totals", number=5)

        def press(ask: list_records.Ask, answer: str) -> str:
            token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
            fields = dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token, page="/console/list.html")
            if answer:
                fields["answer"] = answer
            return list_page.save_go(root, root, urlencode(fields), "192.0.2.2")[0]

        old = self.choice(5)
        the_list.withdraw_ask(MORTY.id, item.id, old.ask_id, "The report changed.", caller=OWNER)
        choice = self.choice(5, "Check `Totals`.")
        approval = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
            what="Publish `Report`.", why="The team needs the report.", config=False, requester=MORTY.id, source=MORTY.name)
        with self.subTest("public name in the question"):
            self.assertIn("`Totals`", choice.what)
        for ask, value, reason in ((approval, "Keep", "Only a choice"), (choice, "", "Select an answer"),
                                   (choice, "Other", "Select an answer"), (old, "Keep", "This question changed")):
            with self.subTest(value=value, ask=ask.ask_id), self.assertRaisesRegex(ValueError, reason):
                _ = press(ask, value)
        receipt = press(choice, "Keep")
        with self.subTest("duplicate"):
            self.assertEqual(press(choice, "Keep"), receipt)
        with self.assertRaisesRegex(ValueError, "You already answered Keep"):
            _ = press(choice, "Undo")
        self.assertFalse(go_ledger.check(root, receipt, OWNER.id)["ok"])
        grant = press(approval, "")
        page = self.render_card_fixture(root, include_counts=False).decode()
        self.assertRegex(page, r'data-answer-failures="[^"]*' + re.escape(list_page.NO_DELIVERY_UNCONFIRMED))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            _ = list_page.deliver_go(root, grant)
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO('[["Totals"],["Report"]]')), redirect_stdout(output):
            _ = runpy.run_module("scripts.review_links.public_item_approvals", run_name="__main__")
        self.assertEqual(output.getvalue().strip(), '["Report"]')
        delivery_keys: dict[staff.StaffId, str] = {}

        alerts: list[staff.StaffId] = []

        def partial(identity: staff.StaffId, sender: str, message: str, *, key: str, purpose: str = "") -> change_page.DeliveryConfirmed:
            if purpose == "alert":
                alerts.append(identity)
                return change_page.DeliveryConfirmed()
            self.assertEqual(sender, change_page.SENDER)
            delivery_keys[identity] = key
            self.assertIn("nate answered Keep", message)
            if identity == OWNER.id:
                raise OSError("offline")
            return change_page.DeliveryConfirmed()

        with (patch.object(change_page, "send_to_staff", side_effect=partial) as initial,
              patch.object(change_page, "alert_delivery_failures") as alert):
            self.assertIsInstance(list_page.deliver_go(root, receipt), change_page.FailedDelivery)
            self.assertEqual(alert.call_args.kwargs["title"], "List answer needs attention")
            self.assertCountEqual([(call.args[0], call.args[2]) for call in initial.call_args_list],
                [(person, "nate answered Keep on item 5.\nQuestion: Check `Totals`.") for person in (OWNER.id, MORTY.id)])
        with self.subTest("failed answer"):
            failure = list_page.go_words_status(root, receipt)
            assert isinstance(failure, change_page.FailedDelivery)
            self.assertIn("answer", failure.last_error)
        saved = list_records.load(MORTY.id, item.id)
        self.assertIsInstance(saved.log[-1].what, list_records.GoNotDelivered)
        self.assertIn(f"Not sent to {OWNER.name}.", self.render_card_fixture(root, include_counts=False).decode())
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            retry = press(choice, "Keep")
            self.assertEqual(retry, receipt)
            _ = list_page.deliver_go(root, retry)
            sent.assert_called_once()
            list_page.recover_goes(root)
            _ = list_page.deliver_go(root, receipt)
            sent.assert_called_once()
            self.assertEqual(sent.call_args.args[0], OWNER.id)
            self.assertEqual(sent.call_args.kwargs["key"], delivery_keys[OWNER.id])
            self.assertEqual(sent.call_args.args[2], "nate answered Keep on item 5.\nQuestion: Check `Totals`.")

        self.assertNotIn(f"Not sent to {OWNER.name}.", self.render_card_fixture(root, include_counts=False).decode())
        with self.subTest("The only showrunner received the answer but the target missed it"):
            item = self.add("Check another report", owner=OTHER.id, number=6)
            receipt = press(self.choice(6, requester=MORTY), "Keep")
            with patch.object(change_page, "send_to_staff", side_effect=partial):
                result = list_page.deliver_go(root, receipt)
                self.assertEqual(alerts, [OTHER.id])
            for failure in (result, list_page.go_words_status(root, receipt)):
                assert isinstance(failure, change_page.FailedDelivery)
                self.assertIn(OWNER.name, failure.last_error)

    def test_words_with_an_open_choice_reach_the_owner_and_producer(self) -> None:
        words = "Use the original totals."
        cases = ("tell", "read", "top", "park", "unpause", "not works", "same", "withdrawn", "no staff owner")
        for number, action in enumerate(cases, 1):
            with self.subTest(action=action):
                owner = (MORTY.id if action == "same" else list_records.UnassignedOwner.NATE
                         if action == "no staff owner" else OWNER.id)
                marks = frozenset({list_records.ItemMark.PAUSED}) if action == "unpause" else list_records.NO_ITEM_MARKS
                kind = list_records.ItemType.BUG if action == "not works" else list_records.ItemType.TASK
                item = self.add("Check totals", owner=owner, number=number, marks=marks, item_type=kind)
                ask = self.choice(number, requester=MORTY)
                if action == "withdrawn":
                    the_list.withdraw_ask(MORTY.id, item.id, ask.ask_id, "Already settled.", caller=MORTY)
                item = list_records.load(MORTY.id, item.id)
                button = "tell" if action in ("same", "withdrawn", "no staff owner") else action
                messages = self.page_action_messages(item, button, words=words, until="delivered" if action == "park" else "")
                if action == "withdrawn":
                    self.assertEqual(messages, [(MORTY.id, f"Studio: nate's words for item {number}\n{words}")])
                    continue
                expected = [MORTY.id, OWNER.id]
                self.assertCountEqual([pair[0] for pair in messages], expected)
                for recipient, message in messages:
                    if recipient == OWNER.id and owner != OWNER.id:
                        self.assertIn("ask the item producer", message)
                    self.assertIn(words, message, recipient)
                    self.assertIn(ask.what, message)
                    self.assertIn(f'the_list.py withdraw-ask {item.id} --ask {ask.ask_id} --reason "nate answered in words."', message)
                    self.assertIn("Until then, nate sees the question in Needs me.", message)

        item = self.add("Check totals", number=10)
        _ = self.choice(10)
        _ = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source=MORTY.name)
        notice = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback("b"*32, words))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            list_page.deliver(list_page.ListFeedbackDelivery(MORTY.id, item.id, notice.request))
        self.assertCountEqual([call.args[0] for call in sent.call_args_list], [MORTY.id, OWNER.id])
        self.assertTrue(all(words in cast(str, call.args[2]) for call in sent.call_args_list))

        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        for number, typed in enumerate(("", words), 11):
            item = self.add("Start report", number=number, state=list_records.ItemState.QUEUED, item_type=list_records.ItemType.BUG)
            _ = self.choice(number)
            messages = self.page_action_messages(list_records.load(MORTY.id, item.id), "top", words=typed)
            starts = [pair for pair in messages if "nate started" in pair[1]]
            self.assertEqual([pair[0] for pair in starts], [OWNER.id])
            self.assertNotIn("withdraw-ask", starts[0][1])
            self.assertCountEqual([pair[0] for pair in messages if "withdraw-ask" in pair[1]],
                                  [MORTY.id, OWNER.id] if typed else [])

        item = self.add("Try again", number=13, item_type=list_records.ItemType.BUG)
        _ = self.choice(13)
        with self.subTest("The target and the owner differ at the time of the save"):
            other = self.add("Other totals", owner=OTHER.id, number=14)
            ask = self.choice(14, requester=MORTY)
            root = self.root / "reviews"
            delivery = list_page.submit(root, urlencode(self.fields(other, "tell", words=words)))
            the_list.withdraw_ask(MORTY.id, other.id, ask.ask_id, "Already settled.", caller=MORTY)
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
                list_page.deliver(delivery)
            self.assertCountEqual([call.args[0] for call in sent.call_args_list], [MORTY.id, OTHER.id, OWNER.id])
            self.assertTrue(all(words in cast(str, call.args[2]) for call in sent.call_args_list))
        later = self.add("Late choice", number=15)
        delivery = list_page.submit(root, urlencode(self.fields(later, "tell", words=words)))
        _ = self.choice(15)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            list_page.deliver(delivery)
        self.assertEqual([call.args[0] for call in sent.call_args_list], [MORTY.id])
        self.assertNotIn("withdraw-ask", cast(str, sent.call_args.args[2]))

        def refuse_owner(person: staff.StaffId, *_args: object, **_options: object) -> change_page.DeliveryConfirmed:
            if person == OWNER.id:
                raise RuntimeError("The session refused the message.")
            return change_page.DeliveryConfirmed()

        for number, close in ((16, "remove"), (18, "works")):
            with self.subTest(close=close):
                bug = self.add("Close the report", number=number, owner=OTHER.id, item_type=list_records.ItemType.BUG)
                _ = self.choice(number, requester=MORTY)
                _ = self.choice(number, "Check the date?", requester=MORTY)
                messages = self.page_action_messages(list_records.load(MORTY.id, bug.id), close, words=words)
                expected = [OWNER.id, OTHER.id]
                if close == "remove":
                    expected.append(MORTY.id)
                self.assertCountEqual([person for person, _ in messages], expected)
                for _, message in messages:
                    self.assertIn(words, message)
                    self.assertIn(f"nate closed item {number}", message)
                    self.assertNotIn("withdraw-ask", message)
                retry_item = self.add("Check the retry", number=number + 1, owner=OTHER.id,
                                      item_type=list_records.ItemType.BUG)
                _ = self.choice(retry_item.number, requester=MORTY)
                fields = self.fields(list_records.load(MORTY.id, retry_item.id), close, words=words)
                closing = list_page.submit(root, urlencode(fields))
                with (patch.object(change_page, "alert_delivery_failures"),
                      patch.object(change_page, "send_to_staff", side_effect=refuse_owner)):
                    self.assertIsInstance(list_page.deliver_with_outcome(closing), change_page.FailedDelivery)
                self.assertIn(f"Not sent to {OWNER.name}.", list_page.render_closed_rows(root).decode())
                retries = list_page.saved_words_retries(root, root, {key: [value] for key, value in fields.items()})
                self.assertEqual([record["preview"]["words"] for record in retries], [words])
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
                    list_page.recover_pending(root)
                self.assertEqual([call.args[0] for call in sent.call_args_list if words in call.args[2]], [OWNER.id])
                self.assertNotIn(f"Not sent to {OWNER.name}.", list_page.render_closed_rows(root).decode())
        delivery = list_page.submit(root, urlencode(self.fields(later, "tell", words="Check again.")))
        with (patch.object(change_page, "alert_delivery_failures") as alert,
              patch.object(change_page, "send_to_staff", side_effect=refuse_owner) as sent):
            outcome = list_page.deliver_with_outcome(delivery)
            assert isinstance(outcome, change_page.FailedDelivery)
            self.assertEqual(outcome.last_error, OWNER.name)
            self.assertCountEqual([call.args[0] for call in sent.call_args_list], [MORTY.id, OWNER.id])
            self.assertEqual(alert.call_args.kwargs["recipients"], (MORTY.id,))
        # The producer gets the words of nate when the owner left the staff.
        self.write_members(MORTY, OTHER, DWIGHT)
        with patch.object(change_page, "alert_delivery_failures") as alert:
            messages = self.page_action_messages(list_records.load(MORTY.id, item.id), "not works", words=words)
            alert.assert_not_called()
        self.assertEqual([pair[0] for pair in messages], [MORTY.id])

    def test_typed_words_retry_preserves_the_delivery_key(self) -> None:
        for number, withdraw in enumerate((False, True), 1):
            with self.subTest(withdraw=withdraw):
                self.check_typed_words_retry(number, withdraw)

        root = self.root / "reviews"
        for number, (action, missed, held) in enumerate((
                ("tell", (MORTY,), False), ("tell", (MORTY,), True),
                ("park", (OWNER,), False), ("unpause", (MORTY,), False),
                ("read", (MORTY, OWNER), False)), 3):
            with self.subTest(action=action, held=held):
                marks = frozenset({list_records.ItemMark.PAUSED}) if action == "unpause" else list_records.NO_ITEM_MARKS
                item = self.add("Check totals", number=number, marks=marks)
                if action != "tell":
                    _ = self.choice(number)
                    item = list_records.load(MORTY.id, item.id)
                fields = self.fields(item, action, words="Keep totals.", until="delivered" if action == "park" else "")
                submission = list_page.submit(root, urlencode(fields))
                recipients = [person.id for person in missed]

                def send(person: staff.StaffId, sender: str, message: str, *, key: str) -> change_page.DeliveryOutcome:
                    self.assertEqual(sender, change_page.SENDER)
                    self.assertIn("Keep totals.", message)
                    self.assertTrue(key.startswith("review:"))
                    if person not in recipients:
                        return change_page.DeliveryConfirmed()
                    if held:
                        return change_page.DeliveryUnconfirmed(held=True)
                    raise OSError("Offline")

                with (patch.object(change_page, "send_to_staff", side_effect=send) as first,
                      patch.object(change_page, "alert_delivery_failures", return_value=True)):
                    result = list_page.deliver_with_outcome(submission)
                self.assertIsInstance(result, change_page.DeliveryUnconfirmed if held else change_page.FailedDelivery)
                if action == "tell":
                    self.assertEqual([call.args[0] for call in first.call_args_list], [MORTY.id])
                    self.assertNotIn("withdraw-ask", cast(str, first.call_args.args[2]))
                _ = the_list.update(MORTY.id, item.id, {"latest_status": "Checked."}, source=OWNER.name)
                page = self.render_card_fixture(root, include_counts=False).decode()
                retries = list_page.saved_words_retries(root, root, {k: [v] for k, v in fields.items()})
                preview, = [retry["preview"] for retry in retries]
                self.assertEqual(preview["words"], "Keep totals.")
                self.assertCountEqual(preview["recipients"], [person.name for person in missed])
                if held:
                    self.assertNotIn("Not sent to ", page.split("<body", 1)[1].split("<script", 1)[0])
                    self.assertNotIn("failed", preview)
                else:
                    self.assertIn("Not sent to " + ", ".join(person.name for person in missed) + ".", page)
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as retry:
                    list_page.recover_pending(root)
                    list_page.recover_pending(root)
                self.assertCountEqual([call.args[0] for call in retry.call_args_list], recipients)
                self.assertEqual(list_page.saved_words_retries(root, root, {k: [v] for k, v in fields.items()}),
                                 list_page.SavedWordsRetries([], complete=True))
                self.assertNotIn("Not sent to " + missed[0].name + ".", self.render_card_fixture(root, include_counts=False).decode())

    def check_typed_words_retry(self, number: int, withdraw: bool) -> None:
        root = self.root / "reviews"
        item = self.add("Check totals", number=number)
        ask = self.choice(number)
        body = urlencode(self.fields(item, "tell", words="Keep both."))
        accepted: set[tuple[staff.StaffId, str]] = set()
        offline = True
        alerts: list[staff.StaffId] = []

        def send(recipient: staff.StaffId, sender: str, message: str, *, key: str, purpose: str = "") -> change_page.DeliveryConfirmed:
            self.assertEqual(sender, change_page.SENDER)
            if purpose == "alert":
                alerts.append(recipient)
                return change_page.DeliveryConfirmed()
            self.assertIn("Keep both.", message)
            if offline or not withdraw:
                self.assertIn(f"withdraw-ask {item.id} --ask A1", message)
            else:
                self.assertNotIn("withdraw-ask", message)
            if offline and recipient == OWNER.id:
                raise OSError("Offline")
            previous = (recipient, key) in accepted
            accepted.add((recipient, key))
            return change_page.DeliveryConfirmed(previous)

        with patch.object(change_page, "send_to_staff", side_effect=send) as transport:
            self.assertIsInstance(list_page.deliver_with_outcome(list_page.submit(root, body)), change_page.FailedDelivery)
            self.assertEqual(alerts, [MORTY.id])
            saved = list_records.load(MORTY.id, item.id)
            facts, _ = list_page.project_studio_row(MORTY.id, saved, "failed")
            self.assertEqual(facts.get("choice_failures"), (OWNER.id,))
            self.assertIn(f"Not sent to {OWNER.name}.", self.render_card_fixture(root, include_counts=False).decode())
            self.assertEqual([pair[0] for pair in accepted], [MORTY.id])
            if withdraw:
                the_list.withdraw_ask(MORTY.id, item.id, ask.ask_id, "Answered in words.", caller=MORTY)
            offline = False
            confirmation = NOW + timedelta(days=2)
            with patch.object(the_list, "now", return_value=confirmation):
                list_page.recover_pending(root)
            if not withdraw:
                note = the_list.delivered_tell(list_records.load(MORTY.id, item.id))
                assert note is not None
                self.assertEqual(note.since, confirmation)
            calls = [call for call in transport.call_args_list if call.kwargs.get("purpose") != "alert"]
            self.assertEqual([call.args[0] for call in calls], [MORTY.id, OWNER.id, OWNER.id])
            self.assertEqual(calls[1].kwargs["key"], calls[2].kwargs["key"])
            facts, _ = list_page.project_studio_row(MORTY.id, list_records.load(MORTY.id, item.id), "retried")
            self.assertEqual(facts.get("choice_failures"), ())
            attempts = transport.call_count
            list_page.deliver(list_page.submit(root, body))
            self.assertEqual(transport.call_count, attempts)
            self.assertCountEqual([pair[0] for pair in accepted], [MORTY.id, OWNER.id])

    def test_choice_combines_the_producer_notice_with_the_answer(self) -> None:
        root = self.root / "reviews"
        self.write_members(replace(MORTY, duties=()), replace(DWIGHT, duties=(staff.Duty.GO_COPIES,)), OWNER, OTHER)
        for number, owner in enumerate((OTHER.id, list_records.UnassignedOwner.NATE), 1):
            with self.subTest(owner=owner):
                item = self.add("Review totals", number=number, owner=owner)
                self.mark(number)
                ask = self.choice(number, requester=MORTY)
                token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
                body = urlencode(dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token,
                                      page=list_page.PAGE_PATH, answer="Undo"))
                markup = self.render_card_fixture(root, include_counts=False).decode()
                names = [OWNER.name, MORTY.name] if number == 2 else [OWNER.name, OTHER.name, MORTY.name]
                self.assertIn("Your answer goes to " + ", ".join(names) + ".", re.sub("<[^>]+>", "", markup))
                receipt, _ = list_page.save_go(root, root, body, "192.0.2.2")
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
                    list_page.recover_goes(root)
                    _ = list_page.deliver_go(root, receipt)
                targets = [OWNER.id, MORTY.id] if number == 2 else [OWNER.id, OTHER.id, MORTY.id]
                self.assertCountEqual([call.args[0] for call in sent.call_args_list], targets)
                for call in sent.call_args_list:
                    message = cast(str, call.args[2])
                    self.assertIn(f"nate answered Undo on item {number}.\nQuestion: Check the totals.", message)
                    self.assertEqual("Write its next step" in message, call.args[0] == MORTY.id)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox checks both choice forms.")
    def test_press_choice_in_row_and_card(self) -> None:
        root = self.root / "reviews"
        for number in (1, 2):
            _ = self.add("Review totals", number=number)
            self.mark(number)
            _ = self.choice(number)
        markup = self.render_card_fixture(root, include_counts=False).decode()

        def save(body: bytes) -> tuple[int, bytes]:
            _, state = list_page.save_go(root, root, body.decode(), "192.0.2.2")
            return 200, json.dumps(state or {}).encode()

        probe = r"""<script>
(async()=>{
 const send=window.fetch,results=[];
 try{
  document.querySelector('#filter-show-needs-me').click();
  let sent;
  window.fetch=(path,options)=>options?.method==='POST' ? (sent=send('/accounts',options)) : send(path,options);
  for(const n of [1,2]){
   const row=document.querySelector('tbody[data-number="'+n+'"]'),cell=row.querySelector('[data-wait-cell]');
   results.push(cell.querySelectorAll('.wait-item').length,cell.textContent.includes('The team updates the report.'));
   if(n===2) cell.querySelector('[data-wait-title]').click();
   const box=n===1 ? cell : row.querySelector('[data-ask]');
   const button=box.querySelector(n===1?'button.primary':'button[value="Undo"]');
   results.push(button.textContent);
   button.click();
   await sent;
  }
 }catch(error){results.push(String(error));}
 await send('/results',{method:'POST',body:JSON.stringify(results)});
})();
</script>"""
        self.assertEqual(firefox_probe_results(markup.replace("</body>", probe+"</body>").encode(),
                                               window_size=(1300, 1000), post_page=save),
                         [[1, True, "Keep", 1, True, "Undo"]])
        for identity, answer in (("L1", "Keep"), ("L2", "Undo")):
            ask, = list_records.load(MORTY.id, identity).asks
            self.assertEqual(ask.status, list_records.ChoiceAnswered(NOW, ask.go_id, answer))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks choice refresh and focus.")
    def test_choice_forms_keep_focus_notices_and_drafts(self) -> None:
        _ = self.add("Review totals", number=1)
        _ = self.choice(1)
        _ = self.choice(1, "Check the date?")
        _ = self.request(1)
        for subject in ("price", "count", "tax", "discount"):
            _ = self.choice(1, f"Check the {subject}?")
        from scripts.review_links import serve
        held = serve.words_delivery_result(change_page.DeliveryUnconfirmed(held=True))
        script = list_page.SCRIPT.removesuffix("})();") + r"""
window.refreshAnswers=()=>refresh();
window.openChoice=key=>showListCard(key,'Review totals',{restore:()=>{}});
window.refreshChoice=snapshot=>{
 const {item,view}=activeListCard();
 return refreshListOverlay(item,view,{snapshot,current:()=>true});
};
})();"""
        with patch.object(list_page, "SCRIPT", script):
            self.browser_action_sequence(r"""
 show('needs-me');
 const undo='button[value="Undo"]';
 const press=async(button,reply)=>{
  button.focus();button.click();finishPost(reply);await flush();await flush();
 };
 const cardUndo=recordDetails(row).querySelector(undo);
 await press(cardUndo,{status:400,reason:'Offline.'});
 check(document.activeElement===cardUndo,'Restore card Undo.');
 const snapshot=listSnapshot();
 const next=new DOMParser().parseFromString(snapshot,'text/html');
 const incoming=next.querySelector('tbody[data-number="1"]');
 incoming.querySelector('[data-ask="A1"]').remove();
 incoming.querySelector('.wait-item').remove();
 row.querySelector('[data-wait-title]').click();await flush();
 const wide=row.querySelector('.wait-item '+undo);
 const second=row.querySelectorAll('.wait-item '+undo)[1];
 await press(second,{status:400,reason:'Second offline.'});
 check(second.closest('.wait-item').innerText.includes('Second offline.') &&
  !wide.closest('.wait-item').innerText.includes('Second offline.'),'Name the second question only.');
 await press(wide,{status:400,reason:'Offline.'});
 check(document.activeElement===wide,'Restore row Undo.');
 const changed='This question changed. Your answer was not sent.';
 refreshMarkup=studioFixtureMarkup(next.documentElement);
 await press(wide,{reason:changed});
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();await flush();
 const fresh=document.querySelector('tbody[data-number="1"]');
 check(!wide.isConnected && fresh.innerText.includes(changed),'Keep the refusal on the new row.');
 refreshMarkup=snapshot;
 await openChoice(fresh.dataset.key);await flush();await flush();
 const dialog=document.querySelector('[data-list-linked-overlay]');
 const draft=()=>dialog.querySelector('[data-feedback-form] textarea[name=words]');
 draft().value='Unsent draft';draft().dispatchEvent(new Event('input'));
 incoming.querySelector('[data-ask="A2"]').remove();
 check(Boolean(dialog.querySelector('[data-ask="A2"]')),'Load the original question.');
 await refreshChoice(incoming);
 check(!dialog.querySelector('[data-ask="A2"]') && dialog.querySelector('[data-ask="A3"]'),'Refresh the asks.');
 check(draft().value==='Unsent draft','Keep the draft.');
 await press(fresh.querySelector('.wait-item '+undo),{saved_answer:'Undo',words_receipt:true,delivery:'wide'});
 check(draft().value==='Unsent draft' && !dialog.innerText.includes('You answered Undo.'),'Keep words until delivery.');
 finishPost({words_receipt:true,words_delivery:'delivered'});await flush();
 check(requests.at(-1).get('words')==='Unsent draft' && draft().value==='','Send and clear the dialog draft.');
 await press(dialog.querySelector('[data-ask="A4"] '+undo),{saved_answer:'Undo'});
 check(dialog.innerText.includes('You answered Undo.') && !dialog.querySelector('.go-failure'),'Show saved answer in dialog.');
 dialog.querySelector('[data-ask="A5"] '+undo).click();
 const acceptEarlier=finishPost;
 await press(dialog.querySelector('[data-ask="A6"] '+undo),{reason:'Later refusal.'});
 acceptEarlier({saved_answer:'Undo'});await flush();await flush();
 check(dialog.innerText.includes('Later refusal.') && !dialog.innerText.includes('You answered Undo.'),'Keep the later failure.');
 await press(dialog.querySelector('[data-ask="A7"] '+undo),{delivery:'held'});
 check(requests.at(-1).get('delivery')==='held' && requests.at(-1).get('delivery-mode')==='status' &&
  !dialog.innerText.includes('The sender has not confirmed delivery.'),'Ask for the result without a notice during the send.');
 finishPost(HELD_RESULT);await flush();await flush();
 check(dialog.innerText.includes('The sender has not confirmed delivery.') &&
  !dialog.innerText.includes('Not sent: The sender has not confirmed delivery.'),'Show a held delivery without a failure prefix.');
 await press(dialog.querySelector('[data-ask="A3"] button'),{delivery:'choice'});
 finishPost({words_receipt:true,words_delivery:'failed',send_failure:'Offline.'});await flush();await flush();
 check(dialog.innerText.includes('Not sent: Offline.'),'Show delivery failure in dialog.');
 draft().value='Keep these words';draft().dispatchEvent(new Event('input'));
 const keptWords=()=>Object.keys(localStorage).filter(name=>name.startsWith('studio-go-words/') && name.includes('/A6\n')).length;
 dialog.querySelector('[data-ask="A6"] '+undo).click();
 check(keptWords()===1,'Keep the words in the browser from the press.');
 finishPost({reason:'Refused.'});await flush();await flush();
 check(keptWords()===0,'A refused answer keeps its words in the field only.');
 await press(dialog.querySelector('[data-ask="A6"] '+undo),{saved_answer:'Undo',words_receipt:true,delivery:'card'});
 check(!dialog.innerText.includes('You answered Undo.'),'Do not show success before delivery.');
 finishPost({words_receipt:true,send_failure:'Offline.'});await flush();await flush();
 check(draft().value==='Keep these words' && !dialog.innerText.includes('You answered Undo.'),'Keep the failed draft.');
 check(dialog.innerText.includes('The sender has not confirmed delivery.'),'Keep the first notice at the next press.');
 check(dialog.innerText.includes('Not sent: Offline.'),'Show delivery failure in dialog.');
 const confirmedPage=new DOMParser().parseFromString(snapshot,'text/html');
 const confirmedRow=confirmedPage.querySelector('tbody[data-number="1"]');
 confirmedRow.dataset.answerFailures=JSON.stringify({A7:'',A3:'',A6:''});
 recordDetails(confirmedRow).replaceChildren();
 refreshMarkup=studioFixtureMarkup(confirmedPage.documentElement);
 await refreshAnswers();await flush();
 check(!dialog.innerText.includes('The sender has not confirmed delivery.') &&
  !dialog.innerText.includes('Not sent: Offline.'),'Remove confirmed notices while the dialog stays open.');
 fresh.remove();
 submit('tell',draft().form);
 finishPost({words_receipt:true,delivery:'linked'});await flush();
 finishWordsStatus({words_receipt:true,words_delivery:'failed',send_failure:'Delivery failed: Chris'});
 await flush();
 check(dialog.innerText.includes('Not sent to Chris.'),'Show the failure without a table row.');
""".replace("HELD_RESULT", json.dumps(held)), add_item=False, reduced_motion=True)

    def test_timer_clears_a_kept_go_without_words(self) -> None:
        root = self.root / "reviews"
        item = self.add("Review totals", number=1)
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Run it.",
                               why="It needs approval.", config=False, requester=MORTY.id, source=MORTY.name)
        token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
        receipt, _ = list_page.save_go(root, root, urlencode(dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token,
                                                                 page=list_page.PAGE_PATH)), "192.0.2.2")
        text = re.escape(list_page.NO_DELIVERY_UNCONFIRMED)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed(held=True, kept=True)):
            self.assertIsInstance(list_page.deliver_go(root, receipt), change_page.DeliveryUnconfirmed)
        self.assertRegex(self.render_card_fixture(root, include_counts=False).decode(), r'data-answer-failures="[^"]*' + text)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            list_page.recover_goes(root)
        self.assertNotRegex(self.render_card_fixture(root, include_counts=False).decode(), r'data-answer-failures="[^"]*' + text)

    def test_studio_row_without_a_notice_to_deliver(self) -> None:
        item = self.add("Review totals", number=1)
        with patch.object(the_list, "feedback_notice_time", return_value=NOW):
            facts, _ = list_page.project_studio_row(MORTY.id, item, "no notice")
        self.assertEqual(facts["feedback"], ("", "", ""))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the Go words of a closed card.")
    def test_browser_sends_the_lost_go_words_of_closed_cards(self) -> None:
        for number in (1, 2):
            _ = self.add(f"Report {number}", number=number)
        script = list_page.SCRIPT.removesuffix("})();") + """
window.refreshList=refresh;
window.checkGo=(item,data,options={})=>checkActionWords(item,null,data,{path:goPath,go:true,...options});
window.loadPage=()=>{unresolvedActionWords.clear();answerNotices.clear();restoreGoWords();};
window.restoreFailures=restoreAnswerFailures;
})();"""
        with patch.object(list_page, "SCRIPT", script):
            self.browser_action_sequence("""
 const second=document.querySelector('[data-number="2"]');
 const saved=()=>Object.keys(localStorage).filter(name=>name.startsWith('studio-go-words/'));
 for(const name of saved()) localStorage.removeItem(name);
 const goWords=item=>{const [keeper,id]=item.dataset.key.split('/');
  return new URLSearchParams({keeper,id,ask:'A1',token:'signed',page:'',words:'Keep the total of '+id+'.'});};
 const lostPosts=()=>requests.filter(request=>request.get('delivery-mode')==='lost');
 const reads=[];
 let states;
 goWordsState=(fields,index,asked)=>{
  if(!index) reads.push(asked.map(each=>each.get('id')));
  check(fields.get('words')==='Keep the total of '+fields.get('id')+'.','The status request holds the words.');
  return states[fields.get('id')];
 };
 row.querySelector('.list-toggle').click();await flush();
 refreshMarkup=listSnapshot();
 await refreshList();await flush();
 check(reads.length===0,'No Go words need a status request.');
 for(const item of [row,second]){
  void checkGo(item,goWords(item),{check:'sent'});finishPost({words_receipt:true,words_delivery:'unconfirmed'});await flush();
 }
 check(saved().length===2,'Keep the Go words in the browser.');
 states={L1:'waiting',L2:'waiting'};
 await refreshList();await flush();
 check(JSON.stringify(reads)==='[["L1","L2"]]','One request reads both Go: '+JSON.stringify(reads));
 check(!lostPosts().length,'A waiting Go is not lost.');
 loadPage();
 states.L2='lost';
 await refreshList();await flush();
 check(reads.length===2 && lostPosts().length===1 && lostPosts()[0].get('words')==='Keep the total of L2.',
  'After a page load, a refresh sends the lost words of a closed card.');
 await repeatPost();
 check(saved().length===2 && lostPosts().length===2 && lostPosts()[1].get('words')==='Keep the total of L2.',
  'The page keeps the words and sends them again.');
 await refreshList();await flush();
 check(JSON.stringify(reads.at(-1))==='["L1"]' && lostPosts().length===2,'A refresh does not send the words a second time.');
 finishPost({state:'saved',kept:true,applied:false});await flush();await flush();
 check(saved().length===1 && saved()[0].includes('/L1/A1\\n'),'Forget the words that the server has.');
 void checkGo(row,goWords(row),{retry:true});finishPost({words_receipt:true,words_delivery:'lost'});await flush();
 check(lostPosts().length===3 && lostPosts()[2].get('id')==='L1','A retry of a lost Go sends its words to the producer.');
 finishPost({reason:'Try later.'});await flush();
 check(document.body.innerText.includes('Not sent: Try later.'),'Show the refused retry.');
 loadPage();
 states.L1='delivered';
 await refreshList();await flush();
 check(!saved().length,'Forget the delivered words.');
 // The status request of an unknown Go gets no answer.
 void checkGo(second,goWords(second),{unknown:true});await flush();
 states.L2='lost';
 await refreshList();await flush();
 check(lostPosts().length===4 && lostPosts()[3].get('id')==='L2','Send the lost words of a Go whose result is unknown.');
 finishPost({state:'saved',kept:true,applied:false});await flush();await flush();
 check(!saved().length,'Forget the words of the unknown Go.');
 for(const item of [row,second]){
  void checkGo(item,goWords(item),{unknown:true});await flush();
 }
 loadPage();
 states={L1:'unsaved',L2:'unsaved'};
 const shown=number=>document.querySelector('tbody[data-number="'+number+'"]');
 shown(1).querySelector('.list-toggle').click();await flush();await flush();
 check(recordIsOpen(shown(1)) && !recordIsOpen(shown(2)),'Open the first card only.');
 await refreshList();await flush();
 check(!document.body.innerText.includes('Not sent: '),'Another tab can still send the Go.');
 await refreshList();await flush();
 check(document.body.innerText.split('Not sent: The Go could not be saved. Try again.').length===3,'Name both unsaved Go.');
 const field=number=>recordDetails(shown(number)).querySelector('[data-feedback-form] textarea[name="words"]');
 check(field(1).value==='Keep the total of L1.','Return the words to the open card.');
 check(saved().length===1 && saved()[0].includes('/L2/A1\\n'),'Keep the words of the closed card in the browser.');
 shown(2).querySelector('.list-toggle').click();await flush();await flush();
 check(field(2).value==='Keep the total of L2.',
  'Return the words when the card opens.');
 check(!saved().length && !document.querySelector('[data-words-retry]'),'The words field has the words.');
 check(document.body.innerText.includes('Not sent: '),'The reason stays while the words wait in the field.');
 for(const number of [1,2]) shown(number).dataset.answerFailures=JSON.stringify({A1:''});
 restoreFailures([shown(1),shown(2)]);
 check(!document.body.innerText.includes('Not sent: ') && field(2).value==='Keep the total of L2.','The text ends after the next saved Go.');
 const count=reads.length;
 await refreshList();await flush();
 check(reads.length===count,'A page with no Go words sends no status request.');
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the Go words that the server does not have.")
    def test_browser_keeps_go_words_until_the_server_has_them(self) -> None:
        for number in (1, 2):
            _ = self.add(f"Report {number}", number=number)
        script = list_page.SCRIPT.removesuffix("})();") + """
window.refreshList=refresh;
window.checkGo=(item,data,options={})=>checkActionWords(item,null,data,{path:goPath,go:true,...options});
window.loadPage=()=>{
 document.querySelectorAll('.go-failure').forEach(line=>line.remove());
 unresolvedActionWords.clear();answerNotices.clear();restoreGoWords();
};
window.keepWords=keepGoWords;window.restoreFailures=restoreAnswerFailures;window.bindWords=bindActionWordsRetries;
window.showNotice=answerNotice;
})();"""
        with patch.object(list_page, "SCRIPT", script):
            self.browser_action_sequence(r"""
 const second=()=>document.querySelector('tbody[data-number="2"]');
 const kept=()=>Object.keys(localStorage).filter(name=>name.startsWith('studio-go-words/'))
  .map(name=>new URLSearchParams(localStorage.getItem(name)).get('words')).sort().join('|');
 for(const name of Object.keys(localStorage)) localStorage.removeItem(name);
 const goWords=(item,words,answer,ask='A1')=>{const [keeper,id]=item.dataset.key.split('/');
  return new URLSearchParams({keeper,id,ask,token:'signed',page:'',words,...(answer ? {answer} : {})});};
 const lostPosts=()=>requests.filter(request=>request.get('delivery-mode')==='lost' && request.get('words')==='Refused words.');
 const page=()=>document.body.innerText;
 const read=async(times=1)=>{for(let turn=0;turn<times;turn++){await refreshList();await flush();}};
 const load=async()=>{loadPage();await read(2);};
 let states={};
 goWordsState=fields=>states[fields.get('words')];
 row.querySelector('.list-toggle').click();await flush();
 refreshMarkup=listSnapshot();

 keepWords(goWords(second(),'First words.'));keepWords(goWords(second(),'Other words.'));
 states={'First words.':'other','Other words.':'delivered'};
 await load();
 check(kept()==='First words.','Remove only the words that the server has: '+kept());
 check(page().includes('Not sent: Your words are not in the saved Go.'),'Name the words that are not in the saved Go.');
 states={'First words.':'delivered'};
 await read();
 check(!kept() && !page().includes('Not sent: '),'Remove the words and the notice when the server has them.');

 let confirmed=0;
 void checkGo(second(),goWords(second(),'Offline words.'),{unknown:true,confirmed:()=>confirmed++});
 states={'Offline words.':'stored'};
 await read();
 check(page().includes('Saved. Delivery is pending.') && !confirmed,'A held status request does not hide the stored Go.');
 states={'Offline words.':'delivered'};
 await read();
 check(!kept() && confirmed===1 && !page().includes('Delivery is pending.'),'The applied Go clears the field.');
 finishPost({words_receipt:true,words_delivery:'delivered'});await flush();
 check(!kept() && !page().includes('Not sent: '),'The late status changes nothing.');

 void checkGo(second(),goWords(second(),'Gone words.'),{unknown:true,confirmed:()=>confirmed++});
 finishPost({words_receipt:true,words_delivery:'lost'});await flush();
 confirmed=0;
 await repeatPost();
 check(!confirmed && kept()==='Gone words.' && !page().includes('Not sent: '),'The field keeps the words until the server has them.');
 finishPost({state:'saved',kept:true,applied:false});await flush();await flush();
 check(!kept() && confirmed===1,'The server has the lost words.');

 keepWords(goWords(second(),'Stored words.'));keepWords(goWords(second(),'Second words.','','A2'));
 states={'Stored words.':'unsaved','Second words.':'unsaved'};
 const unsaved=()=>page().split('Not sent: The Go could not be saved. Try again.').length-1;
 await load();
 check(unsaved()===2,'Name each unsaved Go.');
 states['Stored words.']='stored';
 await read();
 check(unsaved()===1 && page().includes('Saved. Delivery is pending.'),'Each ask shows its own state.');
 states={'Second words.':'delivered','Stored words.':'stored'};
 await read();
 await read();
 check(kept()==='Stored words.' && page().includes('Saved. Delivery is pending.') && !page().includes('could not be saved'),
  'The server holds the Go of a List stop.');
 await load();
 check(kept()==='Stored words.' && !page().includes('could not be saved'),'A page load keeps the stored state.');
 second().querySelector('.list-toggle').click();await flush();await flush();
 const retry=()=>recordDetails(second()).querySelector('[data-words-retry]');
 check(retry()?.innerText.includes('Stored words.') && !retry().querySelector('button'),'A stored Go has no retry button.');
 states={'Stored words.':'waiting'};
 await read();
 check(retry()?.querySelector('button')?.textContent==='Retry Go delivery','A saved Go has a retry button.');
 states={'Stored words.':'delivered'};
 await read();
 check(!kept() && !retry() && !page().includes('Delivery is pending.'),'The applied Go removes its words and its notice.');

 const field=()=>recordDetails(second()).querySelector('[data-feedback-form] textarea[name="words"]');
 keepWords(goWords(second(),'Refused words.'));
 states={'Refused words.':'lost'};
 loadPage();await read();
 check(lostPosts().length===1,'Send the words of a lost Go.');
 finishPost({reason:'Only a choice takes an answer.'});await flush();await flush();
 check(kept()==='Refused words.','Keep the refused words.');
 await read(3);
 check(lostPosts().length===1,'A refused send does not repeat.');
 check(field().value==='Refused words.' && page().includes('Not sent: Only a choice takes an answer.'),
  'Return the refused words with the reason of the server.');
 field().value='';field().dispatchEvent(new Event('input'));

 keepWords(goWords(second(),'Undo words.','Undo'));
 goItemClosed=()=>true;
 second().dataset.state='Closed';recordDetails(second()).querySelector('[data-feedback-form]').remove();
 refreshMarkup=listSnapshot();
 states={'Undo words.':'other'};
 const unsent=()=>requests.filter(request=>request.get('delivery-mode')==='unsent').map(request=>request.get('words')).sort().join('|');
 await load();
 check(unsent()==='Undo words.' && kept()==='Undo words.','A closed item sends its words to the producer: '+unsent());
 finishPost({reason:'Refused.'});await flush();await flush();
 await read();
 check(kept()==='Undo words.' && page().includes('Not sent: Your words are not in the saved answer. You wrote: “Undo words.”'),
  'A refused send shows the words.');
 second().dataset.answerFailures=JSON.stringify({A1:''});restoreFailures([second()]);
 check(page().includes('You wrote: “Undo words.”'),'A row update keeps the notice.');
 check(!document.querySelector('[data-action-words-retries] button'),'No retry without a saved answer.');
 states={'Undo words.':'stored'};
 await read();
 check(kept()==='Undo words.' && page().includes('Saved. Delivery is pending.') && !page().includes('You wrote: '),
  'The server has the refused words after all.');
 states={'Undo words.':'delivered'};
 await read();
 check(!kept() && unsent()==='Undo words.' && !page().includes('Delivery is pending.'),'The text ends when the server has the words.');

 keepWords(goWords(second(),'Old words.'));keepWords(goWords(second(),'New words.'));
 states={'Old words.':'unsaved','New words.':'unsaved'};
 await load();
 finishPost({reason:'Refused.'});await flush();await flush();
 finishPost({reason:'Refused.'});await flush();await flush();
 await read(2);
 check(unsent()==='New words.|Old words.|Undo words.' && kept()==='New words.|Old words.','A refused send does not repeat: '+unsent());
 check(page().includes('Not sent: The Go could not be saved. Try again. You wrote: “Old words.” and “New words.”') ||
  page().includes('Not sent: The Go could not be saved. Try again. You wrote: “New words.” and “Old words.”'),'Show both texts of one ask.');
 await load();
 finishPost({state:'saved',kept:true,applied:false});await flush();await flush();
 finishPost({state:'saved',kept:true,applied:false});await flush();await flush();
 check(!kept() && !page().includes('Not sent: '),'Both texts end when the server has them: '+kept());

 // An item that waits for an answer can have no words field.
 goItemClosed=()=>false;goItemField=()=>false;
 const waiting=document.querySelector('tbody[data-number="1"]');
 const composer=recordDetails(waiting).querySelector('[data-feedback-form] textarea[name="words"]');
 composer.replaceWith(Object.assign(document.createElement('input'),{type:'hidden',name:'words'}));
 refreshMarkup=listSnapshot();
 keepWords(goWords(waiting,'Question words.'));
 states={'Question words.':'unsaved'};
 await load();
 check(unsent().includes('Question words.'),'A card without a words field sends the words.');
 finishPost({state:'saved',kept:true,applied:false});await flush();await flush();
 check(!kept(),'The server has the words of the card without a field.');

 // The page can have an old card after the item gets a words field.
 goItemField=()=>true;
 keepWords(goWords(waiting,'Old card words.'));
 states={'Old card words.':'unsaved'};
 await load();
 await read();
 check(!unsent().includes('Old card words.') && kept()==='Old card words.','The words stay with nate: '+unsent());
 check(page().includes('You wrote: “Old card words.”'),'The notice shows the words until the new card loads.');
 const renewed=document.querySelector('tbody[data-number="1"]');
 recordDetails(renewed).querySelector('[data-feedback-form] input[name="words"]').replaceWith(composer);
 refreshMarkup=listSnapshot();
 // The new card binds its field before the next read of the Go words.
 bindWords(renewed);
 check(composer.isConnected && composer.value==='Old card words.','The words return to the field of the new card.');
 check(page().includes('Not sent: The Go could not be saved. Try again.') && !page().includes('You wrote: '),
  'The notice keeps only the reason.');
 await read();
 check(!kept() && !unsent().includes('Old card words.'),'The page does not send words that the field has.');

 // A later answer of the same ask can succeed before the field takes the words.
 const first=()=>document.querySelector('tbody[data-number="1"]');
 const wordsInput=()=>recordDetails(first()).querySelector('[data-feedback-form] [name="words"]');
 const box=wordsInput();
 box.value='';box.dispatchEvent(new Event('input'));
 box.replaceWith(Object.assign(document.createElement('input'),{type:'hidden',name:'words'}));
 // The page of the server has no notice line, so remove the old lines before the copy.
 loadPage();
 refreshMarkup=listSnapshot();
 keepWords(goWords(first(),'Earlier words.'));
 states={'Earlier words.':'unsaved'};
 await load();
 check(page().includes('You wrote: “Earlier words.”'),'The notice shows the earlier words.');
 showNotice(first(),'You answered 800.',false,'A1');
 wordsInput().replaceWith(box);
 bindWords(first());
 check(box.value==='Earlier words.' && !kept(),'The field takes the earlier words.');
 const notices=()=>[...document.querySelectorAll('.go-failure,[data-answer-notice]')].map(line=>line.textContent).join(' | ');
 check(page().includes('You answered 800.'),'The notice of the later answer stays: '+notices());
 check(!page().includes('Not sent: '),'The older failure does not return: '+notices());
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the Go words of an open item.")
    def test_browser_keeps_the_go_words_of_an_open_item_without_its_row(self) -> None:
        for number in (1, 2):
            _ = self.add(f"Report {number}", number=number)
        script = list_page.SCRIPT.removesuffix("})();") + """
window.readWords=checkGoWords;window.keepWords=keepGoWords;window.pendingRows=pendingStudioRows;
window.loadWords=()=>{unresolvedActionWords.clear();answerNotices.clear();restoreGoWords();};
window.openDialogCard=item=>{activeDialogCard=item && {kind:'list',item};};
window.placeNotice=placeAnswerNotice;window.goAddress=goPath;
})();"""
        with patch.object(list_page, "SCRIPT", script):
            self.browser_action_sequence(r"""
 const second=document.querySelector('tbody[data-number="2"]'),{key}=second.dataset,[keeper,id]=key.split('/');
 const kept=()=>Object.keys(localStorage).filter(name=>name.startsWith('studio-go-words/')).length;
 for(const name of Object.keys(localStorage)) localStorage.removeItem(name);
 const unsent=()=>requests.filter(request=>request.get('delivery-mode')==='unsent').length;
 const page=()=>document.body.innerText;
 const read=async()=>{for(let turn=0;turn<2;turn++){await readWords();await flush();}};
 const start=async words=>{
  keepWords(new URLSearchParams({keeper,id,ask:'A1',token:'signed',page:'',words}));
  loadWords();await read();
 };
 const field=()=>recordDetails(second).querySelector('[data-feedback-form] textarea[name="words"]');
 goWordsState=()=>'unsaved';
 const toggle=async()=>{second.querySelector('.list-toggle').click();await flush();await flush();};
 const clear=()=>{field().value='';field().dispatchEvent(new Event('input'));};
 const place=document.createComment('');
 const returnRow=()=>{place.replaceWith(second);placeNotice(key);};

 second.replaceWith(place);
 await start('Absent words.');
 check(!unsent() && kept()===1,'An absent row does not send the words.');
 check(page().includes('You wrote: “Absent words.” (item 2)'),'The notice shows the words without a row.');
 returnRow();
 check(page().includes('Not sent: The Go could not be saved. Try again.'),'The row shows the unsent words when it loads.');
 await toggle();
 check(field().value==='Absent words.' && !kept() && !unsent(),'The words return to the field.');
 clear();await toggle();

 second.replaceWith(place);
 pendingRows.set(key,{dataset:{...second.dataset},position:0,anchor:place});
 await start('Pending words.');
 check(!unsent() && kept()===1,'A pending row does not send the words.');
 pendingRows.delete(key);returnRow();
 await toggle();await read();
 check(field().value==='Pending words.' && !unsent(),'The pending row gets the words.');
 clear();

 second.replaceWith(place);openDialogCard(second);
 await start('Card words.');
 check(!unsent(),'An open card with a words field keeps the words without its row.');
 openDialogCard(null);returnRow();
 await read();
 check(field().value==='Card words.' && !unsent(),'The card gets the words.');
 clear();

 const detail=recordDetails(second),body=[...detail.childNodes];
 detail.innerHTML='<div data-list-item-content>The card of the closed item.</div>';
 goItemClosed=()=>true;
 await start('Closed words.');
 check(unsent()===1,'A closed item sends the words.');
 finishPost({reason:'Refused.'});await flush();await flush();
 await read();
 check(page().includes('You wrote: “Closed words.”'),'The refused send shows the words.');
 goItemClosed=()=>false;
 await read();
 check(unsent()===1 && kept()===1,'An old card body of the closed item does not send the words again.');
 detail.replaceChildren(...body);
 await read();
 check(unsent()===1 && field().value==='Closed words.' && !kept(),'The item is open again, so its words return to the field.');
 clear();
 // The page closes a card before its row goes away. An open card keeps the words out of the notice.
 await toggle();
 check(!recordIsOpen(second),'The card is closed before its row goes away.');

 second.replaceWith(place);
 const press={path:new URL(goAddress,location.href).pathname,
  body:new URLSearchParams({keeper,id,ask:'A1',token:'signed',page:'',words:'Sent words.'}).toString()};
 saveOutbox.active.set('press',press);
 await start('Sent words.');
 check(!page().includes('Sent words.'),'The outbox still sends the Go, so no notice shows.');
 press.confirmed=true;
 await read();
 check(page().includes('You wrote: “Sent words.”'),'A confirmed press that waits for its pictures does not hide the notice.');
 saveOutbox.active.delete('press');
 returnRow();
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the retry label.")
    def test_choice_retry_after_reload(self) -> None:
        root = self.root / "reviews"
        item = self.add("Review totals", number=1)
        ask = self.choice(1)
        token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
        body = urlencode(dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token, page=list_page.PAGE_PATH,
                              words="Check the date too.", answer="Undo"))
        receipt, _ = list_page.save_go(root, root, body, "192.0.2.2")
        with patch.object(change_page, "send_to_staff", side_effect=OSError("offline")), patch.object(change_page, "alert_delivery_failures"):
            _ = list_page.deliver_go(root, receipt)
        fields = {key: [value] for key, value in self.fields(item, "read").items()}
        retries = list_page.saved_words_retries(root, root, fields)
        with self.subTest("saved labels"):
            self.assertEqual([retry["fields"].get("answer") for retry in retries], ["Undo"])
        script = list_page.SCRIPT.removesuffix("})();") + """
window.keepPriority=rememberPriorityWords;
window.refreshRetries=refresh;
window.retryDraft=key=>drafts.get(key)?.words;
window.restorePriority=()=>{unresolvedActionWords.clear();restorePriorityWords();};
window.reloadRetries=async row=>{
 const source=recordDetails(row).querySelector('[data-saved-words-retries]');
 source.removeAttribute('data-loaded');
 await restoreSavedWordsRetries(row,source);
};
})();"""
        with patch.object(list_page, "SCRIPT", script):
            self.browser_action_sequence("const answers=" + json.dumps(retries.retries) + """;
 readback=()=>({complete:true,words_retries:answers});
 row.querySelector('.list-toggle').click();await flush();
 row.querySelector('.list-toggle').click();await flush();await flush();
 readback=()=>({complete:true,words_retries:[...answers,{kind:'list',fields:{request:'park'},preview:{words:'Later',recipients:['Sam']}}]});
 await reloadRetries(row);
 check(recordDetails(row).querySelectorAll('[data-words-retry]').length===2,'Keep the answer and the action.');
 readback=()=>({complete:true,words_retries:[],lost:[answers[0].fields.ask]});
 await reloadRetries(row);
 const lostPosts=()=>requests.filter(request=>request.get('delivery-mode')==='lost');
 check(lostPosts().length===1 && lostPosts()[0].get('words')==='Check the date too.' && lostPosts()[0].get('answer')==='Undo',
  'Send the words of a Go whose record is gone.');
 await repeatPost();
 check(lostPosts().length===2,'The page sends the words again.');
 finishPost({state:'saved',kept:true,applied:false});await flush();
 check(!recordDetails(row).querySelector('[data-words-retry]'),'Remove the words that the server has.');
 check(!recordDetails(row).innerText.includes('Not sent to '),'Remove the failure of the words that the server has.');
 readback=()=>({complete:true,words_retries:answers});
 await reloadRetries(row);
 readback=()=>({complete:true,words_retries:[]});
 await reloadRetries(row);
 check(!recordDetails(row).querySelector('[data-words-retry]'),'Remove both confirmed retries.');
 readback=()=>({complete:true,words_retries:answers});
 await reloadRetries(row);
 const retry=recordDetails(row).querySelector('[data-action-words-retries] button');
 check(retry?.textContent==='Retry answer delivery','Retry label: '+retry?.textContent);
 check(recordDetails(row).innerText.includes('Check the totals. Not sent to '),'Restore the failed answer on reload.');
 retry.click();finishPost({words_receipt:true,words_delivery:'pending',delivery:'again'});await flush();
 for(const words_delivery of ['pending','delivered']){
  check(requests.at(-1).get('delivery')==='again' && requests.at(-1).get('delivery-mode')==='status','Ask for the result of the retry.');
  finishPost({words_receipt:true,words_delivery});await flush();
 }
 check(!recordDetails(row).innerText.includes('Not sent to '),'Remove the confirmed failure.');
 const field=recordDetails(row).querySelector('[data-feedback-form]').elements.words;
 const edit=value=>{field.value=value;field.dispatchEvent(new Event('input'));};
 const tell=async(text,name)=>{
  edit(text);submit('tell',field.form);finishPost({words_receipt:true,delivery:'check'});await flush();
  finishWordsStatus(name ? {words_receipt:true,words_delivery:'failed',send_failure:'Delivery failed: '+name,
   words_retry_preview:{words:text,recipients:[name]}} : {words_receipt:true,words_delivery:'delivered'});
  await flush();
 };
 const serverLine=document.createElement('small');
 serverLine.dataset.choiceFailure='';
 serverLine.dataset.missing=JSON.stringify(['Alex']);
 serverLine.textContent='Not sent to Alex.';
 row.querySelector('.list-row [data-label="State"]').append(serverLine);
 await tell('First','Chris');
 check(field.form.innerText.includes('Not sent to Alex, Chris.'),'Keep the saved name before the first read.');
 edit('First');submit('tell',field.form);finishPost({words_receipt:true,words_delivery:'delivered'});await flush();
 check(field.form.querySelector('[data-choice-alert]')?.textContent==='Not sent to Alex.',
  'A confirmed retry clears only its own failure.');
 readback=()=>({complete:true,words_retries:[]});
 await reloadRetries(row);
 check(!field.form.querySelector('[data-choice-alert]'),'The complete list clears the saved failure.');
 await tell('First','Chris');
 await tell('Second','Sam');
 await tell('Third','');
 check(recordDetails(row).innerText.includes('Not sent to Chris, Sam.'),'Keep both failed sends.');
 edit('First');submit('tell',field.form);finishPost({words_receipt:true,words_delivery:'delivered'});await flush();
 check(!field.value && recordDetails(row).innerText.includes('Not sent to Sam.'),'Clear only the confirmed words.');
 readback=()=>({complete:true,words_retries:[]});
 const source=recordDetails(row).querySelector('[data-saved-words-retries]');
 source.removeAttribute('data-loaded');
 row.querySelector('.list-toggle').click();await flush();
 row.querySelector('.list-toggle').click();await flush();await flush();
 check(!recordDetails(row).querySelector('[data-words-retry],[data-choice-alert]'),'Remove a retry confirmed elsewhere.');
 const restored={kind:'tell',fields:{request:'restored'},preview:{words:'Saved words',recipients:['Sam']}};
 edit('Another draft');
 readback=()=>({complete:true,words_retries:[restored]});
 await reloadRetries(row);
 check(field.value==='Another draft','Keep a different draft at restore.');
 edit('Saved words');
 readback=()=>({complete:true,words_retries:[]});
 await reloadRetries(row);
 check(!field.value,'Check the delivered words at confirmation.');
 readback=()=>({complete:true,words_retries:[restored]});
 await reloadRetries(row);
 edit('Different');
 let release;
 readback=()=>new Promise(resolve=>{release=resolve;});
 const late=reloadRetries(row);
 await flush();
 field.form.querySelector('[data-words-retry] button').click();
 edit('Saved words');
 finishPost({words_receipt:true,words_delivery:'delivered'});await flush();
 release({complete:true,words_retries:[restored]});await late;
 check(!field.value && !retryDraft(row.dataset.key),'Clear the original Tell restored during delivery.');
 check(!field.form.querySelector('[data-words-retry]'),'Ignore a late list after confirmation.');
 const pictured='Saved words\\nImage: /old/pasted/00000000000000000000.png';
 readback=()=>({complete:false,words_retries:[{...restored,preview:{...restored.preview,words:pictured,failed:['Sam']}}]});
 await reloadRetries(row);
 const retryWords=field.form.querySelector('[data-words-retry-text]')?.textContent;
 check(retryWords==='Saved words\\nPicture','Retry words: '+retryWords);
 readback=()=>({complete:false,words_retries:[{...restored,preview:{...restored.preview,failed:['Sam']}}]});
 await reloadRetries(row);
 check(field.form.querySelector('[data-words-retry]')?.innerText.includes('Saved words'),'Show the readable Tell.');
 readback=()=>({complete:false,words_retries:[]});
 await reloadRetries(row);
 check(field.form.querySelector('[data-words-retry]') && field.form.innerText.includes('Not sent to Sam.'),
  'Keep retries and failures on an incomplete read.');
 readback=()=>({complete:true,words_retries:[restored]});
 await reloadRetries(row);
 field.form.querySelector('[data-words-retry] button').click();
 readback=()=>({complete:true,words_retries:[]});
 await reloadRetries(row);
 check(field.form.innerText.includes('Saved. Delivery is pending.'),'Keep a retry during its send.');
 edit('Different');
 finishPost({words_receipt:true,words_delivery:'delivered'});await flush();
 check(field.value==='Different' && retryDraft(row.dataset.key)==='Different','Keep the newer Tell.');
 readback=()=>({complete:true,words_retries:[restored]});
 await reloadRetries(row);
 edit(' Saved words ');
 readback=()=>({complete:true,words_retries:[]});
 await reloadRetries(row);
 check(!field.value && !retryDraft(row.dataset.key),'Clear delivered words that have outer spaces.');
 readback=()=>({complete:true,words_retries:[restored]});
 await reloadRetries(row);
 edit('Saved words');
 field.form.querySelector('[data-words-retry] button').click();
 row.querySelector('.list-toggle').click();await flush();
 readback=()=>({complete:true,words_retries:[]});
 finishPost({words_receipt:true,words_delivery:'delivered'});await flush();
 row.querySelector('.list-toggle').click();await flush();
 check(!field.value && !retryDraft(row.dataset.key),'Clear delivered words on a collapsed card.');
 edit('Held words');submit('tell',field.form);finishPost({words_receipt:true,delivery:'check'});await flush();
 const count=requests.length;
 field.form.requestSubmit(field.form.querySelector('[value="tell"]'));await flush();
 check(requests.length===count && field.form.innerText.includes('Saved. Delivery is pending.'),'Report the running send once.');
 finishWordsStatus({words_receipt:true,words_delivery:'unconfirmed',delivery_unconfirmed:true,
  send_failure:'The sender has not confirmed delivery.'});await flush();
 check(field.value==='Held words' && field.form.innerText.includes('The sender has not confirmed delivery.'),'Show the held Tell.');
 const button=field.form.querySelector('[data-words-retry] button');
 const held=Object.fromEntries(requests.at(-1));
 readback=()=>({complete:true,words_retries:[{kind:'tell',fields:held,preview:{words:'Held words',recipients:['Sam']}}]});
 await reloadRetries(row);
 const focused=field.form.querySelector('[data-words-retry] button');
 focused.focus();
 await reloadRetries(row);
 check(document.activeElement===focused && button,'Keep focus on the same retry.');
 edit('Draft');edit('Held words');
 readback=()=>({complete:true,words_retries:[]});
 refreshMarkup=listSnapshot();
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 const deadline=performance.now()+5000;
 let refreshed;
 do{
  await new Promise(requestAnimationFrame);
  refreshed=recordDetails(document.querySelector('[data-number="1"]'));
 }while((refreshed.querySelector('[data-feedback-form]').elements.words.value ||
  refreshed.innerText.includes('The sender has not confirmed delivery.')) && performance.now()<deadline);
 check(refreshed.querySelector('[data-feedback-form]').elements.words.value==='' &&
  !refreshed.innerText.includes('The sender has not confirmed delivery.'),'Clear the confirmed Tell on refresh.');
 const current=document.querySelector('[data-number="1"]');
 readback=()=>({complete:false,words_retries:[]});
 await reloadRetries(current);
 const emptySource=recordDetails(current).querySelector('[data-saved-words-retries]');
 check(!emptySource.hasAttribute('data-loaded'),'An incomplete read needs another read.');
 let reads=0;
 readback=()=>{reads++;return {complete:true,words_retries:[]};};
 await refreshRetries();await flush();
 check(reads>0,'Read an empty incomplete list again on refresh.');
 readback=()=>({complete:true,words_retries:answers});
 await reloadRetries(current);
 readback=()=>{reads++;return {complete:true,words_retries:[],lost:[answers[0].fields.ask]};};
 await reloadRetries(current);
 reads=0;
 for(let turn=0;turn<2;turn++){await refreshRetries();await flush();}
 check(reads===0,'Read a lost Go record only once.');
 check(lostPosts().length===3,'One send of the lost words runs at a time.');
 await repeatPost();
 await refreshRetries();await flush();
 check(lostPosts().length===4,'A refresh does not send the words a second time.');
 readback=()=>{reads++;return {complete:true,words_retries:answers};};
 finishPost({reason:'The server has the record of this Go.'});await flush();
 await refreshRetries();await flush();
 check(reads===1 && lostPosts().length===4,'Read the status again when the record is back.');
 check(recordDetails(current).querySelector('[data-action-words-retries] button')?.textContent==='Retry answer delivery',
  'Let nate send the answer again when the record is back.');
 recordDetails(current).querySelector('[data-action-words-retries] button').click();
 check(recordDetails(current).innerText.includes('Saved. Delivery is pending.') &&
  !recordDetails(current).querySelector('[data-action-words-retries] button'),'Show the pending text after the refused send of the words.');
 finishPost({words_receipt:true,words_delivery:'delivered'});await flush();
 check(recordDetails(current).innerText.includes('Sent the saved words.'),'Show the end of the Retry.');
 readback=()=>({complete:true,words_retries:[]});
 await reloadRetries(current);
 const [keeper,id]=current.dataset.key.split('/');
 const priority=new URLSearchParams({keeper,id,action:'top',request:'pending',token:'signed',words:'First task'});
 const storage='studio-priority-words/'+current.dataset.key+'/pending';
 for(const reload of [false,true]){
  keepPriority(priority);
  readback=()=>({complete:true,words_retries:[{kind:'priority',fields:Object.fromEntries(priority),
   preview:{words:'First task',recipients:['Pat'],failed:['Pat']}}]});
  await reloadRetries(current);
  check(refreshed.innerText.includes('Not sent to Pat.'),'Show the failed priority.');
  if(reload) restorePriority();
  const before=wordsStatusRequests.length,posts=requests.length;
  readback=()=>({complete:true,words_retries:[]});
  await reloadRetries(current);
  check(wordsStatusRequests.length===before+1 && wordsStatusRequests.at(-1).get('request')==='pending',
   'Check the priority receipt after another browser sends the words.');
  finishWordsStatus({words_receipt:true,priority_request:'pending',priority_outcome:'saved',words_delivery:'delivered'});
  await flush();
  check(requests.length===posts && !sessionStorage.getItem(storage) &&
   !refreshed.querySelector('[data-words-retry],[data-choice-alert]'),'Forget a confirmed priority. Reload '+reload);
 }
 keepPriority(priority);
 await reloadRetries(current);
 finishWordsStatus({words_receipt:false,priority_outcome:'unknown',words_delivery:'absent'});await flush();
 check(sessionStorage.getItem('studio-priority-words/'+current.dataset.key+'/pending')===priority.toString() &&
  refreshed.querySelector('[data-words-retry]')?.innerText.includes('First task'),'Keep a priority without a receipt.');
 const kept=refreshed.querySelector('[data-words-retry] button');
 kept.focus();
 await reloadRetries(current);
 finishWordsStatus({words_receipt:false,priority_outcome:'unknown',words_delivery:'absent'});await flush();
 check(document.activeElement===kept,'Keep focus on the priority retry during a status check.');
""", add_item=False, reduced_motion=True)

        closed_answer = the_list.close(MORTY.id, item.id, "The report is complete.", source=MORTY.name)
        entry = list_page.ListRecord(MORTY.id, closed_answer)
        self.assertIn(ask.ask_id, list_page.saved_words_retry_source(entry, list_page.form_secret(root)))
        self.assertEqual(list_page.saved_words_retries(root, root, fields), retries)
        self.assertTrue(retries.complete)
        self.assertTrue(retries.retries[0]["preview"].get("failed"))
        closed = self.add("Closed report", number=2)
        second = self.choice(2)
        signed = list_page.signed_token(list_page.form_secret(root), MORTY.id, closed.id, go_ledger.token_prefix(second.ask_id))
        second_body = urlencode(dict(keeper=MORTY.id, id=closed.id, ask=second.ask_id, token=signed,
                                     page=list_page.PAGE_PATH, words="Check dates.", answer="Undo"))
        second_receipt, _ = list_page.save_go(root, root, second_body, "192.0.2.2")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            _ = list_page.deliver_go(root, second_receipt)
        tell_fields = self.fields(closed, "tell", words="Check the totals again.")
        submission = list_page.submit(root, urlencode(tell_fields))
        with (patch.object(change_page, "send_to_staff", side_effect=OSError("Offline")),
              patch.object(change_page, "alert_delivery_failures", return_value=True)):
            self.assertIsInstance(list_page.deliver_with_outcome(submission), change_page.FailedDelivery)
        signed_fields = {key: [value] for key, value in tell_fields.items()}
        partial = list_page.saved_words_retries(root, root / "missing", signed_fields)
        self.assertFalse(partial.complete)
        self.assertEqual([(retry["kind"], retry["preview"]["words"]) for retry in partial],
                         [("tell", "Check the totals again.")])
        with patch.object(go_ledger, "read", side_effect=ValueError("Invalid Go record")):
            self.assertEqual(list_page.saved_words_retries(root, root, signed_fields), partial)
        mismatch = go_ledger.read(root, second_receipt)
        mismatch["item"] = f"{MORTY.id}/{item.id}"
        with patch.object(go_ledger, "read", return_value=mismatch):
            self.assertEqual(list_page.saved_words_retries(root, root, signed_fields), partial)
        go_ledger.remove(root, second_receipt)
        with redirect_stderr(io.StringIO()) as errors:
            gone = list_page.saved_words_retries(root, root, signed_fields)
            self.assertEqual(list_page.saved_words_retries(root, root, signed_fields), gone)
        self.assertEqual((gone.complete, gone.lost, gone.retries), (True, (second.ask_id,), partial.retries))
        self.assertRegex(errors.getvalue(), rf"\Areview-links List Go {second_receipt}: .*No such file or directory.*\n\Z")
        _ = the_list.close(MORTY.id, closed.id, "The report is complete.", source=MORTY.name)
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "?show=closed")
            row = """document.querySelector('[data-number="2"]')"""
            self.studio_wait(f"Boolean({row}?.getClientRects().length)")
            self.studio_click(f'{row}.querySelector(".list-toggle")')
            retry = f'recordDetails({row})?.querySelector("[data-words-retry] button")'
            self.studio_wait(f"{retry}?.textContent==='Retry words'")
            self.assertIn("Check the totals again.", str(self.studio_evaluate(f'{retry}.closest("li").innerText')))
            self.studio_click(retry)
            self.studio_wait(f"!recordDetails({row})?.querySelector('[data-words-retry]') && !{row}.innerText.includes('Not sent to ')")

    def test_missing_record_keeps_the_open_control(self) -> None:
        item = self.add("Read the request", marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        row, = the_list.list_projections().rows
        (list_records.folder(MORTY.id) / f"{item.id}.md").unlink()
        names = staff_names.StaffNames(staff.snapshot())
        decision, = needs_me_items.decisions(MORTY.id, row.studio.display, names)
        self.assertIsInstance(decision, needs_me_items.MissingQuestionText)
        _, markup, _asks = needs_me_items.render(MORTY.id, row.studio.display, names, NOW, approval=str,
            owner_name=str, text=list_page.item_text_html)
        words = " ".join(re.sub(r"<[^>]+>", " ", markup).split())
        self.assertIn("This item has no question text. Open it to read it. Open Ask a question", words)
        self.assertIn("Waits Not recorded", words)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox checks the List controls.")
    def test_filter_order_approval_retry_and_answer_focus(self) -> None:
        root = self.root / "reviews"
        _ = self.add("Review totals", number=1)
        _ = self.add("Publish report", number=2)
        with patch.object(the_list, "now", return_value=NOW-timedelta(days=4)):
            self.mark(1)
        ask = self.request(2)
        markup = self.render_card_fixture(root, include_counts=False).decode()
        requests: list[bytes] = []

        def save(body: bytes) -> tuple[int, bytes]:
            requests.append(body)
            if len(requests) == 1:
                return 400, b'{"reason":"Save refused."}'
            receipt, state = list_page.save_go(root, root, body.decode(), "192.0.2.2")
            return 200, json.dumps({"go_id": receipt, **(state or {})}).encode()

        probe = r"""<script>
(async()=>{
 const failures=[],send=window.fetch,check=(ok,message)=>{if(!ok) failures.push(message);};
 const shown=node=>node.getClientRects().length>0;
 const until=test=>new Promise((resolve,reject)=>{
  const observer=new MutationObserver(ready);
  const guard=setTimeout(()=>{observer.disconnect();reject(new Error('No update for '+test));},5000);
  function ready(){if(test()){clearTimeout(guard);observer.disconnect();resolve();}}
  observer.observe(document.body,{subtree:true,attributes:true,childList:true});
  ready();
 });
 try{
  const table=document.querySelector('table[aria-label="The List"]');
  const order=()=>[...table.tBodies].filter(shown).map(row=>row.dataset.number).join();
  const sort=document.querySelector('[data-sort="0"]');
  sort.click();
  if(order()==='1,2') sort.click();
  check(order()==='2,1','Sort All by descending number.');
  const original=order(),row=table.querySelector('[data-number="2"]');
  const cell=row.querySelector('[data-wait-cell]'),number=row.querySelector('.list-toggle');
  check(shown(number) && !shown(cell) && shown(table.tHead),'All must show ordinary cells.');
  document.querySelector('#filter-show-needs-me').click();
  check(!shown(number) && shown(cell) && !shown(table.tHead),'Needs me must show wide cells.');
  check(order()==='1,2','Oldest wait first: '+order());
  document.querySelector('#filter-show-all').click();
  check(order()===original && shown(number) && !shown(cell),'All must restore the original order.');
  document.querySelector('#filter-show-needs-me').click();
  const title=cell.querySelector('[data-wait-title]');
  title.click();
  check(recordIsOpen(row),'Open the item with its title.');
  title.click();
  check(!recordIsOpen(row),'Close the item with its title.');
  const form=cell.querySelector('form'),card=row.querySelector('[data-detail] [data-go-form]');
  const fields=node=>new URLSearchParams(new FormData(node)).toString();
  check(form.action===card.action && fields(form)===fields(card),'The two forms must sign the same fields.');
  const button=form.querySelector('button'),alert=cell.querySelector('[role=alert]');
  let sent;
  window.fetch=(path,options)=>{
   if(options?.method!=='POST') return send(path,options);
   if(String(path).endsWith('/confirm')) return Promise.resolve(Response.json({}));
   check(new URL(path,location.href).href===form.action,'Wrong approval path.');
   sent=send('/accounts',options);
   return sent;
  };
  button.click();
  check(!button.isConnected && !recordIsOpen(row),'The press must remove the decision without opening its card.');
  await sent;
  await until(()=>!alert.hidden);
  await until(()=>!row.classList.contains('record-motion-source'));
  check(shown(button) && alert.textContent.includes('Save refused.'),'Restore the approval and its error: '+alert.textContent+' '+shown(button));
  button.click();
  await sent;
  await until(()=>!row.hasAttribute('data-send-held'));
  await until(()=>!row.classList.contains('record-motion-source'));
  check(!shown(row),'A saved approval must leave Needs me.');
  table.querySelector('[data-wait-answer]').click();
  await until(()=>document.querySelector('[data-list-linked-overlay] textarea[name=words]'));
  check(document.activeElement.matches('[data-list-linked-overlay] textarea[name=words]'),'Answer must focus the answer box.');
 }catch(error){failures.push(String(error));}
 await send('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertIn(f'action="{go_ledger.GO_PATH}" data-go-form', markup)
        self.assertEqual(firefox_probe_results(markup.replace("</body>", probe+"</body>").encode(),
                                               window_size=(1300, 1000), post_page=save), [[]])
        self.assertEqual(len(requests), 2)
        self.assertEqual(parse_qs(requests[-1].decode())["ask"], [ask.ask_id])
        saved, = list_records.load(MORTY.id, "L2").asks
        self.assertIs(saved.state, list_records.GoState.GIVEN)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks question controls and the refreshed List.")
    def test_question_focus_and_refresh_under_needs_me(self) -> None:
        _ = self.studio_team_question()
        _ = self.add("Check totals", number=2)
        with patch.object(the_list, "now", return_value=NOW-timedelta(days=4)):
            self.mark(2)
        _ = self.add("Read the notes", number=3, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        _ = self.add("Start the report", number=4)
        _ = the_list.add_ask(MORTY.id, "L4", kind=list_records.AskKind.GO, target=OWNER.id,
                             what="Start the report.", why="The meeting needs it.", config=False,
                             requester=MORTY.id, source=MORTY.name)
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(r"""
 const deadline=message=>new Promise(resolve=>setTimeout(()=>resolve(message),5000));
 const order=()=>[...document.querySelectorAll('.list-table tbody[data-list-item]:not([hidden])')].map(r=>r.dataset.number).join();
 window.firstOrder=order();
 document.querySelector('#filter-show-needs-me').click();
 await paint();
 check(order()!==window.firstOrder,'Needs me orders the waits separately.');
 const stop=()=>document.querySelector('[data-stops-now] [data-go-box-form="go"]');
 await until(stop, deadline('Missing Go request.'));
 const waits=()=>document.querySelector('[data-waits-count]').textContent;
 check(waits()==='3','The heading counts the three wide items once.');
 const go=stop().closest('article'),item=row(1).querySelector('.wait-item');
 const style=node=>{
  const s=getComputedStyle(node);
  return [s.fontSize,s.fontWeight,s.lineHeight,s.padding,node.getBoundingClientRect().height].join();
 };
 for(const selector of ['.stop-controls button.primary','.stop-controls a','.stop-number a']){
  const expected=style(go.querySelector(selector)),actual=style(item.querySelector(selector));
  check(expected===actual,'Different control sizes for '+selector+' '+expected+' vs '+actual);
 }
 const titleHeight=node=>node.querySelector('h2').getBoundingClientRect().height;
 check(titleHeight(go)===titleHeight(item),'Different title space '+titleHeight(go)+' vs '+titleHeight(item));
 row(3).querySelector('[data-wait-open]').click();
 await until(()=>dialog.open,deadline('No dialog.'));
 check(dialog.textContent.includes('Read the notes'),'Open shows the marked item.');
 close();
 item.querySelector('[data-wait-answer]').click();
 await until(()=>dialog.querySelector('[data-studio-question-card] textarea'),deadline('No question field.'));
 check(document.activeElement.matches('[data-studio-question-card] textarea'),'Answer focuses the question field.');
 close();
""")
            _ = self.request(1)
            self.studio_review_check(r"""
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await until(()=>row(1)?.querySelector('[data-wait-cell] [data-go-form]'),
             new Promise(resolve=>setTimeout(()=>resolve('The refresh missed the approval.'),5000)));
 const decisions=row(1).querySelectorAll('.wait-item');
 check(decisions.length===2 && decisions[0].textContent.includes('Approved') &&
  decisions[1].textContent.includes('Which layout should the Review page use?'),'Show the approval before the question.');
 check(document.querySelector('[data-waits-count]').textContent==='3','Two decisions still count as one item.');
 document.querySelector('#filter-show-all').click();
 await paint();
 const order=[...document.querySelectorAll('.list-table tbody[data-list-item]:not([hidden])')].map(r=>r.dataset.number).join();
 check(order===window.firstOrder,'Restore All after the refresh. '+order+' vs '+window.firstOrder);
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the way of a question from its row.")
    def test_question_leaves_needs_me_until_its_answer(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        self.enterContext(patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root / "actions")}))
        _ = self.enterContext(fsync_skipped())
        items = {number: self.add(title, number=number) for number, title in ((1, "Publish the report"), (2, "Start the report"))}
        with patch.object(the_list, "now", return_value=NOW-timedelta(days=1)):
            _ = self.request(1)
            _ = the_list.add_ask(MORTY.id, "L2", kind=list_records.AskKind.GO, target=OWNER.id, what="Start the report.",
                                 why="The meeting needs it.", config=False, requester=MORTY.id, source=MORTY.name)
        helpers = r"""
 window.shown=node=>Boolean(node?.getClientRects().length);
 window.needsMeCount=()=>Number(document.querySelector('#filter-show-needs-me').dataset.filterCount);
 window.place=NUMBER===1 ? ()=>row(1).querySelector('.wait-item') :
  ()=>document.querySelector('[data-stops-now] article:has([data-go-box-form])');
 window.askLink=()=>[...place()?.querySelectorAll('a') ?? []].find(link=>link.textContent==='Ask a question');
 window.askWords=()=>document.querySelector('[data-list-review-dialog]').querySelector('textarea:is([name=words],[name=feedback])');
 window.boxReady=()=>dialog.open && shown(askWords()) && document.activeElement===askWords() &&
  document.querySelector('#list-review-title').offsetHeight>1;
 window.undoButton=()=>document.querySelector('[data-send-undo] button');
 window.sendQuestion=()=>[...dialog.querySelectorAll('button')].find(button=>shown(button) && button.textContent==='Ask question').click();
 document.querySelector('#filter-show-needs-me').click();
"""
        open_box = "askLink().scrollIntoView({block:'center'});window.linkArea=askLink().getBoundingClientRect();window.rowTop=askLink().closest('.wait-item,[data-action]').getBoundingClientRect().top;askLink().click();"
        leaves = r"""
 sendQuestion();
 check(!dialog.open,'The press closes the box.');
 check(!shown(place()),'The press takes the row away.');
 check(needsMeCount()===START-1,'The press changes the count: '+needsMeCount());
"""
        refuse_next_save = r"""
 const send=window.fetch;
 window.fetch=(url,options)=>{
  if(options?.method!=='POST') return send(url,options);
  window.fetch=send;
  return Promise.resolve(Response.json({reason:'Disk full.'},{status:400}));
 };
"""
        # A read that started before the answer can still run. Ask again until the answer shows.
        refresh = r"""
 setInterval(()=>{
  dispatchEvent(new Event('focus'));
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 },500);
"""
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(change_page, "send_to_staff", return_value=None), self.studio_review_server() as origin):
            for number, item in items.items():
                with self.subTest(number=number):
                    _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
                    self.open_studio_review_fixture(origin)
                    self.studio_review_check(helpers.replace("NUMBER", str(number)))
                    start = len(items)
                    # The Go row and its count arrive in a later read.
                    self.studio_wait(f"shown(askLink()) && needsMeCount()==={start}")
                    self.studio_review_check(open_box)
                    self.studio_wait("boxReady()")
                    self.studio_review_check(r"""
 const visible=dialog.innerText.trim().split(/\s*\n\s*/).join();
 check(visible===['Publish the report','Start the report.'][NUMBER-1]+',Cancel,Ask question','Show only the question box: '+visible);
 const area=dialog.getBoundingClientRect();
 const gap=Math.min(Math.abs(area.top-linkArea.bottom),Math.abs(rowTop-area.bottom));
 check(gap<24 && area.height<260,'Show the box at its row: '+JSON.stringify([linkArea,rowTop,area]));
 askWords().value='Which totals?';askWords().dispatchEvent(new Event('input',{bubbles:true}));
 askWords().dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
 check(!dialog.open && shown(place()),'Escape closes the box and keeps the row.');
 check(document.activeElement===askLink(),'Escape returns the focus to the button.');
""".replace("NUMBER", str(number)))
                    self.studio_review_check(open_box)
                    self.studio_wait("boxReady() && askWords().value==='Which totals?'")
                    self.studio_review_check(leaves.replace("START", str(start)))
                    self.studio_wait("undoButton()")
                    self.studio_review_check("undoButton().click();")
                    self.studio_wait(f"shown(place()) && needsMeCount()==={start} && !document.querySelector('[data-send-undo]')")
                    self.assertEqual(list_records.load(MORTY.id, item.id).questions, ())
                    _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
                    self.studio_review_check(open_box)
                    self.studio_wait("boxReady() && askWords().value==='Which totals?'")
                    self.studio_review_check(refuse_next_save + leaves.replace("START", str(start)))
                    self.studio_wait(f"shown(place()) && needsMeCount()==={start} && document.body.innerText.includes('Disk full.')")
                    self.assertEqual(self.studio_evaluate("[document.body.innerText.split('Disk full.').length-1,shown(askWords()),document.sendActive()]"), [1, False, False])
                    self.studio_review_check(open_box)
                    self.studio_wait("boxReady() && askWords().value==='Which totals?'")
                    self.studio_review_check(leaves.replace("START", str(start)))
                    self.studio_wait("!document.sendActive() && !document.querySelector('[data-send-undo]')")
                    asked, = list_records.load(MORTY.id, item.id).questions
                    self.assertEqual((asked.words, asked.answer), ("Which totals?", None))
                    self.assertEqual(len(the_list.open_asks(list_records.load(MORTY.id, item.id))), 1)
                    self.open_studio_review_fixture(origin)
                    self.studio_review_check(helpers.replace("NUMBER", str(number)))
                    self.assertEqual(self.studio_evaluate("[needsMeCount(),shown(place())]"), [start-1, False])
                    self.answer_studio_question(item)
                    self.studio_review_check(refresh)
                    self.studio_wait(f"shown(place()) && needsMeCount()==={start}")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome replaces the detail under the question box.")
    def test_question_box_keeps_its_words_when_the_current_detail_replaces_a_copy(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        _ = self.enterContext(fsync_skipped())
        helpers = r"""
 window.place=()=>row(NUMBER).querySelector('.wait-item');
 window.askLink=()=>[...place()?.querySelectorAll('a') ?? []].find(link=>link.textContent==='Ask a question');
 window.box=()=>dialog.querySelector('textarea[data-ask-keep]');
 window.old=()=>dialog.querySelector('[data-old-detail]');
 window.posts=0;
 const read=window.fetch.bind(window),query=url=>new URL(url,location.href).searchParams;
 const released=new Promise(resolve=>{window.release=resolve;});
 window.fetch=async(url,options)=>{
  if(options?.method==='POST' && url===location.pathname) posts++;
  if(query(url).get('detail')!=='1' || query(url).has('copy')) return read(url,options);
  await released;
  return read(url,options);
 };
 document.querySelector('#filter-show-needs-me').click();
"""
        question = self.studio_team_question()
        _ = self.add("Publish the report", number=2)
        _ = self.request(2)
        items = {2: "words", question.number: "feedback"}
        self.assertEqual(question.number, 1)
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(change_page, "send_to_staff", return_value=None), self.studio_review_server() as origin):
            for number, field in items.items():
                with self.subTest(field=field):
                    self.open_studio_review_fixture(origin)
                    self.studio_review_check(f"await openRow(row({number}));")
                    if field == "words":
                        _ = the_list.update(MORTY.id, "L2", {"next_step": "The second step."}, source="morty")
                    self.open_studio_review_fixture(origin)
                    self.studio_review_check(helpers.replace("NUMBER", str(number)))
                    self.studio_wait("askLink()?.getClientRects().length")
                    self.studio_review_check("askLink().click();")
                    self.studio_wait(f"old() && box()?.name==='{field}' && document.activeElement===box()")
                    self.studio_review_check(r"""
 window.first=box();
 first.value='Which totals?';first.dispatchEvent(new Event('input',{bubbles:true}));first.setSelectionRange(5,5);
""")
                    if field == "feedback":
                        # An answer from a different device takes the question card away.
                        self.file_team_answer(question)
                    self.studio_review_check("release();")
                    self.studio_wait("!old() && box() && box()!==first && document.activeElement===box()")
                    self.assertEqual(self.studio_evaluate(
                        "[box().name,box().value,box().selectionStart,box().selectionEnd,document.querySelector('[data-list-review-dialog]').dataset.askBox]"),
                        ["words", "Which totals?", 5, 5, "ready"])
                    self.studio_review_check(r"""
 dialog.querySelector('button[data-ask-keep]').click();
 check(!dialog.open,'The press closes the box.');
""")
                    self.studio_wait("!document.sendActive() && !document.querySelector('[data-send-undo]')")
                    self.assertEqual(self.studio_evaluate("posts"), 1)
            for identity in ("L2", question.id):
                self.assertEqual([asked.words for asked in list_records.load(MORTY.id, identity).questions], ["Which totals?"])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome opens the item again from the same page text.")
    def test_two_questions_from_the_same_page_text_both_save(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        _ = self.enterContext(fsync_skipped())
        questions = ["Which report?", "Which totals?"]
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(change_page, "send_to_staff", return_value=None), self.studio_review_server() as origin):
            item = self.add("Publish the report", number=1)
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const read=window.fetch.bind(window);
 window.posts=0;
 // Each new form has the number and the token of the first form.
 const first={};
 window.fetch=async(url,options)=>{
  if(options?.method==='POST' && url===location.pathname) posts++;
  const response=await read(url,options);
  if(![200,202].includes(response.status)) return response;
  const text=(await response.text()).replace(/(name=\\?"(request|token)\\?" value=\\?")([^"\\]*)/g,(_,start,name,value)=>start+(first[name]??=value));
  return new Response(text,{status:response.status,headers:response.headers});
 };
""")
            for sent, words in enumerate(questions, start=1):
                with self.subTest(words=words):
                    self.studio_review_check(f"""
 await openRow(row(1));
 const form=document.querySelector('[data-feedback-form]:has(button[value="question"])');
 form.elements.words.value='{words}';form.elements.words.dispatchEvent(new Event('input',{{bubbles:true}}));
 // The button stays disabled until the page completes the send before it.
 const ask=()=>document.querySelector('[data-feedback-form] button[value="question"]:enabled');await until(ask);ask().click();
""")
                    self.studio_wait(f"posts>={sent} && !document.sendActive() && !document.querySelector('[data-send-undo],[data-feedback-form][data-sending]')")
            self.assertEqual([asked.words for asked in list_records.load(MORTY.id, item.id).questions], questions)
            self.assertEqual(self.studio_evaluate("posts"), len(questions))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_go_changes_the_count_at_the_press_in_all(self) -> None:
        _ = self.add("Report 1", number=1)
        _ = self.request(1)
        _ = self.request(1)
        self.browser_action_sequence(r"""
 const count=()=>document.querySelector('#filter-show-needs-me').dataset.filterCount;
 const buttons=()=>[...row.querySelectorAll('[data-go-form] button[type=submit]')].filter(button=>button.isConnected);
 const asks=()=>[...new Set(buttons().map(button=>button.form.elements.ask.value))];
 const press=ask=>{
  buttons().find(button=>button.form.elements.ask.value===ask).click();
  return finishPost;
 };
 show('all');
 const [first,second]=asks(),one=press(first);
 check(!row.hidden && count()==='1','The item stays in Needs me for its second request.');
 const two=press(second);
 check(!row.hidden && count()==='0','The last Go changes the count at the press.');
 one({needs_me:'true',open_ask:'true'});await flush();
 check(count()==='0','The reply of the first Go does not return the count.');
 two({reason:'Disk full.'});
 await waitForAction(()=>asks().length===1);
 check(count()==='1' && row.innerText.includes('Disk full.'),'A refused Go returns the count with the reason.');
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_go_in_the_item_window_keeps_the_new_count(self) -> None:
        source = self.add("Open the related item", number=1)
        report = self.add("Report 2", number=2)
        _ = self.request(2)
        _ = the_list.update(MORTY.id, report.id, {"marks": frozenset({list_records.ItemMark.PAUSED,
                                                                     list_records.ItemMark.NEEDS_ME})}, source="morty")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (2,)}, source="morty")
        self.browser_action_sequence(r"""
 const count=()=>document.querySelector('#filter-show-needs-me').dataset.filterCount;
 const overlay=document.querySelector('[data-list-linked-overlay]');
 show('all');
 await waitForAction(()=>recordDetails(row).querySelector('[data-list-linked-card]'));
 recordDetails(row).querySelector('[data-list-linked-card]').click();
 await waitForAction(()=>overlay.querySelector('[data-feedback-form]'));
 const box=overlay.querySelector('[data-feedback-form]');
 box.requestSubmit(box.querySelector('[value="unpause"]'));
 finishPost({item_state:'Working',item_marks:'["Needs me"]',needs_me:'true',open_ask:'true',unread:'false'});
 await waitForAction(()=>!box.dataset.sending);
 check(count()==='1','The item waits for the Go.');
 overlay.querySelector('[data-go-form] button[type=submit]').click();
 check(requests.length===2 && count()==='0','The Go in the window changes the count at the press: '+count());
 finishPost({needs_me:'false',open_ask:'false'});
 await flush();
 check(count()==='0','The saved Go keeps the count.');
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks simultaneous approvals.")
    def test_approval_forms_share_pending_and_saved_answers(self) -> None:
        for number in range(1, 4):
            _ = self.add(f"Report {number}", number=number)
            with patch.object(the_list, "now", return_value=NOW-timedelta(days=number)):
                _ = self.request(number)
        _ = self.request(1)
        self.mark(3)
        self.browser_action_sequence(r"""
 show('needs-me');
 const wide=()=>[...row.querySelectorAll('.wait-item [data-go-form] button')];
 const card=()=>[...recordDetails(row).querySelectorAll('[data-go-form] button')];
 const usable=button=>button.isConnected && !button.disabled && !button.closest('[hidden]');
 const visible=node=>Boolean(node?.getClientRects().length);
 const words=form.elements.words;
 words.value='Keep this draft.';words.dispatchEvent(new Event('input'));
 const first=wide()[0],copy=card()[0];
 first.click();
 check(requests.at(-1).get('words')==='Keep this draft.','Send the open card words from the row.');
 check(!usable(copy),'The card cannot send a pending wide approval.');
 finishPost({reason:'Try again.'});await flush();
 check(usable(first) && usable(copy),'Both forms return after refusal.');
 copy.click();
 check(!usable(first),'The wide row cannot send a pending card approval.');
 check(requests.at(-1).get('words')==='Keep this draft.','Send the visible words from the card.');
 finishPost({reason:'Card refused.'});await flush();
 check(usable(first) && usable(copy),'Both forms return after the card refusal.');
 row.querySelector('[data-wait-title]').click();await flush();
 first.click();
 check(!requests.at(-1).get('words'),'The wide row must not send the hidden draft.');
 const accept=finishPost;
 const last=wide().at(-1);
 last.click();
 const refuse=finishPost;
 accept({open_ask:'true',needs_me:'true'});await flush();
 refuse({reason:'Second refused.'});await flush();
 check(visible(last) && last.closest('article').innerText.includes('Second refused.'),'Show the second refusal.');
 check(!usable(first) && !usable(copy),'The saved approval stays unavailable.');
 row.querySelector('[data-wait-title]').click();await flush();
 check(recordDetails(row).querySelector('textarea[name=words]').value==='Keep this draft.','Keep the closed draft.');
 // A row with unsent words stays in each filter.
 const kept=recordDetails(row).querySelector('textarea[name=words]');
 kept.value='';kept.dispatchEvent(new Event('input'));
 row.querySelector('[data-wait-title]').click();await flush();
 last.click();show('parked');
 finishPost({reason:'Choice expired.'});await flush();
 const failuresAbove=()=>[...document.querySelectorAll('.go-failure[role=alert]')].filter(line=>!line.closest('[data-list]'));
 check(row.hidden && failuresAbove().some(line=>line.innerText.includes('Choice expired.') && line.innerText.includes('(item 1)')),
  'Show the failure above the filtered list.');
 show('all');await flush();
 check(!failuresAbove().length,'Move the failure back to the visible row.');
 check(document.body.innerText.includes('Choice expired.'),'Show the refusal after All.');
 last.click();
 finishPost({status:200,state:'saved',kept:true,applied:false,action:'Approved',reason:'This ask is no longer open.'});await flush();
 check(row.innerText.includes('Your Approved was not applied. This ask is no longer open.') && !visible(last),
  'The row says that the approval was not applied.');
 show('needs-me');
 const oldest=document.querySelector('[data-number="3"] .wait-item button[type=submit]');
 oldest.focus();oldest.click();
 finishPost({needs_me:'false',open_ask:'false'});await flush();
 check(document.querySelector('[data-number="3"]').hidden,'The approval that clears the mark removes the sentence.');
 check(document.activeElement===document.querySelector('[data-number="2"] [data-wait-title]'),'Focus the next oldest wait.');
 const second=document.querySelector('[data-number="2"]');
 const next=new DOMParser().parseFromString(listSnapshot(),'text/html');
 next.querySelector('[data-number="2"]').remove();
 refreshMarkup=studioFixtureMarkup(next.documentElement);
 second.querySelector('.wait-item button[type=submit]').click();
 finishPost({detail_unavailable:true,delivery:'second'});await flush();
 finishPost({words_receipt:true,words_delivery:'failed',send_failure:'Agent offline.'});await flush();
 check(failuresAbove().some(line=>line.innerText==='Not sent: Agent offline. (item 2)'),'Keep a saved approval failure.');
 check(second.hidden && !visible(second.querySelector('.list-toggle')),'A saved approval without detail leaves Needs me.');
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();await flush();
 check(!document.querySelector('tbody[data-number="2"]') &&
  failuresAbove().filter(line=>line.innerText.includes('(item 2)')).length===1,'Keep one failure after removal.');
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the notice in the item dialog.")
    def test_item_dialog_shows_only_the_last_refusal_of_an_open_card(self) -> None:
        _ = self.add("Review totals", number=1)
        _ = self.request(1)
        self.mark(1)
        self.browser_action_sequence(r"""
 show('needs-me');
 const refuse=async(detail,reason)=>{
  detail.querySelector('[data-ask] [data-go-form] button').click();
  finishPost({reason});await flush();
  return [...detail.querySelectorAll('.go-failure,[data-answer-notice]')].map(line=>line.textContent).join(' | ');
 };
 const first=await refuse(recordDetails(row),'First refusal.');
 check(recordIsOpen(row) && first==='Not sent: First refusal.','The open card does not show the first refusal. It shows: '+first);
 row.querySelector('[data-wait-answer]').click();await flush();
 const last=await refuse(document.querySelector('[data-list-linked-overlay]'),'Second refusal.');
 check(last==='Not sent: Second refusal.','The dialog does not show only the second refusal. It shows: '+last);
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the notice in the item.")
    def test_item_shows_only_the_reason_of_an_unproved_go(self) -> None:
        _ = self.add("Review totals", number=1)
        _ = self.request(1)
        self.browser_action_sequence(r"""
 const detail=recordDetails(row);
 detail.querySelector('[data-ask] [data-go-form] button').click();
 // Another page confirmed this press, and no fact proves the save.
 finishPost({hold_state:'confirmed',headers:{'X-Send-Hold-Outcome':'confirmed'}});await flush();
 const shown=[...detail.querySelectorAll('.go-failure,[data-answer-notice]')].map(line=>line.textContent).join(' | ');
 check(shown===UNCONFIRMED_SAVE,'The item does not show only the reason. It shows: '+shown);
""".replace("UNCONFIRMED_SAVE", json.dumps(page_frame.UNCONFIRMED_SAVE)), add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the order and the visible controls.")
    def test_waiting_search_order_and_focus(self) -> None:
        for number in range(1, 25):
            _ = self.add(f"Report {number}", number=number)
            with patch.object(the_list, "now", return_value=NOW-timedelta(days=number)):
                self.mark(number)
        self.browser_action_sequence(r"""
 show('needs-me');
 form.elements.words.focus();
 form.elements.words.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
 await flush();
 check(document.activeElement===row.querySelector('[data-wait-title]'),'Escape must focus the visible title.');
 const table=row.parentElement,search=document.getElementById('list-search');
 const change=value=>{
  search.value=value;search.dispatchEvent(new CustomEvent('filterchange',{detail:value}));
 };
 scrollTo(0,0);await flush();
 const observer=new MutationObserver(()=>{});
 observer.observe(table,{childList:true});
 change('Report');
 check(!observer.takeRecords().some(record=>[...record.removedNodes].some(node=>node.matches?.('tbody'))),
       'Do not move rows for the same matches.');
 observer.disconnect();
 const first=table.querySelector('tbody:not([hidden])');
 check(first.dataset.number==='24' && first.querySelector('[data-wait-title] mark')?.textContent==='Report',
       'Mark the first visible title.');
 change('#24');
 check(first.querySelector('.stop-number mark')?.textContent.includes('24'),'Mark the visible number.');
 change('');
 for(const selector of ['[data-wait-title]','[data-wait-answer]']){
  const current=()=>document.querySelector('[data-number="2"] '+selector);
  const previous=current();
  previous.focus();
  refreshMarkup=listSnapshot();
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();await flush();
  check(previous!==current() && document.activeElement===current(),'Refresh must restore '+selector);
 }
""", add_item=False, reduced_motion=True, window_size=(1200, 640))
