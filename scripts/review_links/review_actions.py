"""Apply Review actions through the existing stores and message sender."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import shlex
import sys
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, tzinfo
from enum import Enum
from pathlib import Path
from urllib.parse import urlencode

from scripts.for_you.action import REVIEW_PATH
from scripts.lib import atomic_file
from scripts.lib.user_zone import user_zone
from scripts.nightly_review import candidates
from scripts.production import change_review, change_routing, investigation, proposal_issue, record_store, staff, the_list, update_registration
from scripts.production.production_doc import Production
from scripts.review_links import change_page, decision_store, efficiency_reviews, list_draft, new_item_dialog, review_items, review_later, review_submissions
from scripts.review_links import question_path, question_record, reply_tokens, review_events
from scripts.review_links.review_events import KeepMark, MarkChange, NoMark, ReviewMark

PY = '~/.claude/scripts/lib/py ~/.claude/scripts/'


class SaveBugPublication(Enum):
    AWAITING_PUBLICATION = "awaiting publication"


@dataclass(frozen=True)
class ClosedSaveBug:
    destination: investigation.ListDestination


@dataclass(frozen=True)
class RemovedSaveBug:
    destination: investigation.ListDestination


type SaveBugResult = the_list.ListItem | SaveBugPublication | ClosedSaveBug | RemovedSaveBug


def _save_bug_list_item(keeper: staff.StaffId, bug: investigation.Investigation, reservation: Path) -> SaveBugResult:
    published = bug.list_destination
    publication = reservation.with_name('list-number-published')
    if isinstance(published, investigation.ListDestination):
        destination = published
    else:
        number = the_list.reserved_review_number(reservation)
        if number is the_list.NextNumber.AVAILABLE:
            return SaveBugPublication.AWAITING_PUBLICATION
        destination = investigation.ListDestination(keeper, number)
        if the_list.reserved_review_number(publication) == number:
            published = destination
    identity = f"L{destination.number}"
    path = the_list.folder(destination.keeper) / f"{identity}.md"
    try:
        _ = path.stat()
    except FileNotFoundError:
        if isinstance(published, investigation.ListDestination):
            return RemovedSaveBug(destination)
        return SaveBugPublication.AWAITING_PUBLICATION
    item = the_list.load(destination.keeper, identity)
    if not isinstance(published, investigation.ListDestination):
        atomic_file.sync_folder(the_list.folder(keeper))
        atomic_file.write_text_atomic(publication, f'{destination.number}\n', new_file_mode=0o600)
    if item.state is the_list.ItemState.CLOSED:
        return ClosedSaveBug(destination)
    return item


def _publish_save_bug(keeper: staff.StaffId, bug: investigation.Investigation,
                      reservation: Path) -> SaveBugResult:
    key = review_items.investigation_record_key(bug)
    evidence = REVIEW_PATH + "?show=all#" + urlencode({"show": "open", "jump": key})
    _ = the_list.add_review_item(keeper, bug.title, owner=keeper, producer=keeper, unit="", words=bug.question,
                                 evidence=evidence, review_key=key, source="nate via Review", reservation=reservation)
    return _save_bug_list_item(keeper, bug, reservation)


def file_review_save_bug(failure: review_submissions.PageSaveFailure | review_submissions.ReviewSaveFailure,
                         keeper: staff.StaffId,
                         members: staff.StaffSnapshot) -> SaveBugResult:
    """Use the open Bug for this cause or file a new Bug."""
    request_id = f"r1-{failure.attempt}-bug-{keeper}"
    attempt_log = f"Save {failure.attempt}: "
    title = review_submissions.REVIEW_SAVE_BUG_TITLE
    cause = failure.cause
    matching: list[tuple[investigation.Investigation, Path]] = []
    with investigation.recipient_locks(keeper):
        for path in investigation.review_record_paths(keeper, strict=True):
            header = record_store.read_header(path, keys=frozenset(('kind', 'title')), strict=True)
            if header.get('kind') != ['bug'] or header.get('title') != [title]:
                continue
            bug = investigation.read_review_record(path)
            origin = bug.submission
            if not isinstance(origin, new_item_dialog.ReviewSubmission) or not bug.question.startswith(f"{title}\n\nPage: "):
                continue
            reservation = review_submissions.list_filing_reservation(origin)
            if origin.request_id == request_id or any(event.words.startswith(attempt_log) for event in bug.log):
                item = _save_bug_list_item(keeper, bug, reservation)
                if isinstance(item, (ClosedSaveBug, RemovedSaveBug)):
                    return item
                return _publish_save_bug(keeper, bug, reservation)
            if bug.state is investigation.InvestigationState.OPEN and bug.question.startswith(cause):
                matching.append((bug, reservation))
        if matching:
            unpublished: list[tuple[investigation.Investigation, Path]] = []
            with list_draft.list_records(keeper).locked():
                for bug, reservation in matching:
                    item = _save_bug_list_item(keeper, bug, reservation)
                    if isinstance(item, the_list.ListItem):
                        atomic_file.sync_folder(the_list.folder(keeper))
                        investigation.record_review_log(keeper, bug.id, failure.repeat_line())
                        return item
                    if item is SaveBugPublication.AWAITING_PUBLICATION:
                        unpublished.append((bug, reservation))
            if unpublished:
                bug, reservation = unpublished[0]
                investigation.record_review_log(keeper, bug.id, failure.repeat_line())
                return _publish_save_bug(keeper, bug, reservation)
        # Keep the full draft even when it exceeds the New item length limit.
        request = review_submissions._AutomaticSaveBugRequest(  # pyright: ignore[reportPrivateUsage]
            request_id, new_item_dialog.SubmissionKind.BUG, keeper, failure.record_words(), new_item_dialog.NoEvidence(),
            page="review", page_recipient=new_item_dialog.PageRecipient.SELECTED,
        )
        saved = review_submissions.submit(request, members=members)
        assert isinstance(saved.record, investigation.Investigation)
        return _publish_save_bug(keeper, saved.record, review_submissions.list_filing_reservation(saved))


@dataclass(frozen=True)
class ScopedWait:
    key: str
    proof: reply_tokens.ReplyTokenProof = field(default_factory=reply_tokens.mint)

    def command(self) -> change_page.ScopedReplyCommand:
        return {"key": self.key, "exchange": reply_tokens.exchange_id(self.proof.sha256)}


@dataclass(frozen=True)
class NoScopedWait:
    pass


NO_SCOPED_WAIT = NoScopedWait()


def record_action(item: review_items.ReviewItem, words: str, *, root: Path | None = None,
                  check: Callable[[], object] | None = None) -> None:
    source = item.source
    if isinstance(source, (review_items.QuestionSource, review_items.UnownedQuestionSource)):
        update_registration.record_review_log(source.record, words, check=check)
    elif isinstance(source, review_items.InvestigationSource):
        investigation.record_review_log(source.record.owner, source.record.id, words, check=check)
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


@dataclass(frozen=True)
class MovedReportNumberChanged(Exception):
    number: the_list.ReservedReportNumber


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
    if isinstance(source, (review_items.QuestionSource, review_items.UnownedQuestionSource)):
        return source.record.item['text']
    if isinstance(source, review_items.ProposalSource):
        original = proposal_issue.read_issue(source.record.path)
        body = original.partition('\n---\n')[2].strip() if original.startswith('---\n') else original.strip()
        return body or item.title
    if isinstance(source, review_items.EfficiencySource):
        for event in reversed(item.log):
            if event.who == 'nate' and event.words.startswith('question: '):
                return event.words.removeprefix('question: ')
    return item.title


def move_wait_to_list(root: Path, item: review_items.ReviewItem, members: staff.StaffSnapshot
                      ) -> investigation.ListDestination | investigation.NoListDestination:
    """File the current native wait while its source is locked."""
    original = item.source
    if isinstance(original, review_items.InvestigationSource):
        try:
            moved = investigation.file_on_list(original.path, lambda record: the_list.file_investigation_report(
                record, the_list.ReportKind.BUG if record.kind is investigation.InvestigationKind.BUG
                else the_list.ReportKind.INVESTIGATION, members, route=review_submissions.NoListFiling(),
                reservation=the_list.NextNumber.AVAILABLE, source='moved from Review'),
                mode=investigation.ListFilingMode.MOVE_WAIT)
        except FileNotFoundError:
            return investigation.NoListDestination.ABSENT
        return moved.list_destination

    route = the_list.report_route(item.owner, members)
    reservation = the_list.reserve_moved_report(route.keeper, item.key)

    def file_current_wait() -> None:
        try:
            current = review_items.read_current(root, item, members)
        except review_items.ReviewRecordMissing:
            raise ReviewWaitEnded() from None
        if not review_items.can_move_wait(current):
            raise ReviewWaitEnded()
        kind = the_list.ReportKind.VALIDATION if current.state == review_items.ReviewState.VALIDATING else {
            review_items.ReviewType.CHANGE: the_list.ReportKind.CHANGE,
            review_items.ReviewType.QUESTION: the_list.ReportKind.QUESTION,
            review_items.ReviewType.RESPONSE: the_list.ReportKind.QUESTION,
            review_items.ReviewType.PROPOSAL: the_list.ReportKind.PROPOSAL,
            review_items.ReviewType.EFFICIENCY: the_list.ReportKind.EFFICIENCY,
        }[current.type]
        current_route = the_list.report_route(current.owner, members)
        validation_log = (review_items.validation_log_start(current.source.row)
                          if kind is the_list.ReportKind.VALIDATION
                          and isinstance(current.source, review_items.ChangeSource)
                          else review_items.LegacyValidationLog.MOVE_MARKER)
        number = the_list.file_report(
            route.keeper, the_list.ListReport(kind, current.key, migrate_report_words(current),
                                              validation_log=validation_log),
            ' '.join(current.title.split()), owner=current.owner or the_list.UnassignedOwner.NOT_RECORDED,
            producer=current_route.producer, unit=current_route.unit, source='moved from Review',
            state=the_list.ItemState.WORKING, reservation=reservation)
        if number != reservation.number:
            raise MovedReportNumberChanged(the_list.ReservedReportNumber(number))

    while True:
        try:
            record_action(item, f'moved to List item {reservation.number}', root=root, check=file_current_wait)
        except ReviewWaitEnded:
            return investigation.NoListDestination.ABSENT
        except MovedReportNumberChanged as changed:
            reservation = changed.number
        else:
            return investigation.ListDestination(route.keeper, reservation.number)


def file_change_work(page: change_page.ReviewPage, row: dict[str, str],
                     assignment: change_routing.ChangeAssignment, outcome: str, words: str
                     ) -> investigation.ListDestination:
    """File the List report before the change saves its action."""
    members = staff.snapshot()
    kind = the_list.ReportKind.VALIDATION if outcome == 'validate' else the_list.ReportKind.CHANGE
    routed = assignment.owner
    if kind is the_list.ReportKind.VALIDATION:
        owner, = routed.showrunner_recipients
    elif isinstance(routed, change_routing.StaffRoutedChange):
        owner = routed.unit_id
    else:
        member = next((member for member in members.rows if member.name == routed.tab), None)
        owner = member.id if member is not None else the_list.UnassignedOwner.NOT_RECORDED
    key = page.review_list.stem.removeprefix(change_review.PREFIX)+'/'+row['#']
    title = ' '.join(row['Change'].split())
    validation_log = (review_items.validation_log_start(row, review_items.validation_request_words(words))
                      if kind is the_list.ReportKind.VALIDATION else review_items.LegacyValidationLog.MOVE_MARKER)
    report = the_list.ListReport(kind, key, words if words.strip() else title, validation_log=validation_log)
    try:
        route = the_list.report_route(staff.StaffId(owner), members)
        retry = (the_list.ReportRetry.UPDATE if outcome in ('not works', 'validate')
                 else the_list.ReportRetry.KEEP)
        number = the_list.file_report(route.keeper, report, title, owner=owner, producer=route.producer, unit=route.unit,
                                      source='nate via Review', retry=retry)
    except (the_list.ListError, staff.StaffRefused) as error:
        raise OSError(f'Cannot file {key} on the List: {error}') from error
    return investigation.ListDestination(route.keeper, number)


def record_superseded(item: review_items.ReviewItem, action: str, *,
                      scope: update_registration.QuestionScope | None = None) -> None:
    """Keep the displaced wait in the record and the owner's production log."""
    words = superseded_words(action)
    record_action(item, words)
    log_superseded(item, words, scope=scope)


