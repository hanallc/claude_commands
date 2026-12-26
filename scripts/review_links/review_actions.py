"""Apply Review actions through the existing stores and message sender."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import shlex
import sys
from collections.abc import Callable, Iterable
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, tzinfo
from enum import Enum
from importlib import import_module
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlencode, urljoin

from scripts.production import list_destination
from scripts.production import list_records
from scripts.review_links import console_paths
from scripts.lib import atomic_file, conf
from scripts.lib.user_zone import user_zone
from scripts.nightly_review import candidates
from scripts.production import change_review, change_routing, investigation, item_changes, list_exchange, new_records, proposal_issue, record_store, staff, the_list, update_registration
from scripts.review_links import list_question_delivery
from scripts.production.issues import Issue
from scripts.production.production_doc import Production
from scripts.review_links import change_browser, change_page, decision_store, efficiency_reviews, new_item_dialog, review_items, review_later, review_submissions
from scripts.review_links import page_frame, picture_links, question_path, question_record, receipt_alert, reply_proofs, reply_tokens, review_events
from scripts.review_links.review_events import KeepMark, MarkChange, NoMark, ReviewMark
from scripts.production.development_roles import base_kind

PY = '~/.claude/scripts/lib/py ~/.claude/scripts/'


@dataclass(frozen=True)
class ScopedWait:
    key: str
    next_wait: reply_proofs.ReplyWaitRevision = field(default_factory=reply_proofs.new_reply_wait)

    def command(self) -> change_page.ScopedReplyCommand:
        request_id = new_item_dialog.read_submission_key(self.key).request_id
        return {"key": self.key, "exchange": reply_proofs.wait_exchange_id(request_id, self.next_wait)}


@dataclass(frozen=True)
class NoScopedWait:
    next_wait: reply_proofs.WriterChoosesReplyWait = reply_proofs.WRITER_CHOOSES_REPLY_WAIT


NO_SCOPED_WAIT = NoScopedWait()


def record_action(item: review_items.ReviewItem, words: str, *, root: Path | None = None,
                  check: Callable[[], object] | None = None, exact_copy: bool = False) -> None:
    source = item.source
    if isinstance(source, (review_items.QuestionSource, review_items.UnownedQuestionSource)):
        update_registration.record_review_log(source.record, words, check=check)
    elif isinstance(source, review_items.InvestigationSource):
        path = (investigation.InvestigationReviewCopy(source.path, source.record) if exact_copy
                else investigation.InvestigationPathSelection.BY_ID)
        try:
            _ = investigation.review_action(source.record.owner, source.record.id, 'log', words, path=path, check=check)
        except investigation.InvestigationReviewChanged as error:
            raise ReviewActionChanged(str(error)) from error
    elif isinstance(source, review_items.ChangeSource):
        production = source.assignment.production
        assert isinstance(production, Path)
        if check is not None and root is not None:
            with change_review.checked_review_write(source.path, root, check):
                change_review.record_review_log(source.path, source.row['#'], words, production)
        else:
            if check is not None:
                _ = check()
            change_review.record_review_log(source.path, source.row['#'], words, production)
    elif isinstance(source, review_items.ProposalSource):
        _ = proposal_issue.record_review(source.record.path, words, KeepMark(), datetime.now(user_zone()).date(), check=check)
    elif isinstance(source, review_items.EfficiencySource):
        _ = efficiency_reviews.record(source.path, decision_store.efficiency_identity(item), words, KeepMark(), check=check)
    elif check is not None:
        _ = check()


class ReviewWaitEnded(Exception):
    """The source can no longer move as Waiting work."""


class ReviewActionChanged(the_list.ActionChanged, review_items.ReviewRecordChanged):
    """The signed Review action no longer fits the item."""


@dataclass(frozen=True)
class MovedReportNumberChanged(Exception):
    destination: list_destination.ListDestination


def migrate_report_words(item: review_items.ReviewItem) -> str:
    source = item.source
    if isinstance(source, review_items.ChangeSource):
        request = source.slots.question
        if isinstance(request, change_page.OpenQuestion) and request.text.strip():
            return request.text
        validation = source.slots.validation
        if isinstance(validation, (change_page.ValidationRequested, change_page.DeliveryIntent)) and validation.feedback.strip():
            return validation.feedback
        if item.state == review_items.ReviewState.VALIDATING:
            events = review_events.decode(source.row.get('Review log', ''))
            for event in reversed(events):
                action, _, words = event.words.partition(': ')
                if action == 'validate':
                    if words.strip():
                        return words
                    break
        proof = source.row.get(change_review.CHECK, '').strip()
        return proof or item.title
    if isinstance(source, review_items.ProposalSource):
        if "body" in source.record.fields and source.record.value("proposal_id").startswith("L"):
            return source.record.value("body")
        original = proposal_issue.read_issue(source.record.path)
        body = original.partition('\n---\n')[2].strip() if original.startswith('---\n') else original.strip()
        return body or item.title
    if isinstance(source, review_items.EfficiencySource):
        for event in reversed(item.log):
            if event.who == 'nate' and event.words.startswith('question: '):
                return event.words.removeprefix('question: ')
    return item.title


def move_wait_to_list(root: Path, item: review_items.ReviewItem, members: staff.StaffSnapshot, resume_move: bool = False
                      ) -> list_destination.ListDestination | investigation.NoListDestination:
    """File the current native wait while its source is locked."""
    original = item.source
    if isinstance(original, review_items.InvestigationSource):
        try:
            moved = investigation.file_on_list(original.path, lambda record: the_list.file_investigation_report(
                record, list_records.ReportKind.BUG if record.kind is investigation.InvestigationKind.BUG
                else list_records.ReportKind.INVESTIGATION, members, route=review_submissions.NoListFiling(),
                reservation=the_list.NextNumber.AVAILABLE, source='moved from Review'),
                mode=investigation.ListFilingMode.MOVE_WAIT, resume_move=resume_move)
        except FileNotFoundError:
            return investigation.NoListDestination.ABSENT
        return moved.list_destination
    if isinstance(original, (review_items.QuestionSource, review_items.UnownedQuestionSource)):
        move = cast(Callable[[Path, review_items.ReviewItem, staff.StaffSnapshot, staff.StaffId],
                             list_destination.ListDestination | investigation.NoListDestination],
                    import_module("scripts.review_links.answer_sources").move_question_wait)
        return move(root, item, members, original.record.owner)

    route = the_list.report_route(item.owner, members)
    expected = the_list.moved_report_candidate(route.keeper, item.key)

    def file_current_wait() -> None:
        try:
            current = review_items.read_current(root, item, members)
        except review_items.ReviewRecordMissing:
            raise ReviewWaitEnded() from None
        if not review_items.can_move_wait(current):
            raise ReviewWaitEnded()
        kind = list_records.ReportKind.VALIDATION if current.state == review_items.ReviewState.VALIDATING else {
            review_items.ReviewType.CHANGE: list_records.ReportKind.CHANGE,
            review_items.ReviewType.PROPOSAL: list_records.ReportKind.PROPOSAL,
            review_items.ReviewType.EFFICIENCY: list_records.ReportKind.EFFICIENCY,
        }[current.type]
        current_route = the_list.report_route(current.owner, members)
        validation_log = (review_items.validation_log_start(current.source.row)
                          if kind is list_records.ReportKind.VALIDATION
                          and isinstance(current.source, review_items.ChangeSource)
                          else review_items.LegacyValidationLog.MOVE_MARKER)
        report = list_records.ListReport(kind, current.key, migrate_report_words(current), validation_log=validation_log)
        destination = the_list.file_report(
            current_route.keeper, report,
            ' '.join(current.title.split()), owner=current.owner or list_records.UnassignedOwner.NOT_RECORDED,
            producer=current_route.producer, unit=current_route.unit, source='moved from Review',
            state=list_records.ItemState.WORKING)
        the_list.verify_report_destination(destination, report)
        if not the_list.same_destination(destination, expected):
            raise MovedReportNumberChanged(destination)

    while True:
        try:
            record_action(item, f'moved to List item {expected.number}', root=root, check=file_current_wait)
        except ReviewWaitEnded:
            return investigation.NoListDestination.ABSENT
        except MovedReportNumberChanged as changed:
            expected = changed.destination
        else:
            return expected


def file_change_work(page: change_page.ReviewPage, row: dict[str, str],
                     assignment: change_routing.ChangeAssignment, outcome: str, words: str
                     ) -> list_destination.ListDestination:
    """File the List report before the change saves its action."""
    key = item_changes.row_key(page.review_list, row['#'])
    identity = row.get(change_review.ITEM, '')
    kind = list_records.ReportKind.VALIDATION if outcome == 'validate' else list_records.ReportKind.CHANGE
    title = ' '.join(row['Change'].split())
    try:
        with change_review.item_link_write(page.review_list) if outcome == 'not works' else nullcontext():
            if outcome == 'not works':
                linked = the_list.file_change_verdict_report(identity, key, words, title=title, keyed_verdict=item_changes.moved())
                if isinstance(linked, list_destination.ListDestination):
                    item_id = f'L{linked.number}'
                    if item_id != identity and isinstance(assignment.production, Path):
                        change_review.save_item_link(page.review_list, row['#'], item_id, assignment.production)
                    return linked
            validation_log = (review_items.validation_log_start(row, review_items.validation_request_words(words))
                              if kind is list_records.ReportKind.VALIDATION else review_items.LegacyValidationLog.MOVE_MARKER)
            report = list_records.ListReport(kind, key, words if words.strip() else title, validation_log=validation_log)
            members = staff.snapshot()
            routed = assignment.owner
            if kind is list_records.ReportKind.VALIDATION:
                title = f'Check the change "{title}"'
                owner, = routed.showrunner_recipients
            elif isinstance(routed, change_routing.StaffRoutedChange):
                owner = routed.unit_id
            else:
                member = next((member for member in members.rows if member.name == routed.tab), None)
                owner = member.id if member is not None else list_records.UnassignedOwner.NOT_RECORDED
            route = the_list.report_route(staff.StaffId(owner), members)
            retry = (the_list.ReportRetry.UPDATE if outcome in ('not works', 'validate')
                     else the_list.ReportRetry.KEEP)
            destination = the_list.file_report(route.keeper, report, title, owner=owner, producer=route.producer,
                                               unit=route.unit, source='nate via Review', retry=retry,
                                               requires_closed_link=outcome == 'not works')
            item_id = f'L{destination.number}'
            if (identity and item_id != identity and isinstance(assignment.production, Path)
                    and key in list_records.load(destination.keeper, item_id).reviews):
                change_review.save_item_link(page.review_list, row['#'], item_id, assignment.production)
            return destination
    except (list_records.ListError, staff.StaffRefused, picture_links.PictureWordsUnavailable) as error:
        raise OSError(f'Cannot file {key} on the List: {error}') from error


def linked_change_target(keeper: staff.StaffId, item: list_records.ListItem | list_records.ListSummary,
                         change: review_items.ReviewItem) -> change_page.LinkedChange | None:
    source = change.source
    if (not isinstance(source, review_items.ChangeSource) or change.key not in item.reviews
            or source.row.get(change_review.ITEM) != item.id):
        return None
    owner = staff.StaffId('') if isinstance(item.owner, list_records.UnassignedOwner) else item.owner
    questions = list_question_delivery.work_questions(item, change.key) if isinstance(item, list_records.ListItem) else ()
    unread = list_records.unread_answer_ids(item) if questions and isinstance(item, list_records.ListItem) else ()
    replies = item.conversation.replies() if questions and isinstance(item, list_records.ListItem) and item.conversation else {}
    authors = tuple((q.question_id, staff.StaffId(reply.sender)) for q in questions
                    if (reply := replies.get(q.question_id)) is not None and isinstance(reply.sender, str))
    shown = the_list.shown_questions(item, questions) if isinstance(item, list_records.ListItem) else ()
    return change_page.LinkedChange(keeper, item.id, owner, item.producer, questions,
                                    tuple(q.question_id for q in questions if q.question_id in unread), authors, shown)


def read_linked_change_target(address: str, change: review_items.ReviewItem) -> change_page.LinkedChange:
    keeper_name, _, identity = address.partition('/')
    if not keeper_name or not re.fullmatch(r'L[1-9][0-9]*', identity):
        raise review_items.ReviewRecordChanged('Open the change on its List item.')
    keeper = staff.StaffId(keeper_name)
    try:
        item = list_records.load(keeper, identity)
    except (FileNotFoundError, list_records.ListError) as error:
        raise OSError('The List item is unavailable.') from error
    target = linked_change_target(keeper, item, change)
    if target is None:
        raise ReviewActionChanged('The change is no longer on this List item.')
    return target


def file_linked_change_reply(root: Path, item: review_items.ReviewItem, members: staff.StaffSnapshot) -> None:
    """Use the shared reply filer with the linked item's destination."""
    from scripts.review_links import answer_sources

    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    zone = user_zone()

    def reload() -> Iterable[answer_sources.Exchange]:
        accepted = answer_sources._reload_review(  # pyright: ignore[reportPrivateUsage]
            root, item, members, zone, filing=the_list.QuestionFiling.LIVE)
        if not isinstance(accepted, answer_sources.AcceptedExchanges) or not accepted.exchanges:
            return accepted
        links = accepted.exchanges[0].list_links
        if not links:
            return ()
        if len(links) == 1:
            return accepted
        # A separate report can name this change without carrying its List link.
        linked: list[list_destination.ListDestination] = []
        for link in links:
            if not isinstance(link, list_destination.ListDestination):
                return accepted
            row = list_records.load(link.keeper, f'L{link.number}')
            if item.key in row.reviews:
                if row.id != source.row.get(change_review.ITEM):
                    return accepted
                linked.append(link)
        if len(linked) != 1:
            return accepted
        destination, = linked
        return replace(accepted, exchanges=tuple(replace(exchange, list_links=(destination,))
                                                 for exchange in accepted.exchanges))

    answer_sources._file_live(reload, members, item.key)  # pyright: ignore[reportPrivateUsage]


