"""Store investigations by fixed staff owner and record their answers."""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import re
import sys
from collections.abc import Callable, Generator, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum, StrEnum
from importlib import import_module
from pathlib import Path
from typing import Literal, NotRequired, cast, override

from scripts.list_stop.admission import admitted
from scripts.production.list_destination import InvestigationError, ListDestination
from scripts.console_text import check as console_text
from scripts.notify import review

from scripts.lib import atomic_file, conf
from scripts.lib.user_zone import user_zone
from scripts.production import list_records, list_settings
from scripts.production import change_routing, delivery_state, new_item_answer, new_records, record_store, staff
from scripts.production.issues import Issue, header_fields, located_numbered_note
from scripts.review_links import new_item_dialog, reply_proofs, reply_tokens, review_events
from scripts.review_links.review_events import ReviewLog
from scripts.production.record_store import state_root as state_root

ANSWER_SECTION = record_store.section("Answer")
# Each report key of an investigation starts with this text.
KEY_START = "investigation/"


class InvestigationState(StrEnum):
    OPEN = "open"
    ANSWER_READY = "answer ready"
    READ = "read"


class InvestigationReviewPresence(StrEnum):
    LISTED = "listed"
    REMOVED = "removed"


class InvestigationKind(StrEnum):
    INVESTIGATION = "investigation"
    BUG = "bug"


class InvestigationPurpose(StrEnum):
    INVESTIGATE = "investigate"
    LIST_INVESTIGATION = "List investigation"
    BUG_REPORT = "bug report"
    MOVING_LEGACY_BUG = "moving legacy bug"
    ENHANCEMENT = "enhancement"
    FEATURE = "feature"
    TASK = "task"


_filing_purpose: ContextVar[InvestigationPurpose] = ContextVar(
    "filing_purpose", default=InvestigationPurpose.INVESTIGATE)


@contextmanager
def file_for_list(purpose: InvestigationPurpose) -> Generator[None]:
    """Keep the selected report type when the submission uses the investigation store."""
    token = _filing_purpose.set(purpose)
    try:
        yield
    finally:
        _filing_purpose.reset(token)


class NoListDestination(Enum):
    ABSENT = "still on Review"


class ListFilingMode(Enum):
    NEW_REPORT = "new report"
    MOVE_BUG = "move and close the old Bug"
    MOVE_WAIT = "move and keep the native reply open"
    MOVE_INVESTIGATION = "move and keep the investigation state"


class NoListMove(Enum):
    ABSENT = "no pending List move"


LIST_MOVE_PENDING = "A move to the List is pending."


@dataclass(frozen=True)
class PendingListMove:
    mode: Literal[ListFilingMode.MOVE_BUG, ListFilingMode.MOVE_WAIT, ListFilingMode.MOVE_INVESTIGATION]
    destination: ListDestination | NoListDestination = NoListDestination.ABSENT


def _read_list_move(fields: dict[str, str]) -> PendingListMove | NoListMove:
    raw = fields.get("list_move", "")
    if not raw:
        return NoListMove.ABSENT
    mode = ListFilingMode(raw)
    if mode is ListFilingMode.NEW_REPORT:
        raise InvestigationError("invalid pending List move")
    return PendingListMove(mode, _read_list_destination(fields.get("list_move_destination", "")))


class CliFilingOutput(StrEnum):
    PENDING = "awaiting native ID output"
    NONE = ""


def _read_list_destination(raw: str) -> ListDestination | NoListDestination:
    return ListDestination.decode(raw) if raw else NoListDestination.ABSENT


@dataclass(frozen=True)
class Investigation:
    id: str
    owner: staff.StaffId
    title: str
    state: InvestigationState
    filed: str
    answered: str
    read: str
    question: str
    answer: str
    log: tuple[ReviewLog, ...] = ()
    waiting_why: str = ""
    kind: InvestigationKind = InvestigationKind.INVESTIGATION
    submission: new_item_dialog.SubmissionOrigin = new_item_dialog.NoReviewSubmission()
    list_destination: ListDestination | NoListDestination = NoListDestination.ABSENT
    purpose: InvestigationPurpose = InvestigationPurpose.INVESTIGATE
    cli_output: CliFilingOutput = CliFilingOutput.NONE
    list_move: PendingListMove | NoListMove = NoListMove.ABSENT
    review_presence: InvestigationReviewPresence = InvestigationReviewPresence.LISTED
    answered_on_item: bool = False

    @property
    def display_title(self) -> str:
        destination = self.list_destination
        if isinstance(self.list_move, PendingListMove) and isinstance(self.list_move.destination, ListDestination):
            destination = self.list_move.destination
        return f"List {destination.number} · {self.title}" if isinstance(destination, ListDestination) else self.title

    @property
    def belongs_on_list(self) -> bool:
        return (self.purpose is not InvestigationPurpose.INVESTIGATE
                or isinstance(self.list_destination, ListDestination))

    @property
    def submission_scope(self) -> str:
        if isinstance(self.submission, new_item_dialog.ReviewSubmission):
            return new_item_dialog.submission_key(new_item_dialog.SubmissionKind(self.kind.value), self.owner,
                                                  self.id, self.submission.request_id)
        return ""

    @property
    def source_owner(self) -> staff.StaffId:
        if isinstance(self.submission, new_item_dialog.ReviewSubmission):
            return new_item_dialog.request_recipient(new_item_dialog.SubmissionKind(self.kind.value),
                                                     self.submission.request_id)
        return self.owner


_NO_REVIEW_SUBMISSION = new_item_dialog.NoReviewSubmission()
_NO_LIST_FILING = new_records.NoListFiling()
_held_recipients: ContextVar[frozenset[Path]] = ContextVar("investigation_locks", default=frozenset())


@dataclass(frozen=True)
class Investigations(record_store.NumberedRecords):
    @override
    def lock_path(self) -> Path:
        # Keep the lock when cleanup removes the owner's directory.
        return state_root() / "investigation-locks" / (self.owner + ".lock")

    @override
    @contextmanager
    def locked(self, *, check: Callable[[], object] | None = None, existing_only: bool = False) -> Generator[None]:
        path = self.lock_path().resolve()
        held = _held_recipients.get()
        if path in held:
            if check is not None:
                _ = check()
            yield
            return
        if existing_only:
            with atomic_file.existing_writer_lock(path):
                if check is not None:
                    _ = check()
                yield
            return
        with super().locked():
            token = _held_recipients.set(held | {path})
            try:
                if check is not None:
                    _ = check()
                yield
            finally:
                _held_recipients.reset(token)


def investigation_record_key(record: Investigation) -> str:
    return f"investigation/{record.owner}/{record.id}"


def _store(owner: staff.StaffId) -> Investigations:
    store = Investigations(owner, "investigations", "I", "investigation", InvestigationError)
    _ = store.folder()
    return store


@contextmanager
def recipient_locks(*owners: staff.StaffId) -> Generator[None]:
    """Lock the native stores in a fixed order."""
    with ExitStack() as locks:
        for owner in sorted(set(owners)):
            _ = locks.enter_context(_store(owner).locked())
        yield


def owner_chain(owner: staff.StaffId, members: staff.StaffSnapshot) -> tuple[staff.StaffId, ...]:
    """Read the owner and each parent, including wrapped owners."""
    chain = [owner]
    row = members.by_id(owner)
    while row is not None:
        row = members.parent_of(row)
        if row is None or row.id in chain:
            break
        chain.append(row.id)
    return tuple(chain)


def folder(owner: staff.StaffId) -> Path:
    """Return the owner's investigation folder without creating it."""
    return _store(owner).folder()


def _header_lines(path: Path) -> list[str]:
    """Decode the header without reading the body as text."""
    try:
        with path.open("rb") as stream:
            if stream.readline().decode("utf-8").strip() == "---":
                lines: list[str] = []
                for raw in stream:
                    line = raw.decode("utf-8").rstrip("\r\n")
                    if line.strip() == "---":
                        return lines
                    lines.append(line)
    except (OSError, UnicodeError) as error:
        raise OSError(f"Cannot read record {path}: {error}") from error
    return []


