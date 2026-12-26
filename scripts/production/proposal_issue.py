#!/usr/bin/env python3
"""Edit proposal fields under an issue lock.

Store staff ids in unit, proposed_by and approved_in.
Read current names from staff. Keep proposal numbers unique across issues and archives.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from enum import Enum
from functools import cached_property, partial
from importlib import import_module
from itertools import chain
from pathlib import Path
from typing import Protocol, cast


from scripts.list_stop.admission import admitted
from scripts.console_text import check as console_text

from scripts.lib import after_locks, atomic_file, urgency  # noqa: E402
from scripts.lib.user_zone import user_zone  # noqa: E402
from scripts.production.issues import PROPOSAL_TAG, Issue, frontmatter, header_fields, issue_text_header
from scripts.production import list_exchange, list_records, list_settings, new_item_answer, new_records, record_store, staff, unit_names
from scripts.review_links import new_item_dialog, reply_proofs, review_events
from scripts.review_links.review_events import MarkChange, NoMark, ReviewLog, ReviewMark, StoredReviewLog

FENCE = "---"
# Values the vault writes bare; every other value is written double-quoted.
BARE = frozenset({"stage", "status", "review_submission"})
KEY = re.compile(r"^([A-Za-z_][\w-]*):")
GOAL = re.compile(r"^\d+ - \S.*$")
STAR = "⭐"
# The fields a migrated decision can take from the old issues it merges.
INHERITED_FIELDS = frozenset({"unit", "approved_by", "approved_in", "stage", "backlog_goal", "backlog_alignment",
                              "backlog_impact", "backlog_urgency", "backlog_effort"})
# The fields close adds or changes; reopen removes them and sets status open.
CLOSE_FIELDS = ("as_built", "reason", "date_closed")
PROPOSED_RANKING = re.compile(r"^Proposed ranking:[^\r\n]*", re.MULTILINE)
EMPTY_RANKING = re.compile(r"^Proposed ranking:[ \t]*(?=\r?$)", re.MULTILINE)
NUMBER_FIELD = "proposal_id"
# The move saves the close time of an item whose approved style decision still has open work.
OPEN_AT_CLOSE = "open_at_close"
NUMBER = re.compile(r"P(\d+)")
# The vault keeps closed issues under archive/ beside the issues folder; their numbers stay taken.
ARCHIVE = "archive"
STYLE_AREA = "style"
# Each report key of a proposal starts with this text.
KEY_START = "proposal/"


class Refusal(ValueError):
    """The issue file cannot be edited."""


def _quoted(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _value_line(key: str, value: str) -> str:
    return f"{key}: {value if key in BARE else _quoted(value)}\n"


def _closing_fence(lines: list[str], path: Path, *, strict: bool = False) -> int:
    opening = lines[0] if lines else ""
    if (opening.rstrip("\r\n") if strict else opening.strip()) != FENCE:
        raise Refusal(f"{path} has no frontmatter")
    for index in range(1, len(lines)):
        line = lines[index]
        if line.strip() == FENCE:
            if strict and line.rstrip("\r\n") != FENCE:
                break
            return index
    raise Refusal(f"{path} has no closing --- for its frontmatter")


def _key_span(lines: list[str], end: int, key: str) -> tuple[int, int] | None:
    """The key's line and its continuation lines, as a slice, or None when the key is absent."""
    for start in range(1, end):
        match = KEY.match(lines[start])
        if match is None or match.group(1) != key:
            continue
        stop = start + 1
        while stop < end and KEY.match(lines[stop]) is None:
            stop += 1
        return start, stop
    return None


def set_fields(text: str, fields: dict[str, str], path: Path) -> tuple[str, list[str]]:
    """The text with each field set, and the keys whose lines changed."""
    lines = record_store.lines_with_endings(text)
    changed: list[str] = []
    for key, value in fields.items():
        end = _closing_fence(lines, path)
        line = (f"{key}: {json.dumps(value, ensure_ascii=False)}\n"
                if key not in BARE and "record_key: " in text.partition("\n---\n")[0] else _value_line(key, value))
        span = _key_span(lines, end, key)
        if span is None:
            lines.insert(end, line)
            changed.append(key)
            continue
        start, stop = span
        newline = lines[start][len(lines[start].rstrip("\r\n")):] or "\n"
        replacement = line[:-1] + newline
        if lines[start:stop] != [replacement]:
            lines[start:stop] = [replacement]
            changed.append(key)
    return "".join(lines), changed


def remove_fields(text: str, keys: tuple[str, ...], path: Path) -> tuple[str, list[str]]:
    """The text without each key and its continuation lines, and the keys it removed."""
    lines = record_store.lines_with_endings(text)
    removed: list[str] = []
    for key in keys:
        span = _key_span(lines, _closing_fence(lines, path), key)
        if span is not None:
            del lines[span[0]:span[1]]
            removed.append(key)
    return "".join(lines), removed


def set_list_fields(text: str, fields: dict[str, list[str]], path: Path) -> tuple[str, list[str]]:
    """Set JSON lists without changing other frontmatter or body bytes."""
    lines = record_store.lines_with_endings(text)
    changed: list[str] = []
    for key, values in fields.items():
        end = _closing_fence(lines, path)
        span = _key_span(lines, end, key)
        start, stop = span if span is not None else (end, end)
        newline = lines[start][len(lines[start].rstrip("\r\n")):] or "\n"
        replacement = f"{key}: {json.dumps(values, ensure_ascii=False)}{newline}"
        if lines[start:stop] != [replacement]:
            lines[start:stop] = [replacement]
            changed.append(key)
    return "".join(lines), changed


REVIEW_LOG_FIELD = "review_log"
REVIEW_MARK_FIELD = "review_state"


def review_log(issue: Issue) -> tuple[ReviewLog, ...]:
    """The Review page log: one JSON object for each item of the block list."""
    return review_events.from_rows([cast(StoredReviewLog, json.loads(item)) for item in issue.fields.get(REVIEW_LOG_FIELD, [])])


def review_mark(issue: Issue) -> ReviewMark | NoMark:
    value = issue.value(REVIEW_MARK_FIELD)
    return ReviewMark(value) if value else NoMark()


def _with_review_log(text: str, path: Path, events: tuple[ReviewLog, ...]) -> str:
    lines = record_store.lines_with_endings(text)
    end = _closing_fence(lines, path)
    start, stop = _key_span(lines, end, REVIEW_LOG_FIELD) or (end, end)
    newline = lines[start][len(lines[start].rstrip("\r\n")):] or "\n"
    lines[start:stop] = [f"{REVIEW_LOG_FIELD}:{newline}",
                         *(f"  - {json.dumps(row, ensure_ascii=False)}{newline}" for row in review_events.rows(events))]
    return "".join(lines)


def _moved_form(issue: Issue) -> bool:
    """The form came from a proposal file that is now a stored record."""
    return issue.value("record_key").startswith("proposal//") and moved()


def pending_review_reply(issue: Issue) -> bool:
    """Return whether a sent proposal still accepts a scoped reply.

    An answer or a decision completes a moved form. The state of its item does not.
    """
    if review_mark(issue) != ReviewMark.WAITING:
        return False
    return isinstance(decision_answer(issue), UnansweredDecision) if _moved_form(issue) else not review_is_done(issue)


def _submission_reply_is_repeat(issue: Issue, key: new_item_dialog.ScopedSubmissionKey, words: str,
                                owner: staff.StaffId, events: tuple[ReviewLog, ...]) -> bool:
    origin = review_submission(issue)
    if (proposal_owner(issue) != owner or submission_identity(issue) != key.item_id
            or not isinstance(origin, new_item_dialog.ReviewSubmission) or origin.request_id != key.request_id):
        raise record_store.SubmissionError("The selected Proposal changed.")
    latest = next((entry.words for entry in reversed(events)
                   if entry.words.startswith(("Answer: ", "question: "))), "")
    repeated = ((_moved_form(issue) or not review_is_done(issue))
                and isinstance(review_mark(issue), NoMark) and latest == words)
    if not repeated and not pending_review_reply(issue):
        raise record_store.SubmissionError("This item no longer accepts this reply.")
    if not repeated:
        _require_no_later_question(issue, origin)
    return repeated


def _submission_key(issue: Issue, origin: new_item_dialog.ReviewSubmission) -> str:
    return new_item_dialog.submission_key(new_item_dialog.SubmissionKind.PROPOSAL, proposal_owner(issue),
                                          submission_identity(issue), origin.request_id)


def _require_no_later_question(issue: Issue, origin: new_item_dialog.ReviewSubmission) -> None:
    """Refuse a reply to a Proposal when a List question on its card replaces it."""
    if on_list(issue.path):
        item = list_row(issue.path).item
    else:
        find_place = cast(Callable[[str], tuple[staff.StaffId, str] | None],
                          import_module("scripts.review_links.review_submissions").list_place)
        place = find_place(_submission_key(issue, origin))
        if place is None:
            return
        item = list_records.load(*place)
    record_key = cast(Callable[[Issue], str], import_module("scripts.review_links.review_items").proposal_key)(issue)
    if refusal := list_exchange.replacement_refusal(item.conversation, record_key):
        raise record_store.SubmissionError(refusal)


@dataclass(frozen=True)
class ProposalSubmissionReply:
    owner: staff.StaffId
    key: new_item_dialog.ScopedSubmissionKey
    selected: Issue


@dataclass(frozen=True)
class NoProposalSubmissionReply:
    """The action uses the native Review record."""


_NO_SUBMISSION_REPLY = NoProposalSubmissionReply()


@admitted
def record_review(path: Path, words: str | tuple[str, ...], change: MarkChange, today: date, who: str = "nate", *,
                  check: Callable[[], object] | None = None, waiting_why: str = "", check_state: Callable[[], None] = lambda: None,
                  next_wait: reply_proofs.NextReplyWait = reply_proofs.WRITER_CHOOSES_REPLY_WAIT,
                  submission_reply: ProposalSubmissionReply | NoProposalSubmissionReply = _NO_SUBMISSION_REPLY) -> bool:
    """Append one Review page log line and change its mark. Returns False for an exact repeat."""
    reason = review_events.require_waiting_why(waiting_why) if change == ReviewMark.WAITING or waiting_why else ""
    with issue_lock(path):
        if check is not None:
            _ = check()
        original = read_issue(path)
        issue = Issue(path, _view_fields(original))
        check_state()
        before = review_log(issue)
        if isinstance(submission_reply, ProposalSubmissionReply):
            assert isinstance(words, str)
            if _submission_reply_is_repeat(issue, submission_reply.key, words,
                                           submission_reply.owner, before):
                return False
            if issue != submission_reply.selected:
                raise record_store.SubmissionError("The selected Proposal changed.")
        lines_to_append = (words,) if isinstance(words, str) else words
        if (not isinstance(submission_reply, ProposalSubmissionReply)
                and any(line.startswith("Answer: ") for line in lines_to_append)
                and isinstance(origin := review_submission(issue), new_item_dialog.ReviewSubmission)):
            raise record_store.SubmissionError(new_item_answer.other_command(_submission_key(issue, origin)))
        events = before
        for line in lines_to_append:
            events = review_events.append(events, ReviewLog(datetime.now(timezone.utc), who, line))
        mark = review_events.changed_mark(review_mark(issue), change)
        new_wait = change == ReviewMark.WAITING and bool(issue.value("review_submission"))
        if not new_wait and events == before and mark == review_mark(issue) and (not reason or reason == issue.value("waiting_why")):
            return False
        text = _with_review_log(original, path, events)
        if new_wait:
            _require_moved(path, original)
            fields = cast(dict[str, object], json.loads(issue.value("review_submission")))
            wait = new_item_dialog.read_submission(fields).next_reply_wait(next_wait)
            fields["reply_wait_revision"] = wait.reply_wait_revision
            text, _ = set_fields(text, {"review_submission": json.dumps(fields)}, path)
        text, _ = remove_fields(text, (REVIEW_MARK_FIELD,), path)
        marked = {REVIEW_MARK_FIELD: mark.value} if isinstance(mark, ReviewMark) else {}
        why = {"waiting_why": reason} if reason else {}
        text, _ = set_fields(text, {**marked, **why, "date_modified": _vault_date(today)}, path)
        write_issue(path, text)
        return True


