"""Route changes through staff identities for the page, the status line, and /next."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from functools import cached_property
from pathlib import Path
from typing import cast

from scripts.agents import remote
from scripts.lib import conf, peer_reach
from scripts.production import delivery_state, duty_alert, record_store, staff, unrouted_alert
from scripts.production.development_roles import base_kind
from scripts.production.issues import source_paths
from scripts.production.production_doc import Refusal, production_field

PREFIX = "change-review - "
PRODUCER = "Producer"
DELIVERY_PREFIX = ".review-link-delivery-"
CONSOLE_FOLDER = "console"
SEEN_NAME = ".review-link-seen.json"
SEEN_LOCK = ".review-link-seen.lock"
UNROUTED_FOLDER = ".review-link-unrouted"


def routing_setting(file: str, key: str, *, sources: list[Path] | None = None) -> str:
    """Read a routing setting. A collector rejects recovery from an unreadable or invalid source."""
    if sources is not None:
        sources.append(conf.path(file))
    settings = conf.read(file)
    if sources is None:
        return settings.text(key)
    result = settings.origin(key, str)
    if isinstance(result, conf.UsableLiveValue):
        return result.value
    if isinstance(result, conf.RecoveredValue) and not settings.source.exists():
        return result.value
    raise ValueError(result.reason)


def configured_lists_directory(*, sources: list[Path] | None = None) -> Path:
    return Path(routing_setting("change_review", "lists_directory", sources=sources)).expanduser()


def lists_directory(*, sources: list[Path] | None = None) -> Path:
    override = os.environ.get("CHANGE_REVIEW_DIR")
    if override:
        return Path(override)
    return configured_lists_directory() if sources is None else configured_lists_directory(sources=sources)


def lists_directory_if_configured() -> Path | None:
    """Read the list folder only when the installation configures one."""
    if override := os.environ.get("CHANGE_REVIEW_DIR"):
        return Path(override)
    settings = conf.read("change_review")
    if not settings.source.exists():
        return None
    folder = settings.value("lists_directory", str, default="", allow_blank=True)
    return Path(folder).expanduser() if folder else None


def _is_real_list(review_list: Path, configured_folder: Path) -> bool:
    return review_list.resolve().parent == configured_folder


@dataclass(frozen=True)
class StaffRoutedChange:
    unit_id: staff.StaffId
    showrunner_id: staff.StaffId
    tab: str

    @property
    def showrunner_recipients(self) -> tuple[staff.StaffId, ...]:
        return (self.showrunner_id,)


@dataclass(frozen=True)
class MissingShowrunner:
    name: str


@dataclass(frozen=True)
class ShowrunnerOwnChange:
    showrunner_id: staff.StaffId | MissingShowrunner
    tab: str

    @property
    def showrunner_recipients(self) -> tuple[staff.StaffId, ...]:
        return (self.showrunner_id,) if isinstance(self.showrunner_id, str) else ()


@dataclass(frozen=True)
class ProducerOwnChange(ShowrunnerOwnChange):
    """The producer receives the change through the list's production document."""


@dataclass(frozen=True)
class UnroutedChange:
    note: str
    tab: str = "unrouted"

    @property
    def showrunner_recipients(self) -> tuple[staff.StaffId, ...]:
        return ()


@dataclass(frozen=True)
class ProducerWithoutSession(UnroutedChange):
    """The producer exists, but no session can receive its messages."""


ChangeOwner = StaffRoutedChange | ShowrunnerOwnChange | UnroutedChange


def producer_row(record: staff.StaffSnapshot, identity: staff.StaffId) -> staff.StaffRow | UnroutedChange:
    """Find the staff member that a Producer cell names.

    An old row with a removed worktree still gives its parent.
    """
    producer = record.by_id(identity)
    if producer is None:
        return UnroutedChange(f"No staff record for {identity}")
    if base_kind(producer.kind) not in ("producer", "showrunner", "unit"):
        return UnroutedChange(f"Staff member {identity} cannot own a change")
    return producer


