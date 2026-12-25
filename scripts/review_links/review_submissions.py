"""Store items sent from the New item dialog and their replies."""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from importlib import import_module
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum, StrEnum
from functools import cache
from pathlib import Path
from typing import NotRequired, Protocol, TypedDict, cast

from scripts.list_stop.admission import admitted
from scripts.production import list_destination, list_records, workflow
from scripts.agents.remote import local_machine, this_machine
from scripts.lib import atomic_file, conf
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lib.user_zone import user_zone
from scripts.production.new_records import ListFilingRoute as ListFilingRoute, NoListFiling as NoListFiling
from scripts.production import (
    investigation, issues, list_settings, proposal_issue, record_store, staff, unrouted_alert, update_registration,
)
from scripts.production.issues import Issue
from scripts.production.production_doc import WRAPPED, Refusal
from scripts.production.record_store import SubmissionConflict as SubmissionConflict, SubmissionError as SubmissionError
from scripts.review_links import (
    delivery_stops, image_store, list_draft, new_item_dialog, page_frame, question_record, reply_proofs, reply_tokens, review_events,
    review_later, review_link,
)
from scripts.review_links.new_item_dialog import (
    KEY_PREFIX as KEY_PREFIX, NATIVE_ID_PREFIX, check_recipient_id,
    ScopedSubmissionKey, read_submission_key, require_request_binding, submission_key as submission_key,
    IMAGE_FORMATS, ImageReference, NewItemLimits, NoBugPageState,
    read_kind, read_request_id, read_words,
    ByRequestId, BuildCell as BuildCell, BuildStepEvidence as BuildStepEvidence, Evidence as Evidence,
    MemoryReading as MemoryReading,
    MemorySegment as MemorySegment, MemoryTone as MemoryTone, NewItemRequest as NewItemRequest,
    NoEvidence as NoEvidence, PastedImage as PastedImage, ReviewSubmission as ReviewSubmission,
    SubmissionKind as SubmissionKind,
    TipCaption as TipCaption, TipDetail as TipDetail, TipField as TipField,
    read_evidence as read_evidence, read_request as read_request,
)
from scripts.review_links.list_draft import (
    ListAssignmentNotice as ListAssignmentNotice, ListDraftClaim as ListDraftClaim,
    ListDraftOrigin as ListDraftOrigin, NewItemDraft as NewItemDraft, NoNewItemDraft as NoNewItemDraft,
)
from scripts.production.development_roles import base_kind, is_test_kind, staff_kind

DRAFT_ID = re.compile(r"r2-[0-9a-f]{32}")
BROWSER_DRAFT_ID = re.compile(r"r6-[0-9a-f]{32}")
LEGACY_DRAFT_BINDING = re.compile(r"(r2-[0-9a-f]{32})-.+")
BROWSER_DRAFT_BINDING = re.compile(r"(r6-[0-9a-f]{32})-.+")
# A words box with pictures and no words saves this line.
PICTURE_MARKER = re.compile(r"\s*Image:\s*")
PAGE_SCREENSHOT = ImageReference("000000000000", "image.png")


def is_draft_id(value: object) -> bool:
    return isinstance(value, str) and BROWSER_DRAFT_ID.fullmatch(value) is not None


def title_for_kind(kind: SubmissionKind, words: str) -> str:
    if kind == SubmissionKind.QUESTION:
        return submission_title(words, limit=conf.read_or_repository("production").whole("question_title_max_chars"))
    return submission_title(words)


def submission_title(words: str, *, limit: int = 120) -> str:
    """Use the first nonempty line. Include the ellipsis in the limit."""
    line = next(line.strip() for line in words.splitlines() if line.strip())
    line = re.sub(rf"(^|: ){PICTURE_MARKER.pattern}$", r"\1Picture", line)
    if len(line) <= limit:
        return line
    end = limit - 1
    cut = line[:end] if line[end].isspace() else re.sub(r"\s+\S*$", "", line[:end])
    # A cut with only punctuation keeps the characters.
    return (cut.rstrip(" ,;:-") or line[:end].rstrip()) + "…"


@dataclass(frozen=True)
class CurrentBrowserDraftToken:
    digest: str = field(repr=False)


@dataclass(frozen=True)
class BrowserDraftRecoveryToken:
    digest: str = field(repr=False)


type BrowserDraftAuthorization = CurrentBrowserDraftToken | BrowserDraftRecoveryToken
_browser_draft_token: ContextVar[BrowserDraftAuthorization | None] = ContextVar("browser_draft_token", default=None)


@contextmanager
def browser_draft_token(authorization: BrowserDraftAuthorization) -> Generator[None]:
    """Use the HTTP token for this browser draft only."""
    scope = _browser_draft_token.set(authorization)
    try:
        yield
    finally:
        _browser_draft_token.reset(scope)


@dataclass(frozen=True)
class SubmissionAddress:
    """The request identity and its original recipient."""
    kind: SubmissionKind
    recipient_id: staff.StaffId
    request_id: str


class DraftDeliveryReplay(StrEnum):
    """Which Send protocol can resume delivery for the saved draft."""

    LEGACY_RECEIPT = "legacy"
    SAME_SEND = "same-send"
    LIST_DRAFT = "list-draft"


@dataclass(frozen=True)
class NativeSubmissionDestination:
    """The native location and ID selected for a request."""
    id: str
    kind: SubmissionKind
    recipient_id: staff.StaffId
    request_id: str
    payload_hash: str
    path: Path
    original_path: Path
    owner: staff.StaffId
    browser_token_digest: str = field(default="", kw_only=True, repr=False)
    has_capture_intent: bool = field(default=False, kw_only=True)
    draft_delivery_replay: DraftDeliveryReplay = field(default=DraftDeliveryReplay.LEGACY_RECEIPT, kw_only=True)

    @property
    def address(self) -> SubmissionAddress:
        return SubmissionAddress(self.kind, self.recipient_id, self.request_id)


@dataclass(frozen=True)
class MoveContentDigests:
    """The digests of both copies when the move was planned."""

    source: str
    destination: str


@dataclass(frozen=True)
class MissingMoveDigests:
    """The move journal lacks a digest for one or both copies."""


@dataclass(frozen=True)
class SubmissionMove(NativeSubmissionDestination):
    """A native transfer that can resume before or after source removal."""

    source: Path
    source_owner: staff.StaffId
    digests: MoveContentDigests | MissingMoveDigests


@dataclass(frozen=True)
class ListCommandAssignee:
    """The staff member the command names for the List row."""

    id: staff.StaffId


class ListWindowAssignee(Enum):
    RECIPIENT = "recipient"


class NewItemAuthor(Enum):
    DECIDING_USER = "nate"


@dataclass(frozen=True)
class InitialDelivery:
    """File a console item and send its first message."""

    evidence_origin: str = ""
    list_assignee: ListCommandAssignee | ListWindowAssignee = ListWindowAssignee.RECIPIENT
    author: staff.StaffRow | NewItemAuthor = NewItemAuthor.DECIDING_USER

    def command_source(self, notice: new_item_dialog.SubmissionNotice) -> str:
        filing = new_item_dialog.command_filing(notice)
        if isinstance(filing, new_item_dialog.CommandFiling):
            return filing.source
        name = self.author.name if isinstance(self.author, staff.StaffRow) else self.author.value
        return f"{name} via /new_item"


@dataclass(frozen=True)
class MovedQuestionDelivery(InitialDelivery):
    """Use the owner of the stored record for a question from an old form."""


@dataclass(frozen=True)
class NoInitialDelivery:
    """File the native record without scheduling its first message."""


NO_INITIAL_DELIVERY = NoInitialDelivery()


def list_command_assignee(value: object) -> ListCommandAssignee:
    if not isinstance(value, str):
        raise SubmissionError("Invalid List assignee ID.")
    identity = staff.StaffId(value)
    check_recipient_id(identity)
    return ListCommandAssignee(identity)


type NativeSubmittedRecord = update_registration.QuestionRecord | Issue | investigation.Investigation


def native_origin(record: NativeSubmittedRecord) -> new_item_dialog.SubmissionOrigin:
    """Read the typed origin from a native record."""
    if isinstance(record, update_registration.QuestionRecord):
        return (update_registration.review_submission(record) if "review_submission" in record.item
                else new_item_dialog.NoReviewSubmission())
    if isinstance(record, Issue):
        return proposal_issue.review_submission(record)
    return record.submission


@dataclass(frozen=True)
class QuestionResponse:
    """The latest answer to a Question from New item."""

    question: str
    answer: str
    answered_at: datetime | None


def question_response(record: update_registration.QuestionRecord,
                      log: tuple[review_events.ReviewLog, ...]) -> QuestionResponse | None:
    fields = record.item
    exchanges = fields.get("followups", [])
    if "review_submission" not in fields or "followup" in fields or not exchanges:
        return None
    answer = exchanges[-1]["reply"]
    answered_at = next((event.time for event in reversed(log)
                        if event.who == record.owner and event.words == "Answer: " + answer), None)
    return QuestionResponse(fields.get("question", exchanges[0]["followup"]), answer, answered_at)


@dataclass(frozen=True)
class VerifiedAttachments:
    """Every saved attachment is available."""


@dataclass(frozen=True)
class UnavailableAttachments:
    """The saved attachments that this retry could not restore."""

    references: tuple[ImageReference, ...]


@dataclass(frozen=True)
class UncheckedAttachments:
    """A record lookup did not check its attachments."""


type SavedAttachments = VerifiedAttachments | UnavailableAttachments | UncheckedAttachments


@dataclass(frozen=True)
class SavedSubmission(NativeSubmissionDestination):
    """The receipt for a completed native write."""

    record: NativeSubmittedRecord = field(compare=False)
    reused: bool = field(default=False, compare=False)
    attachments: SavedAttachments = field(kw_only=True, compare=False)
    details: ReviewSubmission = field(kw_only=True, compare=False, repr=False)

    @property
    def words(self) -> str:
        match self.record:
            case update_registration.QuestionRecord(item=item):
                return item.get("question", item["text"])
            case investigation.Investigation(question=question):
                return question
            case Issue(path=path) as issue:
                if issue.value("record_key"):
                    return issue.value("body")
                text = path.read_text(encoding="utf-8").removeprefix("---\n")
                return text.partition("\n---\n")[2].removeprefix("\n").removesuffix("\n")

    @property
    def key(self) -> str:
        return submission_key(self.kind, self.recipient_id, self.id, self.request_id)

    @property
    def awaiting_reply(self) -> bool:
        return _awaiting_reply(self.record)

    @property
    def reply_token(self) -> str:
        return self.details.reply_token if self.awaiting_reply else ""


def _awaiting_reply(record: NativeSubmittedRecord) -> bool:
    match record:
        case update_registration.QuestionRecord():
            return update_registration.pending_review_reply(record)
        case Issue():
            return proposal_issue.pending_review_reply(record)
        case investigation.Investigation():
            return investigation.awaits_reply(record)


@dataclass(frozen=True)
class EditedSubmission(SavedSubmission):
    """The draft already names a saved item."""


@dataclass(frozen=True)
class ListDraftFiling:
    """The fields and capture prepared for the first filing of a List draft."""

    request: NewItemRequest
    screenshot: new_item_dialog.SubmissionScreenshot
    capture_requested: bool
    refusal: SubmissionError | None = None


@dataclass(frozen=True)
class RequestedListPreview:
    """A preview the sender selected for the List draft."""

    key: str


class NoRequestedListPreview(Enum):
    ABSENT = "no requested preview"


type ListPreviewRequest = RequestedListPreview | NoRequestedListPreview


@dataclass(frozen=True)
class ListDraftSend:
    """Read a List draft for filing or verify a retry against the saved item."""

    request_id: str
    prepare: Callable[[NewItemLimits], ListDraftFiling]
    check_first_send: Callable[[], None] = lambda: None
    preview: ListPreviewRequest = NoRequestedListPreview.ABSENT
    verify_author: Callable[[], staff.StaffRow] | NewItemAuthor = NewItemAuthor.DECIDING_USER


@dataclass(frozen=True)
class _ImageUpload:
    reference: ImageReference
    extension: str
    data: bytes

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def _decode_images(images: tuple[PastedImage, ...], limits: NewItemLimits) -> tuple[_ImageUpload, ...]:
    if len(images) > limits.images:
        raise SubmissionError(f"Paste up to {limits.images} images.")
    uploads: list[_ImageUpload] = []
    total = 0
    for image in images:
        extension = IMAGE_FORMATS.get(image.media_type)
        if extension is None:
            raise SubmissionError("Paste PNG, JPEG, GIF or WebP images.")
        if len(image.base64_data) > limits.base64_image_chars:
            raise SubmissionError(f"Each image must be at most {limits.image_bytes} bytes.")
        try:
            data = base64.b64decode(image.base64_data, validate=True)
        except (binascii.Error, ValueError):
            raise SubmissionError("The pasted image data is invalid.") from None
        if not data or len(data) > limits.image_bytes:
            raise SubmissionError(f"Each image must contain at most {limits.image_bytes} bytes of image data.")
        total += len(data)
        if total > limits.total_image_bytes:
            raise SubmissionError(f"The pasted images must total at most {limits.total_image_bytes} bytes.")
        reference = ImageReference(f"{len(uploads) + 1:012x}", f"image.{extension}")
        uploads.append(_ImageUpload(reference, extension, data))
    return tuple(uploads)


# ImageMagick refuses a longer side, and an area at or above the area limit. The crop tool of the page makes its picture fit.
PICTURE_SIDE_PIXELS = 8192
PICTURE_AREA_PIXELS = 32_000_000


def _identify_image(extension: str, path: Path) -> subprocess.CompletedProcess[bytes]:
    # Q16-HDRI uses 4 bytes per channel. PNG can hold the RGB and RGBA caches at the same time.
    cache_bytes = str(PICTURE_AREA_PIXELS * (3 + 4) * 4)
    return subprocess.run(
        ["magick", "identify", "-regard-warnings", "-limit", "width", str(PICTURE_SIDE_PIXELS),
         "-limit", "height", str(PICTURE_SIDE_PIXELS), "-limit", "area", str(PICTURE_AREA_PIXELS),
         "-limit", "list-length", "32", "-limit", "memory", cache_bytes,
         "-limit", "map", cache_bytes, "-limit", "disk", "0",
         "-format", "%m\n", f"{extension}:{path}"],
        # The resource limits bound the work, and the time limit only ends a stuck check.
        # Under load ImageMagick can take seconds to start, so the check gets the page request time.
        capture_output=True, timeout=conf.read_or_repository("review_links").whole("page_request_timeout_seconds"),
        check=False)


def _validate_image(upload: _ImageUpload) -> None:
    try:
        with tempfile.NamedTemporaryFile(prefix="review-image-") as source:
            path = Path(source.name)
            _ = source.write(upload.data)
            source.flush()
            result = _identify_image(upload.extension, path)
    except subprocess.TimeoutExpired:
        raise SubmissionError("The pasted image could not be read in time.") from None
    if result.returncode:
        lines = [line for line in result.stderr.decode(errors="replace").splitlines() if line]
        refused = next((line for line in lines if "@ error/" in line or
                        not re.fullmatch(r"[^:]+: iCCP:.*? @ warning/png\.c/\S+", line)), "")
        if refused or not lines:
            reason = refused
            display_path = os.fsencode(path).decode(errors="replace")
            for quote in ("`", "'"):
                quoted_path = f"{quote}{display_path}'"
                reason = reason.replace(f" {quoted_path}", "").replace(quoted_path, "")
            reason = re.sub(r"^[\w.-]+: | @ (?:warning|error)/.*$", "", reason).strip().removesuffix(".")
            reason = reason or f"ImageMagick exited with status {result.returncode}"
            raise SubmissionError(f"The pasted image could not be read: {reason}.")
    names = result.stdout.decode("ascii", errors="replace").splitlines()
    if not names:
        raise SubmissionError("The pasted image could not be read: ImageMagick did not report an image format.")
    expected = upload.extension.upper()
    for name in names:
        if name != expected:
            raise SubmissionError(f"The pasted image is a {name}, not a {expected}.")


PASTED_IMAGE_NAME = re.compile(r"[0-9a-f]{20}\.(?:png|jpeg|gif|webp)")


def save_pasted_image(media_type: str, base64_data: str) -> Path:
    """Check one image pasted into a words box and save it under the start of its digest. Return the saved file."""
    upload, = _decode_images((PastedImage(media_type, base64_data),), new_item_dialog.read_new_item_limits())
    return _store_checked_image(upload)


def save_picture_bytes(media_type: str, data: bytes) -> Path:
    """Use the same file and format checks as an inline paste."""
    extension = IMAGE_FORMATS.get(media_type)
    if extension is None:
        raise SubmissionError("Paste PNG, JPEG, GIF or WebP images.")
    limit = new_item_dialog.read_new_item_limits().image_bytes
    if len(data) > limit:
        raise SubmissionError(f"The picture exceeds {limit} bytes.")
    if not data:
        raise SubmissionError("The browser could not read the picture.")
    return _store_checked_image(_ImageUpload(ImageReference("000000000001", f"image.{extension}"), extension, data))


def _store_checked_image(upload: _ImageUpload) -> Path:
    _validate_image(upload)
    return _store_pasted_image(upload.data, upload.extension)


def _store_pasted_image(data: bytes, extension: str) -> Path:
    folder = pasted_image_folder()
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{hashlib.sha256(data).hexdigest()[:20]}.{extension}"
    if not target.is_file():
        atomic_file.write_bytes_atomic(target, data, mode=0o600)
    return target


def pasted_image_folder() -> Path:
    """Name the folder of images pasted into console words boxes."""
    return _attachment_root() / "pasted"


def pasted_image_file(name: str) -> Path | None:
    """Return a saved pasted image by its file name, or None for a name that is not one."""
    if PASTED_IMAGE_NAME.fullmatch(name) is None:
        return None
    path = pasted_image_folder() / name
    return path if path.is_file() else None


def _attachment_root(snapshot_root: Path | None = None) -> Path:
    snapshot_root = (review_link.review_root() if snapshot_root is None else snapshot_root).resolve()
    configured = conf.read_or_repository("review_links").text("review_attachments_root")
    root = (snapshot_root.parent / Path(configured).expanduser()).resolve()
    if root.is_relative_to(snapshot_root) or root.is_relative_to(record_store.state_root().resolve()):
        raise OSError("The Review attachment root must be outside the snapshot and staff state roots.")
    return root


def _request_folder(request_id: str) -> Path:
    identity = read_request_id(request_id)
    draft = LEGACY_DRAFT_BINDING.fullmatch(identity) or BROWSER_DRAFT_BINDING.fullmatch(identity)
    return _attachment_root() / (draft[1] if draft else identity)


def image_folder(item: SavedSubmission | ReviewSubmission) -> Path:
    """Return the private folder for the image IDs on the native record."""
    return _request_folder(item.request_id) / "images"


def _save_images(folder: Path, request: NewItemRequest, uploads: tuple[_ImageUpload, ...]) -> None:
    references = tuple(upload.reference for upload in uploads)
    if not references:
        return
    images = folder / "images"
    if images.exists():
        for reference, upload in zip(references, uploads, strict=True):
            if (images / reference.id / reference.file).read_bytes() != upload.data:
                raise OSError("A saved Review image does not match the request.")
        return

    # Publish the complete image batch with one rename.
    with tempfile.TemporaryDirectory(prefix=".stage-", dir=folder) as temporary:
        workspace = Path(temporary)
        stage = workspace / "images"
        for reference, upload in zip(references, uploads, strict=True):
            if reference != PAGE_SCREENSHOT:
                _validate_image(upload)
            source = workspace / reference.file
            atomic_file.write_bytes_atomic(source, upload.data, mode=0o600)
            _ = image_store.register_file(source, stage, owner=request.recipient_id,
                                          subject="Review request " + request.request_id, identity=reference.id, private=True)
        atomic_file.sync_folder(stage)
        _ = stage.rename(images)
        atomic_file.sync_folder(folder)


def _restore_saved_image(images: Path, saved: NativeSubmissionDestination, upload: _ImageUpload) -> None:
    if upload.reference != PAGE_SCREENSHOT:
        _validate_image(upload)
    folder = images / upload.reference.id
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_file.write_bytes_atomic(folder / upload.reference.file, upload.data, mode=0o600)
    if not (folder / image_store.RECORD).is_file():
        image_store.write_record(folder, {
            "id": upload.reference.id, "file": upload.reference.file, "title": "", "look_for": [], "owner": saved.recipient_id,
            "subject": "Review request " + saved.request_id,
            "registered_at": datetime.now(UTC).isoformat(timespec="seconds"),
        })
    atomic_file.sync_folder(images)
    atomic_file.sync_folder(images.parent)


def _verify_saved_images(saved: NativeSubmissionDestination, record: NativeSubmittedRecord,
                         retry_uploads: tuple[_ImageUpload, ...], *, payload_matches: bool
                         ) -> VerifiedAttachments | UnavailableAttachments:
    details = native_origin(record)
    if not isinstance(details, ReviewSubmission):
        raise OSError(f"Cannot read the native Review origin for {saved.id}.")
    total_image_bytes = new_item_dialog.read_saved_item_limits().total_image_bytes
    images = image_folder(details)
    originals = dict(details.image_digests)
    candidates = {upload.reference: upload for upload in retry_uploads}
    missing: list[ImageReference] = []
    for reference in details.images:
        folder = images / reference.id
        path = folder / reference.file
        metadata = folder / image_store.RECORD
        if any(entry.is_symlink() for entry in (images, folder, path, metadata)):
            missing.append(reference)
            continue
        try:
            description = image_store.read_record(folder)
        except FileNotFoundError:
            description = None
        except ValueError:
            missing.append(reference)
            continue
        if description is not None and description["file"] != reference.file:
            missing.append(reference)
            continue
        digest = originals.get(reference.id)
        try:
            with path.open("rb") as stream:
                data = stream.read(total_image_bytes + 1)
        except FileNotFoundError:
            data = b""
        if description is not None and 0 < len(data) <= total_image_bytes:
            if digest is not None:
                if hashlib.sha256(data).hexdigest() == digest:
                    continue
            else:
                try:
                    _validate_image(_ImageUpload(reference, Path(reference.file).suffix.removeprefix("."), data))
                except SubmissionError:
                    pass
                else:
                    continue
        upload = candidates.get(reference)
        matches = upload is not None and (upload.digest == digest if digest is not None else payload_matches)
        if not matches or upload is None:
            missing.append(reference)
            continue
        _restore_saved_image(images, saved, upload)
    return UnavailableAttachments(tuple(missing)) if missing else VerifiedAttachments()