@contextmanager
def issue_lock(path: Path, *, existing_only: bool = False) -> Generator[None]:
    """Hold an exclusive lock on the issue. The lock file is named from the issue's resolved path."""
    if on_list(path):
        target = list_row(path)
        store = list_records.item_store(target.keeper)
        canonical = store.path(target.item.id)
        with _path_lock(canonical, existing_only):
            fresh = list_records.load(target.keeper, target.item.id)
            token = _editing.set(ProposalEdit(path, list_records.ScannedListRow(target.keeper, fresh)))
            try:
                yield
            finally:
                _editing.reset(token)
        return
    with _path_lock(path, existing_only):
        yield


@contextmanager
def _path_lock(path: Path, existing_only: bool) -> Generator[None]:
    folder = Path.home() / ".local/state/proposal-issue/locks"
    digest = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:32]
    lock_path = folder / f"proposal-issue-{digest}.lock"
    if existing_only:
        with after_locks.lock_scope(), atomic_file.existing_writer_lock(lock_path):
            yield
        return
    folder.mkdir(parents=True, exist_ok=True)
    with after_locks.lock_scope(), lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def _folder_lock(folder: Path) -> Generator[None]:
    """Hold an exclusive lock on the issues folder, so two filings never take one number."""
    with issue_lock(folder / ".proposal-numbers"):
        yield


def _proposal_id(path: Path) -> str:
    return record_store.number_fields(path, frozenset({NUMBER_FIELD})).value(NUMBER_FIELD)


@contextmanager
def proposal_numbers(*, existing_only: bool = False) -> Generator[record_store.LockedRecordNumbers]:
    with record_store.record_numbers(record_store.RecordKind.PROPOSAL, _proposal_id,
                                     existing_only=existing_only) as numbers:
        try:
            yield numbers
        except record_store.RecordAllocationRefused as error:
            raise Refusal(str(error)) from error


def proposal_proposer(issue: Issue, members: staff.StaffSnapshot) -> staff.StaffId:
    """Resolve a legacy proposer name only when one live staff row has that name."""
    value = issue.value("proposed_by")
    identity = staff.StaffId(value)
    if not value or members.by_id(identity) is not None or not members.page_name(value, unavailable=""):
        return identity
    matches = [row.id for row in members.rows if row.name == value
               and row.id not in members.pending_retire
               and not isinstance(row.exited, staff.Exited)
               and not isinstance(row.doc, staff.WrappedDoc)
               and not isinstance(row.worktree, staff.RemovedWorktree)]
    return matches[0] if len(matches) == 1 else identity


def proposal_owner(issue: Issue, legacy_owner: str | None = None, *,
                   members: staff.StaffSnapshot | None = None) -> staff.StaffId:
    """Use the production ID or the legacy owner. Use the proposer if the caller omits the legacy owner."""
    if legacy_owner is None and not issue.value("production_id") and issue.value("proposed_by"):
        legacy_owner = proposal_proposer(issue, staff.snapshot() if members is None else members)
    return record_store.record_owner(record_store.RecordKind.PROPOSAL, issue, legacy_owner or "")


def _proposer_production(proposer: str, members: staff.StaffSnapshot) -> staff.StaffId:
    row = members.by_member_reference(proposer) or members.by_path(proposer)
    if row is not None and row.kind == "unit":
        row = members.parent_of(row)
    return row.id if row is not None and row.kind in ("showrunner", "producer") else staff.StaffId("")


@dataclass(frozen=True)
class DecisionStores:
    """The production folders used to find legacy decisions."""

    owner: staff.StaffId
    members: staff.StaffSnapshot
    strict: bool

    @cached_property
    def production_folders(self) -> dict[staff.StaffId, tuple[Path, ...]]:
        kind = record_store.RecordKind.PROPOSAL
        return {owner: record_store.known_folders(kind, owner, document=record_store.local_document(row),
                                                  strict=self.strict, require_existing_document=True)
                for owner, row in record_store.store_owners(kind, self.members, strict=self.strict).items()}

    def owns(self, issue: Issue, *, local: bool) -> bool:
        if owner := issue.value("production_id"):
            return local and owner == self.owner
        proposer = issue.value("proposed_by")
        if not proposer:
            return local
        row = (self.members.by_member_reference(proposal_proposer(issue, self.members))
               or self.members.by_path(proposer))
        if row is None or row.kind != "unit":
            return local and (row.id if row is not None else proposer) == self.owner
        parent = self.members.parent_of(row)
        current = parent is not None and parent.id == self.owner
        if local and current:
            return True
        if not all(issue.value(key) for key in ("style_rule", "style_crate", "style_rule_blob")):
            return False
        if not local:
            return current
        # A store folder can identify the unit's former production.
        owners = {owner for owner, roots in self.production_folders.items()
                  if issue.path.parent in roots or any(issue.path.is_relative_to(root)
                                                      for root in record_store.archive_folders(roots))}
        return owners == {self.owner}

    def owns_decision(self, issue: Issue) -> bool:
        key = issue.value("record_key")
        if not key.startswith("proposal//"):
            return self.owns(issue, local=True)
        path = Path(key.removeprefix("proposal/"))
        original = Issue(path, record_store.read_header(path, strict=self.strict))
        roots = self.production_folders.get(self.owner, ())
        local = (path.parent in roots or any(path.is_relative_to(root) for root in record_store.archive_folders(roots))
                 or original.value("production_id") == self.owner)
        return self.owns(original, local=local)

    def former_paths(self, roots: tuple[Path, ...], *, strict: bool) -> Iterator[Path]:
        if self.members.find(kind="unit", parent=self.owner):
            others = (root for owner, folders in self.production_folders.items() if owner != self.owner
                      for root in folders if root not in roots)
            yield from record_store.stored_paths(others, strict=strict)


def _proposal_owner(folder: Path, proposer: str, members: staff.StaffSnapshot | None = None,
                    *, strict: bool = False) -> staff.StaffId:
    """Resolve the proposer or use the folder history for a legacy record."""
    members = staff.snapshot() if members is None else members
    if proposer and (owner := _proposer_production(proposer, members)):
        return owner
    folder = folder.resolve()
    for include_history in (False, True):
        for owner, member in record_store.store_owners(record_store.RecordKind.PROPOSAL, members, strict=strict).items():
            if member is not None and member.kind not in ("showrunner", "producer"):
                continue
            document = record_store.local_document(member)
            roots = record_store.known_folders(record_store.RecordKind.PROPOSAL, owner, document=document,
                                               include_history=include_history, strict=strict,
                                               require_existing_document=strict)
            if folder in roots or any(folder.is_relative_to(root) for root in record_store.archive_folders(roots)):
                return owner
    return staff.StaffId("")


def _proposal_folders(folder: Path, owner: staff.StaffId, *, strict: bool = False,
                      members: staff.StaffSnapshot | None = None,
                      require_existing_document: bool = False) -> tuple[Path, ...]:
    row = (staff.snapshot() if members is None else members).by_id(owner) if owner else None
    document = record_store.local_document(row)
    return record_store.known_folders(record_store.RecordKind.PROPOSAL, owner, (folder,), document=document,
                                      strict=strict, require_existing_document=require_existing_document)


def proposal_store_issues(folder: Path, *, owner: staff.StaffId | None = None) -> Iterator[Issue]:
    """Read issue headers from this Proposal store and its former folders."""
    if moved():
        for issue, _ in list_proposals(owner):
            yield issue
        return
    members = staff.snapshot()
    roots = _proposal_folders(folder, _proposal_owner(folder, "", members) if owner is None else owner, members=members)
    paths = sorted(record_store.stored_paths(roots))
    if owner is None:
        for path in paths:
            if fields := record_store.read_header(path):
                yield Issue(path, fields)
        return
    stores = DecisionStores(owner, members, strict=False)
    local = set(paths)
    paths.extend(sorted(set(stores.former_paths(roots, strict=False)) - local))
    for path in paths:
        if fields := record_store.read_header(path):
            issue = Issue(path, fields)
            if stores.owns(issue, local=path in local):
                yield issue


def _free_proposal_path(path: Path, identity: str, names: Collection[str]) -> Path:
    if path.name in names or path.exists() or path.is_symlink():
        path = path.with_stem(f"{path.stem} {identity.lower()}")
    return record_store.free_record_path(path, names)


@dataclass(frozen=True)
class ProposalNumbering:
    path: Path
    owner: staff.StaffId
    identity: str
    text: str


def _numbering_input(path: Path, source: Path) -> tuple[Issue, str, str]:
    try:
        text = _file_text(source)
    except (Refusal, OSError, UnicodeError) as error:
        raise OSError(f"Cannot read record {source}: {error}") from error
    lines = record_store.lines_with_endings(text)
    if not lines or lines[0].strip() != FENCE:
        return Issue(path, {}), text, ""
    for end, line in enumerate(lines[1:], 1):
        if line.strip() == FENCE:
            return Issue(path, header_fields(lines[1:end])), text, "".join(lines[end + 1:])
    return Issue(path, {}), text, ""


def _review_numbering_body(path: Path, body: str) -> None:
    title = path.stem
    key = console_text.key_for_identity("proposal", str(path))
    console_text.require(f"## {title}\n\n{body}", "proposal", identity=key, title=title, refusal=Refusal,
                         keep_title=True)


def _numbered_proposal(issue: Issue, text: str, identity: str, today: date, *,
                       new_record: bool = False) -> ProposalNumbering:
    proposer = issue.value("proposed_by")
    fields = {NUMBER_FIELD: identity, "date_modified": _vault_date(today)}
    members = staff.snapshot() if new_record else None
    if members is not None:
        proposer = proposal_proposer(issue, members)
        if proposer not in members.rows_by_id:
            raise Refusal(f"{issue.path}: proposed_by must identify one staff member.")
        fields["proposed_by"] = proposer
    owner = proposal_owner(issue, "") or _proposal_owner(issue.path.parent, proposer, members)
    numbered, _ = set_fields(text, {**fields, "production_id": owner}, issue.path)
    return ProposalNumbering(issue.path, owner, identity, numbered)