def _record_id(path: Path, *, strict: bool = False) -> str:
    keys = frozenset(("id", "owner"))
    fields = (header_fields(_header_lines(path), keys) if strict
              else record_store.read_header(path, keys=keys))
    issue = Issue(path, fields)
    identity = issue.value("id")
    return identity if re.fullmatch(r"I[1-9][0-9]*", identity) else ""


def _seed_id(path: Path) -> str:
    return _record_id(path, strict=True)


def investigation_numbers(*, existing_only: bool = False) -> AbstractContextManager[record_store.LockedRecordNumbers]:
    return record_store.record_numbers(record_store.RecordKind.INVESTIGATION, _seed_id, existing_only=existing_only)


def review_record_ids(owner: staff.StaffId, *, strict: bool = False) -> Iterator[tuple[Path, str]]:
    """Find native investigation records in the active store and archives."""
    roots = record_store.known_folders(record_store.RecordKind.INVESTIGATION, owner, strict=strict)
    for path in record_store.stored_paths(roots, strict=strict):
        if identity := _record_id(path, strict=strict):
            yield path, identity


def review_record_paths(owner: staff.StaffId, *, strict: bool = False) -> Iterator[Path]:
    """Find the paths of stored investigations."""
    yield from (path for path, _ in review_record_ids(owner, strict=strict))


def _record_path(store: Investigations, identity: str, *, strict: bool = True) -> Path:
    if identity.startswith("L"):
        return review_record_path(store.owner, identity)
    _ = store.path(identity)
    paths = [path for path, number in review_record_ids(store.owner, strict=strict) if number == identity]
    if len(paths) > 1:
        raise InvestigationError(f"{identity}: more than one investigation has this ID for owner {store.owner}")
    if not paths:
        raise InvestigationError(f"{identity}: no investigation for owner {store.owner}")
    return paths[0]


def investigation_paths(owner: staff.StaffId, identity: str) -> list[Path]:
    rows = list_records.scan_list_records(only_items=frozenset((identity,)))
    return [list_records.item_store(row.keeper).path(identity) for row in rows
            if f"investigation/{owner}/{identity}" in row.item.record_details]


def list_paths_by_owner(*, sources: list[Path] | None = None) -> dict[staff.StaffId, list[Path]]:
    """Group new investigations by the fixed owner in the report key."""
    paths: dict[staff.StaffId, list[Path]] = {}
    if not list_settings.is_moved(list_settings.Family.INVESTIGATIONS, sources=sources):
        return paths
    for row in list_records.scan_list_records(naming=(KEY_START,)):
        report = list_records.ask_report(row.item)
        if not isinstance(report, list_records.ListReport) or report.evidence_key not in row.item.record_details:
            continue
        family, _, value = report.evidence_key.partition("/")
        if family == "investigation" and value.endswith("/" + row.item.id):
            owner = staff.StaffId(value.partition("/")[0])
            paths.setdefault(owner, []).append(list_records.item_store(row.keeper).path(row.item.id))
    return paths


class NoListSubmission(Enum):
    ABSENT = "No List investigation matches this request."


def find_submission(owner: staff.StaffId, kind: InvestigationKind, request_id: str
                    ) -> tuple[Path, Investigation] | NoListSubmission:
    for row in list_records.scan_list_records():
        item = row.item
        if f"investigation/{owner}/{item.id}" not in item.record_details:
            continue
        scope = new_item_dialog.submission_key(new_item_dialog.SubmissionKind(kind.value), owner, item.id, request_id)
        report = list_records.ask_report(item)
        if isinstance(report, list_records.ListReport) and report.submission_scope == scope:
            path = list_records.item_store(row.keeper).path(item.id)
            return path, read_investigation(path)
    return NoListSubmission.ABSENT


def read_investigation(path: Path, sources: list[Path] | None = None) -> Investigation:
    keeper = staff.StaffId(path.parent.parent.name)
    item = list_records.load(keeper, path.stem, sources=sources)
    report = list_records.ask_report(item)
    if not isinstance(report, list_records.ListReport) or report.evidence_key not in item.record_details:
        raise InvestigationError(f"{item.id}: no investigation for owner {item.owner}")
    key = report.evidence_key
    owner = staff.StaffId(key.split("/")[1])
    fields = new_records.investigation_details(item.record_details, key)
    if "review_log" in item.record_details[key]:
        return item_record(item, ListDestination(keeper, item.number), key)
    purpose = InvestigationPurpose
    purposes = {list_records.ReportKind.INVESTIGATION: purpose.LIST_INVESTIGATION,
                list_records.ReportKind.BUG: purpose.BUG_REPORT,
                list_records.ReportKind.ENHANCEMENT: purpose.ENHANCEMENT,
                list_records.ReportKind.FEATURE: purpose.FEATURE,
                list_records.ReportKind.TASK: purpose.TASK}
    kind = (InvestigationKind.BUG if report.kind is list_records.ReportKind.BUG
            else InvestigationKind.INVESTIGATION)
    submission: new_item_dialog.SubmissionOrigin = new_item_dialog.NoReviewSubmission()
    log: tuple[ReviewLog, ...] = ()
    if "review_submission" in fields:
        submission = new_item_dialog.read_submission(fields["review_submission"])
        proof = reply_proofs.read(submission.proof_identity(item.id))
        submission = submission.with_reply_proof(proof.reply)
        if isinstance(item.opened, datetime):
            log = (ReviewLog(item.opened, "nate", "Sent"),)
    state = InvestigationState.OPEN
    answer = answered = ""
    if conversation := item.conversation:
        reply = conversation.replies().get(conversation.first)
        if reply and reply.sender == item.owner:
            state = InvestigationState.ANSWER_READY
            answer = reply.words
            if isinstance(reply.time, datetime):
                answered = reply.time.isoformat()
    if item.state is list_records.ItemState.CLOSED:
        state = InvestigationState.READ
    # The close of an item is not a read. An answer that comes later stays unread until a read action.
    return Investigation(
        item.id, owner, item.title, state, list_records.time_text(item.opened), answered,
        "", report.words, answer, log, fields["waiting_why"],
        kind, submission, ListDestination(keeper, item.number), purposes[report.kind])


def save_submission(path: Path, key: str, submission: new_item_dialog.ReviewSubmission) -> None:
    keeper = staff.StaffId(path.parent.parent.name)
    store = list_records.item_store(keeper)
    with store.locked():
        item = list_records.load(keeper, path.stem)
        fields = new_records.investigation_details(item.record_details, key).copy()
        fields["review_submission"] = new_item_dialog.stored_submission(submission)
        save = cast(Callable[[record_store.NumberedRecords, list_records.ListItem], None],
                    import_module("scripts.production.the_list").save_item)
        save(store, replace(item, record_details={**item.record_details, key: fields}))


def review_record_path(owner: staff.StaffId, identity: str) -> Path:
    if identity.startswith("L"):
        for path in investigation_paths(owner, identity):
            return path
        raise InvestigationError(f"{identity}: no investigation for owner {owner}")
    return _record_path(_store(owner), identity)


def load(owner: staff.StaffId, identity: str, *, sources: list[Path] | None = None) -> Investigation:
    """Read the investigation with this owner and stored ID."""
    if identity.startswith("L"):
        return read_investigation(review_record_path(owner, identity), sources)
    store = _store(owner)
    return _current(store, identity, _record_path(store, identity, strict=False), sources=sources)


def review_owner(path: Path) -> staff.StaffId:
    if new_records.list_path(path):
        return read_investigation(path).owner
    path = record_store.live_list_folder(path).resolve()
    state = state_root().resolve()
    if not path.is_relative_to(state):
        raise InvestigationError(f"{path}: not in an investigation store")
    parts = path.relative_to(state).parts
    if len(parts) < 3 or parts[1] not in ("investigations", "archive"):
        raise InvestigationError(f"{path}: not in an investigation store")
    return staff.StaffId(parts[0])