@dataclass(frozen=True)
class NoRequestFile:
    """The request has no file at this location."""


@dataclass(frozen=True)
class PendingFiling:
    """The request payload is fixed but has no planned native record yet."""
    payload_hash: str


@dataclass(frozen=True)
class ListItemDestination:
    id: str
    claim: ListDraftClaim
    confirmed: tuple[staff.StaffId, ...] = ()

    @property
    def payload_hash(self) -> str:
        return self.claim.payload_hash

    @property
    def pending_notices(self) -> tuple[ListAssignmentNotice, ...]:
        return tuple(notice for notice in self.claim.notices if notice.recipient not in self.confirmed)


class DraftAlreadyFiled(SubmissionConflict):
    def __init__(self, identity: str) -> None:
        super().__init__(f"This item was already filed as {identity}. Any change after that Send was not sent.")
        self.id: str = identity


class DraftPending(SubmissionConflict):
    def __init__(self) -> None:
        super().__init__("Retry the original Send for this draft.")


@dataclass(frozen=True)
class UnreadableRequestFile:
    """The request file exists but cannot supply a lookup hint."""

    error: OSError


_NO_REQUEST_FILE = NoRequestFile()
type FilingDestination = NativeSubmissionDestination | ListItemDestination
type RequestFile = FilingDestination | PendingFiling | NoRequestFile | UnreadableRequestFile


def _list_request_file(path: Path, fields: dict[str, object], payload_hash: str) -> ListItemDestination:
    claim = list_draft.read_claim(fields, payload_hash)
    identity = fields.get("id")
    confirmed = fields.get("confirmed", [])
    if (path.name not in ("pending.json", "receipt.json") or not isinstance(identity, str)
            or not re.fullmatch(r"L[1-9][0-9]*", identity) or not isinstance(confirmed, list)):
        raise ValueError("Invalid List receipt.")
    recipients = cast(list[object], confirmed)
    if not all(isinstance(recipient, str) for recipient in recipients):
        raise ValueError("Invalid List receipt recipients.")
    return ListItemDestination(identity, claim, tuple(staff.StaffId(recipient) for recipient in cast(list[str], recipients)))


def _read_request_file(path: Path, request_id: str) -> RequestFile:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoRequestFile()
    except (ValueError, UnicodeError) as error:
        raise OSError(f"Cannot read the Review request file at {path}.") from error

    if isinstance(value, dict):
        fields = cast(dict[str, object], value)
        payload_hash = fields.get("payload_hash", fields.get("fingerprint"))
        if isinstance(payload_hash, str) and re.fullmatch(r"[0-9a-f]{64}", payload_hash):
            if fields.get("destination") == "list":
                try:
                    if not new_item_dialog.SCHEDULED_DRAFT_ID.fullmatch(request_id):
                        raise ValueError("Invalid Scheduled draft ID.")
                    return _list_request_file(path, fields, payload_hash)
                except ValueError as error:
                    raise OSError(f"Cannot read the Review request file at {path}.") from error
            if fields.keys() == {"payload_hash"} and path.name == "pending.json":
                return PendingFiling(payload_hash)
            kind, recipient = fields.get("kind"), fields.get("recipient")
            owner = fields.get("owner", recipient)
            identity, native_path = fields.get("id"), fields.get("path")
            original_path = fields.get("original_path", native_path)
            token_digest = fields.get("browser_token_digest", "")
            if (isinstance(kind, str) and kind in SubmissionKind and isinstance(recipient, str)
                    and isinstance(owner, str) and isinstance(identity, str) and isinstance(native_path, str)
                    and isinstance(original_path, str) and isinstance(token_digest, str)
                    and ("browser_token_digest" not in fields or re.fullmatch(r"[0-9a-f]{64}", token_digest))):
                kind = SubmissionKind(kind)
                if (re.fullmatch(NATIVE_ID_PREFIX[kind] + r"[1-9][0-9]*", identity)
                        and Path(native_path).is_absolute() and Path(original_path).is_absolute()):
                    filing_owner = staff.StaffId(owner)
                    try:
                        check_recipient_id(filing_owner)
                        check_recipient_id(staff.StaffId(recipient))
                    except SubmissionError as error:
                        raise OSError(f"Cannot read the Review request file at {path}.") from error
                    if path.name == "list-capture-target.json" or "request_id" in fields:
                        request_id = read_request_id(fields.get("request_id"))
                        require_request_binding(kind, staff.StaffId(recipient), request_id)
                    elif DRAFT_ID.fullmatch(request_id) or BROWSER_DRAFT_ID.fullmatch(request_id):
                        request_id = f"{request_id}-{kind}-{recipient}"
                    location = (identity, kind, staff.StaffId(recipient), request_id,
                                payload_hash, Path(native_path), Path(original_path), filing_owner)
                    has_capture_intent = fields.get("capture_intent") == "yes"
                    try:
                        draft_delivery_replay = DraftDeliveryReplay(fields.get("draft_delivery_replay", "legacy"))
                    except ValueError as error:
                        raise OSError(f"Cannot read the Review request file at {path}.") from error
                    if path.name == "move.json":
                        source, source_owner = fields.get("source"), fields.get("source_owner")
                        if not (isinstance(source, str) and Path(source).is_absolute() and isinstance(source_owner, str)):
                            raise OSError(f"Cannot read the Review move at {path}.")
                        former = staff.StaffId(source_owner)
                        check_recipient_id(former)
                        source_digest, destination_digest = fields.get("source_digest"), fields.get("destination_digest")
                        digests = (MoveContentDigests(source_digest, destination_digest)
                                   if isinstance(source_digest, str) and re.fullmatch(r"[0-9a-f]{64}", source_digest)
                                   and isinstance(destination_digest, str) and re.fullmatch(r"[0-9a-f]{64}", destination_digest)
                                   else MissingMoveDigests())
                        return SubmissionMove(*location, Path(source), former, digests,
                                              browser_token_digest=token_digest, has_capture_intent=has_capture_intent,
                                              draft_delivery_replay=draft_delivery_replay)
                    return NativeSubmissionDestination(*location, browser_token_digest=token_digest,
                                                       has_capture_intent=has_capture_intent,
                                                       draft_delivery_replay=draft_delivery_replay)
    raise OSError(f"Cannot read the Review request file at {path}.")


@dataclass(frozen=True)
class SubmissionFingerprints:
    """Compare a new Send with the current and former receipt formats."""

    current: str
    former: str = ""

    def matches(self, digest: str) -> bool:
        return digest == self.current or digest == self.former


def _check_same_request(saved: NativeSubmissionDestination | PendingFiling, request: NewItemRequest,
                        fingerprints: SubmissionFingerprints, *, draft: bool = False) -> None:
    if not fingerprints.matches(saved.payload_hash) or (isinstance(saved, NativeSubmissionDestination)
            and (saved.kind != request.kind or saved.recipient_id != request.recipient_id)):
        if draft:
            raise OSError(f"The Review fingerprint does not match request {request.request_id}.")
        raise SubmissionConflict("This request ID already has different item data.")


def _image_fingerprints(uploads: tuple[_ImageUpload, ...]) -> tuple[tuple[str, str], ...]:
    return tuple((upload.extension, upload.digest) for upload in uploads)


def _fingerprint(payload: list[object], *,
                 notice: new_item_dialog.Notice = new_item_dialog.DefaultSubmissionNotice.FILED_KIND_FROM_REVIEW) -> str:
    if isinstance(notice, new_item_dialog.SubmissionNotice):
        payload = [*payload, notice.fields()]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _legacy_draft_fingerprint(request_id: str, request: NewItemRequest, words: str,
                              uploads: tuple[_ImageUpload, ...]) -> str:
    return _fingerprint([request_id, request.kind, words, _image_fingerprints(uploads)], notice=request.notice)


def _submission_fingerprints(request: NewItemRequest, words: str, uploads: tuple[_ImageUpload, ...]
                             ) -> SubmissionFingerprints:
    content: list[object] = [request.kind, words, new_item_dialog.evidence_fields(request.evidence), _image_fingerprints(uploads)]
    routing: list[object] = []
    if request.page_recipient != new_item_dialog.PageRecipient.PAGE_OWNER:
        routing.append(request.page_recipient)
    if request.page_recipient == new_item_dialog.PageRecipient.PRODUCER:
        routing.append(new_item_dialog.assignment_id(request.assignment))
    current = _fingerprint([*content, *routing], notice=request.notice)
    if not request.page:
        return SubmissionFingerprints(current)
    page = "list" if new_item_dialog.is_list_submission_page(request.page) else request.page
    return SubmissionFingerprints(current, _fingerprint([*content, page, *routing], notice=request.notice))


def _write_request_file(path: Path, fields: Mapping[str, object]) -> None:
    atomic_file.write_text_atomic(path, json.dumps(fields) + "\n", new_file_mode=0o600)


def _write_location(path: Path, destination: FilingDestination) -> None:
    if isinstance(destination, ListItemDestination):
        _write_request_file(path, {"destination": "list", **destination.claim.fields(),
                                   "id": destination.id, "confirmed": destination.confirmed})
        return
    fields: dict[str, object] = {"destination": "native","id": destination.id, "kind": destination.kind,
              "recipient": destination.recipient_id, "path": str(destination.path),
              "original_path": str(destination.original_path), "payload_hash": destination.payload_hash}
    if destination.owner != destination.recipient_id:
        fields["owner"] = destination.owner
    if destination.browser_token_digest:
        fields["browser_token_digest"] = destination.browser_token_digest
    if destination.has_capture_intent:
        fields["capture_intent"] = "yes"
    if destination.draft_delivery_replay is not DraftDeliveryReplay.LEGACY_RECEIPT:
        fields["draft_delivery_replay"] = destination.draft_delivery_replay
    draft_id = path.parent.name
    if path.name == "list-capture-target.json" or (
            is_draft_id(draft_id) and _is_earlier_native_draft(path.parent, destination)):
        fields["request_id"] = destination.request_id
    if isinstance(destination, SubmissionMove):
        fields.update(source=str(destination.source), source_owner=destination.source_owner)
        if path.name == "move.json" and isinstance(destination.digests, MoveContentDigests):
            fields.update(source_digest=destination.digests.source, destination_digest=destination.digests.destination)
    _write_request_file(path, fields)


def _hint_paths(address: SubmissionAddress, hint: RequestFile) -> tuple[Path, ...]:
    if isinstance(hint, NativeSubmissionDestination) and hint.address == address:
        return tuple(dict.fromkeys((hint.path, hint.original_path)))
    return ()


def _read_location_hint(folder: Path, *, receipt_only: bool = False) -> RequestFile:
    receipt = _read_request_file(folder / "receipt.json", folder.name)
    if receipt_only or not isinstance(receipt, NoRequestFile):
        return receipt
    pending = _read_request_file(folder / "pending.json", folder.name)
    if not isinstance(pending, NoRequestFile):
        return pending
    return _read_request_file(folder / "moved.json", folder.name)


def _request_hint(address: SubmissionAddress, *, receipt_only: bool = False) -> RequestFile:
    folder = _request_folder(address.request_id)
    try:
        return _read_location_hint(folder, receipt_only=receipt_only)
    except OSError as error:
        return UnreadableRequestFile(error)


def _is_investigation(address: SubmissionAddress) -> bool:
    return address.kind in (SubmissionKind.BUG, SubmissionKind.INVESTIGATION)


@dataclass(frozen=True)
class LocatedSubmission:
    """The matching request metadata read from a native record."""
    destination: NativeSubmissionDestination
    details: ReviewSubmission
    record: NativeSubmittedRecord

    def saved(self) -> SavedSubmission:
        """Return the native record with its stable request location."""
        return _saved_submission(self.destination, self.record, attachments=UncheckedAttachments())


@dataclass(frozen=True)
class NoNativeSubmission:
    """No native record proves that this request was written."""


def _draft_address(kind: SubmissionKind, recipient: staff.StaffId, fingerprint: str) -> SubmissionAddress:
    return SubmissionAddress(kind, recipient, f"r4-{fingerprint}-{kind}-{recipient}")


def _former_page_draft_address(kind: SubmissionKind, recipient: staff.StaffId, fingerprint: str,
                              page: str) -> SubmissionAddress:
    binding = _fingerprint([fingerprint, page])
    return SubmissionAddress(kind, recipient, f"r5-{binding}-{kind}-{recipient}")


@dataclass(frozen=True)
class SubmissionLookup:
    """The file hint and the native result under the recipient locks."""

    hint: RequestFile
    native: LocatedSubmission | NoNativeSubmission
    members: staff.StaffSnapshot | None
    address: SubmissionAddress
    recipient: staff.StaffRow | None
    bind_draft: Callable[[], None] = lambda: None


@dataclass(frozen=True)
class MovedQuestionLookup(SubmissionLookup):
    """The locked recipient and route use the same staff record."""

    route: ListFilingRoute = field(kw_only=True)


@contextmanager
def _locked_request(address: SubmissionAddress, members: staff.StaffSnapshot | None = None, *,
                    for_send: bool = False, page: str = "", draft_fingerprint: str = "",
                    recovered: NativeSubmissionDestination | NoRequestFile = _NO_REQUEST_FILE,
                    search_owner_stores: bool = True,
                    list_recipient: staff.StaffId | None = None,
                    page_recipient: new_item_dialog.PageRecipient = new_item_dialog.PageRecipient.PAGE_OWNER
                    ) -> Generator[SubmissionLookup]:
    owners = {address.recipient_id}
    while True:
        with investigation.recipient_locks(*owners):
            current = members
            target = address
            recipient = None
            if page and draft_fingerprint:
                current = staff.snapshot()
                recipient = _send_recipient(address, page, current, page_recipient)
                if recipient.id not in owners:
                    owners.add(recipient.id)
                    continue
                list_owner = page == "list" or page_recipient == new_item_dialog.PageRecipient.LIST_OWNER
                binding = address.recipient_id if list_owner else recipient.id
                target = _draft_address(address.kind, binding, draft_fingerprint)

            hint = _request_hint(target)
            if isinstance(hint, (NoRequestFile, PendingFiling)) and isinstance(recovered, NativeSubmissionDestination):
                hint = recovered
            if list_recipient is not None and not _list_draft_matches(target, hint, list_recipient):
                yield SubmissionLookup(hint, NoNativeSubmission(), current, target, recipient)
                return
            if isinstance(hint, NativeSubmissionDestination) and hint.address == target:
                required = {hint.owner, target.recipient_id}
                if not owners.issuperset(required):
                    owners.update(required)
                    continue

            native: LocatedSubmission | NoNativeSubmission = NoNativeSubmission()
            # A draft gets a native location in pending.json before the write.
            find_native = not draft_fingerprint or isinstance(hint, NativeSubmissionDestination)
            if find_native:
                native = locate_native_submission(target, hint, members=current, search_stores=False)
            if isinstance(native, NoNativeSubmission):
                if for_send and recipient is None:
                    current = staff.snapshot()
                if find_native and search_owner_stores:
                    native = locate_native_submission(target, hint, members=current)
            required: set[staff.StaffId] = set()
            if isinstance(native, LocatedSubmission):
                required = {native.destination.owner}
            elif for_send and recipient is None:
                assert current is not None
                if not page:
                    required = set(investigation.owner_chain(address.recipient_id, current))
                    if not owners.issuperset(required):
                        owners.update(required)
                        continue
                recipient = _send_recipient(address, page, current, page_recipient)
                required = {recipient.id}
            if not owners.issuperset(required):
                owners.update(required)
                continue
            yield SubmissionLookup(hint, native, current, target, recipient)
            return


def _draft_binding(identity: str, kind: SubmissionKind, fingerprint: str, path: Path) -> SubmissionAddress:
    try:
        recipient = new_item_dialog.request_recipient(kind, identity)
    except SubmissionError as error:
        raise OSError(f"Cannot read the Review request at {path}.") from error
    standard = _draft_address(kind, recipient, fingerprint)
    if identity == standard.request_id or identity.startswith("r5-"):
        return SubmissionAddress(kind, recipient, identity)
    raise OSError(f"Cannot read the Review request at {path}.")


def _read_draft_marker(path: Path, kind: SubmissionKind, fingerprint: str) -> SubmissionAddress | None:
    try:
        identity = path.read_text(encoding="utf-8").rstrip("\n")
    except FileNotFoundError:
        return None
    return _draft_binding(identity, kind, fingerprint, path)


def _write_draft_marker(path: Path, address: SubmissionAddress) -> None:
    atomic_file.write_text_atomic(path, address.request_id + "\n", new_file_mode=0o600)


def _saved_draft(lookup: SubmissionLookup, *, list_recipient: staff.StaffId | None = None) -> LocatedSubmission | None:
    if list_recipient is not None and not _list_draft_matches(lookup.address, lookup.hint, list_recipient):
        return None
    if isinstance(lookup.native, LocatedSubmission):
        return lookup.native
    if isinstance(lookup.hint, UnreadableRequestFile):
        raise lookup.hint.error
    identity = lookup.address.request_id
    if (_request_folder(identity) / "receipt.json").is_file():
        raise OSError(f"Cannot find the native record for request {identity}.")
    return None


def _older_draft_bindings(folder: Path, kind: SubmissionKind, fingerprint: str,
                          members: staff.StaffSnapshot | None) -> dict[Path, SubmissionAddress]:
    addresses = [_draft_binding(path.name, kind, fingerprint, path)
                 for path in sorted(folder.parent.glob(f"{folder.name}-{kind}-*"))]
    for path in sorted([*folder.glob("page-*"), *folder.glob("binding-*")]):
        address = _read_draft_marker(path, kind, fingerprint)
        if address is not None:
            addresses.append(address)
    bindings: dict[Path, SubmissionAddress] = {}
    for address in dict.fromkeys(addresses):
        with _locked_request(address, members, draft_fingerprint=fingerprint) as lookup:
            saved = _saved_draft(lookup)
            if saved is not None and saved.destination.payload_hash == fingerprint:
                marker = folder / f"recipient-{saved.destination.owner}"
                if not marker.exists():
                    _ = bindings.setdefault(marker, address)
    return bindings


def _list_draft_matches(address: SubmissionAddress, hint: RequestFile, recipient: staff.StaffId) -> bool:
    if address.recipient_id == recipient:
        return True
    if isinstance(hint, NativeSubmissionDestination) and hint.address == address:
        return hint.owner == recipient
    return isinstance(hint, (NativeSubmissionDestination, UnreadableRequestFile))


def _list_draft_order(hint: RequestFile) -> tuple[bool, int]:
    # A move keeps the native ID. An unreadable receipt can hide a newer match.
    number = int(hint.id[1:]) if isinstance(hint, NativeSubmissionDestination) else 0
    return isinstance(hint, UnreadableRequestFile), number


def _list_draft_candidates(folder: Path, address: SubmissionAddress,
                           fingerprint: str) -> dict[SubmissionAddress, RequestFile]:
    hints: dict[SubmissionAddress, RequestFile] = {}
    markers = {path.name.removeprefix("page-list-"): path for path in folder.glob("page-list-*")}
    markers.update({path.name.removeprefix("binding-owner-"): path for path in folder.glob("binding-owner-*")})
    for owner, marker in (("", folder / "page-list"), *markers.items()):
        try:
            previous = _read_draft_marker(marker, address.kind, fingerprint)
        except (OSError, UnicodeError):
            if owner:
                bound = staff.StaffId(owner)
                canonical = _draft_address(address.kind, bound, fingerprint)
                legacy = _former_page_draft_address(address.kind, bound, fingerprint, "list")
                receipts = [_request_hint(binding, receipt_only=True) for binding in (canonical, legacy)]
                saved = [receipt for receipt in receipts if not isinstance(receipt, NoRequestFile)]
                # A receipt can prove that this binding belongs to another owner.
                if saved and all(isinstance(receipt, NativeSubmissionDestination) and receipt.payload_hash == fingerprint
                                 and not _list_draft_matches(receipt.address, receipt, address.recipient_id)
                                 for receipt in saved):
                    continue
            raise
        if previous is not None and previous not in hints:
            hints[previous] = _request_hint(previous)
    candidates = [previous for previous, hint in hints.items()
                  if _list_draft_matches(previous, hint, address.recipient_id)]
    candidates.sort(key=lambda previous: _list_draft_order(hints[previous]), reverse=True)
    return {previous: hints[previous] for previous in candidates}


def _page_draft_replays(marker: Path, address: SubmissionAddress, fingerprint: str, page: str,
                        selected: str) -> Iterator[SubmissionAddress]:
    legacy_marker = "page-" + page
    if selected:
        legacy_marker += f"-recipient-{selected}"
    folder = marker.parent
    old_binding = folder / f"binding-{_fingerprint([fingerprint, page, selected])}"
    for path in (folder / legacy_marker, old_binding):
        previous = _read_draft_marker(path, address.kind, fingerprint)
        if previous is not None:
            yield previous
    yield _former_page_draft_address(address.kind, address.recipient_id, fingerprint, page)

    owner_binding = folder / f"binding-recipient-{_fingerprint([address.recipient_id])}"
    for path in (marker, owner_binding):
        previous = _read_draft_marker(path, address.kind, fingerprint)
        if previous is not None:
            yield previous