def superseded_words(action: str) -> str:
    return f'User chose {action} before the answer; superseded the previous wait.'


def log_superseded(item: review_items.ReviewItem, words: str, *,
                   scope: update_registration.QuestionScope | None = None) -> None:
    if scope is None:
        scope = update_registration.question_scope(item.owner, staff.snapshot())
    if isinstance(scope, Production):
        update_registration.append_log(scope, f'Review {item.id}: '+words, None, False)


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
    from scripts.review_links import change_browser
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


def sent_question_action(item: review_items.ReviewItem, record: update_registration.QuestionRecord,
                         scope: update_registration.QuestionScope, action: change_page.QuestionOutcome, words: str,
                         status: change_page.DeliveryStatus, *,
                         verify_revision: Callable[[], object] | None = None) -> tuple[change_page.MessageDelivery, str]:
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
            if item.state == review_items.ReviewState.WAITING:
                record_superseded(item, action, scope=scope)
            update_registration.review_sent_question(record, scope, action, words,
                                                    scoped.proof if isinstance(scoped, ScopedWait) else reply_tokens.MINT_REPLY_PROOF)

    delivery = save_delivery(page, record.owner, lambda _key: save(), status, change_page.NoQuestion())
    return delivery, {'answer': words, 'question': 'question sent', 'feedback': 'feedback sent'}[action]


