"""Render the shared New item dialog."""
from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import html
import json
import re
import sys
import zlib
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from enum import Enum, StrEnum
from io import BytesIO
from typing import ClassVar, Literal, cast
from uuid import UUID, uuid4

from scripts.review_links.console_paths import console_place_url
from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.production import staff, workflow
from scripts.production.item_words import ItemType
from scripts.production.record_store import SubmissionConflict, SubmissionError
from scripts.review_links import page_frame, record_table, reply_proofs, reply_tokens, schedule_controls


MAX_REQUEST_ID_LENGTH = 210
BUILD_EVIDENCE_LIMITS = {"title": 300, "label": 200, "text": 4_000, "tipEntries": 64}
IMAGE_FORMATS = {"image/png": "png", "image/jpeg": "jpeg", "image/gif": "gif", "image/webp": "webp"}


@dataclass(frozen=True)
class PageDataLimits:
    bytes: int
    rows: int
    sections: int
    section_rows: int


@dataclass(frozen=True)
class LivePageCaptureLimits:
    compressed_bytes: int
    document_bytes: int
    max_width: int
    max_height: int

    @property
    def base64_chars(self) -> int:
        return _base64_chars(self.compressed_bytes)


@dataclass(frozen=True)
class NewItemLimits:
    images: int
    image_bytes: int
    total_image_bytes: int
    page_data: PageDataLimits
    page_url_chars: int
    active_captures: int
    capture: LivePageCaptureLimits
    capture_read_chars: int
    body_bytes: int
    body_read_bytes: int

    @property
    def base64_image_chars(self) -> int:
        return _base64_chars(self.image_bytes)


def _base64_chars(decoded_bytes: int) -> int:
    return 4 * ((decoded_bytes + 2) // 3)


def _page_data_limits(read: Callable[[str], int]) -> PageDataLimits:
    return PageDataLimits(read("new_item.max_page_data_bytes"), read("new_item.max_page_rows"),
                          read("new_item.max_page_sections"), read("new_item.max_page_section_rows"))


def _body_budget(total_image_bytes: int, page_data_bytes: int, bug_state_bytes: int) -> int:
    """Allow encoded images, page evidence, and the remaining request fields."""
    return _base64_chars(total_image_bytes) + 256 * 1024 + page_data_bytes + bug_state_bytes


def read_new_item_limits(settings: conf.ConfigRead | None = None) -> NewItemLimits:
    """Read the intake values and the bounds for reading requests."""
    settings = settings or conf.read("review_links")

    def limit(key: str) -> int:
        return min(settings.value(key, conf.positive_whole), settings.whole_upper_bound(key))

    return _new_item_limits(limit, settings.whole_upper_bound)


def read_saved_item_limits(settings: conf.ConfigRead | None = None) -> NewItemLimits:
    """Read the effective upper bounds for checks against a saved item."""
    upper_bound = (settings or conf.read("review_links")).whole_upper_bound
    return _new_item_limits(upper_bound, upper_bound)


def _new_item_limits(read: Callable[[str], int], upper_bound: Callable[[str], int]) -> NewItemLimits:
    total_image_key = "new_item.max_total_image_bytes"
    bug_state_key = "new_item.max_bug_page_state_bytes"
    capture_bytes_key = "new_item.max_capture_bytes"
    total_image_bytes = read(total_image_key)
    page_data = _page_data_limits(read)
    body_bytes = _body_budget(total_image_bytes, page_data.bytes, read(bug_state_key))
    body_read_bytes = _body_budget(upper_bound(total_image_key), upper_bound("new_item.max_page_data_bytes"),
                                   upper_bound(bug_state_key))
    return NewItemLimits(
        read("new_item.max_images"), read("new_item.max_image_bytes"),
        total_image_bytes, page_data, read("new_item.max_page_url_chars"), read("page_capture.max_active"),
        LivePageCaptureLimits(read(capture_bytes_key), read("new_item.max_capture_document_bytes"),
                              read("new_item.max_capture_width"), read("new_item.max_capture_height")),
        _base64_chars(upper_bound(capture_bytes_key)),
        body_bytes, body_read_bytes)


def read_stored_image_byte_limit() -> int:
    """Read the effective upper bound for saved images."""
    return _stored_byte_limit("new_item.max_image_bytes")


def read_stored_capture_document_limit() -> int:
    """Read the effective upper bound for a saved live page."""
    return _stored_byte_limit("new_item.max_capture_document_bytes")


def _stored_byte_limit(key: str) -> int:
    settings = conf.read("review_links")
    bound = settings.whole_upper_bound(key)
    if bound <= 0:
        raise conf.Unusable(f"{settings.source}: {key}: expected a positive upper bound")
    return bound


class SubmissionScreenshotExpired(SubmissionConflict):
    """A new Send needs a fresh screenshot."""

    def __init__(self) -> None:
        super().__init__("The screenshot expired.")


class SubmissionScreenshotReload(SubmissionConflict):
    """An unfiled Send needs a reload to include the screenshot."""


@dataclass(frozen=True)
class UnverifiedDraftRetry:
    """A Send with a draft ID and fields that cannot be used to file."""

    request_id: str
    error: SubmissionError


class SubmissionKind(StrEnum):
    QUESTION = "question"
    PROPOSAL = "proposal"
    INVESTIGATION = "investigation"
    BUG = "bug"


# The server files these List types in the investigation store (List 1114 adds Task, List 591 adds Feature).
type ListKind = Literal["enhancement", "feature", "task"]
LIST_KINDS: tuple[ListKind, ...] = ("enhancement", "feature", "task")
# An Enhancement (a better thing) and a Feature (a new thing) are filed as reports, as a Bug is:
# the type starts the title, the words are the description, and nate picks the mockup choice.
type ReportListKind = Literal["enhancement", "feature"]
REPORT_LIST_KINDS: tuple[ReportListKind, ...] = ("enhancement", "feature")


def report_list_kind(value: object) -> ReportListKind | None:
    """Read an Enhancement or Feature kind; other values are not report List kinds."""
    return next((kind for kind in REPORT_LIST_KINDS if kind == value), None)


def list_kind(value: object) -> ListKind | None:
    """Read an Enhancement, Feature or Task kind; other values are not List kinds."""
    return next((kind for kind in LIST_KINDS if kind == value), None)


@dataclass(frozen=True)
class ByItemId:
    value: str


@dataclass(frozen=True)
class ByRequestId:
    value: str


type ReviewSubmissionLookup = ByItemId | ByRequestId


@dataclass(frozen=True)
class NoEvidence:
    kind: Literal["none"] = field(default="none", init=False)


@dataclass(frozen=True)
class BuildCell:
    label: str
    value: str


class MemoryTone(StrEnum):
    BUILD = "build"
    FREE = "free"
    TOOLS = "tools"
    SYSTEM = "system"
    OTHER = "other"


@dataclass(frozen=True)
class MemorySegment:
    label: str
    gib: float
    tone: MemoryTone
    text: str | None = None


@dataclass(frozen=True)
class MemoryReading:
    free_for_next_gib: float | None
    queue_cap_gib: float | None
    segments: tuple[MemorySegment, ...]
    free_text: str | None = None
    cap_text: str | None = None


@dataclass(frozen=True)
class TipCaption:
    text: str
    kind: Literal["caption"] = field(default="caption", init=False)


@dataclass(frozen=True)
class TipField:
    label: str
    value: str
    kind: Literal["field"] = field(default="field", init=False)


@dataclass(frozen=True)
class TipDetail:
    text: str
    kind: Literal["detail"] = field(default="detail", init=False)


type TipEntry = TipCaption | TipField | TipDetail


@dataclass(frozen=True)
class BuildStepEvidence:
    captured_at: str
    step_id: str
    title: str
    owner: str
    cells: tuple[BuildCell, ...]
    memory: MemoryReading
    tip_title: str
    tip_status: str
    tip: tuple[TipEntry, ...]
    kind: Literal["build-step"] = field(default="build-step", init=False)


@dataclass(frozen=True)
class PageDataSection:
    """Keep the column labels with the page values."""

    label: str
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class PageDataEvidence:
    """Keep the page data available when a screenshot fails."""

    title: str
    rows: tuple[tuple[str, ...], ...]
    sections: tuple[PageDataSection, ...] = ()
    kind: Literal["page-data"] = field(default="page-data", init=False)

    def page_data(self) -> dict[str, object]:
        fields: dict[str, object] = {"title": self.title, "rows": self.rows}
        if self.sections:
            fields["sections"] = tuple(asdict(section) for section in self.sections)
        return fields


type Evidence = NoEvidence | BuildStepEvidence | PageDataEvidence


def evidence_fields(evidence: Evidence) -> dict[str, object]:
    """Preserve the fields used by existing request digests."""
    if isinstance(evidence, PageDataEvidence):
        return {**evidence.page_data(), "kind": evidence.kind}
    fields = cast(dict[str, object], asdict(evidence))
    if isinstance(evidence, BuildStepEvidence):
        # Keep the digest of requests saved before display text was added.
        memory = cast(dict[str, object], fields["memory"])
        for field_name in ("free_text", "cap_text"):
            if memory[field_name] is None:
                del memory[field_name]
        for segment in cast(tuple[dict[str, object], ...], memory["segments"]):
            if segment["text"] is None:
                del segment["text"]
    return fields


@dataclass(frozen=True)
class PageCaptureRequest:
    """Identify the source of a console screenshot and its viewport."""

    place: str
    width: int
    height: int
    dark: bool


@dataclass(frozen=True)
class LivePageCapture:
    """Keep the live document until Firefox renders it."""

    request: PageCaptureRequest
    document: str


class UnavailableCapture(Enum):
    UNAVAILABLE = "capture unavailable"


@dataclass(frozen=True)
class DeferredCaptureIntent:
    capture_key: str
    submitted_draft_id: str
    request: PageCaptureRequest | UnavailableCapture


class NoDeferredCapture(Enum):
    ABSENT = "no deferred capture"


type SubmissionCaptureIntent = DeferredCaptureIntent | NoDeferredCapture


class NoBoundCaptureTarget(Enum):
    UNBOUND = "no saved item"


@dataclass(frozen=True)
class PageViewport:
    width: int
    height: int
    dark: bool


@dataclass(frozen=True)
class PageScreenshot:
    png: bytes
    viewport: PageViewport

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.png).hexdigest()


@dataclass(frozen=True)
class FiledPageScreenshot:
    """The digest of a screenshot that Send already filed."""

    digest: str


@dataclass(frozen=True)
class NoPageScreenshot:
    pass


NO_PAGE_SCREENSHOT = NoPageScreenshot()
type SubmissionScreenshot = PageScreenshot | FiledPageScreenshot | NoPageScreenshot


@dataclass(frozen=True)
class PageScriptError:
    message: str
    source: str
    line: int
    column: int
    at: str


@dataclass(frozen=True)
class BugPageState:
    url: str
    viewport: PageViewport | None
    render_seconds: float | None
    notices: tuple[str, ...]
    script_errors: tuple[PageScriptError, ...]
    filters: str
    include_screenshot: bool
    title: str = ""


@dataclass(frozen=True)
class NoBugPageState:
    """The saved item has no Bug page state."""


@dataclass(frozen=True)
class PastedImage:
    media_type: str
    base64_data: str


@dataclass(frozen=True)
class ImageReference:
    id: str
    file: str


class PageRecipient(StrEnum):
    PAGE_OWNER = "page-owner"
    LIST_OWNER = "list-owner"
    SELECTED = "selected"
    PRODUCER = "producer"


def is_list_submission_page(page: object) -> bool:
    """Recognize the Studio and requests from the former List page."""
    return page in ("studio", "list")


def log_page_send(page: str, request_id: str) -> None:
    """Log the page when a Send files an item."""
    if page:
        print(f"review-links New item Send {request_id} from {page}", file=sys.stderr)


class DefaultSubmissionNotice(StrEnum):
    FILED_KIND_FROM_REVIEW = "filed-kind-from-review"


@dataclass(frozen=True)
class StaffFiler:
    staff_id: staff.StaffId


@dataclass(frozen=True)
class SessionFiler:
    session_id: str

    @property
    def label(self) -> str:
        return self.session_id + NO_STAFF_ROW


NO_STAFF_ROW = " (no staff row)"
UNKNOWN_FILING_SESSION = "unknown session"
COMMAND_SOURCE = " via /new_item"
NATE_WORDS_SOURCE = " (nate's words)"


class FilingWords(StrEnum):
    NATE = "nate"
    FILER = "filer"


@dataclass(frozen=True)
class CommandFiling:
    filer: StaffFiler | SessionFiler
    words: FilingWords

    @property
    def source(self) -> str:
        filer = self.filer.staff_id if isinstance(self.filer, StaffFiler) else self.filer.label
        return filer + COMMAND_SOURCE + (NATE_WORDS_SOURCE if self.words is FilingWords.NATE else "")


class NoCommandFiling(StrEnum):
    RECORDED = "no recorded command filer"


def valid_filing_session(value: str) -> bool:
    return value == UNKNOWN_FILING_SESSION or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def read_command_filing(value: object) -> CommandFiling:
    fields = _mapping(value, "Command filing")
    words = fields.get("words")
    if fields.keys() != {"filer", "words"} or not isinstance(words, str) or words not in FilingWords:
        raise SubmissionError("Invalid command filing source.")
    filer = _mapping(fields["filer"], "Command filer")
    if filer.keys() == {"staff_id"} and isinstance(identity := filer["staff_id"], str):
        try:
            return CommandFiling(StaffFiler(staff.native_id(identity)), FilingWords(words))
        except staff.StaffRefused:
            pass
    if filer.keys() == {"session_id"} and isinstance(session := filer["session_id"], str) and valid_filing_session(session):
        return CommandFiling(SessionFiler(session), FilingWords(words))
    raise SubmissionError("Invalid command filing source.")


def command_filing_source(source: str) -> CommandFiling | NoCommandFiling:
    """Recover the filer and words author from an Added source."""
    reference = source.removesuffix(NATE_WORDS_SOURCE)
    if not reference.endswith(COMMAND_SOURCE):
        return NoCommandFiling.RECORDED
    words = FilingWords.FILER if reference == source else FilingWords.NATE
    filer = reference.removesuffix(COMMAND_SOURCE)
    if filer.endswith(NO_STAFF_ROW):
        session = filer.removesuffix(NO_STAFF_ROW)
        if valid_filing_session(session):
            return CommandFiling(SessionFiler(session), words)
    try:
        return CommandFiling(StaffFiler(staff.native_id(filer)), words)
    except staff.StaffRefused:
        return NoCommandFiling.RECORDED


@dataclass(frozen=True)
class SubmissionNotice:
    kind: SubmissionKind | Literal["feedback", "efficiency"] | ListKind
    from_command: bool = False
    filing: CommandFiling | NoCommandFiling = NoCommandFiling.RECORDED

    def fields(self) -> dict[str, object]:
        fields: dict[str, object] = {"kind": self.kind, "from_command": self.from_command}
        if isinstance(self.filing, CommandFiling):
            fields["filing"] = asdict(self.filing)
        return fields


type Notice = SubmissionNotice | DefaultSubmissionNotice


def command_filing(notice: Notice) -> CommandFiling | NoCommandFiling:
    return notice.filing if isinstance(notice, SubmissionNotice) else NoCommandFiling.RECORDED


def filing_source(notice: Notice, *, legacy_command: bool = False) -> str:
    filing = command_filing(notice)
    if isinstance(filing, CommandFiling):
        return filing.source
    if isinstance(notice, SubmissionNotice):
        legacy_command = legacy_command or notice.from_command
    return "nate via /new_item" if legacy_command else "nate via New item"


@dataclass(frozen=True)
class ChosenAssignee:
    id: staff.StaffId


@dataclass(frozen=True)
class ProducerAssigns:
    """The producer chooses the assignee."""


type Assignment = ChosenAssignee | ProducerAssigns


def assignment_id(assignment: Assignment) -> staff.StaffId | None:
    """Write the assignee ID in the existing request format."""
    return assignment.id if isinstance(assignment, ChosenAssignee) else None


@dataclass(frozen=True)
class NewItemRequest:
    request_id: str
    kind: SubmissionKind | ListKind
    recipient_id: staff.StaffId
    words: str
    evidence: Evidence
    images: tuple[PastedImage, ...] = ()
    page: str = ""
    page_state: BugPageState | None = None
    page_recipient: PageRecipient = PageRecipient.PAGE_OWNER
    notice: Notice = DefaultSubmissionNotice.FILED_KIND_FROM_REVIEW
    assignment: Assignment = ProducerAssigns()
    mockup_first: bool = True


@dataclass(frozen=True)
class NoReviewSubmission:
    """The item came from its native filing path."""


@dataclass(frozen=True)
class ReviewSubmission:
    request_id: str
    request_digest: str
    evidence: Evidence
    images: tuple[ImageReference, ...]
    page_state: BugPageState | NoBugPageState = NoBugPageState()
    page_state_data: PageDataEvidence | None = None
    capture_intent: SubmissionCaptureIntent = NoDeferredCapture.ABSENT
    notice: Notice = DefaultSubmissionNotice.FILED_KIND_FROM_REVIEW
    assignment: Assignment = ProducerAssigns()
    image_digests: tuple[tuple[str, str], ...] = field(default=(), kw_only=True)

    reply_proof: reply_tokens.ReplyProof = field(default=reply_tokens.MISSING_REPLY_PROOF, kw_only=True, repr=False)
    reply_wait_revision: reply_proofs.ReplyWaitRevision = field(default=reply_proofs.INITIAL_REPLY_WAIT, kw_only=True)

    @property
    def reply_token(self) -> str:
        return reply_tokens.derive(self.reply_proof) if isinstance(self.reply_proof, reply_tokens.ReplyTokenProof) else ""

    @property
    def reply_token_sha256(self) -> str:
        return self.reply_proof.sha256 if not isinstance(self.reply_proof, reply_tokens.MissingReplyProof) else ""

    @property
    def reply_token_nonce(self) -> str:
        return self.reply_proof.nonce if isinstance(self.reply_proof, reply_tokens.ReplyTokenProof) else ""

    def with_reply_proof(self, proof: reply_tokens.ReplyProof) -> ReviewSubmission:
        return replace(self, reply_proof=proof)

    def proof_identity(self, number: str) -> reply_proofs.SubmissionIdentity:
        return reply_proofs.SubmissionIdentity(number, self.request_id, self.reply_wait_revision)

    def next_reply_wait(self, number: str, proof: reply_tokens.ReplyTokenProof) -> ReviewSubmission:
        """Save the next proof before the caller writes the next wait."""
        next_wait = replace(self, reply_proof=proof, reply_wait_revision=reply_proofs.ReplyWaitRevision(str(uuid4())))
        reply_proofs.stage_wait(next_wait.proof_identity(number), proof)
        return next_wait

    @property
    def bug_page_data(self) -> PageDataEvidence | None:
        if isinstance(self.page_state, NoBugPageState):
            return None
        if self.page_state_data is not None:
            return self.page_state_data
        return self.evidence if isinstance(self.evidence, PageDataEvidence) else None


type SubmissionOrigin = ReviewSubmission | NoReviewSubmission

KEY_PREFIX = "submission/"


class QuestionId(str):
    """A question keeps its original Q number or its List number."""

    prefix: ClassVar[str] = "[QL]"
    pattern: ClassVar[str] = prefix + r"[1-9][0-9]*"

    @classmethod
    def parse(cls, value: object) -> QuestionId | None:
        return cls(value) if isinstance(value, str) and re.fullmatch(cls.pattern, value) else None


NATIVE_ID_PREFIX = {SubmissionKind.QUESTION: QuestionId.prefix, SubmissionKind.PROPOSAL: "[PL]",
                    SubmissionKind.INVESTIGATION: "[IL]", SubmissionKind.BUG: "[IL]"}


def submission_key(kind: SubmissionKind, owner: staff.StaffId, identity: str, request_id: str) -> str:
    """Address the native record and preserve legacy keys during reads."""
    try:
        recipient = request_recipient(kind, request_id)
    except SubmissionError:
        recipient = owner
    return f"{KEY_PREFIX}{kind}/{recipient}/{identity}/{request_id}"


@dataclass(frozen=True)
class ScopedSubmissionKey:
    kind: SubmissionKind
    recipient_id: staff.StaffId
    item_id: str
    request_id: str


def check_recipient_id(recipient: staff.StaffId) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", recipient):
        raise SubmissionError("Invalid recipient ID.")


def _read_assignment(value: object) -> Assignment:
    if value is None:
        return ProducerAssigns()
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
        raise SubmissionError("Invalid assignee ID.")
    return ChosenAssignee(staff.StaffId(value))


