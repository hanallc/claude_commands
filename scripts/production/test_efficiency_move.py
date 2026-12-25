"""Check the move of nightly findings and the writers that use their List items."""
from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import override
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.agents.remote import local_machine
from scripts.console_text.test_support import accepting_console_text
from scripts.lib import urgency
from scripts.lib.user_zone import user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission, list_stop
from scripts.nightly_review import candidates
from scripts.production import family_move, list_exchange, list_records, list_settings, next_item, record_store, staff, the_list
from scripts.production.list_records import ItemState, ListItem, ListReport, ReportKind
from scripts.review_links import change_page, decision_items, decision_store, efficiency_reviews, list_page, moved_saves
from scripts.review_links import review_events, review_items, review_page, send_hold
from scripts.review_links.list_page_test_support import MORTY, NOW, OTHER, OWNER, ListPageFixture

FAMILY = list_settings.Family.EFFICIENCY
SHORT = "- 2026-11-12 menu: Save tokens [gain/week: 5% of tokens] — proposed"
LONG = "- 2026-11-13 build, also found: Reduce waits [gain/week: 38 min] — proposed"
MISSING = "- 2026-11-14 tools, noted: Install tools — proposed"
STORED = "- 2026-11-11 menu: Earlier work — done 2026-11-12"
REASON = "The owner must finish the first change."