def require_linked_fault_target(target: change_page.LinkedChange, *, feedback: bool) -> None:
    if not target.fault_recipients:
        raise question_record.AnswerRefused('Assign an owner before sending feedback.' if feedback else
                                            'Assign an owner before saving Does not work.')
    if list_records.load(target.keeper, target.item).state is list_records.ItemState.SCHEDULED:
        raise question_record.AnswerRefused('Send feedback after the item starts.' if feedback else
                                            'Save Does not work after the item starts.')


def record_superseded(item: review_items.ReviewItem, action: str, *,
                      scope: update_registration.QuestionScope | None = None, exact_copy: bool = False) -> None:
    """Keep the displaced wait in the record and the owner's production log."""
    words = superseded_words(action)
    record_action(item, words, exact_copy=exact_copy)
    log_superseded(item, words, scope=scope)


def superseded_words(action: str) -> str:
    return f'User chose {action} before the answer; superseded the previous wait.'


def review_destination(item: review_items.ReviewItem) -> list_destination.ListDestination | investigation.NoListDestination:
    destination = item.moved_report
    if isinstance(item.source, review_items.InvestigationSource):
        if isinstance(item.source.record.list_destination, list_destination.ListDestination):
            destination = item.source.record.list_destination
    if isinstance(item.exchange_handoff, review_items.FiledReviewExchange):
        destination = item.exchange_handoff.destination
    if not isinstance(destination, list_destination.ListDestination):
        destination = the_list.review_fallback_destination(item.key)
    return destination


def log_superseded(item: review_items.ReviewItem, words: str, *,
                   scope: update_registration.QuestionScope | None = None) -> None:
    if scope is None:
        scope = update_registration.question_scope(item.owner, staff.snapshot())
    if isinstance(scope, Production):
        reference = item.title
        try:
            destination = review_destination(item)
        except (OSError, list_records.ListError):
            pass
        else:
            if isinstance(destination, list_destination.ListDestination):
                reference = f"List item {destination.number}"
        update_registration.append_log(scope, f'Review {reference}: '+words, None, False)


def delivery_page(item: review_items.ReviewItem, status: change_page.DeliveryStatus) -> change_page.ReviewPage:
    """Find the existing delivery record and preserve its recovery fields."""
    source = item.source
    if isinstance(source, (review_items.QuestionSource, review_items.UnownedQuestionSource, review_items.ProposalSource)):
        path = source.record.path
        row = path.stem
    elif isinstance(source, review_items.InvestigationSource):
        path = source.path
        row = source.record.id
    elif isinstance(source, review_items.ChangeSource):
        path, row = source.path, source.row['#']
    elif isinstance(source, review_items.ProposalLedgerSource):
        path, row = source.path, item.id
    else:
        assert isinstance(source, review_items.EfficiencySource)
        path = efficiency_reviews.path(source.path)
        row = decision_store.efficiency_identity(item)
    return status.metadata_page(change_page.ReviewPage(path, path.parent, (row,), ''))


def clear_wait(item: review_items.ReviewItem, status: change_page.DeliveryStatus) -> None:
    """Remove the old request when the new action sends no message."""
    page = delivery_page(item, status)
    with status.locked():
        empty = change_page.ReviewPage(page.review_list, page.production, page.rows, page.token)
        status.write_slots(empty, page.rows[0], change_page.DeliverySlots(change_page.NoDelivery(), change_page.NoDelivery()))


def track_question(delivery: change_page.MessageDelivery, key: str, words: str,
                   status: change_page.DeliveryStatus) -> change_page.MessageDelivery:
    """Use the shared question ID for non-change exchanges and recovered messages."""
    if isinstance(delivery, change_page.PageQuestionSend):
        return delivery
    with status.locked():
        slots = status.slots(delivery.page, delivery.row)
        question = slots.question
        if isinstance(delivery.page, change_page.UserQuestionPage) and delivery.page.saved.get('question_id'):
            return delivery
        assert isinstance(question, change_page.OpenQuestion)
        identity = question.question_id
        message = delivery.message.replace(change_page.reply_command(key), change_page.reply_command(key, identity))
        original = delivery.page
        assert isinstance(original, (change_page.UserQuestionPage, change_page.ReviewMessagePage))
        page = replace(original, saved={**original.saved, 'message': message})
        updated = replace(slots, question=replace(question, text=words))
        if page != original or updated != slots:
            status.write_slots(page, delivery.row, updated)
        return replace(delivery, page=page, message=message)


def question_action(item: review_items.ReviewItem, action: change_page.QuestionOutcome, words: str,
                    status: change_page.DeliveryStatus) -> tuple[change_page.MessageDelivery, str]:
    """Save the action against the selected Question."""
    source = item.source
    assert isinstance(source, review_items.QuestionSource)
    if not words.strip():
        raise question_record.AnswerRefused('enter an answer')
    identities = update_registration.QuestionStaff.read()
    if 'review_submission' in source.record.item:
        scope = review_submissions.sent_question_scope(item.owner, identities.record)
        return sent_question_action(item, source.record, scope, action, words, status)
    scope = update_registration.question_scope(item.owner, identities.record)
    question = change_browser.WaitingQuestion(item.key, review_items.name(item.owner, identities.record), source.record,
        update_registration.question_source(scope), item.owner, review_items.name(source.record.asker, identities.record))
    return change_browser.submit_question(question, action, words, status, save=change_browser.SelectedQuestionSave())


@dataclass(frozen=True)
class StudioQuestionTarget:
    keeper: staff.StaffId
    number: int
    owner: staff.StaffId


def studio_question_target(item: review_items.ReviewItem) -> StudioQuestionTarget:
    handoff = item.exchange_handoff
    if not isinstance(handoff, review_items.FiledReviewExchange) or not handoff.open_staff_question:
        raise ReviewActionChanged('This question is no longer open on the Studio.')
    destination = handoff.destination
    row = list_records.load(destination.keeper, f'L{destination.number}')
    if isinstance(row.owner, list_records.UnassignedOwner):
        raise question_record.AnswerRefused('This item has no owner.')
    return StudioQuestionTarget(destination.keeper, row.number, row.owner)


def save_studio_question_action(item: review_items.ReviewItem, record: update_registration.QuestionRecord,
                           action: Literal['answer', 'question'], words: str,
                           status: change_page.DeliveryStatus, route: change_browser.QuestionRoute,
                           target: StudioQuestionTarget, *, verify_revision: Callable[[], object], request: str = ""
                           ) -> tuple[change_page.MessageDelivery | ListFeedbackDelivery | change_page.NoMessageDelivery, str]:
    result = list_question_action(record, action, words, status, target.owner, request=request,
                                  destination=list_destination.ListDestination(target.keeper, target.number),
                                  verify_revision=verify_revision,
                                  answer_notice=change_browser.question_message(
                                      action, route.production.name, item.title, route.relay.unit, words, item.key)
                                  if action == "answer" else "")
    if result is not None:
        return result
    return studio_question_action(item, record, action, words, status, route, target, verify_revision=verify_revision)


def studio_question_action(item: review_items.ReviewItem, record: update_registration.QuestionRecord,
                           action: Literal['answer', 'question'], words: str,
                           status: change_page.DeliveryStatus, route: change_browser.QuestionRoute,
                           target: StudioQuestionTarget, *, verify_revision: Callable[[], object]
                           ) -> tuple[change_page.MessageDelivery, str]:
    question = change_browser.WaitingQuestion(item.key, '', record, update_registration.question_source(route.production),
                                              record.owner, '')
    message = change_browser.question_message(action, route.production.name, item.title, route.relay.unit, words, item.key)
    document = route.production.doc if isinstance(route.production, Production) else record.path.parent
    saved: change_page.StoredUserAnswer = {
        'saved': False, 'source': str(record.path), 'production': str(document), 'owner': record.owner,
        'question': item.title, 'answer': words if action == 'answer' else '', 'message': message, 'kind': action,
    }
    opened: change_page.NoQuestion | change_page.OpenQuestion = change_page.NoQuestion()
    saved['studio_delivery'] = True
    if action == 'question':
        identity = secrets.token_hex(4)
        saved['question_id'] = identity
        saved['question_text'] = words.strip()
        saved['message'] = message.replace(change_page.reply_command(item.key), change_page.reply_command(item.key, identity))
        opened = change_page.OpenQuestion(identity, words.strip(), change_page.NoDelivery())
    page = change_page.UserQuestionPage(record.path, document, (record.path.stem,), '', saved)

    def save() -> None:
        if update_registration.list_question_path(record.path):
            def check_owner(owner: list_records.ItemOwner) -> None:
                if owner != target.owner:
                    raise ReviewActionChanged('This item changed. Check it again before saving.')
            change_browser.save_question_record(route.production, replace(question, record=replace(record, check_owner=check_owner)),
                                                action, words, change_browser.ExactQuestionSave(verify_revision),
                                                before_write=lambda: None, recipient=target.owner)
            return
        with the_list.locked_item(target.keeper, f'L{target.number}') as current:
            if current.owner != target.owner:
                raise ReviewActionChanged('This item changed. Check it again before saving.')
            change_browser.save_question_record(route.production, question, action, words,
                                                change_browser.ExactQuestionSave(verify_revision), before_write=lambda: None,
                                                recipient=target.owner)

    return save_delivery(page, target.owner, lambda _key: save(), status, opened), words