def request_recipient(kind: SubmissionKind, request_id: str) -> staff.StaffId:
    binding = re.fullmatch(r"r(?:[126]-[0-9a-f]{32}|[3-5]-[0-9a-f]{64})-(.+)", request_id)
    if binding is None:
        raise SubmissionError("Invalid request ID.")
    prefix = f"{kind}-"
    if not binding[1].startswith(prefix):
        raise SubmissionConflict("This request ID already has different item data.")
    recipient = staff.StaffId(binding[1][len(prefix):])
    check_recipient_id(recipient)
    return recipient


def require_request_binding(kind: SubmissionKind, recipient: staff.StaffId, request_id: str) -> None:
    if request_recipient(kind, request_id) != recipient:
        raise SubmissionConflict("This request ID already has different item data.")


def read_submission_key(key: str) -> ScopedSubmissionKey:
    parts = key.split("/")
    if len(parts) != 5 or parts[0] != KEY_PREFIX[:-1]:
        raise SubmissionError("Use the sent item's full key.")
    kind, recipient, identity = read_kind(parts[1]), staff.StaffId(parts[2]), parts[3]
    check_recipient_id(recipient)
    if not re.fullmatch(NATIVE_ID_PREFIX[kind] + r"[1-9][0-9]*", identity):
        raise SubmissionError("The item ID does not match its type.")
    request_id = read_request_id(parts[4])
    require_request_binding(kind, recipient, request_id)
    return ScopedSubmissionKey(kind, recipient, identity, request_id)


