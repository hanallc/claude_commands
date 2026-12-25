#!/usr/bin/env python3
"""Delete state for wrapped productions without active timers.

Closed questions remain in their question folders.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import re
import shutil
import stat
import sys
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from scripts.list_stop.admission import admitted
from scripts.production import list_destination, list_records
from scripts.lib import atomic_file  # noqa: E402
from scripts.production import investigation, log_backup, record_store, showrunners, staff, unit_lookup  # noqa: E402
from scripts.build_queue import admission_records  # noqa: E402
from scripts.copies import copies  # noqa: E402
from scripts.production.production_doc import WRAPPED  # noqa: E402
from scripts.production.proposals_folder import issues_folder  # noqa: E402
from scripts.review_links import new_item_dialog, reply_proofs, reply_tokens, review_later  # noqa: E402

if TYPE_CHECKING:
    from scripts.production.update_registration import QuestionStaff
    from scripts.review_links.review_submissions import SubmissionMove

STATE_DIR = Path(os.environ.get("SHOWRUNNER_STATE_DIR") or Path.home() / ".local/state/showrunner")
NOTIFIER_STATE_DIR = Path(os.environ.get("NOTIFIER_STATE_DIR") or Path.home() / ".local/state/notifier")


_OWNER = "--owner"


class TidyRefused(Exception):
    pass


def owned_paths(owner: staff.StaffRow) -> tuple[Path, ...]:
    identity = owner.id
    return (STATE_DIR / "footers-off" / identity,
            STATE_DIR / "outstanding" / f"{identity}.answered.jsonl",
            STATE_DIR / "outstanding" / f"{identity}.history.jsonl",
            STATE_DIR / "outstanding" / f"{identity}.lock",
            STATE_DIR / "outstanding" / f"{identity}.json", STATE_DIR / "counts" / identity,
            STATE_DIR / "reports" / f"{identity}.json", STATE_DIR / identity)


def wrap_unit_records(owner: staff.StaffId) -> Path:
    return showrunners.SHOWRUNNER_STATE_DIR / owner / "wrap_units"


def can_hold_questions(document: Path) -> bool:
    """Check for question storage before reading the staff record."""
    folder = issues_folder(document)
    return folder is not None or any(
        path.is_dir() for path in STATE_DIR.glob("*/questions")
    )


@dataclass(frozen=True)
class PreparedReviewNote:
    """The destination note and any proof to save before publication."""

    content: bytes = field(repr=False)
    proof: reply_proofs.NoteProof = field(default_factory=reply_proofs.NoteProof, repr=False)
    fields: tuple[str, ...] = ()


def _prepare_review_note(content: bytes, kind: new_item_dialog.SubmissionKind) -> PreparedReviewNote:
    layout = (reply_proofs.ProofNoteLayout.QUESTION if kind == new_item_dialog.SubmissionKind.QUESTION
              else reply_proofs.ProofNoteLayout.SUBMISSION)
    removal = reply_proofs.prepare_note_removal(content.decode(), layout)
    return PreparedReviewNote(removal.content.encode(), removal.proof, removal.fields)


@dataclass(frozen=True)
class ReviewRecordMove:
    """One user filing and its destination under the parent showrunner."""

    source: Path
    target: Path
    source_owner: staff.StaffId
    owner: staff.StaffId
    identity: str
    kind: new_item_dialog.SubmissionKind
    submission: new_item_dialog.ReviewSubmission
    source_digest: str
    note: PreparedReviewNote
    accepted_target: bytes = field(repr=False)
    source_content: bytes = field(repr=False)
    source_fields: tuple[str, ...]

    @classmethod
    def plan(cls, source: Path, target: Path, source_owner: staff.StaffId, owner: staff.StaffId, identity: str,
             kind: new_item_dialog.SubmissionKind, submission: new_item_dialog.ReviewSubmission) -> ReviewRecordMove:
        field = "production_id" if kind == new_item_dialog.SubmissionKind.QUESTION else "owner"
        value = owner if field == "production_id" else f'"{owner}"'
        content = source.read_bytes()
        text = content.decode()
        _, end = reply_proofs.note_header_bounds(text)
        header, count = re.subn(rf"(?m)^{field}: [^\r\n]*", f"{field}: {value}", text[:end])
        if count != 1:
            raise TidyRefused(f"{source}: the record has no unique owner field")
        accepted_target = (header + text[end:]).encode()
        note = _prepare_review_note(accepted_target, kind)
        return cls(source.resolve(), target.parent.resolve() / target.name, source_owner, owner, identity, kind,
                   submission, sha256(content).hexdigest(), note, accepted_target, content, note.fields)

    def keep_target(self, content: bytes, submission: new_item_dialog.ReviewSubmission) -> ReviewRecordMove:
        """Keep changes to the destination and carry over proof for the same wait."""
        note = _prepare_review_note(content, self.kind)
        proof = note.proof
        if (isinstance(proof.reply, reply_tokens.MissingReplyProof)
                and submission.reply_wait_revision == self.submission.reply_wait_revision):
            proof = replace(proof, reply=self.note.proof.reply)
        if isinstance(proof.request, reply_proofs.NoStaffQuestionRequest):
            proof = replace(proof, request=self.note.proof.request)
        return replace(self, submission=submission, note=replace(note, proof=proof), accepted_target=content)

    def _matches_target(self, content: bytes) -> bool:
        if content in (self.note.content, self.accepted_target):
            return True
        if self.note.proof == reply_proofs.NoteProof():
            return False
        try:
            candidate = _prepare_review_note(content, self.kind)
            return (candidate.content, candidate.proof) == (self.note.content, self.note.proof)
        except (TidyRefused, ValueError):
            return False

    def check_collision(self, occupied: set[Path]) -> None:
        if self.source == self.target or occupied - {self.target} or (os.path.lexists(self.target) and not (
                self.target.is_file() and not self.target.is_symlink()
                and self._matches_target(self.target.read_bytes()))):
            raise TidyRefused(f"{self.identity}: ID collision in {self.owner}'s store; kept {self.source}")

    @contextmanager
    def publish_proofs(self) -> Generator[None]:
        proof = self.note.proof
        with ExitStack() as publications:
            if not isinstance(proof.reply, reply_tokens.MissingReplyProof):
                identity = self.submission.proof_identity(self.identity)
                _ = publications.enter_context(
                    reply_proofs.publishing(identity, reply_proofs.NoteProof(reply=proof.reply), moving=True))
            if not isinstance(proof.request, reply_proofs.NoStaffQuestionRequest):
                staff_question = reply_proofs.StaffQuestionIdentity(self.owner, self.identity)
                _ = publications.enter_context(
                    reply_proofs.publishing(staff_question, reply_proofs.NoteProof(request=proof.request), moving=True))
            yield

    @contextmanager
    def publish_record(self, numbers: record_store.LockedRecordNumbers) -> Generator[None]:
        exists = os.path.lexists(self.target)
        with numbers.write(self.target, self.identity, self.owner, new_record=not exists):
            if exists:
                self.check_collision(set())
                if self.target.read_bytes() != self.note.content:
                    mode = stat.S_IMODE(self.target.stat().st_mode)
                    atomic_file.write_bytes_atomic(self.target, self.note.content, mode=mode)
                atomic_file.sync_folder(self.target.parent)
                atomic_file.sync_folder(self.target.parent.parent)
                yield
                return
            mode = stat.S_IMODE(self.source.stat().st_mode)
            with atomic_file.prepared_replacement(self.target, self.note.content, mode=mode) as temporary:
                try:
                    os.link(temporary, self.target)
                except FileExistsError as error:
                    raise TidyRefused(f"{self.identity}: ID collision at {self.target}; kept {self.source}") from error
                try:
                    atomic_file.sync_folder(self.target.parent)
                    atomic_file.sync_folder(self.target.parent.parent)
                    yield
                except Exception:
                    if self.target.exists() and self.target.samefile(temporary):
                        self.target.unlink()
                        atomic_file.sync_folder(self.target.parent)
                    raise

    def location(self) -> SubmissionMove:
        """Keep the first native path with the current destination."""
        from scripts.review_links import review_submissions

        request_id = self.submission.request_id
        recipient = new_item_dialog.request_recipient(self.kind, request_id)
        address = review_submissions.SubmissionAddress(self.kind, recipient, request_id)
        hint = review_submissions._request_hint(address)  # pyright: ignore[reportPrivateUsage]
        if isinstance(hint, review_submissions.UnreadableRequestFile):
            raise hint.error
        original = self.source
        browser_token_digest = ""
        draft_delivery_replay = review_submissions.DraftDeliveryReplay.LEGACY_RECEIPT
        if isinstance(hint, review_submissions.NativeSubmissionDestination):
            if (hint.address != address or hint.id != self.identity
                    or hint.payload_hash != self.submission.request_digest):
                raise TidyRefused(f"{self.identity}: the Review receipt disagrees with {self.source}")
            original = hint.original_path
            browser_token_digest = hint.browser_token_digest
            draft_delivery_replay = hint.draft_delivery_replay
        elif (isinstance(hint, review_submissions.PendingFiling)
              and hint.payload_hash != self.submission.request_digest):
            raise TidyRefused(f"{self.identity}: the pending Review request disagrees with {self.source}")
        return review_submissions.SubmissionMove(
            self.identity, self.kind, recipient, request_id, self.submission.request_digest,
            self.target, original, self.owner, self.source, self.source_owner,
            review_submissions.MoveContentDigests(self.source_digest, sha256(self.note.content).hexdigest()),
            browser_token_digest=browser_token_digest, draft_delivery_replay=draft_delivery_replay,
            has_capture_intent=isinstance(self.submission.capture_intent, new_item_dialog.DeferredCaptureIntent))

    def apply(self, numbers: record_store.LockedRecordNumbers, later: Path, journal: Path,
              destination: SubmissionMove, run: reply_proofs.ProofMoveRun) -> None:
        from scripts.review_links import review_submissions

        folder = journal.parent
        receipt, pending = folder / "receipt.json", folder / "pending.json"
        moves_later = self.kind != new_item_dialog.SubmissionKind.QUESTION
        run.backup(self.source, self.source_content, self.source_fields)
        target_fields: tuple[str, ...] = ()
        if self.target.is_file():
            original_target = self.target.read_bytes()
            target_fields = _prepare_review_note(original_target, self.kind).fields
            run.backup(self.target, original_target, target_fields)
        with self.publish_proofs():
            run.record_rewrite((self.source, self.source_fields), (self.target, target_fields))
            with (self.publish_record(numbers),
                  record_store.keep_file_on_error(receipt),
                  record_store.keep_file_on_error(pending),
                  record_store.keep_file_on_error(self.source),
                  record_store.keep_file_on_error(later) if moves_later else nullcontext()):
                if self.target.read_bytes() != self.note.content:
                    raise OSError("Cannot verify the transferred Review note.")
                review_submissions._write_location(receipt, destination)  # pyright: ignore[reportPrivateUsage]
                pending.unlink(missing_ok=True)
                atomic_file.sync_folder(folder)
                if moves_later:
                    review_later.move_locked(later, f"investigation/{self.source_owner}/{self.identity}",
                                            f"investigation/{self.owner}/{self.identity}")
                self.source.unlink()
                atomic_file.sync_folder(self.source.parent)
        _finish_move(journal)


def _finish_move(journal: Path) -> None:
    """Keep the original delivery path after the native transfer completes."""
    os.replace(journal, journal.with_name("moved.json"))
    atomic_file.sync_folder(journal.parent)


def recover_review_moves(root: Path) -> None:
    """Resume native transfers interrupted before the old copy was removed."""
    from scripts.production import update_registration as questions
    from scripts.review_links import review_submissions as submissions

    run = reply_proofs.ProofMoveRun(False, record_store.configured_review_vaults)
    for journal in submissions.pending_submission_moves(root):
        try:
            move = submissions._read_request_file(journal, journal.parent.name)  # pyright: ignore[reportPrivateUsage]
            if isinstance(move, submissions.NoRequestFile):
                continue
            if not isinstance(move, submissions.SubmissionMove):
                raise TidyRefused("The Review move is invalid.")
            owners = (move.source_owner, move.owner)
            with (review_later.locked() as later, investigation.recipient_locks(*owners),
                  questions.wrap_question_locks(*owners)):
                if submissions._read_request_file(journal, journal.parent.name) != move:  # pyright: ignore[reportPrivateUsage]
                    continue
                target = submissions._read_native_submission(move.address, move.path, move.owner)  # pyright: ignore[reportPrivateUsage]
                source = submissions._read_native_submission(move.address, move.source, move.source_owner)  # pyright: ignore[reportPrivateUsage]
                for found in (source, target):
                    if isinstance(found, submissions.LocatedSubmission) and (
                            found.destination.id, found.destination.payload_hash) != (move.id, move.payload_hash):
                        raise TidyRefused(f"{move.id}: the native record does not match the move")
                if isinstance(source, submissions.NoNativeSubmission):
                    if not isinstance(target, submissions.LocatedSubmission) or os.path.lexists(move.source):
                        raise TidyRefused(f"{move.id}: the move has no verified remaining copy")
                    atomic_file.sync_folder(move.source.parent)
                    _finish_move(journal)
                    continue
                plan = ReviewRecordMove.plan(move.source, move.path, move.source_owner, move.owner,
                                             move.id, move.kind, source.details)
                if isinstance(target, submissions.LocatedSubmission):
                    if move.path.is_symlink():
                        raise TidyRefused(f"{move.id}: the Review move destination is a symbolic link")
                    if isinstance(move.digests, submissions.MissingMoveDigests):
                        raise TidyRefused(f"{move.id}: the move has missing content digests; kept both copies")
                    target_content = move.path.read_bytes()
                    if sha256(target_content).hexdigest() == move.digests.destination:
                        plan = replace(plan, accepted_target=target_content)
                    elif plan.source_digest == move.digests.source:
                        plan = plan.keep_target(target_content, target.details)
                    elif target_content != plan.note.content or plan.note.proof == reply_proofs.NoteProof():
                        raise TidyRefused(f"{move.id}: both copies changed; kept both copies")
                numbers = (questions.question_numbers() if move.kind == new_item_dialog.SubmissionKind.QUESTION
                           else investigation.investigation_numbers())
                with numbers as locked:
                    plan.apply(locked, later, journal, move, run)
        except (TidyRefused, OSError, ValueError, list_destination.InvestigationError, questions.RegistrationFailure) as error:
            print(f"Review move {journal}: {error}", file=sys.stderr)


def transfer_list_questions(source: staff.StaffId, target: staff.StaffId) -> None:
    """Keep the old link until the new owner can find the item after a restart."""
    from scripts.production import the_list, update_registration as questions

    for path in tuple(questions.list_question_paths(source)):
        record = questions.read_question_record(path)
        if record.owner not in (source, target) or "review_submission" not in record.item:
            continue
        old = questions.question_link(replace(record, owner=source))
        new = questions.question_link(replace(record, owner=target))
        staged = new.with_name(".wrap-" + new.name)
        if record.owner == source:
            if not questions.pending_review_reply(record):
                if staged.exists() and staged.read_bytes() == old.read_bytes():
                    staged.unlink()
                    atomic_file.sync_folder(staged.parent)
                continue
            # The reader selects the owner in the item. Stage its path before the owner changes.
            atomic_file.write_text_atomic(staged, old.read_text(), new_file_mode=0o600)
            store = list_records.question_store(path)
            with store.locked():
                # The wrap holds both owner locks. Read the owner again under the List lock.
                identity = "L" + path.stem[1:]
                fields, body = store.read(identity)
                metadata = questions.read_question_metadata(identity, fields["question_registration"])
                if metadata.owner != source:
                    raise list_records.ListError(f"{identity}: the question owner changed.")
                fields["question_registration"] = json.dumps(metadata._replace(owner=target), ensure_ascii=False)
                store.record_list_publication()
                store.write(identity, fields, body)
                the_list.publish_list_replacements((path,))
        if staged.exists():
            _ = staged.replace(new)
            atomic_file.sync_folder(new.parent)
        if new.read_bytes() == old.read_bytes():
            old.unlink()
            atomic_file.sync_folder(old.parent)


def keep_open_review_items(owner: staff.StaffRow, units: tuple[staff.StaffId, ...], document: Path | None,
                           identities: QuestionStaff) -> None:
    """Move the open user filings before closing records or clearing state. A document of the Mac is None on natedev."""
    from scripts.production import update_registration as questions
    from scripts.review_links import review_submissions

    members = identities.record
    parent = next((row for identity in investigation.owner_chain(owner.id, members)[1:]
                   if (row := members.by_id(identity)) is not None and row.kind == "showrunner"
                   and review_submissions.owner_is_active(row)), None)
    if parent is None and not units:
        return
    target = owner if parent is None else parent
    sources = (*(() if parent is None else (owner.id,)), *units)
    assert isinstance(target.doc, (staff.LiveDoc, staff.WrappedDoc))
    with (review_later.locked() as later,
          investigation.recipient_locks(target.id, *sources),
          questions.wrap_question_locks(target.id, *sources)):
        moves: list[ReviewRecordMove] = []
        for source in sources:
            for path, item in investigation.open_review_investigations(source):
                assert isinstance(item.submission, new_item_dialog.ReviewSubmission)
                moves.append(ReviewRecordMove.plan(path, investigation.folder(target.id) / f"{item.id}.md",
                                                   source, target.id, item.id, new_item_dialog.SubmissionKind(item.kind.value),
                                                   item.submission))
            transfer_list_questions(source, target.id)
            records = (questions.question_records_for_document(document, identities, strict=True)
                       if source == owner.id and document is not None else
                       questions.question_records_for_owner(source, statuses=("open",), strict=True))
            for record in records:
                if questions.list_question_path(record.path) or not questions.pending_review_reply(record):
                    continue
                folder = questions.question_folder(target.doc.path, identities)
                if not isinstance(folder, questions.QuestionFolder):
                    raise TidyRefused(f"{target.name}: no Question store")
                details = new_item_dialog.read_submission(record.item.get("review_submission"))
                identity = record.item.get("review_id", "")
                if new_item_dialog.QuestionId.parse(identity) is None:
                    raise TidyRefused(f"{record.path}: the sent Question has no stored ID")
                moves.append(ReviewRecordMove.plan(record.path, questions.review_question_path(folder, details.request_id),
                                                   source, target.id, identity, new_item_dialog.SubmissionKind.QUESTION, details))
        if not moves:
            return
        apply_review_moves(moves, target.doc.path, identities, later)


def apply_review_moves(moves: list[ReviewRecordMove], parent_doc: Path, identities: QuestionStaff, later: Path) -> None:
    """Check all IDs before changing a native record."""
    from scripts.production import update_registration as questions
    from scripts.review_links import review_submissions

    owner = moves[0].owner
    run = reply_proofs.ProofMoveRun(False, record_store.configured_review_vaults)
    with (investigation.investigation_numbers() as investigation_numbers,
          questions.question_numbers() as question_numbers):
        occupied: dict[tuple[record_store.RecordKind, str], set[Path]] = {}
        if any(move.kind == new_item_dialog.SubmissionKind.QUESTION for move in moves):
            for record in questions.question_records_for_document(parent_doc, identities, strict=True):
                _ = occupied.setdefault((record_store.RecordKind.QUESTION, record.item.get("review_id", "")), set()).add(record.path)
        if any(move.kind != new_item_dialog.SubmissionKind.QUESTION for move in moves):
            for path, identity in investigation.review_record_ids(owner, strict=True):
                _ = occupied.setdefault((record_store.RecordKind.INVESTIGATION, identity), set()).add(path)
        for move in moves:
            kind = (record_store.RecordKind.QUESTION if move.kind == new_item_dialog.SubmissionKind.QUESTION
                    else record_store.RecordKind.INVESTIGATION)
            paths = occupied.setdefault((kind, move.identity), set())
            move.check_collision(paths)
            paths.add(move.source)
        for move in moves:
            destination = move.location()
            journal = review_submissions.image_folder(move.submission).parent / "move.json"
            review_submissions._write_location(journal, destination)  # pyright: ignore[reportPrivateUsage]
            atomic_file.sync_folder(journal.parent.parent)
            numbers = question_numbers if move.kind == new_item_dialog.SubmissionKind.QUESTION else investigation_numbers
            move.apply(numbers, later, journal, destination, run)


def tidy(production_name: str, document: Path | None = None, *, identities: QuestionStaff | None = None) -> list[Path]:
    """Close the production's questions and delete its state files."""
    from scripts.production.update_registration import QuestionFolder, QuestionStaff, close_questions, question_folder

    identities = identities if identities is not None else QuestionStaff.read()
    row = identities.owner(document) if document is not None else showrunners.owner_for(production_name, identities.record)
    try:
        log_backup.preserve_legacy_logs(STATE_DIR, row.id)
    except OSError as error:
        raise TidyRefused(f"cannot preserve legacy LOG backups: {error}") from error
    paths = owned_paths(row)
    if document is None:
        return _remove_state(row, set(), paths, identities)
    units = {unit.id for unit in identities.record.find(kind="unit", parent=row.id)}
    # The saved branch records also name units that wrap already removed.
    units.update(identity for path in wrap_unit_records(row.id).glob("*.json")
                 if identities.record.by_id(identity := staff.StaffId(path.stem)) is None)
    if not staff.is_owner():
        # natedev goes first. After a failure the state here still names the units for the next run.
        if staff.record_command(__file__, [_OWNER, row.id, *sorted(units)], main):
            raise TidyRefused(f"{staff.OWNER_MACHINE} did not close the records of this production")
        return _remove_state(row, units, paths, identities)
    _keep_open(row, units, document, identities)
    if can_hold_questions(document):
        try:
            folder = question_folder(document, identities)
            if isinstance(folder, QuestionFolder):
                close_questions(document, identities)
                directory = paths[-1]
                if folder.path.parent == directory and directory.is_dir():
                    paths = (*paths[:-1], *(path for path in directory.iterdir() if path != folder.path))
        except staff.StaffRefused as error:
            raise TidyRefused(str(error)) from error
    return _remove_state(row, units, paths, identities)


