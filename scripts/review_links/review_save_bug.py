"""File the automatic Review save Bug through the List 495 path."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import cast
from urllib.parse import urlencode

from scripts.for_you.action import REVIEW_PATH
from scripts.lib import atomic_file, conf, file_lock
from scripts.production import change_review, investigation, producer_map, record_store, staff, the_list
from scripts.review_links import list_draft, new_item_dialog, review_submissions
from scripts.review_links.review_items import FailedSourceRecord, investigation_record_key


class ReviewSaveBugListState(Enum):
    AWAITING_PUBLICATION = "awaiting publication"
    CLOSED = "closed"


def _save_bug_list_item(keeper: staff.StaffId, reservation: Path) -> the_list.ListItem | ReviewSaveBugListState:
    number = the_list.reserved_review_number(reservation)
    if number is the_list.NextNumber.AVAILABLE:
        return ReviewSaveBugListState.AWAITING_PUBLICATION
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
    return _publish_bug(keeper, keeper, keeper, bug, reservation, words=bug.question)


def _publish_bug(keeper: staff.StaffId, owner: staff.StaffId, producer: staff.StaffId, bug: investigation.Investigation,
                 reservation: Path, *, words: str) -> the_list.ListItem | ReviewSaveBugListState:
    key = investigation_record_key(bug)
    evidence = REVIEW_PATH + "?show=all#" + urlencode({"show": "open", "jump": key})
    _ = the_list.add_review_item(keeper, bug.title, owner=owner, producer=producer, unit="", words=words,
                                 evidence=evidence, review_key=key, source="nate via Review", reservation=reservation)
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
    title = review_submissions.REVIEW_SAVE_BUG_TITLE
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


SOURCE_BUG_TITLE = "Review record could not load"
SOURCE_BUG_REPEAT = "The record could not load again: "
STAFF_ID_IN_FILENAME = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_filed_source_bugs: set[FailedSourceRecord] = set()


def _source_owner(record: FailedSourceRecord, members: staff.StaffSnapshot
                  ) -> staff.StaffRow | producer_map.UnknownMember:
    """Find the staff member named by the store path or file name."""
    if record.path.is_relative_to(record.store):
        for part in record.path.relative_to(record.store).parts:
            if (member := members.by_id(staff.StaffId(part))) is not None:
                return member
    for match in STAFF_ID_IN_FILENAME.finditer(record.path.name):
        if (member := members.by_id(staff.StaffId(match[0].lower()))) is not None:
            return member
    if record.path.name.startswith(change_review.PREFIX) and record.path.suffix == ".md":
        return producer_map.find_member(record.path.stem.removeprefix(change_review.PREFIX), members, ("showrunner",))
    return producer_map.UnknownMember("", ())


@dataclass(frozen=True)
class SourceBugFiling:
    """Keep the original route and words through a retry."""

    owner: staff.StaffId
    producer: staff.StaffId
    keeper: staff.StaffId
    words: str

    @classmethod
    def for_record(cls, record: FailedSourceRecord, reason: str, members: staff.StaffSnapshot) -> SourceBugFiling:
        member = _source_owner(record, members)
        words = f"{SOURCE_BUG_TITLE}\n\n{reason}"
        keeper = record_store.list_keeper(conf.read_or_repository("console"), members)
        if keeper is None:
            raise the_list.ListError("The List keeper is unavailable.")
        if isinstance(member, staff.StaffRow):
            if member.kind == "worker":
                member = members.parent_of(member) or member
            team = producer_map.showrunner_of(member, members)
            if team.kind in ("showrunner", "producer"):
                producer = producer_map.producer_for(team.id, members)
                if isinstance(producer, producer_map.MappedProducer):
                    return cls(team.id, producer.producer.id, keeper.id, words)
        morty = the_list.producer_id(members, "morty")
        return cls(morty, morty, keeper.id, words)

    @classmethod
    def read_or_claim(cls, path: Path, record: FailedSourceRecord, reason: str,
                      members: staff.StaffSnapshot) -> SourceBugFiling:
        try:
            fields = cast(object, json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            filing = cls.for_record(record, reason, members)
            atomic_file.write_text_atomic(path, json.dumps((filing.owner, filing.producer, filing.keeper, filing.words)),
                                          new_file_mode=0o600)
            return filing
        match fields:
            case [str(owner), str(producer), str(keeper), str(words)]:
                return cls(staff.StaffId(owner), staff.StaffId(producer), staff.StaffId(keeper), words)
            case _:
                raise ValueError(f"{path}: invalid source Bug filing")


def file_source_failure(record: FailedSourceRecord, reason: str) -> None:
    """File one Bug for each source record, even when its error changes."""
    if record in _filed_source_bugs:
        return
    digest = hashlib.sha256(repr((str(record.store), str(record.path), record.entry)).encode()).hexdigest()
    folder = record.store / "review-source-bugs"
    folder.mkdir(parents=True, exist_ok=True)
    members = staff.snapshot()
    with file_lock.exclusive(folder / f"{digest}.lock"), staff.supplied_snapshot(members):
        if record in _filed_source_bugs:
            return
        filing = SourceBugFiling.read_or_claim(folder / f"{digest}.json", record, reason, members)
        request = review_submissions.SourceFailureBugRequest(
            f"r1-{digest[:32]}-bug-{filing.owner}", new_item_dialog.SubmissionKind.BUG, filing.owner,
            filing.words, new_item_dialog.NoEvidence(), page="review", page_recipient=new_item_dialog.PageRecipient.SELECTED,
        )
        saved = review_submissions.submit(request, members=members)
        bug = saved.record
        assert isinstance(bug, investigation.Investigation)
        reservation = review_submissions.list_filing_reservation(saved)
        item = _save_bug_list_item(filing.keeper, reservation)
        if item is ReviewSaveBugListState.AWAITING_PUBLICATION:
            item = _publish_bug(filing.keeper, filing.owner, filing.producer, bug, reservation,
                                words="Open the linked Bug for details.")
        if (saved.reused and isinstance(item, the_list.ListItem) and bug.state is investigation.InvestigationState.OPEN
                and not any(event.words.startswith(SOURCE_BUG_REPEAT) for event in bug.log)):
            investigation.record_review_log(bug.owner, bug.id, SOURCE_BUG_REPEAT + reason)
        if item is not ReviewSaveBugListState.AWAITING_PUBLICATION:
            _filed_source_bugs.add(record)