@admitted
def number(paths: list[Path], today: date) -> list[str]:
    """Review and number existing proposal records."""
    if moved():
        return []
    paths = sorted({path.resolve() for path in paths})
    reviewed: dict[Path, str] = {}
    for path in paths:
        issue, _, body = _numbering_input(path, path)
        if PROPOSAL_TAG in issue.fields.get("tags", []) and not NUMBER.fullmatch(issue.value(NUMBER_FIELD)):
            _review_numbering_body(path, body)
            reviewed[path] = body

    folders = sorted({path.parent for path in paths})
    with ExitStack() as locks:
        for folder in folders:
            _ = locks.enter_context(_folder_lock(folder))
        for path in paths:
            _ = locks.enter_context(issue_lock(path))
        numbers = locks.enter_context(proposal_numbers())
        inputs = (_numbering_input(path, path) for path in paths)
        issues = sorted(inputs, key=lambda item: (item[0].value("date_created"), item[0].path.name))
        writes: list[ProposalNumbering] = []
        lines: list[str] = []
        ceiling = numbers.floor(*folders)
        for issue, text, body in issues:
            if PROPOSAL_TAG not in issue.fields.get("tags", []):
                lines.append(f"number {issue.path.name}: not a proposal")
                continue
            taken = NUMBER.fullmatch(issue.value(NUMBER_FIELD))
            if taken:
                lines.append(f"number {issue.path.name}: P{taken[1]}")
                continue
            if body != reviewed.get(issue.path):
                raise Refusal(f"{issue.path}: the reviewed proposal draft changed.")
            ceiling += 1
            identity = f"P{ceiling}"
            writes.append(_numbered_proposal(issue, text, identity, today))
            lines.append(f"number {issue.path.name}: {identity}")
        with ExitStack() as rollback:
            for write in writes:
                _ = rollback.enter_context(record_store.keep_file_on_error(write.path))
                with numbers.write(write.path, write.identity, write.owner):
                    _replace_issue(write.path, write.text)
        for write in writes:
            console_text.clear_refusal(console_text.key_for_identity("proposal", str(write.path)))
        return lines


def moved() -> bool:
    return list_settings.is_moved(list_settings.Family.PROPOSALS)


def on_list(path: Path) -> bool:
    if new_records.list_path(path):
        return True
    if not moved() or path.name == ".proposal-numbers":
        return False
    if isinstance(editing := _editing.get(), ProposalEdit) and editing.path == path:
        return True
    fields = record_store.read_header(path, keys=frozenset({NUMBER_FIELD, "tags"}))
    return bool(fields.get(NUMBER_FIELD)) or PROPOSAL_TAG in fields.get("tags", [])


def submission_identity(issue: Issue) -> str:
    key = issue.value("record_key")
    if key.startswith("proposal//"):
        return _proposal_id(Path(key.removeprefix("proposal/")))
    return issue.value(NUMBER_FIELD)


def _view_fields(text: str) -> dict[str, list[str]]:
    header = issue_text_header(text)
    fields = header.decoded_fields()
    if not fields.get("record_key"):
        return fields
    for line in header.lines:
        name, _, raw = line.rstrip("\r\n").partition(": ")
        if name in fields and raw.startswith(('"', '[')):
            value = cast(str | list[str], json.loads(raw))
            fields[name] = [value] if isinstance(value, str) else value
    return fields


def proposal_details(text: str) -> new_records.ProposalDetails:
    keys = INHERITED_FIELDS - {"stage"} | {
        "proposed_by", "project", "area", "category", "depends_on", "style_rules", "style_rule", "style_findings",
        "style_crate", "style_rule_blob", "style_count", "style_answer", "style_answer_words", "tags",
        "review_submission", "waiting_why", REVIEW_MARK_FIELD, *REVIEW_FIELDS,
    }
    fields = {key: values for key, values in _view_fields(text).items() if key in keys}
    tags = [tag for tag in fields.pop("tags", []) if tag not in ("issue", PROPOSAL_TAG)]
    if tags:
        fields["tags"] = tags
    details: new_records.ProposalDetails = {"fields": fields}
    if submission := fields.pop("review_submission", []):
        details["review_submission"] = json.loads(submission[0])
    if why := fields.pop("waiting_why", []):
        details["waiting_why"] = why[0]
    details["fields"] = {key: values for key, values in fields.items() if values}
    return details


# An old path and a List path share the same lock and the same initial view.
@dataclass(frozen=True)
class ProposalEdit:
    path: Path
    original: list_records.ScannedListRow


class NoProposalEdit(Enum):
    IDLE = "idle"


_editing: ContextVar[ProposalEdit | NoProposalEdit] = ContextVar("proposal_edit", default=NoProposalEdit.IDLE)


def list_row(path: Path) -> list_records.ScannedListRow:
    """Return the List item that holds this proposal."""
    current = _editing.get()
    if isinstance(current, ProposalEdit) and current.path == path:
        return current.original
    if new_records.list_path(path):
        keeper = staff.StaffId(path.parent.parent.name)
        return list_records.ScannedListRow(keeper, list_records.load(keeper, path.stem))
    return proposal_destination(f"proposal/{path.resolve()}")


def find_destination(key: str) -> list_records.ScannedListRow | None:
    """Resolve a stored path or submission key with the Review page rules."""
    destination = cast(Callable[[str], object], import_module("scripts.review_links.moved_saves").destination)
    target = destination(key)
    return target if isinstance(target, list_records.ScannedListRow) else None


def proposal_destination(key: str) -> list_records.ScannedListRow:
    target = find_destination(key)
    if target is None:
        raise Refusal(f"{key.removeprefix('proposal/')} has no List item")
    return target


def proposal_item(path: Path) -> list_records.ListItem:
    return list_row(path).item


def _proposal_report(path: Path, item: list_records.ListItem) -> list_records.ListReport:
    key = "" if new_records.list_path(path) else f"proposal/{path.resolve()}"
    for report in list_records.item_reports(item):
        if (report.kind is list_records.ReportKind.PROPOSAL and report.evidence_key in item.record_details
                and (not key or report.evidence_key == key)):
            return report
    raise Refusal(f"{path}: {item.id} has no proposal report.")


def list_issue(path: Path, item: list_records.ListItem) -> Issue:
    report = _proposal_report(path, item)
    key = report.evidence_key
    details = cast(new_records.ProposalDetails, item.record_details[key])
    fields = details["fields"].copy()
    fields["tags"] = ["issue", PROPOSAL_TAG, *fields.get("tags", [])]
    fields[NUMBER_FIELD] = [item.id]
    fields["record_type"] = ["proposal"]
    fields["record_key"] = [key]
    owner = item.producer if isinstance(item.owner, list_records.UnassignedOwner) else item.owner
    production = key.split("/")[1]
    if not production:
        stored = Path(key.removeprefix("proposal/"))
        production = Issue(stored, record_store.read_header(stored, keys=frozenset({"production_id"}))).value("production_id")
        if not production and fields.get("proposed_by"):
            members = staff.snapshot()
            production = _proposer_production(proposal_proposer(Issue(stored, fields), members), members)
    fields["production_id"] = [production or owner]
    fields["title"] = [item.title]
    fields["body"] = [report.words]
    # A saved close time keeps the decision open only for that close. A later close ends it.
    kept_open = isinstance(item.closed, datetime) and fields.get(OPEN_AT_CLOSE) == [item.closed.isoformat()]
    fields["status"] = ["closed" if item.state is list_records.ItemState.CLOSED and not kept_open else "open"]
    if item.closing_words:
        fields["reason"] = [item.closing_words]
    backlog = (list_records.ItemState.NEW, list_records.ItemState.QUEUED, list_records.ItemState.SCHEDULED)
    fields["stage"] = ["backlog" if item.state in backlog else IN_PROGRESS_STAGE]
    for name, stamp in (("date_created", item.opened), ("date_modified", item.updated), ("date_closed", item.closed)):
        if isinstance(stamp, datetime) and name not in details["fields"]:
            fields[name] = [stamp.astimezone(user_zone()).date().isoformat()]
    if "waiting_why" in details:
        fields["waiting_why"] = [details["waiting_why"]]
    if "review_submission" in details:
        fields["review_submission"] = [json.dumps(details["review_submission"])]
        if not key.startswith("proposal//") and REVIEW_MARK_FIELD not in fields:
            fields[REVIEW_MARK_FIELD] = [ReviewMark.WAITING]
    events = [ReviewLog(entry.asked_at, str(entry.asker), entry.question) for entry in item.filed_exchanges
              if entry.source_key == key and entry.exchange_id.startswith("proposal-") and isinstance(entry.asked_at, datetime)]
    if events:
        fields[REVIEW_LOG_FIELD] = [json.dumps(row, ensure_ascii=False) for row in review_events.rows(tuple(events))]
    return Issue(path, fields)


def read_proposal(path: Path, *, sources: list[Path] | None = None) -> Issue:
    if on_list(path):
        row = list_row(path)
        if sources is not None:
            sources.append(list_records.item_store(row.keeper).path(row.item.id))
        return list_issue(path, row.item)
    return Issue(path, record_store.read_header(path, sources=sources, strict=True))


def list_proposals(owner: staff.StaffId | None = None, identity: str = "") -> Iterator[tuple[Issue, new_records.ProposalDetails]]:
    if not moved():
        return
    for issue, details, _ in proposal_sources(identity):
        if owner is None or issue.value("production_id") == owner:
            yield issue, details


def proposal_sources(identity: str = "", *, naming: tuple[str, ...] = ()
                     ) -> Iterator[tuple[Issue, new_records.ProposalDetails, Path]]:
    """Return each List proposal with the file that holds its state. With naming, read only the rows that hold a key.

    Without naming, decode only the rows that hold a proposal key.
    """
    members = staff.snapshot()
    only_items = frozenset((identity,)) if identity else list_records.AllItems.INCLUDED
    rows = list_records.scan_list_records(only_items=only_items, naming=naming or (KEY_START,))
    for row in rows:
        path = list_records.item_store(row.keeper).path(row.item.id)
        for report in list_records.item_reports(row.item):
            key = report.evidence_key
            if report.kind is list_records.ReportKind.PROPOSAL and key in row.item.record_details:
                with staff.supplied_snapshot(members):
                    issue = list_issue(Path(key.removeprefix("proposal/")) if key.startswith("proposal//") else path, row.item)
                yield issue, cast(new_records.ProposalDetails, row.item.record_details[key]), path


@dataclass(frozen=True)
class NewProposal:
    owner: staff.StaffId
    title: str
    words: str
    details: new_records.ProposalDetails
    item_type: list_records.ItemType
    route: new_records.ListFilingRoute | None = None
    submission: new_item_dialog.ReviewSubmission | None = None
    before_write: Callable[[str, Path], None] = lambda _id, _path: None
    result_file: Path | None = None
    approved: bool = False

    def file(self) -> Issue:
        publish = cast(Callable[[NewProposal], Issue], import_module("scripts.review_links.decision_items").file_new_proposal)
        return publish(self)

    @contextmanager
    def publication(self, path: Path) -> Generator[None]:
        self.before_write(path.stem, path)
        if self.submission is None:
            with _creation_result(self.result_file, path):
                yield
        else:
            yield