class InvestigationRead(Enum):
    FROM_DISK = 'Read the Investigation from disk.'


def moved_review_status(record: Investigation) -> InvestigationState:
    """Use the current item record for delivery. Keep an old card without a request closed."""
    if record.state is InvestigationState.OPEN and not (
            isinstance(record.submission, new_item_dialog.ReviewSubmission)
            or any(event.who == "nate" and event.words.startswith("question:") for event in record.log)):
        return InvestigationState.READ
    return record.state


def read_review_record(path: Path, *, content: record_store.RecordText | InvestigationRead = InvestigationRead.FROM_DISK
                       ) -> Investigation:
    if new_records.list_path(path):
        return read_investigation(path)
    store = _store(review_owner(path))
    identity = (content.fields['id'] if isinstance(content, record_store.RecordText)
                else store.field(path.stem, 'id', path=path))
    if list_settings.is_moved(list_settings.Family.INVESTIGATIONS):
        if isinstance(content, record_store.RecordText):
            return replace(_load(store, identity, path, content=content, read_proof=False), state=InvestigationState.READ)
        record = _current(store, identity, path)
        return replace(record, state=moved_review_status(record))
    return _load(store, identity, path, content=content)


def open_review_investigations(owner: staff.StaffId) -> Iterator[tuple[Path, Investigation]]:
    """Find user filings that still need an answer or review."""
    if list_settings.is_moved(list_settings.Family.INVESTIGATIONS):
        return
    for path, identity in review_record_ids(owner, strict=True):
        header = record_store.read_header(path, keys=frozenset(("state", "review_submission")), strict=True)
        if header.get("state") != [InvestigationState.READ] and header.get("review_submission"):
            item = _load(_store(owner), identity, path)
            if item.review_presence is InvestigationReviewPresence.LISTED:
                yield path, item


def find_review_submission(owner: staff.StaffId, kind: InvestigationKind, request_id: str
                           ) -> tuple[Path, Investigation] | None:
    """Find a request in one owner's native store, including its archive."""

    if list_settings.is_moved(list_settings.Family.INVESTIGATIONS):
        found = find_submission(owner, kind, request_id)
        if not isinstance(found, NoListSubmission):
            return found
    for path in review_record_paths(owner, strict=True):
        if not record_store.read_header(path, keys=frozenset(("review_submission",)), strict=True).get("review_submission"):
            continue
        item = read_review_record(path)
        if (item.kind == kind and isinstance(item.submission, new_item_dialog.ReviewSubmission)
                and item.submission.request_id == request_id):
            return path, item
    return None


def _load(store: Investigations, identity: str, path: Path, *, sources: list[Path] | None = None,
          content: record_store.RecordText | InvestigationRead = InvestigationRead.FROM_DISK,
          read_proof: bool = True) -> Investigation:
    if not store.valid_id(identity):
        raise InvestigationError(f"{identity}: invalid investigation ID")
    fields, body = (content if isinstance(content, record_store.RecordText)
                    else store.read(identity, sources=sources, path=path))
    try:
        submission = new_item_dialog.decode_submission(fields.get("review_submission", ""))
        kind = InvestigationKind(fields.get("kind", "investigation"))
        header = Issue(path, {"owner": [fields["owner"]]} if "owner" in fields else {})
        recorded_owner = record_store.record_owner(record_store.RecordKind.INVESTIGATION, header, store.owner)
        if isinstance(submission, new_item_dialog.ReviewSubmission):
            _ = new_item_dialog.request_recipient(new_item_dialog.SubmissionKind(kind.value), submission.request_id)
            if read_proof:
                proof = reply_proofs.read(submission.proof_identity(fields["id"]))
                submission = submission.with_reply_proof(proof.reply)
        if recorded_owner != store.owner:
            raise ValueError("record identity differs from its path")
        question, answer = record_store.split_section(body, int(fields["question_length"]), "Answer")
        item = Investigation(fields["id"], store.owner, fields["title"],
                             InvestigationState(fields["state"]), fields["filed"], fields["answered"],
                             fields["read"], question, answer, review_events.decode(fields.get("review_log", "")),
                             review_events.waiting_why(fields.get("waiting_why", "")), kind,
                             submission, _read_list_destination(fields.get("list_destination", "")),
                             InvestigationPurpose(fields.get("purpose", InvestigationPurpose.INVESTIGATE)),
                             CliFilingOutput(fields.get("cli_output", "")), _read_list_move(fields),
                             InvestigationReviewPresence(fields.get("review_presence", InvestigationReviewPresence.LISTED)))
        if not item.title.strip() or record_store.has_line_break(item.title):
            raise ValueError("title must have one line")
        for name, value, required in (
                ("filed", item.filed, True),
                ("answered", item.answered, item.state != InvestigationState.OPEN),
                ("read", item.read, item.state == InvestigationState.READ)):
            if required:
                if datetime.fromisoformat(value).utcoffset() is None:
                    raise ValueError(f"{name} must have a time zone")
            elif value:
                raise ValueError(f"{name} must be empty in state {item.state}")
        return item
    except (ValueError, KeyError) as error:
        raise InvestigationError(f"{identity}: invalid investigation: {error}") from None


def move_source(path: Path) -> Investigation:
    """Read the immutable source without the route or the reply proof lock."""
    store = _store(review_owner(path))
    return _load(store, store.field(path.stem, "id", path=path), path, read_proof=False)


class MovedInvestigationDetails(new_records.InvestigationDetails):
    filed: str
    answered: str
    read: str
    answer: str
    review_log: list[review_events.StoredReviewLog]
    kind: str
    purpose: str
    review_presence: str
    title: str
    cli_output: str
    original_question: NotRequired[str]
    at_move: NotRequired[MovedInvestigationDetails]


def history_fields(record: Investigation, report: list_records.ListReport) -> MovedInvestigationDetails:
    """Keep the source dates and events under the fixed key. The item owns the work state."""
    fields: MovedInvestigationDetails = {
        "cli_output": record.cli_output.value, "filed": record.filed, "answered": record.answered, "read": record.read,
        "answer": record.answer, "waiting_why": record.waiting_why, "review_log": review_events.rows(record.log),
        "kind": record.kind.value, "purpose": record.purpose.value, "review_presence": record.review_presence.value,
        "title": record.title,
    }
    if record.question != report.words:
        fields["original_question"] = record.question
    if isinstance(record.submission, new_item_dialog.ReviewSubmission):
        fields["review_submission"] = cast(dict[str, object], json.loads(json.dumps(new_item_dialog.stored_submission(record.submission))))
    return fields


def awaits_reply(record: Investigation) -> bool:
    """An answer or a read mark completes a request of nate. A Closed List item alone does not."""
    return record.state is InvestigationState.OPEN or (
        record.state is InvestigationState.READ and not record.answered and not record.read
        and isinstance(record.submission, new_item_dialog.ReviewSubmission)
        and isinstance(record.list_destination, ListDestination))


@dataclass(frozen=True)
class MovedAnswer:
    record: Investigation
    path: Path
    destination: ListDestination
    replies: frozenset[list_records.ReturnedAnswerId]


def moved_answers(owners: set[staff.StaffId]) -> Iterator[MovedAnswer]:
    """Read only answers that had a visible Review card at the move."""
    lookup = cast(Callable[[set[staff.StaffId]], Iterator[MovedAnswer]],
                  import_module("scripts.production.family_move").investigation_answers)
    return lookup(owners)


def read_command(owner: staff.StaffId, identity: str) -> None:
    if list_settings.is_moved(list_settings.Family.INVESTIGATIONS):
        for answer in moved_answers({owner}):
            if answer.record.id == identity:
                if answer.replies:
                    read = cast(Callable[[MovedAnswer], None],
                                import_module("scripts.production.the_list").read_investigation_answer)
                    read(answer)
                return
    _ = mark_read(owner, identity)