@contextmanager
def _locked_draft_request(address: SubmissionAddress, members: staff.StaffSnapshot | None, *,
                          page: str, fingerprint: str,
                          page_recipient: new_item_dialog.PageRecipient) -> Generator[SubmissionLookup]:
    # Lock the content across page and standard Sends.
    folder, existed = _prepare_request_folder(f"r4-{fingerprint}")
    list_recipient = address.recipient_id if page == "list" else None
    selected = "" if page_recipient == new_item_dialog.PageRecipient.PAGE_OWNER else address.recipient_id
    if list_recipient is not None:
        marker = folder / f"binding-owner-{list_recipient}"
    elif selected:
        marker = folder / f"binding-choice-{_fingerprint([selected])}"
    else:
        marker = folder / "binding-send"
    standard = _draft_address(address.kind, address.recipient_id, fingerprint)
    with exclusive(folder / ".lock"):
        indexed = folder / ".indexed"
        needs_index = not indexed.is_file()
        older_bindings = (_older_draft_bindings(folder, address.kind, fingerprint, members)
                          if needs_index and existed else {})

        def publish_index() -> None:
            if needs_index:
                for index_marker, saved_address in older_bindings.items():
                    _write_draft_marker(index_marker, saved_address)
                atomic_file.write_text_atomic(indexed, "", new_file_mode=0o600)

        previous_addresses: Iterable[SubmissionAddress]
        if page == "list":
            eligible = _list_draft_candidates(folder, address, fingerprint)
            former_list = _former_page_draft_address(address.kind, address.recipient_id, fingerprint, "list")
            previous_addresses = list(eligible)
            if former_list not in eligible:
                previous_addresses.append(former_list)
        elif page:
            previous_addresses = _page_draft_replays(marker, address, fingerprint, page, selected)
        else:
            previous_addresses = [standard]
        checked: dict[SubmissionAddress, RequestFile] = {}
        while True:
            for previous in previous_addresses:
                with _locked_request(previous, members, draft_fingerprint=fingerprint,
                                     list_recipient=list_recipient) as lookup:
                    checked[previous] = lookup.hint
                    saved = _saved_draft(lookup, list_recipient=list_recipient)
                    if saved is None:
                        continue
                    if page == "list" and address.recipient_id not in (saved.destination.recipient_id,
                                                                      saved.destination.owner):
                        continue
                    if page:
                        atomic_file.sync_folder(folder)
                    publish_index()
                    if page and list_recipient is None and not marker.exists():
                        yield replace(lookup, bind_draft=lambda: _write_draft_marker(marker, previous))
                    else:
                        yield lookup
                    return
            previous_addresses = []

            recipient = _send_recipient(address, page, staff.snapshot(), page_recipient).id
            recipient_marker = folder / f"recipient-{recipient}"
            if page and recipient != address.recipient_id:
                former = _former_page_draft_address(address.kind, recipient, fingerprint, page)
                if former not in checked:
                    previous_addresses = [former]
                    continue
            candidate = _read_draft_marker(recipient_marker, address.kind, fingerprint) or older_bindings.get(recipient_marker)
            if candidate is not None and candidate not in checked:
                with _locked_request(candidate, members, draft_fingerprint=fingerprint,
                                     list_recipient=list_recipient) as match:
                    saved = _saved_draft(match, list_recipient=list_recipient)
                    if saved is not None and saved.destination.owner == recipient:
                        if _send_recipient(address, page, staff.snapshot(), page_recipient).id != recipient:
                            continue
                        publish_index()
                        if page and (list_recipient is not None or not marker.exists()):
                            _write_draft_marker(marker, match.address)
                        yield match
                        return

            with _locked_request(address if page else standard, members, for_send=True, page=page, draft_fingerprint=fingerprint,
                                 page_recipient=page_recipient) as lookup:
                current = lookup.recipient
                if current is not None and current.id != recipient:
                    continue
                if list_recipient is not None:
                    latest = _list_draft_candidates(folder, address, fingerprint)
                    previous_addresses = [previous for previous, hint in latest.items()
                                          if checked.get(previous) != hint]
                    if previous_addresses:
                        # Release the filing lock before taking the replay locks in order.
                        continue
                def bind_draft() -> None:
                    publish_index()
                    _write_draft_marker(recipient_marker, lookup.address)
                    if page:
                        _write_draft_marker(marker, lookup.address)
                    atomic_file.sync_folder(folder.parent)

                yield replace(lookup, bind_draft=bind_draft)
                return


def _located(address: SubmissionAddress, path: Path, owner: staff.StaffId, identity: str,
             record: NativeSubmittedRecord) -> LocatedSubmission | NoNativeSubmission:
    details = native_origin(record)
    if not isinstance(details, ReviewSubmission) or details.request_id != address.request_id:
        return NoNativeSubmission()
    if not re.fullmatch(NATIVE_ID_PREFIX[address.kind] + r"[1-9][0-9]*", identity):
        raise OSError(f"The native Review record at {path} has an invalid item ID.")
    path = path.resolve()
    return LocatedSubmission(NativeSubmissionDestination(identity, address.kind, address.recipient_id,
                             address.request_id, details.request_digest, path, path, owner,
                             has_capture_intent=isinstance(details.capture_intent, new_item_dialog.DeferredCaptureIntent)),
                             details, record)


def _read_native_submission(address: SubmissionAddress, path: Path,
                            owner: staff.StaffId, members: staff.StaffSnapshot | None = None
                            ) -> LocatedSubmission | NoNativeSubmission:
    try:
        _ = path.stat()
        match address.kind:
            case SubmissionKind.QUESTION:
                records = update_registration.selected_question_records([path], (), None, sources=[], owner=owner)
                if records and "review_submission" in records[0].item:
                    item = records[0].item
                    return _located(address, path, owner, item.get("review_id", ""), records[0])
            case SubmissionKind.PROPOSAL:
                issue = proposal_issue.read_proposal(path)
                if ("proposal" in issue.fields.get("tags", [])
                        and proposal_issue.proposal_owner(issue, members=members) == owner):
                    return _located(address, path, owner, proposal_issue.submission_identity(issue), issue)
            case SubmissionKind.INVESTIGATION | SubmissionKind.BUG:
                report = investigation.read_review_record(path)
                if (report.owner == owner and report.kind.value == address.kind.value
                        and isinstance(report.submission, ReviewSubmission)):
                    return _located(address, path, owner, report.id, report)
    except FileNotFoundError:
        return NoNativeSubmission()
    except (OSError, ValueError, update_registration.RegistrationFailure) as error:
        raise OSError(f"Cannot read the native Review record at {path}.") from error
    return NoNativeSubmission()


def _search_owner_store(address: SubmissionAddress, owner: staff.StaffId, folders: tuple[Path, ...],
                        document: Path | None, members: staff.StaffSnapshot) -> LocatedSubmission | NoNativeSubmission:
    lookup = ByRequestId(address.request_id)
    match address.kind:
        case SubmissionKind.PROPOSAL:
            issue = proposal_issue.find_review_proposal(folders, owner, lookup, document=document, members=members)
            if issue is not None:
                return _read_native_submission(address, issue.path, owner, members)
        case SubmissionKind.QUESTION:
            record = update_registration.find_review_question_in_folder(
                update_registration.QuestionFolder(record_store.default_question_folder(owner), owner), lookup,
                other_folders=folders, document=document)
            if record is not None:
                item = record.item
                return _located(address, record.path, owner, item.get("review_id", ""), record)
        case SubmissionKind.INVESTIGATION | SubmissionKind.BUG:
            found = investigation.find_review_submission(
                owner, investigation.InvestigationKind(address.kind.value), address.request_id)
            if found is not None:
                path, report = found
                return _located(address, path, owner, report.id, report)
    return NoNativeSubmission()


def _search_native_stores(address: SubmissionAddress, owner: staff.StaffId, paths: tuple[Path, ...],
                          members: staff.StaffSnapshot) -> LocatedSubmission | NoNativeSubmission:
    folders = tuple(dict.fromkeys(path.parent for path in paths))
    for candidate in dict.fromkeys((owner, address.recipient_id)):
        found = _search_owner_store(address, candidate, folders if candidate == owner else (),
                                    record_store.local_document(members.by_id(candidate)), members)
        if isinstance(found, LocatedSubmission):
            return found
    original = members.by_id(address.recipient_id)
    try:
        if original is not None and _submission_owner_is_active(original, members):
            return NoNativeSubmission()
    except _UnreadableOwnerDocument:
        # Search for a saved request before refusing a new Send.
        pass

    # Without a receipt, find the original request even if the staff chain changed.
    kind = record_store.RecordKind.INVESTIGATION if _is_investigation(address) else record_store.RecordKind(address.kind)
    registered = record_store.store_owners(kind, strict=True)
    chain = investigation.owner_chain(address.recipient_id, members)
    for candidate in dict.fromkeys((*chain, *registered)):
        if candidate in (owner, address.recipient_id):
            continue
        found = _search_owner_store(address, candidate, (), record_store.local_document(members.by_id(candidate)), members)
        if isinstance(found, LocatedSubmission):
            return found
    return NoNativeSubmission()


def locate_native_submission(address: SubmissionAddress, hint: RequestFile,
                             *, members: staff.StaffSnapshot | None = None, search_stores: bool = True
                             ) -> LocatedSubmission | NoNativeSubmission:
    """Find the request by its native identity, using the receipt as a hint."""
    paths = _hint_paths(address, hint)
    owner = hint.owner if paths and isinstance(hint, NativeSubmissionDestination) else address.recipient_id
    if (paths and isinstance(hint, NativeSubmissionDestination) and address.kind == SubmissionKind.QUESTION
            and ((hint.path.parent.name == "unallocated-list" and not hint.path.exists())
                 or (not update_registration.list_question_path(hint.path)
                     and list_settings.is_moved(list_settings.Family.QUESTIONS)))):
        current = update_registration.numbered_question(owner, hint.id, request_id=address.request_id)
        if current is not None and (hint.path.parent.name == "unallocated-list"
                                    or update_registration.list_question_path(current.path)):
            paths = (current.path, *paths)
    unreadable: OSError | None = None
    for path in paths:
        try:
            located = _read_native_submission(address, path, owner, members)
        except OSError as error:
            unreadable = error
            continue
        if isinstance(located, LocatedSubmission):
            break
    else:
        if not search_stores:
            if unreadable is not None:
                raise unreadable
            return NoNativeSubmission()
        try:
            located = _search_native_stores(address, owner, paths, staff.snapshot() if members is None else members)
        except OSError:
            if unreadable is not None:
                raise unreadable from None
            raise
    if isinstance(located, LocatedSubmission):
        if paths and isinstance(hint, NativeSubmissionDestination):
            destination = located.destination
            same_payload = hint.payload_hash == destination.payload_hash
            token_digest = hint.browser_token_digest if same_payload else ""
            replay = hint.draft_delivery_replay if same_payload else DraftDeliveryReplay.LEGACY_RECEIPT
            located = replace(located, destination=replace(destination, original_path=hint.original_path,
                                                          browser_token_digest=token_digest, draft_delivery_replay=replay))
        return located
    if unreadable is not None:
        raise unreadable
    return NoNativeSubmission()


def _publish_receipt(folder: Path, saved: FilingDestination) -> None:
    # Sync the saved record directory before publishing the receipt.
    record_folder = (saved.path.parent if isinstance(saved, NativeSubmissionDestination)
                     else list_draft.list_records(saved.claim.keeper).folder())
    atomic_file.sync_folder(record_folder)
    receipt = folder / "receipt.json"
    try:
        os.replace(folder / "pending.json", receipt)
    except FileNotFoundError:
        if _read_request_file(receipt, folder.name) != saved:
            raise
    atomic_file.sync_folder(folder)


def _has_receipt_for(saved: NativeSubmissionDestination) -> bool:
    receipt = _request_hint(saved.address, receipt_only=True)
    return (isinstance(receipt, NativeSubmissionDestination)
            and (receipt.address, receipt.id, receipt.owner, receipt.payload_hash, receipt.browser_token_digest)
            == (saved.address, saved.id, saved.owner, saved.payload_hash, saved.browser_token_digest))


def _saved_submission(saved: NativeSubmissionDestination, record: NativeSubmittedRecord, *,
                      attachments: SavedAttachments, edited: bool = False) -> SavedSubmission:
    details = native_origin(record)
    if not isinstance(details, ReviewSubmission):
        raise OSError(f"Cannot read the native Review origin for {saved.id}.")
    result = EditedSubmission if edited else SavedSubmission
    return result(saved.id, saved.kind, saved.recipient_id, saved.request_id, saved.payload_hash,
                  saved.path, saved.original_path, saved.owner, record, browser_token_digest=saved.browser_token_digest,
                  has_capture_intent=saved.has_capture_intent, draft_delivery_replay=saved.draft_delivery_replay,
                  attachments=attachments, details=details)


def _complete_receipt(folder: Path, saved: NativeSubmissionDestination, hint: RequestFile,
                      record: NativeSubmittedRecord, *, first_send: bool = False, edited: bool = False,
                      retry_uploads: tuple[_ImageUpload, ...] = (), payload_matches: bool = False) -> SavedSubmission:
    """Verify the saved attachments before returning the receipt."""
    attachments = _verify_saved_images(saved, record, retry_uploads, payload_matches=payload_matches)
    receipt = folder / "receipt.json"
    try:
        if receipt.is_file():
            if hint != saved:
                atomic_file.sync_folder(saved.path.parent)
                _write_location(receipt, saved)
            else:
                atomic_file.sync_folder(folder)
        else:
            pending = folder / "pending.json"
            if hint != saved or not pending.is_file():
                _write_location(pending, saved)
            _publish_receipt(folder, saved)
        if is_draft_id(folder.name):
            indexed = _read_location_hint(_draft_index(folder), receipt_only=True)
            if indexed != saved:
                _write_draft_index(folder, FiledDraft(saved))
    except OSError as error:
        if not first_send and not _has_receipt_for(saved):
            raise
        words = " ".join(str(error).splitlines())
        print(f"Review receipt for {saved.id}: {words}", file=sys.stderr)
    return _saved_submission(saved, record, edited=edited, attachments=attachments)


def _stage_initial_delivery(folder: Path, address: SubmissionAddress,
                            delivery: InitialDelivery | NoInitialDelivery) -> None:
    if isinstance(delivery, InitialDelivery):
        path = folder / "first-message.json"
        if not path.exists():
            _write_request_file(path, {"kind": address.kind, "request_id": address.request_id,
                                       "evidence_origin": delivery.evidence_origin})
        atomic_file.sync_folder(folder)


class ReportRoute(Protocol):
    keeper: staff.StaffId
    producer: staff.StaffId
    unit: str


@dataclass(frozen=True)
class PendingProducerFiling:
    """Keep the selected List owner and producer while the keeper is unavailable."""

    owner: staff.StaffId
    producer: staff.StaffId
    unit: str
    source: str
    author: staff.StaffId | NewItemAuthor = NewItemAuthor.DECIDING_USER


@dataclass(frozen=True)
class PendingSelectedFiling:
    """Keep the assignee and requester until the List route is available."""

    assignee: ListCommandAssignee | ListWindowAssignee = ListWindowAssignee.RECIPIENT
    author: staff.StaffId | NewItemAuthor = NewItemAuthor.DECIDING_USER


@dataclass(frozen=True)
class ListFilingUnavailable:
    """The List row has no producer that can take it. A new item can use item_route until the producer is known."""

    reason: str
    retry: PendingSelectedFiling | PendingProducerFiling = PendingSelectedFiling()
    item_route: ListFilingRoute | NoListFiling = field(default=NoListFiling(), compare=False)


def _list_filing_producer(member: staff.StaffRow, members: staff.StaffSnapshot
                         ) -> staff.StaffRow | ListFilingUnavailable:
    """Use the nearest map row or producer on the owner chain without Git recovery."""
    from scripts.production import producer_map

    config = conf.read(producer_map.STEM)
    if not isinstance(config.settings, dict) and config.settings.missing:
        repository = Path(__file__).resolve().parents[2] / "config" / f"{producer_map.STEM}.conf"
        config = conf.read(repository)
    if not isinstance(config.settings, dict):
        return ListFilingUnavailable(f"Cannot read the producer map at {config.source}: {config.settings.reason}")

    keys = {key.lower(): key for key in config.settings}
    producer_kind = staff_kind("producer", test=is_test_kind(member.kind))
    producers = {row.id: row for row in staff.active(members, producer_kind)}
    for candidate in investigation.owner_chain(member.id, members):
        holder = members.by_id(candidate)
        if holder is None:
            continue
        if base_kind(holder.kind) == "producer":
            if candidate in producers:
                return producers[candidate]
            break
        key = keys.get(candidate.lower())
        if key is None:
            continue
        try:
            name = config.value(key, str, recover_invalid=False, allow_blank=True)
        except conf.Unusable as error:
            return ListFilingUnavailable(f"Cannot read the producer map at {error}")
        identity = staff.StaffId(name.lower())
        if identity in producers:
            return producers[identity]
        stale = members.by_id(identity)
        return ListFilingUnavailable(producer_map.StaleRow(holder, stale.name if stale is not None else identity).reason())
    return ListFilingUnavailable(f"{member.name} has no producer yet.")


def _plan_list_filing(filing: PendingSelectedFiling, recipient: staff.StaffRow,
                      members: staff.StaffSnapshot, notice: new_item_dialog.Notice) -> ListFilingRoute | ListFilingUnavailable:
    from scripts.production import producer_map

    keeper = record_store.list_keeper(conf.read_or_repository("console"), members)
    if keeper is None:
        return ListFilingUnavailable("The List has no active producer.", filing)
    assignee, author = filing.assignee, filing.author
    member = recipient
    source = new_item_dialog.filing_source(notice)
    if isinstance(assignee, ListCommandAssignee):
        member = producer_map.find_member(assignee.id, members, producer_map.ASSIGNEE_KINDS)
        if (isinstance(member, producer_map.UnknownMember) or member.id != assignee.id
                or recipient.id not in investigation.owner_chain(member.id, members)):
            raise SubmissionConflict("The List assignee or recipient changed. Run /new_item again.")
        if not isinstance(new_item_dialog.command_filing(notice), new_item_dialog.CommandFiling):
            name = members.page_name(author, unavailable=author) if isinstance(author, str) else author.value
            source = f"{name} via /new_item"
    producer = _list_filing_producer(member, members)
    producer_id = keeper.id if isinstance(producer, ListFilingUnavailable) else producer.id
    route = ListFilingRoute(keeper=keeper.id, owner=recipient.id, producer=producer_id, unit="", source=source)
    if isinstance(author, str):
        route["author"] = author
    if base_kind(member.kind) == "unit":
        route["unit_id"] = member.id
    if isinstance(producer, ListFilingUnavailable):
        return replace(producer, retry=filing, item_route=route)
    return route


def assigned_member(assignment: new_item_dialog.Assignment, recipient: staff.StaffRow,
                    members: staff.StaffSnapshot) -> staff.StaffRow:
    """Resolve the assignee from the selected producer route."""
    from scripts.production import producer_map

    if isinstance(assignment, new_item_dialog.ProducerAssigns) or assignment.id == recipient.id:
        return recipient
    row = members.rows_by_id.get(assignment.id)
    if row is None or base_kind(row.kind) not in producer_map.ASSIGNEE_KINDS or not _page_owner_is_active(row, members):
        raise SubmissionConflict("The assignee is unavailable. Choose another assignee.")
    return row


def _plan_producer_filing(filing: PendingProducerFiling,
                          members: staff.StaffSnapshot) -> ListFilingRoute | ListFilingUnavailable:
    keeper = list_producer(conf.read_or_repository("console"), members)
    if isinstance(keeper, PageOwnerUnavailable):
        return ListFilingUnavailable("The List has no active producer.", filing)
    route = ListFilingRoute(keeper=keeper.id, owner=filing.owner, producer=filing.producer,
                            unit=filing.unit, source=filing.source)
    if isinstance(filing.author, str):
        route["author"] = filing.author
    return route


def list_filing_route(saved: SavedSubmission) -> ListFilingRoute | ListFilingUnavailable | NoListFiling:
    """Read the saved List filing route or the assignee that still needs a route."""
    return request_filing_route(saved.request_id)


