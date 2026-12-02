"""File the automatic Review save Bug through the List 495 path."""

from __future__ import annotations

import hashlib
import logging
from enum import Enum
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode

from scripts.for_you.action import REVIEW_PATH
from scripts.lib import atomic_file
from scripts.production import investigation, record_store, staff, the_list
from scripts.review_links import list_draft, new_item_dialog, review_submissions
from scripts.review_links.review_items import investigation_record_key


class ReviewSaveBugListState(Enum):
    AWAITING_PUBLICATION = "awaiting publication"
    CLOSED = "closed"


def _save_bug_list_item(keeper: staff.StaffId, reservation: Path) -> the_list.ListItem | ReviewSaveBugListState:
    destination = the_list.review_reservation(reservation)
    if destination is the_list.NextNumber.AVAILABLE:
        return ReviewSaveBugListState.AWAITING_PUBLICATION
    keeper, number = destination.keeper, destination.number
    path = the_list.folder(keeper) / f"L{number}.md"
    try:
        _ = path.stat()
    except FileNotFoundError:
        return ReviewSaveBugListState.AWAITING_PUBLICATION
    item = the_list.load(keeper, f"L{number}")
    if item.state is the_list.ItemState.CLOSED:
        return ReviewSaveBugListState.CLOSED
    return item


def _publish_save_bug(keeper: staff.StaffId, bug: investigation.Investigation,
                      reservation: Path) -> the_list.ListItem | ReviewSaveBugListState:
    key = investigation_record_key(bug)
    evidence = REVIEW_PATH + "?show=all#" + urlencode({"show": "open", "jump": key})
    _ = the_list.add_review_item(keeper, bug.title, owner=keeper, producer=keeper, unit="", words=bug.question,
                                 evidence=evidence, review_key=key, source="nate via Review", reservation=reservation,
                                 item_type=the_list.ItemType.BUG)
    return _save_bug_list_item(keeper, reservation)


def _bug_store_paths(keeper: staff.StaffId) -> tuple[Path, ...]:
    try:
        return tuple(investigation.review_record_paths(keeper, strict=True))
    except (OSError, ValueError) as error:
        _log_bug_store_error(str(keeper), str(error))
        return ()


@lru_cache(maxsize=1024)
def _log_bug_store_error(source: str, error: str) -> None:
    logging.getLogger(__name__).warning("Review save Bug store %s: %s", source, error)


def file_review_save_bug(failure: review_submissions.ReviewSaveFailure, keeper: staff.StaffId,
                         members: staff.StaffSnapshot) -> the_list.ListItem | ReviewSaveBugListState:
    """Use an open Bug with an open List item or file a new Bug."""
    request_id = f"r1-{failure.attempt}-bug-{keeper}"
    attempt_log = f"Save {failure.attempt}: "
    title = failure.title
    cause = failure.cause
    matching: list[tuple[investigation.Investigation, Path]] = []
    with investigation.recipient_locks(keeper):
        for path in _bug_store_paths(keeper):
            try:
                header = record_store.read_header(path, keys=frozenset(('kind', 'title')), strict=True)
                if header.get('kind') != ['bug'] or header.get('title') != [title]:
                    continue
                bug = investigation.read_review_record(path)
            except (OSError, ValueError) as error:
                # A duplicate Bug is better than no Bug.
                _log_bug_store_error(str(path), str(error))
                continue
            origin = bug.submission
            if not isinstance(origin, new_item_dialog.ReviewSubmission) or not bug.question.startswith(f"{title}\n\nPage: "):
                continue
            reservation = review_submissions.list_filing_reservation(origin)
            if origin.request_id == request_id or any(event.words.startswith(attempt_log) for event in bug.log):
                item = _save_bug_list_item(keeper, reservation)
                if item is ReviewSaveBugListState.CLOSED:
                    return item
                return _publish_save_bug(keeper, bug, reservation)
            if bug.state is investigation.InvestigationState.OPEN and bug.question.startswith(cause):
                matching.append((bug, reservation))
        if matching:
            with list_draft.list_records(keeper).locked():
                for bug, reservation in matching:
                    item = _save_bug_list_item(keeper, reservation)
                    if isinstance(item, the_list.ListItem):
                        atomic_file.sync_folder(the_list.folder(keeper))
                        investigation.record_review_log(keeper, bug.id, failure.repeat_line())
                        return item
        # Keep the full draft even when it exceeds the New item length limit.
        request = review_submissions._AutomaticSaveBugRequest(  # pyright: ignore[reportPrivateUsage]
            request_id, new_item_dialog.SubmissionKind.BUG, keeper, failure.record_words(), new_item_dialog.NoEvidence(),
            page="review", page_recipient=new_item_dialog.PageRecipient.SELECTED,
        )
        saved = review_submissions.submit(request, members=members)
        assert isinstance(saved.record, investigation.Investigation)
        return _publish_save_bug(keeper, saved.record, review_submissions.list_filing_reservation(saved))


def file_source_failure(label: str, reason: str) -> None:
    """File one Review source Bug for each store, source and reason."""
    _file_source_failure(record_store.state_root(), label, reason)


@lru_cache(maxsize=4096)
def _file_source_failure(store: Path, label: str, reason: str) -> None:
    members = staff.snapshot()
    keeper = the_list.producer_id(members, 'morty')
    attempt = hashlib.sha256(repr((store, label, reason)).encode()).hexdigest()[:32]
    failure = review_submissions.ReviewSaveFailure('/console/review.html', label, reason, '', attempt,
                                                   title=review_submissions.REVIEW_SOURCE_BUG_TITLE)
    with staff.supplied_snapshot(members):
        _ = file_review_save_bug(failure, keeper, members)