def list_question_action(
    record: update_registration.QuestionRecord, action: Literal["answer", "question"],
    words: str, status: change_page.DeliveryStatus, recipient: staff.StaffId, *, request: str,
    destination: list_destination.ListDestination | None = None, verify_revision: Callable[[], object],
    answer_notice: str = "",
) -> tuple[change_page.MessageDelivery | ListFeedbackDelivery | change_page.NoMessageDelivery, str] | None:
    from scripts.review_links.answer_sources import conversation_source

    if not request and update_registration.list_question_path(record.path):
        request = secrets.token_hex(24)
    if not request or "permission_refusals" in record.item or "refusal_card" in record.item:
        return None
    if destination is None:
        _ = verify_revision()
    source = conversation_source(record, staff.snapshot(), destination=destination, create=True)
    if source is None:
        return None
    action_kind = list_exchange.ConversationAction.ASK if action == "question" else list_exchange.ConversationAction.ANSWER
    target = source.destination

    def check(current: list_records.ListItem) -> None:
        if destination is not None and current.owner != recipient:
            raise ReviewActionChanged("This item changed. Check it again before saving.")
        if destination is not None:
            _ = verify_revision()

    saved = the_list.save_message(target.keeper, f"L{target.number}", sender=list_exchange.Nate.USER,
                                  action=action_kind, words=words.strip(), request=f"review/{request}",
                                  reply_to=source.conversation.first if action == "answer" else "",
                                  recipient=recipient, notify=True, check=check, source=source.exchanges,
                                  outbound_words=answer_notice)
    if saved is None:
        return None
    return _saved_question_action(target.keeper, saved.item, saved.message, status), words


def _saved_question_action(keeper: staff.StaffId, item: list_records.ListItem, message: list_exchange.Message,
                           status: change_page.DeliveryStatus
                           ) -> change_page.MessageDelivery | ListFeedbackDelivery | change_page.NoMessageDelivery:
    if message.action is list_exchange.ConversationAction.ASK:
        return list_question_delivery.claim_saved_question(keeper, item, message, status)
    intent = message.intent
    if intent is None:
        return change_page.NoMessageDelivery()
    return StudioNoticeDelivery(keeper, item.id, intent.key, status)


def replay_list_question_action(root: Path, key: str, action: str, words: str, request: str,
                                status: change_page.DeliveryStatus
                                ) -> change_page.MessageDelivery | ListFeedbackDelivery | change_page.NoMessageDelivery | None:
    from scripts.review_links.answer_sources import saved_conversation_item

    if not key.startswith("question/") or action not in ("question", "answer"):
        return None
    try:
        item = review_items.read_reply_target(root, key, staff.snapshot())
    except review_items.ReviewRecordMissing:
        return None
    if not isinstance(source := item.source, review_items.QuestionSource):
        return None
    row = saved_conversation_item(source.record)
    if row is None or row.item.conversation is None:
        return None
    prior = next((message for message in row.item.conversation.messages if message.request == f"review/{request}"), None)
    if prior is None:
        return None
    wanted = list_exchange.ConversationAction.ASK if action == "question" else list_exchange.ConversationAction.ANSWER
    if prior.action is not wanted or prior.words != words.strip():
        raise question_record.AnswerRefused("This request already has a different action or words.")
    return _saved_question_action(row.keeper, row.item, prior, status)


def _question_answer(record: update_registration.QuestionRecord, row: list_records.ScannedListRow | None) -> str | None:
    """Read nate's last saved answer to a closed question."""
    if row is not None and row.item.conversation is not None:
        for message in reversed(row.item.conversation.messages):
            if message.sender is list_exchange.Nate.USER and message.action is list_exchange.ConversationAction.ANSWER:
                return message.words
    for event in reversed(review_events.decode(record.item.get('review_log', ''))):
        if event.who == 'nate' and event.words.startswith('answer: '):
            return event.words.removeprefix('answer: ')
    return None


def save_later_question_words(root: Path, key: str, action: str, words: str, request: str,
                              status: change_page.DeliveryStatus
                              ) -> tuple[ListFeedbackDelivery | change_page.NoMessageDelivery, str] | None:
    """Accept words for a question that already has nate's answer (List 5988).

    The same answer gives the saved result. Other words stay on the List item and go to the asker.
    """
    from scripts.review_links.answer_sources import file_saved_review, filed_question_row

    if not key.startswith('question/') or action not in ('answer', 'feedback', 'question') or not words.strip():
        return None
    members = staff.snapshot()
    try:
        item = review_items.read_reply_target(root, key, members)
    except review_items.ReviewRecordMissing:
        return None
    if not isinstance(source := item.source, review_items.QuestionSource):
        return None
    record = source.record
    if 'review_submission' in record.item:
        return None

    def closed_on_list() -> bool:
        if row is None:
            return False
        shown = item_changes.without_change_messages(row.item) if item_changes.moved() else row.item
        return (shown.conversation is not None
                and shown.conversation.membership() is list_exchange.ConversationMembership.CLOSED)

    # A question on the List keeps its answer there. The record of another question closes itself.
    row = filed_question_row(record)
    if record.status != 'closed' and not closed_on_list():
        return None
    answer = _question_answer(record, row)
    if answer is None:
        return None
    if not closed_on_list():
        # A server stop or a List fault can leave a saved answer that the List does not show.
        file_saved_review(item, members, root)
        row = filed_question_row(record)
    if action != 'question' and words.strip() == answer.strip():
        return change_page.NoMessageDelivery(), answer
    if row is None:
        raise OSError('The List item of this question is unavailable.')
    route = change_browser.shown_question_route(record, members)
    known = isinstance(route, change_browser.QuestionRoute)
    recipient = change_browser.question_receiver(route.owner, 'answer', route.relay) if known else record.asker
    unit = route.relay.unit if known else ''
    lead = (change_page.review_ask_text(item.title, unit, words) if action == 'question' else
            change_browser.question_message('feedback' if action == 'feedback' else 'answer',
                                            route.production.name if known else '', item.title, unit, words.strip(), item.key))
    message = (lead + '\nThese words came after the saved answer: ' + answer.strip())
    digest = hashlib.sha256('\0'.join((key, action, request or words.strip())).encode()).hexdigest()
    notice = list_records.PageFeedback(f'later-words-{digest}', message, action='action-words', recipient=recipient,
                                       origin=list_records.PageNoticeOrigin.CLI, carries_action_words=True)
    saved = the_list.save_feedback(row.keeper, row.item.id, notice)
    return StudioNoticeDelivery(row.keeper, row.item.id, saved.request, status), words


@dataclass(frozen=True)
class ListFeedbackDelivery:
    keeper: staff.StaffId
    identity: str
    request: str


@dataclass(frozen=True)
class StudioNoticeDelivery(ListFeedbackDelivery):
    """Deliver words from a Studio Later or Mark read save."""

    alert_status: change_page.DeliveryStatus = field(compare=False, repr=False)


def sent_question_action(item: review_items.ReviewItem, record: update_registration.QuestionRecord,
                         scope: update_registration.QuestionScope, action: change_page.QuestionOutcome, words: str,
                         status: change_page.DeliveryStatus, *, verify_revision: Callable[[], object] | None = None,
                         request: str = '') -> tuple[change_page.MessageDelivery, str]:
    from scripts.review_links.change_browser import question_message

    if action not in ('answer', 'feedback', 'question'):
        raise question_record.AnswerRefused('Choose an action on this card.')
    ask = action == 'question'
    if ask:
        words = words.strip()
    identity = record.item.get('review_id', '')
    if not identity:
        raise question_record.AnswerRefused('The sent question has no Review ID.')
    scoped = ScopedWait(review_submissions.submission_key(new_item_dialog.SubmissionKind.QUESTION, record.owner,
                            identity, new_item_dialog.read_submission(record.item.get('review_submission')).request_id)) if ask else NO_SCOPED_WAIT
    message = question_message(action, scope.name, item.title, '', words, item.key)
    document = scope.doc if isinstance(scope, Production) else record.path.parent
    saved: change_page.StoredUserAnswer = {'saved':False,'source':str(record.path),'production':str(document),
        'owner':record.owner,'question':item.title,'answer':words if action == 'answer' else '',
        'message':message,'kind':action}
    if request:
        saved['request'] = request
    if isinstance(scoped, ScopedWait):
        command = scoped.command()
        saved['question_id'] = change_page.scoped_reply_exchange(command)
        saved['question_text'] = words
        saved['scoped_reply'] = command
        saved['message'] = message.replace(change_page.reply_command(item.key),
                                           change_page.reply_command(scoped.key))
    page = change_page.UserQuestionPage(record.path, document, (record.path.stem,), '', saved)

    def save() -> None:
        with update_registration.outstanding_lock(update_registration.outstanding_path(scope)):
            if verify_revision is not None:
                _ = verify_revision()
            superseded = superseded_words(action) if item.state == review_items.ReviewState.WAITING else ""
            update_registration.review_sent_question(record, scope, action, words, scoped.next_wait, superseded=superseded)
        if superseded:
            with review_items.after_store_write(item.key):
                log_superseded(item, superseded, scope=scope)

    delivery = save_delivery(page, record.owner, lambda _key: save(), status, change_page.NoQuestion())
    return delivery, {'answer': words, 'question': 'question sent', 'feedback': 'feedback sent'}[action]


def resume_efficiency(item: review_items.ReviewItem) -> None:
    """Remove the deferred state when a new action replaces it."""
    source = item.source
    assert isinstance(source, review_items.EfficiencySource)
    if candidates.moved():
        return
    identity = decision_store.efficiency_identity(item)
    with efficiency_reviews.ledger_lock(source.path):
        lines = source.path.read_text().splitlines()
        index = int(identity[1:])-1
        if index >= len(lines) or lines[index] != source.line:
            raise ReviewActionChanged('The efficiency ledger entry changed.')
        head, separator, result = review_items.split_efficiency_line(lines[index])
        if result.startswith('deferred'):
            lines[index] = head+separator+re.sub(r'^deferred\b', 'proposed', result, count=1)
            atomic_file.write_text_atomic(source.path, '\n'.join(lines)+'\n')


def save_timed_park[Result](value: str, zone: tzinfo,
                           save: Callable[[datetime, Callable[[datetime], None]], Result], *,
                           require_offset: bool = False) -> Result:
    """Pass the selected deadline and its check to the item's writer."""
    def local_time(time: datetime) -> datetime:
        if require_offset:
            raise ValueError('a time must have a time zone')
        return time.replace(tzinfo=zone)

    until = question_path.read_later(value, local_time)
    if isinstance(until, question_path.UntilDelivered):
        raise question_record.AnswerRefused('Review Later requires a time.')

    def check_deadline(moment: datetime) -> None:
        the_list.require_active_parking(until, moment)

    return save(until, check_deadline)


def _save_review_park(item: review_items.ReviewItem, until: datetime, words: str, *,
                      check_deadline: Callable[[datetime], None],
                      verify_revision: Callable[[], object] | None, root: Path | None, exact_copy: bool = False) -> str:
    event = 'Later until '+question_path.write_later(until)+(': '+words if words else '')
    def record_later(publish_deadline: Callable[[], None]) -> None:
        def check_and_publish() -> None:
            if verify_revision is not None:
                _ = verify_revision()
            check_deadline(datetime.now(UTC))
            publish_deadline()

        record_action(item, event, root=root, check=check_and_publish, exact_copy=exact_copy)

    # Use the same lock order as the Changes form.
    with (change_review.review_delivery_lock(root) if root is not None and isinstance(item.source, review_items.ChangeSource)
          else nullcontext()):
        review_later.save(item.key, until, record_log=record_later)
    return 'later until '+until.strftime('%Y-%m-%d %H:%M %Z')


def studio_later(target: StudioQuestionTarget, value: str, words: str, request: str,
                 status: change_page.DeliveryStatus, *,
                 verify_revision: Callable[[], object]
                 ) -> tuple[ListFeedbackDelivery | change_page.NoMessageDelivery, str]:
    identity = f'L{target.number}'
    zone = user_zone()
    request = request or secrets.token_hex(16)

    def save(until: datetime, check: Callable[[datetime], None]
             ) -> tuple[ListFeedbackDelivery | change_page.NoMessageDelivery, str]:
        until = until.astimezone(zone)
        label = 'later until '+until.strftime('%Y-%m-%d %H:%M %Z')
        message = f'Studio: nate parked item {target.number} {label}.\n\n{words}'
        notice = (the_list.PageItemNotice(request, message, 'park', words, recipient=target.owner,
                                          origin=list_records.PageNoticeOrigin.STUDIO)
                  if words.strip() else the_list.NoPageRequest.ABSENT)

        def check_current(moment: datetime) -> None:
            _ = verify_revision()
            check(moment)

        _ = the_list.park(target.keeper, identity, until, source=list_records.PAGE_SOURCE, notice=notice,
                          note='Later: '+words if words.strip() else '', check_deadline=check_current)
        delivery = (StudioNoticeDelivery(target.keeper, identity, request, status)
                    if isinstance(notice, the_list.PageItemNotice) else change_page.NoMessageDelivery())
        return delivery, label

    return save_timed_park(value, zone, save)