def request_filing_route(request_id: str) -> ListFilingRoute | ListFilingUnavailable | NoListFiling:
    folder = _request_folder(request_id)
    try:
        routing = (folder / "list-filing.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        if record_store.saved_path_exists(folder / "list-filing.json"):
            raise
        return NoListFiling()
    fields = cast(object, json.loads(routing))
    if not isinstance(fields, dict):
        raise OSError(f"Invalid List route for request {request_id}.")
    values = cast(dict[str, object], fields)
    if isinstance(values.get("skipped"), str):
        return NoListFiling()
    author_field = values.get("author")
    author = staff.StaffId(author_field) if isinstance(author_field, str) else NewItemAuthor.DECIDING_USER
    reason = values.get("unavailable")
    if isinstance(reason, str):
        if "owner" in values:
            owner, producer = values["owner"], values.get("producer")
            unit, source = values.get("unit"), values.get("source")
            if not (isinstance(owner, str) and isinstance(producer, str)
                    and isinstance(unit, str) and isinstance(source, str)):
                raise OSError(f"Invalid List route for request {request_id}.")
            return ListFilingUnavailable(reason, PendingProducerFiling(
                staff.StaffId(owner), staff.StaffId(producer), unit, source, author))
        assignee = (list_command_assignee(values["assignee"]) if "assignee" in values
                    else ListWindowAssignee.RECIPIENT)
        return ListFilingUnavailable(reason, PendingSelectedFiling(assignee, author))
    keeper, owner, producer = values.get("keeper"), values.get("owner"), values.get("producer")
    unit, source = values.get("unit"), values.get("source")
    if not (isinstance(keeper, str) and isinstance(owner, str) and isinstance(producer, str)
            and isinstance(unit, str) and isinstance(source, str)):
        raise OSError(f"Invalid List route for request {request_id}.")
    route = ListFilingRoute(keeper=staff.StaffId(keeper), owner=staff.StaffId(owner), producer=staff.StaffId(producer),
                           unit=unit, source=source)
    if isinstance(author, str):
        route["author"] = author
    if "unit_id" in values:
        unit_id = values["unit_id"]
        if not isinstance(unit_id, str) or not unit_id:
            raise OSError(f"Invalid List unit ID for request {request_id}.")
        route["unit_id"] = staff.StaffId(unit_id)
    return route


def retry_list_filing_route(saved: SavedSubmission, unavailable: ListFilingUnavailable,
                            members: staff.StaffSnapshot) -> ListFilingRoute:
    """Resolve the assignee again and save the route before reserving a List number."""
    if record_store.saved_path_exists(list_filing_reservation(saved)):
        current = list_filing_route(saved)
        if isinstance(current, dict):
            return current
        raise OSError(f"Cannot read the reserved List route for {saved.id}.")
    route = resolve_filing_route(unavailable, saved.owner, saved.id, saved.details.notice, members)
    save_filing_route(saved, route)
    return route


def save_filing_route(saved: SavedSubmission, route: ListFilingRoute) -> None:
    _write_request_file(_request_folder(saved.request_id) / "list-filing.json", route)


def resolve_filing_route(unavailable: ListFilingUnavailable, owner: staff.StaffId, label: str,
                         notice: new_item_dialog.Notice, members: staff.StaffSnapshot) -> ListFilingRoute:
    """Retry the saved assignee before the List reserves a number."""
    retry = unavailable.retry
    if isinstance(retry, PendingProducerFiling):
        route = _plan_producer_filing(retry, members)
    else:
        recipient = members.by_id(owner)
        if recipient is None:
            raise OSError(f"The recipient for {label} is unavailable.")
        route = _plan_list_filing(retry, recipient, members, notice)
    if isinstance(route, ListFilingUnavailable):
        raise OSError(f"Cannot file {label} on the List: {route.reason}")
    return route


def list_filing_reservation(saved: SavedSubmission | ReviewSubmission) -> Path:
    """Return the number reservation for the saved request."""
    return _request_folder(saved.request_id) / "list-number"


def skip_list_filing(saved: SavedSubmission, reason: str) -> None:
    """Record the skipped row before the delivery claim."""
    list_filing_reservation(saved).unlink(missing_ok=True)
    _write_request_file(_request_folder(saved.request_id) / "list-filing.json", {"skipped": reason})
    print(f"Review List filing {saved.id}: {reason}", file=sys.stderr)


@dataclass(frozen=True)
class PendingInitialDelivery:
    """The request and evidence origin saved before its native write."""

    address: SubmissionAddress
    evidence_origin: str


def initial_marker(address: SubmissionAddress) -> Path:
    return first_message_marker(address.request_id)


def first_message_marker(request_id: str) -> Path:
    return _request_folder(request_id) / "first-message.json"


def pending_initial_deliveries(root: Path, *, stopping: Callable[[], bool] = lambda: False,
                               paths: Iterable[Path] | None = None,
                               failed: Callable[[Path, Exception], None] | None = None) -> Iterator[PendingInitialDelivery]:
    """Read the first messages that have no durable claim yet."""
    if paths is None:
        try:
            folders = tuple(_attachment_root(root).iterdir())
        except FileNotFoundError:
            return
        paths = (folder / "first-message.json" for folder in folders if folder.is_dir())
    for path in paths:
        if stopping():
            return
        try:
            fields = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
            kind = read_kind(fields["kind"])
            request = read_request_id(fields["request_id"])
            address = _request_address(kind, new_item_dialog.request_recipient(kind, request), request)
            origin = fields["evidence_origin"]
            if not isinstance(origin, str) or path.parent != _request_folder(request):
                raise ValueError("Invalid first message.")
            yield PendingInitialDelivery(address, origin)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError) as error:
            if failed is None:
                print(f"Review first message {path}: {error}", file=sys.stderr)
            else:
                failed(path, error)


def clear_initial_delivery(address: SubmissionAddress) -> None:
    """Remove the pending marker after the delivery claim saves."""
    folder = _request_folder(address.request_id)
    try:
        (folder / "first-message.json").unlink()
        atomic_file.sync_folder(folder)
    except FileNotFoundError:
        pass
    except OSError as error:
        print(f"Review first message {address.request_id}: {error}", file=sys.stderr)


def pending_submission_moves(root: Path) -> Iterator[Path]:
    """Find Review transfers that still need cleanup."""
    return _attachment_root(root).glob("*/move.json")


def _recipient(identity: staff.StaffId, members: staff.StaffSnapshot) -> staff.StaffRow:
    row = members.by_id(identity)
    if row is None or base_kind(row.kind) not in ("showrunner", "producer"):
        raise SubmissionError("Select a showrunner or producer.")
    return row


class _UnreadableOwnerDocument(OSError):
    """Send could not read a named local owner document."""

    def __init__(self, owner: staff.StaffRow, document: Path, error: OSError | UnicodeError,
                 members: staff.StaffSnapshot) -> None:
        state = "is missing" if isinstance(error, FileNotFoundError) else "cannot be read"
        parent = members.parent_of(owner)
        fixer = parent.name if parent is not None else "You"
        super().__init__(f"The {owner.name} production document {document} {state}. {fixer} must fix the {owner.name} staff row.")


def owner_is_active(row: staff.StaffRow) -> bool:
    """Check both the staff row and the production document."""
    try:
        return _document_is_active(row)
    except FileNotFoundError:
        return False


def _document_is_active(row: staff.StaffRow) -> bool:
    if isinstance(row.doc, staff.WrappedDoc) or isinstance(row.worktree, staff.RemovedWorktree):
        return False
    if isinstance(row.doc, staff.LiveDoc):
        if base_kind(row.kind) == "producer" and row.doc.path.is_dir():
            return True
        lines = row.doc.path.read_text(encoding="utf-8").splitlines()
        status = next((line for line in lines if line.startswith("> **Status:")), "")
        if base_kind(row.kind) == "showrunner":
            return status.startswith("> **Status: PRODUCTION — running.**")
        return not status.startswith(WRAPPED)
    return base_kind(row.kind) == "producer"


def _has_remote_document(row: staff.StaffRow) -> bool:
    return isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)) and row.doc.machine != local_machine()


def sent_question_scope(owner: staff.StaffId, members: staff.StaffSnapshot) -> update_registration.QuestionScope:
    """Use the staff row for a sent Question whose production document is remote."""
    row = members.by_id(owner)
    if row is not None and _has_remote_document(row):
        return update_registration.ProducerQuestions(row)
    return update_registration.question_scope(owner, members)


def _submission_owner_is_active(row: staff.StaffRow, members: staff.StaffSnapshot) -> bool:
    if base_kind(row.kind) == "producer" and (row.id in members.pending_retire or isinstance(row.exited, staff.Exited)):
        return False
    if _has_remote_document(row):
        return (isinstance(row.doc, staff.LiveDoc) and not isinstance(row.worktree, staff.RemovedWorktree)
                and not isinstance(row.exited, staff.Exited) and row.id not in members.pending_retire)
    try:
        return _document_is_active(row)
    except (OSError, UnicodeError) as error:
        if not isinstance(row.doc, staff.LiveDoc):
            raise
        raise _UnreadableOwnerDocument(row, row.doc.path, error, members) from error


@dataclass(frozen=True)
class PageOwnerUnavailable:
    """This page owner is unavailable."""


@dataclass(frozen=True)
class PageOwnerRoute:
    """The recipient for new items and one sentence that says why the route chose it."""

    row: staff.StaffRow
    reason: str


@dataclass(frozen=True)
class PageOwners:
    shown: staff.StaffRow | PageOwnerUnavailable
    route: PageOwnerRoute | PageOwnerUnavailable


def _page_owner_is_active(row: staff.StaffRow, members: staff.StaffSnapshot) -> bool:
    return (not row.awaits_legacy_removal and row.id not in members.pending_retire
            and not isinstance(row.exited, staff.Exited)
            and not isinstance(row.doc, staff.WrappedDoc) and not isinstance(row.worktree, staff.RemovedWorktree)
            and (base_kind(row.kind) != "showrunner" or isinstance(row.doc, staff.LiveDoc)))


def page_owners(page: str, settings: conf.ConfigRead, members: staff.StaffSnapshot) -> PageOwners:
    """Resolve the owner to show and the recipient for new items."""
    key = f"page.{page}.owner"
    label_page = "studio" if page == "list" else page
    label_key = f"page.{label_page}.label"
    values = settings.values(key, label_key, "owner.default")
    designated = staff.StaffId(values.get(key, ""))
    default = staff.StaffId(values.get("owner.default", ""))
    # A page outside the console navigation, such as rebuilds, has no label setting.
    label = values.get(label_key) or label_page.replace("_", " ").title()
    route = _page_owner_route(label, designated, default, members)
    shown = page_frame.owner_row(members, designated) if designated in members.rows_by_id else None
    if (shown is not None and base_kind(shown.kind) in ("unit", "showrunner", "producer")
            and _page_owner_is_active(shown, members)):
        return PageOwners(shown, route)
    return PageOwners(route.row if isinstance(route, PageOwnerRoute) else route, route)


def page_owner(page: str, settings: conf.ConfigRead, members: staff.StaffSnapshot) -> staff.StaffRow | PageOwnerUnavailable:
    """Resolve the recipient for new items from a console page."""
    route = page_owners(page, settings, members).route
    return route.row if isinstance(route, PageOwnerRoute) else route


def _page_owner_route(label: str, designated: staff.StaffId, default: staff.StaffId,
                      members: staff.StaffSnapshot) -> PageOwnerRoute | PageOwnerUnavailable:
    owner = members.by_id(designated)
    missed: list[staff.StaffRow] = []
    for identity in (designated, default):
        for candidate in investigation.owner_chain(identity, members):
            allow_producer = candidate == designated
            row = _available_page_owner(candidate, members, allow_producer=allow_producer)
            if isinstance(row, staff.StaffRow):
                if identity == designated:
                    cause = _owner_chain_cause(label, owner, row, missed, members)
                else:
                    cause = _default_owner_cause(label, designated, owner, missed, row, members.by_id(default))
                return PageOwnerRoute(row, f"(why {row.name}? because {cause}!)")
            skipped = members.by_id(candidate)
            if (identity == designated and skipped is not None
                    and (base_kind(skipped.kind) == "showrunner" or base_kind(skipped.kind) == "producer" and allow_producer)):
                missed.append(skipped)
    return PageOwnerUnavailable()


def _owner_chain_cause(label: str, owner: staff.StaffRow | None, route: staff.StaffRow,
                       missed: list[staff.StaffRow], members: staff.StaffSnapshot) -> str:
    if missed:
        return f"{missed[0].name} is not available and {route.name} is the nearest available showrunner above it"
    if owner is None or owner == route:
        return f"{route.name} owns the {label} page"
    relation = "its showrunner" if members.parent_of(owner) == route else "the nearest showrunner above it"
    return f"{owner.name} owns the {label} page and {route.name} is {relation}"


def _default_owner_cause(label: str, designated: staff.StaffId, owner: staff.StaffRow | None,
                         missed: list[staff.StaffRow], route: staff.StaffRow,
                         default: staff.StaffRow | None) -> str:
    if not designated:
        cause = f"the {label} page has no owner"
    elif owner is None:
        cause = f"the {label} page owner is not on the staff list"
    elif missed:
        cause = f"{missed[0].name} is not available"
    else:
        cause = f"{owner.name} has no showrunner"
    if default is None or default == route:
        return f"{cause} and {route.name} is the default owner"
    return (f"{cause}, the default owner {default.name} is not available,"
            + f" and {route.name} is the nearest available showrunner above it")


def _available_page_owner(identity: staff.StaffId, members: staff.StaffSnapshot, *,
                          allow_producer: bool) -> staff.StaffRow | PageOwnerUnavailable:
    row = page_frame.owner_row(members, identity) if identity in members.rows_by_id else None
    if row is not None and _page_owner_is_active(row, members) and (
            base_kind(row.kind) == "showrunner" or base_kind(row.kind) == "producer" and allow_producer):
        return row
    return PageOwnerUnavailable()


def list_producer(settings: conf.ConfigRead, members: staff.StaffSnapshot) -> staff.StaffRow | PageOwnerUnavailable:
    """Find the active producer that owns the List."""
    return record_store.list_keeper(settings, members) or PageOwnerUnavailable()


def _send_recipient(address: SubmissionAddress, page: str, members: staff.StaffSnapshot,
                    choice: new_item_dialog.PageRecipient) -> staff.StaffRow:
    identity = address.recipient_id
    if choice == new_item_dialog.PageRecipient.LIST_OWNER:
        configured = record_store.configured_list_producer(conf.read_or_repository("console"), members)
        if not isinstance(configured, staff.StaffRow) or configured.id != identity:
            raise SubmissionConflict("The List owner is unavailable. Open New item again.")
    elif choice in (new_item_dialog.PageRecipient.SELECTED, new_item_dialog.PageRecipient.PRODUCER):
        row = selected_recipient(identity, members)
        if choice == new_item_dialog.PageRecipient.PRODUCER and base_kind(row.kind) != "producer":
            raise SubmissionError("Pick a producer.")
        return row
    elif page and not new_item_dialog.is_list_submission_page(page):
        configured = page_owner(page, conf.read_or_repository("console"), members)
        if isinstance(configured, PageOwnerUnavailable):
            raise SubmissionConflict("The page owner is unavailable. Open New item again.")
        identity = configured.id
    return _active_recipient(identity, members)


def selected_recipient(identity: staff.StaffId, members: staff.StaffSnapshot) -> staff.StaffRow:
    """Require the selected recipient to be available to receive a new item."""
    row = _recipient(identity, members)
    require_available_recipient(row, members)
    return row


def require_available_recipient(row: staff.StaffRow, members: staff.StaffSnapshot) -> None:
    """Check availability for a selected recipient or a CLI unit owner."""
    if (row.id not in members.rows_by_id or not _page_owner_is_active(row, members)
            or (not (base_kind(row.kind) == "unit" and isinstance(row.doc, staff.DocUnfilled))
                and not _submission_owner_is_active(row, members))):
        raise SubmissionConflict(f"{row.name} is unavailable. Choose another recipient.")


def _active_recipient(identity: staff.StaffId, members: staff.StaffSnapshot) -> staff.StaffRow:
    row = _recipient(identity, members)
    for candidate in investigation.owner_chain(identity, members):
        member = members.rows_by_id.get(candidate)
        if member is None or base_kind(member.kind) not in ("showrunner", "producer"):
            continue
        if _submission_owner_is_active(member, members):
            return member
    raise SubmissionConflict(f"{row.name} has finished; choose another recipient")


@dataclass(frozen=True)
class NoNativeFolder:
    """The recipient has no native folder for this kind of record."""

    kind: SubmissionKind


class RecipientOption(TypedDict):
    id: staff.StaffId
    name: str
    proposal: bool
    label: NotRequired[str]


class AssigneeOption(TypedDict):
    id: staff.StaffId
    name: str
    label: NotRequired[str]


class NewItemRoutingOptions(TypedDict):
    recipients: list[RecipientOption]
    assignees: list[AssigneeOption]
    page_owner: staff.StaffId
    page_owner_reason: str
    row_recipient_reason: str
    page_assignee: staff.StaffId


def proposal_folder(recipient: staff.StaffRow, members: staff.StaffSnapshot) -> Path | NoNativeFolder:
    from scripts.production import proposals_folder

    if isinstance(recipient.doc, (staff.LiveDoc, staff.WrappedDoc)) and not _has_remote_document(recipient):
        try:
            folder = None if recipient.doc.path.is_dir() else proposals_folder.issues_folder(recipient.doc.path)
        except (OSError, UnicodeError) as error:
            raise _UnreadableOwnerDocument(recipient, recipient.doc.path, error, members) from error
        if folder is not None:
            return folder
    if base_kind(recipient.kind) == "producer":
        return record_store.state_root() / recipient.id / "proposals"
    return NoNativeFolder(SubmissionKind.PROPOSAL)


def _is_recipient_choice(row: staff.StaffRow, members: staff.StaffSnapshot, *,
                         owner: staff.StaffRow | PageOwnerUnavailable,
                         producer: staff.StaffRow | PageOwnerUnavailable) -> bool:
    return (_page_owner_is_active(row, members)
            and (row == owner or row == producer or _submission_owner_is_active(row, members)))


_NO_PAGE_OWNER = PageOwnerUnavailable()


def _recipient_choices(members: staff.StaffSnapshot, *,
                       owner: staff.StaffRow | PageOwnerUnavailable = _NO_PAGE_OWNER
                       ) -> Iterable[staff.StaffRow]:
    producer = list_producer(conf.read_or_repository("console"), members)
    explicit = (owner,) if isinstance(owner, staff.StaffRow) and is_test_kind(owner.kind) else ()
    for row in (*staff.active(members, "showrunner"), *staff.active(members, "producer"), *explicit):
        try:
            if _is_recipient_choice(row, members, owner=owner, producer=producer):
                yield row
        except OSError:
            continue


def recipient_options(members: staff.StaffSnapshot, *,
                      owner: staff.StaffRow | PageOwnerUnavailable = _NO_PAGE_OWNER
                      ) -> list[RecipientOption]:
    """List active recipients and indicate who can receive proposals."""
    return [_recipient_option(row, members) for row in _recipient_choices(members, owner=owner)]


def _recipient_option(row: staff.StaffRow, members: staff.StaffSnapshot) -> RecipientOption:
    try:
        can_receive_proposals = (isinstance(_list_filing_producer(row, members), staff.StaffRow)
                                 if proposal_issue.moved() else isinstance(proposal_folder(row, members), Path))
    except OSError:
        can_receive_proposals = False
    option = RecipientOption(id=row.id, name=row.name, proposal=can_receive_proposals)
    if is_test_kind(row.kind):
        option["label"] = f"{row.name} ({row.kind})"
    return option


def _assignee_option(row: staff.StaffRow) -> AssigneeOption:
    option = AssigneeOption(id=row.id, name=row.name)
    if is_test_kind(row.kind):
        option["label"] = f"{row.name} ({row.kind})"
    return option


def new_item_routing(page: str, settings: conf.ConfigRead, members: staff.StaffSnapshot) -> NewItemRoutingOptions:
    """Resolve producer choices and the preferred assignee from the current staff."""
    producers: dict[staff.StaffId, staff.StaffRow] = {}
    for row in sorted(staff.active(members, "producer"), key=lambda row: row.name.casefold()):
        try:
            if _page_owner_is_active(row, members) and _submission_owner_is_active(row, members):
                producers[row.id] = row
        except OSError:
            continue
    assignees = {row.id: row for row in members.rows if row.kind in ("showrunner", "unit")
                 and _page_owner_is_active(row, members)}
    # Old List requests have no preferred producer. The Studio uses its page owner.
    key = f"page.{page}.owner"
    label_key = f"page.{page}.label"
    values = settings.values(key, label_key) if page and page != "list" else {}
    designated = staff.StaffId(values.get(key, ""))
    member = members.by_id(designated)
    if member is not None and is_test_kind(member.kind) and _page_owner_is_active(member, members):
        if member.kind == "test_producer":
            producers[member.id] = member
        elif member.kind in ("test_showrunner", "test_unit"):
            assignees[member.id] = member
    producer = producers.get(designated)
    owner = assignees.get(designated) or producer
    if producer is not None:
        assignees[producer.id] = producer
    elif owner is not None:
        mapped = _list_filing_producer(owner, members)
        if isinstance(mapped, staff.StaffRow):
            producer = producers.get(mapped.id)
            if producer is None and is_test_kind(owner.kind) and mapped.kind == "test_producer":
                producers[mapped.id] = producer = mapped
    reason = ""
    row_reason = ""
    if owner is not None and producer is not None:
        reason = (f"{producer.name} owns this page." if producer.id == owner.id
                  else f"{producer.name} is the producer of {owner.name}, the owner of this page.")
        label = values.get(label_key) or page.replace("_", " ").title()
        row_cause = (f"{producer.name} owns the {label} page" if producer.id == owner.id
                     else f"{producer.name} is the producer of {owner.name}, and {owner.name} owns the {label} page")
        row_reason = f"(why {producer.name}? because {row_cause})"
    parent = staff.ReportsTo(owner.id) if owner is not None else None
    ordered = sorted(assignees.values(), key=lambda row: (row != owner, row.parent != parent, row.name.casefold()))
    return NewItemRoutingOptions(
        recipients=[_recipient_option(row, members) for row in producers.values()],
        assignees=[_assignee_option(row) for row in ordered],
        page_owner=producer.id if producer is not None else staff.StaffId(""), page_owner_reason=reason,
        row_recipient_reason=row_reason,
        page_assignee=owner.id if owner is not None and page != "studio" else staff.StaffId(""))


def _file_question_in_owner_store(recipient: staff.StaffRow, title: str, members: staff.StaffSnapshot,
                                    outgoing: update_registration.QuestionFromReview
                                    ) -> update_registration.QuestionRecord:
    owner = recipient.id
    folder = update_registration.QuestionFolder(record_store.default_question_folder(owner), owner)
    sent = datetime.now(user_zone()).strftime("%Y-%m-%dT%H:%M")
    parts = update_registration.QuestionParts(ask=title, context=outgoing.words, items=[], recommend="", choices=[])
    item = update_registration.OutstandingItem(
        since=sent, text=title, question=outgoing.words, asked_by=owner, parts=parts,
        followup=update_registration.PendingFollowup(text=outgoing.words, sent=sent),
        waiting_why=outgoing.waiting_why, review_submission=new_item_dialog.stored_submission(outgoing.details))
    path = update_registration.review_question_path(folder, outgoing.details.request_id)
    record = update_registration.QuestionRecord(path, owner, owner, item, "open")
    with staff.supplied_snapshot(members), update_registration.outstanding_lock(
            update_registration.outstanding_path_for_owner(owner)):
        return update_registration._file_question(  # pyright: ignore[reportPrivateUsage]
            record, outgoing.before_write, reply_proof=outgoing.details.reply_proof)


def answer_reason(name: str) -> str:
    """Return the waiting reason that New item saves for what nate sent."""
    return f"{name} answers this"


def _file(kind: SubmissionKind, recipient: staff.StaffRow, words: str, details: ReviewSubmission,
          members: staff.StaffSnapshot, folder: Path | NoNativeFolder,
          before_write: Callable[[str, Path], None],
          route: ListFilingRoute | NoListFiling,
          *, moved_question: bool = False) -> NativeSubmittedRecord:
    title = title_for_kind(kind, words)
    why = answer_reason(recipient.name)
    match kind:
        case SubmissionKind.QUESTION:
            outgoing = update_registration.QuestionFromReview(words, why, details, before_write)
            if moved_question or (base_kind(recipient.kind) == "showrunner" and _has_remote_document(recipient)):
                return _file_question_in_owner_store(recipient, title, members, outgoing)
            identities = update_registration.QuestionStaff.for_record(members)
            scope = update_registration.question_scope(recipient, members)
            parts = update_registration.QuestionParts(ask=title, context="", items=[], recommend="", choices=[])
            return update_registration.ask(
                scope, title, parts, "", update_registration.Ranking(), identities=identities,
                outgoing=outgoing)
        case SubmissionKind.PROPOSAL:
            assert isinstance(folder, Path)
            return proposal_issue.file_review_proposal(folder, recipient.id, title, words, why, details,
                                                       route=route if isinstance(route, dict) else None,
                                                       before_write=before_write)
        case SubmissionKind.BUG | SubmissionKind.INVESTIGATION:
            return investigation.write_record(recipient.id, title, words, waiting_why=why,
                                      kind=investigation.InvestigationKind(kind.value), submission=details,
                                      route=route if isinstance(route, dict) else NoListFiling(),
                                      before_write=before_write)