def resume_efficiency(item: review_items.ReviewItem) -> None:
    """Remove the deferred state when a new action replaces it."""
    source = item.source
    assert isinstance(source, review_items.EfficiencySource)
    identity = decision_store.efficiency_identity(item)
    with efficiency_reviews.ledger_lock(source.path):
        lines = source.path.read_text().splitlines()
        index = int(identity[1:])-1
        if index >= len(lines) or lines[index] != source.line:
            raise review_items.ReviewRecordChanged('The efficiency ledger entry changed.')
        head, separator, result = lines[index].partition(' — ')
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
                      verify_revision: Callable[[], object] | None, root: Path | None) -> str:
    event = 'Later until '+question_path.write_later(until)+(': '+words if words else '')

    def record_later(publish_deadline: Callable[[], None]) -> None:
        def check_and_publish() -> None:
            if verify_revision is not None:
                _ = verify_revision()
            check_deadline(datetime.now(UTC))
            publish_deadline()

        record_action(item, event, root=root, check=check_and_publish)

    # Use the same lock order as the Changes form.
    with (change_review.review_delivery_lock(root) if root is not None and isinstance(item.source, review_items.ChangeSource)
          else nullcontext()):
        review_later.save(item.key, until, record_log=record_later)
    return 'later until '+until.strftime('%Y-%m-%d %H:%M %Z')


