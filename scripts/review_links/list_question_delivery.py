"""Send List questions and read their delivery state."""
from __future__ import annotations

import hashlib
import json
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

from scripts.production import list_records
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import delivery_state, the_list, staff
from scripts.review_links import change_page, list_draft, page_question, question_record


@dataclass(frozen=True)
class WaitingForAnswer:
    """Each unanswered question reached the producer or has a live or scheduled send."""


@dataclass(frozen=True)
class QuestionAttention:
    failed: frozenset[str] = frozenset()


def question_visibility(keeper: staff.StaffId, item: list_records.ListItem,
                        status: change_page.DeliveryStatus, *, answer_seen: bool | None = None
                        ) -> WaitingForAnswer | QuestionAttention:
    """Read the published state of each unanswered question."""
    unanswered = tuple(question for question in item.questions if question.answer is None)
    if not unanswered:
        return WaitingForAnswer() if the_list.native_answer_pending(item) else QuestionAttention()
    if answer_seen is None:
        answer_seen = the_list.question_can_mark_read(item, list_records.unread_answer_ids(item))
    waiting = item.question_kind is list_records.NoQuestionItem.ORDINARY or not answer_seen
    failed: set[str] = set()
    for question in unanswered:
        target = list_question_target(keeper, item, question.recipient_id(keeper))
        delivery = change_page.published_question_delivery_view(status, target.saved(question))
        waiting &= delivery.state.waits
        if delivery.state is delivery_state.QuestionSendState.FAILED:
            failed.add(question.question_id)
    return WaitingForAnswer() if waiting else QuestionAttention(frozenset(failed))


def _require_question_receiver(shown: the_list.ListQuestionSignature | the_list.ListQuestionRoute,
                               receiver: the_list.ListQuestionReceiver) -> None:
    if shown is not the_list.ListQuestionRoute.CURRENT and shown != receiver.signature:
        raise question_record.AnswerRefused("The question recipient changed. Check it again before sending.")


def _prepared_question_receiver(path: Path, request: list_records.PageRequest, routing: the_list.ListQuestionRouting
                                ) -> the_list.ListQuestionReceiver | the_list.ListQuestionRoute:
    try:
        saved = delivery_state.read_fields(path)
    except FileNotFoundError:
        return the_list.ListQuestionRoute.CURRENT
    prepared = saved.get("request")
    if prepared != the_list.request_fields(request):
        raise list_records.ListError("this request already has a different action or words")
    recipient = question_record.read_recipient(saved)
    if recipient is question_record.DefaultQuestionRecipient.PAGE:
        raise list_records.ListError("the prepared question has no recipient")
    receiver = routing.name_recipient(recipient)
    name = saved.get("receiver_name")
    return replace(receiver, name=name) if isinstance(name, str) else receiver


def ask_question(
    keeper: staff.StaffId, identity: str, request: list_records.PageRequest, status: change_page.DeliveryStatus, *,
    shown: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT,
    seen: list_records.UnreadUpdate | list_records.NoUnreadUpdate | the_list.ReadCurrentUpdate = the_list.ReadCurrentUpdate.CURRENT,
) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    """Check the shown recipient and save the question before delivery."""
    if request.action != "question" or not request.words.strip() or len(request.words) > 10000:
        raise question_record.AnswerRefused("Enter a question first.")
    request = replace(request, words=request.words.strip())
    store = list_draft.list_records(keeper, list_records.ListError)
    with status.locked(), store.locked():
        item = list_records.load(keeper, identity)
        previous = the_list.previous_page_request(item, request)
        if item.state == list_records.ItemState.CLOSED:
            if isinstance(previous, list_records.QuestionRequestReceipt):
                return change_page.NoMessageDelivery()
            raise question_record.AnswerRefused("This item is Closed.")
        request_key = json.dumps([str(store.path(item.id).resolve()), list_records.request_id(request.request)]).encode()
        preparation = status.root / (".review-link-list-ask-" + hashlib.sha256(request_key).hexdigest())
        if isinstance(previous, list_records.QuestionRequestReceipt):
            question = next((saved for saved in item.questions
                             if saved.question_id == previous.question_id and saved.answer is None), None)
            if question is None:
                return change_page.NoMessageDelivery()
            recipient = question.recipient_id(keeper)
            delivery = _claim_question(the_list.ListQuestionStore(keeper, request, ask_recipient=recipient),
                                       item, question.words, recipient, status)
            with suppress(OSError):
                preparation.unlink()
            return delivery
        routing = the_list.ListQuestionRouting(staff.snapshot())
        prepared = _prepared_question_receiver(preparation, request, routing)
        signed_followup = (shown is not the_list.ListQuestionRoute.CURRENT
                           and isinstance(item.question_kind, list_records.QuestionItemKind)
                           and shown == routing.item_followup_receiver(keeper, item).signature)
        current = routing.ask_receiver(keeper, item, list_records.unread_answer_ids(item), shown_linked_answer=signed_followup)
        followup = current.followup
        if followup:
            if seen is not the_list.ReadCurrentUpdate.CURRENT and the_list.unread_update(item) != seen:
                raise question_record.AnswerRefused("The question changed. Check it again before sending.")
        receiver = current if prepared is the_list.ListQuestionRoute.CURRENT else replace(prepared, followup=followup)
        if followup and receiver.identity != current.identity:
            raise question_record.AnswerRefused("The question recipient changed. Check it again before sending.")
        _require_question_receiver(shown, receiver)
        questions = the_list.ListQuestionStore(keeper, request, ask_recipient=receiver.identity, followup=followup)
        open_question = next((question for question in item.questions if question.answer is None
                              and question.words == request.words
                              and question.recipient_id(keeper) == receiver.identity), None)
        if open_question is not None:
            questions.save_request(item, request, open_question)
        elif (item.question_kind is not list_records.NoQuestionItem.ORDINARY
              and item.state is not list_records.ItemState.WORKING and not followup):
            raise list_records.ListError("Ask the question while the item is Working.")
        elif prepared is the_list.ListQuestionRoute.CURRENT:
            record = {"request": the_list.request_fields(request), "receiver_name": receiver.name,
                      **question_record.recipient_fields(receiver.recipient)}
            write_text_atomic(preparation, json.dumps(record) + "\n", new_file_mode=0o600)
        delivery = _claim_question(questions, item, open_question.words if open_question is not None else request.words,
                                   receiver.recipient, status)
        with suppress(OSError):
            preparation.unlink()
        return delivery


def _claim_question(questions: the_list.ListQuestionStore, item: list_records.ListItem, words: str,
                    recipient: staff.StaffId | question_record.KeeperForUnavailableProducer,
                    status: change_page.DeliveryStatus) -> change_page.MessageDelivery:
    recipient_id = recipient.keeper if isinstance(recipient, question_record.KeeperForUnavailableProducer) else recipient
    target = list_question_target(questions.keeper, item, recipient_id)
    return page_question.ask(questions, replace(target, initial_recipient=recipient), words, status)


def list_question_target(keeper: staff.StaffId, item: list_records.ListItem,
                         recipient: staff.StaffId) -> change_page.QuestionDeliveryTarget:
    """Use the saved keeper and recipient for a List question."""
    owner = None if isinstance(item.owner, list_records.UnassignedOwner) else item.owner
    return change_page.list_question_target(list_draft.list_records(keeper, list_records.ListError).path(item.id), item.id, item.number, item.title,
                                           recipient, keeper=keeper, alert_owner=owner)
