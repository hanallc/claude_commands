"""The List keeps the complete record when an older action changes it."""

import io
import json
import unittest
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import cast, override
from uuid import uuid4
from zoneinfo import ZoneInfo

from scripts.production import list_records as records
from scripts.production import list_settings as settings
from scripts.production import change_routing, delivery_state, list_exchange, queue_order, record_store, repeat_rule
from scripts.production import staff, test_the_list, the_list, workflow
from scripts.production.staff_rows_test_support import OTHER, OWNER, RUNNER
from scripts.production.test_the_list import BOB, MORTY, START
from scripts.review_links import answer_sources, decision_items, list_page, review_events, review_items, review_page, staff_names
from scripts.review_links.validation_log import ValidationLogStart

KEEPER = MORTY.id
FUTURE = START + timedelta(days=1)
PAGE = records.PAGE_SOURCE
HEADERS = (("z_future", "Keep 🐈"), ("a_future", ""))
SECTIONS = (("Notes", "First.\n\n## Log\n\nInside."), ("Appendix", "π\n"))
LOG = record_store.section("Log")


def format_record(base: record_store.RecordText) -> record_store.RecordText:
    """Add the complete format to an ordinary record on a copy of the List."""
    time = START.isoformat()
    design = {"value": "started", "run": "run-1", "started": time}
    changes = {"part_of": 9001, "design": design, "working_count": 3, "not_before": FUTURE.isoformat()}
    fields = dict(base.fields, part_of="9001", design=json.dumps(design), working_count="3",
                  not_before=FUTURE.isoformat(), report=json.dumps(["Change", "sdlc/C7", "Check the scroll."]),
                  later_reports=json.dumps([["Bug", "sdlc/B2", "Check the width.", "scope"],
                                            ["Validation", "sdlc/V2", "Read the log.", 2]]),
                  proofs=json.dumps([{"id": "p1", "time": time, "source": "morty", "words": "It works.", "link": "", "future": {"x": [None, 3]}},
                                     {"id": "p2", "time": time, "source": "nate", "words": "I saw it.", "link": "C7"}]),
                  sections=json.dumps([(name, len(text)) for name, text in SECTIONS]))
    fields.update(HEADERS)
    events: list[dict[str, object]] = [
        {"action": "Updated", "fields": {"design": {"value": value, "future": [2]}}}
        for value in ("needed", "ready", "skipped")]
    events.extend([
        {"action": "Updated", "fields": {"part_of": None, "design": None, "working_count": None, "not_before": time}},
        {"action": "Updated", "fields": {**changes, "future": [1, {"why": None}]}, "extra": {"title": "old"}},
        {"action": "Step started", "event_id": "e1", "working_count": 3, "tool": "codex", "worker": "test",
         "step": "testing", "started": time},
        {"action": "Not before passed", "not_before": time},
        {"action": "Queue done", "row": "used"},
        {"action": "Plan approved", "revision": "r1", "button": "Work on now"},
        {"action": "Plan approved", "revision": "r2", "button": "Add to queue"},
        {"action": "Future action", "data": [True, {"x": 2}]},
        {"future_shape": {"text": "private entry"}},
    ])
    body, _, log = base.body.rpartition(LOG)
    body += "".join(record_store.section(name) + text for name, text in SECTIONS)
    lines = ["- " + json.dumps({"time": time, "source": "morty", **event}) for event in events]
    return record_store.RecordText(fields, body + LOG + log + "\n" + "\n".join(lines))


class ListFormatTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()
        self.store: record_store.NumberedRecords = records.item_store(KEEPER)
        self.originals: dict[str, record_store.RecordText] = {}

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def test_old_record(self) -> None:
        item = self.fixture.add(changes={"unit": OWNER.name, "item_type": records.ItemType.BUG})
        expected = f'''---
id: "L1"
number: "1"
title: "Deliver the page"
owner: "{RUNNER.id}"
producer: "{KEEPER}"
unit: "{OWNER.name}"
state: "New"
next_check: ""
eta: "Not asked"
eta_kind: "time or status"
unread_since: "2026-11-16T18:00:00+00:00"
parked_until: ""
blocked_by: "[]"
related_to: "[]"
reviews: "[]"
tags: "[]"
marks: "[]"
requested_by: "nate"
opened: "2026-11-16T18:00:00+00:00"
updated: "2026-11-16T18:00:00+00:00"
closed: ""
closing_words: ""
item_type: "Bug"
next_step_length: "0"
latest_status_length: "0"
evidence_length: "0"
done_when_length: "0"
---

## Next step



## Latest status



## Evidence



## Done when



## Log

- {{"time": "2026-11-16T18:00:00+00:00", "source": "nate", "action": "Added", "fields": {{"title": "Deliver the page", "owner": "{RUNNER.id}", "producer": "{KEEPER}", "state": "New", "eta": {{"value": "Not asked", "kind": "time or status"}}, "next_step": "", "latest_status": "", "requested_by": "nate", "unit": "{OWNER.name}", "item_type": "Bug"}}}}'''
        self.assertEqual(self.store.path(item.id).read_bytes(), expected.encode())
        the_list.save_item(self.store, records.load(KEEPER, item.id))
        self.assertEqual(self.store.path(item.id).read_bytes(), expected.encode())

    def assert_preserved(self, identity: str, original: record_store.RecordText) -> None:
        saved = self.store.read(identity)
        loaded = records.load(KEEPER, identity)
        self.assertEqual(loaded.unknown_fields, HEADERS)
        self.assertEqual(loaded.unknown_sections, SECTIONS)
        header = self.store.text(identity).split("\n---\n", 1)[0]
        names = [line.partition(":")[0] for line in header.splitlines()[1:]]
        self.assertEqual(len(names), len(set(names)))
        for key in ("part_of", "working_count", "not_before", "z_future", "a_future"):
            self.assertEqual(saved.fields[key], original.fields[key], key)
        for key in ("design", "report", "later_reports", "proofs", "sections"):
            self.assertEqual(json.loads(saved.fields[key]), json.loads(original.fields[key]), key)
        body, separator, log = saved.body.rpartition(LOG)
        self.assertEqual(separator, LOG)
        self.assertTrue(body.endswith("".join(record_store.section(name) + text for name, text in SECTIONS)))
        expected = original.body.rpartition(LOG)[2].splitlines()
        self.assertEqual([json.loads(line[2:]) for line in log.splitlines()[:len(expected)]],
                         [json.loads(line[2:]) for line in expected])

    @contextmanager
    def action(self, name: str, item: records.ListItem) -> Generator[None]:
        with self.subTest(action=name):
            if item.id not in self.originals:
                self.originals[item.id] = format_record(self.store.read(item.id))
                self.store.write(item.id, *self.originals[item.id])
            original = self.originals[item.id]
            before = self.store.path(item.id).read_bytes()
            start = len(records.load(KEEPER, item.id).log)
            yield
            self.assertNotEqual(self.store.path(item.id).read_bytes(), before)
            if name in ("owner", "move owner", the_list.WorkItemKind.TASK):
                original.fields["design"] = json.dumps({"value": "needed"})
                changes = records.load(KEEPER, item.id).log[start:]
                self.assertEqual([entry.what.fields.get("design") for entry in changes
                                  if isinstance(entry.what, records.FieldChange) and "owner" in entry.what.fields],
                                 [records.DesignNeeded()])
            self.assert_preserved(item.id, original)

    def test_fields(self) -> None:
        other = self.fixture.add("Other")
        updates: list[the_list.ItemChanges] = [
            {"title": "Read the page"}, {"owner": OTHER.id}, {"producer": BOB.id}, {"unit": OWNER.name},
            {"marks": frozenset({records.ItemMark.PAUSED})}, {"next_check": FUTURE},
            {"blocked_by": (records.ItemDependency(other.number, the_list.AFTER_CONDITION),)},
            {"related_to": (other.number,)}, {"requested_by": RUNNER.id}, {"next_step": "Read it."},
            {"latest_status": "It works."}, {"evidence": "I read the page."}, {"done_when": "It opens."},
            {"schedule": records.ScheduledRun(FUTURE, "Read it."), "state": records.ItemState.SCHEDULED},
            {"item_type": records.ItemType.BUG},
            {"needs_me_sentence": "Choose a color.", "marks": frozenset({records.ItemMark.NEEDS_ME})},
            {"description": "A new page."}, {"work_group": "pages"}, {"start_delay_hours": 2},
            {"eta": FUTURE}, {"state": records.ItemState.WORKING}, {"tags": (records.Tag("pages"),)},
        ]
        for changes in updates:
            item = self.fixture.add()
            with self.action(next(iter(changes)), item):
                _ = the_list.update(KEEPER, item.id, changes, source="morty")

    def test_actions(self) -> None:
        item = self.fixture.add()
        keys = KEEPER, item.id
        other = self.fixture.add("Other")
        _ = the_list.queue_item(KEEPER, other.id, top=False, source="morty")
        with self.action("queue", item):
            _ = the_list.queue_item(*keys, top=False, source="morty")
        the_list.move_before(*keys, other.id)
        self.assertEqual(queue_order.read(RUNNER.id), (item.id, other.id))
        self.assert_preserved(item.id, self.originals[item.id])
        with self.action("start", item):
            _ = the_list.start_item(*keys, {"eta": FUTURE, "work_group": "pages"}, source="morty")
        with self.action("park", item):
            _ = the_list.park(*keys, records.ParkUntilDelivered.DELIVERED, source=PAGE,
                              notice=the_list.PageItemNotice("park1", "Park it.", "park"))
        with self.action("unpark", item):
            _ = the_list.unpark(*keys, source=PAGE, notice=the_list.PageItemNotice("unpark1", "Resume.", "unpark"))
        with self.action("add tag", item):
            _ = the_list.add_tag(*keys, records.Tag("pages"), source=PAGE)
        with self.action("remove tag", item):
            _ = the_list.remove_tag(*keys, records.Tag("pages"), source=PAGE)
        with self.action("link", item):
            _ = the_list.link(*keys, ("card-1",), source="morty")
        with self.action("unlink", item):
            _ = the_list.unlink(*keys, ("card-1",), source="morty")
        with self.action("refresh", item):
            _ = the_list.refresh_evidence(*keys, "The page opens.")
        with self.action("move owner", item):
            self.assertTrue(the_list.move_owner(*keys, RUNNER.id, OTHER.id, source="morty"))
        with self.action("move producer", item):
            _ = the_list.move_open_producer(*keys, KEEPER, BOB.id, source="morty")
        with self.action("remove", item):
            _ = the_list.close(*keys, "Done.", source=PAGE, notice=the_list.PageItemNotice("close1", "Done.", "remove"))
        with self.action("reopen", item):
            _ = the_list.reopen(*keys, source="morty")

    def test_page(self) -> None:
        item = self.fixture.add(changes={"marks": frozenset({records.ItemMark.PAUSED})})
        keys = KEEPER, item.id
        with self.action("mark read after a page action", item):
            _ = the_list.mark_read_after_action(*keys, records.load(*keys))
        with self.action("unpause", item):
            _ = the_list.unpause_item(*keys, "resume")
        with self.action("title", item):
            _ = the_list.save_title(*keys, "title", item.title, "Check the page")
        with self.action("description", item):
            _ = the_list.save_description(*keys, "description", the_list.item_description(records.load(*keys)),
                                          "Check the new page.")
        with self.action("tell", item):
            _ = the_list.save_feedback(*keys, records.PageFeedback("tell1", "Check the title."))
        with self.action("image", item):
            _ = the_list.save_image_answer(*keys, "review:" + "a" * 64, "Image 000000000001 approved.",
                                           image_id="000000000001", approved=True)
        with self.action("priority", item):
            _ = the_list.save_priority_words(*keys, "priority", "Check this first.")
        with self.action("clear priority", item):
            _ = the_list.clear_top_priority(*keys, user_words="Check the other page first.")

    def test_messages(self) -> None:
        item = self.fixture.add()
        keys = KEEPER, item.id
        with self.action("ask", item):
            first = the_list.save_message(*keys, sender=list_exchange.Nate.USER, action=list_exchange.ConversationAction.ASK,
                                          words="What changed?", request="first", recipient=RUNNER.id, notify=True)
            assert first is not None
        with self.action("answer", item):
            _ = the_list.save_message(*keys, sender=RUNNER.id, action=list_exchange.ConversationAction.REPLY,
                                      words="The title changed.", request="reply", reply_to=first.message.id)
        with self.action("mark read", item):
            _ = the_list.mark_read(*keys, source=PAGE, page_request=records.PageRequest("read1", "read", "Read"))

    def test_go(self) -> None:
        item = self.fixture.add()
        with self.action("request Go", item):
            ask = self.fixture.open_go_request(item)
        keys = KEEPER, item.id, ask.ask_id
        go = uuid4().hex
        with self.action("Go", item):
            _ = the_list.give_go(*keys, go, source="nate")
        with self.action("undo Go", item):
            _ = the_list.undo_go(*keys, go, source="nate")
        with self.action("No", item):
            _ = the_list.close_go_no(*keys, source="nate")

    def test_delivery(self) -> None:
        item = self.fixture.add(changes={"item_type": records.ItemType.BUG, "state": records.ItemState.WORKING})
        keys = KEEPER, item.id
        for result in ("command", records.ReportVerdict.NOT_FIXED, records.ReportVerdict.WORKS):
            with self.action("deliver", item):
                facts = the_list.DeliveryFacts("Read it.", "Studio.", "It opens.")
                previous = records.load(*keys).proofs
                _ = the_list.deliver(*keys, facts, source="morty")
                proofs = records.load(*keys).proofs
                self.assertEqual(proofs[:-1], previous)
                proof = proofs[-1]
                self.assertNotIn(proof.id, {old.id for old in previous})
                self.assertEqual(proof, records.ListProof(proof.id, START, "morty", facts.proof, ""))
                fields = self.originals[item.id].fields
                expected = cast(list[object], json.loads(fields["proofs"]))
                expected.append({"id": proof.id, "time": START.isoformat(), "source": "morty",
                                 "words": facts.proof, "link": ""})
                fields["proofs"] = json.dumps(expected)
                with self.assertRaises(records.ListError) as repeated:
                    _ = the_list.deliver(*keys, facts, source="morty")
                self.assertEqual(str(repeated.exception), the_list.FIXED_DELIVERY)
                self.assertEqual(records.load(*keys).proofs, proofs)
            with self.action(result, item):
                if isinstance(result, records.ReportVerdict):
                    _ = the_list.check_report(*keys, result, "I checked the page.", request=uuid4().hex,
                                              revision=records.load(*keys).repair_revision)
                else:
                    _ = the_list.not_fixed(*keys, "The title is wrong.", "Try again.", source="morty")

    def test_failed_verdicts(self) -> None:
        item = self.fixture.add()
        first = records.ListReport(records.ReportKind.CHANGE, "runner/C1", "Check the margin.")
        second = records.ListReport(records.ReportKind.CHANGE, "runner/C2", "Check the title.")
        destination = the_list.file_change_verdict_report(item.id, first.evidence_key, first.words, title=item.title)
        for words in (second.words, "The title is still wrong."):
            self.assertEqual(the_list.file_change_verdict_report(item.id, second.evidence_key, words, title=item.title),
                             destination)
            saved = records.load(KEEPER, item.id)
            self.assertEqual(saved.report, first)
            self.assertEqual(saved.later_reports, (replace(second, words=words),))
        saved = records.load(KEEPER, item.id)
        for report, history in ((first, [first.words]), (second, [second.words, "The title is still wrong."])):
            self.assertEqual([event.words for event in records.change_verdicts(saved, report.evidence_key)], history)
            self.assertEqual(the_list.moved_report_candidate(KEEPER, report.evidence_key), destination)

    def test_later_report_update(self) -> None:
        item = self.fixture.add()
        self.store.write(item.id, *format_record(self.store.read(item.id)))
        before = records.load(KEEPER, item.id)
        bug, validation = before.later_reports
        changed = replace(bug, words="Read the width again.")
        destination = the_list.file_report(KEEPER, changed, item.title, owner=item.owner, producer=item.producer,
                                           unit=item.unit, source="morty", retry=the_list.ReportRetry.UPDATE)
        self.assertEqual(destination.number, item.number)
        after = records.load(KEEPER, item.id)
        self.assertEqual(after.report, before.report)
        self.assertEqual(after.later_reports, (changed, validation))
        self.assertEqual(after.proofs, before.proofs)
        self.assertTrue(the_list.has_legacy_bug_report("old/B2", "scope"))
        self.assertNotEqual(list_page.review_version(before), list_page.review_version(after))
        self.assertNotIn(changed.words, list_page.review_version(after))
        for report in records.item_reports(after):
            the_list.verify_report_destination(destination, report)
        zone = ZoneInfo("America/New_York")
        keys = ("sdlc/C7", "sdlc/B2", "scope", "sdlc/V2")
        wanted = answer_sources.ReviewHandoffKeys({key: key for key in keys}, {key: (key,) for key in keys})
        matched = wanted.read(None, zone, the_list.ReviewHandoffIndex(zone))
        for key in keys:
            row, = matched[key].reports
            self.assertEqual(row.destination, destination)
            self.assertEqual([report.words for report in records.item_reports(row.item)], ["-", "-", "-"])

    def test_scoped_links(self) -> None:
        item = self.fixture.add()
        first = records.ListReport(records.ReportKind.BUG, "investigation/I2", "First.", "shared")
        second = replace(first, evidence_key="investigation/I3", words="Second.")
        third = replace(first, evidence_key="investigation/I4", submission_scope="other", original_evidence_key="I1")
        item = replace(item, reviews=("runner/C1", first.evidence_key), report=first)
        self.assertEqual(review_page.review_detail_keys(item), item.reviews)
        item = replace(item, later_reports=(second, third))
        self.assertEqual(records.report_with_key(item, second.evidence_key, "shared"), second)
        self.assertEqual(records.report_with_key(item, "missing", "shared"), first)
        self.assertEqual(review_page.review_detail_keys(item), (*item.reviews, second.evidence_key, third.evidence_key))
        keys = review_page.ListReviewKeys.for_items((item,))
        self.assertEqual(keys.open, {"runner/C1", review_page.ListReportReview("investigation/I2", "shared"),
                                     review_page.ListReportReview("investigation/I3", "shared"),
                                     review_page.ListReportReview("investigation/I4", "other")})
        links = review_page.saved_item_links([the_list.ListReviewRow(KEEPER, item, "")], ())
        for key in ("I1", "investigation/I3", "investigation/I4", "shared", "other"):
            self.assertEqual(links[key], links["runner/C1"])

    def test_closed_later_proposals(self) -> None:
        item = self.fixture.add()
        first = records.ListReport(records.ReportKind.BUG, "B1", "Check the page.")
        proposals: list[records.ListReport] = []
        for name in ("left", "right"):
            path = self.fixture.root / f"{name}.md"
            _ = path.write_text("---\nstatus: closed\n---\n")
            proposals.append(records.ListReport(records.ReportKind.PROPOSAL, f"proposal/{path}", name))
        the_list.save_item(self.store, replace(item, report=first, later_reports=tuple(proposals)))
        destination, = decision_items.closed_proposals(set())
        self.assertEqual(destination[0].number, item.number)
        self.assertEqual(decision_items.closed_proposals({report.evidence_key for report in proposals}), [])

    def test_linked_failure_history(self) -> None:
        for case in ("ordinary", "append", "elsewhere", "empty", "first", "later"):
            with self.subTest(case=case):
                item = self.fixture.add()
                key = f"runner/C{item.number}"
                first = records.ListReport(records.ReportKind.BUG, "bug/" + item.id, "First.")
                linked = records.ListReport(records.ReportKind.CHANGE, key, "Check the title.")
                if case == "elsewhere":
                    other = self.fixture.add()
                    the_list.save_item(self.store, replace(other, report=first, later_reports=(linked,)))
                earlier = replace(linked, words="Earlier.", original_evidence_key=f"old/C{item.number}")
                expected = (linked,) if case == "append" else ()
                if case == "first":
                    item = replace(item, report=earlier)
                elif case == "later":
                    item = replace(item, report=first, later_reports=(earlier,))
                    expected = (replace(earlier, words=linked.words),)
                elif case != "ordinary":
                    item = replace(item, report=first)
                the_list.save_item(self.store, replace(item, reviews=(key,)))
                words = "" if case == "empty" else linked.words
                for attempt in ("list-first", "list-first", "list-second"):
                    the_list.apply_linked_change_fault(KEEPER, item.id, key, attempt, words)
                saved = records.load(KEEPER, item.id)
                self.assertEqual(saved.report, item.report)
                self.assertEqual(saved.later_reports, expected)
                self.assertEqual([event.words for event in records.change_verdicts(saved, key)], [words, words] if words else [])

    def test_delivery_with_a_used_proof_id(self) -> None:
        item = self.fixture.add(changes={"state": records.ItemState.WORKING})
        old = records.ListProof(f"{item.id}/delivery/{len(item.log)}", START, "morty", "Earlier.", "")
        the_list.save_item(self.store, replace(item, proofs=(old,)))
        _ = the_list.deliver(KEEPER, item.id, the_list.DeliveryFacts("Open it.", "Studio.", "It opens."), source="morty")
        previous, added = records.load(KEEPER, item.id).proofs
        self.assertEqual(previous, old)
        self.assertNotEqual(added.id, old.id)
        self.assertEqual(added.words, "It opens.")

    def test_later_validation_result(self) -> None:
        item = self.fixture.add()
        self.store.write(item.id, *format_record(self.store.read(item.id)))
        saved = records.load(KEEPER, item.id)
        log = (review_events.ReviewLog(START, "runner", "Check found a problem: Old result."),
               review_events.ReviewLog(START, "runner", "Check the page."),
               review_events.ReviewLog(START, "runner", "Check found a problem: The page closed."))
        assignment = change_routing.ChangeAssignment(change_routing.StaffRoutedChange(OWNER.id, RUNNER.id, "sdlc"),
                                                     self.fixture.root / "production.md")
        source = review_items.ChangeSource(self.fixture.root / "changes.md", {"Review log": review_events.encode(log)},
                                           assignment, delivery_state.DeliverySlots(delivery_state.NoDelivery(),
                                                                                    delivery_state.NoDelivery()))
        change = review_items.ReviewItem("sdlc/V2", "V2", review_items.ReviewType.CHANGE, RUNNER.id, OWNER.id,
                                         "Keep the page open", review_items.ReviewState.DONE,
                                         review_items.ReviewTimes(START, START), log, (), source)
        reviews, = list_page.linked_review_rows(self.fixture.root, staff.snapshot(), {change.key: change},
                                                 (saved,), defer_missing=True)
        for markup in (list_page.linked_validation_result(saved, reviews[change.key]),
                       list_page.review_links(saved, reviews, START, list_page.AnswerLinks(KEEPER, list_page.ListLinks.empty(KEEPER), 0))):
            self.assertIn("The page closed.", markup)
            self.assertNotIn("Old result.", markup)

    def test_join_keeps_both_keys_of_a_later_report(self) -> None:
        item = self.fixture.add()
        self.store.write(item.id, *format_record(self.store.read(item.id)))
        before = records.load(KEEPER, item.id)
        bug, validation = before.later_reports
        folder = self.fixture.root / "reviews"
        names = change_routing.ListRowRemap(folder / "change-review - joined.md",
                                            {folder / "change-review - sdlc.md": {"V2": "C9"}}, {})
        updates = the_list.remap_change_item_keys(names, {"joined/C9": "sdlc/V2"}, None)
        path = self.store.path(item.id)
        _ = path.write_bytes(updates[path])
        _ = the_list.update(KEEPER, item.id, {"title": "Check the join"}, source="morty")
        saved = records.load(KEEPER, item.id)
        self.assertEqual(saved.report, before.report)
        self.assertEqual(saved.later_reports, (bug, replace(validation, evidence_key="joined/C9",
                                                            original_evidence_key="sdlc/V2")))
        self.assertEqual(json.loads(self.store.read(item.id).fields["later_report_review_keys"]), ["", "joined/C9"])

        zone = ZoneInfo("America/New_York")
        keys = ("sdlc/V2", "joined/C9")
        wanted = answer_sources.ReviewHandoffKeys({key: key for key in keys}, {key: (key,) for key in keys})
        matched = wanted.read(None, zone, the_list.ReviewHandoffIndex(zone))
        self.assertEqual(set(matched), {"joined/C9"})

    def test_links(self) -> None:
        item = self.fixture.add(changes={"state": records.ItemState.WORKING})
        keys = KEEPER, item.id
        other = self.fixture.add("Earlier")
        with self.action("link item", item):
            request = records.PageRequest(uuid4().hex, "link-item", json.dumps([other.number, "related"]))
            _ = the_list.save_link_item(*keys, request)
        with self.action("link order", item):
            request = records.PageRequest(uuid4().hex, "link-order", json.dumps([other.number, "after"]))
            _ = the_list.save_link_order(*keys, request)
        with self.action("start delay", item):
            _ = the_list.save_start_delay(*keys, records.PageRequest(uuid4().hex, "start-delay", "[0, 2]"))
        unlink = records.PageRequest(uuid4().hex, "unlink-item", json.dumps([other.number, [], "after"]))
        with self.action("unlink item", item):
            _ = the_list.save_related_item_action(*keys, unlink)
        with self.action("undo unlink", item):
            _ = the_list.save_related_item_action(*keys, records.PageRequest(uuid4().hex, "undo-unlink-item", unlink.request))

    def test_sequence(self) -> None:
        item = self.fixture.add()
        other = self.fixture.add("Earlier")
        with self.action("sequence add", item):
            words = json.dumps([item.number, "after", [other.number]])
            _ = the_list.save_sequence_add(KEEPER, other.id, records.PageRequest(uuid4().hex, "sequence-add", words))
        with self.action("sequence unlink", item):
            links, _ = the_list.folder_sequence_links(KEEPER)
            words = json.dumps([other.number, [link.fields() for link in links.group(item.number)]])
            _ = the_list.save_sequence_unlink(KEEPER, item.id, records.PageRequest(uuid4().hex, "sequence-unlink", words))

    def test_schedule(self) -> None:
        for operation in the_list.ScheduleOperation:
            item = self.fixture.add(changes={"state": records.ItemState.SCHEDULED,
                                             "schedule": records.ScheduledRun(FUTURE, "Read it.")})
            expected = the_list.ScheduleExpectation(records.schedule_revision(item.schedule), repeat_rule.NoNextRun.REMAINING)
            with self.action(operation, item):
                _ = the_list.save_page_schedule(
                    KEEPER, item.id, operation, {"words": "Check it."}, scope=the_list.ScheduleScope.UNSPECIFIED,
                    expected=expected, repeat_zone=ZoneInfo("America/New_York"),
                    receipt=records.PageRequest(uuid4().hex, "park", operation.value))

    def test_conversion(self) -> None:
        for kind in the_list.WorkItemKind:
            key = f"submission/question/convert-{kind.value.lower()}"
            exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
                list_exchange.Direction.ANSWER_TO_NATE, "Which width?", START, list_exchange.Nate.USER, RUNNER.id,
                list_exchange.ExchangeAnswer("Use 800 pixels.", START, list_exchange.AnswerRead.UNREAD))
            with the_list.lock_exchange_source(key) as source:
                row = the_list.file_exchanges(source, (exchange,), exchange.question,
                    linked=the_list.NextNumber.AVAILABLE, owner=RUNNER.id, members=staff.snapshot())
            item = the_list.mark_read(row.keeper, f"L{row.number}", source="nate")
            with self.action(kind, item):
                assignment = (the_list.TaskAssignment(BOB.id, uuid4().hex) if kind is the_list.WorkItemKind.TASK
                              else the_list.WorkItemAssignment.KEEP)
                _ = the_list.make_work_item(row.keeper, item.id, kind, source=PAGE, assignment=assignment)

    def test_settings(self) -> None:
        item = self.fixture.add()
        folder = records.folder(KEEPER)
        owner = RUNNER.id
        self.assertEqual(settings.read_model(folder), settings.Model.OLD)
        routes = dict.fromkeys(settings.Family, settings.Route.SOURCE)
        self.assertEqual(settings.read_routes(folder), routes)
        self.assertEqual(settings.read_source(folder, owner), settings.OwnerSource(settings.Source.OLD))
        paths = (folder / ".model.json", folder / ".routes.json", folder / ".sources" / f"{owner}.json")
        paths[-1].parent.mkdir(exist_ok=True)
        extra = {"future": [1, None]}
        for path in paths:
            _ = path.write_text(json.dumps(extra))
        settings.write_model(folder, settings.Model.NEW)
        settings.write_routes(folder, {settings.Family.QUESTIONS: settings.Route.MOVED})
        routes[settings.Family.QUESTIONS] = settings.Route.MOVED
        rows = (settings.QueueRow("used", "Read it.", item.number, True, False),
                settings.QueueRow("open", "Read it.", item.number, False, True),
                settings.QueueRow("skip", "Skip it.", "not moved", False, False))
        setting = settings.OwnerSource(settings.Source.LIST, rows)
        settings.write_source(folder, owner, setting)
        self.assertEqual(settings.read_model(folder), settings.Model.NEW)
        self.assertEqual(settings.read_routes(folder), routes)
        loaded = settings.read_source(folder, owner)
        self.assertEqual(loaded, setting)
        row_data = {"row": "used", "words": "Read it.", "item": item.number, "made": True,
                    "pending": False, **extra}
        _ = paths[-1].write_text(json.dumps({**extra, "queue_map": [row_data]}))
        settings.write_source(folder, owner, settings.read_source(folder, owner))
        self.assertEqual(json.loads(paths[-1].read_text())["queue_map"], [row_data])
        self.assertEqual(settings.read_source(folder, OTHER.id), settings.OwnerSource(settings.Source.OLD))
        for path in paths:
            self.assertEqual(json.loads(path.read_text())["future"], extra["future"])
        self.assertEqual(the_list.records(KEEPER), [item])
        self.assertEqual([row.item for row in the_list.display_list_records(include_closed=True)], [item])
        self.store.write(item.id, *format_record(self.store.read(item.id)))
        log = records.load(KEEPER, item.id).log
        self.assertEqual([row.row for row in loaded.queue_map if settings.row_open(row, log)], ["open"])

    def test_route_changes_apply_to_one_family_at_a_time(self) -> None:
        folder = records.folder(KEEPER)
        for family in settings.Family:
            with self.subTest(family=family):
                sources: list[Path] = []
                settings.write_routes(folder, {family: settings.Route.MOVED})
                self.assertTrue(settings.is_moved(family, sources=sources))
                self.assertEqual(sources, [folder / ".routes.json"])
                for other in settings.Family:
                    if other != family:
                        self.assertFalse(settings.is_moved(other))
                settings.write_routes(folder, {family: settings.Route.SOURCE})
                self.assertFalse(settings.is_moved(family))

    def test_shown_step(self) -> None:
        item = self.fixture.add(changes={"state": records.ItemState.WORKING})
        self.store.write(item.id, *format_record(self.store.read(item.id)))
        current = records.load(KEEPER, item.id)
        step = records.WorkStep
        self.assertIs(records.shown_step(current), step.TESTING)
        for event_id, count, seconds, value, expected in (
            ("e1", 3, 40, step.DESIGN, step.TESTING),
            ("old", 2, 60, step.TASK_WORKING, step.TESTING),
            ("old", 3, 60, step.INVESTIGATING, step.TESTING),
            ("new", 3, 10, step.WRITING, step.WRITING),
            ("late", 3, 5, step.PROVING, step.WRITING),
            ("tie", 3, 10, step.REVIEWING, step.REVIEWING),
        ):
            event = records.StepStarted(event_id, count, "tool", "worker", value, START + timedelta(seconds=seconds))
            current = replace(current, log=(*current.log, records.ItemChange(FUTURE, event, "morty")))
            self.assertIs(records.shown_step(current), expected, event_id)
        self.assertIs(records.shown_step(replace(current, state=records.ItemState.NEW)), records.NoStep.ABSENT)

    def test_menus(self) -> None:
        self.assertEqual([chip.value for chip in list_page.type_chips(Counter(), untyped=False, definition=workflow.FIXED)],
                         ["all", "bug", "enhancement", "feature", "investigation", "proposal", "question", "task"])
        waiting = "Waiting on question"
        for word in ("Plan", "Scheduled"):
            self.assertIs(records.title_type(f"{word}: x"), records.NoItemType.ABSENT)
            item = self.fixture.add()
            fields, body = self.store.read(item.id)
            fields.update(item_type=word, marks=json.dumps([waiting]))
            self.store.write(item.id, fields, body)
            loaded = records.load(KEEPER, item.id)
            self.assertIn(word, list_page.type_icon(loaded.item_type, definition=workflow.FIXED))
            self.assertIn(waiting, list_page.item_state_badges(loaded, definition=workflow.FIXED))
            _ = the_list.update(KEEPER, item.id, {"next_step": "Check it."}, source="morty")
            saved = self.store.read(item.id)
            self.assertEqual(saved.fields["item_type"], word)
            self.assertEqual(json.loads(saved.fields["marks"]), [waiting])
        projected = the_list.refresh_list_projections()
        self.assertCountEqual([(row.summary.kind, row.studio.display.marks) for row in projected.rows],
                              [(kind, frozenset({records.ItemMark.WAITING_ON_QUESTION}))
                               for kind in (records.ItemType.PLAN, records.ItemType.SCHEDULED)])
        for option, value in (("--item-type", "Plan"), ("--item-type", "Scheduled"),
                              ("--mark", waiting), ("--clear-mark", waiting)):
            with self.subTest(option=option, value=value), self.assertRaises(SystemExit) as refused:
                _ = self.fixture.command("update", "--id", "L1", option, value, "--source", "morty")
            self.assertEqual(refused.exception.code, 2)
        settings.write_model(records.folder(OTHER.id), settings.Model.NEW)
        for keeper, offered in ((KEEPER, False), (OTHER.id, True)):
            with redirect_stdout(output := io.StringIO()), self.assertRaises(SystemExit) as help_exit:
                _ = the_list.main(["update", "--keeper", keeper, "--help"])
            self.assertEqual(help_exit.exception.code, 0)
            self.assertEqual(",Scheduled}" in output.getvalue(), offered)


    def test_events(self) -> None:
        item = self.fixture.add()
        self.store.write(item.id, *format_record(self.store.read(item.id)))
        loaded = records.load(KEEPER, item.id)
        self.assertEqual(loaded.part_of, 9001)
        self.assertEqual(loaded.design, records.DesignStarted("run-1", START))
        self.assertEqual(loaded.not_before, FUTURE)
        self.assertEqual([report.words for report in loaded.later_reports], ["Check the width.", "Read the log."])
        self.assertEqual([proof.id for proof in loaded.proofs], ["p1", "p2"])
        removal = loaded.log[-9].what
        assert isinstance(removal, records.FieldChange)
        self.assertIs(removal.fields.get("part_of"), records.NoPlan.ABSENT)
        self.assertIs(removal.fields.get("design"), records.NoDesign.ABSENT)
        self.assertEqual(removal.fields.get("working_count"), 0)
        self.assertEqual(loaded.log[-4].what, records.PlanApproved("r1", "Work on now"))
        self.assertEqual(loaded.log[-6].what, records.NotBeforePassed(START))
        before = replace(loaded, log=tuple(entry for entry in loaded.log if isinstance(entry.what, records.FieldChange)))
        self.assertEqual(the_list.unread_update(loaded), the_list.unread_update(before))
        names = staff_names.StaffNames(staff.snapshot(), read_colors=False)

        def markup(row: records.ListItem) -> str:
            return list_page.item_log(list_page.ListRecord(KEEPER, row), START, names, frozenset()).markup

        self.assertEqual(markup(loaded), markup(before))
        self.assertNotIn("run-1", markup(loaded))

    def test_verdict_and_legacy_notes_keep_their_words(self) -> None:
        item = self.fixture.add()
        fields, body = self.store.read(item.id)
        verdict = {"action": "Does not work", "evidence_key": "sdlc/C7", "words": "Still broken.", "note": "Extra"}
        notes = [f'Updated {name}: "value"' for name in ("future", "part_of", "design", "working_count", "not_before")]
        events = [verdict, *({"note": note} for note in notes)]
        lines = ["- " + json.dumps({"time": START.isoformat(), "source": "morty", **event}) for event in events]
        self.store.write(item.id, fields, body.rstrip() + "\n" + "\n".join(lines))
        the_list.save_item(self.store, records.load(KEEPER, item.id))
        saved = records.load(KEEPER, item.id)
        change = saved.log[-len(events)]
        assert isinstance(change.what, records.ChangeVerdict)
        self.assertEqual((change.what.evidence_key, change.what.words), ("sdlc/C7", "Still broken."))
        self.assertEqual(change.extra_keys, (("note", "Extra"),))
        self.assertEqual([entry.what for entry in saved.log[-len(notes):]], notes)

    def test_invalid_format_does_not_replace_a_readable_record(self) -> None:
        item = self.fixture.add()
        before = self.store.path(item.id).read_bytes()
        local = START.replace(tzinfo=None)
        first = records.ListReport(records.ReportKind.BUG, "B1", "First.")
        invalid = [
            replace(item, later_reports=(first,)),
            replace(item, design=records.DesignStarted("run", local)),
            replace(item, proofs=(records.ListProof("id", START, "nate", " ", ""),)),
            replace(item, report=first, later_reports=(records.ListReport(records.ReportKind.BUG, "B1", " "),)),
            replace(item, report=first, later_reports=(records.ListReport(records.ReportKind.VALIDATION, "V1", "Check.",
                                                            validation_log=ValidationLogStart(-2)),)),
        ]
        for event in (records.QueueDone(""), records.StepStarted("id", -1, "tool", "worker", records.WorkStep.DESIGN, START),
                      records.NotBeforePassed(local), records.PlanApproved("", "Add to queue"),
                      records.FieldChange("Updated", {"part_of": item.number})):
            invalid.append(replace(item, log=(*item.log, records.ItemChange(START, event, "morty"))))
        for index, candidate in enumerate(invalid):
            with self.subTest(index=index):
                with self.assertRaises(records.ListError):
                    the_list.save_item(self.store, candidate)
                self.assertEqual(self.store.path(item.id).read_bytes(), before)

    def test_bad_values_do_not_become_unknown(self) -> None:
        item = self.fixture.add()
        fields, body = format_record(self.store.read(item.id))
        missing = fields.copy()
        del missing["report"]
        self.store.write(item.id, missing, body)
        with self.assertRaisesRegex(records.ListError, "later reports require a first report"):
            _ = records.load(KEEPER, item.id)
        for name, value in (("part_of", str(item.number)), ("working_count", "-1"),
                            ("later_report_review_keys", '["C1"]'),
                            ("later_reports", '[["Bug","B1"," "]]'),
                            ("later_reports", '[["Validation","V1","Check.",-2]]'),
                            ("design", '{"value":"started"}')):
            with self.subTest(field=name):
                self.store.write(item.id, {**fields, name: value}, body)
                with self.assertRaises(records.ListError):
                    _ = records.load(KEEPER, item.id)
        for event in ({"action": "Updated", "fields": {"state": "future", "extra": 1}},
                      {"action": "Queue done", "row": 3, "extra": True}):
            with self.subTest(event=event):
                line = json.dumps({"time": START.isoformat(), "source": "morty", **event})
                self.store.write(item.id, fields, body + "\n- " + line)
                with self.assertRaises(records.ListError):
                    _ = records.load(KEEPER, item.id)