def later(item: review_items.ReviewItem, value: str, words: str, *,
          verify_revision: Callable[[], object] | None = None, root: Path | None = None) -> str:
    if isinstance(item.source, review_items.ChangeSource) and isinstance(
            item.source.assignment.production, change_routing.UnavailableProduction):
        raise question_record.AnswerRefused("the production document is not available")
    zone = user_zone()
    return save_timed_park(value, zone, lambda until, check: _save_review_park(
        item, until.astimezone(zone), words, check_deadline=check, verify_revision=verify_revision, root=root))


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
    source = status.root / ".review-action-feedback"
    return change_page.ReviewPage(source, status.root, (row,), '')


def retry_action_feedback(status: change_page.DeliveryStatus, key: str, action: str, words: str,
                          revision: str, until: str) -> ActionFeedbackResult | NoActionFeedbackReceipt:
    if action not in ('later', 'read', 'decline') or not words.strip():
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
        owner = staff.StaffId(stored.saved['owner'])
        return change_page.MessageDelivery(stored, row, intent.recipients, stored.saved['message'],
                                           intent.attempt, (owner,)), answer


def save_action_feedback(item: review_items.ReviewItem, action: str, label: str, words: str,
                         save: Callable[[ReviewActionWordsDelivery | NoReviewActionWordsDelivery], str],
                         status: change_page.DeliveryStatus, *,
                         revision: str, until: str = '') -> ActionFeedbackResult:
    """Save the action and send its words without replacing an open question."""
    words = new_item_dialog.optional_feedback(words)
    if not words or not item.owner:
        return change_page.NoMessageDelivery(), save(NoReviewActionWordsDelivery())
    page = action_feedback_page(status, item.key, action, words, revision, until)
    message = new_item_dialog.append_feedback(f'Review {item.id}: {label}\n{item.title}', words)
    feedback: change_page.ReviewActionFeedback = {'answer': '', 'delivered': False}
    source = item.source
    if action == 'read' and isinstance(source, review_items.InvestigationSource):
        feedback['answer'] = 'marked read'
        feedback['mark_read'] = {'path': str(source.path)}
    record: change_page.StoredReviewMessage = {
        'saved': False, 'source': str(page.review_list), 'owner': item.owner, 'message': message,
        'row': page.rows[0], 'action_feedback': feedback,
    }
    def save_answer(key: str) -> None:
        feedback['answer'] = save(ReviewActionWordsDelivery(key))

    with status.locked():
        previous = retry_action_feedback(status, item.key, action, words, revision, until)
        if not isinstance(previous, NoActionFeedbackReceipt):
            return previous
        delivery = save_delivery(change_page.ReviewMessagePage(page.review_list, page.production, page.rows,
                                                               page.token, record),
                                 item.owner, save_answer, status, change_page.NoQuestion())
    return delivery, feedback['answer']