class EfficiencyMoveTests(ListPageFixture):
    ledger: Path = Path()
    document: Path = Path()
    note: Path = Path()
    approved: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.note = self.root / "nightly.md"
        self.approved = self.root / "approved.json"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / ".local/state"),
            "NEXT_STATE_DIR": str(self.root / "next"), "NIGHTLY_REVIEW_NOTE": str(self.note),
            "REVIEW_LINKS_HOST": "127.0.0.1"}))
        self.enterContext(accepting_console_text())
        _ = self.enterContext(patch.object(candidates, "now", return_value=NOW))
        _ = write_config_fixture(self.root / "config/nightly_review.conf")
        self.ledger = self.root / ".local/state/nightly-review/ledger.md"
        self.assertEqual(self.ledger.parent, candidates.state_root())
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.document = self.root / "production.md"
        _ = self.document.write_text(f"- **Efficiency ledger:** {self.ledger}\n")
        owner = replace(OWNER, doc=staff.LiveDoc(local_machine(), self.document))
        _ = staff.record_path().write_text(staff.StaffSnapshot((MORTY, owner, OTHER)).encode())
        _ = (self.root / "config/producer_map.conf").write_text("")
        _ = write_config_fixture(self.root / "config/list_stop.conf", (
            f"drain_limit_seconds=1\nwait_poll_seconds=0.02\nbackup_folder={self.root / 'backups'}\n"
            f"store.list={self.root / 'state'}\nleave_out.list=*.lock list-stop.json\n"))
        admission.prepare()

    def key(self, index: int) -> str:
        return f"efficiency/{self.ledger}/{index}"

    def sources(self, lines: list[str], count: int) -> list[ListItem]:
        _ = self.ledger.write_text("\n".join(lines) + "\n")
        decision_items.file_efficiencies(self.ledger, range(count), lines, staff.snapshot())
        return self.items()

    def items(self) -> list[ListItem]:
        return sorted(the_list.records(MORTY.id, include_closed=True), key=lambda item: item.number)

    def original(self) -> tuple[bytes, bytes]:
        return self.ledger.read_bytes(), efficiency_reviews.path(self.ledger).read_bytes()

    def approve_map(self) -> family_move.Plan:
        plan = family_move.make_plan(FAMILY)
        family_move.write_map(plan, self.approved)
        return plan

    def move(self) -> None:
        with redirect_stdout(io.StringIO()) as output:
            self.assertTrue(family_move.move(FAMILY, self.approved), output.getvalue())
            self.assertTrue(family_move.release(FAMILY), output.getvalue())
        self.assertTrue(list_settings.is_moved(FAMILY))

    def test_groups_history_and_restore(self) -> None:
        deferred = LONG.replace("proposed", "deferred")
        declined = SHORT.replace("proposed", "declined")
        combined = "- 2026-11-15 menu: First — proposed. Second — done"
        lines = [deferred, declined, combined, STORED, MISSING]
        waiting, closed, first = self.sources(lines, 3)
        store = list_records.item_store(MORTY.id)
        self.assertEqual(closed.state, ItemState.CLOSED)
        fields, body = store.read(closed.id)
        store.write(closed.id, {**fields, "closing_words": "Keep the original menu."}, body)
        closed = list_records.load(MORTY.id, closed.id)
        reply = list_exchange.FiledExchange(list_exchange.Source.LIST, self.key(0), "original",
            list_exchange.Direction.QUESTION_TO_NATE, "Which build?", list_exchange.TimeNotRecorded.ABSENT,
            OWNER.id, list_exchange.Nate.USER, list_exchange.ExchangeAnswer("Both", NOW, list_exchange.AnswerRead.READ))
        the_list.save_proposal(MORTY.id, waiting.id, lambda item: replace(item, filed_exchanges=(reply,)))
        waiting = list_records.load(MORTY.id, waiting.id)
        reason = "Waiting reason: " + REASON
        later = "Deferred: " + REASON
        decline = "Decline: Keep the names."
        history = {"E1": {"log": review_events.rows((review_events.ReviewLog(NOW, "nate", reason),
                    review_events.ReviewLog(NOW, "filer", later),
                    review_events.ReviewLog(NOW, "nate", f"moved to List item {waiting.number}"))), "waiting_why": REASON,
                    "mark": review_events.ReviewMark.WAITING.value},
                   "E2": {"log": [{"who": "nate", "words": decline}]}}
        _ = efficiency_reviews.path(self.ledger).write_text(json.dumps(history))
        original = self.original()
        source_waiting = review_items.efficiency_item(self.ledger, 0, deferred, efficiency_reviews.decode(history["E1"]),
                                                      OWNER.id, staff.snapshot(), user_zone())
        plan = self.approve_map()
        self.assertEqual({row["key"]: (row["group"], row["item"]) for row in plan.records}, {
            self.key(0): ("has an item", waiting.id), self.key(1): ("has an item", closed.id),
            self.key(2): ("has an item", first.id), self.key(3): ("stored", family_move.STORED),
            self.key(4): ("new item", "new")})
        with redirect_stdout(io.StringIO()) as output:
            self.assertTrue(family_move.move(FAMILY, self.approved), output.getvalue())
            reserved = self.items()[-1].id
            self.assertEqual(list_stop.main(["recover"]), 0)
        self.assertFalse(list_settings.is_moved(FAMILY))
        self.assertEqual(self.items(), [waiting, closed, first])
        self.move()
        saved, finished, unchanged, created = self.items()
        self.assertEqual(created.id, reserved)
        self.assertEqual((created.owner, created.producer), (waiting.owner, waiting.producer))
        self.assertEqual((created.state, list_records.item_type(created), created.tags),
                         (ItemState.NEW, list_records.ItemType.PROPOSAL, (list_records.Tag("efficiency"),)))
        title = "tools, noted: Install tools"
        self.assertEqual((created.title, created.report), (title, ListReport(ReportKind.EFFICIENCY, self.key(4), title)))
        self.assertEqual(moved_saves.destination(self.key(4)), list_records.ScannedListRow(MORTY.id, created))
        self.assertEqual(moved_saves.destination(self.key(3)), moved_saves.StoredRecord.WITHOUT_ITEM)
        for index, (before, after) in enumerate(((waiting, saved), (closed, finished), (first, unchanged))):
            self.assertEqual(replace(after, record_details=before.record_details, filed_exchanges=before.filed_exchanges), before)
            self.assertEqual(moved_saves.destination(self.key(index)), list_records.ScannedListRow(MORTY.id, after))
        self.assertEqual(unchanged.state, ItemState.NEW)
        self.assertEqual(finished.closing_words, "Keep the original menu.")
        for index, item in ((0, saved), (1, finished), (2, unchanged), (4, created)):
            self.assertEqual(item.record_details[self.key(index)].get("line"), lines[index])
        members = staff.snapshot()
        cards = review_items.efficiency_items(members, (self.document,), zone=user_zone())
        self.assertCountEqual([(card.key, card.title) for card in cards],
                              [(self.key(index), item.title) for index, item in ((0, saved), (1, finished), (2, unchanged), (4, created))])
        selection = review_items.ReviewRecordPaths({self.ledger: frozenset({self.key(0), self.key(3)})})
        cards = review_items.efficiency_items(members, (self.document,), zone=user_zone(), selection=selection)
        self.assertEqual([(card.key, card.state) for card in cards],
                         [(self.key(0), review_items.ReviewState.WAITING), (self.key(3), review_items.ReviewState.DONE)])
        details = saved.record_details[self.key(0)]
        self.assertEqual([details.get(name) for name in ("night", "scope", "kind", "gain", "waiting_why")],
                         ["2026-11-13", "build", "also found", "38 min", REASON])
        self.assertIn(reply, saved.filed_exchanges)
        self.assertCountEqual([(e.question, e.asker, e.asked_at) for e in saved.filed_exchanges if e != reply],
                              [(reason, list_exchange.Nate.USER, NOW), (later, staff.StaffId("filer"), NOW)])
        event, = finished.filed_exchanges
        self.assertEqual((event.question, event.asker, event.asked_at),
                         (decline, list_exchange.Nate.USER, list_exchange.TimeNotRecorded.ABSENT))
        self.assertEqual(cards[0].state, source_waiting.state)
        self.assertTrue(decision_store.prepare_answer(cards[0], OWNER.id)("Use both builds."))
        self.assertEqual(list_records.load(MORTY.id, saved.id).filed_exchanges[-1].question, "Answer: Use both builds.")
        self.assertEqual(self.original(), original)

    def test_changed_lines_and_history_stop_before_writes(self) -> None:
        lines = [SHORT, LONG, MISSING]
        before = self.sources(lines, 2)
        review = efficiency_reviews.path(self.ledger)
        original = review.read_text()
        _ = self.approve_map()
        unknown = json.dumps({"E2": {"log": [{"who": "nate", "time": NOW.isoformat(), "words": "Unknown: Keep this"}]}})
        _ = review.write_text(unknown)
        with self.assertRaisesRegex(ValueError, "Unknown"):
            _ = family_move.make_plan(FAMILY)
        cases = (("second open line", [*lines, "- 2026-11-16 tools: Check updates — proposed"], original),
                 ("added", [*lines, STORED], original), ("missing", lines[:-1], original),
                 ("moved", [LONG, SHORT, MISSING], original), ("unknown", lines, unknown),
                 ("review checksum", lines, original + "\n"))
        for name, changed, log in cases:
            with self.subTest(change=name):
                _ = self.ledger.write_text("\n".join(changed) + "\n")
                _ = review.write_text(log)
                stamps = [list_records.item_store(MORTY.id).path(item.id).stat().st_mtime_ns for item in before]
                with self.assertRaises(ValueError):
                    _ = family_move.move(FAMILY, self.approved)
                self.assertFalse(admission.is_stopped())
                self.assertFalse(list_settings.is_moved(FAMILY))
                self.assertEqual(self.items(), before)
                self.assertEqual([list_records.item_store(MORTY.id).path(item.id).stat().st_mtime_ns for item in before], stamps)

        _ = review.write_text(json.dumps({"E2": {"log": review_events.rows((
            review_events.ReviewLog(NOW, "nate", "Decline: Earlier"),))}}))
        conflict = list_exchange.FiledExchange(list_exchange.Source.LIST, self.key(1), "efficiency-1",
            list_exchange.Direction.ANSWER_TO_NATE, "Decline: Other words", NOW, list_exchange.Nate.USER,
            OWNER.id, list_exchange.QuestionWithoutAnswer.CLOSED)
        the_list.save_proposal(MORTY.id, before[1].id, lambda item: replace(item, filed_exchanges=(conflict,)))
        current = self.items()
        with self.assertRaisesRegex(ValueError, "disagree"):
            _ = family_move.make_plan(FAMILY)
        self.assertEqual(self.items(), current)

    def test_pending_delivery_and_undo_keep_their_destinations(self) -> None:
        _ = self.sources([SHORT, MISSING], 1)
        _ = self.approve_map()
        with redirect_stdout(io.StringIO()) as output:
            self.assertTrue(family_move.move(FAMILY, self.approved), output.getvalue())
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        holds = send_hold.Holds(root / send_hold.HOLD_FOLDER, send_hold.replay_to("127.0.0.1", 1))
        self.addCleanup(holds.stop_when_idle, 1.0)
        source = efficiency_reviews.path(self.ledger)
        for identity, held, valid in (("E1", self.key(1), True), ("E9", self.key(9), False)):
            with self.subTest(identity=identity):
                message = change_page.StoredReviewMessage(saved=True, source=str(source), owner=OWNER.id,
                                                          message="Keep both", row=identity)
                page = change_page.ReviewMessagePage(source, source.parent, (identity,), "", message)
                _ = status.begin(page, identity, "verdict", "Keep both", recipients=(OWNER.id,))
                body = urlencode({"row": held, "outcome": "feedback", "feedback": "Keep both"})
                _ = holds.hold(review_page.PAGE_PATH, {}, body.encode(), 600)
                original = {file: file.read_bytes() for file in root.rglob("*") if file.is_file()}
                with redirect_stdout(io.StringIO()):
                    results = family_move.check(FAMILY, before_route=True)
                line, = [result for result in results if result.name == "saved sends"]
                self.assertEqual(line.passed, valid, line)
                self.assertEqual((line.found, line.expected), (2, 2 if valid else 4))
                if not valid:
                    self.assertIn(self.key(8), str(line.faults))
                    self.assertIn(held, str(line.faults))
                self.assertEqual({file: file.read_bytes() for file in root.rglob("*") if file.is_file()}, original)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(list_stop.main(["recover"]), 0)

    def command(self, *arguments: str) -> str:
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(candidates.main(list(arguments)), 0, errors.getvalue())
        return output.getvalue().strip()

    def test_record_skips_repeated_and_overlapping_reports(self) -> None:
        _ = self.ledger.write_text(STORED + "\n")
        list_settings.write_routes(list_records.folder(MORTY.id), {FAMILY: list_settings.Route.MOVED})
        save = decision_items.file_new_efficiencies

        def overlap(ledger: Path, report: Path, pending: list[candidates.Candidate], members: staff.StaffSnapshot) -> list[str]:
            # Both calls pass the first check before either call writes.
            with patch.object(decision_items, "file_new_efficiencies", save):
                self.assertIn(pending[0].title, self.command("record", str(report)))
            return save(ledger, report, pending, members)

        for night, title in (("2026-09-29", "Save tokens"), ("2026-09-29-evening", "Reduce waits"),
                             ("2026-09-30", "Keep names — proposed by the team"), ("2026-11-11", "Earlier work")):
            for concurrent in (False, True):
                with self.subTest(night=night, overlap=concurrent):
                    stored = title == "Earlier work"
                    scope = "menu" if stored or not concurrent else "tools"
                    report = self.root / night / f"{scope}.md"
                    report.parent.mkdir(exist_ok=True)
                    _ = report.write_text(f"# {title}\n**Target:** {scope}\n**Gain per week:** 8 min\n")
                    before = self.items()
                    with patch.object(decision_items, "file_new_efficiencies", overlap if concurrent else save):
                        result = self.command("record", str(report))
                    self.assertEqual(self.command("record", str(report)), "nothing new to record")
                    if stored:
                        self.assertEqual(result, "nothing new to record")
                        self.assertEqual(self.items(), before)
                    else:
                        added, = [item for item in self.items() if item not in before]
                        saved = candidates.efficiency_item(added.id)
                        self.assertEqual(saved.candidate.head, f"- {night} {scope}: {title}")
                        assert isinstance(added.report, ListReport)
                        self.assertEqual(added.report.words, f"{scope}: {title} [gain/week: 8 min]")

    def test_record_knows_each_stored_line_by_its_title(self) -> None:
        list_settings.write_routes(list_records.folder(MORTY.id), {FAMILY: list_settings.Route.MOVED})
        report = self.root / "2026-09-29" / "menu.md"
        report.parent.mkdir()
        _ = report.write_text("# Save tokens\n**Target:** menu\n**Gain per week:** 8 min\n")
        head = "- 2026-09-29 menu: Save tokens"
        for ending in ("accepted: the rule is live", "shown; on hold", "superseded by 2026-10-19 Save more", "declined. No use",
                       "done (as 10-03)", "no proposal", "accepted 2026-10-01, applied (abc)", "done by hand",
                       "accepted, applied (abc) — done 2026-10-04, already fixed", "accepted — relayed to the showrunner",
                       "proposed; from Noted: Another finding — done, already fixed"):
            for tags in ("", " [gain/week: 8 min] [by: menu]"):
                with self.subTest(ending=ending, tags=tags):
                    _ = self.ledger.write_text(f"{head}{tags} — {ending}\n")
                    self.assertEqual(self.command("record", str(report)), "nothing new to record")
                    self.assertEqual(self.items(), [])
        longer = [f"{head} again — shown; on hold", f"{head} — proposed by the team — proposed"]
        for title in ("cache responses", "done by the team", "accepted names only"):
            for ending in ("accepted", "accepted 2026-10-01, applied (abc)", "declined", "done", "done 2026-10-04", "relayed 2026-10-04"):
                longer.append(f"{head} — {title} — {ending}")
        _ = self.ledger.write_text("\n".join(longer) + "\n")
        self.assertIn("menu: Save tokens", self.command("record", str(report)))
        self.assertEqual(len(self.items()), 1)

    def test_moved_page_reads_items_without_opening_the_ledger(self) -> None:
        _ = self.sources([SHORT, LONG, STORED], 2)
        _ = self.approve_map()
        self.move()
        with patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
            snapshot = review_page.build_snapshot(self.root / "reviews")
        self.assertNotIn(self.ledger, [call.args[0] for call in opened.call_args_list])
        self.assertCountEqual([card.key for card in snapshot.records.values() if card.type == review_items.ReviewType.EFFICIENCY],
                              [self.key(0), self.key(1)])
        stored, = review_items.records_by_key(self.root / "reviews", self.key(2), snapshot.members)
        self.assertEqual((stored.title, stored.state), ("menu: Earlier work", review_items.ReviewState.DONE))

    def test_linked_reviews_share_the_list_reads(self) -> None:
        other = self.add("Other work")
        _ = self.sources([SHORT, LONG, MISSING, STORED], 3)
        _ = self.approve_map()
        self.move()

        def read_work(*indexes: int) -> tuple[int, int]:
            """Count the reads of the List and the reads of the item that has no efficiency."""
            keys = frozenset(map(self.key, indexes))
            with (patch.object(list_records, "scan_list_records", wraps=list_records.scan_list_records) as scans,
                  patch.object(list_records, "load", wraps=list_records.load) as loads):
                reviews = review_page.read_requested_list_reviews(
                    self.root / "reviews", keys, staff.snapshot(), user_zone(),
                    review_items.LinkedReviewSourceStamps(), record_store.HistoryScope.ALL)
            self.assertEqual({review.key for review in reviews}, keys)
            return scans.call_count, sum(call.args[1] == other.id for call in loads.call_args_list)

        one, many = read_work(0), read_work(0, 1, 2, 3)
        self.assertEqual((one, many), ((2, 0), (2, 0)))
        found = list(candidates.list_candidates())
        self.assertCountEqual([saved.key for saved in found], map(self.key, range(3)))
        # A scan without the key decodes each row.
        rows = list_records.scan_list_records()
        with patch.object(list_records, "scan_list_records", return_value=rows):
            self.assertEqual(list(candidates.list_candidates()), found)

    def test_a_delivered_item_has_no_review_for_nate(self) -> None:
        items = self.sources([SHORT, LONG], 2)
        _ = self.approve_map()
        self.move()
        deferred = items[1]
        _ = self.command("outcome", deferred.id, "deferred", "--waiting-why", REASON)

        def summary(index: int) -> tuple[review_items.ReviewState, str]:
            card, = review_items.records_by_key(self.root / "reviews", self.key(index), staff.snapshot())
            current = list_records.load(MORTY.id, items[index].id)
            return card.state, list_page.review_summary(current, {card.key: card}, NOW)

        for index, before, text in ((0, review_items.ReviewState.OPEN, "1 review for you"),
                                    (1, review_items.ReviewState.WAITING, "1 review waiting on others")):
            with self.subTest(before=before):
                identity = items[index].id
                state, shown = summary(index)
                self.assertEqual(state, before)
                self.assertIn(text, shown)
                _ = the_list.update(MORTY.id, identity, {"state": ItemState.WORKING}, source="morty")
                self.assertEqual(summary(index)[0], before)
                _ = the_list.update(MORTY.id, identity, {"state": ItemState.DELIVERED, "next_step": "Nothing is open."},
                                    source="morty")
                state, shown = summary(index)
                self.assertEqual(state, review_items.ReviewState.DONE)
                self.assertIn(list_page.REVIEWS_DONE, shown)
                self.assertNotIn(identity, [row.identity for row in candidates.ordered([])])
                with self.assertRaises(candidates.OutcomeRefused):
                    _ = candidates.record_outcome(identity, "deferred", "", self.ledger, waiting_why=REASON)
                _ = self.command("outcome", identity, "done")
                self.assertIs(list_records.load(MORTY.id, identity).state, ItemState.CLOSED)

    def test_stored_line_of_an_evening_opens(self) -> None:
        evening = STORED.replace(" menu:", "-evening menu:", 1)
        self.assertNotEqual(evening, STORED)
        _ = self.sources([SHORT, evening], 1)
        _ = self.approve_map()
        self.move()
        stored, = review_items.records_by_key(self.root / "reviews", self.key(1), staff.snapshot())
        self.assertEqual((stored.title, stored.state), ("menu: Earlier work", review_items.ReviewState.DONE))

    def test_writers_keep_the_ledger_and_reviews(self) -> None:
        lines = [SHORT, LONG, MISSING, "- 2026-11-12 tools: Fix warnings — proposed",
                 "- 2026-11-13 menu: Check sizes — proposed", "- 2026-11-13 tools: Remove waits — proposed", STORED]
        _ = self.add("Other work")
        _ = self.ledger.write_text("\n".join(lines) + "\n")
        _, entries = review_items.next_queue("efficiency", self.document, False, staff.snapshot())
        self.assertCountEqual([entry.item for entry in entries], lines[:-1])
        items = self.sources(lines, 6)[1:]
        original = self.original()
        self.assert_hidden()
        self.assertEqual(self.command("next"), LONG)
        urgency.pin(candidates.QUEUE, "- 2026-11-12 menu: Save tokens")
        _ = self.approve_map()
        self.move()
        cases = (("next", 0), ("move-to-end", 0), ("table", 1), ("record", 0),
                 ("file_efficiencies", 0), ("close_ledger_line", 0), ("move efficiency", 0),
                 ("record_efficiency_decision", 0), ("review", 5), ("answer", 5),
                 ("old forms", 5), ("owner", 5), ("close", 5), ("deferred", 1),
                 ("accepted", 0), ("declined", 2), ("done", 3), ("relayed", 4))
        for writer, index in cases:
            with self.subTest(writer=writer):
                before = list_records.load(MORTY.id, items[index].id)
                try:
                    self.check_writer(writer, index, before, lines)
                finally:
                    self.assertEqual(self.original(), original)

    def assert_hidden(self) -> None:
        """A candidate on the List stays out of /next and out of the counts of nate on both routes."""
        members = staff.snapshot()
        self.assertEqual(review_items.next_queue("efficiency", self.document, False, members)[1], [])
        self.assertEqual(next_item.show("efficiency", urgency.URGENT, self.document), "no efficiency is waiting for you")
        self.assertEqual(review_items.efficiency(self.document, record=members), 0)
        self.assertEqual([item.key for item in review_items.read_open(self.root / "reviews")
                          if item.type is review_items.ReviewType.EFFICIENCY], [])

    def check_writer(self, writer: str, index: int, before: ListItem, lines: list[str]) -> None:
        key = self.key(index)

        def saved() -> ListItem:
            return list_records.load(MORTY.id, before.id)

        if writer in ("accepted", "declined", "done", "relayed", "deferred"):
            self.check_outcome(writer, index, before)
            return
        match writer:
            case "next":
                self.assertIn(SHORT, self.command("next"))
                self.assert_hidden()
                self.assertEqual(urgency.pinned(candidates.QUEUE), "- 2026-11-12 menu: Save tokens")
            case "move-to-end":
                with self.assertRaisesRegex(next_item.NextError, "no efficiency that /next showed is waiting"):
                    _ = next_item.move_to_end("efficiency", self.document)
                urgency.move_to_end(candidates.QUEUE, "- 2026-11-12 menu: Save tokens", NOW.replace(tzinfo=None))
                self.assertIn(LONG, self.command("next"))
            case "table":
                table = self.command()
                self.assertIn(table, self.note.read_text())
                self.assertIn(before.id, table.splitlines()[2])
                self.assertEqual([row.title for row in candidates.ordered(lines)],
                                 ["Reduce waits", "Fix warnings", "Check sizes", "Remove waits", "Install tools", "Save tokens"])
                self.assertEqual(len(table.splitlines()), 8)
            case "record":
                report = self.root / "2026-11-12/report.md"
                report.parent.mkdir()
                _ = report.write_text("# Save tokens\n**Target:** menu\n**Gain per week:** 5% of tokens.\n")
                original = self.items()
                self.assertEqual(self.command("record", str(report)), "nothing new to record")
                self.assertEqual(self.items(), original)
                _ = report.write_text("# Share labels\n**Target:** menu\n**Gain per week:** 8 min\n")
                output = self.command("record", str(report))
                created, = [item for item in self.items() if item not in original]
                self.assertIn(created.id, output)
                self.assertIn(list_records.Tag("efficiency"), created.tags)
                self.assertEqual(created.state, ItemState.NEW)
                self.assertIn(f"efficiency/{OWNER.id}/{created.id}", created.record_details)
                self.assertEqual(self.command("record", str(report)), "nothing new to record")
                self.assertEqual(self.items(), [*original, created])
            case "file_efficiencies":
                original = self.items()
                decision_items.file_efficiencies(self.ledger, range(len(lines)), lines, staff.snapshot())
                self.assertEqual(self.items(), original)
            case "close_ledger_line":
                def forbidden_save() -> tuple[bool, str]:
                    self.fail("The writer tried to change the ledger.")

                _ = decision_items.close_ledger_line(self.ledger, index, forbidden_save)
            case "move efficiency":
                original = self.items()
                self.assertEqual(decision_items.main(["move", "efficiency", "--write"]), 0)
                self.assertEqual(self.items(), original)
            case "record_efficiency_decision":
                decision_items.record_efficiency_decision(before, key, the_list.ListDecision.DECLINED)
            case "review":
                words = "Waiting reason: " + REASON
                self.assertTrue(efficiency_reviews.record(self.ledger, f"E{index + 1}", words,
                                                          review_events.ReviewMark.WAITING, waiting_why=REASON))
                event, = saved().filed_exchanges
                self.assertEqual((event.question, event.asker, event.source_key), (words, list_exchange.Nate.USER, key))
                self.assertEqual(saved().record_details[key].get("waiting_why"), REASON)
                return
            case "answer":
                current = candidates.efficiency_item(key)
                card = review_items.list_efficiency_item(current, staff.snapshot(), user_zone())
                assert isinstance(card.source, review_items.EfficiencySource)
                stale = replace(card, source=replace(card.source, line=SHORT))
                with self.assertRaisesRegex(decision_store.NoOpenQuestion, "selected item changed"):
                    _ = decision_store.record(stale, "Answer: Earlier", review_events.NoMark(), OWNER.id, waiting_only=True)
                self.assertEqual(saved(), before)
                self.assertTrue(decision_store.prepare_answer(card, OWNER.id)("Use both."))
                answered = saved()
                self.assertEqual(answered.filed_exchanges[:-1], before.filed_exchanges)
                event = answered.filed_exchanges[-1]
                self.assertEqual((event.question, event.asker), ("Answer: Use both.", OWNER.id))
                with self.assertRaisesRegex(decision_store.NoOpenQuestion, "not Waiting"):
                    _ = decision_store.record(card, "Answer: Again", review_events.NoMark(), OWNER.id, waiting_only=True)
                self.assertEqual(saved(), answered)
                return
            case "old forms":
                status = change_page.DeliveryStatus(self.root / "reviews")
                for label in ("Approve", "Decline", "Send feedback", "Ask question"):
                    request = send_hold.new_hold_id()
                    _ = moved_saves.save_message(status, key, request, label, "Keep both", deliver=lambda delivery: None)
                    item = saved()
                    notice, = [entry.what for entry in item.log if isinstance(entry.what, list_records.PageFeedback)
                               and entry.what.request == request]
                    self.assertIn(f"nate: {label}\n", notice.words)
                    self.assertTrue(notice.words.endswith("\nKeep both"))
                    self.assertEqual((item.state, item.record_details), (before.state, before.record_details))
                return
            case "owner" | "close":
                if writer == "owner":
                    _ = the_list.update(MORTY.id, before.id, {"owner": OTHER.id}, source="nate")
                    self.assertEqual(candidates.efficiency_item(key).owner, OTHER.id)
                else:
                    _ = the_list.close(MORTY.id, before.id, "No more work.", source="nate")
                    self.assertEqual((saved().state, saved().closing_words), (ItemState.CLOSED, "No more work."))
                self.assertEqual(saved().filed_exchanges, before.filed_exchanges)
                self.assertEqual(saved().record_details, before.record_details)
                return
            case _:
                self.fail(writer)
        self.assertEqual(saved(), before)

    def check_outcome(self, outcome: str, index: int, before: ListItem) -> None:
        identity = f"E{index + 1}" if outcome == "accepted" else before.id
        options = {"accepted": ["--applied", "claude abc123"], "deferred": ["--waiting-why", REASON]}
        args = ["outcome", identity, outcome, *options.get(outcome, [])]
        _ = self.command(*args)
        result = list_records.load(MORTY.id, before.id)
        if outcome == "deferred":
            self.assertEqual(result.state, before.state)
            self.assertEqual(result.record_details[self.key(index)].get("waiting_why"), REASON)
            self.assertEqual(result.filed_exchanges[-1].question, "Deferred: " + REASON)
            for text in (self.note.read_text(), self.command("next")):
                self.assertIn("deferred", text)
                self.assertIn(REASON, text)
        else:
            words = {"accepted": "accepted 2026-11-16, applied (claude abc123)", "declined": "declined",
                     "done": "done 2026-11-16", "relayed": "relayed 2026-11-16"}
            self.assertEqual((result.state, result.closing_words),
                             (ItemState.CLOSED, f"The efficiency ledger records: {words[outcome]}."))
            self.assertNotIn(before.id, [row.identity for row in candidates.ordered([])])
            with self.assertRaises(candidates.OutcomeRefused):
                _ = candidates.record_outcome(before.id, "deferred", "", self.ledger, waiting_why=REASON)
        self.assertIn("unchanged", self.command(*args))
        self.assertEqual(list_records.load(MORTY.id, before.id), result)