def _route_producer(record: staff.StaffSnapshot, identity: staff.StaffId) -> ChangeOwner:
    producer = producer_row(record, identity)
    if isinstance(producer, UnroutedChange):
        return producer
    if base_kind(producer.kind) == "producer":
        owner = staff.resolve_owner(record, identity)
        if (not isinstance(owner, (staff.LegacyOwner, staff.StaffOwner)) or not producer.current_session
                or isinstance(producer.exited, staff.Exited)):
            return ProducerWithoutSession(f"No current session for producer {identity}")
        return ProducerOwnChange(producer.id, producer.name)
    if base_kind(producer.kind) == "showrunner":
        return ShowrunnerOwnChange(producer.id, producer.name)
    parent = producer
    seen: set[staff.StaffId] = set()
    while base_kind(parent.kind) != "showrunner" and isinstance(parent.parent, staff.ReportsTo) and parent.id not in seen:
        seen.add(parent.id)
        ancestor = record.by_id(parent.parent.id)
        if ancestor is None:
            break
        parent = ancestor
    if base_kind(parent.kind) != "showrunner":
        return UnroutedChange(f"No staff showrunner for {producer.name}")
    return StaffRoutedChange(producer.id, parent.id, parent.name)


@dataclass(frozen=True)
class UnavailableProduction:
    review_list: Path
    reason: str = "The production document is not available. This change cannot accept an answer."


@dataclass(frozen=True)
class ChangeAssignment:
    """The current staff owner and production document for one review row."""

    owner: ChangeOwner
    production: Path | UnavailableProduction


def _list_document_paths(text: str) -> list[Path]:
    front = text.split("---", 2)
    if len(front) != 3:
        return []
    documents: list[Path] = []
    productions = False
    for line in front[1].splitlines():
        if line and not line[0].isspace():
            productions = line.strip() == "productions" + ":"
        if productions and (match := re.match(r"\s+-\s+(.+)$", line)):
            path = Path(match[1].strip('"\'')).expanduser()
            if path.is_absolute():
                documents.append(path)
    return documents


def list_documents(text: str) -> list[Path]:
    return [path for path in _list_document_paths(text) if path.is_file()]


def production_documents(initial: dict[str, Path], lists: Iterable[tuple[str, str]]) -> dict[str, Path]:
    """Add each list's production references without replacing initial documents."""
    documents = dict(initial)
    for owner, text in lists:
        if owner not in documents:
            document = next((path for path in _list_document_paths(text) if path.is_file()), None)
            if document is not None:
                documents[owner] = document
    return documents


class ProductionPathUnreadable(OSError):
    def __init__(self, path: Path, error: OSError) -> None:
        super().__init__(str(error))
        self.path: Path = path


class ReviewDocumentRoute(Enum):
    LOCAL_OR_UNBOUND = "the staff document is local or unrecorded"
    REMOTE_LEGACY = "the remote staff document permits legacy fallback"
    REMOTE_ENROLLED = "the remote staff document has Merge checkout"
    REMOTE_UNVERIFIED = "the remote staff document could not be read"


def _remote_document_route(document: staff.LiveDoc | staff.WrappedDoc, *,
                           production_record: bool) -> ReviewDocumentRoute:
    try:
        if production_record:
            machine = remote.machine_alias(document.machine)
            if isinstance(machine, remote.MachineNameRefused):
                return ReviewDocumentRoute.REMOTE_UNVERIFIED
            remote_read = shlex.join(["cat", "--", str(document.path)])
            result = peer_reach.confirmed_process(
                machine.alias, ("ssh", "-o", "BatchMode=yes", machine.alias), remote_read,
                lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=2, check=False))
            if result.returncode:
                return ReviewDocumentRoute.REMOTE_UNVERIFIED
            content = result.stdout
        else:
            content = document.path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, subprocess.SubprocessError, conf.Unusable):
        return ReviewDocumentRoute.REMOTE_UNVERIFIED
    return (ReviewDocumentRoute.REMOTE_ENROLLED if staff.declares_merge_checkout(content.splitlines())
            else ReviewDocumentRoute.REMOTE_LEGACY)


