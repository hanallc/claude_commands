"""Check shared reports after changes move to the List."""
import re
from dataclasses import replace
from pathlib import Path

from scripts.production import (change_move, change_reasons, change_review, delivery_store, investigation, item_changes, list_records,
                                list_settings, queue_order, staff, the_list)
from scripts.production.list_destination import ListDestination
from scripts.production.list_records import ItemMark, ItemState, ItemType, ListItem, ListReport, ReportKind
from scripts.production.test_change_move import KEY, MOMENT, row, table
from scripts.review_links import change_page, list_page, review_events
from scripts.review_links.list_page_test_support import MORTY, OTHER, OWNER, ListPageFixture
from scripts.review_links.validation_log import ValidationLogStart


class ChangeReportTests(ListPageFixture):
    def publication(self, *reports: ListReport) -> ListItem:
        item = self.add("Check the switch")
        for report in reports:
            item = list_records.with_report(item, report)
        path = self.root / "change-reviews/change-review - sdlc.md"
        path.parent.mkdir(exist_ok=True)
        original = table(row("C1", item, words="The switch is blue.")).encode()
        _ = path.write_bytes(original)
        self.addCleanup(self.check_table, path, original)
        history = change_move.read(KEY, path, item, staff.snapshot())
        saved = change_move.apply(item, history, MOMENT)
        the_list.save_item(list_records.item_store(MORTY.id), saved)
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        return saved

    def check_table(self, path: Path, original: bytes) -> None:
        self.assertEqual(path.read_bytes(), original)

    def test_fault_keeps_the_publication_and_validation(self) -> None:
        validation = ListReport(ReportKind.VALIDATION, KEY, "Check the switch.", validation_log=ValidationLogStart(3))
        bug = ListReport(ReportKind.BUG, "investigation/B1", "The switch moved.")
        item = self.publication(bug, validation)
        for _ in range(2):
            destination = the_list.file_change_verdict_report(item.id, KEY, "Wrong color.", title=item.title)
            self.assertEqual(destination, ListDestination(MORTY.id, item.number))
        for _ in range(2):
            the_list.apply_linked_change_fault(MORTY.id, item.id, KEY, "list-second", "Still red.")
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(list_records.item_reports(saved), list_records.item_reports(item))
        self.assertEqual([event.words for event in list_records.change_verdicts(saved, KEY)], ["Wrong color.", "Still red."])
        self.assertEqual(saved.record_details, item.record_details)
        self.assertEqual(saved.state, list_records.ItemState.WORKING)

    def test_validation_uses_the_publication_holder_and_its_own_index(self) -> None:
        other = self.add("Another report")
        unrelated = ListReport(ReportKind.BUG, KEY, "An unrelated fault.")
        the_list.save_item(list_records.item_store(MORTY.id), replace(other, report=unrelated))
        item = self.publication()
        expected = ListDestination(MORTY.id, item.number)
        self.assertEqual(the_list.review_fallback_destination(KEY), expected)
        self.assertEqual(the_list.moved_report_candidate(MORTY.id, KEY), expected)
        for index in (3, 7):
            validation = ListReport(ReportKind.VALIDATION, KEY, "Check the color.", validation_log=ValidationLogStart(index))
            destination = the_list.file_report(MORTY.id, validation, item.title, owner=OWNER.id, producer=item.producer,
                                               unit=item.unit, source="nate", retry=the_list.ReportRetry.UPDATE)
            self.assertEqual(destination, ListDestination(MORTY.id, item.number))
            the_list.verify_report_destination(destination, validation)
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual(list_records.item_reports(saved), (item.report, validation))
            self.assertEqual(list_records.item_type(saved), list_records.ItemType.TASK)
        self.assertEqual(list_records.load(MORTY.id, other.id).report, unrelated)

    def test_shared_report_closure(self) -> None:
        bug = ListReport(ReportKind.BUG, "investigation/B1", "The switch moved.")
        item = self.publication(bug)
        close = the_list.prepare_report_closure(bug.kind, bug.evidence_key, source="nate")
        before = list_records.load(MORTY.id, item.id)
        close("The switch is back.")
        self.assertEqual(list_records.load(MORTY.id, item.id), before)
        failed = {**item.record_details[KEY], "verdict": {"words": "not works", "date": "2026-12-20"}}
        event = change_move.event(KEY, review_events.ReviewLog(MOMENT, "nate", "not works", change_review.LIST_VERDICT_MARK + "fault"))
        fault = list_records.ItemChange(MOMENT, list_records.ChangeVerdict(KEY, "Still red."), list_records.CHANGE_VERDICT_SOURCE)
        for case, changed in (("details", replace(before, record_details={KEY: failed})),
                              ("event", replace(before, log=(*before.log, event))),
                              ("item", replace(before, log=(*before.log, fault)))):
            with self.subTest(case=case):
                the_list.save_item(list_records.item_store(MORTY.id), changed)
                held = list_records.load(MORTY.id, item.id)
                close("The switch is back.")
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(saved, held)
                self.assertEqual(change_review.current_verdict(item_changes.cells(saved, KEY)).kind,
                                 change_review.ChangeVerdictKind.NOT_WORKS)
        details = {**item.record_details[KEY], "verdict": {"words": "works", "date": "2026-12-20"}}
        the_list.save_item(list_records.item_store(MORTY.id), replace(before, record_details={KEY: details}))
        close("The switch is back.")
        self.assertEqual(list_records.load(MORTY.id, item.id).state, list_records.ItemState.CLOSED)

    def test_report_retry_records_only_a_failed_verdict(self) -> None:
        item = self.publication()
        report = ListReport(ReportKind.CHANGE, KEY, "The switch is red.")
        for verdict in ("", "works", "not works"):
            with self.subTest(verdict=verdict):
                details = dict(item.record_details[KEY])
                if verdict:
                    details["verdict"] = {"words": verdict, "date": "2026-12-20"}
                the_list.save_item(list_records.item_store(MORTY.id), replace(item, record_details={KEY: details}))
                destination = the_list.file_report(MORTY.id, report, item.title, owner=OWNER.id, producer=item.producer,
                                                   unit=item.unit, source="nate", retry=the_list.ReportRetry.UPDATE)
                self.assertEqual(destination, ListDestination(MORTY.id, item.number))
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(list_records.item_reports(saved), (item.report,))
                self.assertEqual([event.words for event in list_records.change_verdicts(saved, KEY)],
                                 [report.words] if verdict == "not works" else [])