def _publish_list_draft(path: Path, draft_file: Path, selected_text: str, today: date) -> str:
    with record_store.list_destination_lock():
        issue, text, body = _numbering_input(path, draft_file)
        if text != selected_text:
            raise Refusal(f"{path}: the reviewed proposal draft changed.")
        digest = hashlib.sha256(text.encode()).hexdigest()
        for saved, details in list_proposals():
            if details.get("requested_path") == str(path):
                if details.get("draft_digest") != digest:
                    raise FileExistsError(f"The proposal already exists: {path}")
                return saved.value(NUMBER_FIELD)
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"The proposal already exists: {path}")
        draft = _numbered_proposal(issue, text, "", today, new_record=True)
        fields = proposal_details(draft.text)
        fields["requested_path"] = str(path)
        fields["draft_digest"] = digest
        return NewProposal(draft.owner, " ".join(path.stem.split()), body, fields,
                           list_records.ItemType.PROPOSAL).file().value(NUMBER_FIELD)


def _file_list_report(path: Path, members: staff.StaffSnapshot, owner: staff.StaffId) -> None:
    file_report = cast(Callable[[Path, staff.StaffSnapshot, staff.StaffId], object],
                       import_module("scripts.review_links.decision_items").file_proposal)
    _ = file_report(path, members, owner)


@admitted
def publish_numbered_draft(path: Path, draft_file: Path, today: date) -> str:
    """Review a private draft and publish it with a proposal number."""
    path = path.parent.resolve() / path.name
    issue, selected_text, body = _numbering_input(path, draft_file)
    if PROPOSAL_TAG not in issue.fields.get("tags", []) or issue.value(NUMBER_FIELD):
        raise Refusal("The draft must be an unnumbered proposal.")
    _review_numbering_body(path, body)

    if moved():
        identity = _publish_list_draft(path, draft_file, selected_text, today)
        console_text.clear_refusal(console_text.key_for_identity("proposal", str(path)))
        return f"number {path.name}: {identity}"

    with _folder_lock(path.parent):
        with issue_lock(path), proposal_numbers() as numbers:
            issue, text, _ = _numbering_input(path, draft_file)
            if text != selected_text:
                raise Refusal(f"{path}: the reviewed proposal draft changed.")
            if path.exists() or path.is_symlink():
                current, current_text, _ = _numbering_input(path, path)
                identity = current.value(NUMBER_FIELD)
                if path.is_symlink() or not NUMBER.fullmatch(identity):
                    raise FileExistsError(f"The proposal already exists: {path}")
                write = _numbered_proposal(issue, text, identity, today, new_record=True)
                fields = ("date_modified", REVIEW_LOG_FIELD)
                if remove_fields(current_text, fields, path)[0] != remove_fields(write.text, fields, path)[0]:
                    raise FileExistsError(f"The proposal already exists: {path}")
            else:
                write = _numbered_proposal(issue, text, numbers.next_id(path.parent), today, new_record=True)
                with numbers.write(write.path, write.identity, write.owner, new_record=True):
                    _require_moved(write.path, write.text)
                    record_store.create_record_text(write.path, write.text)
        _file_list_report(path, staff.snapshot(), write.owner)
    console_text.clear_refusal(console_text.key_for_identity("proposal", str(path)))
    return f"number {path.name}: {write.identity}"


def review_submission(issue: Issue) -> new_item_dialog.SubmissionOrigin:
    origin = new_item_dialog.decode_submission(issue.value("review_submission"))
    if isinstance(origin, new_item_dialog.ReviewSubmission):
        identity = origin.proof_identity(submission_identity(issue))
        return origin.with_reply_proof(reply_proofs.read(identity).reply)
    return origin


def find_review_proposal(folders: Path | tuple[Path, ...], recipient: staff.StaffId,
                         lookup: new_item_dialog.ReviewSubmissionLookup, *, document: Path | None = None,
                         members: staff.StaffSnapshot | None = None) -> Issue | None:
    """Find a sent Proposal in the specified folders and the owner's folder history."""
    identity = lookup.value if isinstance(lookup, new_item_dialog.ByItemId) else ""
    if moved():
        for saved, fields in list_proposals(recipient, identity if identity.startswith("L") else ""):
            if "review_submission" not in fields:
                continue
            if isinstance(lookup, new_item_dialog.ByItemId):
                if submission_identity(saved) == lookup.value:
                    return saved
            elif fields["review_submission"].get("request_id") == lookup.value:
                return saved
        return None
    if identity.startswith("L"):
        return None
    keys = frozenset((NUMBER_FIELD, "production_id", "proposed_by", "review_submission", "tags"))
    folders = (folders,) if isinstance(folders, Path) else folders
    roots = record_store.known_folders(record_store.RecordKind.PROPOSAL, recipient, folders, document=document,
                                       strict=True, require_document=False)
    for path in record_store.stored_paths(roots, strict=True):
        issue = Issue(path, record_store.read_header(path, keys=keys, strict=True))
        if not issue.value("review_submission"):
            continue
        if not issue.value("production_id") and issue.value("proposed_by") and members is None:
            members = staff.snapshot()
        if proposal_owner(issue, members=members) != recipient:
            continue
        if isinstance(lookup, new_item_dialog.ByItemId):
            if issue.value(NUMBER_FIELD) != lookup.value:
                continue
        details = review_submission(issue)
        if not isinstance(details, new_item_dialog.ReviewSubmission):
            continue
        if isinstance(lookup, new_item_dialog.ByRequestId) and details.request_id != lookup.value:
            continue
        if (PROPOSAL_TAG not in issue.fields.get("tags", ())
                or not re.fullmatch(r"P[1-9][0-9]*", issue.value(NUMBER_FIELD))):
            raise OSError(f"Cannot read a saved proposal at {path}.")
        return issue
    return None


@admitted
def file_review_proposal(folder: Path, recipient: staff.StaffId, title: str, words: str, waiting_why: str,
                         details: new_item_dialog.ReviewSubmission, *,
                         route: new_records.ListFilingRoute | None = None,
                         before_write: Callable[[str, Path], None] = lambda _id, _path: None) -> Issue:
    """File the proposal on the current route."""
    slug = " ".join(re.sub(r"[^\w ]", " ", title.lower()).split())[:50].rstrip() or "proposal"
    today = datetime.now(user_zone()).date()
    why = review_events.require_waiting_why(waiting_why)
    if moved():
        with record_store.list_destination_lock():
            for saved, stored in list_proposals(recipient):
                if stored.get("review_submission", {}).get("request_id") == details.request_id:
                    before_write(saved.path.stem, saved.path)
                    return saved
            facts: new_records.ProposalDetails = {"fields": {"proposed_by": [recipient]}, "waiting_why": why,
                                                   "review_submission": new_item_dialog.stored_submission(details)}
            return NewProposal(recipient, title, words, facts, list_records.ItemType.PROPOSAL,
                               route, details, before_write).file()
    with _folder_lock(folder), proposal_numbers() as numbers:
        folders = _proposal_folders(folder, recipient, strict=True, require_existing_document=True)
        names = {path.name for path in record_store.stored_paths(folders, strict=True)}
        identity = numbers.next_id(*folders, covered_owner=recipient)
        # An inline JSON object stays one frontmatter value in the issue reader.
        details_text = json.dumps(new_item_dialog.stored_submission(details))
        draft = f"---\ntags: [issue, proposal]\nreview_submission: {details_text}\n---\n\n{words}\n"
        fields = {"status": "open", "stage": "backlog", "record_type": "proposal",
                  "proposed_by": recipient, "production_id": recipient,
                  "date_created": _vault_date(today), "date_modified": _vault_date(today),
                  REVIEW_MARK_FIELD: ReviewMark.WAITING, "waiting_why": why}
        while True:
            path = _free_proposal_path(folder / f"{slug}.md", identity, names)
            text, _ = set_fields(draft, {**fields, NUMBER_FIELD: identity}, path)
            try:
                with numbers.write(path, identity, recipient, new_record=True,
                                   before_write=lambda: before_write(identity, path)):
                    try:
                        record_store.create_record_text(path, text)
                    except record_store.ReusedReviewRecord:
                        found = Issue(path, record_store.read_header(path, strict=True))
                        saved_id = found.value(NUMBER_FIELD)
                        if (proposal_owner(found) != recipient
                                or PROPOSAL_TAG not in found.fields.get("tags", []) or not numbers.number(saved_id)):
                            raise OSError(f"Cannot read a saved proposal at {path}.") from None
                        before_write(saved_id, path)
                        return found
            except record_store.OccupiedRecordPath:
                names.add(path.name)
                identity = numbers.next_id_after_collision(identity, path)
                continue
            lines = text.splitlines()
            return Issue(path, header_fields(lines[1:_closing_fence(lines, path)]))


def reply_to_submission(path: Path, key: new_item_dialog.ScopedSubmissionKey, words: str, answerer: staff.StaffId, *,
                        owner: staff.StaffId) -> bool:
    return prepare_submission_reply(path, key, words, answerer, owner=owner)()


def prepare_submission_reply(path: Path, key: new_item_dialog.ScopedSubmissionKey, words: str, answerer: staff.StaffId, *,
                             owner: staff.StaffId) -> Callable[[], bool]:
    """Review the reply and return a function that checks and saves it."""
    selected = Issue(path, _view_fields(read_issue(path)))
    review_key = console_text.key_for_identity("reply", f"{path}/{key.request_id}")
    # List 2495: a repeat of words that saved in a rewritten form matches that saved form.
    reply = "Answer: " + console_text.saved_form(words, review_key)
    if not _submission_reply_is_repeat(selected, key, reply, owner, review_log(selected)):
        # List 2495: a failed answer saves in its simple form at the first call.
        reply = "Answer: " + console_text.settle(words, "reply", key=review_key).words

    def save() -> bool:
        changed = record_review(path, reply, NoMark(), datetime.now(user_zone()).date(), answerer,
                                submission_reply=ProposalSubmissionReply(owner, key, selected))
        console_text.clear_refusal(review_key)
        return changed

    return save


@admitted
def edit_rules(path: Path, urls: list[str], today: date) -> list[str]:
    with issue_lock(path):
        text, changed = set_list_fields(read_issue(path), {"style_rules": sorted(set(urls))}, path)
        text, dates = set_fields(text, {"date_modified": _vault_date(today)}, path)
        changed.extend(dates)
        if changed:
            write_issue(path, text)
        return changed


def read_issue(path: Path) -> str:
    if on_list(path):
        issue = read_proposal(path)
        lines = ["---\n"]
        for name, values in issue.fields.items():
            if name == "body":
                continue
            if name == REVIEW_LOG_FIELD:
                lines.append(f"{name}:\n")
                lines.extend(f"  - {value}\n" for value in values)
            else:
                value = values[0] if len(values) == 1 else values
                raw = value if name in BARE and isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                lines.append(f"{name}: {raw}\n")
        return "".join(lines) + "---\n" + issue.value("body")
    return _file_text(path)


def _file_text(path: Path) -> str:
    if not path.is_file():
        raise Refusal(f"{path} is not a file")
    with path.open(encoding="utf-8", newline="") as source:
        return source.read()


def next_proposal_position(key: str, history: Iterable[list_exchange.FiledExchange]) -> int:
    positions = (int(match[1]) for entry in history if entry.source_key == key
                 and (match := re.fullmatch(key.partition("/")[0] + r"-([0-9]+)", entry.exchange_id)))
    return max(positions, default=0) + 1