def later(item: review_items.ReviewItem, value: str, words: str, *,
          verify_revision: Callable[[], object] | None = None, root: Path | None = None, exact_copy: bool = False) -> str:
    if isinstance(item.source, review_items.ChangeSource) and isinstance(
            item.source.assignment.production, change_routing.UnavailableProduction):
        raise question_record.AnswerRefused("the production document is not available")
    zone = user_zone()
    return save_timed_park(value, zone, lambda until, check: _save_review_park(
        item, until.astimezone(zone), words, check_deadline=check, verify_revision=verify_revision,
        root=root, exact_copy=exact_copy))


type ActionFeedbackResult = tuple[change_page.MessageDelivery | change_page.NoMessageDelivery, str]


@dataclass(frozen=True)
class NoActionFeedbackReceipt:
    """The request has no saved action or feedback."""


@dataclass(frozen=True)
class ReviewActionWordsDelivery:
    key: str


@dataclass(frozen=True)
class NoReviewActionWordsDelivery:
    """The action has no words to send."""


def action_feedback_page(status: change_page.DeliveryStatus, key: str, action: str, words: str,
                         revision: str, until: str) -> change_page.ReviewPage:
    """Use the form identity even if the action removes the Review card."""
    deadline = until if action == 'later' else ''
    row = hashlib.sha256(json.dumps((key, action, words, revision, deadline)).encode()).hexdigest()
    if action == "feedback" and (request := change_page.studio_request.get()):
        row = change_page.feedback_row(key, request)
    source = status.root / ".review-action-feedback"
    return change_page.ReviewPage(source, status.root, (row,), '')


def retry_action_feedback(status: change_page.DeliveryStatus, key: str, action: str, words: str,
                          revision: str, until: str) -> ActionFeedbackResult | NoActionFeedbackReceipt:
    if action not in ('later', 'read', 'decline', 'feedback') or not words.strip():
        return NoActionFeedbackReceipt()
    page = action_feedback_page(status, key, action, words.strip(), revision, until)
    row = page.rows[0]
    with status.locked():
        stored = status.metadata_page(page)
        if not isinstance(stored, change_page.ReviewMessagePage) or 'action_feedback' not in stored.saved:
            return NoActionFeedbackReceipt()
        answer = stored.saved['action_feedback']['answer']
        if stored.delivery_confirmed():
            return change_page.NoMessageDelivery(), answer
        slots = status.slots(stored, row)
        intent = slots.verdict
        if not isinstance(intent, change_page.DeliveryIntent):
            return NoActionFeedbackReceipt()
        if status.owns_live_claim(stored, row, intent.attempt):
            raise OSError("The Review words are still sending.")
        save_state = status.review_save_state(stored, row, intent)
        if save_state is change_page.ReviewMessageSaveState.NOT_SAVED:
            status.clear_locked(stored, row, slots, 'verdict')
            return NoActionFeedbackReceipt()
        if save_state is change_page.ReviewMessageSaveState.UNKNOWN:
            raise OSError("The Review action save is unconfirmed.")
        status.request_attempts[intent.attempt] = change_page.AttemptOwnership(status.path(stored, row), 'claimed')
        if not stored.saved['saved']:
            stored = replace(stored, saved={**stored.saved, 'saved': True})
        return change_page.MessageDelivery(stored, row, intent.recipients, stored.saved['message'],
                                           intent.attempt, intent.recipients), answer


def save_action_feedback(item: review_items.ReviewItem, action: str, label: str, words: str,
                         save: Callable[[ReviewActionWordsDelivery | NoReviewActionWordsDelivery], str],
                         status: change_page.DeliveryStatus, *,
                         revision: str, until: str = '') -> ActionFeedbackResult:
    """Save the action and send its words without replacing an open question."""
    words = new_item_dialog.optional_feedback(words)
    if not words or not item.owner:
        return change_page.NoMessageDelivery(), save(NoReviewActionWordsDelivery())
    feedback: change_page.ReviewActionFeedback = {'answer': '', 'delivered': False}
    source = item.source
    if isinstance(source, review_items.ChangeSource):
        feedback["linked_item"] = source.row.get(change_review.ITEM, "")
    if action == 'read' and isinstance(source, review_items.InvestigationSource):
        feedback['answer'] = 'marked read'
        feedback['mark_read'] = {'path': str(source.path)}
    return _save_words(item.key, item.owner, item.title, action, label, words, save, status, feedback,
                       revision=revision, until=until)


def save_unapplied_words(key: str, producer: staff.StaffId, title: str, label: str, words: str,
                         save: Callable[[ReviewActionWordsDelivery | NoReviewActionWordsDelivery], str],
                         status: change_page.DeliveryStatus, *, revision: str) -> ActionFeedbackResult:
    """Save the message of an action that was not applied. The server sends it again until the producer has it."""
    if not producer:
        return change_page.NoMessageDelivery(), save(NoReviewActionWordsDelivery())
    return _save_words(key, producer, title, 'feedback', label, words.strip(), save, status,
                       {'answer': '', 'delivered': False}, revision=revision, until='')


def _save_words(key: str, owner: staff.StaffId, title: str, action: str, label: str, words: str,
                save: Callable[[ReviewActionWordsDelivery | NoReviewActionWordsDelivery], str],
                status: change_page.DeliveryStatus, feedback: change_page.ReviewActionFeedback, *,
                revision: str, until: str, team: tuple[staff.StaffId, ...] = ()) -> ActionFeedbackResult:
    page = action_feedback_page(status, key, action, words, revision, until)
    message = new_item_dialog.append_feedback(f'Review: {label}\n{title}', words)
    if team:
        identity = feedback.get("linked_item", "")
        message += (f"\nSet a finish time on {identity}. When the repair is on main, the producer sets {identity} to Delivered. "
                    f"If no repair is necessary, answer nate; the producer then sets {identity} to Delivered.")
    record: change_page.StoredReviewMessage = {
        'saved': False, 'source': str(page.review_list), 'owner': owner, 'message': message,
        'row': page.rows[0], 'action_feedback': feedback,
    }
    def save_answer(delivery_key: str) -> None:
        feedback['answer'] = save(ReviewActionWordsDelivery(delivery_key))

    with status.locked():
        previous = retry_action_feedback(status, key, action, words, revision, until)
        if not isinstance(previous, NoActionFeedbackReceipt):
            return previous
        delivery = save_delivery(change_page.ReviewMessagePage(page.review_list, page.production, page.rows,
                                                               page.token, record),
                                 owner, save_answer, status, change_page.NoQuestion(), team=team)
    return delivery, feedback['answer']


def later_action(item: review_items.ReviewItem, value: str, words: str, status: change_page.DeliveryStatus, *,
                 verify_revision: Callable[[], object] | None = None, root: Path | None = None,
                 feedback_revision: str = '', exact_copy: bool = False) -> ActionFeedbackResult:
    return save_action_feedback(item, 'later', 'Later', words,
        lambda _delivery: later(item, value, words, verify_revision=verify_revision, root=root, exact_copy=exact_copy),
        status,
        revision=feedback_revision, until=value)


def _with_change_feedback(item: list_records.ListItem, key: str, path: Path,
                          event: review_events.ReviewLog) -> list_records.ListItem:
    mapping = item_changes.mapping()
    cells = item_changes.cells(item, key)
    tag = event.feedback_request_id
    if any(e.feedback_request_id == tag for e in review_events.decode(cells.get("Review log", ""))):
        return item
    details = dict(item.record_details[key])
    details["feedback_ids"] = [*cast(list[str], details.get("feedback_ids", [])), tag]
    changed = replace(item, record_details={**item.record_details, key: details},
                      log=(*item.log, mapping.event(key, event)))
    pairs = mapping.exchanges(key, path, cells, {}, (event,), changed, staff.snapshot())
    return mapping.conversation(changed, pairs)


def linked_change_feedback(item: review_items.ReviewItem, words: str, status: change_page.DeliveryStatus, *,
                           revision: str,
                           check: Callable[[], review_items.ReviewItem | tuple[review_items.ReviewItem, change_page.LinkedChange]]
                           ) -> ActionFeedbackResult:
    source = item.source
    assert isinstance(source, review_items.ChangeSource)
    production = source.assignment.production
    assert isinstance(production, Path)
    identity = source.row.get(change_review.ITEM, "")
    if not identity:
        recipients = source.assignment.owner.showrunner_recipients
        if not recipients or not words.strip():
            raise question_record.AnswerRefused('Enter feedback for the showrunner.')

        def standalone(delivery: ReviewActionWordsDelivery | NoReviewActionWordsDelivery) -> str:
            assert isinstance(delivery, ReviewActionWordsDelivery)
            with change_review.checked_review_write(source.path, status.root, check):
                if item_changes.moved():
                    tag = change_page.studio_request.get() or delivery.key
                    event = review_events.ReviewLog(datetime.now(user_zone()), "nate", "feedback: " + words, tag)
                    item_changes.edit_change(source.path, source.row["#"],
                        lambda current, key: _with_change_feedback(current, key, source.path, event))
                else:
                    change_review.record_review_log(source.path, source.row['#'], 'feedback: ' + words, production,
                                                    feedback_request_id=delivery.key)
            return 'feedback sent'

        return save_action_feedback(replace(item, owner=recipients[0]), 'feedback', 'Feedback', words,
                                    standalone, status, revision=revision)

    words = new_item_dialog.optional_feedback(words)
    if not words:
        raise question_record.AnswerRefused('Enter feedback.')
    with (status.locked(), change_review.checked_review_write(source.path, status.root, check) as checked,
          record_store.list_destination_lock()):
        if isinstance(checked, tuple):
            keeper = checked[1].keeper
        else:
            destination = review_destination(item)
            if not isinstance(destination, list_destination.ListDestination):
                raise ReviewActionChanged('Open the change on its List item.')
            keeper = destination.keeper
        with the_list.locked_item(keeper, identity) as current:
            target = linked_change_target(keeper, current, item)
            if target is None:
                raise ReviewActionChanged('The change is no longer on this List item.')
            require_linked_fault_target(target, feedback=True)
            team = target.fault_recipients

            def save(delivery: ReviewActionWordsDelivery | NoReviewActionWordsDelivery) -> str:
                assert isinstance(delivery, ReviewActionWordsDelivery)
                tag = change_page.studio_request.get() or delivery.key
                moment = the_list.now()
                changed = current
                key = item.key
                if item_changes.moved():
                    event = review_events.ReviewLog(moment, "nate", "feedback: " + words, tag)
                    changed = _with_change_feedback(current, key, source.path, event)
                else:
                    change_review.record_review_log(source.path, source.row['#'], 'feedback: ' + words, production,
                                                    feedback_request_id=tag, event_time=moment)
                the_list.save_change_feedback(keeper, changed, key, tag, words, moment)
                item_changes.drop_index()
                return 'feedback sent'

            return _save_words(item.key, team[0], item.title, "feedback", "Feedback", words, save, status,
                               {"answer": "feedback sent", "delivered": False, "linked_item": identity},
                               revision=revision, until="", team=team)