def _mapping(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SubmissionError(f"{label} must be an object.")
    return cast(dict[str, object], value)


def _entries(value: object, label: str, maximum: int) -> tuple[object, ...]:
    if isinstance(value, (list, tuple)):
        entries = tuple(cast(tuple[object, ...] | list[object], value))
        if len(entries) <= maximum:
            return entries
    raise SubmissionError(f"{label} must be an array with up to {maximum} entries.")


def _text(value: object, label: str, maximum: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > maximum or (not allow_empty and not value.strip()):
        raise SubmissionError(f"{label} must be text with at most {maximum} characters.")
    try:
        _ = value.encode("utf-8")
    except UnicodeError as error:
        raise SubmissionError(f"{label} must use valid Unicode.") from error
    return value


def _gib(value: object) -> float:
    if type(value) not in (int, float) or not 0 <= cast(float, value) <= 1_000_000:
        raise SubmissionError("Memory must use a nonnegative GiB value.")
    return float(cast(float, value))


def _optional_gib(value: object) -> float | None:
    return None if value is None else _gib(value)


def _optional_memory_text(value: object) -> str | None:
    return None if value is None else _text(value, "Displayed memory", 32)


def _time(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise SubmissionError("The time must include a time zone.")
    return result


def read_kind(value: object) -> SubmissionKind:
    try:
        return SubmissionKind(value)
    except ValueError:
        raise SubmissionError("Select a valid item type.") from None


def _tip_entry(value: object) -> TipEntry:
    row = _mapping(value, "Tooltip entry")
    match row.get("kind"):
        case "caption":
            return TipCaption(_text(row.get("text"), "Tooltip caption", BUILD_EVIDENCE_LIMITS["text"]))
        case "field":
            return TipField(_text(row.get("label"), "Tooltip label", BUILD_EVIDENCE_LIMITS["label"]),
                            _text(row.get("value"), "Tooltip value", BUILD_EVIDENCE_LIMITS["text"], allow_empty=True))
        case "detail":
            return TipDetail(_text(row.get("text"), "Tooltip detail", BUILD_EVIDENCE_LIMITS["text"]))
        case _:
            raise SubmissionError("Select a valid tooltip entry type.")


def _page_cells(value: object) -> tuple[str, ...]:
    return tuple(_text(cell, "Page value", 240, allow_empty=True)
                 for cell in _entries(value, "Page cells", 16))


def read_evidence(value: object, limits: PageDataLimits | None = None) -> Evidence:
    """Decode the structured evidence supplied by the dialog."""
    data = _mapping(value, "Evidence")
    match data.get("kind"):
        case "none":
            return NoEvidence()
        case "page-data":
            if limits is None:
                settings = _submission_settings.get(None)
                if settings is None:
                    settings = conf.read("review_links")
                limits = _page_data_limits(settings.whole_upper_bound)
            rows = tuple(_page_cells(row) for row in _entries(data.get("rows"), "Page rows", limits.rows))
            sections = tuple(
                PageDataSection(_text(section.get("label"), "Page section", 240), _page_cells(section.get("columns")),
                                tuple(_page_cells(row) for row in _entries(
                                    section.get("rows"), "Section rows", limits.section_rows)))
                for value in _entries(data.get("sections", ()), "Page sections", limits.sections)
                for section in (_mapping(value, "Page section"),))
            evidence = PageDataEvidence(_text(data.get("title"), "Page title", 240), rows, sections)
            if sections and len(json.dumps(
                    evidence_fields(evidence), ensure_ascii=False, separators=(",", ":")).encode()) > limits.bytes:
                raise SubmissionError("The page data exceeds its size limit.")
            return evidence
        case "build-step":
            captured_at = _text(data.get("captured_at"), "Capture time", 80)
            _ = _time(captured_at)
            cells = tuple(
                BuildCell(_text(cell.get("label"), "Cell label", BUILD_EVIDENCE_LIMITS["label"]),
                          _text(cell.get("value"), "Cell value", BUILD_EVIDENCE_LIMITS["text"], allow_empty=True))
                for entry in _entries(data.get("cells"), "Row cells", 32)
                for cell in (_mapping(entry, "Row cell"),))
            memory = _mapping(data.get("memory"), "Memory reading")
            segments = tuple(
                MemorySegment(_text(segment.get("label"), "Memory label", BUILD_EVIDENCE_LIMITS["label"]),
                              _gib(segment.get("gib")), MemoryTone(segment.get("tone")),
                              _optional_memory_text(segment.get("text")))
                for entry in _entries(memory.get("segments"), "Memory segments", 32)
                for segment in (_mapping(entry, "Memory segment"),))
            return BuildStepEvidence(
                captured_at, _text(data.get("step_id"), "Step ID", BUILD_EVIDENCE_LIMITS["title"]),
                _text(data.get("title"), "Step title", BUILD_EVIDENCE_LIMITS["title"]),
                _text(data.get("owner"), "Step owner", BUILD_EVIDENCE_LIMITS["title"], allow_empty=True), cells,
                MemoryReading(_optional_gib(memory.get("free_for_next_gib", "")),
                              _optional_gib(memory.get("queue_cap_gib", "")),
                              segments, _optional_memory_text(memory.get("free_text")),
                              _optional_memory_text(memory.get("cap_text"))),
                _text(data.get("tip_title"), "Tooltip title", BUILD_EVIDENCE_LIMITS["title"]),
                _text(data.get("tip_status"), "Tooltip status", BUILD_EVIDENCE_LIMITS["title"], allow_empty=True),
                tuple(_tip_entry(entry) for entry in _entries(data.get("tip"), "Tooltip entries", BUILD_EVIDENCE_LIMITS["tipEntries"])))
        case _:
            raise SubmissionError("Select a valid evidence type.")


PAGE_CAPTURE_KEY = re.compile(r"(?:[0-9a-f]{32}|r[26]-[0-9a-f]{64})")


def read_capture_key(value: object) -> str:
    """Check a legacy key or a key that starts with its draft ID."""
    key = _text(value, "Capture key", 67)
    if not PAGE_CAPTURE_KEY.fullmatch(key):
        raise SubmissionError("Invalid capture key.")
    return key


def capture_key_matches_draft(key: str, draft: str) -> bool:
    """Check that the key starts with the ID of its draft."""
    return len(key) == 67 and key[:35] == draft and PAGE_CAPTURE_KEY.fullmatch(key) is not None


def read_capture_viewport(value: object, *, limits: LivePageCaptureLimits) -> PageViewport:
    """Check the viewport dimensions for a screenshot."""
    data = _mapping(value, "Capture viewport")
    width, height, dark = data.get("width"), data.get("height"), data.get("dark")
    if (type(width) is not int or not 240 <= width <= limits.max_width
            or type(height) is not int or not 200 <= height <= limits.max_height or not isinstance(dark, bool)):
        raise SubmissionError("The page size is outside the screenshot limits.")
    return PageViewport(width, height, dark)


def _capture_place(data: dict[str, object]) -> str:
    place = _text(data.get("place"), "Page address", 2048)
    if not place.startswith("/") or place.startswith("//") or re.search(r"[\\\x00-\x20\x7f]", place):
        raise SubmissionError("Use a console page address.")
    return place


def read_page_capture(value: object, *, limits: LivePageCaptureLimits) -> PageCaptureRequest:
    """Check the source address and viewport of a screenshot."""
    data = _mapping(value, "Page capture")
    viewport = read_capture_viewport(data, limits=limits)
    place = _capture_place(data)
    return PageCaptureRequest(place, viewport.width, viewport.height, viewport.dark)


def read_live_page_capture(value: object, *, limits: LivePageCaptureLimits) -> LivePageCapture:
    """Read a gzip snapshot within both size limits."""
    data = _mapping(value, "Live page capture")
    request = read_page_capture(data, limits=limits)
    encoded = data.get("document_gzip")
    if not isinstance(encoded, str) or not encoded:
        raise SubmissionError("Supply a compressed live page.")
    if len(encoded) > limits.base64_chars:
        raise SubmissionError("The live page exceeds the screenshot limit.")
    try:
        compressed = base64.b64decode(encoded, validate=True)
        if len(compressed) > limits.compressed_bytes:
            raise SubmissionError("The live page exceeds the screenshot limit.")
        with gzip.GzipFile(fileobj=BytesIO(compressed)) as stream:
            document = stream.read(limits.document_bytes + 1)
    except (binascii.Error, EOFError, OSError, zlib.error) as error:
        raise SubmissionError("Invalid compressed live page.") from error
    if len(document) > limits.document_bytes:
        raise SubmissionError("The live page exceeds the screenshot limit.")
    try:
        markup = document.decode("utf-8")
    except UnicodeError as error:
        raise SubmissionError("The live page must use valid Unicode.") from error
    if not markup.strip():
        raise SubmissionError("Supply a live page.")
    return LivePageCapture(request, markup)


def _page_integer(value: object, label: str, minimum: int) -> int:
    if type(value) is not int or not minimum <= value <= 2**31 - 1:
        raise SubmissionError(f"Invalid {label}.")
    return value


def _script_error(value: object) -> PageScriptError:
    row = _mapping(value, "Script error")
    at = _text(row.get("at"), "Error time", 80)
    _ = _time(at)
    return PageScriptError(
        _text(row.get("message"), "Error message", 512),
        _text(row.get("source"), "Error source", 2048, allow_empty=True),
        _page_integer(row.get("line"), "error line", 0), _page_integer(row.get("column"), "error column", 0), at)


def read_bug_page_state(value: object, url_chars: int) -> BugPageState | None:
    """Check the page state supplied by the Bug dialog."""
    if value is None:
        return None
    row = _mapping(value, "Page state")
    reported_url = row.get("url")
    url = reported_url[:url_chars] if isinstance(reported_url, str) else ""
    url = url.encode("utf-8", errors="replace").decode("utf-8")
    viewport = None
    if row.get("viewport") is not None:
        display = _mapping(row["viewport"], "Page viewport")
        dark = display.get("dark")
        if not isinstance(dark, bool):
            raise SubmissionError("Invalid page display settings.")
        viewport = PageViewport(_page_integer(display.get("width"), "viewport width", 1),
                                _page_integer(display.get("height"), "viewport height", 1), dark)
    screenshot = row.get("include_screenshot", False)
    if not isinstance(screenshot, bool):
        raise SubmissionError("Invalid page display settings.")
    seconds = row.get("render_seconds")
    if seconds is not None and (
            type(seconds) not in (int, float) or not 0 <= cast(float, seconds) <= 1_000_000):
        raise SubmissionError("Invalid page render time.")
    return BugPageState(
        url, viewport,
        cast(float | None, seconds),
        tuple(_text(line, "Notice", 512) for line in _entries(row.get("notices"), "Notices", 48)),
        tuple(_script_error(error) for error in _entries(row.get("script_errors"), "Script errors", 20)),
        _text(row.get("filters", ""), "Page filters", 1024, allow_empty=True), screenshot,
        _text(row.get("title", ""), "Page title", 240, allow_empty=True))


def _read_notice(value: object) -> Notice:
    if value is None or value == DefaultSubmissionNotice.FILED_KIND_FROM_REVIEW:
        return DefaultSubmissionNotice.FILED_KIND_FROM_REVIEW
    fields = _mapping(value, "Submission notice")
    kind = fields.get("kind")
    from_command = fields.get("from_command", False)
    if not isinstance(from_command, bool):
        raise SubmissionError("Invalid submission notice source.")
    filing = fields.get("filing", NoCommandFiling.RECORDED)
    if "filing" in fields and filing != NoCommandFiling.RECORDED:
        if not from_command:
            raise SubmissionError("Invalid command filing source.")
        filing = read_command_filing(filing)
    else:
        filing = NoCommandFiling.RECORDED
    if kind == "feedback":
        return SubmissionNotice("feedback", from_command, filing)
    if kind == "efficiency":
        return SubmissionNotice("efficiency", from_command, filing)
    if (listed := list_kind(kind)) is not None:
        return SubmissionNotice(listed, from_command, filing)
    return SubmissionNotice(read_kind(kind), from_command, filing)


def read_request(value: object, *, has_capture: bool = False, limits: NewItemLimits | None = None) -> NewItemRequest:
    """Decode the JSON fields for Send."""
    limits = limits if limits is not None else read_new_item_limits()
    data = _mapping(value, "New item")
    page = _text(data.get("page", ""), "Console page", 32, allow_empty=True)
    kind_value = data.get("kind")
    kind = list_kind(kind_value) or read_kind(kind_value)
    notice = _read_notice(data.get("notice"))
    if isinstance(notice, SubmissionNotice):
        notice_kind = SubmissionKind.INVESTIGATION if notice.kind in ("feedback", "efficiency") else notice.kind
        if notice_kind != kind:
            raise SubmissionError("The submission notice does not match the item type.")
    if page and page not in page_frame.OWNER_PAGES:
        raise SubmissionError("Open the New item dialog from a page owner.")
    try:
        page_recipient = PageRecipient(data.get("page_recipient", PageRecipient.PAGE_OWNER))
    except ValueError as error:
        raise SubmissionError("Select a recipient from the New item dialog.") from error
    if not page and page_recipient != PageRecipient.PAGE_OWNER:
        raise SubmissionError("Select a recipient from the New item dialog.")
    assignment = _read_assignment(data.get("assignee_id"))
    if isinstance(assignment, ChosenAssignee) and page_recipient != PageRecipient.PRODUCER:
        raise SubmissionError("Select a producer for the assignee.")
    mockup_first = data.get("mockup_first", True)
    if not isinstance(mockup_first, bool):
        raise SubmissionError("Invalid mockup choice.")
    try:
        evidence = read_evidence(data.get("evidence"), limits.page_data)
    except SubmissionError:
        if not (page and has_capture):
            raise
        evidence = NoEvidence()
    page_state = read_bug_page_state(data.get("page_state"), limits.page_url_chars)
    if page_state is not None and (
            not page or kind != SubmissionKind.BUG or
            not (isinstance(evidence, PageDataEvidence) or isinstance(evidence, NoEvidence) and page_state.title)):
        label = workflow.read().word(ItemType.BUG)
        raise SubmissionError(f"Send page state from a console {label} dialog.")
    if page_state is not None and len(json.dumps(
            evidence_fields(evidence), ensure_ascii=False, separators=(",", ":")).encode()) > limits.page_data.bytes:
        label = workflow.read().word(ItemType.BUG)
        raise SubmissionError(f"The {label} page data exceeds its size limit.")
    images = tuple(
        PastedImage(_text(image.get("media_type"), "Image type", 32),
                    _text(image.get("base64_data"), "Image data", limits.base64_image_chars))
        for entry in _entries(data.get("images"), "Images", limits.images)
        for image in (_mapping(entry, "Image"),))
    return NewItemRequest(
        read_request_id(data.get("request_id")), kind,
        staff.StaffId(_text(data.get("recipient_id"), "Recipient ID", 128)),
        read_words(data.get("words"), "Your words"),
        evidence, images, page, page_state, page_recipient, notice, assignment, mockup_first)


def read_image_reference(value: object) -> ImageReference:
    row = _mapping(value, "Image reference")
    identity = _text(row.get("id"), "Image ID", 12)
    name = _text(row.get("file"), "Image file", 16)
    if not re.fullmatch(r"[0-9a-f]{12}", identity) or name not in {
        "image." + extension for extension in IMAGE_FORMATS.values()
    }:
        raise SubmissionError("Invalid image reference.")
    return ImageReference(identity, name)


def stored_submission(details: ReviewSubmission) -> dict[str, object]:
    """Write the submission fields inside the native record."""
    fields = cast(dict[str, object], asdict(details))
    fields["evidence"] = evidence_fields(details.evidence)
    _ = fields.pop("reply_proof")
    if details.reply_wait_revision == reply_proofs.INITIAL_REPLY_WAIT:
        _ = fields.pop("reply_wait_revision")
    if details.image_digests:
        fields["image_digests"] = dict(details.image_digests)
    else:
        _ = fields.pop("image_digests")
    if isinstance(details.notice, DefaultSubmissionNotice):
        _ = fields.pop("notice")
    else:
        fields["notice"] = details.notice.fields()
    _ = fields.pop("assignment")
    if isinstance(details.assignment, ChosenAssignee):
        fields["assignee_id"] = details.assignment.id
    if isinstance(details.page_state, NoBugPageState):
        _ = fields.pop("page_state")
    if details.page_state_data is None:
        _ = fields.pop("page_state_data")
    else:
        fields["page_state_data"] = evidence_fields(details.page_state_data)
    if isinstance(details.capture_intent, DeferredCaptureIntent):
        intent = details.capture_intent
        fields["capture_intent"] = {
            "capture_key": intent.capture_key, "submitted_draft_id": intent.submitted_draft_id,
            **({"request": asdict(intent.request)} if isinstance(intent.request, PageCaptureRequest) else {}),
        }
    else:
        _ = fields.pop("capture_intent")
    return fields


def _read_capture_intent(value: object) -> DeferredCaptureIntent:
    row = _mapping(value, "Capture intent")
    key = read_capture_key(row.get("capture_key"))
    draft = read_request_id(row.get("submitted_draft_id"))
    if not capture_key_matches_draft(key, draft):
        raise SubmissionError("The screenshot belongs to another draft.")
    request = (read_page_capture(row["request"], limits=read_saved_item_limits().capture)
               if "request" in row else UnavailableCapture.UNAVAILABLE)
    return DeferredCaptureIntent(key, draft, request)


_submission_settings: ContextVar[conf.ConfigRead] = ContextVar("saved_submission_settings")


@contextmanager
def saved_submission_settings(settings: conf.ConfigRead) -> Generator[None]:
    """Use one set of validation settings for a batch of saved submissions."""
    scope = _submission_settings.set(settings)
    try:
        yield
    finally:
        _submission_settings.reset(scope)


def _saved_submission_upper_bound(key: str) -> int:
    settings = _submission_settings.get(None)
    if settings is None:
        settings = conf.read("review_links")
    return settings.whole_upper_bound(key)


def read_submission(value: object) -> ReviewSubmission:
    row = _mapping(value, "Review submission")
    image_rows = row.get("images")
    image_entries = () if image_rows in ((), []) else _entries(
        image_rows, "Image references", _saved_submission_upper_bound("new_item.max_images"))
    images = tuple(read_image_reference(image) for image in image_entries)
    image_ids = {image.id for image in images}
    image_digests: list[tuple[str, str]] = []
    for identity, digest in _mapping(row.get("image_digests", {}), "Image digests").items():
        if identity not in image_ids or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise SubmissionError("Invalid saved image digest.")
        image_digests.append((identity, digest))
    data = read_evidence(row["page_state_data"]) if row.get("page_state_data") is not None else None
    if data is not None and not isinstance(data, PageDataEvidence):
        raise SubmissionError("Invalid page data in Review submission.")
    revision = read_reply_wait_revision(row)
    page_state: BugPageState | NoBugPageState = NoBugPageState()
    if row.get("page_state") is not None:
        url_chars = _saved_submission_upper_bound("new_item.max_page_url_chars")
        page_state = read_bug_page_state(row["page_state"], url_chars) or NoBugPageState()
    return ReviewSubmission(
        read_request_id(row.get("request_id")), _text(row.get("request_digest"), "Request digest", 64),
        read_evidence(row.get("evidence")), images, page_state, data,
        capture_intent=_read_capture_intent(row["capture_intent"]) if "capture_intent" in row else NoDeferredCapture.ABSENT,
        reply_wait_revision=revision,
        image_digests=tuple(image_digests),
        notice=_read_notice(row.get("notice")), assignment=_read_assignment(row.get("assignee_id")))


def read_reply_wait_revision(row: Mapping[str, object]) -> reply_proofs.ReplyWaitRevision:
    revision = row.get("reply_wait_revision", reply_proofs.INITIAL_REPLY_WAIT)
    if not isinstance(revision, str):
        raise SubmissionError("Invalid reply wait revision.")
    if revision:
        try:
            if str(UUID(revision)) != revision:
                raise ValueError
        except ValueError:
            raise SubmissionError("Invalid reply wait revision.") from None
    return reply_proofs.ReplyWaitRevision(revision)


def saved_submission_proof_identity(value: str, number: str) -> reply_proofs.SubmissionIdentity | None:
    """Find the proof path without reading the saved submission evidence."""
    if not value:
        return None
    row = _mapping(cast(object, json.loads(value)), "Review submission")
    return reply_proofs.SubmissionIdentity(number, read_request_id(row.get("request_id")), read_reply_wait_revision(row))


def decode_submission(value: str) -> SubmissionOrigin:
    return read_submission(cast(object, json.loads(value))) if value else NoReviewSubmission()


def matches_reply_token(details: ReviewSubmission, token: str) -> bool:
    proof = details.reply_proof
    return (not isinstance(proof, reply_tokens.MissingReplyProof)
            and reply_tokens.matches(proof.sha256, reply_tokens.RawReplyToken(token)))


def matches_reply_reference(details: ReviewSubmission, reference: str) -> bool:
    proof = details.reply_proof
    return (not isinstance(proof, reply_tokens.MissingReplyProof)
            and reply_tokens.matches_reference(proof.sha256, reply_tokens.read_reference(reference)))


def require_reply_token(details: SubmissionOrigin, token: str) -> None:
    if not isinstance(details, ReviewSubmission) or not matches_reply_token(details, token):
        raise SubmissionError("The reply token does not match this item.")


def read_request_id(value: object) -> str:
    identity = _text(value, "Request ID", MAX_REQUEST_ID_LENGTH)
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", identity):
        raise SubmissionError("Invalid request ID.")
    return identity


def read_words(value: object, label: str, *,
               kind: SubmissionKind | ListKind | None = None) -> str:
    """Check the user's words before adding the Enhancement or Feature prefix."""
    if not isinstance(value, str) or not value.strip():
        raise SubmissionError(f"{label} must be text.")
    try:
        _ = value.encode("utf-8")
    except UnicodeError as error:
        raise SubmissionError(f"{label} must use valid Unicode.") from error
    words = value
    reported = report_list_kind(kind)
    return f"{reported.capitalize()}: {words.lstrip()}" if reported is not None else words


def submitted_title(words: str, kind: object) -> str:
    """Read the title line before Review shortens it."""
    title = next((line.strip() for line in words.splitlines() if line.strip()), "")
    reported = report_list_kind(kind)
    return f"{reported.capitalize()}: {title}" if title and reported is not None else title


MOCKUP_FIRST = ("Mockup first: register one dark desktop picture for this item on the Mockups page. "
                + "Build nothing before nate answers it.")
NO_MOCKUP = "No mockup."


def request_words(request: NewItemRequest, *, nate_requested: bool = True) -> str:
    """Check the words, then add the type prefix and the mockup choice of a Bug, Enhancement or Feature."""
    words = read_words(request.words, "Your words", kind=request.kind)
    if request.kind != SubmissionKind.BUG and report_list_kind(request.kind) is None:
        return words
    if not request.mockup_first:
        return f"{words.rstrip()}\n\n{NO_MOCKUP}"
    return f"{words.rstrip()}\n\n{MOCKUP_FIRST}" if nate_requested else words


def optional_feedback(words: str) -> str:
    """Trim the outside of the words."""
    return words.strip()


NATE_AUTHOR = "Nate"


def words_heading(author: str) -> str:
    """Name who wrote the words, so an agent never reads the words of another agent as Nate's (List 5767)."""
    return f"\n\n{author}'s words:\n"


ACTION_WORDS_HEADING = words_heading(NATE_AUTHOR)


def append_feedback(message: str, words: str, *, author: str = NATE_AUTHOR) -> str:
    """Add the words from the box to an action message, under the name of their author."""
    return message + words_heading(author) + words if words.strip() else message


def filing_author(filing: CommandFiling | NoCommandFiling) -> str:
    """Name the author of filed words: Nate, or the agent that filed its own words."""
    if not isinstance(filing, CommandFiling) or filing.words is FilingWords.NATE:
        return NATE_AUTHOR
    if isinstance(filing.filer, SessionFiler):
        return f"session {filing.filer.session_id}"
    return staff.snapshot().page_name(filing.filer.staff_id, unavailable=filing.filer.staff_id)


SCHEDULED_KIND = "scheduled"
SCHEDULED_DRAFT_ID = re.compile(r"s1-[0-9a-f]{32}")


class ScheduledDraftRequired(SubmissionConflict):
    def __init__(self) -> None:
        label = workflow.read().word(ItemType.SCHEDULED)
        super().__init__(f"This draft ID is invalid for {label}. Start a new {label} draft.")


@dataclass(frozen=True)
class ScheduledDraftId:
    """A draft ID reserved for a Scheduled Send."""

    value: str

    def __post_init__(self) -> None:
        if not SCHEDULED_DRAFT_ID.fullmatch(self.value):
            raise ScheduledDraftRequired()


def read_scheduled_draft_id(value: object) -> ScheduledDraftId:
    if not isinstance(value, str):
        raise ScheduledDraftRequired()
    return ScheduledDraftId(value)


class ScheduleInWords(Enum):
    LEGACY = "Read the schedule from the instruction."


@dataclass(frozen=True)
class SelectedSchedule:
    start: str
    zone: str
    repeat: str


@dataclass(frozen=True)
class ScheduledSubmission:
    request_id: ScheduledDraftId
    recipient_id: staff.StaffId
    words: str
    page: str
    producer_route: bool = False
    assignment: Assignment = ProducerAssigns()
    schedule: SelectedSchedule | ScheduleInWords = ScheduleInWords.LEGACY


def read_scheduled_request(fields: dict[str, object]) -> ScheduledSubmission:
    """Read the Scheduled Send fields."""
    page = fields.get("page")
    route = fields.get("page_recipient")
    if (not isinstance(page, str) or page not in page_frame.OWNER_PAGES
            or route not in (PageRecipient.SELECTED, PageRecipient.PRODUCER)):
        raise SubmissionError("Select a recipient from the New item dialog.")
    allowed = {"kind", "page", "page_recipient", "request_id", "recipient_id", "token", "words"}
    schedule: SelectedSchedule | ScheduleInWords = ScheduleInWords.LEGACY
    keys = {"start", "zone", "repeat"}
    if keys.intersection(fields):
        allowed.update(keys)
        start = _text(fields.get("start"), "Start", 16)
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", start):
            raise SubmissionError("Select a date and a time.")
        schedule = SelectedSchedule(start, _text(fields.get("zone"), "Time zone", 255),
                                    _text(fields.get("repeat"), "Repeat", 512, allow_empty=True))
    producer_route = route == PageRecipient.PRODUCER
    if producer_route:
        allowed.add("assignee_id")
    if set(fields) - allowed:
        label = workflow.read().word(ItemType.SCHEDULED)
        raise SubmissionError(f"Send the instruction, start, and repeat for a {label} item.")
    recipient = staff.StaffId(_text(fields.get("recipient_id"), "Recipient ID", 128))
    check_recipient_id(recipient)
    return ScheduledSubmission(read_scheduled_draft_id(fields.get("request_id")), recipient,
                               read_words(fields.get("words"), "Your words"), page, producer_route,
                               _read_assignment(fields.get("assignee_id")), schedule)


KINDS = ((SubmissionKind.BUG, ItemType.BUG, "bug"),
         ("enhancement", ItemType.ENHANCEMENT, "sparkles"),
         ("feature", ItemType.FEATURE, "zap"),
         (SubmissionKind.INVESTIGATION, ItemType.INVESTIGATION, "microscope"),
         (SubmissionKind.PROPOSAL, ItemType.PROPOSAL, "lamp"),
         (SubmissionKind.QUESTION, ItemType.QUESTION, "circle-help"),
         (SCHEDULED_KIND, ItemType.SCHEDULED, "clock-alert"),
         ("task", ItemType.TASK, "list-checks"))


NEW_ITEM_PATH = '/console/review/new-item'
STUDIO_NEW_ITEM_PATH = '/console/studio/new-item'
STUDIO_CARD_PATH = '/console/studio/card'
def render() -> str:
    return render_dialog(NEW_ITEM_PATH)


def render_studio() -> str:
    return render_dialog(STUDIO_NEW_ITEM_PATH)


def render_unavailable_page(definition: workflow.Definition | Literal["read"] = "read") -> str:
    return render_dialog(NEW_ITEM_PATH, studio_endpoint=STUDIO_NEW_ITEM_PATH, definition=definition)


def render_dialog(endpoint: str, *, studio_endpoint: str = "",
                  definition: workflow.Definition | Literal["read"] = "read") -> str:
    """Render the dialog for the page owner and Builds row buttons."""
    settings = read_new_item_limits()
    words = workflow.read() if definition == "read" else definition

    def chip(kind: str, member: ItemType, icon: str) -> str:
        label = html.escape(words.word(member))
        return (
            f'<label class="new-item-chip" data-kind="{kind}" title="{label}">'
            + f'<input type="radio" name="kind" value="{kind}" aria-label="{label}">'
            + f'<span data-button-face>{page_frame.icon_svg(icon)}</span></label>')

    chips = "".join(chip(*row) for row in KINDS)
    try:
        zone = {"zone": user_zone().key}
    except (OSError, ValueError) as error:
        # Keep the owner name and the button. The dialog reads the time zone again with its recipients.
        print(f"review-links New item time zone: {error}", file=sys.stderr)
        zone = {}
    clock = record_table.park_settings(conf.read_or_repository("review_links", missing_keys_from_repository=True))
    limits = json.dumps({"schedule": {**zone, "morning": clock["morning"], "step": clock["step"]},
                         "types": list(IMAGE_FORMATS), "images": settings.images,
                         "imageBytes": settings.image_bytes, "captureBytes": settings.capture.compressed_bytes,
                         "captureDocumentBytes": settings.capture.document_bytes,
                         "captureMaxWidth": settings.capture.max_width, "captureMaxHeight": settings.capture.max_height,
                         "totalImageBytes": settings.total_image_bytes, "pageDataBytes": settings.page_data.bytes,
                         "pageRows": settings.page_data.rows, "pageSections": settings.page_data.sections,
                         "sectionRows": settings.page_data.section_rows,
                         "pageUrlLength": settings.page_url_chars, "buildEvidence": BUILD_EVIDENCE_LIMITS,
                         "resendMaxWaitSeconds": conf.read_or_repository(
                             "review_links", missing_keys_from_repository=True).whole("new_item.max_resend_wait_seconds"),
                         "requestTimeoutSeconds": conf.read_or_repository("review_links").whole(
                             "page_request_timeout_seconds")})
    body = f'''
   <fieldset><legend>Type</legend><div class="new-item-chips">{chips}</div></fieldset>
   <fieldset data-recipient-group><legend>To</legend>
    <p data-owner-reason hidden><span id="review-new-item-owner-reason"></span>&nbsp;<span aria-hidden="true">&#x1F986;</span></p>
    <p data-recipients-loading role="status" hidden>Loading recipients…</p>
    <p data-recipients-status role="status" hidden></p>
    <div class="new-item-chips" data-recipients></div>
   </fieldset>
   <section class="new-item-route" data-route aria-labelledby="new-item-route-title" hidden>
    <h3 id="new-item-route-title">Where it goes</h3>
    <div class="page-state-box">
     <div class="route-steps">
      <div><strong>You</strong></div>{_ROUTE_ARROW}
      <div>
       <div class="route-assignment"><strong data-route-assignee></strong>
        <button type="button" data-route-change aria-expanded="false" hidden>Change {page_frame.icon_svg("chevron-down")}</button>
        <fieldset class="route-assignees" id="new-item-assignees" data-assignees aria-label="Assignee" tabindex="-1" hidden>
         <div data-assignee-menu>
          <button type="button" class="route-assignee-option" data-other-assignees>Other studio personnel</button>
         </div>
         <div class="new-item-chips" data-assignee-personnel role="group" aria-label="Other studio personnel" hidden></div>
        </fieldset>
       </div>
       <small data-route-assigned hidden>assigned</small>
      </div>
     </div>
    </div>
   </section>
   <fieldset class="new-item-mockup" data-mockup hidden><legend>Mockup</legend>
    <div class="new-item-chips">
     <label class="new-item-chip"><input type="radio" name="mockup" value="first" checked><span data-button-face>Mockup first</span></label>
     <label class="new-item-chip"><input type="radio" name="mockup" value="none"><span data-button-face>No mockup</span></label>
    </div>
    <p>You get a picture on the Mockups page before any build.</p>
   </fieldset>
   <textarea name="words" rows="4" aria-label="Your words"
    placeholder="Type your words. You can paste an image." required></textarea>
   {schedule_controls.FIELDS}
   <section class="page-state-box sent-details" data-sent-details aria-labelledby="sent-details-title">
    <h4 id="sent-details-title">Sent with your words</h4>
    <div class="new-item-evidence" data-evidence hidden></div>
    <div data-bug-page-state hidden>
     <dl class="page-state"></dl>
     <p data-visible-text>Page data and visible text</p>
    </div>
    <label class="new-item-page-capture">
     <input type="checkbox" name="include_page" checked><span>Include a screenshot</span>
    </label>
    <div class="capture-slot" data-capture-slot hidden>
     <a data-shot data-image-zoom target="_blank" rel="noopener" hidden>
      <img alt="Screenshot of this page">
      <span>Open full size ↗</span>
     </a>
     <div data-taking role="status"><span class="capture-spinner" aria-hidden="true"></span>Taking a screenshot. You can send now. The screenshot joins the saved item when ready.</div>
    </div>
    <p data-capture-expired role="status" hidden>The screenshot expired.</p>
    <div data-replace-capture hidden>
     <button type="button" data-renew-capture>Renew screenshot</button>
     <button type="button" data-omit-capture>Omit screenshot</button>
    </div>
    <p data-fallback role="status" hidden>Screenshot unavailable. Page data and visible text go instead.</p>
    <div class="new-item-previews" data-previews hidden></div>
   </section>
'''
    footer = '''
  <footer>
   <p data-send-disabled role="status" hidden></p>
   <p class="new-item-error" role="alert" hidden></p>
   <p id="new-item-saved" data-saved-confirmation role="status" hidden></p>
   <div data-send-controls>
    <span id="new-item-producer-hint" data-producer-hint hidden>Pick a producer</span>
    <button type="button" data-later-draft hidden>Edit a separate draft</button>
    <button type="button" data-cancel>Cancel</button><button type="submit" disabled>Send</button>
   </div>
   <div data-saved-controls hidden>
    <button type="button" data-done aria-describedby="new-item-saved">Done</button>
   </div>
  </footer>
'''
    dialog = page_frame.console_dialog('review-new-item', 'new-item-title', 'New item', body,
                                       footer=footer, form=True, body_class='new-item-body')
    script = (SCRIPT.replace("__LIMITS__", limits).replace("__NEW_ITEM_ENDPOINT__", json.dumps(endpoint))
              .replace("__STUDIO_ENDPOINT__", json.dumps(studio_endpoint or endpoint))
              .replace("__STUDIO_PLACE__", json.dumps(console_place_url("studio", ""))))
    return (f'<script data-shared>{record_table.DATE_TIME_FIELDS_SCRIPT}</script>{schedule_controls.ASSETS}'
            f'<style>{STYLE}{PASTE_IMAGE_PREVIEW_STYLE}{PAGE_STATE_STYLE}</style>{dialog}'
            f'<script>{page_frame.HELD_SEND_SCRIPT}{script}</script>')


_ROUTE_ARROW = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
                'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
                '<path d="M5 12h14m-7-7 7 7-7 7"/></svg>')


PAGE_STATE_STYLE = '''
.page-state-box { background: var(--bg); border: 1px solid var(--line); border-radius: 8px;
 padding: 12px 14px; min-width: 0; overflow-wrap: anywhere; }
.page-state-box h4 { margin: 0 0 8px; font-size: 14px; font-weight: 650; }
.page-state { display: grid; grid-template-columns: 90px minmax(0, 1fr); gap: 5px 16px;
 margin: 0; font-size: 13px; }
.page-state dt { color: var(--ink-3); }
.page-state dd { margin: 0; color: var(--ink); white-space: pre-line; }
.page-state .error-line { color: var(--error); }
.page-state-box figure { margin: 12px 0 0; }
.page-state-box figure img { display: block; max-width: min(320px, 100%); height: auto;
 max-height: 180px; border: 1px solid var(--line); border-radius: 6px; object-fit: contain; }
.page-state-box figcaption { margin-top: 4px; font-size: 12px; color: var(--ink-3); }
'''


PASTE_IMAGE_PREVIEW_STYLE = '''
.paste-image-preview{display:grid;grid-template-columns:auto auto;align-items:start;gap:5px}
.paste-image-preview .paste-image-remove{display:grid;place-items:center;box-sizing:border-box;
 width:28px;height:28px;min-width:28px;min-height:28px;margin:0;padding:0;
 border:1px solid light-dark(#303030,#747474);border-radius:50%;font:18px/1 system-ui,sans-serif;
 color:#fff;background:light-dark(#505050,#393939);cursor:pointer}
.paste-image-preview .paste-image-remove:is(:hover,:focus-visible){background:light-dark(#303030,#555)}
.paste-image-preview .paste-image-remove:focus-visible{outline:2px solid var(--accent,#5287d1);outline-offset:1px}
'''

STYLE = '''
/* Keep the page at the same scroll position when a save adds a row. */
:root[data-new-item-open] { overflow-anchor: none; }
:is(#review-new-item,[data-new-item-draft]) { --console-dialog-width-limit: 700px; }
:is(#review-new-item,[data-new-item-draft]) button:where(:not([data-close], .paste-image-remove)) { margin: 0; min-height: 0; font: inherit; cursor: pointer; }
:is(#review-new-item,[data-new-item-draft]) button:disabled { opacity: .55; cursor: default; }
:is(#review-new-item,[data-new-item-draft]) button:where(:not(.paste-image-remove)):focus-visible,
:is(#review-new-item,[data-new-item-draft]) textarea:focus-visible,
:is(#review-new-item,[data-new-item-draft]) input:focus-visible + span { outline: 2px solid var(--accent, #3987e5); outline-offset: 2px; }
:is(#review-new-item,[data-new-item-draft]) .new-item-body {
 display: grid; align-content: start; gap: 16px;
}
:is(#review-new-item,[data-new-item-draft]) fieldset:where(:not(.schedule-dialog *)) { min-inline-size: 0; margin: 0; padding: 0; border: 0; }
:is(#review-new-item,[data-new-item-draft]) :is(legend,h3):where(:not(.schedule-dialog *)) {
 margin: 0 0 8px; padding: 0; font-size: 11px; line-height: 1.3; font-weight: 500;
 text-transform: uppercase; color: var(--ink-3, #9a988f);
}
:is(#review-new-item,[data-new-item-draft]) .new-item-chips { display: flex; flex-wrap: wrap; gap: 8px; }
:is(#review-new-item,[data-new-item-draft]) .new-item-chip { position: relative; display: inline-flex; max-width: 100%; }
:is(#review-new-item,[data-new-item-draft]) .new-item-chip[hidden] { display: none; }
:is(#review-new-item,[data-new-item-draft]) .new-item-chip input {
 position: absolute; width: 1px; height: 1px; padding: 0; margin: 0; opacity: 0;
}
:is(#review-new-item,[data-new-item-draft]) .new-item-chip > span {
 display: flex; align-items: center; gap: 7px; padding: 7px 14px; border-radius: 999px;
 border: 1px solid var(--line, #34332f); color: var(--ink-2, #c3c2b7);
 font-size: 14px; overflow-wrap: anywhere; cursor: pointer;
}
:is(#review-new-item,[data-new-item-draft]) .new-item-chip[data-kind] > span { min-height: 36px; }
:is(#review-new-item,[data-new-item-draft]) .new-item-chip[data-kind]:has(input:focus-visible)::after {
 content: attr(title) / ""; position: absolute; z-index: 1; inset-block-start: calc(100% + 3px);
 inset-inline-start: 50%; transform: translateX(-50%); pointer-events: none;
 padding: 6px 10px; border: 1px solid #a0a0a0; white-space: nowrap;
 background: light-dark(#fff, #000); color: light-dark(#000, #fff); font: 13px/19px system-ui, sans-serif;
}
:is(#review-new-item,[data-new-item-draft]) .new-item-chip input:checked + span,
:is(#review-new-item,[data-new-item-draft]) button[type="submit"] {
 background: #2670c5; color: white; border-color: transparent;
}
:is(#review-new-item,[data-new-item-draft]) .new-item-chip svg { width: 16px; height: 16px; flex: none; }
:is(#review-new-item,[data-new-item-draft]) .new-item-chip[data-kind="scheduled"] { --item-icon: #4fd1d9; }
:is(#review-new-item,[data-new-item-draft]) .new-item-chip input:not(:checked) + span svg { color: var(--item-icon); }
:is(#review-new-item,[data-new-item-draft]) :is([data-recipients-status], [data-recipients-loading]) {
 margin: 0; color: var(--ink-2, #c3c2b7);
}
:is(#review-new-item,[data-new-item-draft]) [data-recipient-group] { display: flow-root; }
:is(#review-new-item,[data-new-item-draft]) [data-recipient-group] > legend { float: left; margin-right: 12px; }
:is(#review-new-item,[data-new-item-draft]) [data-owner-reason] {
 margin: 0 0 8px; font-size: 12px; line-height: 1.2; text-align: right; text-wrap: balance; overflow-wrap: anywhere;
 color: var(--ink-3, #9a988f);
}
:is(#review-new-item,[data-new-item-draft]) :is([data-recipients-status], [data-recipients-loading], [data-recipients]) {
 clear: both;
}
.new-item-route .route-steps {
 display: grid; gap: 8px;
 grid-template-columns: max-content 16px minmax(0, 1fr);
}
.new-item-route .route-steps strong { font-weight: 650; }
.new-item-route .route-steps small:not([hidden]) { display: block; color: var(--ink-3); font-size: 12px; }
.new-item-route .route-steps > svg { justify-self: center; width: 16px; height: 16px; margin-top: 3px; color: var(--ink-3); }
.new-item-route .route-assignment { position: relative; display: flex; align-items: baseline; flex-wrap: wrap; gap: 2px 9px; }
:is(#review-new-item,[data-new-item-draft]) [data-route-change]:not([hidden]) {
 display: inline-flex; align-items: center; gap: 5px; padding: 0; border: 0; background: none;
 color: var(--accent); font-size: 13px; text-decoration: underline; text-underline-offset: 2px;
}
.new-item-route [data-route-change] svg { width: 14px; height: 14px; transform: rotate(-90deg); }
.new-item-route [data-route-change][aria-expanded="true"] svg { transform: none; }
.new-item-mockup p { margin: 8px 0 0; font-size: 13px; color: var(--ink-2); }
.new-item-mockup:has(input[value="none"]:checked) p { display: none; }
:is(#review-new-item,[data-new-item-draft]) .route-assignees {
 position: absolute; z-index: 1; inset-inline-end: 0; inset-block-start: calc(100% + var(--assignee-gap, 6px));
 inline-size: min(14rem, 65vw);
 overflow: auto; overscroll-behavior: contain;
 padding: 4px; border: 1px solid var(--line); border-radius: 8px;
 background: var(--card); box-shadow: 0 8px 24px #0005;
}
:is(#review-new-item,[data-new-item-draft]) .route-assignees[data-above] {
 inset-block-start: auto; inset-block-end: calc(100% + var(--assignee-gap, 6px));
}
.new-item-route .route-assignee-option {
 display: flex; align-items: center; gap: 10px; min-height: 36px; padding: 6px 8px;
 border-radius: 4px; cursor: pointer; font-size: 14px; overflow-wrap: anywhere;
}
:is(#review-new-item,[data-new-item-draft]) [data-other-assignees] {
 width: 100%; min-height: 36px; padding: 6px 8px; border: 0; background: none;
 color: var(--ink); font-size: 14px; text-align: start;
}
.new-item-route .route-assignee-option:is(:hover, :focus-within) { background: var(--bg); }
:is(#review-new-item,[data-new-item-draft]) [data-other-assignees]:focus-visible { outline-offset: -2px; }
:is(#review-new-item,[data-new-item-draft]) .route-assignees:has([data-assignee-personnel]:not([hidden])) {
 inline-size: min(20rem, 65vw); padding: 8px;
}
:is(#review-new-item,[data-new-item-draft]) [data-assignee-personnel][hidden] { display: none; }
:is(#review-new-item,[data-new-item-draft]) [data-assignee-personnel] .new-item-chip {
 border: 1px solid var(--line); border-radius: 999px; padding: 7px 14px;
 background: transparent; color: var(--ink-2); font-size: 14px; overflow-wrap: anywhere;
}
:is(#review-new-item,[data-new-item-draft]) [data-assignee-personnel] .new-item-chip[aria-pressed="true"] {
 background: #2670c5; color: white; border-color: transparent;
}
.new-item-route .route-assignee-option:has(input:focus-visible) {
 outline: 2px solid var(--accent); outline-offset: -2px;
}
:is(#review-new-item,[data-new-item-draft]) .route-assignee-option :is(input:focus-visible, input:focus-visible + span) {
 outline: none;
}
.new-item-route .route-assignee-option input { flex: none; margin: 0; accent-color: var(--accent); }
.new-item-route .route-assignee-option span { min-width: 0; }
:is(#review-new-item,[data-new-item-draft]) [data-producer-hint] {
 align-self: center; margin-right: 4px; color: var(--ink-2); font-size: 13px;
}
:is(#review-new-item,[data-new-item-draft]) textarea {
 display: block; width: 100%; min-width: 0; margin: 0; padding: 10px 12px; resize: vertical;
 border: 1px solid var(--line, #34332f); border-radius: 8px;
 min-height: calc(3 * 1.45em + 22px);
 background: var(--bg, #121211); color: inherit; font: 16px/1.45 system-ui, sans-serif;
}
:is(#review-new-item,[data-new-item-draft]) textarea::placeholder { color: var(--ink-3, #9a988f); }
:is(#review-new-item,[data-new-item-draft])[data-page-bug] textarea { resize: none; }
:is(#review-new-item,[data-new-item-draft]) .new-item-page-capture:not([hidden]) { display: flex; align-items: center; gap: 9px; margin: 0; }
:is(#review-new-item,[data-new-item-draft]) .new-item-page-capture input { margin: 0; width: 16px; height: 16px; accent-color: var(--accent); }
:is(#review-new-item,[data-new-item-draft]) h2:focus { outline: none; }
:is(#review-new-item,[data-new-item-draft]) .sent-details h4 { margin: 0 0 11px; }
:is(#review-new-item,[data-new-item-draft]) [data-bug-page-state] { margin: 0 0 12px; padding: 0 0 12px; border-bottom: 1px solid var(--line); }
:is(#review-new-item,[data-new-item-draft]) [data-bug-page-state] dd { min-width: 0; overflow-wrap: anywhere; }
:is(#review-new-item,[data-new-item-draft]) [data-bug-page-state] .page-address {
 white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
:is(#review-new-item,[data-new-item-draft]) .sent-details p { margin: 8px 0 0; font-size: 13px; color: var(--ink-2); }
:is(#review-new-item,[data-new-item-draft]) .sent-details .new-item-page-capture { font-size: 14px; }
:is(#review-new-item,[data-new-item-draft]) .sent-details .new-item-previews { margin-top: 10px; }
:is(#review-new-item,[data-new-item-draft]) .new-item-evidence {
 background: #141413; color: #f0efec; border: 1px solid #34332f; border-radius: 8px;
 padding: 10px; font-size: 12px; min-width: 0; overflow-wrap: anywhere;
}
:is(#review-new-item,[data-new-item-draft]) .new-item-evidence h4 { font-size: inherit; margin: 0 0 4px; }
:is(#review-new-item,[data-new-item-draft]) .new-item-evidence-heading { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 0 8px; }
:is(#review-new-item,[data-new-item-draft]) .new-item-muted { color: #c3c2b7; }
:is(#review-new-item,[data-new-item-draft]) .new-item-cells {
 display: flex; flex-wrap: wrap; justify-content: space-between; gap: 6px 10px; margin: 7px 0 10px;
}
:is(#review-new-item,[data-new-item-draft]) .new-item-cells div { min-width: 0; max-width: 100%; }
:is(#review-new-item,[data-new-item-draft]) .new-item-cells dt { font-weight: 600; color: #c3c2b7; }
:is(#review-new-item,[data-new-item-draft]) .new-item-cells dd, :is(#review-new-item,[data-new-item-draft]) .new-item-tip dd { margin: 0; white-space: pre-wrap; }
:is(#review-new-item,[data-new-item-draft]) .new-item-memory { padding: 8px 0; border-block: 1px solid #34332f; margin-bottom: 8px; }
:is(#review-new-item,[data-new-item-draft]) .new-item-memory p { margin: 0; }
:is(#review-new-item,[data-new-item-draft]) .new-item-memory strong { font-size: 16px; }
:is(#review-new-item,[data-new-item-draft]) .new-item-cap { color: #ef7372; font-weight: 650; }
:is(#review-new-item,[data-new-item-draft]) .new-item-memory-bar { display: flex; height: 12px; margin: 6px 0; }
:is(#review-new-item,[data-new-item-draft]) .new-item-memory-bar span { min-width: 0; background: var(--segment); border-radius: 2px; }
:is(#review-new-item,[data-new-item-draft]) .new-item-memory-legend { display: flex; flex-wrap: wrap; gap: 3px 12px; color: #c3c2b7; }
:is(#review-new-item,[data-new-item-draft]) .new-item-memory-legend span::before {
 content: ''; display: inline-block; width: 7px; height: 7px; margin-right: 4px;
 border-radius: 2px; background: var(--segment);
}
:is(#review-new-item,[data-new-item-draft]) [data-tone="build"] { --segment: #3987e5; }
:is(#review-new-item,[data-new-item-draft]) [data-tone="free"] { --segment: #199e70; }
:is(#review-new-item,[data-new-item-draft]) [data-tone="tools"] { --segment: #c98500; }
:is(#review-new-item,[data-new-item-draft]) [data-tone="system"] { --segment: #9585e0; }
:is(#review-new-item,[data-new-item-draft]) [data-tone="other"] { --segment: #6c6b66; }
:is(#review-new-item,[data-new-item-draft]) .new-item-tip {
 background: #242422; color: #f0efec; border: 1px solid #34332f; border-radius: 8px;
 padding: 10px 12px; font-size: .85rem; line-height: 1.45;
}
:is(#review-new-item,[data-new-item-draft]) .new-item-tip dl { margin: 0; }
:is(#review-new-item,[data-new-item-draft]) .new-item-tip dl > div {
 display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 3fr); gap: 12px;
}
:is(#review-new-item,[data-new-item-draft]) .new-item-tip dd { text-align: right; font-variant-numeric: tabular-nums; }
:is(#review-new-item,[data-new-item-draft]) .new-item-tip p { margin: 3px 0; color: #c3c2b7; white-space: pre-wrap; }
:is(#review-new-item,[data-new-item-draft]) .new-item-tip h4 { font-weight: 700; }
:is(#review-new-item,[data-new-item-draft]) .capture-slot {
 position: relative; width: min(240px, 100%); height: 104px; margin-top: 10px;
 overflow: hidden; background: var(--card); border-radius: 7px; border: 1px solid var(--line);
}
:is(#review-new-item,[data-new-item-draft]) .capture-slot a, :is(#review-new-item,[data-new-item-draft]) [data-taking] { position: absolute; inset: 0; }
:is(#review-new-item,[data-new-item-draft]) .capture-slot img { display: block; width: 100%; height: 100%; object-fit: contain; }
:is(#review-new-item,[data-new-item-draft]) .capture-slot a span {
 position: absolute; right: 8px; bottom: 8px; padding: 4px 8px; font-size: 12px;
 border: 1px solid var(--line); border-radius: 5px; background: var(--bg); color: var(--ink);
}
:is(#review-new-item,[data-new-item-draft]) .capture-slot a:is(:hover, :focus-visible) span { border-color: var(--accent); }
:is(#review-new-item,[data-new-item-draft]) [data-taking]:not([hidden]) {
 display: flex; justify-content: center; align-items: center; gap: 9px; padding: 10px; color: var(--ink-2); font-size: 13px;
}
:is(#review-new-item,[data-new-item-draft]) .capture-spinner {
 width: 14px; height: 14px; border: 2px solid var(--line);
 border-top-color: var(--accent); border-right-color: var(--accent); border-radius: 50%;
}
:is(#review-new-item,[data-new-item-draft]) .new-item-previews:not([hidden]) { display: flex; flex-wrap: wrap; gap: 8px; }
:is(#review-new-item,[data-new-item-draft]) .new-item-preview { max-width: 100%; }
:is(#review-new-item,[data-new-item-draft]) .new-item-preview img {
 display: block; width: 145px; height: 80px; object-fit: contain;
 outline: 1px solid var(--line, #34332f); outline-offset: -1px; border-radius: 7px;
 background: var(--bg, #121211);
}
:is(#review-new-item,[data-new-item-draft]) footer { padding-block: 0 20px; }
:is(#review-new-item,[data-new-item-draft]) footer > div:not([hidden]) {
 display: flex; justify-content: flex-end; gap: 8px; border-top: 1px solid var(--line, #34332f);
 padding-top: 14px;
}
:is(#review-new-item,[data-new-item-draft]) [data-replace-capture]:not([hidden]) { display: flex; gap: 8px; flex-wrap: wrap; }
:is(#review-new-item,[data-new-item-draft]) [data-send-controls] { flex-wrap: wrap; }
:is(#review-new-item,[data-new-item-draft]) footer button, :is(#review-new-item,[data-new-item-draft]) [data-replace-capture] button {
 min-height: 38px; padding: 6px 14px; border: 1px solid var(--ink-3, #9a988f); border-radius: 8px;
 background: transparent; color: inherit;
}
:is(#review-new-item,[data-new-item-draft]) [data-send-disabled] { margin: 0 0 8px; color: var(--ink-2); }
:is(#review-new-item,[data-new-item-draft]) .new-item-error { color: var(--error, #ef7372); margin: 0 0 8px; overflow-wrap: anywhere; }
:is(#review-new-item,[data-new-item-draft]) [data-saved-confirmation] { margin: 0 0 12px; white-space: pre-line; }
@media (max-width: 480px) {
 :is(#review-new-item,[data-new-item-draft]) footer { padding-bottom: 14px; }
 :is(#review-new-item,[data-new-item-draft]) .new-item-body { gap: 14px; }
}
''' + "".join(f':is(#review-new-item,[data-new-item-draft]) .new-item-chip[data-kind="{kind}"] {{ --item-icon: {color}; }}\n'
          for kind, (_, color) in page_frame.ITEM_TYPE_STYLES.items() if kind != "task")


SCRIPT = page_frame.ACTION_STATUS_SCRIPT + r'''(() => {
 const endpoint = __NEW_ITEM_ENDPOINT__;
 const studioEndpoint = __STUDIO_ENDPOINT__;
 const limits = __LIMITS__;
 const original = document.querySelector('#review-new-item');
 const template = original.cloneNode(true);
 const drafts = [];
 const listSendKey = 'console.list.pending-send';
 const listDraftPrefix = listSendKey + '.';
 const listStatePrefix = listDraftPrefix + 'state.';
 const browserDraftId = /^(?:r6|s1)-[0-9a-f]{32}$/;
 const editKey = source => 'console.new-item.edit.' + source;
 function storedEdit(source) {
  try {
   return JSON.parse(sessionStorage.getItem(editKey(source)));
  } catch (_) { return null; }
 }
 const submittedKey = 'console.new-item.submitted';
 const submittedPrefix = submittedKey + '.';
 const reportDraftPrefix = source => 'console.report.pending-send.' + source + '.';
 const isReportKind = kind => kind === 'bug' || kind === 'enhancement' || kind === 'feature';
 let nextDraft = 0;
 // The frames of one tab share the stored drafts. Each live Send has its ID here, so no other frame sends it again.
 let liveSends = new Set();
 try { liveSends = window.top.newItemLiveSends ||= new window.top.Set(); } catch (_) {}

 function storedListDraft() {
  try {
   const legacy = sessionStorage.getItem(listSendKey);
   if (legacy !== null) {
    try {
     const draft = browserDraftId.test(legacy) ? {id: legacy, recipient: null} : JSON.parse(legacy);
     if (typeof draft?.id === 'string' && browserDraftId.test(draft.id)) {
      const key = listDraftPrefix + draft.id;
      if (sessionStorage.getItem(key) === null) {
       const recipient = draft.assignee ? JSON.stringify({recipient: draft.recipient || null, assignee: draft.assignee})
                                        : draft.recipient || '';
       sessionStorage.setItem(key, recipient);
       if (typeof draft.awaitingSend === 'boolean')
        sessionStorage.setItem(listStatePrefix + draft.id, String(draft.awaitingSend));
      }
     }
    } catch (_) {}
    sessionStorage.removeItem(listSendKey);
   }
   for (let index = 0; index < sessionStorage.length; index++) {
    const key = sessionStorage.key(index);
    if (!key.startsWith(listDraftPrefix)) continue;
    const id = key.slice(listDraftPrefix.length);
    if (!browserDraftId.test(id) || drafts.some(draft => draft.id === id)) continue;
    const state = sessionStorage.getItem(listStatePrefix + id);
    const stored = sessionStorage.getItem(key) || '';
    const route = stored.startsWith('{') ? JSON.parse(stored) : {recipient: stored || null};
    return {id, ...route, awaitingSend: state === null ? undefined : state === 'true'};
   }
  } catch (_) {}
  return null;
 }

 function storedReportDraft(source) {
  try {
   const prefix = reportDraftPrefix(source);
   for (let index = 0; index < sessionStorage.length; index++) {
    const key = sessionStorage.key(index);
    if (!key?.startsWith(prefix)) continue;
    const id = key.slice(prefix.length);
    if (!id.startsWith('r6-') || !browserDraftId.test(id) || drafts.some(draft => draft.id === id)) continue;
    const item = JSON.parse(sessionStorage.getItem(key));
    if (isReportKind(item?.kind)) return {id, kind: item.kind, recipient: item.recipient || null};
   }
  } catch (_) {}
  return null;
 }

 function node(tag, text = '', css = '') {
  const element = document.createElement(tag);
  element.textContent = text;
  if (css) element.className = css;
  return element;
 }

 function radioChoice(name, choice, selected, className) {
  const label = node('label', '', className), input = node('input');
  input.type = 'radio';
  input.name = name;
  input.value = choice.id;
  input.checked = choice.id === selected;
  const face = node('span', choice.label || choice.name);
  face.setAttribute('data-button-face', '');
  label.append(input, face);
  return label;
 }

 function assignmentChoices(data) {
  return [...new Map([...data.recipients, ...data.assignees].map(choice => [choice.id, choice])).values()];
 }

 function bindAssignee(dialog, body, choose) {
  const route = dialog.querySelector('[data-route]'), changeAssignee = dialog.querySelector('[data-route-change]');
  let assignees, pageAssignee;
  const routeAssignee = route.querySelector('[data-route-assignee]');
  const routeAssigned = route.querySelector('[data-route-assigned]');
  const assigneeGroup = route.querySelector('[data-assignees]');
  const assigneeMenu = assigneeGroup.querySelector('[data-assignee-menu]');
  const otherAssignees = assigneeMenu.querySelector('[data-other-assignees]');
  const personnel = assigneeGroup.querySelector('[data-assignee-personnel]');
  const assignment = changeAssignee.parentElement;
  const assigneeMenuResize = new ResizeObserver(placeAssigneeChoices);
  changeAssignee.setAttribute('aria-controls', assigneeGroup.id);

  function setChoices(people, pageRole, selectedAssignee) {
   assignees = people;
   pageAssignee = pageRole?.id || '';
   const choices = assignees ? [{id:'', name:'None'}] : [];
   if (pageRole) choices.push(pageRole);
   assigneeMenu.replaceChildren(...choices.map(choice =>
    radioChoice('assignee_id', choice, selectedAssignee ?? '', 'route-assignee-option')), otherAssignees);
  }

  function placeAssigneeChoices() {
   if (assigneeGroup.hidden) return;
   const anchor = assignment.getBoundingClientRect(), bounds = body.getBoundingClientRect(), gap = 6;
   const top = bounds.top + gap, bottom = bounds.bottom - gap;
   const aboveEdge = Math.min(anchor.top - gap, bottom), belowEdge = Math.max(anchor.bottom + gap, top);
   const above = Math.max(0, aboveEdge - top), below = Math.max(0, bottom - belowEdge);
   const scrollTop = assigneeGroup.scrollTop;
   assigneeGroup.style.maxBlockSize = '';
   const preferred = assigneeGroup.getBoundingClientRect().height;
   const opensAbove = below < preferred && above > below;
   assigneeGroup.toggleAttribute('data-above', opensAbove);
   assigneeGroup.style.setProperty('--assignee-gap', `${opensAbove ? anchor.top - aboveEdge : belowEdge - anchor.bottom}px`);
   assigneeGroup.style.maxBlockSize = `${opensAbove ? above : below}px`;
   assigneeGroup.scrollTop = scrollTop;
   if (!personnel.hidden) {
    const focused = document.activeElement;
    const chip = personnel.contains(focused) ? focused : personnel.querySelector('button[aria-pressed="true"]');
    if (chip) revealAssigneeChoice(chip);
   }
  }

  function showAssigneeChoices(open) {
   if (open === !assigneeGroup.hidden) return;
   changeAssignee.setAttribute('aria-expanded', String(open));
   assigneeGroup.hidden = !open;
   if (open) {
    placeAssigneeChoices();
    assigneeMenuResize.observe(body);
    assigneeMenuResize.observe(assignment);
   } else {
    assigneeMenuResize.disconnect();
    personnel.hidden = true;
    assigneeMenu.hidden = false;
   }
  }

  function revealAssigneeChoice(choice) {
   const top = assigneeGroup.getBoundingClientRect().top + assigneeGroup.clientTop;
   const bottom = top + assigneeGroup.clientHeight;
   const row = choice.getBoundingClientRect();
   if (row.bottom > bottom) assigneeGroup.scrollTop += Math.ceil(row.bottom - bottom);
   else if (row.top < top) assigneeGroup.scrollTop += Math.floor(row.top - top);
  }

  function showStudioPersonnel() {
   const alphabetical = new Intl.Collator(undefined, {sensitivity: 'base'});
   const ordered = [...assignees].sort((a, b) => alphabetical.compare(a.name, b.name));
   const chips = ordered.map(choice => {
    const chip = node('button', choice.label || choice.name, 'new-item-chip');
    chip.type = 'button';
    chip.value = choice.id;
    chip.setAttribute('aria-pressed', String(choice.id === pageAssignee));
    return chip;
   });
   personnel.replaceChildren(...chips);
   personnel.hidden = false;
   const firstFocus = chips.find(chip => chip.value === pageAssignee) || chips[0];
   firstFocus.focus({preventScroll: true});
   assigneeMenu.hidden = true;
   assigneeGroup.scrollTop = 0;
   placeAssigneeChoices();
  }

  function closeAssigneeChoices() {
   showAssigneeChoices(false);
   changeAssignee.focus({preventScroll: true});
  }

  function showRoute(producer, selectedAssignee, task) {
   route.hidden = !assignees;
   if (route.hidden) return;
   for (const input of assigneeMenu.querySelectorAll('input'))
    input.checked = input.value === (selectedAssignee ?? '');
   const assignee = assignees.find(choice => choice.id === selectedAssignee);
   const subject = producer?.label || producer?.name || 'The producer';
   // List 1114: the owner of a Task does it, so a Task has no "assigns it" step.
   routeAssignee.textContent = assignee?.label || assignee?.name || (task ? subject : subject + ' assigns it');
   routeAssigned.textContent = task ? 'does it' : 'assigned';
   routeAssigned.hidden = !assignee && !task;
   changeAssignee.hidden = !producer || !assignees.length;
   if (changeAssignee.hidden) showAssigneeChoices(false);
  }

  body.addEventListener('scroll', placeAssigneeChoices);
  assignment.addEventListener('mousedown', event => {
   if (!assigneeGroup.hidden && event.button === 0 &&
       (changeAssignee.contains(event.target) || event.target.closest('label.route-assignee-option') &&
        !event.target.matches('input'))) event.preventDefault();
  });
  changeAssignee.addEventListener('click', () => {
   if (!assigneeGroup.hidden) {
    closeAssigneeChoices();
    return;
   }
   showAssigneeChoices(true);
   const selected = assigneeMenu.querySelector('input:checked');
   assigneeGroup.scrollTop = 0;
   (selected || otherAssignees).focus({preventScroll: true});
   revealAssigneeChoice(selected ? selected.labels[0] : otherAssignees);
  });
  otherAssignees.addEventListener('click', showStudioPersonnel);
  personnel.addEventListener('click', event => {
   const chip = event.target.closest('button');
   if (!chip) return;
   closeAssigneeChoices();
   choose(chip.value);
  });
  assigneeGroup.addEventListener('focusout', event => {
   if (!assigneeGroup.contains(event.relatedTarget)) showAssigneeChoices(false);
  });
  assigneeGroup.addEventListener('click', event => {
   if (event.target.matches('input')) closeAssigneeChoices();
  });
  assigneeGroup.addEventListener('keydown', event => {
   if (event.key !== 'Enter' || !event.target.matches('input[name="assignee_id"]')) return;
   event.preventDefault();
   event.target.click();
  });
  dialog.addEventListener('keydown', event => {
   if (event.key !== 'Escape' || assigneeGroup.hidden) return;
   event.preventDefault();
   event.stopPropagation();
   closeAssigneeChoices();
  });
  dialog.addEventListener('click', event => {
   if (!assigneeGroup.hidden && !changeAssignee.contains(event.target) && !assigneeGroup.contains(event.target))
    showAssigneeChoices(false);
  });
  return {setChoices, showRoute, showAssigneeChoices, closeAssigneeChoices};
 }

 let taskRouteNumber = 0;
 window.bindTaskAssignment = (panel, data) => {
  const route = template.querySelector('[data-route]').cloneNode(true);
  const box = panel.querySelector('[data-task-assignment]');
  const id = 'task-' + ++taskRouteNumber;
  route.querySelector('h3').id = 'route-' + id;
  route.setAttribute('aria-labelledby', 'route-' + id);
  route.querySelector('[data-assignees]').id = 'assignees-' + id;
  box.prepend(route);
  const people = assignmentChoices(data);
  const producer = data.recipients.find(person => person.id === data.producer.id) || data.producer;
  const owner = people.find(person => person.id === data.owner);
  const picker = bindAssignee(box, panel, choose);
  function choose(value) {
   box.dataset.assignee = value || producer.id;
   picker.showRoute(producer, value, true);
  }
  picker.setChoices(people, owner, data.owner);
  route.addEventListener('change', event => choose(event.target.value));
  choose(data.owner);
  if (!owner) route.querySelector('[data-route-assignee]').textContent = data.ownerName;
  return picker;
 };

function bindDraft(dialog, fresh = false) {
 const syncNewItemOpen = trackDialogRoot(dialog, 'data-new-item-open');
 function showDialog() {
  dialog.showModal();
  syncNewItemOpen();
 }
 const heading = dialog.querySelector('h2');
 heading.tabIndex = -1;
 const form = dialog.querySelector('form'), body = dialog.querySelector('.new-item-body');
 const recipientChips = dialog.querySelector('[data-recipients]');
 const recipientStatus = dialog.querySelector('[data-recipients-status]');
 const recipientLoading = dialog.querySelector('[data-recipients-loading]');
 const recipientGroup = dialog.querySelector('[data-recipient-group]');
 const ownerReason = dialog.querySelector('[data-owner-reason]');
 const ownerReasonText = ownerReason.querySelector('span');
 const route = dialog.querySelector('[data-route]'), changeAssignee = dialog.querySelector('[data-route-change]');
 const mockup = dialog.querySelector('[data-mockup]');
 const picker = bindAssignee(dialog, body, value => {
  selectedAssignee = value;
  storeListDraft();
  editDraft();
 });
 const {showAssigneeChoices} = picker;
 const words = form.elements.words, previews = dialog.querySelector('[data-previews]');
 const wordsPlaceholder = words.placeholder;
 const includePage = form.elements.include_page, sentDetails = dialog.querySelector('[data-sent-details]');
 const bugStateBox = dialog.querySelector('[data-bug-page-state]');
 const evidenceBox = sentDetails.querySelector('[data-evidence]');
 const slot = dialog.querySelector('[data-capture-slot]'), shot = slot.querySelector('[data-shot]');
 const preview = shot.querySelector('img'), taking = slot.querySelector('[data-taking]');
 const fallback = sentDetails.querySelector('[data-fallback]');
 const fallbackText = fallback.textContent;
 const expired = sentDetails.querySelector('[data-capture-expired]');
 const replaceCapture = sentDetails.querySelector('[data-replace-capture]');
 const renewButton = replaceCapture.querySelector('[data-renew-capture]');
 const omitButton = replaceCapture.querySelector('[data-omit-capture]');
 const laterButton = dialog.querySelector('[data-later-draft]');
 const send = dialog.querySelector('[type="submit"]'), error = dialog.querySelector('.new-item-error');
 const schedulePanel = dialog.querySelector('[data-schedule]');
 let schedule;
 function scheduleEditor() {
  if (!schedule) {
   schedule = scheduleControls.bindNew(schedulePanel, limits.schedule, editDraft);
   schedule.restore();
  }
  return schedule;
 }

 const kindInputs = [...form.querySelectorAll('input[name="kind"]')];
 const sendNotice = dialog.querySelector('[data-send-disabled]');
 const confirmation = dialog.querySelector('[data-saved-confirmation]'), done = dialog.querySelector('[data-done]');
 const closeButton = dialog.querySelector('[data-close]'), cancelButton = dialog.querySelector('[data-cancel]');
 const sendControls = dialog.querySelector('[data-send-controls]'), savedControls = done.parentElement;
 const producerHint = dialog.querySelector('[data-producer-hint]');
 const fields = [...form.querySelectorAll('fieldset'), changeAssignee, words, includePage, closeButton, cancelButton];
 let launcher, opening, token, recipients, images = [], sending = false;
 let draftId, keepDraft = false, ownerPage = '', launcherPage = '', rowRecipientPage = '';
 const isListPage = (page = ownerPage) => page === 'studio' || page === 'list';
 const newItemEndpoint = (page = ownerPage) => isListPage(page) ? studioEndpoint : endpoint;
 // Null means the user must choose again. An empty string means the page has no default.
 let selectedRecipient = '';
 let pageOwner = '';
 let assignees, selectedAssignee = null, pageAssignee = '';
 let captureSession, pageContext, savedItem;
 let awaitingEarlierSend = false, awaitingNativeRecovery = false, submittedDraft;
 let separateFromNativeDraft = false, nativeListEdit, separateListEdit;
 let submittedStorageKey, imageKey;
 // A Send without a clear answer goes again by itself until the server answers it.
 const resend = {active: false, waits: 0, timer: 0};
 let pageCapture = {status: 'unavailable'};

 let source = '', evidence = {kind: 'none'}, tipPreview = null;

 function captionAndValue(label, value) {
  const row = node('div');
  row.append(node('dt', label), node('dd', value));
  return row;
 }

 function showEvidence() {
  evidenceBox.replaceChildren();
  evidenceBox.hidden = evidence.kind !== 'build-step';
  if (evidenceBox.hidden) return;
  const heading = node('div', '', 'new-item-evidence-heading');
  heading.append(node('h4', evidence.title), node('span', evidence.owner, 'new-item-muted'));
  const cells = node('dl', '', 'new-item-cells');
  for (const cell of evidence.cells) cells.append(captionAndValue(cell.label, cell.value));

  const memory = node('div', '', 'new-item-memory');
  memory.append(node('h4', 'Overall memory'));
  const figures = node('div', '', 'new-item-evidence-heading'), free = node('p');
  free.append(node('strong', evidence.memory.free_text || 'unavailable'), ' Free for the next step');
  figures.append(free, node('p', 'Queue cap ' + (evidence.memory.cap_text || 'unavailable'), 'new-item-cap'));
  memory.append(figures);
  const bar = node('div', '', 'new-item-memory-bar');
  bar.setAttribute('aria-hidden', 'true');
  const legend = node('div', '', 'new-item-memory-legend');
  for (const segment of evidence.memory.segments) {
   const section = node('span'), key = node('span', segment.label + ' ' + (segment.text || 'unavailable'));
   section.dataset.tone = key.dataset.tone = segment.tone;
   section.style.flexGrow = String(segment.gib);
   bar.append(section);
   legend.append(key);
  }
  if (legend.childElementCount) memory.append(bar, legend);

  if (tipPreview) {
   evidenceBox.append(heading, cells, memory, tipPreview);
   return;
  }
  const tip = node('div', '', 'new-item-tip'), tipHeading = node('div', '', 'new-item-evidence-heading');
  tipHeading.append(node('h4', evidence.tip_title), node('strong', evidence.tip_status));
  tip.append(tipHeading);
  let table = null;
  for (const entry of evidence.tip) {
   if (entry.kind === 'field') {
    if (!table) { table = node('dl'); tip.append(table); }
    table.append(captionAndValue(entry.label, entry.value));
   } else {
    table = null;
    tip.append(node('p', entry.text));
   }
  }
  evidenceBox.append(heading, cells, memory, tip);
 }

 function setError(reason) {
  showActionFailure(error, reason);
 }

 function isScheduled() {
  return form.elements.kind.value === 'scheduled';
 }

 function isRecovering() {
  return submittedDraft?.mode === 'retry' || submittedDraft?.mode === 'screenshot-expired';
 }

 function pendingPayload() {
  if (isRecovering()) return submittedDraft.payload;
 }

 function canEditSeparateListDraft() {
  const canResume = separateListEdit && !words.value && !images.length;
  return isListPage() && token && !savedItem && !submittedDraft &&
    !separateFromNativeDraft && (awaitingNativeRecovery || canResume);
 }

 // New item keeps its files outside the shared paste box.
 function submissionWords() {
  if (words.value.trim() || isScheduled()) return words.value;
  return images.some(({file}) => limits.types.includes(file.type) && file.size && file.size <= limits.imageBytes)
   ? 'Image:' : words.value;
 }

 function updateSend() {
  const recipient = recipientChips.querySelector('input:checked');
  const scheduled = isScheduled();
  const recovering = isRecovering();
  words.readOnly = recovering;
  includePage.disabled = sending || recovering;
  changeAssignee.disabled = sending || recovering;
  if (changeAssignee.disabled) showAssigneeChoices(false);
  for (const button of previews.querySelectorAll('button')) button.disabled = sending || recovering;
  for (const fieldset of form.querySelectorAll('fieldset')) fieldset.disabled = sending || recovering;
  send.textContent = sending ? 'Sending…' : recovering ? 'Retry' : 'Send';
  laterButton.hidden = !canEditSeparateListDraft();
  laterButton.disabled = sending;
  sentDetails.hidden = scheduled;
  mockup.hidden = !isReportKind(form.elements.kind.value);
  schedulePanel.hidden = !scheduled || (recovering && !pendingPayload().start);
  const invalidSchedule = !schedulePanel.hidden && !recovering && !scheduleEditor().valid();
  words.placeholder = scheduled ? 'Type the instruction.' : wordsPlaceholder;
  for (const input of kindInputs) {
   input.disabled = sending || recovering || !!savedItem ||
     (input.value === 'scheduled' && awaitingEarlierSend);
  }
  send.disabled = invalidSchedule || !!savedItem || sending || !token || submittedDraft?.mode === 'screenshot-expired' ||
    (scheduled && awaitingEarlierSend && !recovering) ||
    (!pendingPayload() && (!recipient || !submissionWords().trim()));
  renewButton.disabled = sending || !token || !canCapturePage();
  omitButton.disabled = sending || !token;
  producerHint.hidden = !assignees || !token || !!recipient || !!pendingPayload();
  if (producerHint.hidden) send.removeAttribute('aria-describedby');
  else send.setAttribute('aria-describedby', producerHint.id);
 }

 function showRoute() {
  picker.showRoute(recipients?.find(choice => choice.id === selectedRecipient), selectedAssignee,
                   form.elements.kind.value === 'task');
 }

 function showRecipients() {
  if (!recipients) return;
  const proposal = form.elements.kind.value === 'proposal';
  const available = recipients.filter(recipient => !proposal || recipient.proposal);
  if (selectedRecipient && !available.some(recipient => recipient.id === selectedRecipient)) {
   if (isRecovering() && selectedRecipient === submittedDraft.payload.recipient_id) {
    available.push({id: selectedRecipient, name: submittedDraft?.recipientName || selectedRecipient});
   } else {
    selectedRecipient = null;
    storeListDraft();
   }
  }
  recipientChips.replaceChildren();
  for (const recipient of available)
   recipientChips.append(radioChoice('recipient_id', recipient, selectedRecipient, 'new-item-chip'));
  showActionFailure(recipientStatus, selectedRecipient === null
   ? (assignees ? 'The producer you chose is unavailable.' : 'The recipient you chose is not available. Choose a recipient.')
   : available.length ? '' : (assignees ? 'No producers are available.' : 'No recipients are available.'));
  showOwnerReason();
 }

 function showOwnerReason() {
  const shown = !!pageOwner && selectedRecipient === pageOwner && !!ownerReasonText.textContent
   && !!recipientChips.querySelector('input:checked');
  ownerReason.hidden = !shown;
  if (shown) recipientGroup.setAttribute('aria-describedby', ownerReasonText.id);
  else recipientGroup.removeAttribute('aria-describedby');
 }

 function editDraft(event) {
  if (sending || isRecovering()) return;
  if (event?.target.name === 'kind') {
   discardCapture();
   if (!awaitingNativeRecovery) {
    if (!awaitingEarlierSend) forgetListDraft();
    draftId = undefined;
   }
   ensureDraftId();
   showRecipients();
   showBugPage();
   storeListDraft();
   startCapture();
  }
  if (event?.target.name === 'recipient_id') {
   selectedRecipient = event.target.value;
   storeListDraft();
   recipientStatus.hidden = true;
   showOwnerReason();
  }
  if (event?.target.name === 'assignee_id') {
   selectedAssignee = event.target.value || null;
   storeListDraft();
  }
  if (event?.target === includePage && !pendingPayload()) startCapture();
  showRoute();
  showSentDetails();
  setError('');
  updateSend();
  saveEdit();
 }

 function removeImage(image) {
  const next = image.row.nextElementSibling || image.row.previousElementSibling;
  images = images.filter(entry => entry !== image);
  URL.revokeObjectURL(image.url);
  image.row.remove();
  saveImages();
  previews.hidden = images.length === 0;
  (next?.querySelector('button') || words).focus();
  editDraft();
 }

 words.addEventListener('paste', event => {
  if (sending || isScheduled() || isRecovering()) return;
  const files = [...(event.clipboardData?.files || [])].filter(file => file.type.startsWith('image/'));
  if (!files.length) return;
  event.preventDefault();
  addImagePreviews(files);
  saveImages();
  editDraft();
 });

 function addImagePreviews(files) {
  for (const file of files) {
   const row = node('div', '', 'new-item-preview paste-image-preview'), photo = node('img');
   const url = URL.createObjectURL(file);
   photo.src = url;
   photo.alt = 'Pasted image';
   const remove = node('button', '×', 'paste-image-remove');
   remove.type = 'button';
   remove.setAttribute('aria-label', 'Remove pasted image');
   // The picture of a waiting New item can arrive after the page locked its fields.
   remove.disabled = sending || Boolean(submittedDraft);
   const image = {file, row, url};
   remove.addEventListener('click', () => removeImage(image));
   row.append(photo, remove);
   images.push(image);
   previews.append(row);
  }
  previews.hidden = !images.length;
 }

 function pastedData(file, signal) {
  return new Promise((resolve, reject) => {
   signal?.throwIfAborted();
   const reader = new FileReader();
   const abort = () => {
    reader.abort();
    reject(signal.reason);
   };
   signal?.addEventListener('abort', abort, {once: true});
   reader.addEventListener('loadend', () => signal?.removeEventListener('abort', abort), {once: true});
   reader.addEventListener('load', () => resolve({
    media_type: file.type, base64_data: reader.result.split(',', 2)[1]
   }));
   reader.addEventListener('error', () => reject(new Error('Could not read a pasted image.')));
   reader.readAsDataURL(file);
  });
 }

 function filingLabel(data, text) {
  if (Number.isInteger(data.list_number) && data.list_number > 0) return 'List item ' + data.list_number;
  if (/^L[1-9][0-9]*$/.test(data.id)) return 'List item ' + data.id.slice(1);
  const title = data.title || text.trim().split(/[\r\n]/, 1)[0];
  return '“' + clip(title, 120) + '”';
 }

 function listFilingSkipped(data) {
  // A receipt with a version and no List number confirms only the record save.
  return typeof data.version === 'string' && (!Number.isInteger(data.list_number) || data.list_number < 1);
 }

 async function responseData(response, fallback) {
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
   const failure = new Error(data?.error || data?.reason || fallback);
   // The server keeps a held result for a limited time and then answers 404. The save is not known then.
   failure.definiteRefusal = response.status >= 400 && response.status < 500 && response.status !== 404 &&
     data?.code !== 'draft_pending';
   failure.retried = saveOutbox.wasRetried(response);
   failure.staleToken = response.status === 403 && data?.code === 'stale_token';
   failure.screenshotExpired = response.status === 409 && data?.code === 'screenshot_expired';
   if (response.status === 409 && data?.code === 'already_filed' &&
       typeof data.id === 'string' && /^[QPIL][1-9][0-9]*$/.test(data.id)) {
    failure.filed = data;
    failure.filedLabel = filingLabel(data, submittedDraft?.payload.words ?? words.value);
    failure.listFilingSkipped = listFilingSkipped(data);
   }
   throw failure;
  }
  return data;
 }

 async function loadOptions(signal, page = rowRecipientPage || ownerPage) {
  const route = newItemEndpoint();
  const path = page ? route + '?' + new URLSearchParams({page}) : route;
  const response = await fetch(path, {cache: 'no-store', signal, headers: {'X-New-Item-Route': 'producer'}});
  const data = await responseData(response, 'Could not load recipients.');
  if (!Array.isArray(data.recipients) || typeof data.token !== 'string' || (!data.token && !data.send_disabled)) {
   throw new Error('Could not load recipients.');
  }
  return data;
 }

 async function draftIsFiled(id, signal) {
  if (!id) return false;
  try {
   const path = newItemEndpoint() + '?' + new URLSearchParams({request_id: id});
   const deadline = AbortSignal.timeout(limits.requestTimeoutSeconds * 1000);
   const response = await fetch(path, {cache: 'no-store', signal: AbortSignal.any([signal, deadline]),
                                       headers: {'X-New-Item-Route': 'producer'}});
   return response.ok && (await response.json())?.filed === true;
  } catch (_) {
   return false;
  }
 }

 function setOptions(data, newDraft = false) {
  token = data.token;
  sendNotice.textContent = data.send_disabled || '';
  sendNotice.hidden = !data.send_disabled;
  includePage.closest('label').hidden = !pageContext || !sendNotice.hidden;
  if (data.zone) {
   limits.schedule.zone = data.zone;
   if (!isRecovering()) schedule?.setZone(data.zone);
  }
  recipients = data.recipients;
  assignees = ownerPage && Array.isArray(data.assignees) ? assignmentChoices(data) : null;
  const pageRole = assignees?.find(choice => choice.id === data.page_assignee);
  pageAssignee = pageRole?.id || '';
  pageOwner = data.page_owner || '';
  ownerReasonText.textContent = (rowRecipientPage ? data.row_recipient_reason : data.page_owner_reason) || '';
  if (newDraft) {
   selectedRecipient = pageOwner;
   selectedAssignee = pageAssignee || null;
  }
  if (assignees && selectedAssignee !== null && !assignees.some(choice => choice.id === selectedAssignee))
   selectedAssignee = null;
  picker.setChoices(assignees, pageRole, selectedAssignee);
  showRecipients();
  showRoute();
  updateSend();
 }

 function studioReceiptUrl(item) {
  return typeof item?.list_url === 'string' &&
   item.list_url.startsWith(''' + json.dumps(page_frame.STUDIO_PAGE_PATH + "#") + r''')
   ? __STUDIO_PLACE__ + encodeURIComponent(item.list_url) : '';
 }

 function listFilingReceipt(item) {
  if (/^L[1-9][0-9]*$/.test(item.id)) {
   return [item.receipt || 'Saved List item ' + item.id.slice(1) + '.',
           ...(Array.isArray(item.readback) ? item.readback : []), item.notice_warning].filter(Boolean).join('\n');
  }
  const {list_number: number, list_owner: owner, list_producer: producer} = item;
  if (!Number.isInteger(number) || number < 1) return '';
  const label = 'List item ' + number + '.';
  const url = studioReceiptUrl(item);
  const message = typeof owner === 'string' && typeof producer === 'string'
   ? label + ' Owner ' + owner + '. Producer ' + producer + '.' : label;
  if (url) {
   let host = document;
   try { host = window.top.document; } catch (_) {}
   const earlier = new Set(host.querySelectorAll('[data-report-receipt]'));
   // The send handler writes the toast before the microtask runs.
   queueMicrotask(() => {
    const toast = [...host.querySelectorAll('[data-report-receipt]')].find(entry =>
     !earlier.has(entry) && entry.querySelector('span')?.textContent.endsWith(message));
    const text = toast?.querySelector('span');
    const start = text?.textContent.indexOf(message) ?? -1;
    if (start < 0) return;
    const link = host.createElement('a');
    link.href = url;
    link.target = '_top';
    link.textContent = label;
    text.replaceChildren(text.textContent.slice(0, start), link, text.textContent.slice(start + label.length));
   });
  }
  return message;
 }

 async function post(payload, {keepalive = false, hold = false, receiver, signal, holdRequestId, allowUndo, buttonName} = {}) {
  const options = {method: 'POST', headers: {'Content-Type': 'application/json'},
                   body: JSON.stringify(payload), keepalive, signal};
  const route = newItemEndpoint();
  // A preview has no words. Its refusal selects the page data fallback.
  if (payload.page_capture || payload.discard_capture) return responseData(await fetch(route, options), 'The screenshot is unavailable.');
  const response = await heldFetch(route, {...options, holdRequestId, allowUndo: hold && allowUndo !== false,
   onStored: stored => { if (stored && !resend.active && dialog.open) hideDialog(); }, closedStatus: confirmation,
   itemName: payload.words?.split(/\r?\n/, 1)[0] || document.title, buttonName,
   filedReceipt: hold ? listFilingReceipt : undefined, requestTimeoutSeconds: limits.requestTimeoutSeconds}, receiver);
  return responseData(response, 'Could not send this item.');
 }

 function clip(value, length = 240) {
  return value.trim().match(new RegExp('^.{0,' + length + '}', 'su'))[0];
 }

 function visible(element) {
  return !element.closest('dialog,[aria-hidden=true]') && element.getClientRects().length &&
         getComputedStyle(element).visibility === 'visible';
 }

 function visiblePageData() {
  const main = document.querySelector('main') || document.body;
  const text = element => clip(element.innerText || '');
  const title = clip(main.querySelector('h1')?.textContent || document.title || ownerPage);
  const data = {kind: 'page-data', title, rows: [], sections: []};
  const encoder = new TextEncoder();
  const size = value => encoder.encode(JSON.stringify(value)).length;
  let bytes = size(data);
  function append(entries, entry) {
   const added = size(entry) + Number(entries.length > 0);
   if (bytes + added > limits.pageDataBytes) return false;
   entries.push(entry);
   bytes += added;
   return true;
  }
  function addSection(label, columns, rows) {
   if (!columns.some(Boolean) || data.sections.length >= limits.pageSections) return;
   const section = {label: label || title, columns, rows: []};
   const before = bytes;
   if (!append(data.sections, section)) return;
   for (const values of rows) {
    const row = values.slice(0, 16).map(value => clip(value));
    if (!row.some(Boolean)) continue;
    if (!append(section.rows, row) || section.rows.length === limits.sectionRows) break;
   }
   if (!section.rows.length) {
    data.sections.pop();
    bytes = before;
   }
  }
  if (ownerPage === 'builds') {
   const memory = function* () {
    for (const row of main.querySelectorAll('.legend .row[data-tip]')) {
     if (visible(row)) yield [text(row.querySelector('.name') || row), text(row.querySelector('.v') || row)];
    }
   };
   addSection('Build memory', ['Name', 'Value'], memory());
  }
  for (const element of main.querySelectorAll('table,dl')) {
   if (!visible(element)) continue;
   const heading = element.closest('section,article,details')?.querySelector('h2,h3,summary');
   const label = clip(element.caption?.innerText || element.getAttribute('aria-label') || heading?.innerText || '');
   if (element.pageData) {
    const {columns, rows} = element.pageData();
    addSection(label, columns, rows);
   } else if (element.matches('table')) {
    const header = element.tHead?.rows[0] || element.rows[0];
    if (!header) continue;
    const columns = [...header.cells].slice(0, 16).map(cell => cell.tagName === 'TH' && visible(cell) ? text(cell) : '');
    const rows = function* () {
     for (const row of element.rows) {
      if (row === header || row.closest('thead') || row.matches('[data-detail]') || !visible(row)) continue;
      yield columns.map((column, at) => column && row.cells[at] ? text(row.cells[at]) : '');
     }
    };
    addSection(label, columns, rows());
   } else {
    const rows = function* () {
     for (const term of element.querySelectorAll('dt')) {
      const value = term.nextElementSibling;
      if (visible(term) && value?.matches('dd') && visible(value)) yield [text(term), text(value)];
     }
    };
    addSection(label, ['Name', 'Value'], rows());
   }
  }
  for (const element of main.querySelectorAll('h2,h3,p,dl,tr')) {
   if (!visible(element)) continue;
   const cells = element.matches('tr,dl') ? [...element.children].slice(0, 16).map(text) : [text(element)];
   if (!cells.some(Boolean)) continue;
   if (!append(data.rows, cells) || data.rows.length === limits.pageRows) break;
  }
  if (!data.sections.length) delete data.sections;
  return data;
 }

 function viewport(view = window) {
  const theme = view.document.documentElement.dataset.theme;
  const dark = theme ? theme !== 'light' : view.matchMedia('(prefers-color-scheme: dark)').matches;
  return {width: view.innerWidth, height: view.innerHeight, dark};
 }

 function copyLiveDocument(doc, depth = 0, focused = doc.activeElement) {
  const view = doc.defaultView, root = doc.documentElement;
  const copy = root.cloneNode(true);
  copy.dataset.captureDocumentPath = view.location.pathname;
  const originals = root.querySelectorAll('*'), copies = copy.querySelectorAll('*');
  const windows = view.pageCaptureWindows?.() ?? [...root.querySelectorAll('dialog:modal')];
  function imagePixels(image) {
   const canvas = doc.createElement('canvas');
   canvas.width = image.naturalWidth;
   canvas.height = image.naturalHeight;
   canvas.getContext('2d').drawImage(image, 0, 0);
   return canvas.toDataURL();
  }
  function storeScroll(element, duplicate) {
   if (element.scrollLeft || element.scrollTop) {
    duplicate.setAttribute('data-capture-scroll', element.scrollLeft + ' ' + element.scrollTop);
   }
  }
  if (view.scrollX || view.scrollY) copy.setAttribute('data-capture-scroll', view.scrollX + ' ' + view.scrollY);
  for (let i = 0; i < originals.length; i++) {
   const element = originals[i];
   let duplicate = copies[i];
   if (!copy.contains(duplicate)) continue;
   if (element.matches('script,base,template,#review-new-item,[data-new-item-draft]')) {
    duplicate.remove();
    continue;
   }
   if (element instanceof view.HTMLInputElement) {
    if (element.type === 'hidden' || element.type === 'file') duplicate.removeAttribute('value');
    else duplicate.setAttribute('value', element.type === 'password' ? '•'.repeat(element.value.length) : element.value);
    duplicate.toggleAttribute('checked', element.checked);
    duplicate.toggleAttribute('data-capture-indeterminate', element.indeterminate);
   } else if (element instanceof view.HTMLTextAreaElement) {
    duplicate.textContent = element.value;
   } else if (element instanceof view.HTMLOptionElement) {
    duplicate.toggleAttribute('selected', element.selected);
   } else if (element instanceof view.HTMLCanvasElement) {
    const image = doc.createElement('img');
    for (const attribute of duplicate.attributes) image.setAttribute(attribute.name, attribute.value);
    const style = view.getComputedStyle(element);
    image.style.width = style.width;
    image.style.height = style.height;
    image.src = element.toDataURL();
    duplicate.replaceWith(image);
    duplicate = image;
   } else if (element instanceof view.HTMLImageElement && element.currentSrc) {
    const url = new URL(element.currentSrc);
    const source = url.protocol === 'blob:' ? imagePixels(element)
     : url.origin === view.location.origin ? url.pathname + url.search + url.hash : url.href;
    duplicate.closest('picture')?.querySelectorAll('source').forEach(source => source.remove());
    duplicate.removeAttribute('srcset');
    duplicate.removeAttribute('loading');
    duplicate.setAttribute('src', source);
   } else if (element instanceof view.HTMLDialogElement && element.matches(':modal')) {
    duplicate.setAttribute('data-capture-modal', Math.max(0, windows.indexOf(element)));
   } else if (element instanceof view.HTMLIFrameElement) {
    duplicate.removeAttribute('src');
    duplicate.removeAttribute('srcdoc');
    duplicate.removeAttribute('loading');
    const inside = element.contentDocument;
    if (!element.hidden && depth < 3 && inside?.documentElement) {
     duplicate.setAttribute('data-capture-frame-path', inside.location.pathname);
     duplicate.setAttribute('srcdoc', copyLiveDocument(inside, depth + 1,
      element === focused ? inside.activeElement : null));
    }
   }
   if (element !== doc.scrollingElement) storeScroll(element, duplicate);
   if (element === focused && element !== doc.body) {
    const visible = element.matches(':focus-visible');
    duplicate.dataset.captureFocus = visible ? 'visible' : 'hidden';
    if (visible) {
     // Firefox screenshots use an inactive window. Keep the paint from the live window.
     const style = view.getComputedStyle(element);
     for (const property of ['outline', 'outline-offset', 'box-shadow']) {
      duplicate.style.setProperty(property, style.getPropertyValue(property), 'important');
     }
    }
   }
  }
  return '<!doctype html>' + copy.outerHTML;
 }

 async function preparePageSnapshot(signal) {
  try {
   let doc = document;
   for (let frame = window.frameElement; frame; frame = frame.ownerDocument.defaultView.frameElement) {
    const host = frame.ownerDocument;
    if (!host.getElementById('console-shell')) continue;
    const view = host.defaultView;
    if (view.innerWidth <= limits.captureMaxWidth && view.innerHeight <= limits.captureMaxHeight) doc = host;
    break;
   }
   const candidates = [];
   // Copy before New item changes the focus. Copy the page frame too only when the shell copy may not fit:
   // gzip adds at most 18 bytes plus 5 bytes for each 64 KiB, so half the limit always fits.
   for (const candidate of doc === document ? [document] : [doc, document]) {
    if (candidates[0]?.bytes.size <= limits.captureBytes / 2) break;
    try {
     const request = {place: location.pathname, ...viewport(candidate.defaultView)};
     const bytes = new Blob([copyLiveDocument(candidate)]);
     if (bytes.size <= limits.captureDocumentBytes) candidates.push({request, bytes});
    } catch (_) {
     // Try the page frame if a console window cannot be copied.
    }
   }
   for (const {request, bytes} of candidates) {
    const stream = bytes.stream().pipeThrough(new CompressionStream('gzip'), {signal});
    const compressed = await new Response(stream).blob();
    if (compressed.size > limits.captureBytes) continue;
    const {base64_data} = await pastedData(compressed, signal);
    return {status: 'prepared', request, document_gzip: base64_data};
   }
  } catch (_) {
   // The browser can still send the page data.
  }
  return {status: 'unavailable'};
 }

 function prepareCapture(signal) {
  const controller = new AbortController();
  const preparation = {status: 'preparing', sent: false};
  signal.addEventListener('abort', () => {
   if (!preparation.sent) controller.abort();
  }, {once: true});
  pageCapture = preparation;
  preparation.ready = preparePageSnapshot(controller.signal).then(snapshot => {
   if (pageCapture === preparation && !preparation.sent) pageCapture = snapshot;
   return snapshot;
  });
  return preparation.ready;
 }

 // The outbox keeps this copy of the page and gets its image after the words.
 async function latePageCopy(preparation) {
  const {status, request, document_gzip} = await preparation.ready;
  return new Blob(status === 'prepared' ? [JSON.stringify({...request, document_gzip})] : []);
 }

 function snapshotUpload() {
  return {...pageCapture.request, document_gzip: pageCapture.document_gzip};
 }

 function collectPageContext() {
  const filters = [];
  for (const chip of document.querySelectorAll('[data-filter-row] [data-filter-value]')) {
   if (chip.getAttribute('aria-pressed') !== 'true' || !visible(chip)) continue;
   const group = chip.closest('[role="group"]')?.getAttribute('aria-label');
   if (!group) continue;
   const label = chip.cloneNode(true);
   label.querySelector('b')?.remove();
   filters.push(group + ' ' + clip(label.textContent));
  }
  const search = document.querySelector('#list-search,[data-filter-words]');
  if (search?.value && visible(search)) filters.push('Search ' + clip(search.value));
  const notices = new Set();
  const selector = '[data-review-source-notices] li,[data-review-notice],[data-hidden-action-status],[data-missing-item],.notice,' +
                   '[role="alert"],[data-page-status][data-state="Failed"] [data-status-reason]';
  for (const element of document.querySelectorAll(selector)) {
   if (!visible(element)) continue;
   const line = clip(element.innerText || '', 512);
   if (line) notices.add(line);
   if (notices.size === 48) break;
  }
  const status = document.querySelector('[data-page-status]');
  const seconds = Number(status?.dataset.renderSeconds ?? NaN);
  const data = visiblePageData();
  return {
   data,
   state: {url: clip(location.href, limits.pageUrlLength), title: data.title,
           filters: clip(filters.join(' · '), 1024),
           render_seconds: Number.isFinite(seconds) && seconds >= 0 ? seconds : null,
           notices: [...notices], script_errors: (window.consoleScriptErrors || []).slice()}
  };
 }

 function isPageBug() {
  return form.elements.kind.value === 'bug';
 }

 function showBugPage() {
  const bug = isPageBug();
  dialog.toggleAttribute('data-page-bug', Boolean(bug));
  words.rows = bug ? 3 : 4;
  bugStateBox.hidden = !bug || !pageContext;
  fallback.textContent = bug ? 'Screenshot unavailable.' : fallbackText;
  if (!bug || !pageContext?.state) {
   bugStateBox.querySelector('dl').replaceChildren();
   return;
  }
  const {state} = pageContext;
  const rows = [
   ['Page', state.title],
   ['Address', state.url],
   ['Filters', state.filters || 'None'],
   ['Render time', state.render_seconds === null ? 'Unavailable' : state.render_seconds.toFixed(2) + ' s']
  ];
  if (state.notices.length) rows.push(['Error lines', state.notices.join('\n'), true]);
  if (state.script_errors.length) rows.push(['Script errors', state.script_errors.map(error => error.message).join('\n'), true]);
  bugStateBox.querySelector('dl').replaceChildren(...rows.flatMap(([label, value, failed]) => {
   const cell = node('dd', value, failed ? 'error-line' : '');
   if (label === 'Address') {
    cell.classList.add('page-address');
    cell.title = value;
   }
   return [node('dt', label), cell];
  }));
 }

 function hasCaptureSpace(image) {
  return images.length < limits.images &&
         images.reduce((total, entry) => total + entry.file.size, image?.size ?? 0) <= limits.totalImageBytes;
 }

 function includesPageCapture() {
  return Boolean(pageContext) && includePage.checked && sendNotice.hidden;
 }

 function capturePreview() {
  if (pendingPayload()?.defer_capture === null) return {status: 'unavailable'};
  if (captureSession) return captureSession.preview;
  return {status: pageCapture.status === 'unavailable' && !pendingPayload()?.defer_capture ? 'unavailable' : 'pending'};
 }

 function showSentDetails() {
  const choosing = submittedDraft?.mode === 'screenshot-expired';
  replaceCapture.hidden = !choosing;
  const payload = submittedDraft?.payload;
  const key = payload?.defer_capture === null ? undefined : payload?.capture_key;
  const hasOriginalPreview = key && (captureSession?.requestKey === key || captureSession?.preview.key === key);
  if (isRecovering() && (choosing || !hasOriginalPreview || captureSession?.preview.status === 'unavailable')) {
   slot.hidden = true;
   expired.hidden = !choosing;
   fallback.hidden = choosing || !includePage.checked;
   fallback.textContent = submittedDraft.payload.defer_capture
    ? 'The screenshot joins the saved item when ready.'
    : key ? 'The Send includes the screenshot.' : 'The Send has the page data without a screenshot.';
   updateSend();
   return;
  }
  const previewState = capturePreview();
  const image = previewState.status === 'ready' ? previewState : undefined;
  const include = includesPageCapture();
  const unavailable = include && (previewState.status === 'unavailable' || !hasCaptureSpace(image));
  slot.hidden = !include || unavailable;
  taking.hidden = !!image;
  shot.hidden = !image;
  fallback.hidden = !unavailable;
  expired.hidden = slot.hidden || taking.hidden || !captureSession?.renewed;
  if (image && shot.href !== image.url) {
   shot.href = preview.src = image.url;
  }
  updateSend();
 }

 function startCapture(renewed = false) {
  if (isScheduled() || isRecovering() || (savedItem && !renewed) ||
      !includesPageCapture() || !token || captureSession || pageCapture.status !== 'prepared') return;
  const requestKey = ensureDraftId() + randomNonce();
  const session = {token, renewed, requestKey, sent: false, page: ownerPage,
                   controller: new AbortController(), preview: {status: 'pending'}};
  captureSession = session;
  showSentDetails();
  const key = post({token, page_capture: snapshotUpload(), capture_key: requestKey},
                   {signal: session.controller.signal}).then(result => result.capture_key);
  loadCapturePreview(session, key);
 }

 function loadCapturePreview(session, captureKey) {
  const signal = session.controller.signal;
  void captureKey.then(key => readPreview(session, key, signal)).catch(() => null).then(image => {
   if (captureSession !== session) return;
   session.preview = image
    ? {status: 'ready', key: image.key, size: image.blob.size, url: URL.createObjectURL(image.blob)}
    : {status: 'unavailable'};
   showSentDetails();
  });
 }

 async function readPreview(session, key, signal) {
  if (!key) return null;
  const path = newItemEndpoint(session.page) + '?' + new URLSearchParams({capture_key: key});
  const getPreview = () => fetch(path, {cache: 'no-store',
   headers: {'X-Review-Token': session.token}, signal});
  let refreshToken = true;
  while (!signal.aborted) {
   const response = await getPreview().catch(() => null);
   if (signal.aborted) return null;
   if ((!response || response.status === 403) && refreshToken) {
    const fresh = await loadOptions(signal, session.page);
    if (!fresh.token) return null;
    session.token = fresh.token;
    if (captureSession === session) setOptions(fresh);
    refreshToken = false;
   } else if (response?.status === 202) {
    await new Promise(resolve => setTimeout(resolve, 250));
   } else {
    return response?.ok ? {key, blob: await response.blob()} : null;
   }
  }
  return null;
 }

 function randomNonce() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)),
                    byte => byte.toString(16).padStart(2, '0')).join('');
 }

 function ensureDraftId() {
  const prefix = isScheduled() ? 's1-' : 'r6-';
  if (!draftId?.startsWith(prefix)) draftId = prefix + randomNonce();
  return draftId;
 }

 async function renewCapture() {
  if (!pageContext || !includePage.checked) return;
  const signal = opening.signal;
  const fresh = await loadOptions(signal).catch(() => null);
  if (signal.aborted) return;
  if (fresh) setOptions(fresh);
  startCapture(true);
  showSentDetails();
 }

 function discardCapture(used = false) {
  const session = captureSession;
  captureSession = undefined;
  if (!session) return;
  session.controller.abort();
  if (session.preview.status === 'ready') URL.revokeObjectURL(session.preview.url);
  shot.removeAttribute('href');
  preview.removeAttribute('src');
  session.preview = {status: 'unavailable'};
  showSentDetails();
  if (!used && !session.sent) {
   void post({token: session.token, discard_capture: session.requestKey}, {keepalive: true}).catch(() => {});
  }
 }

 function isShippedListDraft(draft) {
  return draft?.id.startsWith('r6-') && draft.awaitingSend === undefined;
 }

 function storeListDraft() {
  if (!isListPage() || !draftId ||
      separateFromNativeDraft || !sendNotice.hidden) return;
  try {
   const saved = assignees ? JSON.stringify({recipient: selectedRecipient || null, assignee: selectedAssignee})
                           : selectedRecipient || '';
   sessionStorage.setItem(listDraftPrefix + draftId, saved);
   if (!awaitingNativeRecovery) sessionStorage.setItem(listStatePrefix + draftId, String(awaitingEarlierSend));
  } catch (_) {}
 }

 const draftTransaction = saveOutbox.draftTransaction;

 async function storeSubmittedDraft(draft) {
  const id = draft.payload.request_id;
  submittedDraft = draft;
  try {
   await persistSubmittedDraft(draft, id);
  } catch (_) {
   // The live draft and the outbox still work without browser storage.
  }
  if (submittedDraft === draft) {
   // The outbox now owns the edit files, including the copy for a failed write.
   if (draft.pictures?.some(row => row.editKey === imageKey)) imageKey = undefined;
   clearEdit();
  }
 }

 async function persistSubmittedDraft(draft, id) {
  const key = submittedStorageKey || (sessionStorage.getItem(submittedKey) ? submittedPrefix + id : submittedKey);
  const earlier = sessionStorage.getItem(key);
  let pointer;
  try {
   sessionStorage.setItem(key, JSON.stringify(draft));
  } catch (failure) {
   if (failure?.name !== 'QuotaExceededError') throw failure;
   await draftTransaction('readwrite', store => store.put(draft, id));
   if (submittedDraft !== draft) {
    void draftTransaction('readwrite', store => store.delete(id)).catch(() => {});
    return;
   }
   pointer = id;
   sessionStorage.setItem(key, pointer);
  }
  if (earlier && browserDraftId.test(earlier) && earlier !== pointer) {
   void draftTransaction('readwrite', store => store.delete(earlier)).catch(() => {});
  }
  submittedStorageKey = key;
 }

 async function restoreSubmittedDraft(signal, unansweredOnly = false) {
  if (submittedDraft) return submittedDraft;
  let keys;
  try {
   keys = draftId ? [submittedPrefix + draftId, submittedKey] :
    [...Object.keys(sessionStorage).filter(key => key.startsWith(submittedPrefix)), submittedKey];
  } catch (_) { return; }
  for (const key of keys) {
   let stored;
   try { stored = sessionStorage.getItem(key); } catch (_) { return; }
   if (!stored) continue;
   const saved = browserDraftId.test(stored)
    ? await draftTransaction('readonly', store => store.get(stored)) : JSON.parse(stored);
   if (signal.aborted) return;
   const id = saved?.payload?.request_id || '';
   const prefix = saved?.payload?.kind === 'scheduled' ? 's1-' : 'r6-';
   if (!browserDraftId.test(id) || !id.startsWith(prefix)) throw new Error('Could not restore the submitted New item.');
   if (liveSends.has(id) || drafts.some(other => other !== draft && other.id === id)) continue;
   if (unansweredOnly && saved.mode === 'screenshot-expired') continue;
   if (saved.payload.kind === 'scheduled') {
    delete saved.payload.evidence;
    delete saved.payload.images;
   }
   if (saved.pictures?.length) {
    void Promise.all(saved.pictures.map(row =>
     saveOutbox.pictureFile(row).catch(() => undefined)))
     .then(files => {
      if (submittedDraft?.payload.request_id === id && files.every(Boolean)) replaceImages(files);
     });
   }
   if (saved.nativeListEdit?.imageKey) {
    const files = await draftTransaction('readonly', store => store.get(saved.nativeListEdit.imageKey)).catch(() => []);
    saved.nativeListEdit.files = files || [];
   }
   submittedDraft = {...saved, mode: saved.mode || 'retry'};
   submittedStorageKey = key;
   break;
  }
  return submittedDraft;
 }

 function clearSubmittedDraft() {
  if (!submittedDraft) return;
  const nativeKey = submittedDraft.nativeListEdit?.imageKey;
  if (nativeKey && nativeListEdit?.imageKey !== nativeKey) void draftTransaction('readwrite', store => store.delete(nativeKey)).catch(() => {});
  const key = submittedStorageKey;
  let stored;
  try {
   stored = sessionStorage.getItem(key);
   sessionStorage.removeItem(key);
  } catch (_) {}
  submittedDraft = undefined;
  submittedStorageKey = undefined;
  if (stored && browserDraftId.test(stored)) {
   void draftTransaction('readwrite', store => store.delete(stored)).catch(() => {});
  }
 }

 function forgetListDraft() {
  if (isListPage() && draftId && !separateFromNativeDraft) {
   try {
    sessionStorage.removeItem(listDraftPrefix + draftId);
    sessionStorage.removeItem(listStatePrefix + draftId);
   } catch (_) {}
  }
 }

 function finishDraft() {
  clearSubmittedDraft();
  forgetListDraft();
  if (draftId && !isListPage()) {
   try { sessionStorage.removeItem(reportDraftPrefix(source) + draftId); } catch (_) {}
  }
  draftId = undefined;
  awaitingEarlierSend = awaitingNativeRecovery = false;
 }

 function discardRecovery(id) {
  saveOutbox.discardPictures(submittedDraft?.pictures);
  const page = submittedDraft?.payload.page;
  if (id) {
   try {
    sessionStorage.removeItem(listDraftPrefix + id);
    sessionStorage.removeItem(listStatePrefix + id);
    sessionStorage.removeItem(reportDraftPrefix(page ? 'page:' + page : source) + id);
   } catch (_) {}
  }
  clearSubmittedDraft();
  draftId = undefined;
  awaitingEarlierSend = awaitingNativeRecovery = false;
 }

 function replaceImages(files) {
  for (const image of images) URL.revokeObjectURL(image.url);
  images = [];
  previews.replaceChildren();
  addImagePreviews(files);
 }

 function saveImages() {
  if ((awaitingEarlierSend && !awaitingNativeRecovery) || separateFromNativeDraft) return;
  imageKey ||= 'images.' + randomNonce();
  const key = imageKey, files = images.map(image => image.file);
  void draftTransaction('readwrite', store => files.length ? store.put(files, key) : store.delete(key))
   .catch(() => {});
  if (!files.length) imageKey = undefined;
 }

 function saveEdit() {
  if (!source || savedItem || submittedDraft || awaitingEarlierSend || separateFromNativeDraft) return;
  if (!words.value && !images.length && !imageKey) return clearEdit();
  ensureDraftId();
  const edit = {...editFields(), imageKey, evidence, open: dialog.open};
  try {
   sessionStorage.setItem(editKey(source), JSON.stringify(edit));
  } catch (_) { setError('Could not save the draft for reload.'); }
 }

 function clearEdit() {
  if (!source) return;
  try {
   if (storedEdit(source)?.id === draftId) sessionStorage.removeItem(editKey(source));
  } catch (_) {}
  if (imageKey) {
   const key = imageKey;
   imageKey = undefined;
   void draftTransaction('readwrite', store => store.delete(key)).catch(() => {});
  }
 }

 function editFields() {
  return {schedule: schedule?.draft(), kind: form.elements.kind.value, mockup: form.elements.mockup.value, recipient: selectedRecipient,
          assignee: selectedAssignee, words: words.value, include: includePage.checked, id: draftId};
 }

 function editSnapshot() {
  return {...editFields(), files: images.map(image => image.file), pageContext, ownerPage};
 }

 function showEdit(draft) {
  ownerPage = draft.ownerPage;
  pageContext = draft.pageContext;
  form.elements.kind.value = draft.kind;
  form.elements.mockup.value = draft.mockup || 'first';
  draftId = draft.id;
  selectedRecipient = draft.recipient;
  selectedAssignee = draft.assignee || null;
  words.value = draft.words;
  if (draft.schedule || schedule) scheduleEditor().restore(draft.schedule);
  includePage.checked = draft.include;
  replaceImages(draft.files);
  showRecipients();
  showRoute();
  showBugPage();
 }

 function decodePastedFiles(uploads) {
  return uploads.map(image => new File([
   Uint8Array.from(atob(image.base64_data), character => character.charCodeAt(0))
  ], 'Pasted image', {type: image.media_type}));
 }

 function showSubmittedDraft(draft) {
  const original = draft.payload;
  draft.mode = draft.mode === 'screenshot-expired' ? 'screenshot-expired' : 'retry';
  draftId = original.request_id;
  ownerPage = original.page === 'studio' ? 'list' : original.page ?? '';
  if (ownerPage === 'list') {
   const stored = storedListDraft();
   separateFromNativeDraft = isShippedListDraft(stored) && stored.id !== draftId;
   if (separateFromNativeDraft) {
    awaitingNativeRecovery = false;
    if (!nativeListEdit && draft.nativeListEdit) {
     nativeListEdit = draft.nativeListEdit.imageKey ? draft.nativeListEdit :
      {...draft.nativeListEdit, files: decodePastedFiles(draft.nativeListEdit.files)};
    }
   }
  }
  awaitingEarlierSend = true;
  form.elements.kind.value = draft.selectedKind || original.kind;
  form.elements.mockup.value = original.mockup_first === false ? 'none' : 'first';
  selectedRecipient = original.recipient_id;
  selectedAssignee = original.assignee_id || null;
  words.value = draft.pictureOnly ? '' : original.words;
  if (original.kind === 'scheduled') {
   scheduleEditor().restore(original.start ? {...original, repeatState: draft.repeatState} :
    {unfinished: {day: '', time: ''}});
  }
  includePage.checked = draft.includeScreenshot ?? Boolean(original.capture_key && original.defer_capture !== null);
  const url = original.page_state?.url ? new URL(original.page_state.url) : null;
  pageContext = draft.pageContext || {
   state: original.page_state, data: original.evidence,
   place: original.defer_capture?.place || (url ? url.pathname + url.search + url.hash : ''),
   viewport: original.defer_capture || original.page_state?.viewport || viewport()
  };
  if (!draft.pictures?.length && images.length !== (original.images?.length || 0)) {
   replaceImages(decodePastedFiles(original.images || []));
  }
  if (!keepDraft || draft.mode === 'screenshot-expired') setError('');
  showRecipients();
  showRoute();
  showBugPage();
  showSentDetails();
 }

 laterButton.addEventListener('click', () => {
  if (!canEditSeparateListDraft()) return;
  discardCapture();
  if (awaitingNativeRecovery) {
   nativeListEdit = {...editSnapshot(), imageKey};
   imageKey = undefined;
   separateFromNativeDraft = true;
   awaitingEarlierSend = awaitingNativeRecovery = false;
  }
  showEdit(separateListEdit || {...nativeListEdit, kind: 'scheduled', id: undefined, words: '', files: []});
  separateListEdit = undefined;
  ensureDraftId();
  setError('');
  showSentDetails();
  startCapture();
  words.focus();
 });

 async function chooseScreenshot(renew) {
  if (submittedDraft?.mode !== 'screenshot-expired' || sending) return;
  const payload = {...submittedDraft.payload};
  delete payload.capture_key;
  delete payload.defer_capture;
  if (payload.page_state) {
   payload.page_state = {...payload.page_state, include_screenshot: false};
  }
  if (renew) {
   payload.capture_key = draftId + randomNonce();
   if (pageCapture.status !== 'prepared') await prepareCapture(opening.signal);
   if (pageCapture.status !== 'prepared') {setError('The screenshot is unavailable.');return;}
   payload.defer_capture = pageCapture.request;
  }
  setSending(true);
  try {
   await storeSubmittedDraft({...submittedDraft, payload, mode: 'retry', includeScreenshot: renew,
     holdRequestId: heldFetch.newId()});
   includePage.checked = renew;
   setError('');
  } catch (failure) {
   setError(failure.message);
  } finally {
   setSending(false);
   showSentDetails();
  }
  send.focus();
 }

 renewButton.addEventListener('click', () => void chooseScreenshot(true));
 omitButton.addEventListener('click', () => void chooseScreenshot(false));

 function showConfirmation(item, label, {missingListRow = false} = {}) {
  savedItem = item;
  const saved = Boolean(item);
  const url = item?.studio_report;
  const place = typeof url === 'string' && URL.canParse(url, location.origin)
   ? new URL(url, location.origin) : null;
  const studio = place?.origin === location.origin && place.pathname === '/console/studio.html';
  const locationText = studio ? ' in Studio' : missingListRow && !item.attachment_warning ? ' in Review' : '';
  confirmation.textContent = saved ? ['Saved ' + label + locationText + '.' +
      (missingListRow && locationText ? ' No List row was filed.' : ''), item.attachment_warning]
      .filter(Boolean).join('\n') : '';
  const receiptUrl = studioReceiptUrl(item);
  if (receiptUrl) {
   const text = confirmation.textContent;
   const end = text.indexOf('.');
   const link = node('a', text.slice(0, end + 1));
   link.href = receiptUrl;
   link.target = '_top';
   confirmation.replaceChildren(link, text.slice(end + 1));
  } else if (studio) {
   const link = node('a', 'Open ' + label + ' on Studio');
   link.href = __STUDIO_PLACE__ + encodeURIComponent(place.pathname + place.search + place.hash);
   link.target = '_top';
   confirmation.append('\n', link);
  }
  confirmation.hidden = savedControls.hidden = !saved;
  body.hidden = saved;
  sendControls.hidden = saved;
  closeButton.hidden = Boolean(item?.attachment_warning);
  updateSend();
  if (saved) done.focus();
 }

 function releasePageCapture(used = false) {
  opening.abort();
  pageCapture = {status: 'unavailable'};
  pageContext = null;
  includePage.closest('label').hidden = true;
  showBugPage();
  if (captureSession) discardCapture(used);
  else showSentDetails();
 }

 function close({sent = false, acknowledged = false} = {}) {
  // During the resends, Close only hides the window.
  if (resend.active && dialog.open) return hideDialog();
  if (sending || (!sent && !dialog.open)) return;
  const result = savedItem;
  if (result?.attachment_warning) {
   if (!acknowledged) return;
   discardCapture();
   finishDraft();
  }
  const cancelRecovery = !sent && !result && Boolean(submittedDraft || awaitingEarlierSend);
  if (cancelRecovery) discardRecovery(submittedDraft?.payload.request_id || draftId);
  const returnToNative = separateFromNativeDraft && !submittedDraft;
  if (returnToNative) {
   if (!sent && !result && !cancelRecovery) separateListEdit = editSnapshot();
   separateFromNativeDraft = false;
   draftId = undefined;
   awaitingEarlierSend = false;
  }
  releasePageCapture();
  if (dialog.open) hideDialog();
  keepDraft = !returnToNative && !sent && !result && !cancelRecovery && Boolean(words.value || images.length);
  if (keepDraft) saveEdit();
  else if (!sent && !returnToNative) clearEdit();
  if (!keepDraft) {
   if (!returnToNative) finishDraft();
   if (result) showConfirmation();
   for (const image of images) URL.revokeObjectURL(image.url);
   images = [];
   previews.replaceChildren();
   previews.hidden = true;
   source = '';
  }
  launcher = null;
  if (fresh && !keepDraft) removeDialog();
 }

 function removeDialog() {
  dialog.remove();
  drafts.splice(drafts.indexOf(draft), 1);
 }

 function hideDialog() {
  showAssigneeChoices(false);
  dialog.close();
  syncNewItemOpen();
  if (launcher?.isConnected) launcher.focus({preventScroll: true});
 }

 function setSending(value) {
  sending = value;
  for (const control of [...fields, ...previews.querySelectorAll('button')]) {
   control.disabled = value && !(resend.active && control === closeButton);
  }
  form.setAttribute('aria-busy', String(value));
  updateSend();
 }

 function scheduleResend() {
  resend.active = true;
  resend.timer = setTimeout(resendNow, Math.min(limits.resendMaxWaitSeconds, 2 ** resend.waits++) * 1000);
  setSending(true);
 }

 function resendNow() {
  if (!resend.timer) return;
  clearTimeout(resend.timer);
  resend.timer = 0;
  void submitDraft();
 }

 function endResend() {
  clearTimeout(resend.timer);
  Object.assign(resend, {active: false, waits: 0, timer: 0});
 }

 // Send a draft again after its page closed before the server answered.
 async function resumeSubmittedDraft() {
  if (sending || dialog.open || source || draftId) return false;
  launcherPage = pageLauncher().page;
  opening = new AbortController();
  resend.active = true;
  setSending(true);
  let restored;
  try {
   restored = await restoreSubmittedDraft(opening.signal, true);
   if (restored) showSubmittedDraft(restored);
  } catch (_) {
   restored = submittedDraft = submittedStorageKey = draftId = undefined;
   awaitingEarlierSend = false;
  }
  if (!restored) {
   endResend();
   setSending(false);
   if (fresh) removeDialog();
   return false;
  }
  source = 'page:' + ownerPage;
  void submitDraft();
  return true;
 }

 async function open(trigger, page, key, {kind = 'bug', recipientPage = '',
                                        capture = {kind: 'none'}, shownTip = null, laterEvidence} = {}) {
  if (dialog.open) {
   (savedItem ? done : words).focus({preventScroll: true});
   return;
  }
  if (sending) return;
  const initialKind = kind;
  source = key;
  if (!keepDraft) {
   evidence = structuredClone(capture);
   tipPreview = shownTip;
  }
  const savedPage = submittedDraft?.payload.page;
  ownerPage = submittedDraft ? (savedPage === 'studio' ? 'list' : savedPage ?? '') : page;
  if (!keepDraft || !submittedDraft) pageContext = ownerPage ? collectPageContext() : null;
  launcher = trigger;
  launcherPage = page;
  rowRecipientPage = recipientPage;
  token = '';
  const edit = !draftId && !keepDraft && storedEdit(source);
  if (edit) {
   form.reset();
   schedule?.restore();
   setError('');
   imageKey = edit.imageKey;
   evidence = edit.evidence || evidence;
   showEdit({...edit, files: [], pageContext, ownerPage});
   keepDraft = true;
  }
  if (!draftId && !keepDraft) {
   const stored = isListPage() ? storedListDraft() : storedReportDraft(source);
   if (stored) {
    draftId = stored.id;
    selectedRecipient = stored.recipient;
    if (stored.kind) kind = stored.kind;
    selectedAssignee = stored.assignee || null;
    // The shipped List dialog stores no Send state.
    awaitingNativeRecovery = isListPage() && isShippedListDraft(stored);
    awaitingEarlierSend = awaitingNativeRecovery || Boolean(stored.kind) || stored.awaitingSend === true;
   }
  }
  const newDraft = !keepDraft && !draftId;
  if (newDraft) {
   selectedRecipient = '';
   selectedAssignee = null;
   showAssigneeChoices(false);
  }
  if (!keepDraft) {
   form.reset();
   schedule?.restore();
   setError('');
   form.elements.kind.value = kind;
   if (nativeListEdit && awaitingNativeRecovery && nativeListEdit.id === draftId) {
    showEdit(nativeListEdit);
    imageKey = nativeListEdit.imageKey;
    if (!imageKey && nativeListEdit.files.length) saveImages();
    nativeListEdit = undefined;
   }
  }
  // A kept draft keeps its evidence.
  const later = keepDraft ? undefined : laterEvidence;
  const opened = openDraftForm({focus: keepDraft ? words : heading, newDraft, resetScroll: true, initialKind});
  if (later) void showLaterEvidence(later);
  await opened;
 }

 // Evidence that comes after the opening goes only into the same open dialog, and only before its item is sent.
 async function showLaterEvidence(later) {
  const {signal} = opening, openedEvidence = evidence;
  const added = await later;
  if (!added || signal.aborted || !dialog.open || sending || savedItem || submittedDraft || evidence !== openedEvidence) return;
  evidence = structuredClone(added.evidence);
  tipPreview = added.tipPreview ?? null;
  showEvidence();
  saveEdit();
 }

 function canCapturePage() {
  return Boolean(ownerPage) && (ownerPage === launcherPage ||
    isListPage() && ['list', 'studio'].includes(launcherPage));
 }

 async function openDraftForm({focus, newDraft = false, resetScroll = false, initialKind = 'bug'}) {
  // Open the store while the dialog loads. A paste can then start its write before navigation.
  void saveOutbox.openDraftStore().catch(() => {});
  token = '';
  sendNotice.hidden = true;
  sendNotice.textContent = '';
  recipients = null;
  assignees = null;
  showAssigneeChoices(false);
  route.hidden = true;
  recipientChips.replaceChildren();
  pageOwner = '';
  showOwnerReason();
  showActionFailure(recipientStatus);
  recipientLoading.hidden = false;
  opening = new AbortController();
  const signal = opening.signal;
  pageContext = canCapturePage() ? collectPageContext() : null;
  if (pageContext) prepareCapture(signal);
  includePage.closest('label').hidden = !pageContext;
  showEvidence();
  showBugPage();
  showSentDetails();
  updateSend();
  showDialog();
  const initialFocus = focus.disabled ? words : focus;
  initialFocus.focus({preventScroll: true});
  if (resetScroll) body.scrollTop = 0;
  try {
   if (imageKey && !images.length) {
    const files = await draftTransaction('readonly', store => store.get(imageKey)).catch(() => null);
    if (signal.aborted) return;
    if (files) addImagePreviews(files);
    else setError('Could not restore pasted images.');
   }
   let restored = keepDraft ? undefined : await restoreSubmittedDraft(signal);
   if (signal.aborted) return;
   const id = restored?.payload.request_id || (awaitingEarlierSend ? draftId : undefined);
   const filed = await draftIsFiled(id, signal);
   if (signal.aborted) return;
   if (filed) {
    discardRecovery(id);
    restored = undefined;
    keepDraft = false;
    newDraft = true;
    ownerPage = launcherPage;
    form.reset();
    schedule?.restore();
    form.elements.kind.value = initialKind;
    replaceImages([]);
    setError('');
    showAssigneeChoices(false);
    pageContext = canCapturePage() ? collectPageContext() : null;
    if (pageContext && pageCapture.status === 'unavailable') prepareCapture(signal);
    showEvidence();
    showBugPage();
    showSentDetails();
   }
   if (restored) showSubmittedDraft(restored);
   const data = await loadOptions(signal);
   if (signal.aborted) return;
   setOptions(data, newDraft && !restored);
   if (focus === send && document.activeElement === initialFocus) send.focus({preventScroll: true});
   if (pageCapture.status === 'preparing') await pageCapture.ready;
   if (signal.aborted || pageCapture.sent) return;
   startCapture();
   showSentDetails();
   if (restored?.mode === 'retry' && token) {
    resend.active = true;
    void submitDraft();
   }
  } catch (failure) {
   if (!signal.aborted) showActionFailure(recipientStatus, failure.message);
  } finally {
   if (!signal.aborted) recipientLoading.hidden = true;
  }
 }

 form.addEventListener('input', editDraft);
 bindConsoleDialog(dialog, close);
 cancelButton.addEventListener('click', () => close());
 done.addEventListener('click', () => close({acknowledged: true}));
 function submissionPayload() {
  const pending = pendingPayload();
  if (pending) return pending;
  const type = form.elements.kind.value, recipient = recipientChips.querySelector('input:checked');
  if (!recipient) throw new Error('Select a recipient.');
  const kind = type;
  const payload = {request_id: ensureDraftId(), kind, recipient_id: recipient.value, words: submissionWords(),
                   ...(ownerPage && {page: ownerPage, page_recipient: assignees ? 'producer' : 'selected'}),
                   ...(assignees && {assignee_id: selectedAssignee}),
                   ...(isReportKind(type) && {mockup_first: form.elements.mockup.value !== 'none'})};
  if (kind === 'scheduled') return {...payload, ...scheduleEditor().payload()};
  const previewState = capturePreview();
  const include = includesPageCapture() && hasCaptureSpace(previewState.status === 'ready' ? previewState : undefined);
  let key = '';
  const deferredCaptureKey = include && previewState.status === 'pending' && pageCapture.status === 'prepared'
   ? captureSession?.requestKey : undefined;
  if (include && previewState.status === 'ready') key = previewState.key;
  const bug = isPageBug();
  const fallbackData = includesPageCapture() && !key;
  const data = evidence.kind !== 'none' ? evidence
   : pageContext && (bug || deferredCaptureKey || fallbackData) ? pageContext.data : {kind: 'none'};
  const state = bug && pageContext?.state;
  if (deferredCaptureKey && captureSession?.requestKey === deferredCaptureKey) captureSession.sent = true;
  const item = {...payload, evidence: data, images: [],
                ...(deferredCaptureKey && {capture_key: deferredCaptureKey, defer_capture: pageCapture.request}),
                ...(include && pageCapture.status === 'unavailable' &&
                    {capture_key: payload.request_id + randomNonce(), defer_capture: null}),
                ...(key && {capture_key: key}), ...(state && {page_state: state})};
  return item;
 }

 // Get the token that a new server start needs.
 async function renewOptions() {
  const deadline = AbortSignal.timeout(limits.requestTimeoutSeconds * 1000);
  setOptions(await loadOptions(AbortSignal.any([opening.signal, deadline])));
 }

 form.addEventListener('submit', event => {
  event.preventDefault();
  updateSend();
  if (!send.disabled) void submitDraft();
 });

 async function submitDraft() {
  const resending = resend.active;
  const buttonName = resending ? 'Retry' : send.textContent.trim();
  const onList = isListPage();
  const hadEarlierSend = awaitingEarlierSend;
  let saved, savedLabel, usedPreview = false, posted = false, unanswered = false;
  setError('');
  setSending(true);
  try {
   const recoveryId = resending && submittedDraft?.holdRequestId;
   if (recoveryId && saveOutbox.has(recoveryId)) {
    const response = await heldFetch.resume(recoveryId);
    const result = await responseData(response, 'Could not send this item.');
    if (result.detail_unavailable) { finishDraft(); return; }
    savedLabel = filingLabel(result, submittedDraft.payload.words);
    saved = result;
    return;
   }
   if (resending && !token) {
    await renewOptions();
    if (!token) throw Object.assign(new Error(sendNotice.textContent), {sendDisabled: true});
   }
   const item = submissionPayload();
   const pictures = images.map(image => image.file);
   if (submittedDraft?.payload !== item) {
    const recipientName = recipientChips.querySelector('input:checked')?.nextElementSibling.textContent;
    const draft = {payload: item, mode: 'live', recipientName, pageContext, pictureOnly: !words.value.trim(),
                   selectedKind: form.elements.kind.value,
                   includeScreenshot: includePage.checked, holdRequestId: heldFetch.newId()};
    if (item.start) draft.repeatState = scheduleEditor().draft().repeatState;
    if (item.kind !== 'scheduled') {
     const pending = includesPageCapture() && hasCaptureSpace() && pageCapture.status === 'preparing';
     const files = pending ? [...pictures, {name: 'Screenshot.png', type: 'image/png'}] : pictures;
     if (files.length) draft.pictures = saveOutbox.describe(files, limits.imageBytes);
     if (imageKey) for (const row of draft.pictures ?? []) {
      if (row.number <= pictures.length) row.editKey = imageKey;
     }
     if (pending) {
      pageCapture.sent = true;
      draft.pictures.at(-1).capture = {path: newItemEndpoint(ownerPage), page: ownerPage,
                                       key: item.request_id + randomNonce()};
      pictures.push(latePageCopy(pageCapture));
     }
    }
    if (separateFromNativeDraft && nativeListEdit) {
     const key = nativeListEdit.imageKey || 'images.' + randomNonce();
     if (!nativeListEdit.imageKey) {
      const files = nativeListEdit.files;
      void draftTransaction('readwrite', store => store.put(files, key)).catch(() => {});
     }
     draft.nativeListEdit = {...nativeListEdit, files: [], imageKey: key};
    }
    void storeSubmittedDraft(draft);
   }
   awaitingEarlierSend = true;
   liveSends.add(item.request_id);
   storeListDraft();
   usedPreview = Boolean(item.capture_key && item.defer_capture === undefined);
   const sendItem = () => {
    posted = true;
    if (usedPreview && captureSession?.preview.key === item.capture_key) captureSession.sent = true;
    const receiver = !hadEarlierSend && recipients?.find(recipient => recipient.id === item.recipient_id)?.name;
    const capture = pageCapture.status === 'prepared' && item.defer_capture &&
      (captureSession?.requestKey === item.capture_key || submittedDraft?.includeScreenshot &&
       item.defer_capture === pageCapture.request) ? {defer_capture: snapshotUpload()} : {};
    submittedDraft.holdRequestId ??= heldFetch.newId();
    saveOutbox.stage(submittedDraft.holdRequestId, submittedDraft.pictures, pictures, undefined, window);
    return post({...item, ...capture, token}, {hold: true, receiver: receiver || undefined,
                holdRequestId: submittedDraft.holdRequestId, buttonName, allowUndo: !submittedDraft.undoEnded});
   };
   let result;
   try {
    result = await sendItem();
   } catch (failure) {
    if (!failure?.staleToken) throw failure;
    await renewOptions();
    if (!pendingPayload() && selectedRecipient !== item.recipient_id) throw failure;
    // The old hold has a final refusal. Keep the filing ID and its pictures.
    void storeSubmittedDraft({...submittedDraft, holdRequestId: heldFetch.newId()});
    result = await sendItem();
   }
   if (result.detail_unavailable) { finishDraft(); return; }
   const expectedId = item.kind === 'scheduled' ? /^L[1-9][0-9]*$/ : /^[LQPI][1-9][0-9]*$/;
   if (typeof result.id !== 'string' || !expectedId.test(result.id)) {
    throw new Error('The server did not return a saved item ID.');
   }
   savedLabel = filingLabel(result, item.words);
   saved = result;
  } catch (failure) {
   if ((resending || failure?.retried) && failure?.filed) {
    saved = failure.filed;
    savedLabel = failure.filedLabel;
    return;
   }
   const undone = failure instanceof SendUndone;
   unanswered = Boolean(submittedDraft) && (posted || resending) && !undone && !failure?.definiteRefusal &&
     !failure?.sendDisabled;
   if (!dialog.open && !(resending && unanswered)) showDialog();
   if (undone) {
    if (!hadEarlierSend || resending && !submittedDraft.undoEnded) {
     clearSubmittedDraft();
     awaitingEarlierSend = false;
     if (images.length) saveImages();
     saveEdit();
     if (captureSession) captureSession.sent = false;
     storeListDraft();
    }
    setError(failure.message);
    return;
   }
   if (unanswered) {
    if (!isRecovering()) showSubmittedDraft(submittedDraft);
    // A lost reply keeps the request ID, so the server returns the first result. An answer ends that request.
    const lost = failure instanceof TypeError || failure instanceof DOMException;
    const next = lost ? submittedDraft : {...submittedDraft, holdRequestId: heldFetch.newId(), undoEnded: true};
    try { await storeSubmittedDraft(next); } catch (_) { submittedDraft = next; }
    setError('');
    return;
   }
   const chooseCapture = failure?.screenshotExpired && (isRecovering() || failure.retried);
   if (chooseCapture) {
    submittedDraft.mode = 'screenshot-expired';
    try { await storeSubmittedDraft(submittedDraft); } catch (_) {}
    discardCapture(!onList);
    showSentDetails();
   } else if (failure?.definiteRefusal) {
    if (!hadEarlierSend && !failure.filedLabel && captureSession) captureSession.sent = false;
    if (!failure.staleToken || !hadEarlierSend) {
     const recovering = isRecovering();
     clearSubmittedDraft();
     if (recovering) {
      showRecipients();
      showBugPage();
      showSentDetails();
     }
    }
    awaitingEarlierSend = awaitingNativeRecovery || (failure.staleToken && hadEarlierSend);
    if (!failure.filedLabel) {
     if (images.length) saveImages();
     saveEdit();
    }
    storeListDraft();
   }
   if (failure?.filedLabel) {
    releasePageCapture();
    finishDraft();
    void openDraftForm({focus: send});
    const warning = onList && failure.listFilingSkipped ? ' No List row was filed.' : '';
    setError('This item was already filed as ' + failure.filedLabel + '. Any change after that Send was not sent.' + warning);
   } else {
    setError(chooseCapture ? '' : failure?.message || 'Could not send this item.');
    if (failure?.screenshotExpired && !chooseCapture && includePage.checked) {
     discardCapture(!onList);
     void renewCapture();
    } else if (onList && (failure?.staleToken || failure instanceof TypeError)) {
     if (!pendingPayload() && (failure?.staleToken || captureSession?.preview.status !== 'ready')) discardCapture();
     const signal = opening.signal;
     const fresh = await loadOptions(signal).catch(() => null);
     if (!signal.aborted && fresh) {
      setOptions(fresh);
      if (selectedRecipient === null) setError('');
      startCapture(true);
     }
    } else if (isScheduled() && failure?.definiteRefusal) {
     // A changed user zone refuses the Send. Show the start in the present zone.
     const signal = opening.signal;
     const fresh = await loadOptions(signal).catch(() => null);
     if (!signal.aborted && fresh) setOptions(fresh);
    }
   }
  } finally {
   if (unanswered) scheduleResend();
   else {
    if (draftId) liveSends.delete(draftId);
    endResend();
    setSending(false);
    if (saved) {
     if (dialog.open) hideDialog();
     finishSend(saved, savedLabel, usedPreview, onList);
    }
    else send.focus();
   }
  }
 }

 function finishSend(saved, savedLabel, usedPreview, onList) {
  if (saved.attachment_warning) {
   if (!dialog.open) showDialog();
   showConfirmation(saved, savedLabel, {missingListRow: onList && listFilingSkipped(saved)});
   dialog.dispatchEvent(new CustomEvent('review-item-saved', {bubbles: true, detail: saved}));
  } else {
   releasePageCapture(usedPreview);
   finishDraft();
   showSentDetails();
   if (onList && listFilingSkipped(saved)) {
    words.value = '';
    replaceImages([]);
    if (!dialog.open) showDialog();
    showConfirmation(saved, savedLabel, {missingListRow: true});
    dialog.dispatchEvent(new CustomEvent('review-item-saved', {bubbles: true, detail: saved}));
   } else {
    close({sent: true});
    const target = dialog.isConnected ? dialog : document;
    if (!onList) target.dispatchEvent(new CustomEvent('review-item-saved', {bubbles: true, detail: saved}));
    target.dispatchEvent(new CustomEvent('review-item-created', {bubbles: true, detail: saved}));
   }
  }
 }

 const draft = {
  dialog, open, resendNow, resumeSubmittedDraft,
  get id() { return draftId ?? submittedDraft?.payload.request_id; },
  get source() { return source; },
  get sending() { return sending; },
  pagehide() {
   if (draftId) liveSends.delete(draftId);
   if (!sending) discardCapture();
   if (!sending && dialog.open && (words.value || images.length)) saveEdit();
  },
  pageshow() { if (dialog.open) startCapture(); },
 };
 return draft;
}

 drafts.push(bindDraft(original));
 function newDraft() {
  const dialog = template.cloneNode(true), suffix = '-' + (++nextDraft);
  dialog.dataset.newItemDraft = '';
  dialog.id += suffix;
  for (const element of dialog.querySelectorAll('[id]')) element.id += suffix;
  for (const attr of ['aria-labelledby', 'aria-describedby', 'for'])
   for (const element of [dialog, ...dialog.querySelectorAll('[' + attr + ']')]) {
    if (element.hasAttribute(attr))
     element.setAttribute(attr, element.getAttribute(attr).split(' ').map(id => id + suffix).join(' '));
   }
  original.after(dialog);
  const draft = bindDraft(dialog, true);
  drafts.push(draft);
  return draft;
 }
 window.addEventListener('pagehide', () => drafts.forEach(draft => draft.pagehide()));
 function pageLauncher() {
  const trigger = document.querySelector('[data-page-owner] [data-owner-new]');
  return {trigger, page: trigger?.closest('[data-page-owner]').dataset.pageOwner ?? ''};
 }
 async function resumeSubmittedDrafts() {
  try {
   if (!Object.keys(sessionStorage).some(key => key === submittedKey || key.startsWith(submittedPrefix))) return;
  } catch (_) { return; }
  for (;;) {
   const draft = drafts.find(draft => !draft.sending && !draft.source && !draft.id) || newDraft();
   if (!await draft.resumeSubmittedDraft()) return;
  }
 }
 const resendDrafts = () => drafts.forEach(draft => draft.resendNow());
 window.addEventListener('online', resendDrafts);
 document.addEventListener('visibilitychange', () => { if (!document.hidden) resendDrafts(); });
 window.addEventListener('pageshow', event => {
  if (event.persisted) return drafts.forEach(draft => draft.pageshow());
  void resumeSubmittedDrafts();
  if (performance.getEntriesByType('navigation')[0]?.type !== 'reload') return;
  const {trigger, page} = pageLauncher();
  if (page && storedEdit('page:' + page)?.open) openDraft(trigger, page, 'page:' + page);
 });
 function openDraft(trigger, page, key, options) {
  const active = drafts.find(draft => draft.dialog.open && draft.dialog.contains(trigger));
  if (!active && drafts.some(draft => draft.dialog.open)) return null;
  const available = drafts.filter(draft => !draft.sending);
  const draft = active || available.findLast(draft => draft.source === key)
   || available.findLast(draft => !draft.source) || newDraft();
  void draft.open(trigger, page, key, options);
  return draft.dialog;
 }
 window.reviewNewItem = {
  open: ({trigger, kind = 'question', recipientPage, evidence: capture, tipPreview: shownTip, laterEvidence}) =>
   openDraft(trigger, '', 'step:' + capture.step_id, {kind, recipientPage, capture, shownTip, laterEvidence}),
  evidenceLimits: Object.freeze(limits.buildEvidence)
 };
 document.addEventListener('click', event => {
  const trigger = event.target.closest('[data-owner-new]');
  const page = trigger?.closest('[data-page-owner]')?.dataset.pageOwner;
  if (page) openDraft(trigger, page, 'page:' + page);
 });
})();'''