def moved_destination(key: str) -> ListDestination | NoListDestination:
    lookup = cast(Callable[[str], ListDestination | NoListDestination],
                  import_module("scripts.production.family_move").investigation_destination)
    return lookup(key)


def moved_keys(item: list_records.ListItem) -> Iterator[str]:
    """Only old I numbers have a source owner and number from the move."""
    for key in item.record_details:
        if key.startswith("investigation/") and key.rpartition("/")[2].startswith("I"):
            yield key


def item_record(item: list_records.ListItem, destination: ListDestination, key: str, *,
                read_proof: bool = True) -> Investigation:
    """Read one investigation even when several reports share the same item."""
    _, owner, identity = key.split("/")
    report = investigation_report(item, key)
    fields = cast(MovedInvestigationDetails, item.record_details[key])
    origin: new_item_dialog.SubmissionOrigin = new_item_dialog.NoReviewSubmission()
    if "review_submission" in fields:
        submission = new_item_dialog.read_submission(fields["review_submission"])
        origin = submission
        if read_proof:
            origin = submission.with_reply_proof(reply_proofs.read(submission.proof_identity(identity)).reply)
    log = review_events.from_rows(fields["review_log"])
    state = InvestigationState.ANSWER_READY if fields["answered"] else InvestigationState.OPEN
    pending = isinstance(origin, new_item_dialog.ReviewSubmission) and any(
        isinstance(entry.what, list_records.PageFeedback) and entry.what.request == origin.request_id
        and entry.what.state == "pending" for entry in item.log)
    if pending:
        state = InvestigationState.OPEN
    elif fields["read"] or item.state is list_records.ItemState.CLOSED:
        state = InvestigationState.READ
    # An old answer keeps the read state of the move. Only a read action reads an answer that came later.
    at_move = fields.get("at_move", fields) if identity.startswith("I") else None
    answered_on_item = bool(fields["answered"]) and (at_move is None or not at_move["answered"])
    return Investigation(identity, staff.StaffId(owner), fields["title"], state, fields["filed"], fields["answered"],
                         fields["read"], fields.get("original_question", report.words), fields["answer"], log,
                         fields["waiting_why"], InvestigationKind(fields["kind"]), origin, destination,
                         InvestigationPurpose(fields["purpose"]), CliFilingOutput(fields["cli_output"]),
                         review_presence=InvestigationReviewPresence(fields["review_presence"]),
                         answered_on_item=answered_on_item)


def investigation_report(item: list_records.ListItem, key: str) -> list_records.ListReport:
    for report in list_records.item_reports(item):
        if key in (report.evidence_key, report.original_evidence_key):
            return report
    raise InvestigationError(f"{item.id}: missing report for {key}")


def _current(store: Investigations, identity: str, path: Path, *, sources: list[Path] | None = None) -> Investigation:
    if new_records.list_path(path):
        return read_investigation(path, sources)
    if not list_settings.is_moved(list_settings.Family.INVESTIGATIONS, sources=sources):
        return _load(store, identity, path, sources=sources)
    key = f"investigation/{store.owner}/{identity}"
    destination = moved_destination(key)
    if isinstance(destination, NoListDestination):
        return replace(_load(store, identity, path, sources=sources), state=InvestigationState.READ)
    item = list_records.load(destination.keeper, f"L{destination.number}", sources=sources)
    return item_record(item, destination, key)


def _saves_on_item() -> bool:
    """Tell if a save goes to the List item. Without a List producer, use the old file until the move."""
    try:
        return list_settings.is_moved(list_settings.Family.INVESTIGATIONS, writing=True)
    except conf.Unusable:
        plan = cast(Callable[[list_settings.Family], Path], import_module("scripts.production.family_move").plan_path)
        if plan(list_settings.Family.INVESTIGATIONS).exists():
            raise
        return False


def _save_on_item(record: Investigation) -> Investigation:
    destination = record.list_destination
    if not isinstance(destination, ListDestination):
        raise InvestigationError(f"{record.id}: the investigation is closed.")
    store = list_records.item_store(destination.keeper)
    key = investigation_record_key(record)
    with store.locked():
        item = list_records.load(destination.keeper, f"L{destination.number}")
        report = investigation_report(item, key)
        fields = history_fields(record, report)
        if record.id.startswith("I"):
            previous = cast(MovedInvestigationDetails, item.record_details[key])
            # Keep the original values when a later action changes the investigation.
            original = previous.get("at_move", previous)
            if fields != original:
                fields["at_move"] = original
        changed = replace(item, record_details={**item.record_details, key: fields})
        save = cast(Callable[[record_store.NumberedRecords, list_records.ListItem], None],
                    import_module("scripts.production.the_list").save_item)
        save(store, changed)
    return record