def send(item: review_items.ReviewItem, path: Path, row: str, message: str, save: Callable[[], object],
         status: change_page.DeliveryStatus, *, recipient: staff.StaffId, question_text: str = '',
         scoped: ScopedWait | NoScopedWait = NO_SCOPED_WAIT) -> change_page.MessageDelivery:
    """Save the action and its message under one delivery claim, then deliver it to the recipient."""
    question: change_page.NoQuestion | change_page.OpenQuestion = change_page.NoQuestion()
    saved: change_page.StoredReviewMessage = {'saved':False,'source':str(path),'owner':recipient,'message':message,'row':row}
    if question_text:
        if isinstance(scoped, ScopedWait):
            command = scoped.command()
            saved['scoped_reply'] = command
            identity = change_page.scoped_reply_exchange(command)
            reply = change_page.reply_command(scoped.key)
        else:
            identity = secrets.token_hex(4)
            reply = change_page.reply_command(item.key, identity)
        question = change_page.OpenQuestion(identity, question_text, change_page.NoDelivery())
        saved['message'] = message.replace(change_page.reply_command(item.key), reply)
    page = change_page.ReviewMessagePage(path,path.parent,(row,),'',saved)
    return save_delivery(page, recipient, lambda _key: save(), status, question)


class SubmissionDeliveryPending(OSError):
    """Another request is sending this item."""


_READ_STAFF_AUTHORITY = staff.ReadStaffAuthority()


@dataclass(frozen=True)
class SubmissionDeliveries:
    primary: change_page.MessageDelivery | change_page.NoMessageDelivery = change_page.NoMessageDelivery()
    assignee: change_page.MessageDelivery | change_page.NoMessageDelivery = change_page.NoMessageDelivery()


def prepare_submission_delivery(saved: review_submissions.SavedSubmission, words: str,
                                status: change_page.DeliveryStatus, *, evidence_page: str = "",
                                members: staff.StaffSnapshot | staff.ReadStaffAuthority = _READ_STAFF_AUTHORITY,
                                claims: ExitStack | None = None
                                ) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    """Claim the first message for a published native request."""
    return prepare_submission_deliveries(
        saved, words, status, evidence_page=evidence_page, members=members, claims=claims).primary


def prepare_submission_deliveries(saved: review_submissions.SavedSubmission, words: str,
                                  status: change_page.DeliveryStatus, *, evidence_page: str,
                                  members: staff.StaffSnapshot | staff.ReadStaffAuthority,
                                  claims: ExitStack | None = None) -> SubmissionDeliveries:
    """Save both messages and claim the first message for a native request."""
    with (nullcontext(claims) if claims is not None else ExitStack()) as cleanup:
        with staff.supplied_snapshot(members) if isinstance(members, staff.StaffSnapshot) else nullcontext():
            try:
                deliveries = _claim_submission_delivery(saved.address, status, cleanup, words=words,
                                                        evidence_page=evidence_page)
            except Exception:
                status.keep_first_message(review_submissions.initial_marker(saved.address))
                raise
        if claims is None:
            _ = cleanup.pop_all()
        return deliveries


def ensure_submission_list_item(address: review_submissions.SubmissionAddress) -> None:
    """Finish the List row under the current recipient locks."""
    with review_submissions.submission_for_delivery(address) as filing:
        if isinstance(filing, review_submissions.LocatedSubmission):
            _ensure_list_filing(filing.saved())


def submission_report_row(saved: review_submissions.SavedSubmission) -> list_records.ListItem | list_records.NoListReport:
    """Read the published List row for a filed report."""
    if not isinstance(saved.record, investigation.Investigation) or not saved.record.belongs_on_list:
        return list_records.NoListReport.ABSENT
    with review_submissions.submission_for_delivery(saved.address) as located:
        if isinstance(located, review_submissions.LocatedSubmission):
            record = located.record
            if isinstance(record, investigation.Investigation) and isinstance(
                    record.list_destination, list_destination.ListDestination):
                destination = record.list_destination
                return list_records.load(destination.keeper, f"L{destination.number}")
    raise OSError(f"Cannot read the List filing for {saved.id}.")


STUDIO_CARD_PATH = new_item_dialog.STUDIO_CARD_PATH


def studio_card_url(key: str, *, shown_id: bool = False) -> str:
    fields = {'body': key}
    if shown_id:
        fields['item-kind'] = 'id'
    return STUDIO_CARD_PATH + '?' + urlencode(fields)


def studio_card_place(key: str, *, shown_id: bool = False) -> str:
    """Open the native card inside Studio."""
    return console_paths.console_place_url("studio", studio_card_url(key, shown_id=shown_id))


def submission_list_receipt(saved: review_submissions.SavedSubmission,
                            members: staff.StaffSnapshot) -> dict[str, object]:
    """Read the List receipt from the verified destination."""
    record = saved.record
    fields: dict[str, object] = {}
    try:
        destination = the_list.review_reservation(review_submissions.list_filing_reservation(saved))
        if isinstance(destination, list_destination.ListDestination):
            fields["list_number"] = destination.number
        if isinstance(record, investigation.Investigation) and record.belongs_on_list:
            item = submission_report_row(saved)
            assert isinstance(item, list_records.ListItem)
        elif isinstance(destination, list_destination.ListDestination):
            item = list_records.load(destination.keeper, f"L{destination.number}")
        else:
            return fields
        if isinstance(destination, list_destination.ListDestination) and item.number == destination.number:
            key = review_items.submission_review_key(saved)
            kind = (the_list.investigation_report_kind(record) if isinstance(record, investigation.Investigation)
                    else list_records.ReportKind(saved.kind.value.title()))
            reports = [report for report in list_records.item_reports(item)
                       if report.kind == kind and (report.submission_scope == saved.key
                       or key in (report.evidence_key, report.original_evidence_key))]
            if reports:
                verified = (any(report.submission_scope == saved.key
                                and key in (report.evidence_key, report.original_evidence_key) for report in reports)
                            and investigation.list_destination_has_submission(destination, saved.key))
            else:
                verified = (key in item.reviews or key == the_list.original_question_link(item)
                            or any(exchange.source_key == key for exchange in item.filed_exchanges))
            if verified:
                fields["list_url"] = page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(
                    destination.keeper, destination.number)
    except (OSError, ValueError) as error:
        print(f"review-links New item receipt: {error}", file=sys.stderr)
        return fields
    owner = item.owner.value if isinstance(item.owner, list_records.UnassignedOwner) else review_items.name(item.owner, members)
    fields.update(list_number=item.number, list_owner=owner, list_producer=review_items.name(item.producer, members))
    return fields


def _read_question_filing_fields(path: Path) -> dict[str, object]:
    fields = cast(object, json.loads(path.read_text(encoding="utf-8")))
    if not isinstance(fields, dict):
        raise OSError(f"Invalid List route at {path}.")
    return cast(dict[str, object], fields)


def _question_filing_retry(saved: review_submissions.SavedSubmission, fields: dict[str, object],
                           members: staff.StaffSnapshot) -> review_submissions.ListFilingUnavailable:
    reason = "The saved question needs a current List producer."
    author_field = fields.get("author")
    author = (staff.StaffId(author_field) if isinstance(author_field, str)
              else review_submissions.NewItemAuthor.DECIDING_USER)
    match fields:
        case {"owner": str(owner), "producer": str(producer), "unit": str(unit), "source": str(source)}:
            return review_submissions.ListFilingUnavailable(reason, review_submissions.PendingProducerFiling(
                staff.StaffId(owner), staff.StaffId(producer), unit, source, author))
        case {"assignee": str(assignee)}:
            return review_submissions.ListFilingUnavailable(reason, review_submissions.PendingSelectedFiling(
                review_submissions.list_command_assignee(assignee), author))
        case _:
            pass
    # Older fallback records saved only the reason. Read the assignment from the native question.
    details = saved.details
    if isinstance(details.assignment, new_item_dialog.ChosenAssignee):
        recipient = members.by_id(saved.owner)
        if recipient is None:
            raise OSError(f"The recipient for {saved.id} is unavailable.")
        assignee_row = review_submissions.assigned_member(details.assignment, recipient, members)
        source = new_item_dialog.filing_source(details.notice)
        unit = assignee_row.name if base_kind(assignee_row.kind) == "unit" else ""
        return review_submissions.ListFilingUnavailable(reason, review_submissions.PendingProducerFiling(
            assignee_row.id, recipient.id, unit, source, author))
    return review_submissions.ListFilingUnavailable(reason, review_submissions.PendingSelectedFiling(author=author))


def _refresh_studio_question_route(saved: review_submissions.SavedSubmission, reservation: Path,
                                   route: review_submissions.ListFilingRoute | review_submissions.ListFilingUnavailable
                                   | review_submissions.NoListFiling, members: staff.StaffSnapshot
                                   ) -> review_submissions.ListFilingRoute:
    """Resolve the keeper before publishing a new or reserved row."""
    path = reservation.with_name("list-filing.json")
    if record_store.saved_path_exists(reservation):
        if isinstance(route, dict):
            return route
        raise OSError(f"Cannot read the reserved List route for {saved.id}.")
    keeper = record_store.list_keeper(conf.read_or_repository("console"), members)
    if isinstance(route, dict) and keeper is not None and route["keeper"] == keeper.id:
        return route
    if not isinstance(route, review_submissions.ListFilingUnavailable):
        route = _question_filing_retry(saved, _read_question_filing_fields(path), members)
    return review_submissions.retry_list_filing_route(saved, route, members)


SUBMISSION_TYPES = {new_item_dialog.SubmissionKind.BUG: list_records.ItemType.BUG,
                    new_item_dialog.SubmissionKind.QUESTION: list_records.ItemType.QUESTION,
                    new_item_dialog.SubmissionKind.PROPOSAL: list_records.ItemType.PROPOSAL,
                    new_item_dialog.SubmissionKind.INVESTIGATION: list_records.ItemType.INVESTIGATION}


def _submission_reference(saved: review_submissions.SavedSubmission) -> str:
    """Name the reserved List item or the title of the Review record."""
    reserved = the_list.review_reservation(review_submissions.list_filing_reservation(saved))
    if isinstance(reserved, list_destination.ListDestination):
        return f"List item {reserved.number}"
    if isinstance(saved.record, investigation.Investigation) and isinstance(
            saved.record.list_destination, list_destination.ListDestination):
        return f"List item {saved.record.list_destination.number}"
    return f"“{review_submissions.title_for_kind(saved.kind, saved.words)}”"


def _summary_title_line(saved: review_submissions.SavedSubmission, recipient: staff.StaffId) -> str:
    """Ask the recipient for the summary title of the filed List row if the recipient writes it.

    The assignee that nate chose writes it if it is a showrunner or a unit. Else the producer writes it.
    """
    reserved = the_list.review_reservation(review_submissions.list_filing_reservation(saved))
    if not isinstance(reserved, list_destination.ListDestination):
        return ""
    try:
        item = list_records.load(reserved.keeper, f"L{reserved.number}")
    except list_records.ListError:
        return ""  # The filing was skipped: no List row has a title to change.
    assignment = saved.details.assignment
    writer = item.producer
    if (isinstance(assignment, new_item_dialog.ChosenAssignee) and assignment.id == item.owner
            and (assignee := staff.by_id(assignment.id)) is not None and the_list.uses_owner_update(assignee)
            and the_list.nate_filed_with_new_item(item)):
        writer = assignment.id
    if writer != recipient:
        return ""
    source = review_items.name(writer, staff.snapshot()) if writer == reserved.keeper else ""
    return "\n\n" + the_list.summary_title_request(item.id, list_records.item_type(item), source=source)


def _add_submission_list_row(saved: review_submissions.SavedSubmission, route: review_submissions.ListFilingRoute,
                             reservation: Path, members: staff.StaffSnapshot) -> list_destination.ListDestination:
    key = review_items.submission_review_key(saved)
    evidence = studio_card_place(key)
    words = saved.words
    keeper = route["keeper"]
    title = review_submissions.title_for_kind(saved.kind, words)
    named = list_records.title_type(title)
    requester = (the_list.filing_requester(route["author"], members) if "author" in route
                 else list_records.RequestedBy.NATE)
    return the_list.file_review_item(keeper, title,
                                     owner=route["owner"], producer=route["producer"],
                                     unit=the_list.ReviewListUnit(route["unit_id"]) if "unit_id" in route else route["unit"],
                                     words=words, evidence=evidence, review_key=key, source=route["source"],
                                     reservation=reservation, requested_by=requester,
                                     item_type=named if isinstance(named, list_records.ItemType) else SUBMISSION_TYPES[saved.kind])