def _keep_open(row: staff.StaffRow, units: set[staff.StaffId], document: Path | None, identities: QuestionStaff) -> None:
    from scripts.production.update_registration import RegistrationFailure

    try:
        keep_open_review_items(row, tuple(sorted(units)), document, identities)
    except (list_destination.InvestigationError, RegistrationFailure, record_store.SubmissionError) as error:
        raise TidyRefused(str(error)) from error


def tidy_for_mac(owner: staff.StaffId, units: set[staff.StaffId]) -> list[Path]:
    """Move the open filings and delete the state of a wrapped production whose document is on the Mac."""
    from scripts.production.update_registration import QuestionStaff

    identities = QuestionStaff.read()
    row = identities.record.by_id(owner)
    if row is None or not isinstance(row.doc, staff.WrappedDoc):
        raise TidyRefused(f"{owner}: not wrapped")
    try:
        log_backup.preserve_legacy_logs(STATE_DIR, row.id)
    except OSError as error:
        raise TidyRefused(f"cannot preserve legacy LOG backups: {error}") from error
    _keep_open(row, units, None, identities)
    return _remove_state(row, units, owned_paths(row), identities)


def _remove_state(row: staff.StaffRow, units: set[staff.StaffId], paths: tuple[Path, ...],
                  identities: QuestionStaff) -> list[Path]:
    """Delete the copies and the state files of this machine."""
    owners = {row.id, *units}
    try:
        for owner in sorted(owners):
            copies.remove_trees(owner)
    except admission_records.CopyError as error:
        raise TidyRefused(str(error)) from error
    roots = {root for kind in record_store.RecordKind
             for root in record_store.staff_store_folders(kind, members=identities.record)}
    protected = roots.union(record_store.archive_folders(roots))
    protected.update(STATE_DIR / owner / "unallocated-list" for owner in owners)
    removed: list[Path] = []

    def clean(path: Path) -> None:
        location = path.resolve()
        if any(location.is_relative_to(root) for root in protected):
            return
        if any(root.is_relative_to(location) and root.exists() for root in protected):
            if path.is_dir() and not path.is_symlink():
                for child in path.iterdir():
                    clean(child)
            return
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()
        else:
            return
        removed.append(path)

    for path in paths:
        clean(path)
    return removed