class UnroutedAlertPolicy(Enum):
    SEND_WHEN_UNTRACKED = "send alerts when routing does not track sources"
    LOG_ONLY = "log without sending alerts"


unrouted_alert_policy: UnroutedAlertPolicy = UnroutedAlertPolicy.SEND_WHEN_UNTRACKED


def set_unrouted_alert_policy(policy: UnroutedAlertPolicy) -> None:
    """Set the alert policy for this process."""
    global unrouted_alert_policy
    unrouted_alert_policy = policy


class StaffRouting:
    """Read fixed producer identities and staff parent edges."""

    def __init__(self, record: staff.StaffSnapshot, documents: dict[str, Path], *,
                 sources: list[Path] | None = None, lists: Iterable[tuple[str, str]] = ()) -> None:
        self.sources: list[Path] | None = sources
        self.record: staff.StaffSnapshot = record
        self.runners: dict[staff.StaffId, staff.StaffRow] = {
            row.id: row for row in record.rows if row.kind == "showrunner"}
        self.runners_by_name: dict[str, staff.StaffRow] = {
            row.name: row for row in record.rows if row.kind == "test_showrunner"}
        self.runners_by_name.update((row.name, row) for row in self.runners.values())
        self.supplied_documents: dict[str, Path] = dict(documents)
        self.list_documents: dict[str, list[Path]] = {
            name: _list_document_paths(text) for name, text in lists if name not in documents}
        self.checked_paths: dict[Path, bool | ProductionPathUnreadable] = {}
        self.document_routes: dict[str, ReviewDocumentRoute] = {}

    def _document_route(self, name: str) -> ReviewDocumentRoute:
        if name not in self.document_routes:
            runner = self.runners_by_name.get(name)
            route = ReviewDocumentRoute.LOCAL_OR_UNBOUND
            if (runner is not None and isinstance(runner.doc, (staff.LiveDoc, staff.WrappedDoc))
                    and record_store.local_document(runner) is None):
                if self.sources is not None and not self.record.production:
                    self.sources.append(runner.doc.path)
                route = _remote_document_route(runner.doc, production_record=self.record.production)
            self.document_routes[name] = route
        return self.document_routes[name]

    def production(self, name: str) -> Path | None:
        """Check only documents that can supply this production."""
        runner = self.runners_by_name.get(name)
        if self._document_route(name) is not ReviewDocumentRoute.LOCAL_OR_UNBOUND:
            return None
        candidates: list[Path] = []
        document = record_store.local_document(runner)
        if document is not None:
            candidates.append(document)
        if document is None or runner is None or not isinstance(runner.doc, staff.LiveDoc):
            if name in self.supplied_documents:
                candidates.append(self.supplied_documents[name])
            candidates.extend(self.list_documents.get(name, ()))
        for path in dict.fromkeys(candidates):
            if path not in self.checked_paths:
                if self.sources is not None:
                    self.sources.append(path)
                try:
                    self.checked_paths[path] = path.is_file()
                except OSError as error:
                    self.checked_paths[path] = ProductionPathUnreadable(path, error)
            available = self.checked_paths[path]
            if isinstance(available, ProductionPathUnreadable):
                raise available
            if available:
                return path
        return None

    @cached_property
    def documents(self) -> dict[str, Path]:
        """Read candidates for a legacy list that has no owner in its name."""
        return {name: path for name in dict.fromkeys(
            (*self.supplied_documents, *(row.name for row in self.runners.values()), *self.list_documents))
                if (path := self.production(name)) is not None}

    @cached_property
    def _configured_folder(self) -> Path:
        return configured_lists_directory(sources=self.sources).resolve()

    @cached_property
    def _review_root(self) -> Path:
        return review_root(sources=self.sources)

    @cached_property
    def _root(self) -> staff.StaffRow | None:
        if not self.runners:
            return None
        key = "unrouted_alert_recipient"
        duty = duty_alert.parse(key, routing_setting("review_links", key, sources=self.sources))
        try:
            holder = staff.duty_holder(self.record, duty)
            if isinstance(holder, staff.StaffRow) and holder.kind == "showrunner":
                return holder
            owner = routing_setting("console", "owner.default", sources=self.sources)
        except (conf.Unusable, staff.StaffRefused) as error:
            print(f"staff: {error}", file=sys.stderr)
            return None
        member = self.record.resolve_member_reference(owner)
        return self.runners.get(member.id) if isinstance(member, staff.StaffRow) else None

    @cached_property
    def document_lines(self) -> dict[Path, list[str]]:
        """Share one document read across list and question routing."""
        documents: dict[Path, list[str]] = {}
        for doc in dict.fromkeys(self.documents.values()):
            if self.sources is not None:
                self.sources.append(doc)
            try:
                documents[doc] = doc.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError):
                if self.sources is not None:
                    raise
                continue
        return documents

    @cached_property
    def list_paths(self) -> dict[str, Path]:
        paths: dict[str, Path] = {}
        for doc in dict.fromkeys(self.documents.values()):
            if self.sources is not None:
                self.sources.append(doc)
            try:
                lines = self.document_lines.get(doc, [])
                listing = Path(production_field(lines, "Change review")).expanduser()
                for name, known in self.documents.items():
                    if known == doc:
                        paths[name] = listing
            except (OSError, UnicodeError):
                if self.sources is not None:
                    raise
                continue
            except Refusal:
                continue
        return paths

    def list_owner(self, review_list: Path) -> str:
        """Use the list's name, or its production reference for an older list name."""
        name = review_list.stem.removeprefix(PREFIX)
        if review_list.stem.startswith(PREFIX):
            return name
        return next((name for name, path in self.list_paths.items()
                     if path == review_list and name in self.runners_by_name), name)

    def owner(self, row: dict[str, str], review_list: Path) -> ChangeOwner:
        return self.owner_and_production(review_list, row).owner

    def _staff_owner(self, row: dict[str, str], review_list: Path) -> ChangeOwner:
        list_owner = self.list_owner(review_list)
        identity = row.get(PRODUCER, "").strip()
        recorded_owner = row.get("Production", "").strip()
        if not identity and not row.get("Verdict") and self.record.by_id(staff.StaffId(recorded_owner)) is not None:
            identity = recorded_owner
        if not identity:
            runner = self.runners_by_name.get(list_owner)
            if runner is not None:
                return ShowrunnerOwnChange(runner.id, runner.name)
            return ShowrunnerOwnChange(MissingShowrunner(list_owner), list_owner)
        owner = _route_producer(self.record, staff.StaffId(identity))
        if isinstance(owner, UnroutedChange):
            return self.unrouted(review_list, row, owner, identity)
        return owner

    def owner_and_production(self, review_list: Path, row: dict[str, str]) -> ChangeAssignment:
        """Read the producer and its showrunner's current production document."""
        name = self.list_owner(review_list)
        owner = self._staff_owner(row, review_list)
        use_list = (isinstance(owner, (UnroutedChange, ProducerOwnChange))
                    or isinstance(owner.showrunner_id, MissingShowrunner))
        production_name = name if use_list else owner.tab
        document = self.production(production_name)
        missing_owner = isinstance(owner, ShowrunnerOwnChange) and isinstance(owner.showrunner_id, MissingShowrunner)
        route = self._document_route(production_name)
        if missing_owner or (document is None and route is not ReviewDocumentRoute.REMOTE_ENROLLED):
            root = self._root
            if root is not None:
                # An unreadable remote document can belong to an enrolled showrunner.
                # Assign the change to the root using the root's own local document.
                root_document = record_store.local_document(root)
                if root_document is not None and self.production(root.name) == root_document:
                    return ChangeAssignment(owner if isinstance(owner, (UnroutedChange, ProducerOwnChange))
                                            else ShowrunnerOwnChange(root.id, root.name), root_document)
        return ChangeAssignment(owner, document if document is not None else UnavailableProduction(review_list))

    def unrouted(self, review_list: Path, row: dict[str, str], owner: UnroutedChange, producer: str) -> UnroutedChange:
        note = owner.note
        list_owner = self.list_owner(review_list)
        print(f"staff: {note[0].lower() + note[1:]} (change {list_owner}/{row['#']})", file=sys.stderr)
        if (unrouted_alert_policy is UnroutedAlertPolicy.SEND_WHEN_UNTRACKED and self.sources is None
                and not row.get("Verdict") and _is_real_list(review_list, self._configured_folder)
                and self.record.production):
            root = self._review_root
            if not waits_for_user(review_list, row, root):
                return UnroutedChange(note + "; no message goes out")
            identity = staff.StaffId(producer)

            def still_unrouted() -> staff.StaffSnapshot | bool:
                try:
                    fresh = staff.authority_snapshot()
                except staff.StaffUnreadable:
                    return True
                return fresh if isinstance(_route_producer(fresh, identity), UnroutedChange) else False

            member = self.record.by_id(identity)
            names = (member.name if member is not None else producer,)
            duty = (staff.Duty.MISSING_AGENT_QUESTIONS if isinstance(owner, ProducerWithoutSession)
                    else unrouted_alert.ConfiguredDuty.UNROUTED_ALERT_RECIPIENT)
            unrouted_alert.notify(root, list_owner, row, note, names, still_unrouted=still_unrouted, duty=duty)
        return UnroutedChange(note + "; no message goes out")