def _prepare_request_folder(request_id: str) -> tuple[Path, bool]:
    folder = _request_folder(request_id)
    try:
        folder.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        return folder, True
    return folder, False


@contextmanager
def _locked_filing_draft(request_id: str) -> Generator[Path]:
    """Hold the same lock for either destination of a browser draft."""
    folder, _ = _prepare_request_folder(request_id)
    index = _draft_index(folder)
    index.mkdir(mode=0o700, parents=True, exist_ok=True)
    with exclusive(index / ".lock"), exclusive(folder / ".lock"):
        yield folder


def _sync_draft_parents(folder: Path) -> None:
    atomic_file.sync_folder(folder.parent.parent)
    atomic_file.sync_folder(folder.parent)


@dataclass(frozen=True)
class UnclaimedDraft:
    """The draft has no filing claim."""


@dataclass(frozen=True)
class ClaimedDraft:
    """A write has a claim but no confirmed saved destination."""

    destination: FilingDestination


@dataclass(frozen=True)
class NativeDraftAwaitingReceipt:
    """The native record exists and the draft index receipt is pending."""

    destination: NativeSubmissionDestination


@dataclass(frozen=True)
class FiledDraft:
    """The draft names a saved item."""

    destination: FilingDestination


type DraftFiling = UnclaimedDraft | ClaimedDraft | NativeDraftAwaitingReceipt | FiledDraft | PendingFiling

def _draft_index(folder: Path) -> Path:
    return folder.parent / ".draft-index" / folder.name


def _write_draft_index(folder: Path, filing: ClaimedDraft | NativeDraftAwaitingReceipt | FiledDraft) -> None:
    index = _draft_index(folder)
    # Sync each parent before a record can refer to the indexed claim.
    _sync_draft_parents(index)
    _write_location(index / ("receipt.json" if isinstance(filing, FiledDraft) else "pending.json"), filing.destination)


@dataclass(frozen=True)
class NoListRecordForClaim:
    """The reserved List number has no record."""


type LoadListDraft = Callable[[staff.StaffId, str], ListDraftOrigin]


class ListRecordCheck(Enum):
    OMIT = "read the draft index only"


def _indexed_list_record(draft_id: str, planned: ListItemDestination,
                         load_list_draft: LoadListDraft) -> FiledDraft | NoListRecordForClaim:
    path = list_draft.list_records(planned.claim.keeper).path(planned.id)
    try:
        _ = path.stat()
    except FileNotFoundError:
        return NoListRecordForClaim()
    try:
        draft = load_list_draft(planned.claim.keeper, planned.id)
    except ValueError as error:
        raise OSError(f"Cannot read the saved List draft at {path}.") from error
    if not isinstance(draft, NewItemDraft) or draft.id.value != draft_id or draft.claim != planned.claim:
        raise OSError(f"{planned.id}: the saved List draft differs from the filing claim.")
    atomic_file.sync_folder(path.parent)
    return FiledDraft(ListItemDestination(planned.id, draft.claim))


def _draft_filing(folder: Path, *, repair_index: bool = True,
                  load_list_draft: LoadListDraft | ListRecordCheck = ListRecordCheck.OMIT) -> DraftFiling:
    """Read this draft's index and repair missing entries from its files."""
    for location in (_draft_index(folder), folder):
        receipt = _read_location_hint(location, receipt_only=True)
        if isinstance(receipt, (ListItemDestination, NativeSubmissionDestination)):
            filing = FiledDraft(receipt)
        else:
            pending = _read_location_hint(location)
            if isinstance(pending, NoRequestFile):
                continue
            if isinstance(pending, UnreadableRequestFile):
                raise pending.error
            if isinstance(pending, PendingFiling):
                return pending
            if isinstance(pending, ListItemDestination):
                filing = ClaimedDraft(pending)
                if load_list_draft is not ListRecordCheck.OMIT:
                    record = _indexed_list_record(folder.name, pending, load_list_draft)
                    if isinstance(record, FiledDraft):
                        filing = record
            elif _is_earlier_native_draft(folder, pending):
                return NativeDraftAwaitingReceipt(pending)
            else:
                filing = ClaimedDraft(pending)
        if repair_index and (location == folder or isinstance(filing, FiledDraft) and filing.destination != receipt):
            _write_draft_index(folder, filing)
        elif (repair_index and isinstance(receipt, NativeSubmissionDestination)
              and _is_earlier_native_draft(folder, receipt)):
            atomic_file.sync_folder(location)
        return filing
    return UnclaimedDraft()


@contextmanager
def _locked_legacy_list_target(folder: Path, members: staff.StaffSnapshot | None
                               ) -> Generator[LocatedSubmission | NoNativeSubmission]:
    """Read the native record named by a base-format draft marker."""
    try:
        key = (folder / "list-receipt-key").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        hint = _read_request_file(folder / "list-capture-target.json", folder.name)
        if isinstance(hint, NativeSubmissionDestination):
            with _locked_request(hint.address, members, recovered=hint) as lookup:
                yield _saved_draft(lookup) or NoNativeSubmission()
        else:
            yield NoNativeSubmission()
    else:
        with scoped_submission(read_submission_key(key), members=members) as item:
            yield item


def filed_list_submission(draft_id: str, recipient: staff.StaffId) -> SavedSubmission | None:
    """Read the native item for a published draft receipt without repairing or claiming the draft."""
    folder = _request_folder(draft_id)
    filing = _draft_filing(folder, repair_index=False)
    if not isinstance(filing, FiledDraft):
        return None
    receipt = filing.destination
    if (not isinstance(receipt, NativeSubmissionDestination) or receipt.recipient_id != recipient
            or _request_folder(receipt.request_id) != folder):
        return None
    located = locate_native_submission(receipt.address, receipt, search_stores=False)
    return located.saved() if isinstance(located, LocatedSubmission) else None


def _is_earlier_native_draft(folder: Path, destination: NativeSubmissionDestination) -> bool:
    return not destination.request_id.startswith(folder.name + "-")


def _claim_recovered_native_draft(folder: Path, saved: NativeSubmissionDestination) -> None:
    _write_location(folder / "pending.json", saved)
    _sync_draft_parents(folder)
    _write_draft_index(folder, NativeDraftAwaitingReceipt(saved))


def _publish_recovered_native_draft(folder: Path, saved: NativeSubmissionDestination) -> FiledDraft:
    atomic_file.sync_folder(saved.path.parent)
    filing = FiledDraft(saved)
    _write_draft_index(folder, filing)
    return filing


class ListDraftWriter(Protocol):
    def __call__(self, claim_number: Callable[[int], None]) -> str: ...


def file_list_draft(draft_id: new_item_dialog.ScheduledDraftId, payload_hash: str, *,
                    prepare: Callable[[], AbstractContextManager[tuple[ListDraftClaim, ListDraftWriter]]],
                    load_list_draft: LoadListDraft) -> ListItemDestination:
    """Recover the first Send or file a List item under its draft lock."""
    request_id = draft_id.value
    with _locked_filing_draft(request_id) as folder:
        _sync_draft_parents(folder)
        filing = _draft_filing(folder, load_list_draft=load_list_draft)
        candidate = filing.destination if isinstance(filing, (ClaimedDraft, FiledDraft)) else filing
        if not isinstance(candidate, (ListItemDestination, UnclaimedDraft)):
            raise DraftPending()
        if isinstance(filing, FiledDraft):
            assert isinstance(candidate, ListItemDestination)
            saved = candidate
            if saved.payload_hash != payload_hash:
                raise DraftAlreadyFiled(saved.id)
            local = _read_location_hint(folder, receipt_only=True)
            if isinstance(local, ListItemDestination) and (local.id, local.payload_hash) == (saved.id, saved.payload_hash):
                saved = local
        else:
            if isinstance(candidate, ListItemDestination) and candidate.payload_hash != payload_hash:
                raise DraftPending()
            pending = folder / "pending.json"
            try:
                with prepare() as (claim, save):
                    def claim_number(number: int) -> None:
                        planned = ListItemDestination(f"L{number}", claim)
                        _write_draft_index(folder, ClaimedDraft(planned))
                        _write_location(pending, planned)

                    saved = ListItemDestination(save(claim_number), claim)
            except SubmissionError:
                pending.unlink(missing_ok=True)
                (_draft_index(folder) / "pending.json").unlink(missing_ok=True)
                atomic_file.sync_folder(folder)
                atomic_file.sync_folder(_draft_index(folder))
                raise
            _write_draft_index(folder, FiledDraft(saved))
        receipt = folder / "receipt.json"
        if not receipt.is_file():
            _write_location(folder / "pending.json", saved)
            _publish_receipt(folder, saved)
        else:
            atomic_file.sync_folder(folder)
        return saved


def deliver_list_notices(root: Path, draft_id: new_item_dialog.ScheduledDraftId,
                         deliver: Callable[[ListAssignmentNotice, str, str], bool]) -> None:
    """Send each unconfirmed notice from the published receipt once."""
    folder = _attachment_root(root) / draft_id.value
    receipt = folder / "receipt.json"
    with exclusive(folder / ".notices.lock", wait=False) as lock:
        if lock is LockResult.BUSY:
            return
        saved = _read_location_hint(folder, receipt_only=True)
        if not isinstance(saved, ListItemDestination) or not saved.pending_notices:
            return
        for notice in saved.pending_notices:
            if deliver(notice, saved.id, f"new-item:{draft_id.value}:{notice.role}"):
                saved = replace(saved, confirmed=(*saved.confirmed, notice.recipient))
                _write_location(receipt, saved)
        for missed in saved.pending_notices:
            delivery_stops.record(1, f"New item notice {draft_id.value}:{missed.role}", 1)
        for notice in saved.pending_notices:
            unrouted_alert.notify(
                root, f"List of {saved.claim.keeper}", {"#": saved.id, "Change": notice.text},
                f"The assignment notice to {notice.recipient} could not be delivered.", (notice.recipient,),
                still_unrouted=lambda: True, instruction=f"Pass the notice on to {notice.recipient}.")


def pending_scheduled_notices(root: Path, *,
                              stopping: Callable[[], bool] = lambda: False) -> Iterator[new_item_dialog.ScheduledDraftId]:
    """Find published Scheduled receipts after a restart."""
    for receipt in _attachment_root(root).glob("s1-*/receipt.json"):
        if stopping():
            return
        draft = receipt.parent.name
        if new_item_dialog.SCHEDULED_DRAFT_ID.fullmatch(draft) is not None:
            try:
                saved = _read_location_hint(receipt.parent, receipt_only=True)
                if isinstance(saved, ListItemDestination) and saved.pending_notices:
                    yield new_item_dialog.ScheduledDraftId(draft)
            except (OSError, ValueError) as error:
                print(f"Review notice receipt {draft}: {error}", file=sys.stderr)


@contextmanager
def _locked_browser_request(address: SubmissionAddress, members: staff.StaffSnapshot | None, *,
                            page: str, page_recipient: new_item_dialog.PageRecipient,
                            refusal: SubmissionError | None) -> Generator[SubmissionLookup]:
    with _locked_filing_draft(address.request_id) as folder:
        with _locked_filed_draft(folder, members) as lookup:
            if isinstance(lookup, SubmissionLookup):
                yield lookup
                return
        if refusal is not None:
            raise refusal
        with _locked_browser_recipient(address, page, page_recipient) as lookup:
            yield lookup


@contextmanager
def _locked_browser_recipient(address: SubmissionAddress, page: str, page_recipient: new_item_dialog.PageRecipient,
                              *, moved_question: bool = False) -> Generator[SubmissionLookup]:
    owners = {address.recipient_id} if address.recipient_id else set[staff.StaffId]()
    while True:
        with investigation.recipient_locks(*owners):
            current = staff.snapshot()
            keeper = None
            if moved_question:
                keeper = list_producer(conf.read_or_repository("console"), current)
                if not isinstance(keeper, staff.StaffRow):
                    raise OSError("The List owner is unavailable.")
                recipient = current.by_id(address.recipient_id) or keeper
            else:
                recipient = _send_recipient(address, page, current, page_recipient)
            if recipient.id not in owners:
                owners.add(recipient.id)
                continue
            target = SubmissionAddress(address.kind, recipient.id, f"{address.request_id}-{address.kind}-{recipient.id}")
            if keeper is None:
                yield SubmissionLookup(_request_hint(target), NoNativeSubmission(), current, target, recipient)
                return

            report_route = cast(Callable[[staff.StaffId, staff.StaffSnapshot], ReportRoute],
                                import_module("scripts.production.the_list").report_route)
            planned = report_route(recipient.id, current)
            route = ListFilingRoute(keeper=planned.keeper, producer=planned.producer, unit=planned.unit,
                                    owner=recipient.id, source="nate via New item")
            yield MovedQuestionLookup(_request_hint(target), NoNativeSubmission(), current, target, recipient, route=route)
            return


@contextmanager
def _locked_filed_draft(folder: Path, members: staff.StaffSnapshot | None, *, on_list: bool = False
                        ) -> Generator[SubmissionLookup | NoNativeSubmission]:
    token = _browser_draft_token.get()
    recovery = isinstance(token, BrowserDraftRecoveryToken)
    filing = _draft_filing(folder, repair_index=not recovery)
    if isinstance(filing, UnclaimedDraft) and not recovery:
        with _locked_legacy_list_target(folder, members) as item:
            if isinstance(item, LocatedSubmission):
                _claim_recovered_native_draft(folder, item.destination)
                filing = _publish_recovered_native_draft(folder, item.destination)
    if not isinstance(filing, (ClaimedDraft, NativeDraftAwaitingReceipt, FiledDraft)):
        yield NoNativeSubmission()
        return
    hint = filing.destination
    if isinstance(hint, NativeSubmissionDestination):
        earlier = _is_earlier_native_draft(folder, hint)
        if earlier:
            if recovery:
                yield NoNativeSubmission()
                return
            if not on_list:
                raise DraftAlreadyFiled(hint.id)
        # A legacy receipt has no digest to check. Recovery files nothing new.
        if recovery and hint.browser_token_digest and not hmac.compare_digest(hint.browser_token_digest, token.digest):
            yield NoNativeSubmission()
            return
        if isinstance(filing, NativeDraftAwaitingReceipt):
            index = _draft_index(folder)
            if isinstance(_read_request_file(index / "pending.json", index.name), NoRequestFile):
                _write_draft_index(folder, filing)
        local = _read_location_hint(folder)
        relocated = isinstance(local, NativeSubmissionDestination) and local.owner != hint.owner
        must_exist = isinstance(filing, (NativeDraftAwaitingReceipt, FiledDraft))
        with _locked_request(hint.address, members, recovered=hint,
                             search_owner_stores=must_exist or relocated) as lookup:
            saved = _saved_draft(lookup)
            if saved is not None and (not recovery or saved.destination.browser_token_digest == hint.browser_token_digest):
                yield lookup
                return
        if must_exist:
            raise OSError(f"Cannot find the native record for request {hint.request_id}.")
    yield NoNativeSubmission()


def _recover_unverified_draft(request_id: str, members: staff.StaffSnapshot | None,
                              error: SubmissionError, *,
                              capture_target: ScopedSubmissionKey | new_item_dialog.NoBoundCaptureTarget
                              ) -> SavedSubmission:
    if is_draft_id(request_id):
        folder = _request_folder(request_id)
        if folder.is_dir() or _draft_index(folder).is_dir():
            with _locked_filing_draft(request_id), _locked_filed_draft(folder, members) as lookup:
                if isinstance(lookup, SubmissionLookup) and isinstance(lookup.native, LocatedSubmission):
                    item = lookup.native
                    _check_capture_target(capture_target, item.destination)
                    return _complete_receipt(folder, item.destination, lookup.hint, item.record, edited=True)
    raise error


def _discard_unfiled_send(folder: Path) -> None:
    images = folder / "images"
    if images.is_dir():
        shutil.rmtree(images)
    (folder / "pending.json").unlink(missing_ok=True)
    (folder / "first-message.json").unlink(missing_ok=True)
    index = _draft_index(folder)
    (index / "pending.json").unlink(missing_ok=True)
    atomic_file.sync_folder(index)
    (folder / "list-filing.json").unlink(missing_ok=True)
    (folder / "list-number").unlink(missing_ok=True)
    (folder / "list-preview.json").unlink(missing_ok=True)
    atomic_file.sync_folder(folder)


def _check_capture_target(target: ScopedSubmissionKey | new_item_dialog.NoBoundCaptureTarget,
                          saved: NativeSubmissionDestination) -> None:
    if isinstance(target, ScopedSubmissionKey) and target != ScopedSubmissionKey(
            saved.kind, saved.recipient_id, saved.id, saved.request_id):
        raise SubmissionConflict("This screenshot belongs to another item.")


def _browser_payload_fingerprints(
        request: NewItemRequest, words: str, evidence: Evidence, uploads: tuple[_ImageUpload, ...],
        screenshot: new_item_dialog.SubmissionScreenshot, delivery: InitialDelivery | NoInitialDelivery
        ) -> SubmissionFingerprints:
    digest = "" if isinstance(screenshot, new_item_dialog.NoPageScreenshot) else screenshot.digest
    content: list[object] = [request.kind, request.recipient_id, words, new_item_dialog.evidence_fields(evidence),
                             _image_fingerprints(uploads)]
    routing: list[object] = [request.page_recipient, asdict(request.page_state) if request.page_state else None, digest]
    if isinstance(delivery, InitialDelivery) and isinstance(delivery.list_assignee, ListCommandAssignee):
        routing.append(delivery.list_assignee.id)
    if request.page_recipient == new_item_dialog.PageRecipient.PRODUCER:
        routing.append(new_item_dialog.assignment_id(request.assignment))
    page = "list" if new_item_dialog.is_list_submission_page(request.page) else request.page
    return SubmissionFingerprints(
        _fingerprint([*content, *routing], notice=request.notice),
        _fingerprint([*content, page, *routing], notice=request.notice))


@dataclass(frozen=True)
class CommittedListPreview:
    """Identify the screenshot that the first List Send attached."""

    key: str
    digest: str


class NoCommittedListPreview(Enum):
    ABSENT = "no committed preview"