def proposal_message(key: str, position: int, who: str, words: str,
                     stamp: datetime | list_exchange.TimeNotRecorded) -> list_exchange.FiledExchange:
    nate = list_exchange.Nate.USER
    return list_exchange.FiledExchange(
        list_exchange.Source.LIST, key, f"{key.partition('/')[0]}-{position}", list_exchange.Direction.ANSWER_TO_NATE,
        words, stamp, nate if who == "nate" else staff.StaffId(who),
        list_exchange.UNRECORDED_ANSWERER if who == "nate" else nate, list_exchange.QuestionWithoutAnswer.CLOSED)


class ProposalWriter(Protocol):
    def save_with_answer_recovery[T](self, save: Callable[[], T]) -> T: ...

    def save_proposal(self, keeper: staff.StaffId, identity: str,
                      change: Callable[[list_records.ListItem], list_records.ListItem]) -> None: ...

    def close(self, keeper: staff.StaffId, identity: str, words: str, *, source: str,
              proposal_change: Callable[[list_records.ListItem], list_records.ListItem]) -> list_records.ListItem: ...

    def reopen(self, keeper: staff.StaffId, identity: str, *, source: str) -> list_records.ListItem: ...


def list_writer() -> ProposalWriter:
    return cast(ProposalWriter, cast(object, import_module("scripts.production.the_list")))


def _detail_changes(before: new_records.ProposalDetails, after: new_records.ProposalDetails) -> set[str]:
    changed = {name for name in before["fields"].keys() | after["fields"].keys()
               if before["fields"].get(name) != after["fields"].get(name)}
    if before.get("waiting_why", "") != after.get("waiting_why", ""):
        changed.add("waiting_why")
    if "review_submission" in after and before.get("review_submission") != after["review_submission"]:
        changed.add("review_submission")
    return changed


def _save_text(path: Path, text: str, *, closing: str = "") -> None:
    row = list_row(path)
    report = _proposal_report(path, row.item)
    key = report.evidence_key
    original = list_issue(path, row.item)
    incoming = Issue(path, _view_fields(text))
    words = text.partition("\n---\n")[2]
    details = proposal_details(text)
    previous = cast(new_records.ProposalDetails, row.item.record_details[key])
    changes = _detail_changes(previous, details)
    additions = review_log(incoming)[len(review_log(original)):]

    def merge(item: list_records.ListItem) -> list_records.ListItem:
        current = cast(new_records.ProposalDetails, item.record_details[key])
        fields = current["fields"].copy()
        for name in previous["fields"].keys() | details["fields"].keys():
            if name in changes and original.fields.get(name) != incoming.fields.get(name):
                if name in details["fields"]:
                    fields[name] = details["fields"][name]
                else:
                    _ = fields.pop(name, None)
        saved = current.copy()
        saved["fields"] = fields
        if "review_submission" in details and "review_submission" in changes:
            saved["review_submission"] = details["review_submission"]
        if "waiting_why" in changes:
            saved["waiting_why"] = incoming.value("waiting_why")
        if "review_submission" in saved and review_mark(original) != review_mark(incoming):
            fields[REVIEW_MARK_FIELD] = incoming.fields.get(REVIEW_MARK_FIELD, [])
        history = list(item.filed_exchanges)
        for event in additions:
            position = next_proposal_position(key, history)
            history.append(proposal_message(key, position, event.who, event.words, event.time))
        if words != report.words:
            item = list_records.with_report(item, replace(_proposal_report(path, item), words=words))
        return replace(item, record_details={**item.record_details, key: saved}, filed_exchanges=tuple(history))

    if closing:
        _ = list_writer().close(row.keeper, row.item.id, closing, source="proposal", proposal_change=merge)
    else:
        list_writer().save_proposal(row.keeper, row.item.id, merge)


def write_issue(path: Path, text: str, *, preview: bool = False) -> None:
    if on_list(path):
        if not preview:
            _save_text(path, text)
        return
    header = issue_text_header(text)
    if not header.closing:
        raise Refusal(f"{path} has no complete frontmatter")
    fields = Issue(path, header.decoded_fields())
    identity = fields.value(NUMBER_FIELD)
    if not re.fullmatch(r"P[1-9][0-9]*", identity):
        _replace_issue(path, text, preview=preview)
        return
    owner = proposal_owner(fields, None if fields.value("review_submission") else "")
    if not owner:
        owner = _proposal_owner(path.parent, fields.value("proposed_by"))
    with proposal_numbers(existing_only=preview) as numbers, numbers.write(path, identity, owner, preview=preview):
        _replace_issue(path, text, preview=preview)


@admitted
def move_reply_proof(path: Path, *, run: reply_proofs.ProofMoveRun) -> int:
    with issue_lock(path, existing_only=run.dry_run):
        text = read_issue(path) if on_list(path) else record_store.read_note_for_proof_move(path)
        if isinstance(text, record_store.VanishedReviewNote):
            return 0
        issue = record_store.record_text_fields(path, text)
        removal = reply_proofs.prepare_note_removal(text, reply_proofs.ProofNoteLayout.PROPOSAL)
        if not removal.fields:
            return 0
        details = new_item_dialog.read_submission(removal.submission)
        identity = details.proof_identity(submission_identity(issue))
        if on_list(path):
            row = list_row(path)
            target = list_records.item_store(row.keeper).path(row.item.id)
            original = target.read_text()
            records = row.item.record_details.copy()
            key = _proposal_report(path, row.item).evidence_key
            updated = cast(new_records.ProposalDetails, records[key]).copy()
            cleaned = proposal_details(removal.content)
            if "review_submission" in cleaned:
                updated["review_submission"] = cleaned["review_submission"]
            records[key] = updated
            # The proof journal backs up and verifies the actual List file.
            line = "record_details: " + json.dumps(new_records.encode(records), ensure_ascii=False)
            expected = re.sub(r"^record_details: .*", lambda _: line, original, count=1, flags=re.MULTILINE)
            return run.apply(target, original, replace(removal, content=expected), [(identity, removal.proof)],
                             lambda _: write_issue(path, removal.content, preview=run.dry_run),
                             open_item=not review_is_done(issue))
        return run.apply(path, text, removal, [(identity, removal.proof)],
                         lambda changed: write_issue(path, changed, preview=run.dry_run),
                         open_item=not review_is_done(issue))


def _require_moved(path: Path, text: str) -> None:
    if "review_submission:" in text:
        issue = record_store.record_text_fields(path, text)
        raw = issue.value("review_submission")
        if raw and reply_proofs.has_legacy_submission(cast(dict[str, object], json.loads(raw))):
            raise Refusal("Move the reply proof before editing this note.")


def _replace_issue(path: Path, text: str, *, preview: bool = False) -> None:
    _require_moved(path, text)
    if preview:
        return
    temporary_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as temporary:
            temporary_name = temporary.name
            _ = temporary.write(text)
        os.replace(temporary_name, path)
        temporary_name = ""
    finally:
        if temporary_name:
            Path(temporary_name).unlink(missing_ok=True)


def _stars(name: str, value: str) -> str:
    """One to five stars, from a count or from the stars themselves."""
    count = int(value) if value.isdigit() else len(value) if value and value == STAR * len(value) else 0
    if not 1 <= count <= 5:
        raise Refusal(f"--{name} takes 1 to 5 (or one to five {STAR}), not {value!r}")
    return STAR * count


def _vault_date(today: date) -> str:
    return f"[[{today.isoformat()}]]"


def _clear_waiting_mark(text: str, path: Path) -> tuple[str, list[str]]:
    lines = text.split("\n")
    fields = header_fields(lines[1:_closing_fence(lines, path)], frozenset({REVIEW_MARK_FIELD}))
    if review_mark(Issue(path, fields)) != ReviewMark.WAITING:
        return text, []
    return remove_fields(text, (REVIEW_MARK_FIELD,), path)


@admitted
def edit(path: Path, fields: dict[str, str], today: date, *, check: Callable[[], object] | None = None) -> list[str]:
    """Set the fields and date_modified. Return the keys that changed."""
    save = partial(_edit, path, fields, today, check)
    if fields.get("status") == "closed" and on_list(path):
        return list_writer().save_with_answer_recovery(save)
    return save()


def _edit(path: Path, fields: dict[str, str], today: date, check: Callable[[], object] | None) -> list[str]:
    with issue_lock(path):
        if check is not None:
            _ = check()
        if on_list(path):
            row = list_row(path)
            text = read_issue(path)
            updates, _ = set_fields(text, fields, path)
            changes = _detail_changes(proposal_details(text), proposal_details(updates))
            saved = [name for name in fields if name in changes]
            closing = ""
            if fields.get("status") == "closed" and row.item.state is not list_records.ItemState.CLOSED:
                closing = "\n".join(fields[name] for name in ("reason", "as_built") if fields.get(name))
                closing = closing or "Closed the proposal."
                saved.append("status")
            elif fields.get("status") == "closed" and list_issue(path, row.item).value("status") == "open":
                updates, _ = remove_fields(updates, (OPEN_AT_CLOSE,), path)
                saved.append("status")
            if saved:
                _save_text(path, updates, closing=closing)
            return saved
        text = read_issue(path)
        text, removed = _clear_waiting_mark(text, path) if fields.get("stage") == IN_PROGRESS_STAGE else (text, [])
        text, changed = set_fields(text, {**fields, "date_modified": _vault_date(today)}, path)
        if removed or changed:
            write_issue(path, text)
        return [*removed, *changed]


@admitted
def reopen(path: Path, today: date) -> list[str]:
    """Remove the close fields and set status open. The answer stays, and an approved one is in progress."""
    with issue_lock(path):
        if on_list(path):
            row = list_row(path)
            opened = list_writer().reopen(row.keeper, row.item.id, source="proposal")
            return ["status"] if opened.state != row.item.state else []
        reopened = {"status": "open"}
        if isinstance(decision_answer(read_proposal(path)), ApprovedDecision):
            reopened["stage"] = IN_PROGRESS_STAGE
        text, removed = remove_fields(read_issue(path), CLOSE_FIELDS, path)
        text, changed = set_fields(text, reopened, path)
        if not removed and not changed:
            return []
        text, dates = set_fields(text, {"date_modified": _vault_date(today)}, path)
        write_issue(path, text)
        return [*removed, *changed, *dates]


USER = "user"
SHOWRUNNER = "showrunner"
APPROVERS = (USER, SHOWRUNNER)
# The fields approve sets; unapprove writes them empty, as filing does.
APPROVAL_FIELDS = ("unit", "approved_by", "approved_in")
REMOVED_FIELDS = ("showrunner", "plan")


def staff_reference(reference: str, kind: staff.Kind) -> staff.StaffRow:
    """Resolve an exact staff id or an unambiguous staff name."""
    record = staff.snapshot()
    row = record.by_id(staff.StaffId(reference)) or record.by_path(reference)
    if row is None:
        try:
            name = unit_names.name(reference) if kind == "unit" else reference
        except unit_names.BadName:
            raise Refusal(f"{reference}: no unique {kind} staff row") from None
        matches = [member for member in record.rows if member.kind == kind and member.name == name]
        row = matches[0] if len(matches) == 1 else None
    if row is None or row.kind != kind:
        raise Refusal(f"{reference}: no unique {kind} staff row")
    return row