def _ensure_studio_question_filing(saved: review_submissions.SavedSubmission,
                                   record: update_registration.QuestionRecord) -> None:
    from scripts.review_links import answer_sources

    if record.path.parent.name == "unallocated-list":
        members = staff.snapshot()
        if record_store.list_keeper(conf.read_or_repository("console"), members) is not None:
            the_list.allocate_saved_question(record, members)
            return
    with update_registration.wrap_question_locks(record.owner):
        reservation = review_submissions.list_filing_reservation(saved)
        path = reservation.with_name("list-filing.json")
        if not record_store.saved_path_exists(path):
            if record_store.saved_path_exists(reservation):
                raise OSError(f"Cannot find the reserved List route for {saved.id}.")
            return
        saved_route = review_submissions.list_filing_route(saved)
        if isinstance(saved_route, review_submissions.NoListFiling):
            if not record_store.saved_path_exists(reservation.with_name("first-message.json")):
                return
            if _read_question_filing_fields(path).keys() == {"skipped"}:
                return
        members = staff.snapshot()
        if (not record_store.saved_path_exists(reservation)
                and record_store.list_keeper(conf.read_or_repository("console"), members) is None):
            def save_fallback() -> None:
                if isinstance(saved_route, review_submissions.NoListFiling):
                    return
                reason = "The List has no active producer."
                fields = _read_question_filing_fields(path)
                atomic_file.write_text_atomic(path, json.dumps({**fields, "skipped": reason}) + "\n", new_file_mode=0o600)
                print(f"Review List filing {saved.id}: {reason}", file=sys.stderr)

            answer_sources.finish_studio_question_without_keeper(record, save_fallback)
            return

        def file_row() -> list_destination.ListDestination:
            route = _refresh_studio_question_route(saved, reservation, saved_route, members)
            return _add_submission_list_row(saved, route, reservation, members)

        def skip_unavailable_producer(error: the_list.UnavailableListProducer) -> None:
            if not isinstance(saved_route, dict):
                raise error
            _skip_submission_list_filing(saved, reservation, str(error), saved_route)

        answer_sources.file_list_submission_question(
            record, reservation, file_row, members, skip_unavailable_producer=skip_unavailable_producer)


def _complete_item_route(saved: review_submissions.SavedSubmission, destination: list_destination.ListDestination,
                         unavailable: review_submissions.ListFilingUnavailable) -> None:
    """Give the saved item its producer after the producer map returns. Keep a producer from a later change."""
    members = staff.snapshot()
    route = review_submissions.resolve_filing_route(
        unavailable, saved.owner, saved.id, saved.details.notice, members)
    if route["producer"] != destination.keeper:
        _ = the_list.complete_filing_producer(destination.keeper, f"L{destination.number}", route["producer"],
                                              source=route["source"])
    review_submissions.save_filing_route(saved, route)


def _ensure_list_filing(saved: review_submissions.SavedSubmission) -> None:
    """Finish a staged List row before claiming its notice."""
    record = saved.record
    if isinstance(record, update_registration.QuestionRecord):
        _ensure_studio_question_filing(saved, record)
        return
    if review_submissions.stored_investigation(record):
        return
    reservation = review_submissions.list_filing_reservation(saved)
    route_saved = record_store.saved_path_exists(reservation.with_name("list-filing.json"))
    route = review_submissions.list_filing_route(saved)
    if isinstance(record, investigation.Investigation) and isinstance(record.list_move, investigation.PendingListMove):
        raise list_destination.InvestigationError(investigation.LIST_MOVE_PENDING)
    if isinstance(record, investigation.Investigation) and record.belongs_on_list:
        kind = the_list.investigation_report_kind(record)
        if isinstance(kind, list_records.ReportKind):
            if isinstance(record.list_destination, list_destination.ListDestination):
                report = the_list.report_from_investigation(record, kind, review_items.investigation_record_key(record))
                the_list.verify_report_destination(record.list_destination, report)
                if new_records.list_path(saved.path) and isinstance(route, review_submissions.ListFilingUnavailable):
                    _complete_item_route(saved, record.list_destination, route)
            else:
                members = staff.snapshot()
                if isinstance(route, review_submissions.ListFilingUnavailable):
                    route = review_submissions.retry_list_filing_route(saved, route, members)
                try:
                    _ = investigation.file_on_list(saved.path, lambda current: the_list.file_investigation_report(
                        current, kind, members, route=route, reservation=reservation,
                        source="nate via New item"),
                        mode=(investigation.ListFilingMode.MOVE_BUG
                              if record.purpose is investigation.InvestigationPurpose.MOVING_LEGACY_BUG
                              else investigation.ListFilingMode.NEW_REPORT))
                except list_records.ListError as error:
                    raise OSError(f"Cannot file {saved.id} on the List: {error}") from error
        return
    if isinstance(record, Issue) and not isinstance(route, review_submissions.NoListFiling):
        members = staff.snapshot()
        if isinstance(route, review_submissions.ListFilingUnavailable):
            route = review_submissions.retry_list_filing_route(saved, route, members)
        file_report = cast(Callable[[review_submissions.SavedSubmission, review_submissions.ListFilingRoute,
                                     staff.StaffSnapshot, Path], list_destination.ListDestination],
                           import_module("scripts.review_links.decision_items").file_sent_proposal)
        try:
            _ = file_report(saved, route, members, reservation)
        except list_records.ListError as error:
            raise OSError(f"Cannot file {saved.id} on the List: {error}") from error
        return
    if isinstance(route, review_submissions.NoListFiling):
        if record_store.saved_path_exists(reservation):
            raise OSError(f"Cannot find the reserved List route for {saved.id}.")
        if route_saved:
            with record_store.list_destination_lock():
                _ = the_list.review_fallback_destination(review_items.submission_review_key(saved))
        return
    if isinstance(route, review_submissions.ListFilingUnavailable):
        _skip_submission_list_filing(saved, reservation, route.reason, route)
        return
    try:
        _ = _add_submission_list_row(saved, route, reservation, staff.snapshot())
    except the_list.UnavailableListProducer as error:
        _skip_submission_list_filing(saved, reservation, str(error), route)


def _skip_submission_list_filing(
    saved: review_submissions.SavedSubmission, reservation: Path, reason: str,
    route: review_submissions.ListFilingRoute | review_submissions.ListFilingUnavailable,
) -> None:
    with record_store.list_destination_lock():
        destination = the_list.review_fallback_destination(review_items.submission_review_key(saved))
        if isinstance(destination, list_destination.ListDestination):
            raise list_records.ListError("The Review source still has a List destination.")
        reserved = the_list.review_reservation(reservation)
        if isinstance(reserved, list_destination.ListDestination):
            if isinstance(route, review_submissions.ListFilingUnavailable) or record_store.saved_path_exists(
                    list_records.folder(reserved.keeper) / f"L{reserved.number}.md"):
                raise list_records.ListError("The Review source still has a List reservation.")
        review_submissions.skip_list_filing(saved, reason)


def submission_delivery_path(saved: review_submissions.SavedSubmission, status: change_page.DeliveryStatus,
                             row: str) -> Path:
    """Reuse a claim from before registration. Start new owner claims on the registered item."""
    path = saved.original_path
    if row != saved.request_id:
        return path
    if (isinstance(saved.record, update_registration.QuestionRecord)
            and update_registration.list_question_path(saved.path) and path != saved.path
            and not update_registration.list_question_path(path)
            and not change_routing.delivery_path(status.root, path, row).is_file()):
        path = saved.path
    if path == saved.path and saved.owner != saved.recipient_id:
        return status.previous_submission_source(row, path)
    return path


class MovedNotice(Enum):
    ABSENT = "The item has no notice."
    PENDING = "The notice needs delivery."
    SENT = "The recipient has the notice."


def moved_first_notice(saved: review_submissions.SavedSubmission) -> MovedNotice:
    record = saved.record
    if isinstance(record, investigation.Investigation) and review_submissions.stored_investigation(record):
        target = record.list_destination
        if isinstance(target, list_destination.ListDestination):
            item = list_records.load(target.keeper, f"L{target.number}")
            notice = the_list.feedback_requests(item).get(saved.request_id)
            if notice is not None and notice.action == "moved-form":
                return MovedNotice.SENT if notice.state == "sent" else MovedNotice.PENDING
    return MovedNotice.ABSENT


def recover_moved_submission(root: Path, saved: review_submissions.SavedSubmission) -> None:
    """Keep both claims across a stop between the two deliveries."""
    record = saved.record
    assert isinstance(record, investigation.Investigation)
    status = change_page.DeliveryStatus(root)
    with status.locked():
        if change_routing.delivery_path(root, saved.original_path, saved.request_id).is_file():
            return
        notice = moved_first_notice(saved)
        if notice is MovedNotice.ABSENT and not review_submissions.first_message_pending(saved):
            return
        copy = save_submission_assignee_copy(saved, status)
    if notice is not MovedNotice.SENT:
        if not review_submissions.send_moved_notice(root, investigation.investigation_record_key(record), saved):
            return
    with ExitStack() as claims:
        delivery = claim_saved_assignee_copy(copy, status, claims=claims)
        if isinstance(delivery, change_page.MessageDelivery):
            outcome = change_page.deliver_with_outcome(delivery, status)
            if not isinstance(outcome, change_page.DeliveryConfirmed):
                return
    review_submissions.clear_initial_delivery(saved.address)