def later_action(item: review_items.ReviewItem, value: str, words: str, status: change_page.DeliveryStatus, *,
                 verify_revision: Callable[[], object] | None = None, root: Path | None = None,
                 feedback_revision: str = '') -> ActionFeedbackResult:
    return save_action_feedback(item, 'later', 'Later', words,
        lambda _delivery: later(item, value, words, verify_revision=verify_revision, root=root), status,
        revision=feedback_revision, until=value)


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
            deliveries = _claim_submission_delivery(saved.address, status, cleanup, words=words,
                                                    evidence_page=evidence_page)
        if claims is None:
            _ = cleanup.pop_all()
        return deliveries


def ensure_submission_list_item(address: review_submissions.SubmissionAddress) -> None:
    """Finish the List row under the current recipient locks."""
    with review_submissions.submission_for_delivery(address) as filing:
        if isinstance(filing, review_submissions.LocatedSubmission):
            _ensure_list_filing(filing.saved())


def submission_report_row(saved: review_submissions.SavedSubmission) -> the_list.ListItem | the_list.NoListReport:
    """Read the published List row for a filed report."""
    if not isinstance(saved.record, investigation.Investigation) or not saved.record.belongs_on_list:
        return the_list.NoListReport.ABSENT
    with review_submissions.submission_for_delivery(saved.address) as located:
        if isinstance(located, review_submissions.LocatedSubmission):
            record = located.record
            if isinstance(record, investigation.Investigation) and isinstance(
                    record.list_destination, investigation.ListDestination):
                destination = record.list_destination
                return the_list.load(destination.keeper, f"L{destination.number}")
    raise OSError(f"Cannot read the List filing for {saved.id}.")


def submission_list_receipt(saved: review_submissions.SavedSubmission,
                            members: staff.StaffSnapshot) -> dict[str, object]:
    """Read the saved List number, owner and producer for a New item receipt."""
    record = saved.record
    report = (record if isinstance(record, investigation.Investigation) and record.belongs_on_list
              else the_list.NoListReport.ABSENT)
    number: int | the_list.NextNumber = the_list.NextNumber.AVAILABLE
    try:
        if isinstance(report, investigation.Investigation) and isinstance(
                report.list_destination, investigation.ListDestination):
            number = report.list_destination.number
        else:
            number = the_list.reserved_review_number(review_submissions.list_filing_reservation(saved))
        if isinstance(report, investigation.Investigation):
            row = submission_report_row(saved)
            assert isinstance(row, the_list.ListItem)
        else:
            if not isinstance(number, int):
                return {}
            route = review_submissions.list_filing_route(saved)
            if isinstance(route, (review_submissions.NoListFiling, review_submissions.ListFilingUnavailable)):
                raise OSError(f"Cannot read the List route for {saved.id}.")
            row = the_list.load(route["keeper"], f"L{number}")
        number = row.number
        owner = row.owner.value if isinstance(row.owner, the_list.UnassignedOwner) else review_items.name(row.owner, members)
        return {"list_number": number, "list_owner": owner, "list_producer": review_items.name(row.producer, members)}
    except (OSError, ValueError) as error:
        print(f"review-links New item receipt: {error}", file=sys.stderr)
        return {"list_number": number} if isinstance(number, int) else {}


