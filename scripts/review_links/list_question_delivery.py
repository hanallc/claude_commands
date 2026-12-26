"""Send List questions and read their delivery state."""
from __future__ import annotations

import hashlib
import json
import secrets
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from pathlib import Path

from scripts.production import list_records, workflow
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import delivery_state, list_destination, list_exchange, the_list, staff, update_registration
from scripts.review_links import change_page, list_draft, page_question, question_record, review_items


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
    unanswered = tuple(question for question in the_list.active_questions(item) if question.answer is None)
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
        raise the_list.ActionChanged("The question recipient changed. Check it again before sending.")


def _prepared_question_receiver(path: Path, request: list_records.PageRequest, routing: the_list.ListQuestionRouting
                                ) -> the_list.ListQuestionReceiver | the_list.ListQuestionRoute:
    try:
        saved = delivery_state.read_fields(path)
    except FileNotFoundError:
        return the_list.ListQuestionRoute.CURRENT
    prepared = saved.get("request")
    if prepared != the_list.request_fields(request):
        raise list_records.ListError(list_records.REQUEST_USED_REFUSAL)
    recipient = question_record.read_recipient(saved)
    if recipient is question_record.DefaultQuestionRecipient.PAGE:
        raise list_records.ListError("the prepared question has no recipient")
    receiver = routing.name_recipient(recipient)
    name = saved.get("receiver_name")
    return replace(receiver, name=name) if isinstance(name, str) else receiver