def _committed_list_preview(folder: Path) -> CommittedListPreview | NoCommittedListPreview:
    try:
        fields = cast(object, json.loads((folder / "list-preview.json").read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoCommittedListPreview.ABSENT
    if isinstance(fields, dict):
        values = cast(dict[str, object], fields)
        key = new_item_dialog.read_capture_key(values.get("key"))
        digest = values.get("digest")
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
            return CommittedListPreview(key, digest)
    raise OSError("Cannot read the committed List screenshot.")


@dataclass(frozen=True)
class ListDraftReplay:
    uploads: tuple[_ImageUpload, ...] = ()
    payload_matches: bool = False
    capture_matches: bool = False


def _list_draft_replay(folder: Path, send: ListDraftSend, intent: new_item_dialog.SubmissionCaptureIntent,
                       item: LocatedSubmission, delivery: InitialDelivery | NoInitialDelivery,
                       limits: NewItemLimits) -> ListDraftReplay:
    try:
        filing = send.prepare(limits)
        request = filing.request
        if request.kind == SubmissionKind.PROPOSAL and request.page_recipient != new_item_dialog.PageRecipient.PRODUCER:
            request = replace(request, page_recipient=new_item_dialog.PageRecipient.SELECTED)
        if not new_item_dialog.is_list_submission_page(request.page) or request.request_id != send.request_id or filing.refusal is not None:
            return ListDraftReplay()
        evidence = read_evidence(new_item_dialog.evidence_fields(request.evidence), limits.page_data)
        words = new_item_dialog.request_words(request)
        screenshot = filing.screenshot
        committed = _committed_list_preview(folder)
        requested = send.preview
        if isinstance(committed, CommittedListPreview):
            if not isinstance(requested, RequestedListPreview) or requested.key != committed.key:
                return ListDraftReplay()
            if isinstance(screenshot, new_item_dialog.NoPageScreenshot):
                screenshot = new_item_dialog.FiledPageScreenshot(committed.digest)
            elif screenshot.digest != committed.digest:
                return ListDraftReplay()
        elif isinstance(requested, RequestedListPreview) and isinstance(screenshot, new_item_dialog.NoPageScreenshot):
            return ListDraftReplay()
        uploads = _decode_images(request.images, limits)
        saved_digest = item.destination.payload_hash
        if item.destination.request_id.startswith(send.request_id + "-"):
            command_send = isinstance(request.notice, new_item_dialog.SubmissionNotice) and request.notice.from_command
            candidates = ((words, new_item_dialog.request_words(request, nate_requested=False))
                          if command_send and request.mockup_first else (words,))

            def matches_saved(payload: NewItemRequest) -> bool:
                for candidate in candidates:
                    fingerprints = _browser_payload_fingerprints(payload, candidate, evidence, uploads, screenshot, delivery)
                    if item.destination.draft_delivery_replay is DraftDeliveryReplay.LEGACY_RECEIPT:
                        if saved_digest == fingerprints.former:
                            return True
                    elif fingerprints.matches(saved_digest):
                        return True
                return False

            matches = matches_saved(request)
            stored_notice = item.details.notice
            if (not matches and isinstance(request.notice, new_item_dialog.SubmissionNotice) and request.notice.from_command
                    and (isinstance(stored_notice, new_item_dialog.DefaultSubmissionNotice)
                         or stored_notice.from_command and stored_notice.kind == request.notice.kind)):
                matches = matches_saved(replace(request, notice=stored_notice))
        else:
            earlier_id = "r2-" + send.request_id[3:]
            matches = saved_digest == _legacy_draft_fingerprint(earlier_id, request, words, uploads)
            if (not matches and request.notice == new_item_dialog.SubmissionNotice("feedback")
                    and isinstance(item.details.notice, new_item_dialog.DefaultSubmissionNotice)):
                legacy = replace(request, notice=item.details.notice)
                matches = saved_digest == _legacy_draft_fingerprint(earlier_id, legacy, words, uploads)
        if isinstance(screenshot, new_item_dialog.PageScreenshot):
            uploads = (*uploads, _ImageUpload(PAGE_SCREENSHOT, "png", screenshot.png))
        return ListDraftReplay(uploads, matches, item.details.capture_intent == intent)
    except SubmissionError:
        return ListDraftReplay()


def _has_list_capture_receipt(folder: Path, saved: NativeSubmissionDestination) -> bool:
    if not saved.has_capture_intent:
        return False
    capture = _read_request_file(folder / "list-capture-target.json", folder.name)
    return (isinstance(capture, NativeSubmissionDestination) and capture.address == saved.address
            and capture.payload_hash == saved.payload_hash and capture.id == saved.id)


def _submit_list_draft(send: ListDraftSend, members: staff.StaffSnapshot | None, *,
                       limits: NewItemLimits,
                       capture_intent: new_item_dialog.SubmissionCaptureIntent,
                       capture_target: ScopedSubmissionKey | new_item_dialog.NoBoundCaptureTarget,
                       initial_delivery: InitialDelivery | NoInitialDelivery) -> SavedSubmission:
    if not is_draft_id(send.request_id):
        raise SubmissionError("Invalid List draft ID.")
    with _locked_filing_draft(send.request_id) as folder:
        with _locked_filed_draft(folder, members, on_list=True) as lookup:
            if isinstance(lookup, SubmissionLookup) and isinstance(lookup.native, LocatedSubmission):
                item = lookup.native
                saved = item.destination
                if saved.draft_delivery_replay is DraftDeliveryReplay.SAME_SEND:
                    raise DraftAlreadyFiled(saved.id)
                _check_capture_target(capture_target, saved)
                replay = _list_draft_replay(folder, send, capture_intent, item, initial_delivery,
                                            new_item_dialog.read_saved_item_limits())
                earlier = _is_earlier_native_draft(folder, saved)
                receipt_folder = _request_folder(saved.request_id) if earlier else folder
                # Review can also write list-filing.json. Its receipt does not authorize a List retry.
                if saved.draft_delivery_replay is DraftDeliveryReplay.LEGACY_RECEIPT and not (
                        earlier or replay.payload_matches or _has_list_capture_receipt(folder, saved)
                        or record_store.saved_path_exists(receipt_folder / "list-preview.json")):
                    raise DraftAlreadyFiled(saved.id)
                completed = _complete_receipt(receipt_folder, saved, lookup.hint, item.record,
                                              edited=earlier or not (replay.payload_matches and replay.capture_matches),
                                              retry_uploads=replay.uploads, payload_matches=replay.payload_matches)
                if earlier and _read_location_hint(_draft_index(folder), receipt_only=True) != saved:
                    _ = _publish_recovered_native_draft(folder, saved)
                return completed
        if isinstance(capture_target, ScopedSubmissionKey):
            raise SubmissionConflict("This screenshot belongs to another item.")
        send.check_first_send()
        if callable(send.verify_author):
            assert isinstance(initial_delivery, InitialDelivery)
            initial_delivery = replace(initial_delivery, author=send.verify_author())
        filing = send.prepare(limits)
        request = filing.request
        if not new_item_dialog.is_list_submission_page(request.page) or request.request_id != send.request_id:
            raise SubmissionError("Invalid List draft request.")
        return _submit(request, members=members, limits=limits, screenshot=filing.screenshot,
                       capture_requested=filing.capture_requested, refusal=filing.refusal,
                       capture_intent=capture_intent, capture_target=capture_target, initial_delivery=initial_delivery,
                       list_preview=send.preview)


def _legacy_list_fingerprints(legacy_id: str, request: NewItemRequest, words: str,
                              uploads: tuple[_ImageUpload, ...]) -> tuple[str, ...]:
    exact = _legacy_draft_fingerprint(legacy_id, request, words, uploads)
    if request.notice == new_item_dialog.SubmissionNotice("feedback"):
        legacy = replace(request, notice=new_item_dialog.DefaultSubmissionNotice.FILED_KIND_FROM_REVIEW)
        return exact, _legacy_draft_fingerprint(legacy_id, legacy, words, uploads)
    return (exact,)


def _recover_pre_upgrade_native_draft(draft_folder: Path, address: SubmissionAddress, words: str,
                                      uploads: tuple[_ImageUpload, ...], members: staff.StaffSnapshot | None, *,
                                      request: NewItemRequest,
                                      capture_target: ScopedSubmissionKey | new_item_dialog.NoBoundCaptureTarget
                                      ) -> SavedSubmission | None:
    """Recover a native record from the base draft format."""
    legacy_id = "r2-" + address.request_id[3:]
    fingerprints = _legacy_list_fingerprints(legacy_id, request, words, uploads)
    address = replace(address, request_id=legacy_id)
    for fingerprint in fingerprints:
        folder = _request_folder(f"r4-{fingerprint}")
        if not folder.is_dir():
            continue
        with exclusive(folder / ".lock"):
            for candidate in _list_draft_candidates(folder, address, fingerprint):
                with _locked_request(candidate, members, list_recipient=address.recipient_id) as lookup:
                    item = _saved_draft(lookup, list_recipient=address.recipient_id)
                    if (item is None or item.destination.payload_hash != fingerprint
                            or address.recipient_id not in (item.destination.recipient_id, item.destination.owner)):
                        continue
                    if (fingerprint != fingerprints[0]
                            and item.details.notice != new_item_dialog.DefaultSubmissionNotice.FILED_KIND_FROM_REVIEW):
                        continue
                    saved = item.destination
                    _check_capture_target(capture_target, saved)
                    _claim_recovered_native_draft(draft_folder, saved)
                    completed = _complete_receipt(_request_folder(saved.request_id), saved, lookup.hint, item.record,
                                                  edited=True, retry_uploads=uploads,
                                                  payload_matches=saved.payload_hash == fingerprint)
                    _ = _publish_recovered_native_draft(draft_folder, saved)
                    return completed
    return None


@contextmanager
def _locked_list_draft(address: SubmissionAddress, members: staff.StaffSnapshot | None, *,
                       fingerprint: str, page_recipient: new_item_dialog.PageRecipient
                       ) -> Generator[SubmissionLookup]:
    """Recover the first deferred Send before the content lookup."""
    folder, _ = _prepare_request_folder(address.request_id)
    with exclusive(folder / ".lock"):
        hint = _read_request_file(folder / "list-capture-target.json", address.request_id)
        if isinstance(hint, NativeSubmissionDestination):
            with _locked_request(hint.address, members) as lookup:
                if _saved_draft(lookup) is not None:
                    yield lookup
                    return
        with _locked_draft_request(address, members, page="list", fingerprint=fingerprint,
                                   page_recipient=page_recipient) as lookup:
            yield lookup


def refuse_scheduled_draft_reuse(
        request_id: str, *, load_list_draft: LoadListDraft | ListRecordCheck = ListRecordCheck.OMIT) -> None:
    """Refuse a native Send with a Scheduled draft ID."""
    if not new_item_dialog.SCHEDULED_DRAFT_ID.fullmatch(request_id):
        return
    with _locked_filing_draft(request_id) as folder:
        filing = _draft_filing(folder, load_list_draft=load_list_draft)
        if isinstance(filing, FiledDraft) and isinstance(filing.destination, ListItemDestination):
            raise DraftAlreadyFiled(filing.destination.id)
        if isinstance(filing, ClaimedDraft) and isinstance(filing.destination, ListItemDestination):
            raise DraftPending()
        label = workflow.read().word(list_records.ItemType.SCHEDULED)
        raise SubmissionConflict(f"This draft ID is for {label}. Start a new draft for this item type.")


def submit(
    request: NewItemRequest | new_item_dialog.UnverifiedDraftRetry | ListDraftSend, *, members: staff.StaffSnapshot | None = None,
    limits: NewItemLimits | None = None,
    screenshot: new_item_dialog.SubmissionScreenshot = new_item_dialog.NO_PAGE_SCREENSHOT,
    capture_requested: bool = False, refusal: SubmissionError | None = None,
    capture_intent: new_item_dialog.SubmissionCaptureIntent = new_item_dialog.NoDeferredCapture.ABSENT,
    capture_target: ScopedSubmissionKey | new_item_dialog.NoBoundCaptureTarget = new_item_dialog.NoBoundCaptureTarget.UNBOUND,
    initial_delivery: InitialDelivery | NoInitialDelivery = NO_INITIAL_DELIVERY,
) -> SavedSubmission:
    """Save the native item or recover the first Send for this draft."""
    refuse_scheduled_draft_reuse(request.request_id)
    if isinstance(capture_intent, new_item_dialog.DeferredCaptureIntent) and (
            capture_intent.submitted_draft_id != request.request_id
            or not new_item_dialog.capture_key_matches_draft(capture_intent.capture_key, request.request_id)
            or (DRAFT_ID.fullmatch(request.request_id)
                and (not isinstance(request, NewItemRequest) or not new_item_dialog.is_list_submission_page(request.page)))):
        raise SubmissionError("The screenshot belongs to another draft.")
    if isinstance(request, new_item_dialog.UnverifiedDraftRetry):
        return _recover_unverified_draft(request.request_id, members, request.error, capture_target=capture_target)
    limits = limits if limits is not None else new_item_dialog.read_new_item_limits()
    if isinstance(request, ListDraftSend):
        return _submit_list_draft(request, members, limits=limits, capture_intent=capture_intent, capture_target=capture_target,
                                  initial_delivery=initial_delivery)
    if new_item_dialog.is_list_submission_page(request.page):
        if BROWSER_DRAFT_ID.fullmatch(request.request_id):
            filing = ListDraftFiling(request, screenshot, capture_requested, refusal)
            return _submit_list_draft(ListDraftSend(request.request_id, lambda _: filing), members, limits=limits,
                                      capture_intent=capture_intent, capture_target=capture_target, initial_delivery=initial_delivery)
        return _submit(request, members=members, limits=limits, screenshot=screenshot,
                       capture_requested=capture_requested, refusal=refusal,
                       capture_intent=capture_intent, capture_target=capture_target, initial_delivery=initial_delivery)
    try:
        return _submit(request, members=members, limits=limits, screenshot=screenshot,
                       capture_requested=capture_requested, refusal=refusal,
                       capture_intent=capture_intent, capture_target=capture_target, initial_delivery=initial_delivery)
    except SubmissionError as error:
        return _recover_unverified_draft(request.request_id, members, error, capture_target=capture_target)


def _submit(request: NewItemRequest, *, members: staff.StaffSnapshot | None, limits: NewItemLimits,
            screenshot: new_item_dialog.SubmissionScreenshot, capture_requested: bool,
            refusal: SubmissionError | None, capture_intent: new_item_dialog.SubmissionCaptureIntent,
            capture_target: ScopedSubmissionKey | new_item_dialog.NoBoundCaptureTarget,
            initial_delivery: InitialDelivery | NoInitialDelivery,
            list_preview: ListPreviewRequest = NoRequestedListPreview.ABSENT) -> SavedSubmission:
    # An old form can have no recorded owner. Resolve it under the keeper lock.
    if request.recipient_id or not isinstance(initial_delivery, MovedQuestionDelivery):
        check_recipient_id(request.recipient_id)
    request_id = read_request_id(request.request_id)
    submitted_draft_id = request_id
    listed = new_item_dialog.list_kind(request.kind)
    kind = SubmissionKind.INVESTIGATION if listed is not None else read_kind(request.kind)
    notice = request.notice
    if isinstance(notice, new_item_dialog.DefaultSubmissionNotice) and listed is not None:
        notice = new_item_dialog.SubmissionNotice(listed)
    if request.page and request.page not in page_frame.OWNER_PAGES:
        raise SubmissionError("Open the New item dialog from a page owner.")
    if not request.page and request.page_recipient != new_item_dialog.PageRecipient.PAGE_OWNER:
        raise SubmissionError("Select a recipient from the New item dialog.")
    producer_route = request.page_recipient == new_item_dialog.PageRecipient.PRODUCER
    if isinstance(request.assignment, new_item_dialog.ChosenAssignee) and not producer_route:
        raise SubmissionError("Select a producer for the assignee.")
    if request.page and kind == SubmissionKind.PROPOSAL and not producer_route:
        request = replace(request, page_recipient=new_item_dialog.PageRecipient.SELECTED)
    legacy_draft = DRAFT_ID.fullmatch(request_id) is not None
    browser_draft = BROWSER_DRAFT_ID.fullmatch(request_id) is not None
    list_page_request = new_item_dialog.is_list_submission_page(request.page)
    list_draft = browser_draft and list_page_request
    legacy_list_draft = legacy_draft and list_page_request
    if producer_route and legacy_draft:
        raise SubmissionError("Open New item again to select a producer.")
    if request_id.startswith(("r2-", "r3-", "r4-", "r5-", "r6-")) and not (legacy_draft or browser_draft):
        raise SubmissionError("Invalid draft request ID.")
    address = (SubmissionAddress(kind, request.recipient_id, request_id) if legacy_draft or browser_draft
               else _request_address(kind, request.recipient_id, request_id))
    nate_requested = (not isinstance(initial_delivery, InitialDelivery)
                      or initial_delivery.author is NewItemAuthor.DECIDING_USER
                      or initial_delivery.author.name == "nate")
    command = new_item_dialog.command_filing(notice)
    if isinstance(initial_delivery, InitialDelivery) and isinstance(command, new_item_dialog.CommandFiling):
        author = initial_delivery.author
        if isinstance(author, staff.StaffRow):
            if command.filer != new_item_dialog.StaffFiler(author.id):
                raise SubmissionConflict("The command filer does not match the current owner.")
        elif command.words is new_item_dialog.FilingWords.FILER:
            raise SubmissionConflict("The command filer has no current owner proof.")
        nate_requested = command.words is new_item_dialog.FilingWords.NATE
    words = new_item_dialog.request_words(request, nate_requested=nate_requested)
    evidence = read_evidence(new_item_dialog.evidence_fields(request.evidence), limits.page_data)
    uploads = _decode_images(request.images, limits)
    if list_draft:
        legacy_words = words if nate_requested else new_item_dialog.request_words(request)
        previous = _recover_pre_upgrade_native_draft(_request_folder(request_id), address, legacy_words, uploads, members,
                                                    request=request, capture_target=capture_target)
        if previous is not None:
            return previous
    state = request.page_state
    missing_capture = capture_requested and isinstance(screenshot, new_item_dialog.NoPageScreenshot)
    unverified = refusal is not None or missing_capture
    if refusal is None and (missing_capture or isinstance(screenshot, new_item_dialog.FiledPageScreenshot)):
        refusal = new_item_dialog.SubmissionScreenshotExpired()
    if refusal is not None and (list_draft or not (legacy_draft or browser_draft)):
        raise refusal

    if browser_draft:
        fingerprints = _browser_payload_fingerprints(request, words, evidence, uploads, screenshot, initial_delivery)
    elif legacy_draft:
        fingerprints = SubmissionFingerprints(_legacy_draft_fingerprint(request_id, request, words, uploads))
    else:
        fingerprints = _submission_fingerprints(replace(request, evidence=evidence), words, uploads)
    payload_hash = fingerprints.current
    if isinstance(screenshot, new_item_dialog.PageScreenshot):
        total = len(screenshot.png) + sum(len(upload.data) for upload in uploads)
        if (len(uploads) >= limits.images or len(screenshot.png) > limits.image_bytes
                or total > limits.total_image_bytes):
            raise SubmissionError("The screenshot and pasted images exceed the attachment limits.")
        uploads = (*uploads, _ImageUpload(PAGE_SCREENSHOT, "png", screenshot.png))
        if kind != SubmissionKind.BUG and isinstance(evidence, new_item_dialog.PageDataEvidence):
            evidence = NoEvidence()
        if state is not None:
            state = replace(state, viewport=screenshot.viewport, include_screenshot=True)
    elif state is not None and (isinstance(capture_intent, new_item_dialog.DeferredCaptureIntent)
                                or not (legacy_draft or list_draft)):
        state = replace(state, viewport=None, include_screenshot=False)
    request = replace(request, kind=kind, evidence=evidence, page_state=state)
    moved_question = kind == SubmissionKind.QUESTION and isinstance(initial_delivery, MovedQuestionDelivery)
    try:
        if list_draft:
            locked = _locked_browser_recipient(address, request.page, request.page_recipient, moved_question=moved_question)
        elif browser_draft:
            locked = _locked_browser_request(address, members, page=request.page,
                                             page_recipient=request.page_recipient, refusal=refusal)
        elif legacy_list_draft:
            locked = _locked_list_draft(address, members, fingerprint=payload_hash, page_recipient=request.page_recipient)
        elif legacy_draft:
            locked = _locked_draft_request(address, members, page=request.page, fingerprint=payload_hash,
                                           page_recipient=request.page_recipient)
        else:
            folder = _request_folder(request_id)
            request_exists = folder.is_dir()
            if request_exists:
                # Only a receipt proves the first writer finished publication.
                receipt = _request_hint(address, receipt_only=True)
                hint = _request_hint(address) if isinstance(receipt, NoRequestFile) else receipt
                try:
                    found = locate_native_submission(address, hint, members=members)
                except OSError:
                    found = NoNativeSubmission()
                if (isinstance(receipt, NativeSubmissionDestination) and isinstance(found, LocatedSubmission)
                        and found.destination == replace(receipt, path=found.destination.path)):
                    destination = found.destination
                    location_changed = destination.path != receipt.path
                    with investigation.recipient_locks(receipt.owner) if location_changed else nullcontext():
                        # Check the receipt and record again under the transfer lock.
                        if location_changed:
                            found = (locate_native_submission(address, destination, members=members, search_stores=False)
                                     if _request_hint(address, receipt_only=True) == receipt else NoNativeSubmission())
                        if isinstance(found, LocatedSubmission) and found.destination == destination:
                            _check_same_request(receipt, request, fingerprints)
                            _stage_initial_delivery(folder, address, initial_delivery)
                            return _complete_receipt(folder, destination, receipt, found.record,
                                                     retry_uploads=uploads, payload_matches=True)
            locked = _locked_request(address, members, for_send=True, page=request.page,
                                     page_recipient=request.page_recipient)

        with locked as lookup:
            hint, located, current = lookup.hint, lookup.native, lookup.members
            address = lookup.address
            request_id = address.request_id
            request = replace(request, request_id=request_id, recipient_id=address.recipient_id)
            folder = _request_folder(request_id)
            request_exists = folder.is_dir()
            if isinstance(located, LocatedSubmission):
                saved = located.destination
                original_capture = located.details.capture_intent
                payload_matches = fingerprints.matches(saved.payload_hash)
                _check_capture_target(capture_target, saved)
                if isinstance(original_capture, new_item_dialog.DeferredCaptureIntent):
                    edited = (unverified or not payload_matches
                              or (isinstance(capture_intent, new_item_dialog.DeferredCaptureIntent)
                                  and capture_intent.capture_key != original_capture.capture_key))
                elif browser_draft:
                    edited = (unverified or not payload_matches
                              or saved.draft_delivery_replay is DraftDeliveryReplay.LIST_DRAFT)
                else:
                    _check_same_request(saved, request, fingerprints, draft=legacy_draft)
                    edited = False
                _stage_initial_delivery(folder, address, initial_delivery)
                lookup.bind_draft()
                completed = _complete_receipt(folder, saved, hint, located.record, edited=edited,
                                              retry_uploads=uploads, payload_matches=payload_matches)
                return replace(completed, reused=True) if legacy_draft else completed
            if isinstance(capture_target, ScopedSubmissionKey):
                raise SubmissionConflict("This screenshot belongs to another item.")
            if refusal is not None:
                raise refusal
            if isinstance(capture_intent, new_item_dialog.DeferredCaptureIntent) and len(uploads) >= limits.images:
                raise SubmissionError("The screenshot and pasted images exceed the attachment limits.")
            if (folder / "receipt.json").is_file():
                raise OSError(f"Cannot find the native record for request {request_id}.")
            if isinstance(hint, UnreadableRequestFile):
                raise hint.error
            if isinstance(hint, ListItemDestination):
                raise OSError("The draft has another destination.")
            if not browser_draft and not isinstance(hint, NoRequestFile):
                _check_same_request(hint, request, fingerprints, draft=legacy_draft)

            assert current is not None
            recipient = lookup.recipient
            assert recipient is not None
            if not moved_question and isinstance(initial_delivery, InitialDelivery) and base_kind(recipient.kind) != "producer":
                # A pending record can resume with its original recipient and payload.
                if (not isinstance(hint, (PendingFiling, NativeSubmissionDestination))
                        or not (folder / "pending.json").is_file()
                        or isinstance(hint, NativeSubmissionDestination) and hint.owner != recipient.id):
                    raise SubmissionError("Pick a producer.")
                _check_same_request(hint, request, fingerprints)
            destination = ((folder if proposal_issue.moved() else proposal_folder(recipient, current))
                           if kind == SubmissionKind.PROPOSAL else NoNativeFolder(kind))
            if kind == SubmissionKind.PROPOSAL and isinstance(destination, NoNativeFolder):
                raise SubmissionError("Select a recipient with a native proposal folder.")
            route: ListFilingRoute | ListFilingUnavailable | NoListFiling = NoListFiling()
            if isinstance(lookup, MovedQuestionLookup):
                route = lookup.route
            elif producer_route:
                member = assigned_member(request.assignment, recipient, current)
                if isinstance(initial_delivery, InitialDelivery):
                    source = (initial_delivery.command_source(notice) if isinstance(notice, new_item_dialog.SubmissionNotice)
                              and notice.from_command else "nate via New item")
                    unit = member.name if base_kind(member.kind) == "unit" else ""
                    author = initial_delivery.author
                    route = _plan_producer_filing(PendingProducerFiling(
                        member.id, recipient.id, unit, source, author.id if isinstance(author, staff.StaffRow) else author), current)
            elif isinstance(initial_delivery, InitialDelivery) and (list_page_request or kind is SubmissionKind.PROPOSAL):
                author = initial_delivery.author
                route = _plan_list_filing(PendingSelectedFiling(
                    initial_delivery.list_assignee, author.id if isinstance(author, staff.StaffRow) else author),
                    recipient, current, notice)
            if kind is SubmissionKind.PROPOSAL and isinstance(route, ListFilingUnavailable):
                label = workflow.read().word(list_records.ItemType.PROPOSAL)
                raise SubmissionError(f"Cannot file the {label} on the List: {route.reason}")
            item_route = route.item_route if isinstance(route, ListFilingUnavailable) else route
            if (_is_investigation(address) and isinstance(route, ListFilingUnavailable)
                    and isinstance(item_route, NoListFiling) and list_settings.is_moved(list_settings.Family.INVESTIGATIONS)):
                # The kept save holds the words and pictures. The server repeats it until the List has a keeper.
                raise OSError(f"Cannot file {request_id} on the List: {route.reason}")
            pending_file = folder / "pending.json"
            images = tuple(upload.reference for upload in uploads)
            proof = reply_tokens.mint()
            details = ReviewSubmission(request_id, payload_hash, evidence, images,
                                       page_state=request.page_state or NoBugPageState(), capture_intent=capture_intent,
                                       reply_proof=proof, notice=notice, assignment=request.assignment,
                                       image_digests=tuple((upload.reference.id, upload.digest) for upload in uploads))
            destinations: list[NativeSubmissionDestination] = []
            staging_started = False

            def before_write(identity: str, path: Path) -> None:
                nonlocal staging_started
                if not staging_started:
                    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                    staging_started = True
                    if legacy_list_draft and (folder / "images").is_dir():
                        # The draft fingerprint excludes the page screenshot.
                        shutil.rmtree(folder / "images")
                    _save_images(folder, request, uploads)
                    lookup.bind_draft()
                    _sync_draft_parents(folder)
                path = path.resolve()
                token = _browser_draft_token.get() if browser_draft else None
                token_digest = token.digest if isinstance(token, CurrentBrowserDraftToken) else ""
                draft_delivery_replay = DraftDeliveryReplay.LEGACY_RECEIPT
                if browser_draft:
                    draft_delivery_replay = DraftDeliveryReplay.LIST_DRAFT if list_draft else DraftDeliveryReplay.SAME_SEND
                saved = NativeSubmissionDestination(identity, kind, address.recipient_id, request_id,
                                                    payload_hash, path, path, recipient.id,
                                                    browser_token_digest=token_digest,
                                                    has_capture_intent=isinstance(capture_intent,
                                                                                 new_item_dialog.DeferredCaptureIntent),
                                                    draft_delivery_replay=draft_delivery_replay)
                if list_draft and saved.has_capture_intent:
                    _write_location(_request_folder(submitted_draft_id) / "list-capture-target.json", saved)
                if browser_draft:
                    _write_draft_index(folder, ClaimedDraft(saved))
                _write_location(pending_file, saved)
                if isinstance(route, dict):
                    _write_request_file(folder / "list-filing.json", route)
                elif isinstance(route, ListFilingUnavailable):
                    fields = {"unavailable": route.reason}
                    retry = route.retry
                    if isinstance(retry, PendingSelectedFiling):
                        if isinstance(retry.assignee, ListCommandAssignee):
                            fields["assignee"] = retry.assignee.id
                    else:
                        fields.update(owner=retry.owner, producer=retry.producer, unit=retry.unit, source=retry.source)
                    if isinstance(retry.author, str):
                        fields["author"] = retry.author
                    _write_request_file(folder / "list-filing.json", fields)
                if isinstance(list_preview, RequestedListPreview) and isinstance(screenshot, new_item_dialog.PageScreenshot):
                    _write_request_file(folder / "list-preview.json",
                                        {"key": list_preview.key, "digest": screenshot.digest})
                _stage_initial_delivery(folder, address, initial_delivery)
                destinations[:] = [saved]

            try:
                if not isinstance(notice, new_item_dialog.SubmissionNotice) or not notice.from_command:
                    new_item_dialog.log_page_send(request.page, request_id)
                if browser_draft and (not isinstance(hint, NoRequestFile) or (folder / "images").exists()):
                    _discard_unfiled_send(folder)
                record = _file(kind, recipient, words, details, current, destination, before_write, item_route,
                               moved_question=moved_question)
            except Exception:
                if not browser_draft or not staging_started:
                    raise
                if destinations:
                    saved = destinations[0]
                    found = _read_native_submission(address, saved.path, saved.owner, current)
                    if isinstance(found, LocatedSubmission):
                        _check_same_request(found.destination, request, fingerprints, draft=legacy_draft)
                        filed = replace(found.destination, browser_token_digest=saved.browser_token_digest,
                                        draft_delivery_replay=saved.draft_delivery_replay)
                        return _complete_receipt(folder, filed, saved, found.record, first_send=True)
                _discard_unfiled_send(folder)
                raise
            saved, = destinations
            return _complete_receipt(folder, saved, saved, record, first_send=browser_draft or (
                (legacy_draft or not request_exists) and isinstance(hint, NoRequestFile)))
    except (list_destination.InvestigationError, proposal_issue.Refusal, update_registration.RegistrationFailure,
            update_registration.InputError, record_store.RecordAllocationRefused, Refusal,
            _UnreadableOwnerDocument) as error:
        raise SubmissionError(str(error)) from error


def _request_address(kind: SubmissionKind, recipient_id: staff.StaffId, request_id: str) -> SubmissionAddress:
    require_request_binding(kind, recipient_id, request_id)
    return SubmissionAddress(kind, recipient_id, request_id)


class SavedSubmissionMissing(SubmissionError):
    """The scoped item no longer exists."""


@contextmanager
def submission_for_delivery(address: SubmissionAddress) -> Generator[LocatedSubmission | NoNativeSubmission]:
    """Read the current native owner under the same locks as a move."""
    with _locked_request(address) as lookup:
        if isinstance(lookup.native, NoNativeSubmission) and isinstance(lookup.hint, UnreadableRequestFile):
            raise lookup.hint.error
        yield lookup.native


@contextmanager
def scoped_submission(scoped: ScopedSubmissionKey, *, members: staff.StaffSnapshot | None = None
                      ) -> Generator[LocatedSubmission]:
    """Select the exact native record and hold its lock through the action."""
    address = _request_address(scoped.kind, scoped.recipient_id, scoped.request_id)
    with _locked_request(address, members) as lookup:
        located = lookup.native
        if not isinstance(located, LocatedSubmission) or located.destination.id != scoped.item_id:
            raise SavedSubmissionMissing("The sent item does not exist.")
        yield located


def committed_page_captures(*, stopping: Callable[[], bool] = lambda: False
                            ) -> Iterator[tuple[ScopedSubmissionKey, new_item_dialog.DeferredCaptureIntent, bool]]:
    """Read capture intents from the native items named by receipt hints."""
    for folder in _attachment_root().glob("*"):
        if stopping():
            return
        if not folder.name.startswith(("r2-", "r4-", "r5-", "r6-")) or not folder.is_dir():
            continue
        try:
            hint = _read_location_hint(folder)
            if (not isinstance(hint, NativeSubmissionDestination) or not hint.has_capture_intent
                    or _request_folder(hint.request_id) != folder):
                continue
            with _locked_request(hint.address) as lookup:
                located = lookup.native
                if not isinstance(located, LocatedSubmission):
                    continue
                intent = located.details.capture_intent
                attached = PAGE_SCREENSHOT in located.details.images
                saved = located.destination
            if isinstance(intent, new_item_dialog.DeferredCaptureIntent):
                yield ScopedSubmissionKey(saved.kind, saved.recipient_id, saved.id, saved.request_id), intent, attached
        except (OSError, ValueError) as error:
            print(f"Review capture recovery for {folder.name}: {error}", file=sys.stderr)


def read_attached_page_screenshot(target: ScopedSubmissionKey, request: new_item_dialog.PageCaptureRequest
                                  ) -> new_item_dialog.PageScreenshot:
    """Read the PNG already attached to the native record."""
    limit = new_item_dialog.read_stored_image_byte_limit()
    with scoped_submission(target) as located:
        if PAGE_SCREENSHOT not in located.details.images:
            raise SubmissionError("The screenshot is no longer attached.")
        path = image_folder(located.details) / PAGE_SCREENSHOT.id / PAGE_SCREENSHOT.file
        with path.open("rb") as stream:
            image = stream.read(limit + 1)
    if len(image) > limit or not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise SubmissionError("The attached screenshot is invalid.")
    return new_item_dialog.PageScreenshot(image, new_item_dialog.PageViewport(request.width, request.height, request.dark))


def _located_reply(key: str) -> LocatedSubmission:
    """Find the current native note for a saved delivery."""
    scoped = read_submission_key(key)
    address = _request_address(scoped.kind, scoped.recipient_id, scoped.request_id)
    located = locate_native_submission(address, _request_hint(address))
    if not isinstance(located, LocatedSubmission) or located.destination.id != scoped.item_id:
        raise reply_tokens.UnavailableReplyToken("Cannot find the note for this reply token.")
    return located


@dataclass(frozen=True)
class SavedAnswer:
    """The newest answer of an agent to a New item, with its real author."""
    sender: staff.StaffId
    words: str


@dataclass(frozen=True)
class SentItem:
    """What the native record says about the answer of a New item.

    Nate opens the first wait with the New item. Each follow-up of nate on its card opens the next wait.
    A Proposal has only the day when nate sent it.
    The asked agent is the assignee that nate chose, or else the owner.
    """
    owner: staff.StaffId
    asked: staff.StaffId
    filed: str
    filed_day: str
    awaiting_reply: bool
    answer: SavedAnswer | None
    record_key: str
    wait: int
    reply_hash: str


def sent_item(key: str) -> SentItem:
    """Read the owner, the wait and the newest answer of a New item, on the List or in its source store."""
    located = _located_reply(key)
    record, owner = located.record, located.destination.owner
    filed = filed_day = record_key = ""
    match record:
        case update_registration.QuestionRecord():
            log = review_events.decode(record.item.get("review_log", ""))
        case Issue():
            log, filed_day = proposal_issue.review_log(record), record.value("date_created")
            record_key = cast(Callable[[Issue], str], import_module("scripts.review_links.review_items").proposal_key)(record)
        case investigation.Investigation():
            log, filed, record_key = record.log, record.filed, investigation.investigation_record_key(record)
    answer = next((SavedAnswer(staff.StaffId(event.who), event.words.removeprefix("Answer: "))
                   for event in reversed(log) if event.words.startswith("Answer: ")), None)
    if answer is None and isinstance(record, investigation.Investigation) and record.answered:
        answer = SavedAnswer(owner, record.answer)
    follow_ups = sum(event.who == "nate" and event.words.startswith("question: ") for event in log)
    asked = new_item_dialog.asked_agent(located.details.assignment, owner)
    return SentItem(owner, asked, filed, filed_day, _awaiting_reply(record), answer, record_key, 1 + follow_ups, located.details.reply_token_sha256)


def list_place(key: str) -> tuple[staff.StaffId, str] | None:
    """Return the List producer and the item ID of a New item. With no active List producer it has no List item."""
    located = _located_reply(key)
    return record_place(located.destination.path, located.record, located.details)


def record_place(path: Path, record: NativeSubmittedRecord, details: ReviewSubmission) -> tuple[staff.StaffId, str] | None:
    """Return the List producer and the item ID of the native record of a New item."""
    if isinstance(record, update_registration.QuestionRecord):
        if path.parent.name == "unallocated-list" or not update_registration.list_question_path(path):
            return None
        return list_records.question_store(path).owner, list_records.load_question_item(path).id
    if isinstance(record, investigation.Investigation):
        place = record.list_destination
    elif proposal_issue.on_list(path):
        row = proposal_issue.list_row(path)
        return row.keeper, row.item.id
    else:
        reservation = cast(Callable[[Path], object], import_module("scripts.production.the_list").review_reservation)
        place = reservation(list_filing_reservation(details))
    return (place.keeper, f"L{place.number}") if isinstance(place, list_destination.ListDestination) else None


@dataclass(frozen=True)
class ListReply:
    """The agents that can answer a New item on the List, in order, and its answer command. No open wait gives no command.

    The guide tells how to answer a Bug, an Investigation or a Proposal.
    """
    route: tuple[staff.StaffId, ...]
    command: str
    guide: str

    @property
    def receiver(self) -> staff.StaffId:
        return self.route[0]

    @property
    def text(self) -> str:
        """Return the end of a message to an agent on the route. The command stays last."""
        return "\n".join(line for line in (self.guide, self.command) if line)


def list_reply(key: str) -> ListReply | None:
    """Return the reply of a New item on the List. Return None when it has no List item."""
    reply = cast(Callable[[str], tuple[tuple[staff.StaffId, ...], str, str] | None],
                 import_module("scripts.production.the_list").sent_item_reply)(key)
    return ListReply(*reply) if reply is not None else None


def current_reply_proof(key: str) -> reply_tokens.ReplyTokenProof:
    """Get the proof of the current native note."""
    proof = _located_reply(key).details.reply_proof
    if not isinstance(proof, reply_tokens.ReplyTokenProof):
        raise reply_tokens.UnavailableReplyToken("The item has no proof for delivery.")
    return proof


def renew_legacy_reply(located: LocatedSubmission) -> SavedSubmission:
    """Give a waiting legacy item a new proof while the caller holds its recipient locks."""
    saved = located.saved()
    if not saved.awaiting_reply or not isinstance(saved.details.reply_proof, reply_tokens.LegacyReplyProof):
        return saved
    target = located.destination
    lock = (update_registration.wrap_question_locks(target.owner) if target.kind == SubmissionKind.QUESTION
            else proposal_issue.issue_lock(target.path) if target.kind == SubmissionKind.PROPOSAL
            else nullcontext())
    with lock:
        current = _read_native_submission(target.address, target.path, target.owner)
        if not isinstance(current, LocatedSubmission) or current.destination.id != target.id:
            raise reply_tokens.UnavailableReplyToken("Cannot find the note for this reply token.")
        if _awaiting_reply(current.record) and isinstance(current.details.reply_proof, reply_tokens.LegacyReplyProof):
            identity = current.details.proof_identity(target.id)
            with reply_proofs.publishing(identity, reply_proofs.NoteProof(reply=reply_tokens.mint())):
                pass
            current = _read_native_submission(target.address, target.path, target.owner)
            if not isinstance(current, LocatedSubmission) or current.destination.id != target.id:
                raise reply_tokens.UnavailableReplyToken("Cannot read the renewed reply proof.")
        return replace(saved, path=target.path, owner=target.owner, record=current.record, details=current.details)


def attach_picture(scoped: ScopedSubmissionKey, number: int, source: Path) -> None:
    """Add one numbered upload. Keep the filing digest and all earlier inline receipts."""
    reference = ImageReference(f"{number:012x}", "image" + source.suffix)
    with scoped_submission(scoped) as located:
        target = located.destination
        lock = (update_registration.wrap_question_locks(target.owner) if target.kind == SubmissionKind.QUESTION
                else proposal_issue.issue_lock(target.path) if target.kind == SubmissionKind.PROPOSAL
                else nullcontext())
        with lock:
            current = _read_native_submission(target.address, target.path, target.owner)
            if not isinstance(current, LocatedSubmission) or current.destination.id != target.id:
                raise SavedSubmissionMissing("The item changed.")
            origin = current.details
            folder = image_folder(origin)
            path = folder / reference.id / reference.file
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            if any(item.id == reference.id for item in origin.images):
                if reference in origin.images and dict(origin.image_digests).get(reference.id) == digest:
                    return
                raise SubmissionError("The item already has another picture at this number.")
            limits = new_item_dialog.read_new_item_limits()
            used = sum((folder / item.id / item.file).stat().st_size for item in origin.images)
            if len(origin.images) >= limits.images or used + source.stat().st_size > limits.total_image_bytes:
                raise SubmissionError("The pictures exceed the attachment limits.")
            if not path.is_file():
                # The filing lock excludes another try for this picture.
                prefix = image_store.DRAFT_PREFIX + reference.id
                for draft in folder.glob(prefix + "*"):
                    if draft.name == prefix or draft.name.startswith(prefix + "-"):
                        shutil.rmtree(draft)
                _ = image_store.register_file(source, folder, owner=target.owner, subject="Review request " + origin.request_id,
                                              identity=reference.id, private=True)
                atomic_file.sync_folder(folder)
                atomic_file.sync_folder(folder.parent)
            elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise SubmissionError("The stored picture has different data.")
            details = replace(origin, images=tuple(sorted((*origin.images, reference), key=lambda item: item.id)),
                              image_digests=tuple(sorted((*origin.image_digests, (reference.id, digest)))))
            record = current.record
            if isinstance(record, update_registration.QuestionRecord):
                record.item["review_submission"] = new_item_dialog.stored_submission(details)
                update_registration.write_question_record(record)
            elif isinstance(record, Issue):
                text = proposal_issue.read_issue(target.path)
                fields = {"review_submission": json.dumps(new_item_dialog.stored_submission(details))}
                text, _ = proposal_issue.set_fields(text, fields, target.path)
                proposal_issue.write_issue(target.path, text)
            else:
                _write_investigation_submission(current, details)


def _with_screenshot(details: ReviewSubmission, owner: staff.StaffId,
                     image: bytes | new_item_dialog.PageScreenshot) -> ReviewSubmission:
    """Store the screenshot and keep the page data for a Bug report."""
    state = details.page_state
    evidence = details.evidence if isinstance(state, new_item_dialog.BugPageState) else NoEvidence()
    if isinstance(image, new_item_dialog.PageScreenshot):
        if isinstance(state, new_item_dialog.BugPageState):
            state = replace(state, viewport=image.viewport, include_screenshot=True)
        evidence = details.evidence
        image = image.png
    reference = PAGE_SCREENSHOT
    if ((isinstance(details.page_state, NoBugPageState)
         and not isinstance(details.evidence, (new_item_dialog.PageDataEvidence, NoEvidence)))
            or reference in details.images):
        return details
    settings = conf.read("review_links")
    if len(details.images) >= settings.whole_upper_bound("new_item.max_images"):
        return details
    images = image_folder(details)
    used = sum((images / item.id / item.file).stat().st_size for item in details.images)
    path = images / reference.id / reference.file
    size = path.stat().st_size if path.is_file() else len(image)
    if (size > settings.whole_upper_bound("new_item.max_image_bytes")
            or used + size > settings.whole_upper_bound("new_item.max_total_image_bytes")):
        return details
    if not path.is_file():
        with tempfile.TemporaryDirectory(prefix=".screenshot-", dir=images.parent) as temporary:
            source = Path(temporary) / reference.file
            _ = source.write_bytes(image)
            _ = image_store.register_file(source, images, owner=owner, subject="Review request " + details.request_id,
                                          identity=reference.id, private=True)
            atomic_file.sync_folder(images)
            atomic_file.sync_folder(images.parent)
    return replace(details, evidence=evidence, images=(*details.images, reference), page_state=state,
                   image_digests=(*details.image_digests, (reference.id, hashlib.sha256(path.read_bytes()).hexdigest())))


def _write_investigation_submission(located: LocatedSubmission, details: ReviewSubmission) -> None:
    record = located.record
    assert isinstance(record, investigation.Investigation)
    investigation.write_review_submission(located.destination.path, record, details)


class ScreenshotAttachment(Enum):
    ATTACHED = "screenshot attached"
    ALREADY_ATTACHED = "screenshot already attached"
    UNAVAILABLE = "screenshot cannot be attached"


def attach_page_screenshot(key: str, image: bytes) -> bool:
    return attach_submission_screenshot(read_submission_key(key), image) is ScreenshotAttachment.ATTACHED


def stored_investigation(record: NativeSubmittedRecord) -> bool:
    return (isinstance(record, investigation.Investigation) and record.id.startswith("I")
            and list_settings.is_moved(list_settings.Family.INVESTIGATIONS))


def _stored_key(record: NativeSubmittedRecord) -> str:
    if isinstance(record, investigation.Investigation) and stored_investigation(record):
        return investigation.investigation_record_key(record)
    if isinstance(record, update_registration.QuestionRecord) and stored_question(record):
        return update_registration.staff_question_source_key(record)
    return ""


def stored_question(record: NativeSubmittedRecord) -> bool:
    return (isinstance(record, update_registration.QuestionRecord)
            and not update_registration.list_question_path(record.path)
            and list_settings.is_moved(list_settings.Family.QUESTIONS))


def _save_stored_message(root: Path, key: str, request: str, button: str, words: str) -> None:
    save = cast(Callable[[Path, str, str, str, str], str],
                import_module("scripts.review_links.moved_saves").save_stored_message)
    _ = save(root, key, request, button, words)


def first_message_pending(saved: SavedSubmission) -> bool:
    return (_request_folder(saved.request_id) / "first-message.json").is_file()


def send_moved_notice(root: Path, key: str, saved: SavedSubmission) -> bool:
    """Check the item after the send. A saved notice can still need delivery."""
    _save_stored_message(root, key, saved.request_id, "New item", saved.words)
    sent = cast(Callable[[Path, str, str], bool],
                import_module("scripts.review_links.save_receipts").moved_message_sent)
    return sent(root, key, saved.request_id)


def recover_stored_question_messages(root: Path, *, stopping: Callable[[], bool]) -> None:
    """Keep an unclaimed first message after the family moves."""
    from scripts.production import change_routing

    questions = list_settings.is_moved(list_settings.Family.QUESTIONS)
    investigations = list_settings.is_moved(list_settings.Family.INVESTIGATIONS)
    if not questions and not investigations:
        return
    for pending in pending_initial_deliveries(root, stopping=stopping):
        address = pending.address
        if not (questions and address.kind == SubmissionKind.QUESTION or investigations and _is_investigation(address)):
            continue
        try:
            with submission_for_delivery(address) as located:
                if not isinstance(located, LocatedSubmission) or not (key := _stored_key(located.record)):
                    continue
                saved = located.saved()
            if change_routing.delivery_path(root, saved.original_path, saved.request_id).is_file():
                continue
            if stored_investigation(saved.record):
                recover = cast(Callable[[Path, SavedSubmission], None],
                               import_module("scripts.review_links.review_actions").recover_moved_submission)
                recover(root, saved)
            elif send_moved_notice(root, key, saved):
                clear_initial_delivery(address)
        except Exception as error:
            print(f"Review stored message {address.request_id}: {error}", file=sys.stderr)


def attach_submission_screenshot(scoped: ScopedSubmissionKey, image: bytes | new_item_dialog.PageScreenshot
                                 ) -> ScreenshotAttachment:
    """Update the current native record under its existing write locks."""
    if (scoped.kind == SubmissionKind.QUESTION and list_settings.is_moved(list_settings.Family.QUESTIONS)
            or scoped.kind in (SubmissionKind.BUG, SubmissionKind.INVESTIGATION) and scoped.item_id.startswith("I")
            and list_settings.is_moved(list_settings.Family.INVESTIGATIONS)):
        with scoped_submission(scoped) as located:
            source = located.record
            attached = PAGE_SCREENSHOT in located.details.images
        if key := _stored_key(source):
            if attached:
                return ScreenshotAttachment.ALREADY_ATTACHED
            # Release the submission locks before New item takes its own locks.
            request = "screenshot/" + scoped.request_id
            root = review_link.review_root()
            sent = cast(Callable[[Path, str, str], bool],
                        import_module("scripts.review_links.save_receipts").moved_message_sent)
            if sent(root, key, request):
                return ScreenshotAttachment.ALREADY_ATTACHED
            png = image.png if isinstance(image, new_item_dialog.PageScreenshot) else image
            path = _store_pasted_image(png, "png")
            _save_stored_message(root, key, request, "Screenshot", str(path))
            return ScreenshotAttachment.ATTACHED
    with scoped_submission(scoped) as located:
        identity, path, owner = scoped.item_id, located.destination.path, located.destination.owner
        match located.record:
            case update_registration.QuestionRecord():
                with update_registration.wrap_question_locks(owner):
                    # TEMPORARY: removed in List 2973 phase 4
                    question = update_registration.read_review_question(path, owner)
                    origin = native_origin(question)
                    if (question.owner != owner or question.item.get("review_id") != identity
                            or not isinstance(origin, ReviewSubmission) or origin.request_id != scoped.request_id):
                        raise SubmissionError("The selected Question changed.")
                    details = _with_screenshot(origin, owner, image)
                    if details == origin:
                        return (ScreenshotAttachment.ALREADY_ATTACHED if PAGE_SCREENSHOT in origin.images
                                else ScreenshotAttachment.UNAVAILABLE)
                    question.item["review_submission"] = new_item_dialog.stored_submission(details)
                    # TEMPORARY: removed in List 2973 phase 2
                    update_registration.write_question_record(question)
            case Issue() if proposal_issue.moved() and identity.startswith("P"):
                with proposal_issue.issue_lock(path):
                    current = _read_native_submission(located.destination.address, path, owner)
                    if not isinstance(current, LocatedSubmission) or current.destination.id != identity:
                        raise SubmissionError("The selected Proposal changed.")
                    origin = current.details
                    details = _with_screenshot(origin, owner, image)
                    if details == origin:
                        return (ScreenshotAttachment.ALREADY_ATTACHED if PAGE_SCREENSHOT in origin.images
                                else ScreenshotAttachment.UNAVAILABLE)
                    assert isinstance(current.record, Issue)
                    fields = cast(dict[str, object], json.loads(current.record.value("review_submission")))
                    fields.update(new_item_dialog.stored_submission(details))
                    text, _ = proposal_issue.set_fields(proposal_issue.read_issue(path),
                                                        {"review_submission": json.dumps(fields)}, path)
                    proposal_issue.write_issue(path, text)
            case investigation.Investigation(submission=origin) if isinstance(origin, ReviewSubmission):
                details = _with_screenshot(origin, owner, image)
                if details == origin:
                    return (ScreenshotAttachment.ALREADY_ATTACHED if PAGE_SCREENSHOT in origin.images
                            else ScreenshotAttachment.UNAVAILABLE)
                _write_investigation_submission(located, details)
            case _:
                return ScreenshotAttachment.UNAVAILABLE
    return ScreenshotAttachment.ATTACHED


def save_bug_page_state(saved: NativeSubmissionDestination, item_key: str, request: NewItemRequest | None,
                        screenshot: Callable[[], bool]) -> bool:
    """Create one case record and report whether a replay adds state to the Bug."""
    folder = review_link.review_root() / "page-states"
    path = folder / (saved.request_id + ".json")
    if path.is_file():
        return False
    with exclusive(_request_folder(saved.request_id) / ".page-state.lock"):
        if path.is_file():
            return False
        key = ScopedSubmissionKey(saved.kind, saved.recipient_id, saved.id, saved.request_id)
        with scoped_submission(key) as located:
            report = located.record
            assert isinstance(report, investigation.Investigation)
            details = report.submission
            assert isinstance(details, ReviewSubmission)
            added = isinstance(details.page_state, NoBugPageState)
            if added:
                if request is None or request.page_state is None:
                    return False
                page_data = request.evidence
                if not isinstance(page_data, new_item_dialog.PageDataEvidence):
                    if not request.page_state.title:
                        return False
                    page_data = new_item_dialog.PageDataEvidence(request.page_state.title, ())
                details = replace(details, page_state=request.page_state, page_state_data=page_data)
                _write_investigation_submission(located, details)
        state, data = details.page_state, details.bug_page_data
        assert isinstance(state, new_item_dialog.BugPageState)
        captured = PAGE_SCREENSHOT in details.images
        attached = False
        capture_error: OSError | ValueError | RuntimeError | None = None
        if (state.include_screenshot and not captured
                and len(details.images) < conf.read("review_links").whole_upper_bound("new_item.max_images")):
            try:
                attached = screenshot()
            except (OSError, ValueError, RuntimeError) as error:
                capture_error = error
        record = {
            "request_id": saved.request_id, "item_key": item_key,
            "filed_at": datetime.fromisoformat(report.filed).astimezone(user_zone()).isoformat(timespec="seconds"),
            "machine": this_machine(), "url": state.url,
            **({"viewport": asdict(state.viewport)} if state.viewport is not None else {}),
            "render_seconds": state.render_seconds, "notices": state.notices,
            "script_errors": [asdict(error) for error in state.script_errors],
            "page_data": {**(data.page_data() if data else {"rows": ()}),
                          "title": state.title or (data.title if data else state.url or "Page state")},
            "screenshot": PAGE_SCREENSHOT.id if captured or attached else None, "words": report.question,
        }
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        _ = atomic_file.create_text_atomic(path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
        if capture_error is not None:
            raise capture_error
        return added and not attached


def record_deferred_bug_screenshot(target: new_item_dialog.ScopedSubmissionKey,
                                   viewport: new_item_dialog.PageViewport) -> None:
    """Reconcile the Bug case with the screenshot on the native record."""
    if target.kind != SubmissionKind.BUG:
        return
    with scoped_submission(target) as located:
        if isinstance(located.details.page_state, NoBugPageState):
            return
        saved = located.destination
    item_key = f"investigation/{saved.owner}/{saved.id}"
    _ = save_bug_page_state(saved, item_key, None, lambda: False)
    path = review_link.review_root() / "page-states" / (target.request_id + ".json")
    with exclusive(_request_folder(target.request_id) / ".page-state.lock"):
        record = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        _ = record.pop("page", None)
        record.update(screenshot=PAGE_SCREENSHOT.id, viewport=asdict(viewport))
        atomic_file.write_text_atomic(path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")


@contextmanager
def sent_question_path(scoped: ScopedSubmissionKey, members: staff.StaffSnapshot) -> Generator[Path]:
    """Give the Question command its native path while holding the recipient lock."""
    with scoped_submission(scoped, members=members) as located:
        yield located.destination.path


def answer(key: str, words: str, answerer: staff.StaffId, *, members: staff.StaffSnapshot | None = None,
           wait: int | None = None) -> bool:
    """Save the answer in the native record with its real author. the_list checks that this agent can answer.

    With a wait number, a follow-up that opens a new wait before the save refuses the answer.
    """
    scoped = read_submission_key(key)
    words = read_words(words.strip(), "Answer")
    try:
        with scoped_submission(scoped, members=members) as located:
            path = located.destination.path
            owner = located.destination.owner
        match scoped.kind:
            case SubmissionKind.QUESTION:
                save = update_registration.prepare_submission_reply(path, scoped, words, answerer, owner=owner)
            case SubmissionKind.PROPOSAL:
                save = proposal_issue.prepare_submission_reply(path, scoped, words, answerer, owner=owner)
            case SubmissionKind.BUG | SubmissionKind.INVESTIGATION:
                save = investigation.prepare_submission_reply(path, scoped, words, answerer, owner=owner)
        # The save refuses a record that changed after its preparation, so this read covers the time before it.
        if wait is not None and sent_item(key).wait != wait:
            raise SubmissionError("The selected item changed.")
        with exclusive(question_record.lock_path(path, scoped.request_id)), scoped_submission(scoped, members=members) as current:
            if (current.destination.path, current.destination.owner) != (path, owner):
                raise SubmissionError("The selected item changed.")
            changed = save()
    except (list_destination.InvestigationError, proposal_issue.Refusal, update_registration.RegistrationFailure) as error:
        raise SubmissionError(str(error)) from error
    record = members if members is not None else staff.snapshot()
    file_exchange = cast(Callable[[ScopedSubmissionKey, staff.StaffSnapshot], None],
                         import_module("scripts.review_links.answer_sources").file_saved_submission)
    file_exchange(scoped, record)
    return changed


@dataclass(frozen=True)
class LocalProofMove:
    """Use local stores and resolve legacy owners as needed."""

    review_root: Path
    extra_roots: tuple[Path, ...] = ()


class ProofMoveNoteFailure(OSError):
    """A refused note path and a message without field values."""

    def __init__(self, path: Path, error: Exception) -> None:
        reason = str(error) if isinstance(error, reply_proofs.ProofMoveRefusal) else "Cannot move the Review proof."
        super().__init__(f"{str(path)!r}: {reason}")


@dataclass(frozen=True)
class ProofMoveReport:
    summary: reply_proofs.ProofMoveSummary
    refusals: tuple[ProofMoveNoteFailure, ...]
    skipped_backups: tuple[Path, ...]


def _is_proposal_header(issue: Issue) -> bool:
    return issue.value("record_type") == "proposal" or "proposal" in issue.fields.get("tags", [])


def _numbered_header_has_legacy_proof(header: issues.IssueHeaderSource, issue: Issue) -> bool:
    fields = issues.encoded_numbered_header_values(header, frozenset(("id", "kind", "review_submission")))
    explicit_kind = "kind" in fields
    for encoded in fields.get("kind" if explicit_kind else "id", []):
        try:
            value = issues.decode_numbered_field(encoded)
        except ValueError:
            value = issues.plain(encoded)
        if explicit_kind:
            supported = value in (investigation.InvestigationKind.INVESTIGATION, investigation.InvestigationKind.BUG)
        else:
            supported = bool(re.fullmatch(r"I[1-9][0-9]*", value))
        if supported:
            return reply_proofs.numbered_header_has_legacy_proof(
                header, fields.get("review_submission", []), issue.value("review_submission"))
    return False


def _proof_move_header(path: Path) -> Issue:
    with path.open(encoding="utf-8", errors="surrogateescape", newline="") as stream:
        header = issues.read_issue_header(stream)
    keys = frozenset(("record_type", "registration", "review_submission", "id", "production_id", "tags"))
    fields = header.located_fields(keys)
    issue = Issue(path, issues.decoded_header_fields(fields))
    layout = reply_proofs.ProofNoteLayout
    if issue.value("record_type") == "question":
        legacy = reply_proofs.issue_header_has_legacy_proof(fields, layout.QUESTION)
    elif _is_proposal_header(issue):
        legacy = reply_proofs.issue_header_has_legacy_proof(fields, layout.PROPOSAL)
    elif "id" in fields and "review_submission" in fields:
        with path.open(encoding="utf-8", errors="surrogateescape", newline="\n") as stream:
            header = issues.read_numbered_header(stream)
        legacy = _numbered_header_has_legacy_proof(header, issue)
    else:
        legacy = False
    if legacy and not header.closing:
        raise reply_proofs.ProofMoveRefusal("The Review note has no closing header fence.")
    return issue if legacy else Issue(path, {})


def _require_legacy_transfers_finished(root: Path) -> None:
    with record_store.review_scan_input(conf.path("review_links")):
        attachments = _attachment_root(root)
    for journal in record_store.owner_state_paths(attachments, "move.json", review_scan=True):
        with record_store.review_scan_input(journal):
            move = _read_request_file(journal, journal.parent.name)
        if isinstance(move, SubmissionMove):
            for path in (move.source, move.path):
                try:
                    issue = _proof_move_header(path)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as error:
                    raise ProofMoveNoteFailure(path, error) from None
                if issue.fields:
                    raise ProofMoveNoteFailure(path, reply_proofs.ProofMoveRefusal(
                        "The Review transfer must finish before its reply proof can move."))


def _question_proof_roots(members: staff.StaffSnapshot) -> dict[staff.StaffId, tuple[Path, ...]]:
    question = record_store.RecordKind.QUESTION
    return {
        owner: record_store.known_folders(question, owner, document=record_store.local_document(row), review_scan=True)
        for owner, row in record_store.store_owners(question, members, review_scan=True).items()
        if owner
    }


def _question_proof_owners(path: Path, roots: Mapping[staff.StaffId, tuple[Path, ...]]) -> tuple[staff.StaffId, ...]:
    return tuple(owner for owner, folders in roots.items() if path.parent in folders or
                 any(path.is_relative_to(archive) for archive in record_store.archive_folders(folders)))


# Increase this number when the move can find a proof that the version before it left in a note.
_PROOF_MOVE_VERSION = 1
# The kernel sets the change time of a file from a clock that advances only at each tick, at most 10 ms late.
# One second is above that, and it adds only the notes of one second.
_CHANGE_TIME_MARGIN_NS = 1_000_000_000


def _clock_ns() -> int:
    return time.time_ns()


def proof_move_fact_path() -> Path:
    """This file says that a complete move or check left no legacy proof to move in the stores of this state folder."""
    return record_store.state_root() / "review-reply-proofs-moved.json"


def _proof_move_coverage() -> dict[str, object]:
    """Name what a complete move covers. The state folder needs no name, because it holds the file."""
    return {"version": _PROOF_MOVE_VERSION, "vaults": [str(vault) for vault in record_store.configured_review_vaults()]}


def _new_proof_move_fact() -> dict[str, object]:
    """Make the fact before the scan. A note or a vault that changes during the scan is then newer than the fact."""
    return {**_proof_move_coverage(), "checked_ns": _clock_ns() - _CHANGE_TIME_MARGIN_NS}


def _save_proof_move_fact(fact: dict[str, object]) -> None:
    try:
        atomic_file.write_text_atomic(proof_move_fact_path(), json.dumps(fact) + "\n")
    except OSError as error:
        # The scan is complete. Without this fact, the next start does the move again or reads more notes.
        print(f"review-links reply proof fact: {error}", file=sys.stderr)


def _proofs_moved_before() -> int | None:
    """Return the start time of the last complete move or check of these vaults, or None without a usable fact."""
    try:
        saved = cast(object, json.loads(proof_move_fact_path().read_bytes()))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(saved, dict):
        return None
    coverage = cast(dict[str, object], saved)
    checked = coverage.pop("checked_ns", None)
    # A time in the future shows that the clock went back, so it cannot tell which notes are newer.
    if not isinstance(checked, int) or isinstance(checked, bool) or checked > _clock_ns():
        return None
    return checked if coverage == _proof_move_coverage() else None


def reply_proofs_moved() -> bool:
    """Tell if a complete move or check covered these vaults."""
    return _proofs_moved_before() is not None


def _has_legacy_reply_proof(since: int, stopping: Callable[[], bool]) -> bool:
    """Open only the notes that changed at this time or later. A restored note gets a new change time."""
    with record_store.collect_skipped_production_backups() as skipped:
        for path in record_store.local_review_paths():
            if stopping():
                return False
            with record_store.review_scan_input(path):
                try:
                    if path.stat().st_ctime_ns >= since and _proof_move_header(path).fields:
                        return True
                except FileNotFoundError:
                    # A note that a writer removes now and makes again is newer than the time of this look.
                    continue
    if skipped:
        # A skipped backup can hide a note, so the look is not complete.
        raise record_store.ReviewScanRefusal(min(skipped))
    return False


def legacy_reply_proof_returned(*, stopping: Callable[[], bool]) -> bool:
    """Look at the changed notes without the transfer lock. A legacy proof or a failure removes the saved fact."""
    try:
        fact = _new_proof_move_fact()
        returned = _has_legacy_reply_proof(_proofs_moved_before() or 0, stopping)
    except Exception:
        proof_move_fact_path().unlink(missing_ok=True)
        raise
    if returned:
        proof_move_fact_path().unlink(missing_ok=True)
    elif not stopping():
        # A stopped look is not complete, so it keeps the earlier time.
        _save_proof_move_fact(fact)
    return returned


def proof_failure_detail(error: Exception) -> str:
    """Name the failed path. Another error can contain field values, so it gives no detail."""
    return f" {error}" if isinstance(error, (ProofMoveNoteFailure, record_store.ReviewScanRefusal)) else ""


def move_reply_proofs(discovery: staff.StaffSnapshot | LocalProofMove, *, dry_run: bool) -> tuple[int, int]:
    """Move the proofs. A complete move of the local stores saves the fact that no legacy proof is left to move."""
    fact = _new_proof_move_fact()
    report = _run_reply_proof_move(discovery, dry_run=dry_run)
    if report.refusals:
        raise OSError("\n".join(map(str, report.refusals)))
    if isinstance(discovery, LocalProofMove) and not dry_run and not report.skipped_backups:
        _save_proof_move_fact(fact)
    return report.summary.notes, report.summary.fields


def _run_reply_proof_move(discovery: staff.StaffSnapshot | LocalProofMove, *, dry_run: bool) -> ProofMoveReport:
    """Hold the same transfer lock as wrap through the complete move."""
    run = reply_proofs.ProofMoveRun(dry_run, record_store.configured_review_vaults)
    run.check_backup_location()
    lock = atomic_file.existing_writer_lock(review_later.path().with_suffix(".lock")) if run.dry_run else review_later.locked()
    with lock, record_store.collect_skipped_production_backups() as skipped:
        run.check_journal()
        refusals = _move_reply_proofs(discovery, run)
        skipped_backups = tuple(sorted(skipped))
        run.record_skipped_backups(skipped_backups)
        return ProofMoveReport(run.summary(), refusals, skipped_backups)


def _move_reply_proofs(discovery: staff.StaffSnapshot | LocalProofMove,
                       run: reply_proofs.ProofMoveRun) -> tuple[ProofMoveNoteFailure, ...]:
    if isinstance(discovery, LocalProofMove):
        _require_legacy_transfers_finished(discovery.review_root)

    @cache
    def authority_roots() -> dict[staff.StaffId, tuple[Path, ...]]:
        return _question_proof_roots(staff.initial_snapshot())

    @cache
    def local_owner_roots() -> dict[staff.StaffId, tuple[Path, ...]]:
        if isinstance(discovery, staff.StaffSnapshot):
            return _question_proof_roots(discovery)
        if staff.is_owner():
            return authority_roots()
        return _question_proof_roots(record_store.local_review_staff())

    extra_roots = discovery.extra_roots if isinstance(discovery, LocalProofMove) else ()
    refusals: list[ProofMoveNoteFailure] = []
    for path in record_store.local_review_paths(extra_roots):
        try:
            try:
                issue = _proof_move_header(path)
            except FileNotFoundError:
                continue
            if not issue.fields:
                continue
            if issue.value("record_type") == "question":
                owner = staff.StaffId(issue.value("production_id"))
                if not owner:
                    candidates = _question_proof_owners(path, local_owner_roots())
                    if len(candidates) != 1 and isinstance(discovery, LocalProofMove):
                        candidates = _question_proof_owners(path, authority_roots())
                    if len(candidates) != 1:
                        raise reply_proofs.ProofMoveRefusal("Cannot resolve the owner of a legacy Question.")
                    owner, = candidates
                _ = update_registration.move_reply_proof(path, run=run, legacy_owner=owner)
            elif _is_proposal_header(issue):
                _ = proposal_issue.move_reply_proof(path, run=run)
            elif "id" in issue.fields:
                _ = investigation.move_reply_proof(path, run=run)
            else:
                raise reply_proofs.ProofMoveRefusal("Cannot identify the kind of note.")
        except record_store.ReviewScanRefusal:
            raise
        except (OSError, ValueError, KeyError, RecursionError, Refusal,
                update_registration.RegistrationFailure, update_registration.InputError) as error:
            failure = ProofMoveNoteFailure(path, error)
            if not run.dry_run:
                raise failure from None
            refusals.append(failure)
    return tuple(refusals)


@admitted
def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.review_links.review_submissions")
    commands = parser.add_subparsers(required=True)
    move = commands.add_parser("move-reply-proofs")
    _ = move.add_argument("--dry-run", action="store_true")
    _ = move.add_argument("--root", action="append", type=Path, default=[], metavar="FOLDER")
    options = parser.parse_args(argv)
    discovery = LocalProofMove(review_link.review_root(), tuple(cast(list[Path], options.root)))
    dry_run = cast(bool, options.dry_run)
    try:
        report = _run_reply_proof_move(discovery, dry_run=dry_run)
    except (ProofMoveNoteFailure, reply_proofs.ProofMoveRefusal, record_store.ReviewScanRefusal) as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError, update_registration.RegistrationFailure):
        print("Could not process the legacy Review reply proof fields.", file=sys.stderr)
        return 1
    result = report.summary
    print(f"{result.notes} notes, {result.fields} fields")
    if dry_run:
        print(f"{result.outside_git} notes not in git")
        print(f"{result.open_items} open items")
        for path in report.skipped_backups:
            print(path)
    for refusal in report.refusals:
        print(refusal, file=sys.stderr)
    return int(bool(report.refusals))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
