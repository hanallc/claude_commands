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
from scripts.lib import atomic_file, conf
from scripts.lib.user_zone import user_zone
from scripts.nightly_review import candidates
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import change_review, family_move, proposal_issue, record_store
from scripts.production import investigation, staff_rows_test_support, test_investigation
from scripts.production import list_records, list_settings, staff, the_list, update_registration as questions
from scripts.production.list_settings import Family, Route
from scripts.review_links import decision_items, efficiency_reviews
from scripts.review_links import change_page, review_actions, review_items, review_link
from scripts.review_links.review_links_test_support import capture_sender
from scripts.review_links import new_item_dialog, review_submissions, test_answer_sources, test_review_submissions
from scripts.review_links.test_answer_sources import ASKER, FILED, KEEPER, MEMBERS, OWNER, START


class ProcessStop(BaseException):
    """Stop a write without the normal recovery for an exception."""


class OldNumbersEndTests(unittest.TestCase):
    def test_questions(self) -> None:
        for maker, route in (("ask", Route.MOVED), ("page", Route.MOVED), ("refusal", Route.MOVED),
                             ("registration", Route.MOVED), ("registration", Route.SOURCE),
                             ("reservation", Route.MOVED), ("receipt", Route.MOVED), ("migration", Route.MOVED)):
            with self.subTest(maker=maker, route=route), ExitStack() as cleanup:
                if maker in ("page", "reservation", "receipt"):
                    keeper, record = self.page_question(cleanup, maker)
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
                    if maker == "ask":
                        target = review_items.read_reply_target(root, f"{OWNER.name}/{identity}", MEMBERS)
                        self.assertEqual(target.key, questions.staff_question_source_key(record))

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
            if maker == "migration":
                def stop_list_write() -> None:
                    raise ProcessStop()

                with self.assertRaises(ProcessStop):
                    questions.store_questions(scope, [entry.copy()], identities, write_list=stop_list_write)
                saved, = the_list.records(KEEPER.id)
                self.assertEqual(saved.title, entry["text"])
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

    def page_question(self, cleanup: ExitStack, maker: str) -> tuple[staff.StaffId, questions.QuestionRecord]:
        keeper = self.page_keeper(cleanup)
        list_settings.write_routes(list_records.folder(keeper), {Family.QUESTIONS: Route.MOVED})
        request = replace(test_review_submissions.request(new_item_dialog.SubmissionKind.QUESTION, recipient=keeper),
                          request_id="r6-" + uuid4().hex, page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)

        def send() -> review_submissions.SavedSubmission:
            return review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())

        if maker == "reservation":
            with patch.object(the_list, "save_item", side_effect=ProcessStop()), self.assertRaises(ProcessStop):
                _ = send()
            key = f"submission/question/{request.request_id}-question-{keeper}"
            reserved = the_list.exchange_reservation(key)
            assert isinstance(reserved, the_list.ExchangeDestination)
            saved = send()
            store = list_records.item_store(reserved.destination.keeper)
            self.assertEqual(saved.path, store.path(f"L{reserved.destination.number}"))
        elif maker == "receipt":
            failed: list[Path] = []

            def write_until_receipt(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
                if path.suffix == ".saved" and not failed:
                    failed.append(path)
                    raise OSError("The receipt write failed.")
                atomic_file.write_text_atomic(path, text, new_file_mode=new_file_mode)

            with patch.object(the_list, "write_text_atomic", write_until_receipt):
                saved = send()
            self.assertEqual(len(failed), 1)
        else:
            saved = send()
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
                    _ = (fixture.root / "config/producer_map.conf").write_text(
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
                    _ = cleanup.enter_context(patch.object(test_review_submissions, "OWNER", staff.StaffId(str(uuid4()))))
                    keeper = self.page_keeper(cleanup)
                    if route is Route.MOVED:
                        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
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
                if maker == "form":
                    self.assertEqual((list_records.item_type(item), item.requested_by),
                                     (list_records.ItemType.PROPOSAL, list_records.RequestedBy.NATE))
                else:
                    self.assertEqual((list_records.item_type(item), item.requested_by),
                                     (list_records.ItemType.PROPOSAL if maker == "draft" else list_records.ItemType.ENHANCEMENT, owner))
                self.assertEqual(list(folder.glob("*.md")), [])
                self.assertEqual(list((list_records.folder(keeper).parents[1] / "record-ids").glob("proposal.*")), [])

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
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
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
            working = list_records.load(keeper, path.stem)
            self.assertEqual((working.state, list_records.shown_step(working)),
                             (list_records.ItemState.WORKING, list_records.WorkStep.WRITING))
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

        for route, stop, model in ((Route.MOVED, False, list_settings.Model.NEW),
                                   (Route.MOVED, True, list_settings.Model.NEW),
                                   (Route.MOVED, False, list_settings.Model.OLD),
                                   (Route.SOURCE, False, list_settings.Model.NEW)):
            with self.subTest(route=route, stop=stop, model=model), ExitStack() as cleanup:
                _ = cleanup.enter_context(patch.object(test_review_submissions, "OWNER", staff.StaffId(str(uuid4()))))
                keeper = self.page_keeper(cleanup)
                list_settings.write_model(list_records.folder(keeper), model)
                list_settings.write_routes(list_records.folder(keeper), {Family.EFFICIENCY: route})
                root = record_store.state_root().parent
                note = root / "nightly.md"
                environment = {"NIGHTLY_REVIEW_NOTE": str(note), "NEXT_STATE_DIR": str(root / "next"),
                               "XDG_STATE_HOME": str(root / ".local/state")}
                _ = cast(object, cleanup.enter_context(patch.dict(os.environ, environment)))
                _ = write_config_fixture(conf.path("nightly_review"))
                ledger = root / ".local/state/nightly-review/ledger.md"
                self.assertEqual(ledger.parent, candidates.state_root())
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
                    with patch.object(change_review, "lists_directory", return_value=root / "change-review"):
                        plan = family_move.make_plan(Family.EFFICIENCY)
                        for write in family_move.missing_words(plan).values():
                            write.save()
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
                    if model is list_settings.Model.OLD:
                        self.assertEqual(list_records.item_type(item), list_records.ItemType.PROPOSAL)
                    else:
                        self.assertEqual((list_records.item_type(item), item.requested_by),
                                         (list_records.ItemType.ENHANCEMENT, test_review_submissions.OWNER))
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
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(candidates.main(["outcome", items[0].id, "declined"]), 0)
                closed = list_records.load(keeper, items[0].id)
                self.assertEqual((closed.state, closed.closing_words),
                                 (list_records.ItemState.CLOSED, "The efficiency ledger records: declined."))
                self.assertEqual(ledger.read_text(), original)
                self.assertEqual(efficiency_reviews.read(ledger), {})

    def test_changes(self) -> None:
        import tempfile
        from contextvars import Context
        from scripts.lib import copy_record, scratch
        from scripts.lib.git_test_support import fixture_git_environment
        from scripts.lint.memory_test_support import config_environment
        from scripts.production import change_review, delivery_store, item_changes, merge_records, next_item, old_changes, test_change_review
        from scripts.production.change_review_test_support import fixture_image, pictured_review_lines
        from scripts.production.staff_test_support import foreign_hostname
        from scripts.review_links import image_store

        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment = staff.child_environment(fixture_git_environment(home))
        for name in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "UNIT_RUN_DIR"):
            _ = environment.pop(name, None)
        environment.update(config_environment(home / "config"))
        environment.update(HOME=str(home), NOTIFY_STATE_DIR=str(home / "notify"))
        environment.update({copy_record.ROOT_ENV: str(home / "scratch"), copy_record.COPIES_ENV: str(home / "copies"),
                            scratch.HOLDS_ENV: str(home / "holds.json")})
        _ = cast(object, self.enterContext(patch.dict(os.environ, environment, clear=True)))
        self.enterContext(foreign_hostname())
        self.enterContext(accepting_console_text())
        fixture = test_change_review.ProducerFixture()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        keeper = test_change_review.KEEPER_ID
        _ = conf.path("console").write_text(f"page.list.owner={keeper}\nowner.default={fixture.unit.id}\n")
        folder = list_records.folder(keeper)
        list_settings.write_model(folder, list_settings.Model.NEW)
        list_settings.write_routes(folder, {Family.CHANGES: Route.MOVED})
        work = the_list.add(keeper, "Check the panel", owner=fixture.unit.id, source="test", changes={})
        path = fixture.listing
        _ = path.write_text(change_review.BODY)
        original = path.read_bytes()
        members = staff.snapshot()
        image = fixture_image()
        line = change_review.Visible("The panel opens", "Click", "A panel", image=image,
                                     work_item=change_review.WorkListItem(work.id))
        change = change_review.PublicationChange(line, change_review.UnresolvedSource(), fixture.unit.id, "a" * 40, "")
        second = replace(change, item=replace(line, change="The panel closes"))
        separate = replace(change, item=change_review.Visible("Save the result", "Save", "Saved", image=image),
                           checkpoint="b" * 40)

        def publish(*entries: change_review.PublicationChange) -> list[str]:
            return change_review.append_rows(path, entries, change_review.today(), entries[0].checkpoint,
                                             fixture.doc, record=members, repo=fixture.repo, bind_items=True)

        before = the_list.records(keeper)
        preview = change_review.append_rows(path, [change, second, separate], change_review.today(), change.checkpoint,
            fixture.doc, record=members, repo=fixture.repo, bind_items=True,
            rehearsal=change_review.ListRehearsal.of(home))
        self.assertEqual(the_list.records(keeper), before)
        first, later = publish(change, second)
        self.assertEqual(preview[:2], [first, later])
        task_preview, = change_review.append_rows(path, [separate], change_review.today(), separate.checkpoint,
            fixture.doc, record=members, repo=fixture.repo, bind_items=True,
            rehearsal=change_review.ListRehearsal.of(home))
        new, = publish(separate)
        self.assertEqual(publish(change, second), [])
        saved, task = sorted(the_list.records(keeper), key=lambda item: item.number)
        self.assertEqual((saved.title, saved.owner, saved.state, saved.item_type),
                         (work.title, work.owner, work.state, work.item_type))
        key = f"change/{work.owner}/{work.id}/aaaaaaaa"
        self.assertEqual([change_review.row_id(row) for row in (first, later, new)],
                         [key, key + "-2", f"change/{task.owner}/{task.id}/bbbbbbbb"])
        self.assertEqual(task.item_type, list_records.ItemType.TASK)
        self.assertEqual((task.state, task.eta, task.next_step),
                         (list_records.ItemState.DELIVERED, list_records.EtaStatus.DELIVERED, separate.item.how()))
        self.assertEqual(task_preview, new)
        self.assertEqual([report.words for report in list_records.item_reports(saved)], [line.change, second.item.change])
        self.assertEqual(set(saved.record_details), {key, key + "-2"})
        self.assertEqual([file.stem for file in sorted(folder.glob("L*.md"))], [work.id, task.id])
        root = fixture.root / "links"
        card, = review_items.records_by_key(root, key + "-2", members)
        self.assertEqual(card.title, second.item.change)
        self.assertEqual(review_items.read_reply_target(root, key, members).title, line.change)
        self.assertIn(second.item.change, next_item.show_change(key + "-2", "top"))
        self.assertEqual({entry.key for entry in change_review.change_queue(path, change_review.WholeReviewList.ALL_ROWS).entries},
                         {key, key + "-2", task.reviews[0]})

        _ = fixture.git("checkout", "-b", "old-branch")
        message = pictured_review_lines(f"checkpoint(old-branch): panel\n\nChange-Review-Item: {work.id}\n"
                                        + "Change-Review: Ready change | Read | Ready")
        _ = fixture.git("commit", "--allow-empty", "-m", message)
        source = fixture.git("rev-parse", "HEAD")
        _ = fixture.git("checkout", "-b", "integration", "main")
        _ = fixture.git("merge", "--no-ff", "old-branch", "-m", "Merge old-branch into integration")
        merge = fixture.git("rev-parse", "HEAD")
        _ = merge_records.record_delivery(fixture.repo, merge_records.DeliveryKind.MERGE, source, merge + "^1",
                                          merge, "integration")
        save = the_list.save_item

        def stop_write(store: record_store.NumberedRecords, item: list_records.ListItem) -> None:
            if item.id == stopped_item:
                raise list_records.ListError("The item write stopped.")
            save(store, item)

        stopped_item = work.id
        with patch.object(the_list, "save_item", new=stop_write), self.assertRaisesRegex(
                change_review.ReviewListWriteFailed, "The item write stopped"):
            _ = change_review.add_changes(fixture.repo, fixture.doc, "integration", merge)
        # An entry of a push before List 6034 has only the words of its record.
        with patch.object(change_review, "_valid_unit_commits", return_value=[]):
            entry, = change_review.add_changes(fixture.repo, fixture.doc, "integration", merge)
        self.assertIn((work.id, merge[:8]), change_review.unfilled_entries())
        self.assertEqual(change_review.add_changes(fixture.repo, fixture.doc, "integration", merge), [])

        def taken_back(entry: str, previous: list_records.ListItem) -> list_records.ListItem:
            """The item keeps the change as withdrawn. All other content stays the same."""
            item, key = list_records.load(keeper, work.id), change_review.row_id(entry)
            self.assertNotIn(key, previous.record_details)
            self.assertTrue(item.record_details[key].get("withdrawn"))
            self.assertNotIn(key, {row["#"] for row in change_review.pending(path)})
            details = {name: value for name, value in item.record_details.items() if name != key}
            self.assertEqual(item.log[-1].what,
                             "Withdrawn: The change did not reach main, so it is taken off its item")
            self.assertEqual(replace(item, record_details=details, log=item.log[:-1],
                later_reports=tuple(report for report in item.later_reports if report.evidence_key != key),
                reviews=tuple(link for link in item.reviews if link != key)), previous)
            return item

        fill = replace(change, item=replace(line, change="Ready change"), checkpoint=merge, entry_fill=True)
        filled, = publish(fill)
        self.assertEqual(change_review.row_id(filled), change_review.row_id(entry))
        self.assertEqual(list_records.load(keeper, work.id).later_reports[-1].words, fill.item.change)
        self.assertNotIn((work.id, merge[:8]), change_review.unfilled_entries())
        result, = change_review.take_back_changes([merge], fixture.doc)
        self.assertIn(change_review.row_id(entry), result)
        withdrawn = taken_back(entry, saved)
        entry, = change_review.add_changes(fixture.repo, fixture.doc, "integration", merge)
        self.assertEqual(list_records.load(keeper, work.id).later_reports[-1].words, fill.item.change)
        self.assertNotIn((work.id, merge[:8]), change_review.unfilled_entries())
        result, = change_review.take_back_changes([merge], fixture.doc)
        self.assertIn(change_review.row_id(entry), result)
        withdrawn = taken_back(entry, withdrawn)

        request = uuid4().hex
        command = ("add", "--production", "top", "--list", str(path), "--repo", str(fixture.repo),
                   "--item", work.id, "--change", "The panel shows a date", "--check", "Open the panel",
                   "--see", "The date", "--image", image, "--request-id", request)
        code, output, error = test_change_review.run(*command)
        added_key = f"change/{work.owner}/{work.id}/{request[:8]}"
        self.assertEqual((code, output.strip()), (0, added_key), error)
        code, _, error = test_change_review.run(*command)
        self.assertEqual(code, 1)
        self.assertIn("the add request is already saved", error)
        added = list_records.load(keeper, work.id)
        self.assertEqual([report.evidence_key for report in added.later_reports],
                         [report.evidence_key for report in withdrawn.later_reports]
                         + [added_key])
        code, shown, error = test_change_review.run("show", "--row", work.id)
        self.assertEqual(code, 0, error)
        self.assertIn("The panel shows a date", shown)
        self.assertEqual(old_changes.run(fixture.doc, old_changes.ListNames({}, "top"), write=True, examples=1),
                         ["Changes are on the List now, so this command wrote nothing."])

        @item_changes.session
        def concurrent_add() -> None:
            same = replace(separate, item=replace(separate.item, change="Print the result"), checkpoint="c" * 40)
            _ = change_review.entry_keys()
            _ = Context().run(publish, same)
            self.assertEqual(publish(same), [])

        concurrent_add()
        self.assertEqual([row["Change"] for row in change_review.pending(path) if "cccccccc" in row["Merged"]],
                         ["Print the result"])

        record = replace(change, checkpoint="d" * 40, item=replace(line, change=delivery_store.ENTRY_CHANGE,
                         check=delivery_store.ENTRY_CHECK, see=delivery_store.ENTRY_SEE, from_record=True))
        other = replace(record, checkpoint="d" * 8 + "e" * 32,
                        item=replace(record.item, work_item=change_review.WorkListItem(task.id)))
        original_entry, = publish(record)
        other_entry, = publish(other)

        @item_changes.session
        def concurrent_removal() -> None:
            _ = change_review.unfilled_entries()
            removed = Context().run(change_review.remove_changes, record.checkpoint, fixture.doc)
            self.assertEqual(removed, [change_review.row_id(original_entry)])
            self.assertEqual(publish(replace(fill, checkpoint=record.checkpoint)), [])

        concurrent_removal()
        self.assertTrue(list_records.load(keeper, work.id).record_details[change_review.row_id(original_entry)].get("withdrawn"))
        self.assertFalse(list_records.load(keeper, task.id).record_details[change_review.row_id(other_entry)].get("withdrawn"))

        def scan(sha: str, *entries: change_review.PublicationChange) -> list[str]:
            return change_review.append_rows(path, entries, change_review.today(), sha, fixture.doc,
                record=members, repo=fixture.repo, bind_items=True, merge_changes=entries)

        left = replace(change, item=replace(line, change="Save the panel"), checkpoint="1" * 40)
        right = replace(left, item=replace(left.item, work_item=change_review.WorkListItem(task.id)), checkpoint="2" * 40)
        stopped_item = task.id
        with patch.object(the_list, "save_item", new=stop_write), self.assertRaises(list_records.ListError):
            _ = scan("3" * 40, left, right)
        first_saved = list_records.load(keeper, work.id)
        prior, resumed = Context().run(scan, "3" * 40, left, right)
        self.assertEqual(change_review.row_id(prior), f"change/{work.owner}/{work.id}/33333333")
        self.assertEqual(list_records.load(keeper, work.id), first_saved)
        self.assertEqual(change_review.row_id(resumed), f"change/{task.owner}/{task.id}/33333333")
        self.assertEqual([row["Item"] for row in change_review.pending(path) if row["Change"] == left.item.change],
                         [work.id, task.id])

        checks = replace(change, item=replace(line, change="Show the total"))
        keyboard = replace(checks, item=replace(checks.item, check="Press Enter"))
        _ = scan("4" * 40, checks, keyboard)
        self.assertEqual([row["How to check"] for row in change_review.pending(path) if row["Change"] == checks.item.change],
                         [checks.item.how(), keyboard.item.how()])
        self.assertEqual(scan("4" * 40, checks, keyboard), [])

        mouse = replace(checks, item=replace(checks.item, change="Show the count"))
        keys = replace(keyboard, item=replace(keyboard.item, change=mouse.item.change, image=fixture_image()))
        picture = root / image_store.CHANGE_FOLDER / image
        missing = picture.with_name("held-picture")
        _ = picture.rename(missing)
        try:
            _ = change_review.append_rows(path, [mouse, keys], change_review.today(), "5" * 40, fixture.doc,
                record=members, repo=fixture.repo, bind_items=True, merge_changes=[mouse, keys],
                on_image_problem=lambda entry, message: self.assertEqual(entry, mouse, message))
        finally:
            _ = missing.rename(picture)
        restored, = scan("5" * 40, mouse, keys)
        self.assertIn(mouse.item.how(), restored)
        self.assertEqual([row["How to check"] for row in change_review.pending(path) if row["Change"] == mouse.item.change],
                         [keys.item.how(), mouse.item.how()])

        named = replace(change, item=replace(line, change="Display a date"))
        copy = replace(named, checkpoint="6" * 40)
        unnamed = replace(separate, item=replace(separate.item, change=named.item.change, check=line.check, see=line.see))
        written = scan("7" * 40, unnamed, named, copy)
        self.assertEqual(len(written), 2)
        self.assertEqual(scan("7" * 40, unnamed, named, copy), [])
        self.assertEqual(path.read_bytes(), original)
        legacy = the_list.add(keeper, "Bug: check the menu", owner=fixture.unit.id, source="test", changes={})
        store = list_records.item_store(keeper)
        with store.locked():
            the_list.save_item(store, replace(legacy, item_type=list_records.NoItemType.ABSENT))
        _ = publish(replace(change, entry=3, item=replace(line, change="Open the menu", work_item=change_review.WorkListItem(legacy.id))))
        self.assertEqual(list_records.load(keeper, legacy.id).item_type, list_records.ItemType.BUG)

        pending = replace(separate, checkpoint=source, item=replace(separate.item, change="Keep the draft", from_record=True))
        early, = change_review.append_rows(path, [pending], change_review.today(), merge, fixture.doc,
            record=members, repo=fixture.repo, bind_items=True, before_push=True)
        early_key = change_review.row_id(early)
        identity = early_key.split("/")[2]
        proving = list_records.load(keeper, identity)
        self.assertEqual((proving.state, proving.eta, list_records.shown_step(proving)),
                         (list_records.ItemState.WORKING, list_records.EtaStatus.NO_ETA_YET, list_records.WorkStep.PROVING))
        _ = fixture.git("push", "origin", "HEAD:main")
        for attempt in range(2):
            with self.subTest(scan=attempt):
                _ = change_review.list_ready_rows(fixture.repo, fixture.doc, "main", review_list=path, record=members)
                delivered = list_records.load(keeper, identity)
                self.assertEqual((delivered.state, delivered.eta, delivered.next_step, len(delivered.log)),
                                 (list_records.ItemState.DELIVERED, list_records.EtaStatus.DELIVERED,
                                  pending.item.how(), len(proving.log) + 1))
        closing, = publish(replace(change, checkpoint="8" * 40))
        closing_key = change_review.row_id(closing)
        self.assertIn(closing_key, list_records.load(keeper, work.id).reviews)
        follower = the_list.add(keeper, "Check the saved panel", owner=fixture.unit.id, source="test", changes={
            "item_type": list_records.ItemType.TASK,
            "blocked_by": (list_records.ItemDependency(work.number, the_list.AFTER_CONDITION),)})
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            _ = the_list.close(keeper, work.id, "The panel works.", source="test")
        self.assertEqual(list_records.load(keeper, follower.id).state, list_records.ItemState.WORKING)
        closed = item_changes.cells(list_records.load(keeper, work.id), closing_key)
        self.assertEqual(change_review.current_verdict(closed).kind, change_review.ChangeVerdictKind.WORKS)
        self.assertEqual(path.read_bytes(), original)