def ask_question(
    keeper: staff.StaffId, identity: str, request: list_records.PageRequest, status: change_page.DeliveryStatus, *,
    route: the_list.OrdinaryQuestion | the_list.QuestionBack = the_list.OrdinaryQuestion.ASK,
    shown: the_list.ListQuestionSignature | the_list.ListQuestionRoute = the_list.ListQuestionRoute.CURRENT,
    seen: list_records.UnreadUpdate | list_records.NoUnreadUpdate | the_list.ReadCurrentUpdate = the_list.ReadCurrentUpdate.CURRENT,
) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    """Check the shown recipient and save the question before delivery."""
    if request.action != "question" or not request.words.strip():
        raise question_record.AnswerRefused("Enter a question first.")
    request = replace(request, words=request.words.strip())
    from scripts.review_links.answer_sources import conversation_source, linked_conversation_question

    # Keep the route with the request, as for work questions.
    prefix = f"{the_list.QUESTION_BACK_PREFIX}{route.question_id}/" if isinstance(route, the_list.QuestionBack) else ""
    back = bool(prefix)
    if back:
        request = replace(request, request=prefix + request.request)
    observed = list_records.load(keeper, identity)
    members = staff.snapshot()
    legacy_source = (linked_conversation_question(observed, members)
                     if observed.conversation is None and observed.native_question is not list_records.NoQuestionItem.ORDINARY
                     else None)
    source_lock = update_registration.wrap_question_locks(legacy_source.owner) if legacy_source is not None else nullcontext()
    with status.locked(), source_lock, the_list.locked_store(keeper) as locked:
        store = locked.records()
        item = list_records.load(keeper, identity)
        repeat = saved_question(item, request.request)
        if repeat is not None:
            if repeat.words != request.words:
                raise list_records.ListError(list_records.REQUEST_USED_REFUSAL)
            return claim_saved_question(keeper, item, repeat, status, retry=back)
        previous = the_list.previous_page_request(item, request)
        if item.state == list_records.ItemState.CLOSED:
            if isinstance(previous, list_records.QuestionRequestReceipt):
                return change_page.NoMessageDelivery()
            raise the_list.ActionChanged("This item is Closed.")
        request_key = json.dumps([str(store.path(item.id).resolve()), list_records.request_id(request.request)]).encode()
        preparation = status.root / (".review-link-list-ask-" + hashlib.sha256(request_key).hexdigest())
        if isinstance(previous, list_records.QuestionRequestReceipt):
            question = next((saved for saved in item.questions
                             if saved.question_id == previous.question_id and saved.answer is None), None)
            if question is None:
                return change_page.NoMessageDelivery()
            recipient = question.recipient_id(keeper)
            saved = list_question_target(keeper, item, recipient).saved(question)
            view = change_page.question_delivery_view(status, saved)
            if not back and view.state is delivery_state.QuestionSendState.FAILED:
                return change_page.NoMessageDelivery()
            delivery = _claim_question(the_list.ListQuestionStore(keeper, request, ask_recipient=recipient),
                                       item, question.words, recipient, status)
            with suppress(OSError):
                preparation.unlink()
            return delivery
        routing = the_list.ListQuestionRouting(staff.snapshot())
        prepared = (the_list.ListQuestionRoute.CURRENT if back else
                    _prepared_question_receiver(preparation, request, routing))
        signed_followup = (not back and shown is not the_list.ListQuestionRoute.CURRENT
                           and isinstance(item.question_kind, list_records.QuestionItemKind)
                           and shown == routing.item_followup_receiver(keeper, item).signature)
        current = routing.ask_receiver(keeper, item, list_records.unread_answer_ids(item),
                                       shown_linked_answer=signed_followup, route=route)
        followup = current.followup
        if followup:
            if seen is not the_list.ReadCurrentUpdate.CURRENT and the_list.unread_update(item) != seen:
                raise the_list.ActionChanged("The question changed. Check it again before sending.")
        receiver = current if prepared is the_list.ListQuestionRoute.CURRENT else replace(prepared, followup=followup)
        if followup and receiver.identity != current.identity:
            raise the_list.ActionChanged("The question recipient changed. Check it again before sending.")
        if not back:
            _require_question_receiver(shown, receiver)
        # A retry of the same signed form can carry a new transport suffix.
        if (base := request.request.rpartition(".")[0]) and (original := saved_question(item, base)) is not None:
            if original.words == request.words and (back or original.recipient == receiver.identity):
                if any(question.question_id == original.local_question and question.answer is None
                       for question in item.questions):
                    return claim_saved_question(keeper, item, original, status, retry=back)
        if (item.question_kind is not list_records.NoQuestionItem.ORDINARY
                and not followup and (item.state is not list_records.ItemState.WORKING
                                      or the_list.working_question_to_nate(keeper, item))):
            working = workflow.read().word(list_records.ItemState.WORKING)
            raise the_list.ActionChanged(f"Ask the question while the item is {working}.")
        for pending in item.questions:
            if pending.answer is not None or pending.words != request.words:
                continue
            if back and item.conversation is not None:
                for message in item.conversation.messages:
                    if message.local_question == pending.question_id and message.request.startswith(prefix):
                        the_list.ListQuestionStore(keeper, request, ask_recipient=pending.recipient_id(keeper)).save_request(
                            item, request, pending)
                        return claim_saved_question(keeper, item, message, status, retry=True)
                continue
            if pending.recipient_id(keeper) == receiver.identity:
                prior = list_question_target(keeper, item, receiver.identity).saved(pending)
                view = change_page.question_delivery_view(status, prior)
                attempt = view.attempt
                if isinstance(attempt, delivery_state.QuestionAttempt) and not prior.matches(attempt):
                    return change_page.NoMessageDelivery()
                questions = the_list.ListQuestionStore(keeper, request, ask_recipient=receiver.identity, followup=followup)
                questions.save_request(item, request, pending)
                if (isinstance(view, change_page.QuestionSendPermitted)
                        and view.state is delivery_state.QuestionSendState.FAILED
                        and isinstance(attempt, delivery_state.QuestionAttempt)):
                    return change_page.ready_and_claim_question(status, status.path(prior.page(), prior.source.row),
                                                                attempt, prior)
                if isinstance(attempt, delivery_state.QuestionAttempt):
                    return change_page.question_envelope(prior.page(), attempt)
                return change_page.NoMessageDelivery()
        source = None
        if legacy_source is not None:
            # TEMPORARY: removed in List 2973 phase 4
            current_source = update_registration.read_question_record(legacy_source.path, legacy_source.owner)
            source = conversation_source(current_source, members,
                                         destination=list_destination.ListDestination(keeper, item.number))
        if (item.conversation is not None or source is not None
                or item.native_question is list_records.NoQuestionItem.ORDINARY):
            try:
                result = the_list.save_message(
                    keeper, identity, sender=list_exchange.Nate.USER, action=list_exchange.ConversationAction.ASK,
                    words=request.words, request=request.request, recipient=receiver.identity, notify=True,
                    unavailable_producer=(receiver.recipient.producer if isinstance(
                        receiver.recipient, question_record.KeeperForUnavailableProducer) else None),
                    locked_store=locked, source=source.exchanges if source is not None else None)
            except OSError:
                if not back and prepared is the_list.ListQuestionRoute.CURRENT:
                    record = {"request": the_list.request_fields(request), "receiver_name": receiver.name,
                              **question_record.recipient_fields(receiver.recipient)}
                    write_text_atomic(preparation, json.dumps(record) + "\n", new_file_mode=0o600)
                raise
            if result is not None:
                if prepared is not the_list.ListQuestionRoute.CURRENT:
                    with suppress(OSError):
                        preparation.unlink()
                return claim_saved_question(keeper, result.item, result.message, status)
        questions = the_list.ListQuestionStore(keeper, request, ask_recipient=receiver.identity, followup=followup)
        open_question = next((question for question in item.questions if question.answer is None
                              and question.words == request.words
                              and question.recipient_id(keeper) == receiver.identity), None)
        if open_question is not None:
            questions.save_request(item, request, open_question)
        elif not back and prepared is the_list.ListQuestionRoute.CURRENT:
            record = {"request": the_list.request_fields(request), "receiver_name": receiver.name,
                      **question_record.recipient_fields(receiver.recipient)}
            write_text_atomic(preparation, json.dumps(record) + "\n", new_file_mode=0o600)
        delivery = _claim_question(questions, item, open_question.words if open_question is not None else request.words,
                                   receiver.recipient, status)
        with suppress(OSError):
            preparation.unlink()
        return delivery