def delivery_name(resolved_list: Path, row: str) -> str:
    """Name one row record from its resolved list path."""
    identity = json.dumps([str(resolved_list), row]).encode("utf-8")
    return DELIVERY_PREFIX + hashlib.sha256(identity).hexdigest()


def delivery_path(root: Path, review_list: Path, row: str) -> Path:
    return root / delivery_name(review_list.resolve(), row)


@dataclass(frozen=True)
class ListRowRemap:
    """Map the rows from two list namespaces to the joined list."""

    destination: Path
    rows: Mapping[Path, Mapping[str, str]]
    producers: Mapping[Path, Mapping[str, str]]

    @property
    def destination_key(self) -> str:
        return self.destination.stem.removeprefix(PREFIX) + "/"

    def key(self, key: str, *, local: Path | None = None) -> str:
        name, separator, row = key.rpartition("/")
        if separator:
            local = self.destination.with_name(f"{PREFIX}{name}.md") if name and "/" not in name else None
        if local is not None and (moved := self.rows.get(local, {}).get(row)) is not None:
            return self.destination_key + moved
        return key


def remap_review_link_files(root: Path, names: ListRowRemap, report: list[str]) -> dict[Path, bytes | None]:
    """Plan changes to the review links that name a moved list or row."""
    updates: dict[Path, bytes | None] = {}
    if not root.is_dir():
        return updates
    entries = {path.name: path for path in root.iterdir()}
    receipts: dict[str, list[Path]] = {}
    for path in entries.values():
        if match := re.fullmatch(r"\.review-link-saved-([0-9a-f]{64})(?:-[0-9a-f]{64})?", path.name):
            receipts.setdefault(match[1], []).append(path)
    moved_files: dict[Path, bytes] = {}
    row_fields: dict[Path, dict[str, object]] = {}
    originals: set[Path] = set()
    for source, rows in names.rows.items():
        for row, moved in rows.items():
            previous = delivery_name(source, row).removeprefix(DELIVERY_PREFIX)
            current = delivery_name(names.destination, moved).removeprefix(DELIVERY_PREFIX)
            candidates = [*receipts.get(previous, ())]
            for name in (DELIVERY_PREFIX + previous,
                         ".review-link-closeout-alert-" + previous + ".json",
                         ".review-link-scratch-" + previous):
                if name in entries:
                    candidates.append(entries[name])
            for original in candidates:
                originals.add(original)
                target = original.with_name(original.name.replace(previous, current, 1))
                if original.name.startswith(".review-link-saved-"):
                    content = original.read_bytes()
                    if target in moved_files and moved_files[target] != content:
                        raise ValueError(f"{target}: conflicting review save receipts")
                    moved_files[target] = content
                else:
                    fields = delivery_state.read_fields(original)
                    _remap_row_fields(fields, source, row, names.destination, moved)
                    if target in row_fields:
                        fields = _join_row_state(target, row_fields[target], fields)
                    row_fields[target] = fields
                if original != target:
                    updates[original] = None
                    report.append(f"remap {original} -> {target}")
    moved_files.update((path, (json.dumps(fields) + "\n").encode()) for path, fields in row_fields.items())
    for path, content in moved_files.items():
        if path.name in entries and path not in originals:
            raise ValueError(f"{path}: review state exists for a row outside the join")
        if path not in updates and path.exists() and path.read_bytes() == content:
            continue
        updates[path] = content

    old_rows = next(iter(names.rows.values()))
    reused_numbers = any(row in old_rows and row != moved for row, moved in names.rows[names.destination].items())
    for folder in entries.values():
        if folder.is_symlink() or not folder.is_dir() or not (folder.name == CONSOLE_FOLDER
                                                              or re.fullmatch(r"[a-z0-9]{6}", folder.name)):
            continue
        listing = folder / ".review-link-changes.json"
        if listing.is_file():
            fields = delivery_state.read_fields(listing)
            source_text = fields.get("review_list")
            if isinstance(source_text, str) and (rows := names.rows.get(Path(source_text).resolve())) is not None:
                allowed = fields.get("rows")
                if not isinstance(allowed, list) or not all(isinstance(row, str) for row in cast(list[object], allowed)):
                    raise ValueError(f"{listing}: missing review row list")
                fields["rows"] = list(dict.fromkeys(rows[row] for row in cast(list[str], allowed) if row in rows))
                fields["review_list"] = str(names.destination)
                if fields["rows"] != allowed:
                    fields["token"] = secrets.token_urlsafe()
                report.append(f"remap {listing} list {source_text} -> {names.destination}")
                updates[listing] = (json.dumps(fields) + "\n").encode()
        browser = folder / ".review-link-browser.json"
        if browser.is_file():
            fields = delivery_state.read_fields(browser)
            initial = fields.get("initial")
            if isinstance(initial, str):
                fields["initial"] = names.key(initial)
                if fields["initial"] != initial:
                    report.append(f"remap {browser} {initial} -> {fields['initial']}")
            if reused_numbers:
                fields["token"] = secrets.token_urlsafe()
            if fields.get("initial") != initial or reused_numbers:
                updates[browser] = (json.dumps(fields) + "\n").encode()
    seen = root / CONSOLE_FOLDER / SEEN_NAME
    if seen.is_file():
        before = delivery_state.read_fields(seen)
        after = dict(before)
        for page, keys in before.items():
            if not isinstance(keys, list) or not all(isinstance(key, str) for key in cast(list[object], keys)):
                continue
            mapped: dict[str, None] = {}
            for key in cast(list[str], keys):
                target = names.key(key)
                if target != key:
                    report.append(f"remap {seen} {page} {key} -> {target}")
                mapped[target] = None
            after[page] = list(mapped)
        if after != before:
            updates[seen] = (json.dumps(after) + "\n").encode()
    updates.update(_remap_unrouted_alerts(root / UNROUTED_FOLDER, names, report))
    return updates