def staff_name(identity: str, record: staff.StaffSnapshot | None = None) -> str:
    """Read the current name for a stored staff id; a caller with many ids gives one snapshot."""
    row = (staff.snapshot() if record is None else record).by_id(staff.StaffId(identity))
    return row.name if row is not None else f"unavailable staff {identity}"


def proposal_unit(issue: Issue) -> str:
    """Read the current unit name from the proposal's stored staff id."""
    identity = issue.value("unit")
    row = staff.snapshot().by_id(staff.StaffId(identity))
    return row.name if row is not None else ""


def calling_showrunner() -> str:
    """Read the calling showrunner's fixed staff id."""
    record = staff.snapshot()
    session = staff.caller_identity()
    row = record.by_current_session(session)
    if row is None or row.kind != "showrunner":
        raise Refusal("this session is no production's showrunner; approve and unapprove run in one")
    return row.id


def approver(issue: Issue) -> str:
    """Who approved: showrunner only when approved_by says so; an approval without the field is the user's."""
    return SHOWRUNNER if issue.value("approved_by") == SHOWRUNNER else USER


@admitted
def approve(path: Path, fields: dict[str, str], by: str, approved_in: str, today: date) -> list[str]:
    """Record the approval and stage active. A showrunner approval keeps the approver of a user one."""
    with issue_lock(path):
        return _approve(path, fields, by, approved_in, today)


@admitted
def approve_from_review(path: Path, unit: staff.StaffId, today: date,
                        words: tuple[str, ...], *, check: Callable[[], object] | None = None) -> None:
    """Save the user's approval and Review answer in one write."""
    with issue_lock(path):
        if check is not None:
            _ = check()
        members = staff.authority_snapshot()
        assignee = members.by_id(unit)
        if assignee is None or assignee not in staff.active(members, "unit"):
            raise Refusal("Choose a current showrunner or unit director.")
        parent = members.parent_of(assignee)
        if parent is None or parent not in staff.active(members, "showrunner"):
            raise Refusal("The selected unit director has no current parent showrunner.")
        issue = read_proposal(path)
        fields = {"unit": assignee.id, "approved_by": USER, "approved_in": parent.id}
        _ = _write_approval(issue, read_issue(path), fields, today, review_words=words)


@admitted
def approve_unanswered(path: Path, fields: dict[str, str], by: str, approved_in: str, today: date) -> list[str]:
    """Approve as approve does, only while no answer is recorded, read under the same lock as the write."""
    with issue_lock(path):
        if not isinstance(decision_answer(read_proposal(path)), UnansweredDecision):
            return []
        return _approve(path, fields, by, approved_in, today)


def _approve(path: Path, fields: dict[str, str], by: str, approved_in: str, today: date) -> list[str]:
    issue = read_proposal(path)
    kept = by == SHOWRUNNER and isinstance(decision_answer(issue), ApprovedDecision) and approver(issue) == USER
    actor = {} if kept else {"approved_by": by, "approved_in": staff_reference(approved_in, "showrunner").id}
    text = read_issue(path)
    unit = staff_reference(fields["unit"], "unit").id
    return _write_approval(issue, text, {"unit": unit, **actor}, today)


def _write_approval(issue: Issue, text: str, fields: dict[str, str], today: date, *,
                    review_words: tuple[str, ...] = ()) -> list[str]:
    """Write the approval under the caller's issue lock."""
    path = issue.path
    text, removed = remove_fields(text, REMOVED_FIELDS, path)
    text, unmarked = _clear_waiting_mark(text, path)
    removed.extend(unmarked)
    text, changed = set_fields(text, {**fields, "stage": IN_PROGRESS_STAGE, "date_modified": _vault_date(today)}, path)
    if review_words:
        before = events = review_log(issue)
        for words in review_words:
            events = review_events.append(events, ReviewLog(datetime.now(timezone.utc), "nate", words))
        if events != before:
            text = _with_review_log(text, path, events)
            changed.append(REVIEW_LOG_FIELD)
        text, marked = set_fields(text, {REVIEW_MARK_FIELD: ReviewMark.DONE.value}, path)
        changed.extend(marked)
    if removed or changed:
        write_issue(path, text)
    return [*removed, *changed]


@admitted
def unapprove(path: Path, approved_in: str, today: date, *, dry_run: bool) -> list[str]:
    """Set a proposal a showrunner approved in `approved_in` back to waiting for approval.

    A dry run refuses the same issues and writes nothing.
    """
    with issue_lock(path):
        original = read_issue(path)
        issue = Issue(path, _view_fields(original))
        if issue.value("status") != "open" or PROPOSAL_TAG not in issue.fields.get("tags", []):
            raise Refusal(f"{path}: not an open proposal")
        if not isinstance(decision_answer(issue), ApprovedDecision):
            raise Refusal(f"{path}: no approval is recorded")
        if approver(issue) == USER:
            raise Refusal(f"{path}: the user approved it; only the user's decline undoes it")
        if issue.value("approved_in") != approved_in:
            raise Refusal(f"{path}: approved in {issue.value('approved_in') or 'no showrunner'}, not in {approved_in}")
        if on_list(path):
            text, changed = remove_fields(original, APPROVAL_FIELDS, path)
            if not dry_run:
                write_issue(path, text)
            return changed
        text, changed = set_fields(original, {**dict.fromkeys(APPROVAL_FIELDS, ""), "stage": "backlog",
                                                 "date_modified": _vault_date(today)}, path)
        if not dry_run:
            write_issue(path, text)
        return changed


REVIEW_FIELDS = ("review_urgency", "review_due", "review_marked")


@admitted
def set_urgency(path: Path, level: urgency.Urgency, today: date) -> list[str]:
    """Store the proposal's level for the user's review; normal stores nothing."""
    with issue_lock(path):
        original = read_issue(path)
        text, removed = remove_fields(original, REVIEW_FIELDS, path)
        text, changed = set_fields(text, urgency.fields(level, "review_"), path)
        if text == original:
            return []
        text, dates = set_fields(text, {"date_modified": _vault_date(today)}, path)
        write_issue(path, text)
        return [*dict.fromkeys([*removed, *changed]), *dates]


def fields_for(args: argparse.Namespace, today: date) -> dict[str, str]:
    verb = cast(str, args.verb)
    if verb == "start":
        return {"stage": IN_PROGRESS_STAGE}
    if verb == "close":
        detail = {"as_built": cast(str, args.as_built)} if cast(str | None, args.as_built) else {"reason": cast(str, args.reason)}
        return {**detail, "status": "closed", "date_closed": _vault_date(today)}
    goal = cast(str, args.goal)
    if GOAL.match(goal) is None:
        raise Refusal(f"--goal takes a goal like '1 - Ship Hana', not {goal!r}")
    return {
        "backlog_goal": goal,
        **{f"backlog_{name}": _stars(name, cast(str, getattr(args, name))) for name in (
            "alignment", "impact", "urgency", "effort",
        )},
    }


GENERATED_START = "<!-- style-decision:start -->"
GENERATED_END = "<!-- style-decision:end -->"


def decision_body(body: str) -> str:
    return GENERATED_START + "\n" + body.rstrip() + "\n" + GENERATED_END + "\n"


@dataclass(frozen=True)
class UnansweredDecision:
    """The user has not answered this decision."""


@dataclass(frozen=True)
class ApprovedDecision:
    unit: str


@dataclass(frozen=True)
class DeclinedDecision:
    words: str


def decision_answer(issue: Issue) -> UnansweredDecision | ApprovedDecision | DeclinedDecision:
    if issue.value("style_answer") == "declined":
        return DeclinedDecision(issue.value("style_answer_words"))
    if issue.value("unit"):
        return ApprovedDecision(issue.value("unit"))
    return UnansweredDecision()


IN_PROGRESS_STAGE = "active"


@dataclass(frozen=True)
class AwaitingApproval:
    """An open proposal the user has not approved: no approval is recorded and its stage is not active."""


@dataclass(frozen=True)
class InProgress:
    """An open proposal approved for implementation, or started, and not yet built."""


ProposalProgress = AwaitingApproval | InProgress


def proposal_progress(issue: Issue) -> ProposalProgress:
    """In progress when the approval is recorded, or when no answer is recorded and the stage is active."""
    match decision_answer(issue):
        case ApprovedDecision():
            return InProgress()
        case UnansweredDecision() if issue.value("stage") == IN_PROGRESS_STAGE:
            return InProgress()
        case _:
            return AwaitingApproval()


def review_is_done(issue: Issue) -> bool:
    """Use the same closed states as the Review page."""
    return (issue.value("status") != "open" or isinstance(proposal_progress(issue), InProgress)
            or isinstance(decision_answer(issue), DeclinedDecision) or review_mark(issue) == ReviewMark.DONE)


def _approved_at_backlog(issue: Issue) -> bool:
    """An open proposal whose approval is recorded and whose stage is still the one it was filed at."""
    return (issue.value("status") == "open" and PROPOSAL_TAG in issue.fields.get("tags", [])
            and isinstance(decision_answer(issue), ApprovedDecision) and issue.value("stage") == "backlog")


@dataclass(frozen=True)
class Moved:
    """The issue's stage is now active, or would be on a dry run."""
    path: Path


@dataclass(frozen=True)
class LeftAlone:
    """Another writer changed the issue after the folder read, and it no longer qualifies."""
    path: Path


@dataclass(frozen=True)
class MoveRefused:
    """The issue file cannot be edited. The run goes on with the other issues."""
    path: Path
    reason: str


MoveOutcome = Moved | LeftAlone | MoveRefused


@admitted
def _move_one(path: Path, today: date, *, dry_run: bool) -> MoveOutcome:
    """Set stage active on the issue when it still qualifies under the lock.

    A dry run makes the same change, so it refuses the same files, and does not write it.
    """
    with issue_lock(path):
        if not _approved_at_backlog(read_proposal(path)):
            return LeftAlone(path)
        try:
            original = read_issue(path)
            _ = _closing_fence(record_store.lines_with_endings(original), path, strict=True)
            text, _ = _clear_waiting_mark(original, path)
            text, _ = set_fields(text, {"stage": IN_PROGRESS_STAGE, "date_modified": _vault_date(today)}, path)
            write_issue(path, text, preview=dry_run)
        except (ValueError, OSError, UnicodeError) as error:
            return MoveRefused(path, str(error))
        return Moved(path)


def move_approved(folder: Path, today: date, *, dry_run: bool) -> Iterator[MoveOutcome]:
    """Move each open proposal in the folder whose approval is recorded and whose stage is backlog to stage active.

    Gives each outcome as it is written, or as it would be on a dry run. A second run moves none.
    """
    if moved():
        return
    if not folder.is_dir():
        raise Refusal(f"{folder} is not a folder")
    for issue in proposal_store_issues(folder):
        if PROPOSAL_TAG in issue.fields.get("tags", []) and _approved_at_backlog(issue):
            yield _move_one(issue.path, today, dry_run=dry_run)