def work_questions(item: list_records.ListItem, key: str) -> tuple[question_record.Question, ...]:
    return list_exchange.work_questions(the_list.active_questions(item), item.conversation, key)


def work_request(key: str, attempt: str) -> str:
    """Name the question of one press on this card."""
    return list_exchange.work_prefix(key) + (hashlib.sha256(attempt.encode()).hexdigest() if attempt else secrets.token_hex(16))


def ask_work(keeper: staff.StaffId, identity: str, key: str, recipient: staff.StaffId,
             words: str, status: change_page.DeliveryStatus, *,
             attempt: str = "", replace_wait: bool = False, reserved_questions: tuple[str, ...] = ()
             ) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    """Save the question on its work item. Reuse an open request from the same card."""
    words = words.strip()
    if not words or not recipient:
        raise question_record.AnswerRefused("Enter a question and select a recipient.")
    try:
        retry = False
        previous = work_questions(list_records.load(keeper, identity), key) if replace_wait else ()
        guarded = frozenset(q.question_id for q in previous if q.answer is None
                            and (q.words != words or q.recipient_id(keeper) != recipient))
        with the_list.lock_work_questions(keeper, identity, guarded) as locked:
            item = list_records.load(keeper, identity)
            if item.state is list_records.ItemState.CLOSED and not review_items.change_key(key):
                raise the_list.ActionChanged("This List item is closed.")
            request = work_request(key, attempt)
            prior = saved_question(item, request)
            questions = work_questions(item, key)
            repeated = next((question for question in questions if question.answer is None
                             and question.words == words and question.recipient_id(keeper) == recipient), None)
            receipt = list_records.PageRequest(request, "question", words)
            if prior is None and isinstance(the_list.previous_page_request(item, receipt), list_records.QuestionRequestReceipt):
                return change_page.NoMessageDelivery()
            if prior is not None:
                if prior.words != words or prior.intent is None or prior.intent.recipient != recipient:
                    raise question_record.AnswerRefused("This question request has different words or a different recipient.")
                message = prior
            elif repeated is not None and item.conversation is not None:
                message = next(entry for entry in item.conversation.messages if entry.local_question == repeated.question_id)
                the_list.ListQuestionStore(keeper, receipt, ask_recipient=recipient).save_request(item, receipt, repeated)
                retry = True
            else:
                supersedes = frozenset(q.question_id for q in questions if replace_wait and q.answer is None)
                if not supersedes <= guarded:
                    raise the_list.ActionChanged("The open question changed. Check the item again.")
                saved = the_list.save_message(
                    keeper, identity, sender=list_exchange.Nate.USER, action=list_exchange.ConversationAction.ASK,
                    words=words, request=request, recipient=recipient,
                    supersedes=supersedes,
                    notify=True, reserved_questions=reserved_questions, locked_store=locked)
                if saved is None:
                    raise question_record.AnswerRefused("The List cannot verify the earlier conversation.")
                item, message = saved.item, saved.message
    except the_list.ActionChanged:
        raise
    except list_records.ListError as error:
        raise question_record.AnswerRefused(str(error)) from error
    return claim_saved_question(keeper, item, message, status, retry=retry)