def _remap_unrouted_alerts(folder: Path, names: ListRowRemap, report: list[str]) -> dict[Path, bytes | None]:
    """Move receipts that suppress repeated alerts for the same routing failure."""
    if not folder.is_dir():
        return {}
    entries = {path.name for path in folder.glob("*.json")}
    updates: dict[Path, bytes | None] = {}
    receipts: dict[Path, dict[str, object]] = {}
    destination = names.destination.stem.removeprefix(PREFIX)
    for source, rows in names.rows.items():
        owner = source.stem.removeprefix(PREFIX)
        for row, producer in names.producers[source].items():
            moved = rows[row]
            for reason in (f"No staff record for {producer}", f"Producer {producer} is not a staff unit or showrunner",
                           f"Staff member {producer} cannot own a change", f"No current session for producer {producer}",
                           f"No staff showrunner for {producer}"):
                current = hashlib.sha256(json.dumps([owner, row, reason]).encode()).hexdigest() + ".json"
                if current not in entries:
                    continue
                target = hashlib.sha256(json.dumps([destination, moved, reason]).encode()).hexdigest() + ".json"
                original = folder / current
                path = folder / target
                value = delivery_state.read_fields(original)
                previous = receipts.get(path)
                if previous is None or value.get("sent") is True:
                    receipts[path] = value
                if path != original:
                    updates[original] = None
                    report.append(f"remap {original} -> {path}")
    for path, fields in receipts.items():
        if path in updates or not path.exists() or delivery_state.read_fields(path) != fields:
            updates[path] = (json.dumps(fields) + "\n").encode()
    return updates