@admitted
def area_style(folder: Path, today: date, *, dry_run: bool) -> Iterator[Path]:
    """Set the style area on current and legacy style issues with no area or the unfiled area."""
    if moved():
        return
    if not folder.is_dir():
        raise Refusal(f"{folder} is not a folder")
    for issue in proposal_store_issues(folder):
        path = issue.path
        with issue_lock(path):
            fields = frontmatter(path)
            if not ({"style_rule", "style_rules"} & fields.keys()):
                continue
            text = read_issue(path)
            lines = record_store.lines_with_endings(text)
            span = _key_span(lines, _closing_fence(lines, path), "area")
            if span is not None and re.fullmatch(
                r"area:\s*(?:\"\[\[unfiled\]\]\"|'\[\[unfiled\]\]'|\[\[unfiled\]\])\s*",
                lines[span[0]],
            ) is None:
                continue
            if span is None:
                text, _ = set_fields(text, {"area": f"[[{STYLE_AREA}]]"}, path)
            else:
                start = span[0]
                newline = lines[start][len(lines[start].rstrip("\r\n")):] or "\n"
                lines[start] = _value_line("area", f"[[{STYLE_AREA}]]")[:-1] + newline
                text = "".join(lines)
            text, _ = set_fields(text, {"date_modified": _vault_date(today)}, path)
            if not dry_run:
                write_issue(path, text)
        yield path


def generated_span(text: str, path: Path) -> tuple[int, int]:
    start, end = text.find(GENERATED_START), text.find(GENERATED_END)
    if start < 0 or end < start:
        raise Refusal(f"{path}: missing generated decision body")
    return start, end + len(GENERATED_END)


def require_generated_body(path: Path) -> None:
    """Refuse a decision that a refresh cannot write."""
    _ = generated_span(read_proposal(path).value("body") if new_records.list_path(path) else read_issue(path), path)


@admitted
def refresh_decision(path: Path, count: int, body: str, ranking: str, today: date) -> list[str]:
    """Replace the generated body and style_count, and the ranking while the decision is unanswered.

    Write the file only when its bytes change.
    """
    if count < 0:
        raise Refusal("refresh requires a nonnegative count")
    with issue_lock(path):
        text = read_issue(path)
        start, end = generated_span(text, path)
        head = text[:start]
        if isinstance(decision_answer(read_proposal(path)), UnansweredDecision):
            head = PROPOSED_RANKING.sub(lambda _: f"Proposed ranking: {ranking}", head, count=1)
        updated = head + decision_body(body).rstrip("\n") + text[end:]
        updated, changed = set_fields(updated, {"style_count": str(count)}, path)
        if updated == text:
            return []
        updated, dates = set_fields(updated, {"date_modified": _vault_date(today)}, path)
        write_issue(path, updated)
        return ["body", *changed, *dates]


@admitted
def fill_ranking(path: Path, ranking: str) -> bool:
    """Fill an empty Proposed ranking line. Write the file only when its bytes change; True when it does."""
    with issue_lock(path):
        text = read_issue(path)
        updated = EMPTY_RANKING.sub(lambda _: f"Proposed ranking: {ranking}", text, count=1)
        if updated == text:
            return False
        write_issue(path, updated)
        return True


def _same_decision(path: Path, keys: Mapping[str, str], stores: DecisionStores, *,
                   strict: bool, local: bool = True) -> bool:
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return False
    except OSError:
        if strict:
            raise
        return False
    if not stat.S_ISREG(mode):
        return False
    fields = record_store.read_header(path, keys=frozenset(keys) | {"production_id", "proposed_by"}, strict=strict)
    issue = Issue(path, fields)
    return all(issue.value(key) == value for key, value in keys.items()) and stores.owns(issue, local=local)


def _existing_decision(path: Path, keys: Mapping[str, str], records: Iterable[Path],
                       roots: tuple[Path, ...], stores: DecisionStores, *, strict: bool) -> Path | None:
    if moved():
        matches = (saved for saved, _ in list_proposals()
                   if all(saved.value(name) == value for name, value in keys.items())
                   and stores.owns_decision(saved))
        selected = max(matches, key=lambda saved: isinstance(decision_answer(saved), DeclinedDecision), default=None)
        return selected.path if selected else None
    seen: set[Path] = set()
    for candidate in chain((path,), records):
        seen.add(candidate)
        if _same_decision(candidate, keys, stores, strict=strict):
            return candidate
    return next((candidate for candidate in stores.former_paths(roots, strict=strict) if candidate not in seen
                 and _same_decision(candidate, keys, stores, strict=strict, local=False)), None)


@dataclass(frozen=True)
class DecisionNotFiled:
    requested: Path


def decision_file(path: Path, *, rule: str, crate: str, rule_blob: str, owner: staff.StaffId | None = None) -> Path | DecisionNotFiled:
    """Find the decision by its key, even if another proposal uses the requested filename."""
    keys = {"style_rule": rule, "style_crate": crate, "style_rule_blob": rule_blob}
    members = staff.snapshot()
    owner = _proposal_owner(path.parent, "", members) if owner is None else owner
    roots = () if moved() else _proposal_folders(path.parent, owner, members=members)
    stores = DecisionStores(owner, members, strict=False)
    return (_existing_decision(path, keys, record_store.stored_paths(roots), roots, stores, strict=False)
            or DecisionNotFiled(path))


@admitted
def ensure_decision_list_report(path: Path, folder: Path, *, owner: staff.StaffId | None) -> None:
    """Confirm the List row for a decision found in the production's folders."""
    if on_list(path):
        _ = read_proposal(path)
        return
    members = staff.snapshot()
    if owner is None:
        owner = staff.StaffId(read_proposal(path).value("production_id")) or _proposal_owner(folder, "", members)
    _file_list_report(path, members, owner)


class DecisionReportTiming(Enum):
    ON_CREATION = "file the List report during creation"
    AFTER_STYLE_UPDATE = "let the style command file the List report after the state update"


@admitted
def create(path: Path, project: str, short: str, proposed_by: str, tags: list[str],
           rule: str, crate: str, rule_blob: str, count: int, body: str, template: Path,
           today: date, proposed_ranking: str = "", rule_urls: tuple[str, ...] = (), *,
           initial_fields: Mapping[str, str], filed_at: Callable[[Path], None] = lambda _path: None,
           result_file: Path | None = None, owner: staff.StaffId | None = None,
           report_timing: DecisionReportTiming = DecisionReportTiming.ON_CREATION) -> bool:
    """Create a decision once, identified by its rule, crate and rule text."""
    keys = {"style_rule": rule, "style_crate": crate, "style_rule_blob": rule_blob}
    if not all(keys.values()) or count < 1:
        raise Refusal("create requires a rule, crate, rule blob and positive count")
    inherited = dict(initial_fields)
    if any(key not in INHERITED_FIELDS for key in inherited):
        raise Refusal("invalid inherited fields: " + ", ".join(sorted(set(inherited) - INHERITED_FIELDS)))
    identities: tuple[tuple[str, staff.Kind], ...] = (("unit", "unit"), ("approved_in", "showrunner"))
    for key, kind in identities:
        if inherited.get(key):
            inherited[key] = staff_reference(inherited[key], kind).id
    if result_file is not None and (result_file.exists() or result_file.is_symlink()):
        raise FileExistsError(f"The result file already exists: {result_file}")
    on_list = moved()
    with (record_store.list_destination_lock() if on_list else _folder_lock(path.parent)), ExitStack() as allocation:
        numbers = None if on_list else allocation.enter_context(proposal_numbers())
        members = staff.snapshot()
        decision_owner = _proposal_owner(path.parent, proposed_by, members, strict=True) if owner is None else owner
        if owner is not None:
            production = members.by_id(owner)
            if production is None or production.kind not in ("showrunner", "producer"):
                raise Refusal(f"{owner}: no production staff row")

        @contextmanager
        def publish_result(destination: Path) -> Generator[None]:
            with _creation_result(result_file, destination):
                yield
                if not on_list and report_timing is DecisionReportTiming.ON_CREATION:
                    _file_list_report(destination, members, decision_owner)

        folders = () if on_list else _proposal_folders(path.parent, decision_owner, strict=True, members=members,
                                                       require_existing_document=True)
        records = () if on_list else tuple(record_store.stored_paths(folders, strict=True))
        stores = DecisionStores(decision_owner, members, strict=True)
        if (existing := _existing_decision(path, keys, records, folders, stores, strict=True)) is not None:
            allocation.close()
            with publish_result(existing):
                pass
            filed_at(existing)
            return False
        draft = _decision_text(path, template, project, short, proposed_by, tags, keys, count, body, today,
                               proposed_ranking, rule_urls, inherited)
        if numbers is None:
            header = issue_text_header(draft)
            words = draft[len(header.opening) + sum(map(len, header.lines)) + len(header.closing):]
            approved = header.decoded_fields().get("stage") == [IN_PROGRESS_STAGE]
            saved = NewProposal(decision_owner, " ".join(path.stem.split()), words, proposal_details(draft),
                                list_records.ItemType.ENHANCEMENT, result_file=result_file, approved=approved).file()
            filed_at(saved.path)
            return True
        names = {record.name for record in records}
        identity = numbers.next_id(*folders, covered_owner=decision_owner)
        while True:
            destination = _free_proposal_path(path, identity, names)
            text, _ = set_fields(draft, {NUMBER_FIELD: identity, "production_id": decision_owner}, destination)
            try:
                with publish_result(destination):
                    with numbers.write(destination, identity, decision_owner, new_record=True):
                        record_store.create_record_text(destination, text)
                    allocation.close()
            except record_store.OccupiedRecordPath:
                if _same_decision(destination, keys, stores, strict=True):
                    allocation.close()
                    with publish_result(destination):
                        pass
                    filed_at(destination)
                    return False
                names.add(destination.name)
                identity = numbers.next_id_after_collision(identity, destination)
                continue
            filed_at(destination)
            return True


@contextmanager
def _creation_result(result_file: Path | None, destination: Path) -> Generator[None]:
    """Publish the result path before the record and restore the result on failure."""
    if result_file is None:
        yield
        return
    if result_file.resolve() == destination.resolve():
        raise Refusal("The result file must differ from the Proposal file.")
    with atomic_file.prepared_replacement(result_file, str(destination).encode("utf-8"), mode=0o600) as temporary:
        os.link(temporary, result_file)
    try:
        atomic_file.sync_folder(result_file.parent)
        yield
    except Exception:
        result_file.unlink()
        atomic_file.sync_folder(result_file.parent)
        raise


def _decision_text(path: Path, template: Path, project: str, short: str, proposed_by: str, tags: list[str],
                   keys: dict[str, str], count: int, body: str, today: date, proposed_ranking: str,
                   rule_urls: tuple[str, ...], inherited: dict[str, str]) -> str:
    """Validate the template and render the decision before numbering it."""
    text = template.expanduser().read_text(encoding="utf-8")
    try:
        proposer = staff_reference(proposed_by, "showrunner")
    except Refusal:
        proposer = staff_reference(proposed_by, "unit")
    values = {
        "AREA": STYLE_AREA, "PROJECT": project, "SHORT": short,
        "PROPOSED_BY": proposer.id,
        "DATE": today.isoformat(), "CATEGORY": "refactor", "DEPENDS_ON": "[]",
    }
    text = re.sub(r"\{\{([A-Z_]+)\}\}", lambda match: values.get(match[1], ""), text)
    lists = {"tags": list(dict.fromkeys(["issue", "proposal", *tags]))}
    if rule_urls:
        lists["style_rules"] = sorted(set(rule_urls))
    text, _ = set_list_fields(text, lists, path)
    # An inherited approval starts in progress, by the rule decision_answer reads.
    approved = isinstance(decision_answer(Issue(path, {key: [value] for key, value in inherited.items()})), ApprovedDecision)
    stage = {"stage": IN_PROGRESS_STAGE} if approved else {}
    text, _ = set_fields(text, {"status": "open", "stage": "backlog", **inherited, **stage, **keys,
                                "style_count": str(count)}, path)
    text, _ = remove_fields(text, REMOVED_FIELDS, path)
    return text.rstrip() + f"\n\nProposed ranking: {proposed_ranking}\n\n" + decision_body(body)