def _ensure_list_filing(saved: review_submissions.SavedSubmission) -> None:
    """Finish a staged List row before claiming its notice."""
    record = saved.record
    route = review_submissions.list_filing_route(saved)
    if isinstance(record, investigation.Investigation) and record.belongs_on_list:
        if not isinstance(record.list_destination, investigation.ListDestination):
            kind = the_list.investigation_report_kind(record)
            if isinstance(kind, the_list.ReportKind):
                members = staff.snapshot()
                if isinstance(route, review_submissions.ListFilingUnavailable):
                    route = review_submissions.retry_list_filing_route(saved, route, members)
                try:
                    _ = investigation.file_on_list(saved.path, lambda current: the_list.file_investigation_report(
                        current, kind, members, route=route, reservation=review_submissions.list_filing_reservation(saved),
                        source="nate via New item"),
                        mode=(investigation.ListFilingMode.MOVE_BUG
                              if record.purpose is investigation.InvestigationPurpose.MOVING_LEGACY_BUG
                              else investigation.ListFilingMode.NEW_REPORT))
                except the_list.ListError as error:
                    raise OSError(f"Cannot file {saved.id} on the List: {error}") from error
        return
    if isinstance(route, review_submissions.NoListFiling):
        return
    if isinstance(route, review_submissions.ListFilingUnavailable):
        review_submissions.skip_list_filing(saved, route.reason)
        return
    key = review_items.submission_review_key(saved)
    evidence = REVIEW_PATH + "?show=all#" + urlencode({"show": "open", "jump": key})
    words = saved.words
    unit = the_list.ReviewListUnit(route["unit_id"]) if "unit_id" in route else route["unit"]
    try:
        _ = the_list.add_review_item(route["keeper"], review_submissions.submission_title(words), owner=route["owner"],
                                     producer=route["producer"], unit=unit, words=words, evidence=evidence,
                                     review_key=key, source=route["source"],
                                     reservation=review_submissions.list_filing_reservation(saved))
    except the_list.UnavailableListProducer as error:
        review_submissions.skip_list_filing(saved, str(error))


def _claim_submission_delivery(address: review_submissions.SubmissionAddress, status: change_page.DeliveryStatus,
                               claims: ExitStack, *, words: str = "", evidence_page: str = "") -> SubmissionDeliveries:
    # Finish the List row under the recipient locks before taking the delivery lock.
    ensure_submission_list_item(address)

    with status.locked(), review_submissions.submission_for_delivery(address) as located:
        if isinstance(located, review_submissions.NoNativeSubmission):
            return SubmissionDeliveries()
        saved = located.saved()
        copy = save_submission_assignee_copy(saved, status)
        if not saved.awaiting_reply:
            review_submissions.clear_initial_delivery(address)
            return SubmissionDeliveries(assignee=copy)
        row, path = saved.request_id, saved.original_path
        if path == saved.path and saved.owner != saved.recipient_id:
            path = status.previous_submission_source(row, path)
        placeholder = change_page.ReviewPage(path, path.parent, (row,), '')
        stored = status.metadata_page(placeholder)
        slots = status.slots(placeholder, row)
        intent = slots.verdict
        if isinstance(stored, change_page.ReviewMessagePage) and stored.saved.get('submission_request') == row:
            if stored.saved.get('submission_delivered'):
                review_submissions.clear_initial_delivery(address)
                return SubmissionDeliveries(assignee=copy)
        if isinstance(intent, change_page.DeliveryIntent) and status.owns_live_claim(placeholder, row, intent.attempt):
            raise SubmissionDeliveryPending("This item is still sending.")
        saved = review_submissions.renew_legacy_reply(located)
        if not saved.awaiting_reply:
            review_submissions.clear_initial_delivery(address)
            return SubmissionDeliveries(assignee=copy)

        proof = saved.details.reply_proof
        if isinstance(proof, reply_tokens.MissingReplyProof):
            raise reply_tokens.UnavailableReplyToken("The item has no proof for delivery.")
        command: change_page.ScopedReplyCommand = {'key': saved.key, 'exchange': reply_tokens.exchange_id(proof.sha256)}
        saved_command = stored.saved.get('scoped_reply') if isinstance(stored, change_page.ReviewMessagePage) else None
        if (isinstance(stored, change_page.ReviewMessagePage) and stored.saved.get('submission_request') == row
                and saved_command is not None and saved_command['key'] == saved.key
                and new_item_dialog.matches_reply_reference(saved.details, change_page.scoped_reply_exchange(saved_command))):
            page = stored
        else:
            evidence = ""
            if evidence_page:
                key = review_items.submission_review_key(saved)
                evidence = "\n\nEvidence in Review\n" + evidence_page + '#' + urlencode({'item': key})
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
            elif (recipient := staff.by_id(saved.owner)) is not None and recipient.kind == "producer":
                assignment_line = "\nYou assign it."
            message = (f'New {label} {saved.id}{source}.{assignment_line}\n\n{words or saved.words}{evidence}\n\n'
                       + change_page.reply_command(saved.key))
            record: change_page.StoredReviewMessage = {
                'source': str(path), 'row': row, 'saved': True, 'owner': saved.owner,
                'message': message, 'submission_request': row, 'scoped_reply': command,
            }
            page = change_page.ReviewMessagePage(path, path.parent, (row,), '', record)
            # A new proof changes the message. Give it a new delivery key.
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
    message = f'New {saved.kind.value} {saved.id}. You are the assignee.'
    atomic_file.sync_folder(saved.path.parent)
    return save_assignee_copy(saved.original_path, saved.details.request_id, assignment.id, message, saved.words, status)