def _remap_row_fields(fields: dict[str, object], source: Path, row: str, destination: Path, moved: str) -> None:
    """Update exact identity fields without changing message or verdict text."""
    for field in ("list", "review_list", "source"):
        value = fields.get(field)
        if isinstance(value, str) and Path(value).resolve() == source:
            fields[field] = str(destination)
    if fields.get("row") == row:
        fields["row"] = moved
    for field in ("failed_delivery", "review_message"):
        value = fields.get(field)
        if isinstance(value, dict):
            _remap_row_fields(cast(dict[str, object], value), source, row, destination, moved)


def _join_row_state(path: Path, base: dict[str, object], duplicate: dict[str, object]) -> dict[str, object]:
    """Keep both rows' compatible state and reject conflicting delivery intents."""
    for field, value in duplicate.items():
        before = base.setdefault(field, value)
        if before == value or field in {"handed_at", "answered_at", "waiting_why"}:
            continue
        if field in {"messages", "pending_alerts"} and isinstance(before, list) and isinstance(value, list):
            saved = cast(list[object], before)
            saved.extend(item for item in cast(list[object], value) if item not in saved)
        else:
            raise ValueError(f"{path}: conflicting {field} for duplicate review rows")
    return base


def review_root(*, sources: list[Path] | None = None) -> Path:
    return Path(os.environ.get("REVIEW_LINKS_ROOT") or routing_setting(
        "change_review", "review_links_directory", sources=sources)).expanduser()


