"""Check that Review saves each work question and reply on the same List item."""
from __future__ import annotations

from scripts.production import investigation, list_destination, list_exchange, list_records
from scripts.production.issues import Issue
from scripts.review_links import change_page, images, image_store, review_actions, review_items
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW, OWNER


class WorkQuestionTests(ListPageFixture):
    def check_reply(self, item: list_records.ListItem) -> None:
        saved = list_records.load(MORTY.id, item.id)
        assert saved.conversation is not None
        question, = saved.conversation.messages
        self.assertEqual(question.words, "Which check failed?")
        self.assertEqual(saved.conversation.turn, OWNER.id)
        self.answer_studio_followup(saved, words="The window check failed.", minutes_ago=0)
        updated = list_records.load(MORTY.id, item.id)
        assert updated.conversation is not None
        ask, reply = updated.conversation.messages
        self.assertEqual(ask, question)
        self.assertEqual(reply.reply_to, question.id)
        self.assertEqual(reply.words, "The window check failed.")
        self.assertIs(updated.conversation.turn, list_exchange.ConversationTurn.NATE)
        self.assertIn(question.id, list_records.unread_answer_ids(updated))
        if item.state in list_records.MARKABLE_STATES:
            self.assertIn(list_records.ItemMark.NEW_ANSWER, updated.marks)

    def test_change(self) -> None:
        item, page, status = self.linked_change_records()
        before = page.review_list.read_bytes()
        self.save_linked_change_request(item, status, "C1", "question", "Which check failed?")
        self.check_reply(item)
        self.assertEqual(page.review_list.read_bytes(), before)

    def test_picture(self) -> None:
        item = self.add("Check the picture")
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        record: image_store.ImageRecord = {
            "id": "123456abcdef", "owner": OWNER.id, "registered_at": NOW.isoformat(),
            "list_item": item.id, "list_keeper": MORTY.id, "title": item.title,
            "file": "check.png", "subject": "Window", "look_for": ["Check the window."],
        }
        folder = images.images_root(root) / record["id"]
        folder.mkdir(parents=True)
        image_store.write_record(folder, record)
        delivery = images.ask_question(root, record["id"], "Which check failed?", status)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertIn("the_list.py answer", delivery.message)
        _ = images.ask_question(root, record["id"], "Which check failed?", status)
        self.check_reply(item)
        self.assertEqual(image_store.read_record(folder), record)

    def check_review(self, kind: review_items.ReviewType) -> None:
        item = self.add("Check the window")
        destination = list_destination.ListDestination(MORTY.id, item.number)
        path = self.root / "record.md"
        source: review_items.ReviewSource
        if kind in review_items.INVESTIGATION_TYPES:
            record = investigation.Investigation("I1", OWNER.id, item.title, investigation.InvestigationState.OPEN,
                NOW.isoformat(), "", "", "", "", kind=investigation.InvestigationKind(kind.value),
                list_destination=destination)
            source = review_items.InvestigationSource(record, path)
        elif kind is review_items.ReviewType.PROPOSAL:
            source = review_items.ProposalSource(Issue(path, {}))
        else:
            source = review_items.EfficiencySource(path, "Check the window")
        review = review_items.ReviewItem(f"{kind.value}/1", "1", kind, OWNER.id, OWNER.id, item.title,
            review_items.ReviewState.OPEN, review_items.ReviewTimes(NOW, NOW), (), ("question",), source,
            moved_report=destination)
        status = change_page.DeliveryStatus(self.root / "reviews")
        submit = (review_actions.investigation_action if isinstance(source, review_items.InvestigationSource)
                  else review_actions.decision_action)
        delivery, _ = submit(review, "question", "Which check failed?", status)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertIn("the_list.py answer", delivery.message)
        self.check_reply(item)
        self.assertFalse(path.exists())

    def test_investigation(self) -> None:
        self.check_review(review_items.ReviewType.INVESTIGATION)

    def test_bug(self) -> None:
        self.check_review(review_items.ReviewType.BUG)

    def test_proposal(self) -> None:
        self.check_review(review_items.ReviewType.PROPOSAL)

    def test_efficiency(self) -> None:
        self.check_review(review_items.ReviewType.EFFICIENCY)