def records(owner: staff.StaffId, *, include_read: bool = False,
            sources: list[Path] | None = None,
            states: tuple[InvestigationState, ...] = ()) -> list[Investigation]:
    """Read investigations in numeric order and watch the folder and each record."""
    selected = states or (() if include_read else (InvestigationState.OPEN, InvestigationState.ANSWER_READY))
    store = _store(owner)
    items: list[Investigation] = []
    roots = record_store.known_folders(record_store.RecordKind.INVESTIGATION, owner)
    if list_settings.is_moved(list_settings.Family.INVESTIGATIONS, sources=sources):
        paths = list_paths_by_owner().get(owner, [])
    else:
        paths = record_store.stored_paths(roots, sources=sources)
    for path in paths:
        if sources is not None:
            sources.append(path)
        if "archive" in path.parts and not _record_id(path):
            continue
        try:
            if new_records.list_path(path):
                record = read_review_record(path)
                if not selected or record.state in selected:
                    items.append(record)
            elif not selected or store.field(path.stem, "state", path=path) in selected:
                items.append(read_review_record(path))
        except (OSError, ValueError, KeyError) as error:
            print(f"investigation: {path}: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
    return sorted((item for item in items if item.review_presence is InvestigationReviewPresence.LISTED
                   and (include_read or item.state != InvestigationState.READ)),
                  key=lambda item: int(item.id[1:]))


def _save(store: Investigations, item: Investigation, path: Path,
          numbers: record_store.LockedRecordNumbers | None = None, *, new_record: bool = False,
          before_write: Callable[[], None] = lambda: None) -> Investigation:
    if _saves_on_item():
        return _save_on_item(item)
    fields = {"id": item.id, "owner": item.owner, "title": item.title, "state": item.state,
              "filed": item.filed, "answered": item.answered, "read": item.read,
              "question_length": str(len(item.question)), "review_log": review_events.encode(item.log),
              "waiting_why": item.waiting_why, "kind": item.kind}
    publication = nullcontext()
    if isinstance(item.submission, new_item_dialog.ReviewSubmission):
        if new_record:
            publication = reply_proofs.publishing(item.submission.proof_identity(item.id),
                                                  reply_proofs.NoteProof(reply=item.submission.reply_proof))
        else:
            _require_moved(store, item.id, path)
        fields["review_submission"] = json.dumps(new_item_dialog.stored_submission(item.submission))
    if item.purpose is not InvestigationPurpose.INVESTIGATE:
        fields["purpose"] = item.purpose
    destination = item.list_destination
    if isinstance(destination, ListDestination):
        fields["list_destination"] = destination.encode()
    if isinstance(pending := item.list_move, PendingListMove):
        fields["list_move"] = pending.mode.value
        if isinstance(pending.destination, ListDestination):
            fields["list_move_destination"] = pending.destination.encode()
    if item.cli_output is CliFilingOutput.PENDING:
        fields["cli_output"] = item.cli_output
    if item.review_presence is InvestigationReviewPresence.REMOVED:
        fields["review_presence"] = item.review_presence
    body = f"{item.question}{ANSWER_SECTION}{item.answer}"
    with investigation_numbers() if numbers is None else nullcontext(numbers) as sequence:
        with sequence.write(path, item.id, store.owner, folder=store.folder(), new_record=new_record,
                            before_write=before_write):
            try:
                with publication:
                    store.write(item.id, fields, body, path=path, new_record=new_record)
            except record_store.ReusedReviewRecord:
                return read_review_record(path)
    return item


def write_review_submission(path: Path, item: Investigation, details: new_item_dialog.ReviewSubmission) -> None:
    """Update the submission fields while the caller holds the record lock."""
    if new_records.list_path(path):
        save_submission(path, investigation_record_key(item), details)
        return
    store = _store(item.owner)
    if _saves_on_item():
        current = _current(store, item.id, path)
        _ = _save_on_item(replace(current, submission=details))
        return
    _require_moved(store, item.id, path)
    _write_submission_fields(store, item.id, path, new_item_dialog.stored_submission(details))


def _write_submission_fields(store: Investigations, identity: str, path: Path,
                             fields: dict[str, object]) -> None:
    """Replace the submission field without rewriting the rest of the note."""
    with path.open(encoding="utf-8", newline="") as stream:
        lines = record_store.lines_with_endings(stream.read())
    for index, line in enumerate(lines[1:], 1):
        if line.rstrip("\r\n") == "---":
            break
        if line.startswith("review_submission:"):
            newline = line[len(line.rstrip("\r\n")):]
            lines[index] = "review_submission: " + json.dumps(json.dumps(fields), ensure_ascii=False) + newline
            with investigation_numbers() as numbers, numbers.write(path, identity, store.owner, folder=store.folder()):
                atomic_file.write_locked_atomic(path, "".join(lines))
            return
    raise InvestigationError(f"{path}: the Review submission field is missing")


def _require_moved(store: Investigations, identity: str, path: Path) -> None:
    raw = store.field(identity, "review_submission", path=path)
    if raw and reply_proofs.has_legacy_submission(cast(dict[str, object], json.loads(raw))):
        raise InvestigationError("Move the reply proof before editing this note.")


def move_reply_proof(path: Path, *, run: reply_proofs.ProofMoveRun) -> int:
    store = _store(review_owner(path))
    with store.locked(existing_only=run.dry_run):
        text = record_store.read_note_for_proof_move(path)
        if isinstance(text, record_store.VanishedReviewNote):
            return 0
        fields = located_numbered_note(text).decoded_fields()
        identity = fields.get("id", "")
        if not store.valid_id(identity):
            raise InvestigationError("Invalid investigation ID.")
        raw = fields.get("review_submission", "")
        if not raw:
            return 0
        header = Issue(path, {"owner": [fields["owner"]]} if "owner" in fields else {})
        if record_store.record_owner(record_store.RecordKind.INVESTIGATION, header, store.owner) != store.owner:
            raise InvestigationError("The selected investigation changed.")
        removal = reply_proofs.prepare_note_removal(text, reply_proofs.ProofNoteLayout.SUBMISSION)
        if not removal.fields:
            return 0
        details = new_item_dialog.read_submission(removal.submission)
        proof_id = details.proof_identity(identity)
        if _saves_on_item():
            if not run.dry_run and reply_proofs.read(proof_id) == reply_proofs.NoteProof():
                with reply_proofs.publishing(proof_id, removal.proof, moving=True):
                    pass
            return 0

        def write(changed: str) -> None:
            with investigation_numbers(existing_only=run.dry_run) as numbers, numbers.write(
                    path, identity, store.owner, folder=store.folder(), preview=run.dry_run):
                if not run.dry_run:
                    atomic_file.write_locked_atomic(path, changed)

        return run.apply(path, text, removal, [(proof_id, removal.proof)], write,
                         open_item=fields["state"] in (InvestigationState.OPEN, InvestigationState.ANSWER_READY))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _filing_title(title: str) -> str:
    normalized = title.strip()
    if not normalized or record_store.has_line_break(title):
        raise InvestigationError("title must have one nonempty line")
    return normalized


def file(owner: staff.StaffId, title: str, question: str, *, waiting_why: str = "") -> Investigation:
    """File an Investigation and its List row."""
    file_report = cast(Callable[[staff.StaffId, str, str, str, staff.StaffSnapshot], AbstractContextManager[str]],
                       import_module("scripts.production.the_list").file_cli_investigation)
    with file_report(owner, title, question, waiting_why, staff.snapshot()) as identity:
        filed = identity
    return load(owner, filed)


@dataclass(frozen=True)
class NewInvestigation:
    owner: staff.StaffId
    title: str
    words: str
    reason: str
    kind: InvestigationKind
    purpose: InvestigationPurpose
    submission: new_item_dialog.SubmissionOrigin
    before_write: Callable[[str, Path], None]
    route: new_records.ListFilingRoute | new_records.NoListFiling

    def file(self) -> Investigation:
        publish = cast(Callable[[NewInvestigation], Investigation],
                       import_module("scripts.production.the_list").file_new_investigation)
        return publish(self)

    @contextmanager
    def publication(self, destination: ListDestination, key: str, path: Path) -> Generator[new_records.ReservedRecord]:
        identity = path.stem
        self.before_write(identity, path)
        fields: new_records.InvestigationDetails = {"waiting_why": self.reason}
        if isinstance(self.submission, new_item_dialog.ReviewSubmission):
            fields["review_submission"] = new_item_dialog.stored_submission(self.submission)
            proof = reply_proofs.NoteProof(reply=self.submission.reply_proof)
            with reply_proofs.publishing(self.submission.proof_identity(identity), proof, published=path.is_file):
                yield new_records.ReservedRecord(destination, {key: fields})
        else:
            yield new_records.ReservedRecord(destination, {key: fields})


def write_record(owner: staff.StaffId, title: str, question: str, *, waiting_why: str = "",
         kind: InvestigationKind = InvestigationKind.INVESTIGATION,
         submission: new_item_dialog.SubmissionOrigin = _NO_REVIEW_SUBMISSION,
         before_write: Callable[[str, Path], None] = lambda _id, _path: None,
         route: new_records.ListFilingRoute | new_records.NoListFiling = _NO_LIST_FILING) -> Investigation:
    """Save the native record for a filing that manages its List row."""
    _ = _filing_title(title)
    if not question.strip():
        raise InvestigationError("question must not be empty")
    reason = review_events.require_waiting_why(waiting_why)

    if list_settings.is_moved(list_settings.Family.INVESTIGATIONS):
        with recipient_locks(owner):
            saved = NewInvestigation(owner, title, question, reason, kind, _filing_purpose.get(),
                                      submission, before_write, route).file()
            if isinstance(submission, new_item_dialog.NoReviewSubmission):
                new_records.command_reservation(owner, title, question, reason).unlink()
            return saved
    store = _store(owner)
    with store.locked(), investigation_numbers() as numbers:
        identity = numbers.next_id(store.folder())
        log = (ReviewLog(datetime.now(timezone.utc), "nate", "Sent"),) if isinstance(
            submission, new_item_dialog.ReviewSubmission) else ()
        names: set[str] = set()
        while True:
            item = Investigation(identity, owner, title, InvestigationState.OPEN, _now(), "", "", question, "",
                                 log, reason, kind, submission, purpose=_filing_purpose.get())
            path = record_store.free_record_path(store.path(identity), names)
            try:
                saved = _save(store, item, path, numbers, new_record=True,
                              before_write=lambda: before_write(identity, path))
            except record_store.OccupiedRecordPath:
                names.add(path.name)
                identity = numbers.next_id_after_collision(identity, path)
                continue
            if saved is not item:
                before_write(saved.id, path)
            return saved


@dataclass(frozen=True)
class CliFilingWords:
    title: str
    question: str
    waiting_why: str


def _cli_filing_words(title: str, question: str, reason: str) -> CliFilingWords:
    return CliFilingWords(_filing_title(title), question, review_events.waiting_why(reason))


@contextmanager
def cli_filing(owner: staff.StaffId, title: str, question: str, reason: str, *, check_title: Callable[[str], None]
               ) -> Generator[tuple[Path, Investigation]]:
    """Resume an unfinished CLI filing with the same words."""
    reason = review_events.require_waiting_why(reason)
    requested = _cli_filing_words(title, question, reason)

    if list_settings.is_moved(list_settings.Family.INVESTIGATIONS):
        check_title(requested.title)
        if not question.strip():
            raise InvestigationError("question must not be empty")
        with recipient_locks(owner):
            for row in list_records.scan_list_records():
                for key in moved_keys(row.item):
                    if not key.startswith(f"investigation/{owner}/") or (
                            row.item.record_details[key].get("cli_output") != CliFilingOutput.PENDING):
                        continue
                    report = item_record(row.item, row.destination, key)
                    if _cli_filing_words(report.title, report.question, report.waiting_why) == requested:
                        yield review_record_path(owner, report.id), report
                        current = load(owner, report.id)
                        _ = _save_on_item(replace(current, cli_output=CliFilingOutput.NONE))
                        return
            report = NewInvestigation(
                owner, title, question, reason, InvestigationKind.INVESTIGATION,
                InvestigationPurpose.LIST_INVESTIGATION, _NO_REVIEW_SUBMISSION, lambda _id, _path: None,
                _NO_LIST_FILING).file()
            yield review_record_path(owner, report.id), report
            new_records.command_reservation(owner, title, question, reason).unlink()
        return
    store = _store(owner)
    with store.locked():
        roots = record_store.known_folders(record_store.RecordKind.INVESTIGATION, owner, strict=True)
        for path in record_store.stored_paths(roots, strict=True):
            header = _header_lines(path)
            fields = header_fields(header, frozenset({
                "id", "purpose", "review_submission", "list_destination", "cli_output",
            }))
            identity = Issue(path, fields).value("id")
            if (not store.valid_id(identity)
                    or fields.get("purpose") != [InvestigationPurpose.LIST_INVESTIGATION]
                    or fields.get("review_submission")
                    or (fields.get("list_destination")
                        and fields.get("cli_output") != [CliFilingOutput.PENDING])):
                continue
            try:
                report = _load(store, identity, path)
            except (OSError, InvestigationError) as error:
                raw_title = next((line.removeprefix("title: ") for line in header if line.startswith("title: ")), "null")
                stored_title = cast(object, json.loads(raw_title))
                if not isinstance(stored_title, str) or _filing_title(stored_title) == requested.title:
                    raise
                print(f"investigation: {path}: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
                continue
            if _cli_filing_words(report.title, report.question, report.waiting_why) == requested:
                break
        else:
            check_title(requested.title)
            with file_for_list(InvestigationPurpose.LIST_INVESTIGATION):
                report = write_record(owner, title, question, waiting_why=reason)
            path = _record_path(store, report.id)
        yield path, report
        current = read_review_record(path)
        _ = _save(store, replace(current, cli_output=CliFilingOutput.NONE), path)


def answer(owner: staff.StaffId, identity: str, text: str, *, question_id: str = '') -> Investigation:
    """Save an answer and refuse a stale Review exchange ID."""
    return prepare_answer(owner, identity, text, question_id=question_id)()


def prepare_answer(owner: staff.StaffId, identity: str, text: str, *,
                   question_id: str = '') -> Callable[[], Investigation]:
    """Review the answer and return a function that checks and saves it."""
    save = _prepare_answer(_store(owner), identity, text, question_id)

    def save_and_file() -> Investigation:
        record, _ = save()
        file_exchange = cast(Callable[[Investigation], None],
                             import_module("scripts.review_links.answer_sources").file_saved_investigation)
        file_exchange(record)
        return record

    return save_and_file


@dataclass(frozen=True)
class SubmissionReply:
    key: new_item_dialog.ScopedSubmissionKey
    token: str


@dataclass(frozen=True)
class NativeReply:
    pass


_NATIVE_REPLY = NativeReply()

def answer_submission(path: Path, key: new_item_dialog.ScopedSubmissionKey, text: str, token: str, *,
                      owner: staff.StaffId) -> bool:
    return prepare_submission_reply(path, key, text, token, owner=owner)()


def prepare_submission_reply(path: Path, key: new_item_dialog.ScopedSubmissionKey, text: str, token: str, *,
                             owner: staff.StaffId) -> Callable[[], bool]:
    """Review the scoped reply and return a function that checks and saves it."""
    save = _prepare_answer(_store(owner), key.item_id, text, "", SubmissionReply(key, token), source=path)
    return lambda: save()[1]


def answer_review_key(owner: staff.StaffId, identity: str, question_id: str) -> review.QuestionKey:
    """Return the review key of a native answer. The save and its repeat share it (List 2495)."""
    return _answer_key(_record_path(_store(owner), identity), question_id)


def _answer_key(path: Path, exchange: str) -> review.QuestionKey:
    return console_text.key_for_identity("investigation answer", f"{path}/{exchange}")


def _answer_target(store: Investigations, identity: str, text: str, question_id: str,
                   reply: SubmissionReply | NativeReply, source: Path | None) -> tuple[Path, Investigation, bool]:
    path = _record_path(store, identity) if source is None else source
    # List 2495: a repeat of words that saved in a rewritten form matches that saved form.
    text = console_text.saved_form(text, _answer_key(path, reply.key.request_id if isinstance(reply, SubmissionReply)
                                                     else question_id))
    item = _current(store, identity, path)
    if not isinstance(item.list_destination, ListDestination):
        _require_review_entry(item)
    elif item.state == InvestigationState.OPEN:
        from scripts.production import list_exchange

        destination = item.list_destination
        records = record_store.NumberedRecords(destination.keeper, "list", "L", "list item", InvestigationError)
        fields = records.read(f"L{destination.number}").fields
        conversation = list_exchange.decode_conversation(fields.get("conversation", ""))
        prefix = list_exchange.work_prefix(investigation_record_key(item))
        if conversation and any(message.request.startswith(prefix) for message in conversation.messages):
            raise InvestigationError("This request has a replacement. Use the List reply command.")
    if isinstance(reply, SubmissionReply):
        key = reply.key
        if (item.kind.value != key.kind.value
                or not isinstance(item.submission, new_item_dialog.ReviewSubmission)
                or item.submission.request_id != key.request_id):
            raise InvestigationError("The selected investigation changed.")
        new_item_dialog.require_reply_token(item.submission, reply.token)
    else:
        if isinstance(item.submission, new_item_dialog.ReviewSubmission):
            raise InvestigationError("Use the scoped reply from the Review item.")
        original = path if new_records.list_path(path) else store.path(identity)
        delivery = change_routing.delivery_path(change_routing.review_root(), original, identity)
        question = change_routing.delivery_slots(delivery).question
        if question_id or isinstance(question, delivery_state.OpenQuestion):
            try:
                _ = delivery_state.question_exchange_for_reply(question, question_id, text.strip())
            except delivery_state.StaleQuestionExchange as error:
                raise InvestigationError(str(error)) from None
    repeated = (item.state is not InvestigationState.OPEN and bool(item.answered) and not item.read
                and item.answer == text)
    if not awaits_reply(item) and not repeated:
        if isinstance(reply, SubmissionReply):
            raise InvestigationError("This item no longer accepts this reply.")
        raise InvestigationError(f"{identity}: cannot answer an investigation in state {item.state}")
    return path, item, repeated


def _prepare_answer(store: Investigations, identity: str, text: str, question_id: str,
                    reply: SubmissionReply | NativeReply = _NATIVE_REPLY, *,
                    source: Path | None = None) -> Callable[[], tuple[Investigation, bool]]:
    if not text.strip():
        raise InvestigationError("answer must not be empty")
    selected_path, selected, repeated = _answer_target(store, identity, text, question_id, reply, source)
    key = _answer_key(selected_path, reply.key.request_id if isinstance(reply, SubmissionReply) else question_id)
    # List 2495: an answer saves at the first call, in its simple form when it fails the check.
    answer = text if repeated else console_text.settle(text, "investigation answer", key=key).words

    def save() -> tuple[Investigation, bool]:
        with store.locked():
            path, item, same_answer = _answer_target(store, identity, text, question_id, reply, source)
            if same_answer:
                return item, False
            if (path, item) != (selected_path, selected):
                raise InvestigationError("The selected investigation changed.")
            item = replace(item, state=InvestigationState.ANSWER_READY, answered=_now(), answer=answer,
                           log=(*item.log, ReviewLog(datetime.now(timezone.utc), str(store.owner), "Answer: "+answer)))
            _ = _save(store, item, path)
            console_text.clear_refusal(key)
            return item, True

    return save


def file_on_list(path: Path, write_list_item: Callable[[Investigation], ListDestination], *,
                 mode: ListFilingMode = ListFilingMode.NEW_REPORT, resume_move: bool = False) -> Investigation:
    """Keep the move in its native record until its List row is verified."""
    store = _store(review_owner(path))
    with store.locked():
        item = read_review_record(path)
        if _saves_on_item():
            return _current(store, item.id, path)
        if not isinstance(item.list_destination, ListDestination):
            _require_review_entry(item)
        pending = item.list_move
        if isinstance(pending, PendingListMove):
            if not resume_move or mode is not pending.mode:
                raise InvestigationError(LIST_MOVE_PENDING)
        else:
            if isinstance(item.list_destination, ListDestination) or (
                    mode in (ListFilingMode.MOVE_BUG, ListFilingMode.MOVE_WAIT) and item.state == InvestigationState.READ):
                return item
            if mode is ListFilingMode.MOVE_WAIT and item.state != InvestigationState.OPEN:
                return item
            if mode is not ListFilingMode.NEW_REPORT:
                item = _save(store, replace(item, list_move=PendingListMove(mode)), path)

        if mode is ListFilingMode.NEW_REPORT:
            destination = write_list_item(item)
            if (item.purpose is InvestigationPurpose.LIST_INVESTIGATION
                    and isinstance(item.submission, new_item_dialog.NoReviewSubmission)):
                item = replace(item, cli_output=CliFilingOutput.PENDING)
            return _save(store, replace(item, list_destination=destination), path)

        verify = cast(Callable[[Investigation, ListDestination], None],
                      import_module("scripts.production.the_list").verify_investigation_move)
        with record_store.list_destination_lock():
            destination = write_list_item(item)
            verify(item, destination)
            moment = datetime.now(timezone.utc)
            stamp = moment.isoformat()
            event = ReviewLog(moment, "nate", f"moved to List item {destination.number}")
            item = replace(item, log=(*item.log, event))
            if mode is ListFilingMode.MOVE_BUG:
                item = replace(item, state=InvestigationState.READ, answered=item.answered or stamp, read=stamp,
                               purpose=InvestigationPurpose.MOVING_LEGACY_BUG)
            return _save(store, replace(item, list_destination=destination, list_move=NoListMove.ABSENT), path)


def reserve_move_destination(item: Investigation, destination: ListDestination) -> None:
    """Save the selected List destination under the caller's source lock."""
    pending = item.list_move
    if isinstance(pending, PendingListMove) and pending.destination is NoListDestination.ABSENT:
        if _saves_on_item():
            return
        store = _store(item.owner)
        _ = _save(store, replace(item, list_move=replace(pending, destination=destination)),
                  _record_path(store, item.id))


def list_destination_has_submission(destination: ListDestination, scope: str) -> bool:
    """Check the saved report reference at the List destination."""
    store = record_store.NumberedRecords(destination.keeper, "list", "L", "list item", InvestigationError)
    fields, _ = store.read(f"L{destination.number}")

    def matches(reference: object) -> bool:
        match reference:
            case [str(), str(), str(), str(saved_scope)]:
                return saved_scope == scope
            case _:
                return False

    if matches(cast(object, json.loads(fields.get("report", "null")))):
        return True
    later = cast(object, json.loads(fields.get("later_reports", "[]")))
    return isinstance(later, list) and any(matches(row) for row in cast(list[object], later))


def list_evidence_record(key: str) -> Investigation:
    """Read the original report for its List details."""
    kind, owner, identity = key.split("/")
    if kind != "investigation":
        raise InvestigationError("invalid List report evidence key")
    return load(staff.StaffId(owner), identity)


def _require_no_list_move(item: Investigation) -> None:
    if isinstance(item.list_move, PendingListMove):
        raise InvestigationError(LIST_MOVE_PENDING)


def _require_review_entry(item: Investigation) -> None:
    if item.review_presence is InvestigationReviewPresence.REMOVED:
        raise InvestigationError(f"{item.id}: no investigation for owner {item.owner}")


def remove(owner: staff.StaffId, identity: str, *, caller: staff.StaffRow,
           members: staff.StaffSnapshot) -> Investigation:
    """Remove an investigation from Review and retain its List evidence."""
    store = _store(owner)
    with store.locked():
        path = _record_path(store, identity)
        item = _current(store, identity, path)
        _require_review_entry(item)
        _require_no_list_move(item)
        if caller.id not in owner_chain(owner, members):
            if not isinstance(item.list_destination, ListDestination):
                raise InvestigationError(f"{identity}: only the owner or a parent can remove this investigation")
            close_report = cast(Callable[[ListDestination, str, staff.StaffRow], None],
                                import_module("scripts.production.the_list").close_mistaken_report)
            close_report(item.list_destination, investigation_record_key(item), caller)
        return _save(store, replace(item, review_presence=InvestigationReviewPresence.REMOVED), path)


def repair_list_source_mockup(owner: staff.StaffId, identity: str, destination: ListDestination,
                              *, write: bool) -> bool:
    """Remove the false mockup line from the native copy of a List report."""
    store = _store(owner)
    with store.locked():
        path = _record_path(store, identity)
        item = _current(store, identity, path)
        if item.list_destination != destination:
            raise InvestigationError(f"{identity}: the List destination changed")
        words = item.question.removesuffix("\n\n" + new_item_dialog.MOCKUP_FIRST)
        if words == item.question:
            return False
        if write:
            if _saves_on_item():
                _ = _save_on_item(replace(item, question=words))
                return True
            with record_store.keep_file_on_error(path):
                _ = _save(store, replace(item, question=words), path)
        return True


def _list_owns_review_actions(item: Investigation) -> bool:
    _require_review_entry(item)
    _require_no_list_move(item)
    if item.belongs_on_list:
        return True
    if item.kind is not InvestigationKind.BUG:
        return False
    saved = cast(Callable[[str, str], bool],
                 import_module("scripts.production.the_list").has_legacy_bug_report)
    return saved(f"investigation/{item.owner}/{item.id}", item.submission_scope)


class InvestigationReviewChanged(InvestigationError):
    """The selected Investigation changed after Review opened."""


@dataclass(frozen=True)
class InvestigationReviewCopy:
    """The path and identity of the Investigation shown in Studio."""

    path: Path
    shown: Investigation


class InvestigationPathSelection(Enum):
    BY_ID = "Read the Investigation with this owner and ID."


def review_action(owner: staff.StaffId, identity: str, action: str, words: str, *,
                  path: InvestigationReviewCopy | InvestigationPathSelection = InvestigationPathSelection.BY_ID,
                  new_reply_proof: reply_tokens.ReplyTokenProof | reply_tokens.MintReplyProof = reply_tokens.MINT_REPLY_PROOF,
                  check: Callable[[], object] | None = None, feedback_key: str = "") -> Investigation:
    """Record a Review action at the selected Investigation path."""
    return _write_review_action(owner, identity, action, words, path=path, new_reply_proof=new_reply_proof,
                                check=check, feedback_key=feedback_key)


@dataclass(frozen=True)
class WaitingInvestigationReview:
    """The Investigation must still wait for the same reply."""

    shown: Investigation


def _write_review_action(owner: staff.StaffId, identity: str, action: str, words: str, *,
                         path: InvestigationReviewCopy | InvestigationPathSelection | WaitingInvestigationReview,
                         new_reply_proof: reply_tokens.ReplyTokenProof | reply_tokens.MintReplyProof,
                         check: Callable[[], object] | None, feedback_key: str = "") -> Investigation:
    check_wait = isinstance(path, WaitingInvestigationReview)
    if action not in ("read", "log") and not check_wait and not words.strip():
        raise InvestigationError("enter your words")
    store = _store(owner)
    with store.locked(check=check):
        exact = isinstance(path, InvestigationReviewCopy)
        target = path.path if exact else _record_path(store, identity)
        if exact and review_owner(target) != owner:
            raise InvestigationReviewChanged("The selected investigation changed.")
        item = _current(store, identity, target)
        if exact:
            shown = path.shown
            if (item.id != shown.id or item.owner != shown.owner or item.filed != shown.filed
                    or item.submission != shown.submission or item.state != shown.state):
                raise InvestigationReviewChanged("The selected investigation changed.")
        waiting = item.state == InvestigationState.OPEN
        _require_no_list_move(item)
        if action == "read" and item.state == InvestigationState.READ and not exact and not check_wait:
            return item
        if not list_settings.is_moved(list_settings.Family.INVESTIGATIONS) and _list_owns_review_actions(item):
            raise InvestigationError("Open the report on the List.")
        if check_wait and (item.submission != path.shown.submission or not waiting):
            raise InvestigationReviewChanged("The selected investigation changed.")

        scoped = isinstance(new_reply_proof, reply_tokens.ReplyTokenProof)
        if action != "log" and not exact and not check_wait and item.state != InvestigationState.ANSWER_READY:
            if action == "read":
                raise InvestigationError(f"{identity}: cannot read an investigation in state {item.state}")
            if not (waiting and action == "question" and scoped
                    and isinstance(item.submission, new_item_dialog.ReviewSubmission)):
                raise InvestigationError(f"{identity}: the answer is no longer ready")

        local_time = waiting and not scoped and action != "log"
        now = datetime.now(user_zone() if local_time else timezone.utc)
        log = item.log
        if not waiting and action not in ("read", "log") and item.answer:
            answer = "Answer: " + item.answer
            if not any(entry.words == answer for entry in log):
                previous = ReviewLog(datetime.fromisoformat(item.answered), str(owner), answer)
                log = tuple(sorted((*log, previous), key=lambda entry: entry.time))
        label = {"read": "Marked read", "feedback": "feedback sent"}.get(action, action)
        event = words if action == "log" else label + (": " + words if words else "")
        entry = ReviewLog(now, "nate", event, feedback_request_id=feedback_key)
        log = (review_events.append(log, entry) if action == "log" or local_time and not feedback_key
               else (*log, entry))
        updated = replace(item, log=log)
        if action == "question" and (not waiting or scoped):
            submission = item.submission
            if isinstance(submission, new_item_dialog.ReviewSubmission):
                proof = new_reply_proof if scoped else reply_tokens.mint()
                submission = submission.next_reply_wait(item.id, proof)
            updated = replace(updated, state=InvestigationState.OPEN, answered="", read="",
                              waiting_why=review_events.require_waiting_why(words), submission=submission)
        elif action != "log" and action != "question":
            stamp = now.isoformat()
            updated = replace(updated, state=InvestigationState.READ, answered=item.answered or stamp, read=stamp)
        return _save(store, updated, target)


def mark_read(owner: staff.StaffId, identity: str, words: str = "", *,
              check: Callable[[], object] | None = None) -> Investigation:
    """Mark an answer read once; accept an exact repeat without writing."""
    return review_action(owner, identity, "read", words, check=check)


def record_review_log(owner: staff.StaffId, identity: str, words: str, *,
                      check: Callable[[], object] | None = None) -> None:
    _ = review_action(owner, identity, "log", words, check=check)


def change_waiting(record: Investigation, action: str, words: str, *, check: Callable[[], object] | None = None) -> None:
    """Update a waiting Investigation selected by its owner and ID."""
    _ = _write_review_action(record.owner, record.id, action, words, path=WaitingInvestigationReview(record),
                             new_reply_proof=reply_tokens.MINT_REPLY_PROOF, check=check)


def set_waiting_why(owner: staff.StaffId, identity: str, text: str) -> None:
    reason = review_events.require_waiting_why(text)
    store = _store(owner)
    with store.locked():
        path = _record_path(store, identity)
        item = _current(store, identity, path)
        _require_no_list_move(item)
        if item.state != InvestigationState.OPEN:
            raise InvestigationError("The item is not Waiting.")
        _ = _save(store, replace(item, waiting_why=reason), path)


@admitted
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    create = subcommands.add_parser("file", description="Print I<n> for the source route or L<n> for the moved route.")
    _ = create.add_argument("--title", required=True)
    _ = create.add_argument("--question", required=True)
    _ = create.add_argument("--waiting-why", default="")
    respond = subcommands.add_parser("answer")
    _ = respond.add_argument("--id", required=True)
    _ = respond.add_argument("--text", required=True)
    _ = respond.add_argument(new_item_answer.NEW_ITEM_OPTION, default="", help=new_item_answer.NEW_ITEM_HELP)
    _ = respond.add_argument("--owner", default="")
    read = subcommands.add_parser("read")
    _ = read.add_argument("--id", required=True)
    _ = read.add_argument("--owner", default="")
    delete = subcommands.add_parser("remove")
    _ = delete.add_argument("--id", required=True)
    _ = delete.add_argument("--owner", default="")
    listing = subcommands.add_parser("list")
    _ = listing.add_argument("--all", action="store_true")
    args = parser.parse_args(argv)
    try:
        command = cast(str, args.command)
        record = staff.snapshot()
        session = staff.runtime_id() if command == "remove" else staff.caller_identity()
        caller = record.by_current_session(session) if session else None
        if caller is None:
            raise InvestigationError("the current session has no staff row")
        owner = caller.id
        if command in ("answer", "read", "remove") and (reference := cast(str, args.owner)):
            target = record.by_id(staff.StaffId(reference))
            if target is None:
                raise InvestigationError("owner has no staff row")
            owner = target.id
        if command == "file":
            file_report = cast(Callable[[staff.StaffId, str, str, str, staff.StaffSnapshot], AbstractContextManager[str]],
                               import_module("scripts.production.the_list").file_cli_investigation)
            with file_report(owner, cast(str, args.title), cast(str, args.question), cast(str, args.waiting_why),
                             record) as identity:
                print(identity, flush=True)
        elif command == "answer":
            _ = answer(owner, cast(str, args.id), new_item_answer.checked_text(cast(str, args.text),
                                                                                cast(str, args.new_item)))
        elif command == "read":
            read_command(owner, cast(str, args.id))
        elif command == "remove":
            identity = cast(str, args.id)
            removed = remove(owner, identity, caller=caller, members=record)
            if caller.id in owner_chain(owner, record):
                print(f"removed from Review: {removed.display_title}")
            else:
                assert isinstance(removed.list_destination, ListDestination)
                print(f"{removed.id} removed from Review. L{removed.list_destination.number} closed.")
        else:
            for item in records(owner, include_read=cast(bool, args.all)):
                print(f"{item.state} | {item.display_title}")
        return 0
    except (ValueError, staff.StaffRefused, OSError, UnicodeError) as error:
        print(f"investigation: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(staff.record_command(__file__, sys.argv[1:], main))