def delivery_slots(path: Path, *, sources: list[Path] | None = None,
                   strict: bool = False) -> delivery_state.DeliverySlots:
    """Reject read and parse errors in strict mode and during collection.

    Strict reads also require an attempt ID for a pending verdict.
    """
    require_read = strict or sources is not None
    if sources is not None:
        sources.append(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery())
    except OSError:
        if require_read:
            raise
        return delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery())
    if require_read:
        return delivery_state.decode_value(cast(object, json.loads(text)), require_verdict_attempt=strict)
    return delivery_state.decode(text)


def waits_for_user(review_list: Path, row: dict[str, str], root: Path, *,
                   sources: list[Path] | None = None) -> bool:
    """Use the shared typed waiting rule."""
    slots = delivery_slots(delivery_path(root, review_list, row["#"]), sources=sources)
    return slots.waits_for_user(bool(row.get("Verdict")))


def waiting_rows(review_list: Path, rows: list[dict[str, str]],
                 names: set[str] | None = None, *, sources: list[Path] | None = None) -> list[dict[str, str]]:
    """Scan delivery names once and open only records that exist."""
    root = review_root(sources=sources)
    if names is None:
        names = {path.name for path in source_paths(root, ".review-link-delivery-*", sources=sources)}
    resolved = review_list.resolve()
    empty = delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery())
    found: list[dict[str, str]] = []
    for row in rows:
        if row.get("Verdict"):
            continue
        name = delivery_name(resolved, row["#"])
        slots = empty
        if name in names:
            slots = delivery_slots(root / name, sources=sources)
        if slots.waits_for_user(False):
            found.append(row)
    return found
