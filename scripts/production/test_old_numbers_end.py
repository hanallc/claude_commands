"""Check the numbers that each family uses after its move."""
from __future__ import annotations

import base64
import io
import os
import unittest
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from uuid import uuid4

from scripts.console_text.test_support import accepting_console_text
from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.nightly_review import candidates
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import proposal_issue, record_store
from scripts.production import investigation, staff_rows_test_support, test_investigation
from scripts.production import list_records, list_settings, staff, the_list, update_registration as questions
from scripts.production.list_settings import Family, Route
from scripts.review_links import decision_items, efficiency_reviews
from scripts.review_links import change_page, review_actions, review_items, review_link
from scripts.review_links.review_links_test_support import capture_sender
from scripts.review_links import new_item_dialog, review_submissions, test_answer_sources, test_review_submissions
from scripts.review_links.test_answer_sources import ASKER, FILED, KEEPER, MEMBERS, OWNER, START


class OldNumbersEndTests(unittest.TestCase):
    def test_questions(self) -> None:
        for maker, route in (("ask", Route.MOVED), ("page", Route.MOVED), ("refusal", Route.MOVED),
                             ("registration", Route.MOVED), ("registration", Route.SOURCE)):
            with self.subTest(maker=maker, route=route), ExitStack() as cleanup:
                if maker == "page":
                    keeper, record = self.page_question(cleanup)
                else:
                    fixture = test_answer_sources.AnswerSourceTests()
                    _ = cleanup.callback(fixture.doCleanups)
                    fixture.setUp()
                    cleanup.enter_context(accepting_console_text())
                    keeper = KEEPER.id
                    list_settings.write_routes(list_records.folder(keeper), {Family.QUESTIONS: route})
                    record = self.staff_question(maker, route)
                item, = the_list.records(keeper)
                identity = item.id if route is Route.MOVED else "Q1"
                fields = questions.read_question_metadata(item.id, item.question_registration)
                self.assertEqual((record.item.get("review_id"), fields.fields["review_id"]), (identity, identity))
                self.assertEqual(record.path, list_records.item_store(keeper).path(item.id))
                link = questions.question_link(record)
                self.assertEqual([path.name for path in link.parent.iterdir()], [identity])
                self.assertEqual(link.read_text().strip(), f"{keeper}/{item.id}.md")
                if route is Route.MOVED:
                    root = link.parents[2]
                    self.assertEqual(list((root / "record-ids").glob("question.*")), [])

    def staff_question(self, maker: str, route: Route) -> questions.QuestionRecord:
        scope = questions.ProducerQuestions(OWNER)
        identities = questions.QuestionStaff.for_record(MEMBERS)
        if maker == "refusal":
            draft = questions.RefusalQuestion(
                "fixture-refusal", "Archive the draft", "mv draft archive", "The command needs approval.",
                "Keep the draft.", (questions.RefusalAnswer("Archive it", "Move the draft to the archive."),
                                    questions.RefusalAnswer("Keep it here", "Keep the draft here.")),
                "Where should the draft go?")
            return questions.file_refusal_question(ASKER, START, draft)
        if maker == "ask":
            parts = questions.QuestionParts(ask="Which plan?", context="", items=[], recommend="", choices=[])
            with redirect_stdout(io.StringIO()) as output:
                questions.ask(scope, "Choose a plan", parts, "", questions.Ranking(), identities=identities)
            self.assertIn("L1", output.getvalue().splitlines())
        else:
            entry = questions.OutstandingItem(since=FILED, text="Choose a plan", question="Which plan?", asked_by=OWNER.id)
            questions.store_questions(scope, [entry], identities, last=(entry,) if route is Route.SOURCE else ())
        record, = questions.question_records(scope, identities)
        return record

    def page_keeper(self, cleanup: ExitStack) -> staff.StaffId:
        fixture = test_review_submissions.ReviewSubmissionTests()
        _ = cleanup.callback(fixture.doCleanups)
        fixture.setUp()
        keeper = test_review_submissions.PRODUCER
        _ = staff.record_path().write_text(staff.StaffSnapshot((fixture.members.rows[1],)).encode())
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper}\n")
        _ = write_config_fixture(conf.path("the_list"))
        _ = write_config_fixture(conf.path("statusline"))
        _ = conf.path("producer_map").write_text("")
        return keeper

    def page_question(self, cleanup: ExitStack) -> tuple[staff.StaffId, questions.QuestionRecord]:
        keeper = self.page_keeper(cleanup)
        list_settings.write_routes(list_records.folder(keeper), {Family.QUESTIONS: Route.MOVED})
        request = replace(test_review_submissions.request(new_item_dialog.SubmissionKind.QUESTION, recipient=keeper),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        self.assertTrue(review_submissions.answer(saved.key, "Use A.", saved.reply_token))
        retry = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        self.assertEqual((saved.id, retry.key), (saved.path.stem, saved.key))
        target = review_items.read_reply_target(saved.path.parent, f"producer/{saved.id}", staff.snapshot())
        self.assertEqual(target.key, review_items.submission_review_key(saved))
        item = list_records.load_question_item(retry.path)
        assert item.conversation is not None
        self.assertEqual([reply.words for reply in item.conversation.replies().values()], ["Use A."])
        return keeper, questions.read_question_record(retry.path)

    def test_investigations(self) -> None:
        kind = list_records.ReportKind
        for maker, route in (("command", Route.SOURCE), ("command", Route.MOVED),
                             (kind.INVESTIGATION, Route.MOVED), (kind.BUG, Route.MOVED),
                             (kind.ENHANCEMENT, Route.MOVED), (kind.FEATURE, Route.MOVED), (kind.TASK, Route.MOVED)):
            with self.subTest(maker=maker, route=route), ExitStack() as cleanup:
                if isinstance(maker, list_records.ReportKind):
                    keeper = owner = self.page_keeper(cleanup)
                    list_settings.write_routes(list_records.folder(keeper), {Family.INVESTIGATIONS: route})
                    identity, words = self.page_investigation(owner, maker)
                    expected = maker
                else:
                    fixture = test_investigation.InvestigationTests()
                    _ = cleanup.callback(fixture.doCleanups)
                    fixture.setUp()
                    keeper = test_investigation.LIST_KEEPER.id
                    owner = staff_rows_test_support.OWNER.id
                    _ = conf.path("producer_map").write_text(
                        f"{staff_rows_test_support.RUNNER.id}={staff_rows_test_support.OTHER.id}\n")
                    list_settings.write_routes(list_records.folder(keeper), {Family.INVESTIGATIONS: route})
                    if route is Route.MOVED:
                        with self.assertRaises(BrokenPipeError):
                            with the_list.file_cli_investigation(
                                    owner, "Check the build", "Why?", "The owner must complete the investigation.",
                                    staff.snapshot()):
                                raise BrokenPipeError
                    words = "Why?"
                    result, output, errors = fixture.command("file", "--title", "Check the build", "--question", words)
                    self.assertEqual((result, errors), (0, ""))
                    identity = output.strip()
                    expected = kind.INVESTIGATION
                item, = the_list.records(keeper)
                self.assertEqual(identity, item.id if route is Route.MOVED else "I1")
                key = f"investigation/{owner}/{identity}"
                report = item.report
                assert isinstance(report, list_records.ListReport)
                self.assertEqual((report.kind, report.evidence_key), (expected, key))
                record = investigation.load(owner, identity)
                self.assertEqual((record.id, record.question, report.words), (identity, words, words))
                if maker == "command" and route is Route.MOVED:
                    sources: list[Path] = []
                    self.assertEqual(investigation.records(owner, sources=sources), [record])
                    self.assertIn(list_records.item_store(keeper).path(identity), sources)
                    self.assertEqual(investigation.records(owner, states=(investigation.InvestigationState.READ,)), [])
                    self.assertEqual(investigation.records(owner, include_read=True), [record])
                folder = investigation.folder(owner)
                if route is Route.SOURCE:
                    self.assertEqual([path.stem for path in folder.glob("*.md")], [identity])
                else:
                    self.assertEqual(list(item.record_details), [key])
                    self.assertEqual(list(folder.glob("*.md")), [])
                    self.assertEqual(list((folder.parents[1] / "record-ids").glob("investigation.*")), [])

        with self.subTest(maker="edit an unsaved Bug"), ExitStack() as cleanup:
            owner = self.page_keeper(cleanup)
            list_settings.write_routes(list_records.folder(owner), {Family.INVESTIGATIONS: Route.MOVED,
                                                                    Family.QUESTIONS: Route.MOVED})
            request = replace(test_review_submissions.request(recipient=owner), request_id="r6-" + uuid4().hex,
                              page="studio", page_recipient=new_item_dialog.PageRecipient.PRODUCER)
            delivery = review_submissions.InitialDelivery()
            with (investigation.file_for_list(investigation.InvestigationPurpose.BUG_REPORT),
                  patch.object(the_list, "save_item", side_effect=OSError("Item write failed.")),
                  self.assertRaisesRegex(OSError, "Item write failed")):
                _ = review_submissions.submit(request, initial_delivery=delivery)
            question = replace(request, kind=new_item_dialog.SubmissionKind.QUESTION, words="Where is the menu?")
            saved = review_submissions.submit(question, initial_delivery=delivery)
            self.deliver_first(saved)

    def page_investigation(self, owner: staff.StaffId, maker: list_records.ReportKind) -> tuple[str, str]:
        kind = new_item_dialog.SubmissionKind
        native = kind.BUG if maker is list_records.ReportKind.BUG else kind.INVESTIGATION
        request = test_review_submissions.request(native, recipient=owner)
        words = "Check the menu.\nKeep every row."
        request = replace(request, words=words, kind=new_item_dialog.list_kind(maker.value.lower()) or native,
                          page="studio", page_recipient=new_item_dialog.PageRecipient.PRODUCER)
        delivery = review_submissions.InitialDelivery()
        with investigation.file_for_list({
            list_records.ReportKind.INVESTIGATION: investigation.InvestigationPurpose.LIST_INVESTIGATION,
            list_records.ReportKind.BUG: investigation.InvestigationPurpose.BUG_REPORT,
            list_records.ReportKind.ENHANCEMENT: investigation.InvestigationPurpose.ENHANCEMENT,
            list_records.ReportKind.FEATURE: investigation.InvestigationPurpose.FEATURE,
            list_records.ReportKind.TASK: investigation.InvestigationPurpose.TASK,
        }[maker]):
            if maker is list_records.ReportKind.INVESTIGATION:
                request = replace(request, request_id="r6-" + uuid4().hex)
                with patch.object(the_list, "_record_handoffs", side_effect=OSError("Handoff failed.")):
                    saved = review_submissions.submit(request, initial_delivery=delivery)
                self.deliver_first(saved)
            else:
                saved = review_submissions.submit(request, initial_delivery=delivery)
        review_actions.ensure_submission_list_item(saved.address)
        self.assertEqual(saved.path, list_records.item_store(owner).path(saved.id))
        target = review_items.read_reply_target(saved.path.parent, f"producer/{saved.id}", staff.snapshot())
        self.assertEqual(target.key, review_items.submission_review_key(saved))
        card, = review_items.records_by_key(saved.path.parent, target.key, staff.snapshot())
        self.assertEqual(card.id, target.id)
        if native is kind.BUG:
            history = review_items.LinkedInvestigationHistory(frozenset())
            cards = review_items.investigation_items(staff.snapshot(), history=history)
            self.assertEqual([item.key for item in cards], [target.key])
            with patch.object(list_records, "scan_list_records", wraps=list_records.scan_list_records) as scans:
                linked = review_items.investigation_items(staff.snapshot(), owners=(owner,),
                                                          linked_ids={owner: {saved.id, "L999"}})
                self.assertEqual([item.key for item in linked], [target.key])
                self.assertEqual(scans.call_count, 1)
            retry = review_submissions.submit(request, initial_delivery=delivery)
            self.assertEqual(retry.key, saved.key)
            image = base64.b64decode(test_review_submissions.PNG)
            self.assertTrue(review_submissions.attach_page_screenshot(saved.key, image))
            state = new_item_dialog.BugPageState("https://example.org", None, 1.0, (), (), "", False, "Menu")
            self.assertTrue(review_submissions.save_bug_page_state(
                saved, target.key, replace(request, page_state=state), lambda: False))
            found = review_submissions.locate_native_submission(saved.address, review_submissions.NoRequestFile())
            assert isinstance(found, review_submissions.LocatedSubmission)
            self.assertEqual((found.destination.id, found.details.images), (saved.id, (review_submissions.PAGE_SCREENSHOT,)))
            self.assertEqual(found.details.page_state, state)
            self.assertTrue(new_item_dialog.matches_reply_token(found.details, saved.reply_token))
        if maker in (list_records.ReportKind.BUG, list_records.ReportKind.FEATURE, list_records.ReportKind.ENHANCEMENT):
            words += "\n\n" + new_item_dialog.MOCKUP_FIRST
        return saved.id, words

    def deliver_first(self, saved: review_submissions.SavedSubmission) -> None:
        status = change_page.DeliveryStatus(review_link.review_root())
        with capture_sender("send_message") as sent:
            message = review_actions.prepare_submission_delivery(saved, saved.words, status)
            change_page.deliver(message, status)
            self.assertEqual(sent.call_count, 1)
            self.assertIn(saved.words, cast(str, sent.call_args.args[2]))

    def test_proposals(self) -> None:
        for maker, route in (("draft", Route.MOVED), ("form", Route.MOVED), ("decision", Route.MOVED),
                             ("improvement", Route.MOVED), ("improvement", Route.SOURCE), ("draft", Route.SOURCE)):
            with self.subTest(maker=maker, route=route), ExitStack() as cleanup:
                if maker == "decision":
                    keeper, owner, folder, identity = self.style_proposal(cleanup)
                else:
                    keeper = self.page_keeper(cleanup)
                    list_settings.write_routes(list_records.folder(keeper), {Family.PROPOSALS: route})
                    owner = test_review_submissions.OWNER
                    root = record_store.state_root().parent
                    folder = root / "issues"
                    folder.mkdir(exist_ok=True)
                    if maker == "form":
                        owner = keeper
                        folder = record_store.state_root() / owner / "proposals"
                        identity = self.form_proposal(owner)
                    elif maker == "draft":
                        draft = root / "draft.md"
                        path = folder / "Improve the menu.md"
                        body = "\nKeep both rows.\n\nUse the same order.\n"
                        _ = draft.write_text(f"---\ntags: [issue, proposal]\nproposed_by: {owner}\n---\n" + body)
                        arguments = ["number", "--draft-file", str(draft), str(path)]
                        with redirect_stdout(io.StringIO()) as output:
                            self.assertEqual(proposal_issue.main(arguments), 0)
                            self.assertEqual(proposal_issue.main(arguments), 0)
                        first, second = output.getvalue().splitlines()
                        self.assertEqual(first, second)
                        identity = first.split()[-1]
                        if route is Route.SOURCE:
                            self.assertEqual((identity, proposal_issue.read_proposal(path).value("proposal_id")), ("P1", "P1"))
                            continue
                        _ = draft.write_text(draft.read_text() + "Add a row.")
                        with self.assertRaisesRegex(FileExistsError, "already exists"):
                            _ = proposal_issue.publish_numbered_draft(path, draft, START.date())
                        self.assertEqual(proposal_issue.read_proposal(list_records.item_store(keeper).path(identity)).value("body"), body)
                    else:
                        doc = root / "checkout/production.md"
                        ledger = root / "checkout/improvements.md"
                        _ = doc.write_text(doc.read_text() + f"- **Improvement queue:** {ledger}\n")
                        arguments = ["add-improvement", owner, "Improve the menu"]
                        if route is Route.SOURCE:
                            _ = ledger.write_text(f"- 2026-12-01 {arguments[-1]} — proposed\n")
                            with redirect_stdout(io.StringIO()) as output:
                                self.assertEqual(decision_items.main(arguments), 0)
                                list_settings.write_routes(list_records.folder(keeper), {Family.PROPOSALS: Route.MOVED})
                                self.assertEqual(decision_items.main(arguments), 0)
                            first, second = output.getvalue().splitlines()
                            existing, = the_list.records(keeper)
                            self.assertEqual((first.split()[-1], second.split()[-1]), (str(existing.number), existing.id))
                            continue
                        _ = ledger.write_text("# Improvements\n")
                        with redirect_stdout(io.StringIO()) as output:
                            self.assertEqual(decision_items.main(arguments), 0)
                            self.assertEqual(decision_items.main(arguments), 0)
                        first, second = output.getvalue().splitlines()
                        self.assertEqual(first, second)
                        identity = first.split()[-1]
                        self.assertEqual(ledger.read_text(), "# Improvements\n")
                item, = the_list.records(keeper, include_closed=maker == "decision")
                self.assertEqual(identity, item.id)
                self.assertRegex(identity, r"^L[1-9][0-9]*$")
                assert isinstance(item.report, list_records.ListReport)
                self.assertEqual((item.report.kind, item.report.evidence_key),
                                 (list_records.ReportKind.PROPOSAL, f"proposal/{owner}/{identity}"))
                self.assertEqual(list(folder.glob("*.md")), [])
                self.assertEqual(list((record_store.state_root() / "record-ids").glob("proposal.*")), [])

    def form_proposal(self, owner: staff.StaffId) -> str:
        request = replace(test_review_submissions.request(new_item_dialog.SubmissionKind.PROPOSAL, recipient=owner),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.PRODUCER, words="Keep the menu.\nUse two rows.")
        delivery = review_submissions.InitialDelivery()
        saved = review_submissions.submit(request, initial_delivery=delivery)
        self.deliver_first(saved)
        repeat = review_submissions.submit(request, initial_delivery=delivery)
        self.assertEqual((repeat.key, repeat.words), (saved.key, request.words))
        found = review_submissions.locate_native_submission(saved.address, review_submissions.NoRequestFile())
        assert isinstance(found, review_submissions.LocatedSubmission)
        self.assertEqual(found.destination.path, list_records.item_store(owner).path(saved.id))
        self.assertTrue(new_item_dialog.matches_reply_token(found.details, saved.reply_token))
        card, = review_items.records_by_key(saved.path.parent, review_items.submission_review_key(saved), staff.snapshot())
        self.assertEqual(card.title, "Keep the menu.")
        return saved.id

    def style_proposal(self, cleanup: ExitStack) -> tuple[staff.StaffId, staff.StaffId, Path, str]:
        from scripts.style import style_proposals, test_style_proposals
        from scripts.style.style_reader_test_support import python_reader

        _ = cleanup.enter_context(python_reader())
        fixture = test_style_proposals.StyleProposalsTests()
        _ = cleanup.callback(fixture.doClassCleanups)
        fixture.setUpClass()
        _ = cleanup.callback(fixture.doCleanups)
        fixture.setUp()
        fixture.standing_units("names")
        keeper = fixture.configure_list_keeper().id
        list_settings.write_routes(list_records.folder(keeper), {Family.PROPOSALS: Route.MOVED})
        with fixture.ledger() as ledger, redirect_stdout(io.StringIO()):
            first = fixture.hold(ledger, rule=fixture.always)
            writer = style_proposals.decision_writer(ledger, fixture.proposals, "parent")
            key = style_proposals.DecisionKey(first.rule, "alpha", first.rule_blob)
            path = style_proposals.file_decision(writer, key, (first,)).issue
            self.assertEqual(writer.create(key, (first,), {}), path)
            second = fixture.hold(ledger, rule=fixture.always, line=2)
            self.assertEqual(style_proposals.file_decision(writer, key, (second,)).issue, path)
            self.assertEqual({row.finding_id for row in ledger.proposal_findings(path)}, {first.finding_id, second.finding_id})
            issue = proposal_issue.read_proposal(path)
            self.assertEqual((issue.value("approved_by"), issue.value("stage")), (f"rule {first.rule}", "active"))
            _ = proposal_issue.edit(path, {"status": "closed"}, START.date())
            closed = list_records.load(keeper, path.stem)
            self.assertEqual(closed.state, list_records.ItemState.CLOSED)
            self.assertEqual(proposal_issue.read_proposal(path).value("approved_by"), f"rule {first.rule}")
            assert writer.owner is not None
            return keeper, writer.owner, fixture.proposals, path.stem

    def test_efficiency(self) -> None:
        class StopAfterFirst(io.StringIO):
            @override
            def flush(self) -> None:
                raise InterruptedError("The report stopped after one candidate.")

        for route, stop in ((Route.MOVED, False), (Route.MOVED, True), (Route.SOURCE, False)):
            with self.subTest(route=route, stop=stop), ExitStack() as cleanup:
                keeper = self.page_keeper(cleanup)
                list_settings.write_routes(list_records.folder(keeper), {Family.EFFICIENCY: route})
                root = record_store.state_root().parent
                note = root / "nightly.md"
                environment = {"NIGHTLY_REVIEW_NOTE": str(note), "NEXT_STATE_DIR": str(root / "next")}
                _ = cast(object, cleanup.enter_context(patch.dict(os.environ, environment)))
                _ = write_config_fixture(conf.path("nightly_review"))
                ledger = candidates.state_root() / "ledger.md"
                ledger.parent.mkdir(parents=True, exist_ok=True)
                original = "# Improvements\n"
                _ = ledger.write_text(original)
                doc = root / "checkout/production.md"
                _ = doc.write_text(doc.read_text() + f"- **Efficiency ledger:** {ledger}\n")
                report = root / "2026-12-01/report.md"
                report.parent.mkdir()
                _ = report.write_text("# Save tokens\n**Target:** menu\n**Gain per week:** 5% of tokens.\n"
                                      + "**Also found:**\n- **Reduce waits.** [gain/week: 12 min]\n"
                                      + "**Noted:**\n- **Share labels.**\n")
                first = StopAfterFirst()
                if stop:
                    with redirect_stdout(first):
                        self.assertEqual(candidates.record(report), 1)
                    self.assertEqual(len(the_list.records(keeper)), 1)
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(candidates.record(report), 0)
                members = staff.snapshot()
                if route is Route.SOURCE:
                    cards = review_items.efficiency_items(members, (doc,), zone=user_zone())
                    self.assertEqual([card.id for card in cards], ["builds/E2", "builds/E3", "builds/E4"])
                    list_settings.write_routes(list_records.folder(keeper), {Family.EFFICIENCY: Route.MOVED})
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(candidates.record(report), 0)
                    self.assertEqual({item.reviews[0] for item in the_list.records(keeper)}, {card.key for card in cards})
                    continue
                with redirect_stdout(io.StringIO()) as repeat:
                    self.assertEqual(candidates.record(report), 0)
                self.assertEqual(repeat.getvalue().strip(), "nothing new to record")
                items = sorted(the_list.records(keeper), key=lambda item: item.number)
                self.assertEqual(len(items), 3)
                self.assertEqual((first.getvalue() + output.getvalue()).splitlines(),
                                 [f"{item.id} {item.title}" for item in items])
                self.assertEqual(ledger.read_text(), original)
                self.assertEqual(efficiency_reviews.read(ledger), {})
                cards = review_items.efficiency_items(members, (doc,), zone=user_zone())
                self.assertEqual({card.id for card in cards}, {f"builds/{item.id}" for item in items})
                for item in items:
                    self.assertRegex(item.id, r"^L[1-9][0-9]*$")
                    self.assertEqual(list_records.item_type(item), list_records.ItemType.PROPOSAL)
                    self.assertEqual(item.tags, (list_records.Tag("efficiency"),))
                    assert isinstance(item.report, list_records.ListReport)
                    key = f"efficiency/{test_review_submissions.OWNER}/{item.id}"
                    self.assertEqual((item.report.kind, item.report.evidence_key), (list_records.ReportKind.EFFICIENCY, key))
                    self.assertEqual(list(item.record_details), [key])
                    target = review_items.read_reply_target(root, f"builds/{item.id}", members)
                    card, = review_items.records_by_key(root, key, members)
                    self.assertEqual((target.key, card.title), (key, item.title))
                with redirect_stdout(io.StringIO()) as table:
                    self.assertEqual(candidates.main([]), 0)
                rows = table.getvalue().splitlines()[2:]
                self.assertEqual([row.split("|")[4].strip() for row in rows], ["Reduce waits", "Save tokens", "Share labels"])
                self.assertIn(table.getvalue(), note.read_text())