def saved_question(item: list_records.ListItem, request: str) -> list_exchange.Message | None:
    return next((message for message in item.conversation.messages
                 if message.request == request and message.local_question), None) if item.conversation else None


def claim_saved_question(
    keeper: staff.StaffId, item: list_records.ListItem, message: list_exchange.Message, status: change_page.DeliveryStatus,
    *, retry: bool = False,
) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    intent = message.intent
    question = next((question for question in item.questions if question.question_id == message.local_question), None)
    if (intent is None or question is None or question.answer is not None
            or item.state is list_records.ItemState.CLOSED
            and message.local_question not in the_list.waiting_work_questions(item.conversation, item.closed)):
        return change_page.NoMessageDelivery()
    saved = list_question_target(keeper, item, intent.recipient).saved(question)
    page = saved.page()
    path = status.path(page, saved.source.row)
    with status.locked():
        view = change_page.question_delivery_view(status, saved)
        if isinstance(view, change_page.ResendBlocked):
            if not isinstance(view.attempt, delivery_state.QuestionAttempt):
                raise question_record.AnswerRefused(view.reason)
            return change_page.NoMessageDelivery()
        previous = view.attempt
        if isinstance(previous, delivery_state.QuestionAttempt):
            if not saved.matches(previous):
                # A stop can split the List save from the send marker. Never retry an uncertain send.
                moved = replace(previous, recipient_id=saved.recipient, revision=previous.revision + 1)
                if (not message.request.startswith(the_list.QUESTION_BACK_PREFIX) or previous.earlier_unconfirmed
                        or previous.state not in (delivery_state.QuestionSendState.CLAIMED, delivery_state.QuestionSendState.FAILED)
                        or not saved.matches(moved)):
                    return change_page.NoMessageDelivery()
                change_page.advance_question_attempt(path, previous, moved)
                previous = moved
                view = change_page.question_delivery_view(status, saved)
            if isinstance(view, change_page.QuestionSendPermitted):
                if view.state is not delivery_state.QuestionSendState.FAILED:
                    return change_page.ready_and_claim_question(status, path, previous, saved)
                if retry:
                    fresh = delivery_state.QuestionAttempt(saved.source, saved.recipient, saved.message,
                        previous.revision + 1, delivery_state.QuestionSendState.PREPARED, secrets.token_hex(32))
                    change_page.advance_question_attempt(path, previous, fresh)
                    return change_page.ready_and_claim_question(status, path, fresh, saved)
            return change_page.question_envelope(page, previous)
        if path.exists():
            return change_page.NoMessageDelivery()
        attempt = delivery_state.QuestionAttempt(
            saved.source, saved.recipient, saved.message, 1, delivery_state.QuestionSendState.PREPARED, intent.key)
        change_page.publish_question_attempt(path, attempt)
        return change_page.ready_and_claim_question(status, path, attempt, saved)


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