def save_assignee_copy(source: Path, request: str, assignee: staff.StaffId, message: str, words: str,
                       status: change_page.DeliveryStatus
                       ) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    """Save the copy under the delivery lock before the first-message claim."""
    row = request + ':assignee'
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
            'message': new_item_dialog.append_feedback(message, words), 'submission_request': row,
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


def recover_interrupted_list_reports() -> None:
    """Complete native reports even when a delivery claim has no first-message marker."""
    pending = ([investigation.InvestigationPurpose.BUG_REPORT], [investigation.InvestigationPurpose.ENHANCEMENT],
               [investigation.InvestigationPurpose.LIST_INVESTIGATION])
    try:
        owners = record_store.store_owners(record_store.RecordKind.INVESTIGATION, strict=True)
    except OSError as error:
        print(f"List report recovery: {error}", file=sys.stderr)
        return
    for owner in owners:
        try:
            paths = tuple(investigation.review_record_paths(owner, strict=True))
        except (OSError, ValueError) as error:
            print(f"List report recovery for {owner}: {error}", file=sys.stderr)
            continue
        for path in paths:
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


def recover_submission_deliveries(status: change_page.DeliveryStatus, review_path: str) -> None:
    """Claim the first messages that were interrupted before the claim saved."""
    for pending in review_submissions.pending_initial_deliveries(status.root):
        try:
            page = pending.evidence_origin + review_path if pending.evidence_origin else ""
            with ExitStack() as claims:
                deliveries = _claim_submission_delivery(pending.address, status, claims, evidence_page=page)
                try:
                    change_page.deliver(deliveries.primary, status)
                finally:
                    copy = claim_saved_assignee_copy(deliveries.assignee, status, claims=claims)
                    change_page.deliver(copy, status)
        except (OSError, ValueError, RuntimeError, staff.StaffRefused) as error:
            print(f"Review first message {pending.address.request_id}: {error}", file=sys.stderr)


def save_delivery(page: change_page.ReviewMessagePage | change_page.UserQuestionPage, owner: staff.StaffId,
                  save: Callable[[str], object], status: change_page.DeliveryStatus,
                  question: change_page.NoQuestion | change_page.OpenQuestion) -> change_page.MessageDelivery:
    row = page.rows[0]
    with status.locked():
        previous_page = status.metadata_page(change_page.ReviewPage(page.review_list, page.production, page.rows, page.token))
        previous_slots = status.slots(page, row)
        attempt = secrets.token_hex()
        intent = change_page.DeliveryIntent(attempt,'verdict',recipients=(owner,))
        slots = change_page.DeliverySlots(change_page.NoDelivery(),intent,question)
        status.write_slots(page,row,slots)
        status.request_attempts[attempt] = change_page.AttemptOwnership(status.path(page,row),'claimed')
        try:
            _ = save(change_page.review_delivery_key(page.review_list, row, attempt))
        except BaseException:
            status.write_slots(previous_page, row, previous_slots)
            raise
        page = replace(page,saved={**page.saved,'saved':True})
        status.mark_review_saved(page, row, slots, intent)
    return change_page.MessageDelivery(page,row,(owner,),page.saved['message'],attempt,(owner,))


def message_text(item: review_items.ReviewItem, action: str, words: str) -> str:
    heading = {'question':'Ask question','feedback':'feedback sent','approve':'Approve','decline':'Decline'}[action]
    message = f'Review {item.id}: {heading}\n{item.title}'+('\n'+words if words else '')
    if action == 'question':
        message += '\nAnswer with this command:\n'+change_page.reply_command(item.key)
    return message