def _claim_submission_delivery(address: review_submissions.SubmissionAddress, status: change_page.DeliveryStatus,
                               claims: ExitStack, *, words: str = "", evidence_page: str = ""
                               ) -> SubmissionDeliveries:
    if address.kind is not new_item_dialog.SubmissionKind.QUESTION:
        with review_submissions.submission_for_delivery(address) as filing:
            if isinstance(filing, review_submissions.NoNativeSubmission):
                return SubmissionDeliveries()
            saved = filing.saved()
            _ensure_list_filing(saved)
        if (review_submissions.stored_investigation(saved.record)
                and not change_routing.delivery_path(status.root, saved.original_path, saved.request_id).is_file()):
            recover_moved_submission(status.root, saved)
            if review_submissions.first_message_pending(saved):
                # A send that is not confirmed gives no error here. The next check repeats it.
                status.keep_first_message(review_submissions.initial_marker(address))
            return SubmissionDeliveries()

    with status.locked(), review_submissions.submission_for_delivery(address) as located:
        if isinstance(located, review_submissions.NoNativeSubmission):
            return SubmissionDeliveries()
        saved = located.saved()
        if not saved.awaiting_reply:
            # A replay must leave the first message for recovery until the moved save succeeds.
            if (review_submissions.stored_question(saved.record)
                    and not change_routing.delivery_path(status.root, saved.original_path, saved.request_id).is_file()):
                return SubmissionDeliveries()
            copy = save_submission_assignee_copy(saved, status)
            review_submissions.clear_initial_delivery(address)
            return SubmissionDeliveries(assignee=copy)
        row = saved.request_id
        path = submission_delivery_path(saved, status, row)
        placeholder = change_page.ReviewPage(path, path.parent, (row,), '')
        stored = status.metadata_page(placeholder)
        slots = status.slots(placeholder, row)
        intent = slots.verdict
        stored_request = isinstance(stored, change_page.ReviewMessagePage) and stored.saved.get('submission_request') == row
        if isinstance(stored, change_page.ReviewMessagePage) and stored_request and stored.saved.get('submission_delivered'):
            copy = save_submission_assignee_copy(saved, status)
            review_submissions.clear_initial_delivery(address)
            return SubmissionDeliveries(assignee=copy)
        if (address.kind is new_item_dialog.SubmissionKind.PROPOSAL
                or address.kind is new_item_dialog.SubmissionKind.QUESTION
                and not (stored_request and isinstance(intent, change_page.DeliveryIntent))):
            _ensure_list_filing(saved)
        copy = save_submission_assignee_copy(saved, status)
        if not saved.awaiting_reply:
            review_submissions.clear_initial_delivery(address)
            return SubmissionDeliveries(assignee=copy)
        if isinstance(intent, change_page.DeliveryIntent) and status.owns_live_claim(placeholder, row, intent.attempt):
            raise SubmissionDeliveryPending("This item is still sending.")
        if review_submissions.reply_proof_waits_for_move(saved):
            raise reply_tokens.UnavailableReplyWait("The item is not ready for delivery.")
        command: change_page.ScopedReplyCommand = {'key': saved.key, 'exchange': saved.details.reply_exchange}
        saved_command = stored.saved.get('scoped_reply') if isinstance(stored, change_page.ReviewMessagePage) else None
        if (isinstance(stored, change_page.ReviewMessagePage) and stored.saved.get('submission_request') == row
                and saved_command is not None and saved_command['key'] == saved.key
                and new_item_dialog.matches_reply_reference(saved.details, change_page.scoped_reply_exchange(saved_command))):
            page = stored
        else:
            evidence = ""
            if evidence_page:
                key = review_items.submission_review_key(saved)
                evidence = "\n\nEvidence in Studio\n" + urljoin(evidence_page, studio_card_place(key))
            notice = saved.details.notice
            label = saved.kind.value
            source = " from Review"
            if isinstance(notice, new_item_dialog.SubmissionNotice):
                if not isinstance(notice.kind, new_item_dialog.SubmissionKind):
                    label = notice.kind.capitalize()
                if notice.from_command:
                    source = ""
            assignment_line = ""
            assignment = saved.details.assignment
            if isinstance(assignment, new_item_dialog.ChosenAssignee):
                name = review_items.name(assignment.id, staff.snapshot())
                assignment_line = f"\n{name} is the assignee."
            elif (recipient := staff.by_id(saved.owner)) is not None and base_kind(recipient.kind) == "producer":
                assignment_line = "\nYou assign it."
            # The evidence stays last: the List report delivery rewrites it in place.
            title_line = _summary_title_line(saved, saved.owner)
            message = (f'New {label} {_submission_reference(saved)}{source}.{assignment_line}\n\n{words or saved.words}{title_line}{evidence}\n\n'
                       + change_page.reply_command(saved.key))
            reply = review_submissions.list_reply(saved.key)
            # The assignee gets the command with its own message, so this one is for the owner of the record.
            receiver = saved.owner if reply is None or saved.owner in reply.route else reply.receiver
            record: change_page.StoredReviewMessage = {
                'source': str(path), 'row': row, 'saved': True, 'owner': receiver,
                'message': message, 'submission_request': row, 'scoped_reply': command,
            }
            page = change_page.ReviewMessagePage(path, path.parent, (row,), '', record)
            # A new wait changes the message. Give it a new delivery key.
            intent = change_page.NoDelivery()
        if not isinstance(intent, change_page.DeliveryIntent):
            atomic_file.sync_folder(saved.path.parent)
            recipient = staff.StaffId(page.saved['owner'])
            intent = change_page.DeliveryIntent(secrets.token_hex(), 'verdict', recipients=(recipient,))
        delivery = change_page.MessageDelivery(page, row, intent.recipients, page.saved['message'], intent.attempt,
                                               (staff.StaffId(page.saved['owner']),))
        _ = change_page.outbound_review_message(delivery)
        if slots.verdict != intent:
            status.write_slots(page, row, slots.updated('verdict', intent))
        _ = claims.callback(status.release_owned_claims, (intent.attempt,))
        status.request_attempts[intent.attempt] = change_page.AttemptOwnership(status.path(page, row), 'claimed')
        review_submissions.clear_initial_delivery(address)
    return SubmissionDeliveries(delivery, copy)


def save_submission_assignee_copy(saved: review_submissions.SavedSubmission,
                                  status: change_page.DeliveryStatus
                                  ) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    assignment = saved.details.assignment
    if not isinstance(assignment, new_item_dialog.ChosenAssignee) or assignment.id == saved.owner:
        return change_page.NoMessageDelivery()
    message = (f'New {saved.kind.value} {_submission_reference(saved)}. You are the assignee.'
               + _summary_title_line(saved, assignment.id))
    atomic_file.sync_folder(saved.path.parent)
    author = new_item_dialog.filing_author(new_item_dialog.command_filing(saved.details.notice))
    source = submission_delivery_path(saved, status, saved.request_id + change_page.ASSIGNEE_ROW_SUFFIX)
    reply = review_submissions.list_reply(saved.key)
    reply_text = reply.text if reply is not None and assignment.id in reply.route else ""
    return save_assignee_copy(source, saved.details.request_id, assignment.id, message, saved.words, status,
                              author=author, reply_text=reply_text)


def save_assignee_copy(source: Path, request: str, assignee: staff.StaffId, message: str, words: str,
                       status: change_page.DeliveryStatus, *, author: str, reply_text: str = ""
                       ) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    """Save the copy under the delivery lock before the first-message claim."""
    row = request + change_page.ASSIGNEE_ROW_SUFFIX
    path = status.previous_submission_source(row, source)
    placeholder = change_page.ReviewPage(path, path.parent, (row,), '')
    stored = status.metadata_page(placeholder)
    slots = status.slots(placeholder, row)
    if isinstance(stored, change_page.ReviewMessagePage) and stored.delivery_confirmed():
        return change_page.NoMessageDelivery()
    intent = slots.verdict
    if isinstance(stored, change_page.ReviewMessagePage) and isinstance(intent, change_page.DeliveryIntent):
        page = stored
    else:
        record: change_page.StoredReviewMessage = {
            'source': str(path), 'row': row, 'saved': True, 'owner': assignee,
            'message': (new_item_dialog.append_feedback(message, words, author=author)
                        + (f"\n\n{reply_text}" if reply_text else "")), 'submission_request': row,
        }
        page = change_page.ReviewMessagePage(path, path.parent, (row,), '', record)
        intent = change_page.DeliveryIntent(secrets.token_hex(), 'verdict', recipients=(assignee,))
        status.write_slots(page, row, slots.updated('verdict', intent))
    return change_page.MessageDelivery(page, row, intent.recipients, page.saved['message'], intent.attempt,
                                       (staff.StaffId(page.saved['owner']),))


def claim_saved_assignee_copy(delivery: change_page.MessageDelivery | change_page.NoMessageDelivery,
                              status: change_page.DeliveryStatus, *, claims: ExitStack
                              ) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    if isinstance(delivery, change_page.MessageDelivery):
        page, row, attempt = delivery.page, delivery.row, delivery.attempt
        with status.locked():
            stored = status.metadata_page(page)
            if isinstance(stored, change_page.ReviewMessagePage) and stored.delivery_confirmed():
                return change_page.NoMessageDelivery()
            if status.owns_live_claim(page, row, attempt):
                raise SubmissionDeliveryPending("This item's assignee copy is still sending.")
            _ = claims.callback(status.release_owned_claims, (attempt,))
            status.request_attempts[attempt] = change_page.AttemptOwnership(status.path(page, row), 'claimed')
    return delivery


def recover_interrupted_list_reports(*, stopping: Callable[[], bool] = lambda: False) -> None:
    """Complete native reports even when a delivery claim has no first-message marker."""
    pending = ([investigation.InvestigationPurpose.BUG_REPORT], [investigation.InvestigationPurpose.ENHANCEMENT],
               [investigation.InvestigationPurpose.FEATURE],
               [investigation.InvestigationPurpose.TASK], [investigation.InvestigationPurpose.LIST_INVESTIGATION])
    try:
        owners = record_store.store_owners(record_store.RecordKind.INVESTIGATION, strict=True)
    except OSError as error:
        print(f"List report recovery: {error}", file=sys.stderr)
        return
    for owner in owners:
        if stopping():
            return
        try:
            paths = tuple(investigation.review_record_paths(owner, strict=True))
        except (OSError, ValueError) as error:
            print(f"List report recovery for {owner}: {error}", file=sys.stderr)
            continue
        for path in paths:
            if stopping():
                return
            try:
                header = record_store.read_header(path, keys=frozenset(("purpose", "list_destination")), strict=True)
                if header.get("purpose") not in pending or header.get("list_destination"):
                    continue
                record = investigation.read_review_record(path)
                if record.submission_scope:
                    scoped = new_item_dialog.read_submission_key(record.submission_scope)
                    ensure_submission_list_item(review_submissions.SubmissionAddress(
                        scoped.kind, scoped.recipient_id, scoped.request_id))
                elif record.purpose is investigation.InvestigationPurpose.LIST_INVESTIGATION:
                    the_list.finish_cli_investigation(path, staff.snapshot())
            except (OSError, ValueError, RuntimeError, staff.StaffRefused) as error:
                print(f"List report recovery {path}: {error}", file=sys.stderr)


def recover_submission_deliveries(status: change_page.DeliveryStatus, review_path: str, *,
                                  stopping: Callable[[], bool] = lambda: False) -> None:
    """Claim the first messages that were interrupted before the claim saved."""
    for path in record_store.state_root().glob("*/unallocated-list/Q*.md"):
        if stopping():
            return
        try:
            members = staff.snapshot()
            if record_store.list_keeper(conf.read_or_repository("console"), members) is None:
                break
            record = update_registration.read_question_record(path, path.parent.parent.name)
            the_list.allocate_saved_question(record, members)
        except (OSError, ValueError, RuntimeError, staff.StaffRefused, update_registration.RegistrationFailure) as error:
            print(f"List question recovery {path}: {error}", file=sys.stderr)
    retry_submission_deliveries(status, review_path, stopping=stopping, startup=True)


def retry_submission_deliveries(status: change_page.DeliveryStatus, review_path: str, *,
                                stopping: Callable[[], bool] = lambda: False, startup: bool = False) -> None:
    with status.deferred_delivery_lock:
        claimed = tuple(status.claimed_messages)
    if claimed:
        change_page.recover_review_messages(status, paths=claimed, stopping=stopping)
    with status.deferred_delivery_lock:
        paths, status.first_messages = status.first_messages, set()
        scan = startup or status.retry_first_scan
        status.retry_first_scan = False
    if not scan and not paths:
        return

    def keep_error(path: Path, error: Exception, request_id: str = "") -> None:
        status.keep_first_message(path)
        # Each marker has the same file name, so the line names the item.
        status.report_delivery_error(path, error, label=f"Review first message {request_id or path}")

    try:
        messages = tuple(review_submissions.pending_initial_deliveries(
            status.root, stopping=stopping, paths=None if scan else paths, failed=keep_error))
    except (OSError, ValueError, RuntimeError) as error:
        with status.deferred_delivery_lock:
            status.retry_first_scan = True
        status.report_delivery_error(status.root, error)
        return
    for pending in messages:
        if stopping():
            return
        try:
            page = pending.evidence_origin + review_path if pending.evidence_origin else ""
            with ExitStack() as claims:
                deliveries = _claim_submission_delivery(pending.address, status, claims, evidence_page=page)
                try:
                    change_page.deliver(deliveries.primary, status)
                finally:
                    copy = claim_saved_assignee_copy(deliveries.assignee, status, claims=claims)
                    change_page.deliver(copy, status)
        except Exception as error:
            marker = review_submissions.initial_marker(pending.address)
            keep_error(marker, error, pending.address.request_id)
            try:
                receipt_alert.check_first_message(status, marker, pending.address.recipient_id)
            except Exception as failure:
                status.report_delivery_error(marker, failure)


