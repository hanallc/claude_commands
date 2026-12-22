"""Check shared reports after changes move to the List."""
from dataclasses import replace
from pathlib import Path

from scripts.production import change_move, change_review, item_changes, list_records, list_settings, staff, the_list
from scripts.production.list_destination import ListDestination
from scripts.production.list_records import ListItem, ListReport, ReportKind
from scripts.production.test_change_move import KEY, MOMENT, row, table
from scripts.review_links import review_events
from scripts.review_links.list_page_test_support import MORTY, OWNER, ListPageFixture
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