def save_investigation_read_with_words(source: review_items.InvestigationSource, words: str,
                                       delivery: ReviewActionWordsDelivery, *, waiting: bool,
                                       check: Callable[[], object] | None) -> None:
    """Save Mark read and its delivery key in one native write."""
    before = source.record
    store = investigation.Investigations(before.owner, "investigations", "I", "investigation",
                                          investigation.InvestigationError)
    with store.locked(check=check):
        path = investigation.review_record_path(before.owner, before.id)
        current = investigation.read_review_record(path)
        if current.belongs_on_list:
            raise investigation.InvestigationError("Open the report on the List.")
        expected = investigation.InvestigationState.OPEN if waiting else investigation.InvestigationState.ANSWER_READY
        if current.state != expected or current.submission != before.submission or current.filed != before.filed:
            raise investigation.InvestigationError("The selected investigation changed.")
        moment = datetime.now(user_zone() if waiting else UTC)
        stamp = moment.isoformat()
        event = review_events.ReviewLog(moment, "nate", "Marked read: " + words, feedback_request_id=delivery.key)
        updated = replace(current, state=investigation.InvestigationState.READ,
                          answered=current.answered or stamp, read=stamp, log=(*current.log, event))
        # Use the native writer for the record and its submission fields.
        _ = investigation._save(store, updated, path)  # pyright: ignore[reportPrivateUsage]


def investigation_action(item: review_items.ReviewItem, action: str, words: str,
                         status: change_page.DeliveryStatus, *,
                         verify_revision: Callable[[], object] | None = None, feedback_revision: str = ''
                         ) -> tuple[change_page.MessageDelivery | change_page.NoMessageDelivery, str]:
    source = item.source
    assert isinstance(source,review_items.InvestigationSource)
    record = source.record
    waiting = item.state == review_items.ReviewState.WAITING
    scoped = (ScopedWait(review_submissions.submission_key(new_item_dialog.SubmissionKind(record.kind.value),
                                                          record.owner, record.id, record.submission.request_id))
              if action == 'question' and isinstance(record.submission, new_item_dialog.ReviewSubmission) else NO_SCOPED_WAIT)
    if action != 'read' and not words.strip():
        raise investigation.InvestigationError('enter your words')
    def save(delivery: ReviewActionWordsDelivery | NoReviewActionWordsDelivery) -> None:
        if isinstance(delivery, ReviewActionWordsDelivery):
            save_investigation_read_with_words(source, words, delivery, waiting=waiting, check=verify_revision)
        elif isinstance(scoped, ScopedWait):
            _ = investigation.review_action(record.owner, record.id, action, words, new_reply_proof=scoped.proof, check=verify_revision)
        elif waiting:
            investigation.change_waiting(record, action, words, check=verify_revision)
        elif action == 'read':
            _ = investigation.mark_read(record.owner, record.id, words, check=verify_revision)
        else:
            _ = investigation.review_action(record.owner, record.id, action, words, check=verify_revision)
        if waiting:
            with review_items.after_store_write(item.key):
                record_superseded(item, action)
    if action == 'read':
        def mark_read(delivery: ReviewActionWordsDelivery | NoReviewActionWordsDelivery) -> str:
            save(delivery)
            with review_items.after_store_write(item.key):
                clear_wait(item, status)
            return 'marked read'
        return save_action_feedback(item, 'read', 'Mark read', words, mark_read, status, revision=feedback_revision)
    message = f'Review {item.id}: '+('Ask question' if action == 'question' else 'feedback sent')+'\n'+words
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
                    verify_revision: Callable[[], object] | None = None, feedback_revision: str = ''
                    ) -> tuple[change_page.MessageDelivery | change_page.NoMessageDelivery, str]:
    """Apply Approve, Decline, Send feedback or Ask question to a proposal or an efficiency."""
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
            approve_proposal_for_unit = isinstance(source, review_items.ProposalSource) and assigned.kind == 'unit'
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
                             staff.StaffId(source.record.value('proposed_by')), source.record.value('proposal_id'), origin.request_id))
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
                                                 new_reply_proof=scoped.proof if isinstance(scoped, ScopedWait)
                                                 else reply_tokens.MINT_REPLY_PROOF)
            if waiting:
                with review_items.after_store_write(item.key):
                    log_superseded(item, events[0])
        delivery = send(item,issue,issue.stem,message,save,status,recipient=recipient,
                        question_text=words if action == 'question' else '', scoped=scoped)
    return delivery,answer