CHANGE_WORDS = "The switch is blue."
FILED_WORDS = "The page reads the saved records."
BUG = ListReport(ReportKind.BUG, "sdlc/B1", "The switch moved.")


class PublishedChangeTests(ListPageFixture):
    """An item that has only published changes acts as an item without a report."""

    def publish(self, item: ListItem) -> ListItem:
        """Publish a new change through the code that stores the changes in the List."""
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        path = self.root / "change-reviews/change-review - sdlc.md"
        if not path.exists():
            path.parent.mkdir(exist_ok=True)
            _ = path.write_text(table())
        _ = item_changes.save(path, item.id, CHANGE_WORDS, {
            "check": delivery_store.ENTRY_CHECK, "producer": OWNER.id, "merge": "bcdef123" + "0" * 32, "listing": path.name,
            "live": "2026-11-16", "image": "", "production": "Studio", "from_record": True, "urgency": "",
            "request": "second"}, False)
        saved = list_records.load(MORTY.id, item.id)
        change, = [report for report in list_records.item_reports(saved) if report.kind is ReportKind.CHANGE]
        self.assertIn(change.evidence_key, saved.record_details)
        self.assertEqual(change.words, CHANGE_WORDS)
        return saved

    def published(self, state: ItemState = ItemState.WORKING, **fields: str) -> ListItem:
        return self.store(replace(self.publish(self.add("Check the switch")), state=state, **fields))

    def store(self, item: ListItem) -> ListItem:
        the_list.save_item(list_records.item_store(MORTY.id), item)
        return list_records.load(MORTY.id, item.id)

    def body(self, item: ListItem) -> str:
        return list_page.render_item_detail(self.root / "reviews", list_page.ListRecord(MORTY.id, item),
                                            status=change_page.DeliveryStatus(self.root / "reviews"), review_records={}).decode()

    def headings(self, item: ListItem) -> list[str]:
        return re.findall(r"<h3>([^<]+)", self.body(item))

    def verdicts(self, item: ListItem) -> list[str]:
        return re.findall(r'name="action" value="(works|not works)"', self.body(item))

    def display(self, item: ListItem) -> ListItem:
        row, = (row for row in the_list.refresh_list_projections().rows if row.number == item.number)
        return row.studio.display

    def test_description_shows_the_filing_words(self) -> None:
        self.assertEqual(the_list.item_description(self.published()), FILED_WORDS)

    def test_item_without_words_has_no_description(self) -> None:
        item = the_list.add(MORTY.id, "Check the switch", owner=OWNER.id, source="nate",
                            changes={"item_type": ItemType.TASK, "state": ItemState.WORKING})
        self.assertEqual(re.findall("No description yet", self.body(self.publish(item))), ["No description yet"])

    def test_report_keeps_the_description_after_a_change(self) -> None:
        item = self.publish(self.store(list_records.with_report(self.add("Check the switch"), BUG)))
        self.assertEqual(list_records.ask_report(item), BUG)
        self.assertEqual(the_list.item_description(item), BUG.words)

    def test_report_after_a_change_is_the_report(self) -> None:
        item = self.store(list_records.with_report(self.published(), BUG))
        self.assertEqual(the_list.item_description(item), BUG.words)
        self.assertEqual(list_records.ask_report(item), BUG)

    def test_change_words_are_not_an_extra_section(self) -> None:
        item = self.published(description="Move the switch.")
        self.assertNotIn("Change", self.headings(item))

    def test_status_with_the_change_words_stays(self) -> None:
        item = self.published(latest_status=CHANGE_WORDS, description="Move the switch.")
        self.assertIn(list_page.FIELD_LABELS["latest_status"], [heading.partition(" · ")[0] for heading in self.headings(item)])

    def test_tell_moves_a_delivered_item_to_working(self) -> None:
        item = self.published(ItemState.DELIVERED)
        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback("a" * 32, "Move it.", action="tell"))
        self.assertIs(list_records.load(MORTY.id, item.id).state, ItemState.WORKING)

    def test_tell_clears_needs_me(self) -> None:
        item = self.store(replace(self.published(), marks=frozenset({ItemMark.NEEDS_ME}), needs_me_sentence="Which color?"))
        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback("a" * 32, "Blue.", action="tell"))
        self.assertNotIn(ItemMark.NEEDS_ME, list_records.load(MORTY.id, item.id).marks)

    def test_delivered_item_has_no_repair_buttons(self) -> None:
        item = self.published(ItemState.DELIVERED)
        self.assertNotIn("How to try", self.headings(item))
        self.assertEqual(self.verdicts(item), [])

    def test_delivered_bug_keeps_its_buttons(self) -> None:
        item = self.publish(self.add("Check the switch", item_type=ItemType.BUG))
        self.assertEqual(self.verdicts(self.store(replace(item, state=ItemState.DELIVERED))), ["works", "not works"])

    def test_not_fixed_needs_a_report(self) -> None:
        item = self.published(ItemState.DELIVERED)
        with self.assertRaisesRegex(list_records.ListError, the_list.NOT_FIXED_STATES):
            _ = the_list.not_fixed(MORTY.id, item.id, "It is red.", reason="The color is wrong.", source="nate")

    def ask_for_a_check(self, item: ListItem, words: str = "Check the color.") -> ListItem:
        """Send the change to another showrunner, as "Ask showrunner to check" does."""
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        key, = list_records.held_change_keys(item)
        validation = ListReport(ReportKind.VALIDATION, key, words, validation_log=ValidationLogStart(1))
        destination = the_list.file_report(MORTY.id, validation, item.title, owner=OTHER.id, producer=item.producer,
                                           unit=item.unit, source="nate", retry=the_list.ReportRetry.UPDATE)
        if item.state is ItemState.CLOSED:
            self.assertNotEqual(destination.number, item.number)
            saved = list_records.load(destination.keeper, f"L{destination.number}")
            self.assertEqual(list_records.item_reports(saved), (validation,))
            the_list.verify_report_destination(destination, validation)
            return saved
        self.assertEqual(destination, ListDestination(MORTY.id, item.number))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(list_records.item_reports(saved), (item.report, validation))
        self.assertEqual(saved.record_details, item.record_details)
        return saved

    def test_check_of_a_delivered_change_gives_work_to_the_showrunner(self) -> None:
        saved = self.ask_for_a_check(self.published(ItemState.DELIVERED))
        self.assertEqual((saved.state, saved.owner), (ItemState.WORKING, OTHER.id))
        self.assertEqual(self.verdicts(saved), ["not works"])
        delivered = self.store(replace(saved, state=ItemState.DELIVERED))
        self.assertEqual(self.verdicts(delivered), ["works", "not works"])

    def test_check_of_a_queued_change_moves_its_queue_place(self) -> None:
        item = self.published(ItemState.QUEUED)
        queue_order.write(OWNER.id, (item.id,))
        saved = self.ask_for_a_check(item)
        self.assertEqual((saved.state, saved.owner), (ItemState.QUEUED, OTHER.id))
        self.assertEqual((queue_order.read(OWNER.id), queue_order.read(OTHER.id)), ((), (item.id,)))

    def test_check_of_a_closed_change_reuses_only_an_open_request(self) -> None:
        item = self.store(replace(self.published(), state=ItemState.CLOSED, closed=the_list.now(), closed_by="nate",
                                  closing_words="Done."))
        path = list_records.item_store(MORTY.id).path(item.id)
        original = path.read_bytes()
        first = self.ask_for_a_check(item)
        self.assertEqual((first.title, first.owner, first.producer, first.unit, first.state),
                         (item.title, OTHER.id, item.producer, item.unit, ItemState.WORKING))
        self.assertEqual(first.reviews, ())
        self.assertEqual(path.read_bytes(), original)
        updated = self.ask_for_a_check(item, "Check the size.")
        self.assertEqual(updated.id, first.id)
        closed = self.store(replace(updated, state=ItemState.CLOSED, closed=the_list.now(), closed_by="nate",
                                    closing_words="Checked."))
        next_check = self.ask_for_a_check(item, "Check the label.")
        self.assertNotEqual(next_check.id, closed.id)
        self.assertEqual((next_check.state, next_check.owner, next_check.reviews), (ItemState.WORKING, OTHER.id, ()))
        self.assertEqual(path.read_bytes(), original)

    def test_mistaken_report_closes_and_keeps_the_change(self) -> None:
        filed = the_list.add(MORTY.id, "Check the switch", owner=OWNER.id, source=OWNER.name, changes={"item_type": ItemType.TASK})
        item = self.store(replace(list_records.with_report(self.publish(filed), BUG), requested_by=OWNER.id))
        the_list.close_mistaken_report(ListDestination(MORTY.id, item.number), BUG.evidence_key, OWNER)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.state, saved.closing_words), (ItemState.CLOSED, "Filed in error"))
        self.assertEqual(list_records.item_reports(saved), list_records.item_reports(item))

    def test_command_update_does_not_deliver(self) -> None:
        item = self.published()
        with self.assertRaisesRegex(list_records.ListError, "Use deliver"):
            _ = the_list._update(  # pyright: ignore[reportPrivateUsage]
                MORTY.id, item.id, {"state": ItemState.DELIVERED, "next_step": "Press it."}, source="sdlc", schedule_edits={},
                delivery=the_list.DeliveryRule.FIXED)

    def test_update_moves_a_delivered_item_to_working(self) -> None:
        item = self.published(ItemState.DELIVERED)
        saved = the_list.update(MORTY.id, item.id, {"state": ItemState.WORKING}, source="sdlc")
        self.assertIs(saved.state, ItemState.WORKING)

    def test_picture_answer_moves_a_delivered_item_to_working(self) -> None:
        item = self.published(ItemState.DELIVERED)
        _ = the_list.save_image_answer(MORTY.id, item.id, "review:picture", "Move the switch.", image_id="000000000001",
                                       approved=False)
        self.assertIs(list_records.load(MORTY.id, item.id).state, ItemState.WORKING)

    def test_change_does_not_make_a_bug(self) -> None:
        item = replace(self.published(), item_type=list_records.NoItemType.ABSENT)
        self.assertEqual(list_records.recorded_item_type(item), list_records.recorded_item_type(
            replace(item, report=list_records.NoListReport.ABSENT)))

    def test_change_has_no_repair_revision(self) -> None:
        self.assertIsInstance(self.published(ItemState.DELIVERED).repair_revision, list_records.NoRepairRevision)

    def test_change_reason_does_not_name_a_bug(self) -> None:
        item = replace(self.published(), item_type=list_records.NoItemType.ABSENT)
        self.assertEqual(change_reasons.kind(item), list_records.NoItemType.ABSENT.value)

    def test_investigation_after_a_change_is_read(self) -> None:
        folder, moved = list_records.folder(MORTY.id), list_settings.Route.MOVED
        list_settings.write_routes(folder, {list_settings.Family.INVESTIGATIONS: moved})
        native = investigation.write_record(OWNER.id, "Check the menu", "The menu is short.", waiting_why="sdlc checks it.")
        item = self.publish(list_records.load(MORTY.id, native.id))
        list_settings.write_routes(folder, {list_settings.Family.INVESTIGATIONS: moved, list_settings.Family.CHANGES: moved})
        report, change = list_records.item_reports(item)
        item = self.store(replace(item, report=change, later_reports=(report,)))
        path = list_records.item_store(MORTY.id).path(item.id)
        self.assertEqual(investigation.read_investigation(path).question, native.question)
        self.assertEqual(investigation.list_paths_by_owner(), {OWNER.id: [path]})

    def test_since_stays_in_the_row_and_the_answer(self) -> None:
        item, root = self.published(ItemState.DELIVERED), self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        saved = list_page.saved_action_state(MORTY.id, item.id, status=status)
        self.assertTrue(saved.get("state_time_html", "").startswith("Since "))
        closed = self.store(replace(item, state=ItemState.CLOSED, closed=the_list.now(), closed_by="nate", closing_words="Done."))
        for shown in (item, closed):
            with self.subTest(state=shown.state):
                _ = self.store(shown)
                page = (list_page.render_closed_rows(root) if shown is closed else
                        self.render_card_fixture(root, include_counts=False, status=status)).decode()
                self.assertEqual(len(re.findall(r"<small data-list-state-time>Since ", page)), 1)

    def test_saved_row_gives_the_same_report(self) -> None:
        only = self.published(ItemState.DELIVERED)
        both = self.store(list_records.with_report(self.publish(self.add("Check the light")), BUG))
        for item in (only, both):
            with self.subTest(number=item.number):
                shown, report = self.display(item), list_records.ask_report(item)
                expected = replace(report, words="-") if isinstance(report, ListReport) else report
                self.assertEqual(list_records.ask_report(shown), expected)
                self.assertEqual(list_records.held_change_keys(shown), list_records.held_change_keys(item))
                self.assertEqual(list_page.awaits_check(shown), list_page.awaits_check(item))
        now = list_page.report_state_time(only, the_list.now())
        self.assertTrue(now.startswith("Since "))
        self.assertEqual(list_page.report_state_time(self.display(only), the_list.now()), now)