def _initial_fields(raw: str) -> dict[str, str]:
    decoded = cast(object, json.loads(raw))
    if not isinstance(decoded, dict):
        raise Refusal("--initial-fields takes a JSON object of text fields")
    fields: dict[str, str] = {}
    for key, value in cast(dict[str, object], decoded).items():
        if not isinstance(value, str):
            raise Refusal(f"--initial-fields: {key} is not text")
        fields[key] = value
    return fields


def _main_move_approved(folder: Path, today: date, *, dry_run: bool) -> int:
    moved = 0
    refused = False
    try:
        for outcome in move_approved(folder, today, dry_run=dry_run):
            match outcome:
                case Moved(path=path):
                    moved += 1
                    print(f"move-approved {path.name}: stage {IN_PROGRESS_STAGE}", flush=True)
                case MoveRefused(path=path, reason=reason):
                    refused = True
                    print(f"move-approved {path.name}: refused {reason}", flush=True)
                case LeftAlone():
                    pass
    except (ValueError, OSError, UnicodeError) as error:
        print(f"proposal_issue: {error}", file=sys.stderr)
        return 2
    print(f"move-approved: {moved} moved")
    return 2 if refused else 0


@admitted
def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    verbs = parser.add_subparsers(dest="verb", required=True)
    approving = verbs.add_parser("approve", help="record the approval; stage active (in progress)")
    _ = approving.add_argument("--by", required=True, choices=APPROVERS,
                             help="user when the user approved, showrunner when a showrunner approved without the user")
    _ = approving.add_argument("--unit", required=True, help="the unit, as its staff row names it")
    unapproving = verbs.add_parser("unapprove", help="set an approved proposal back to waiting for approval")
    _ = unapproving.add_argument("--dry-run", action="store_true", help="print the change and write nothing")
    _ = verbs.add_parser("start", help="stage active")
    close = verbs.add_parser("close", help="set as_built and close")
    closure = close.add_mutually_exclusive_group(required=True)
    _ = closure.add_argument("--as-built", help="the as-built doc")
    _ = closure.add_argument("--reason", help="why the issue is closed")
    creation = verbs.add_parser("create", help="create a proposal from held findings")
    _ = creation.add_argument("issue", type=Path)
    for name in ("project", "short", "proposed-by", "rule", "crate", "rule-blob"):
        _ = creation.add_argument(f"--{name}", required=True)
    _ = creation.add_argument("--production", type=staff.StaffId, help="the staff id of the production that owns the decision")
    _ = creation.add_argument("--count", type=int, required=True)
    _ = creation.add_argument("--extra-tags", nargs="+", default=[])
    _ = creation.add_argument("--proposed-ranking", default="")
    _ = creation.add_argument("--rules", default="")
    _ = creation.add_argument("--initial-fields", default="{}")
    text = creation.add_mutually_exclusive_group(required=True)
    _ = text.add_argument("--body-file", type=Path)
    _ = text.add_argument("--body", help=f"the text itself, because {staff.OWNER_MACHINE} cannot read a file of the Mac")
    _ = creation.add_argument("--filed-path-file", type=Path, help="write the actual proposal path to this file")
    _ = creation.add_argument("--report-after-style-update", action="store_true", help=argparse.SUPPRESS)
    _ = creation.add_argument("--template", type=Path, default=Path.home() / "rust/hanadocs/.claude/templates/issue.yaml")
    reopening = verbs.add_parser("reopen", help="reopen a built decision, keeping its answer")
    moving = verbs.add_parser("move-approved", help="move each open approved proposal at backlog to stage active")
    _ = moving.add_argument("folder", type=Path)
    _ = moving.add_argument("--dry-run", action="store_true", help="print the moves and write nothing")
    styling = verbs.add_parser("area-style", help="set the area on unfiled current and legacy style issues")
    _ = styling.add_argument("folder", type=Path)
    _ = styling.add_argument("--dry-run", action="store_true", help="print the changes and write nothing")
    answer = verbs.add_parser("decline-answer", help="store a decision's declined answer")
    _ = answer.add_argument("--words", required=True)
    linking = verbs.add_parser("rules", help="set the rule links")
    _ = linking.add_argument("--rules", required=True)
    refreshing = verbs.add_parser("refresh", help="set the generated text and the count of a decision")
    _ = refreshing.add_argument("--count", type=int, required=True)
    _ = refreshing.add_argument("--body", required=True)
    _ = refreshing.add_argument("--proposed-ranking", required=True)
    ruled = verbs.add_parser("approve-unanswered", help="approve a decision that has no answer yet")
    _ = ruled.add_argument("--unit", required=True)
    _ = ruled.add_argument("--by", required=True, choices=APPROVERS)
    _ = ruled.add_argument("--approved-in", required=True)
    filling = verbs.add_parser("fill-ranking", help="fill an empty proposed ranking")
    _ = filling.add_argument("--proposed-ranking", required=True)
    reporting = verbs.add_parser("list-report", help="confirm the List item of a decision")
    _ = reporting.add_argument("--folder", type=Path, required=True)
    _ = reporting.add_argument("--production", type=staff.StaffId)
    ranking = verbs.add_parser("urgency", help="set where it goes among the proposals waiting for the user")
    _ = ranking.add_argument("--level", required=True, choices=urgency.LEVELS)
    _ = ranking.add_argument("--due", default="", help="ISO date or time; only with soon")
    important = verbs.add_parser("mark-important", help="the user called it important: it goes first")
    stars = verbs.add_parser("stars", help="set the five ranking values")
    numbering = verbs.add_parser("number", help="give each proposal without one its P number")
    _ = numbering.add_argument("issues", type=Path, nargs="+")
    _ = numbering.add_argument("--draft-file", type=Path, help="review and publish this draft at the given issue path")
    _ = stars.add_argument("--goal", required=True, help="e.g. '1 - Ship Hana'")
    for name in ("alignment", "impact", "urgency", "effort"):
        _ = stars.add_argument(f"--{name}", required=True, help="1 to 5")
    for verb in (approving, unapproving, verbs.choices["start"], close, stars, linking, reopening, answer, ranking, important,
                 refreshing, ruled, filling, reporting):
        _ = verb.add_argument("issue", type=Path)
    args = parser.parse_args(argv)
    verb = cast(str, args.verb)
    today = datetime.now(user_zone()).date()
    if verb == "number":
        try:
            paths = [path.expanduser() for path in cast(list[Path], args.issues)]
            draft = cast(Path | None, args.draft_file)
            if draft is None:
                print("\n".join(number(paths, today)))
            else:
                if len(paths) != 1:
                    raise Refusal("--draft-file needs one destination.")
                print(publish_numbered_draft(paths[0], draft.expanduser(), today))
        except (ValueError, OSError, UnicodeError) as error:
            print(f"proposal_issue: {error}", file=sys.stderr)
            return 2
        return 0
    if verb == "move-approved":
        return _main_move_approved(cast(Path, args.folder).expanduser(), today, dry_run=cast(bool, args.dry_run))
    if verb == "area-style":
        try:
            for changed_path in area_style(cast(Path, args.folder).expanduser(), today, dry_run=cast(bool, args.dry_run)):
                print(f"area-style {changed_path.name}: area [[{STYLE_AREA}]]", flush=True)
        except (ValueError, OSError, UnicodeError) as error:
            print(f"proposal_issue: {error}", file=sys.stderr)
            return 2
        return 0
    # A plan's Issues line writes `~/rust/hanadocs/issues/<name>.md`, quoted since names hold spaces.
    path = cast(Path, args.issue).expanduser()
    try:
        if verb == "create":
            locations: list[Path] = []
            body_file = cast(Path | None, args.body_file)
            report_timing = (DecisionReportTiming.AFTER_STYLE_UPDATE if cast(bool, args.report_after_style_update)
                             else DecisionReportTiming.ON_CREATION)
            created = create(path, cast(str, args.project), cast(str, args.short), cast(str, args.proposed_by),
                             cast(list[str], args.extra_tags), cast(str, args.rule), cast(str, args.crate),
                             cast(str, args.rule_blob), cast(int, args.count),
                             cast(str, args.body) if body_file is None else body_file.read_text(), cast(Path, args.template), today,
                             cast(str, args.proposed_ranking),
                             tuple(url for url in cast(str, args.rules).split(",") if url),
                             initial_fields=_initial_fields(cast(str, args.initial_fields)), filed_at=locations.append,
                             result_file=cast(Path | None, args.filed_path_file), owner=cast(staff.StaffId | None, args.production),
                             report_timing=report_timing)
            actual, = locations
            print(f"create {actual.name}: {'created' if created else 'unchanged'}")
            return 0
        if verb == "reopen":
            changed = reopen(path, today)
        elif verb == "refresh":
            changed = refresh_decision(path, cast(int, args.count), cast(str, args.body), cast(str, args.proposed_ranking), today)
        elif verb == "approve-unanswered":
            changed = approve_unanswered(path, {"unit": cast(str, args.unit)}, cast(str, args.by),
                                         cast(str, args.approved_in), today)
        elif verb == "fill-ranking":
            changed = ["the ranking"] if fill_ranking(path, cast(str, args.proposed_ranking)) else []
        elif verb == "list-report":
            ensure_decision_list_report(path, cast(Path, args.folder).expanduser(),
                                        owner=cast(staff.StaffId | None, args.production))
            changed = []
        elif verb == "approve":
            changed = approve(path, {"unit": cast(str, args.unit)},
                              cast(str, args.by), calling_showrunner(), today)
        elif verb == "unapprove":
            changed = unapprove(path, calling_showrunner(), today, dry_run=cast(bool, args.dry_run))
        elif verb == "decline-answer":
            changed = edit(path, {"style_answer": "declined", "style_answer_words": cast(str, args.words)}, today)
        elif verb in ("urgency", "mark-important"):
            now = datetime.now(user_zone()).replace(tzinfo=None)
            level = (urgency.mark(now) if verb == "mark-important" or cast(str, args.level) == urgency.USER
                     else urgency.read(cast(str, args.level), cast(str, args.due)))
            changed = set_urgency(path, level, today)
        elif verb == "rules":
            changed = edit_rules(path, [url for url in cast(str, args.rules).split(",") if url], today)
        else:
            changed = edit(path, fields_for(args, today), today)
    except (ValueError, OSError, UnicodeError) as error:
        print(f"proposal_issue: {error}", file=sys.stderr)
        return 2
    if verb == "start" and on_list(path):
        print(f"{verb} {path.name}: The List item stays {proposal_item(path).state.value}.")
        return 0
    print(f"{verb} {path.name}: set {', '.join(changed)}" if changed else f"{verb} {path.name}: unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(staff.record_command(__file__, sys.argv[1:], main))