def save_delivery(page: change_page.ReviewMessagePage | change_page.UserQuestionPage, owner: staff.StaffId,
                  save: Callable[[str], object], status: change_page.DeliveryStatus,
                  question: change_page.NoQuestion | change_page.OpenQuestion, *,
                  team: tuple[staff.StaffId, ...] = ()) -> change_page.MessageDelivery:
    row = page.rows[0]
    with status.locked():
        source = change_page.ReviewPage(page.review_list, page.production, page.rows, page.token)
        previous_page = status.metadata_page(source)
        previous_slots = status.slots(page, row)
        attempt = change_page.studio_request.get() if row.startswith("change-feedback-") else secrets.token_hex()
        intent = change_page.DeliveryIntent(attempt,'verdict',recipients=team or (owner,))
        slots = change_page.DeliverySlots(change_page.NoDelivery(),intent,question)
        studio = isinstance(page, change_page.UserQuestionPage) and change_page.studio_review_delivery(page)
        if studio:
            row = f"{row}/Studio/{attempt}"
            page = replace(page, rows=(row,), saved={**page.saved, "studio_delivery_row": row})
        status.write_slots(page,row,slots)
        status.request_attempts[attempt] = change_page.AttemptOwnership(status.path(page,row),'claimed')
        try:
            if studio:
                # The reply uses the source row. Each saved message uses its own row.
                reply_page = previous_page if previous_slots.intents() else source
                status.write_slots(reply_page, source.rows[0], replace(previous_slots, question=question))
            _ = save(change_page.review_delivery_key(page.review_list, row, attempt))
        except BaseException:
            _ = status.request_attempts.pop(attempt, None)
            if studio:
                status.discard_studio_delivery(page, row)
            # A handoff can fail after the item write. Keep the claim so recovery can check the feedback event.
            if not (team and row.startswith("change-feedback-")):
                status.write_slots(previous_page, source.rows[0], previous_slots)
            raise
        page = replace(page,saved={**page.saved,'saved':True})
        status.mark_review_saved(page, row, slots, intent)
    return change_page.MessageDelivery(page,row,intent.recipients,page.saved['message'],attempt,intent.recipients)


def message_text(item: review_items.ReviewItem, action: str, words: str) -> str:
    heading = {'question':'Ask question','feedback':'feedback sent','approve':'Approve','decline':'Decline'}[action]
    message = f'Review: {heading}\n{item.title}'+('\n'+words if words else '')
    if action == 'question':
        message += '\nAnswer with this command:\n'+change_page.reply_command(item.key)
    return message


def work_question(item: review_items.ReviewItem, words: str, status: change_page.DeliveryStatus,
                  verify_revision: Callable[[], object] | None, attempt: str
                  ) -> tuple[change_page.MessageDelivery | change_page.NoMessageDelivery, str] | None:
    destination = review_destination(item)
    if not isinstance(destination, list_destination.ListDestination):
        return None
    if verify_revision is not None:
        _ = verify_revision()
    delivery = list_question_delivery.ask_work(destination.keeper, f"L{destination.number}", item.key,
                                               item.owner, words, status, attempt=attempt, replace_wait=True)
    return delivery, "question saved" if isinstance(delivery, change_page.NoMessageDelivery) else "question sent"


def investigation_action(item: review_items.ReviewItem, action: str, words: str,
                         status: change_page.DeliveryStatus, *,
                         verify_revision: Callable[[], object] | None = None, feedback_revision: str = '',
                         exact_copy: bool = False, question_request: str = ''
                         ) -> tuple[change_page.MessageDelivery | change_page.NoMessageDelivery, str]:
    if action == "question" and (saved_question := work_question(item, words, status, verify_revision, question_request)) is not None:
        return saved_question
    source = item.source
    assert isinstance(source,review_items.InvestigationSource)
    record = source.record
    waiting = item.state == review_items.ReviewState.WAITING
    scoped = (ScopedWait(review_submissions.submission_key(new_item_dialog.SubmissionKind(record.kind.value),
                                                          record.owner, record.id, record.submission.request_id))
              if action == 'question' and isinstance(record.submission, new_item_dialog.ReviewSubmission) else NO_SCOPED_WAIT)
    if action != 'read' and not words.strip():
        raise list_destination.InvestigationError('enter your words')
    def save(delivery: ReviewActionWordsDelivery | NoReviewActionWordsDelivery) -> None:
        if exact_copy or isinstance(delivery, ReviewActionWordsDelivery):
            try:
                _ = investigation.review_action(
                    record.owner, record.id, action, words,
                    path=investigation.InvestigationReviewCopy(source.path, record), check=verify_revision,
                    next_wait=scoped.next_wait,
                    feedback_key=delivery.key if isinstance(delivery, ReviewActionWordsDelivery) else '')
            except investigation.InvestigationReviewChanged as error:
                raise ReviewActionChanged(str(error)) from error
        elif isinstance(scoped, ScopedWait):
            _ = investigation.review_action(record.owner, record.id, action, words, next_wait=scoped.next_wait, check=verify_revision)
        elif waiting:
            investigation.change_waiting(record, action, words, check=verify_revision)
        elif action == 'read':
            _ = investigation.mark_read(record.owner, record.id, words, check=verify_revision)
        else:
            _ = investigation.review_action(record.owner, record.id, action, words, check=verify_revision)
        if waiting:
            with review_items.after_store_write(item.key):
                saved = (replace(item, source=replace(source, record=investigation.read_review_record(source.path)))
                         if exact_copy else item)
                record_superseded(saved, action, exact_copy=exact_copy)
    if action == 'read':
        def mark_read(delivery: ReviewActionWordsDelivery | NoReviewActionWordsDelivery) -> str:
            save(delivery)
            with review_items.after_store_write(item.key):
                clear_wait(item, status)
            return 'marked read'
        return save_action_feedback(item, 'read', 'Mark read', words, mark_read, status, revision=feedback_revision)
    message = 'Review: '+('Ask question' if action == 'question' else 'feedback sent')+'\n'+words
    if action == 'question':
        message += '\nAnswer with this command:\n'+change_page.reply_command(item.key)
    path = source.path
    delivery = send(item,path,record.id,message,lambda: save(NoReviewActionWordsDelivery()),status,recipient=item.owner,
                    question_text=words if action == 'question' else '', scoped=scoped)
    return delivery,('question sent' if action == 'question' else 'feedback sent')


def approval_assignees(members: staff.StaffSnapshot) -> tuple[staff.StaffRow, ...]:
    """List the current showrunners and unit directors by name."""
    return tuple(sorted(staff.active(members, 'showrunner') + staff.active(members, 'unit'),
                        key=lambda member: (member.name.casefold(), member.id)))


def decision_action(item: review_items.ReviewItem, action: str, words: str,
                    status: change_page.DeliveryStatus, *, assignee: str = '',
                    verify_revision: Callable[[], object] | None = None, feedback_revision: str = '',
                    question_request: str = ''
                    ) -> tuple[change_page.MessageDelivery | change_page.NoMessageDelivery, str]:
    """Apply Approve, Decline, Send feedback or Ask question to a proposal or an efficiency."""
    if action == "question" and (saved_question := work_question(item, words, status, verify_revision, question_request)) is not None:
        return saved_question
    source = item.source
    if action in ('feedback','question') and not words.strip():
        raise question_record.AnswerRefused('enter your words')
    waiting = item.state == review_items.ReviewState.WAITING
    recipient = item.owner
    approve_proposal_for_unit = False
    logged = {'feedback':'feedback sent','question':'question','approve':'Approve','decline':'Decline'}[action]
    message = message_text(item,action,words)
    if action == 'approve':
        members = staff.snapshot()
        if assignee:
            assigned = next((member for member in approval_assignees(members) if member.id == assignee), None)
            if assigned is None:
                raise question_record.AnswerRefused('Choose a current showrunner or unit director.')
            approve_proposal_for_unit = isinstance(source, review_items.ProposalSource) and base_kind(assigned.kind) == 'unit'
            recipient = assigned.id
            answer = logged = f'approved, assigned to {assigned.name}'
            if not approve_proposal_for_unit:
                message += '\nThe user assigned this item to you.'
        else:
            answer = 'approved, sent to '+review_items.name(item.owner, members)
    else:
        answer = {'decline':'declined','feedback':'feedback sent','question':'question sent'}[action]
    logged += ': '+words if words else ''
    mark: MarkChange = ReviewMark.WAITING if action == 'question' else ReviewMark.DONE
    events = (superseded_words(action), logged) if waiting else (logged,)
    if isinstance(source, review_items.EfficiencySource):
        identity = decision_store.efficiency_identity(item)
        if action == 'decline':
            def decline(_delivery: ReviewActionWordsDelivery | NoReviewActionWordsDelivery) -> str:
                try:
                    with efficiency_reviews.ledger_lock(source.path, check=verify_revision):
                        _ = candidates.record_outcome(identity,'declined','',source.path)
                except candidates.OutcomeRefused as error:
                    raise question_record.AnswerRefused(str(error)) from error
                with review_items.after_store_write(item.key):
                    _ = efficiency_reviews.record(source.path, identity, events, NoMark())
                if waiting:
                    with review_items.after_store_write(item.key):
                        log_superseded(item, events[0])
                with review_items.after_store_write(item.key):
                    clear_wait(item, status)
                return answer
            return save_action_feedback(item, 'decline', 'Decline', words, decline, status, revision=feedback_revision)
        if action == 'approve':
            message += ('\n'+source.line+'\nApply the change, then record it with this command:\n'
                        +PY+f"nightly_review/candidates.py outcome {identity} accepted --applied '<repo> <sha>' "
                        +'--ledger '+shlex.quote(str(source.path)))
        def save_efficiency() -> None:
            _ = efficiency_reviews.record(source.path, identity, events, mark, check=verify_revision,
                                          waiting_why=words if action == 'question' else '')
            if waiting:
                with review_items.after_store_write(item.key):
                    resume_efficiency(item)
                with review_items.after_store_write(item.key):
                    log_superseded(item, events[0])
        delivery = send(item,efficiency_reviews.path(source.path),identity,message,save_efficiency,status,recipient=recipient,
                        question_text=words if action == 'question' else '')
    else:
        assert isinstance(source, review_items.ProposalSource)
        issue = source.record.path
        origin = proposal_issue.review_submission(source.record) if action == 'question' else new_item_dialog.NoReviewSubmission()
        scoped = (ScopedWait(review_submissions.submission_key(new_item_dialog.SubmissionKind.PROPOSAL,
                             item.source_unit, source.record.value('proposal_id'), origin.request_id))
                  if isinstance(origin, new_item_dialog.ReviewSubmission) else NO_SCOPED_WAIT)
        if approve_proposal_for_unit:
            message += '\nThe user approved the proposal and assigned it to you. The approval is recorded.'
        elif action == 'approve':
            message += ('\nApprove accepts the proposed ranking; the words above can change a value. Record it:\n'
                        +PY+'production/proposal_issue.py approve '+shlex.quote(str(issue))+' --by user --unit <staff id>')
        elif action == 'decline':
            message += '\nThe page recorded the decline. Close the issue with /close_issue.'

        def save() -> None:
            day = datetime.now(user_zone()).date()
            if approve_proposal_for_unit:
                proposal_issue.approve_from_review(issue, recipient, day, events, check=verify_revision)
            elif action == 'decline':
                _ = proposal_issue.edit(issue, {'style_answer':'declined', 'style_answer_words':words},
                                        day, check=verify_revision)
                with review_items.after_store_write(item.key):
                    _ = proposal_issue.record_review(issue, events, NoMark(), day)
            else:
                _ = proposal_issue.record_review(issue, events, mark, day, check=verify_revision,
                                                 waiting_why=words if action == 'question' else '',
                                                 next_wait=scoped.next_wait)
            if waiting:
                with review_items.after_store_write(item.key):
                    log_superseded(item, events[0])
        delivery = send(item,issue,issue.stem,message,save,status,recipient=recipient,
                        question_text=words if action == 'question' else '', scoped=scoped)
    return delivery,answer