def wrapped_owner(doc: Path, record: staff.StaffSnapshot) -> staff.StaffRow:
    """Read the wrapped owner's staff name and require no update timer."""
    owner = unit_lookup.doc_owner(doc, record)
    lines = doc.read_text(encoding="utf-8").splitlines()
    status = next((line for line in lines if line.startswith("> **Status:")), "")
    if not status.startswith(WRAPPED):
        raise TidyRefused(f"{doc}: not wrapped")
    if (NOTIFIER_STATE_DIR / f"showrunner-{owner.id}").exists():
        raise TidyRefused(f"{doc}: {owner.name} still has an update timer")
    return owner


@admitted
def main(argv: list[str]) -> int:
    if not argv:
        print("usage: tidy_wrapped.py <production doc>...", file=sys.stderr)
        return 2
    from scripts.production.update_registration import QuestionStaff, RegistrationFailure

    if argv[0] == _OWNER:
        try:
            _ = tidy_for_mac(staff.StaffId(argv[1]), set(map(staff.StaffId, argv[2:])))
            return 0
        except (TidyRefused, RegistrationFailure, staff.StaffRefused, staff.StaffUnreadable, OSError, ValueError) as error:
            print(f"kept: {error}", file=sys.stderr)
            return 1
    identities: QuestionStaff | None = None
    failed = False
    for name in argv:
        try:
            if identities is None:
                identities = QuestionStaff.read()
            owner = wrapped_owner(Path(name), identities.record)
            removed = tidy(owner.name, Path(name), identities=identities)
        except (TidyRefused, RegistrationFailure, staff.StaffRefused, staff.StaffUnreadable,
                OSError, UnicodeError, ValueError) as error:
            print(f"kept: {error}", file=sys.stderr)
            failed = True
            continue
        count = len(removed)
        print(f"{owner.name}: removed {count} state file{'' if count == 1 else 's'}" if count
              else f"{owner.name}: no state files")
    return 1 if failed else 0


if __name__ == "__main__":
    # A document of the Mac is read here. tidy() then sends the record writes to natedev.
    local = any(Path(name).is_file() for name in sys.argv[1:])
    raise SystemExit(main(sys.argv[1:]) if local else staff.record_command(__file__, sys.argv[1:], main))
