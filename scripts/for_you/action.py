"""File user actions without executing their commands."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import InitVar, asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast
from urllib.parse import urlencode
from uuid import UUID, uuid4

from scripts.lib import atomic_file, file_lock

if TYPE_CHECKING:
    from scripts.notify import review

ActionStatus = Literal["open", "done", "withdrawn"]
ActionCompletion = Literal["manual", "automatic"]
REVIEW_PATH = "/console/review.html"
# The For you actions show in the Needs me list of the Studio (List 3193).
FOR_YOU_QUERY = "?" + urlencode({"page": "studio", "at.studio": "/console/studio.html#show=needs-me"})
PRICE_READ_REQUESTER = "aws-price-read"
SERVICE_REQUESTER_KEYS = frozenset({PRICE_READ_REQUESTER})
_NO_REQUESTER_ALIASES: frozenset[str] = frozenset()
_TAB_DIRECTIONS = re.compile(
    r"\b(?:in|into)\s+(?:the\s+)?[\w-]+(?:\s+[\w-]+)?\s+tab\b",
    re.IGNORECASE,
)


class ActionStoreError(ValueError):
    """An action cannot be read or changed safely."""


class ActionNotFound(ActionStoreError):
    """The action file does not exist."""


class ActionClearCheck(Enum):
    UNCHANGED_SINCE_CREATION = "unchanged since creation"
    CURRENT_ACTION = "current action"


class _RequesterMismatch(ActionStoreError):
    """The action belongs to a requester outside the supplied keys."""


class NoActionListItem(Enum):
    ABSENT = "The action has no List item."


@dataclass(frozen=True)
class ActionListItem:
    """Identify the List item associated with an action."""

    number: int

    def __post_init__(self) -> None:
        if type(self.number) is not int or self.number < 1:
            raise ActionStoreError("Use a positive List item number.")

    @classmethod
    def from_id(cls, value: object) -> ActionListItem:
        if not isinstance(value, str) or re.fullmatch(r"L[1-9][0-9]*", value) is None:
            raise ActionStoreError("item: use a List item ID such as L2403.")
        return cls(int(value[1:]))


def actions_folder() -> Path:
    """Return the action folder selected by FOR_YOU_ACTIONS_DIR."""
    folder = Path(os.environ.get("FOR_YOU_ACTIONS_DIR", "~/.local/state/for-you/actions"))
    try:
        return folder.expanduser()
    except RuntimeError as error:
        raise ActionStoreError(f"Cannot expand the action folder {folder}: {error}") from error


def action_id(key: str) -> str:
    """Accept a canonical UUID or action key without accepting a file path."""
    identifier = key.removeprefix("action/")
    try:
        if str(UUID(identifier)) == identifier:
            return identifier
    except ValueError:
        pass
    raise ActionStoreError("Use an action key or a canonical UUID.")


@dataclass(frozen=True)
class WordDecision:
    """The three sentences that explain a request for the user's word."""

    approves: str
    after_go: str
    if_nothing: str

    def __post_init__(self) -> None:
        if not all(sentence.strip() for sentence in (self.approves, self.after_go, self.if_nothing)):
            raise ActionStoreError("Each word decision sentence requires text.")

    @classmethod
    def decode(cls, value: object) -> WordDecision:
        """Read a complete decision from a stored action."""
        if not isinstance(value, dict):
            raise ActionStoreError("decision: expected an object.")
        fields = cast(dict[str, object], value)
        approves, after_go, if_nothing = (fields.get(name) for name in ("approves", "after_go", "if_nothing"))
        if not isinstance(approves, str) or not isinstance(after_go, str) or not isinstance(if_nothing, str):
            raise ActionStoreError("decision: expected three text sentences.")
        return cls(approves, after_go, if_nothing)


@dataclass(frozen=True)
class UserAction:
    """One user action with its requester, command, and retained completion evidence."""

    key: str
    version: int
    title: str
    command: str
    machine: str
    cwd: str
    requested_by: str
    reason: str
    waits: str
    concerns: str
    dedupe_key: str
    status: ActionStatus
    created_at: str
    updated_at: str
    completed_at: str = ""
    completion: ActionCompletion = "manual"
    evidence: str = ""
    withdraw_reason: str = ""
    decision: WordDecision | None = None
    tab: str = ""
    item: ActionListItem | NoActionListItem = NoActionListItem.ABSENT
    allow_invalid_created_at: InitVar[bool] = False

    def __post_init__(self, allow_invalid_created_at: bool) -> None:
        identifier = action_id(self.key)
        if self.key != f"action/{identifier}" or type(self.version) is not int or self.version != 1:
            raise ActionStoreError("Unsupported action key or version.")
        for name, value in cast(dict[str, object], asdict(self)).items():
            if name not in ("version", "decision", "item") and not isinstance(value, str):
                raise ActionStoreError(f"{name}: expected text.")
        if self.decision is not None and not isinstance(cast(object, self.decision), WordDecision):
            raise ActionStoreError("decision: expected a word decision.")
        if not isinstance(cast(object, self.item), (ActionListItem, NoActionListItem)):
            raise ActionStoreError("item: expected a List item or an action without one.")
        for name in ("title", "command", "machine", "cwd", "requested_by", "reason", "waits", "concerns", "dedupe_key"):
            if not cast(str, getattr(self, name)).strip():
                raise ActionStoreError(f"{name}: provide a value.")
        if not Path(self.cwd).is_absolute():
            raise ActionStoreError("cwd: provide an absolute path on the target machine.")
        if self.status not in ("open", "done", "withdrawn") or self.completion not in ("manual", "automatic"):
            raise ActionStoreError("Unsupported action status or completion method.")
        try:
            created = None if self.status == "done" and self.created_at == "" else self._time(self.created_at)
        except ValueError:
            if not allow_invalid_created_at:
                raise
            created = None
            object.__setattr__(self, "created_at", "")
        updated = self._time(self.updated_at)
        if created is not None and updated < created:
            raise ActionStoreError("The update time precedes the creation time.")
        if self.status == "done":
            completed = self._time(self.completed_at)
            if ((created is not None and completed < created)
                    or not self.evidence.strip() or self.withdraw_reason):
                raise ActionStoreError("A done action requires a completion time and evidence.")
        elif self.completed_at or self.evidence:
            raise ActionStoreError("Only a done action can hold completion evidence.")
        if (self.status == "withdrawn") != bool(self.withdraw_reason.strip()):
            raise ActionStoreError("Only a withdrawn action requires a withdrawal reason.")

    def clear_revision(self) -> str:
        """Identify the saved action that the user saw."""
        return hashlib.sha256(json.dumps(self.record_fields(), sort_keys=True).encode()).hexdigest()

    def record_fields(self) -> dict[str, object]:
        """Keep the saved shape of actions without a List item."""
        fields = cast(dict[str, object], asdict(self))
        if isinstance(self.item, ActionListItem):
            fields["item"] = f"L{self.item.number}"
        else:
            del fields["item"]
        return fields

    @staticmethod
    def _time(value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ActionStoreError("Action times require a time zone.")
        return parsed

    @classmethod
    def decode(cls, text: str, *, allow_invalid_created_at: bool = False) -> UserAction:
        """Validate a stored record before it enters the action model."""
        value = cast(object, json.loads(text))
        if not isinstance(value, dict):
            raise ActionStoreError("An action record must be an object.")
        fields = cast(dict[str, object], value)
        version = fields.get("version")
        if type(version) is not int:
            raise ActionStoreError("version: expected an integer.")
        text_fields: dict[str, str] = {}
        for name in ("key", "title", "command", "machine", "cwd", "requested_by", "reason", "waits", "concerns",
                     "dedupe_key", "status", "created_at", "updated_at", "completed_at", "completion", "evidence",
                     "withdraw_reason", "tab"):
            item = fields.get(name, "" if name == "tab" else None)
            if name == "created_at" and allow_invalid_created_at and not isinstance(item, str):
                item = ""
            if not isinstance(item, str):
                raise ActionStoreError(f"{name}: expected text.")
            text_fields[name] = item
        decision = fields.get("decision")
        list_item = ActionListItem.from_id(fields["item"]) if "item" in fields else NoActionListItem.ABSENT
        return cls(text_fields["key"], version, text_fields["title"], text_fields["command"], text_fields["machine"],
                   text_fields["cwd"], text_fields["requested_by"], text_fields["reason"], text_fields["waits"],
                   text_fields["concerns"], text_fields["dedupe_key"], cast(ActionStatus, text_fields["status"]),
                   text_fields["created_at"], text_fields["updated_at"], text_fields["completed_at"],
                   cast(ActionCompletion, text_fields["completion"]), text_fields["evidence"],
                   text_fields["withdraw_reason"], WordDecision.decode(decision) if decision is not None else None,
                   text_fields["tab"], list_item, allow_invalid_created_at=allow_invalid_created_at)


@dataclass(frozen=True)
class ActionStore:
    """Own all action writes under one folder lock."""

    folder: Path = field(default_factory=actions_folder)

    def list(self, *, watch: Callable[[Path], None] | None = None,
             skipped: Callable[[Path, Exception], None] | None = None,
             allow_invalid_created_at: bool = False) -> tuple[UserAction, ...]:
        """Read every retained action or report the damaged source."""
        if watch is not None:
            watch(self.folder)
        try:
            paths = sorted(path for path in self.folder.iterdir() if path.suffix == ".json")
        except FileNotFoundError:
            if watch is not None and (self.folder.exists() or self.folder.is_symlink()):
                raise
            return ()
        records: list[UserAction] = []
        for path in paths:
            try:
                if watch is not None:
                    watch(path)
                record = UserAction.decode(path.read_text(encoding="utf-8"),
                                           allow_invalid_created_at=allow_invalid_created_at)
                if path.stem != action_id(record.key):
                    raise ActionStoreError("The filename does not match the action key.")
                records.append(record)
            except (OSError, ValueError, TypeError, RecursionError) as error:
                if skipped is None:
                    if isinstance(error, RecursionError):
                        raise
                    raise ActionStoreError(f"{path.name}: {error}") from error
                skipped(path, error)
        return tuple(sorted(records, key=lambda record: (record.created_at, record.key)))

    def _write(self, record: UserAction) -> UserAction:
        path = self.folder / f"{action_id(record.key)}.json"
        atomic_file.write_text_atomic(path, json.dumps(record.record_fields(), indent=2) + "\n", new_file_mode=0o600)
        if record.status == "open" and record.dedupe_key == "github-access":
            from scripts.whoami import github_unlock

            github_unlock.request_check(record.machine)
        return record

    def _refile_open(self, existing: UserAction, request: UserAction) -> UserAction:
        """Update the text of an open action under the store lock."""
        revised = replace(existing, title=request.title, command=request.command, machine=request.machine,
                          cwd=request.cwd, reason=request.reason, waits=request.waits, concerns=request.concerns,
                          decision=request.decision, tab=request.tab,
                          item=request.item if isinstance(request.item, ActionListItem) else existing.item)
        if revised == existing:
            return existing
        updated = max(datetime.now(timezone.utc),
                      datetime.fromisoformat(existing.updated_at) + timedelta(microseconds=1))
        return self._write(replace(revised, updated_at=updated.isoformat()))

    def add(self, *, title: str, command: str, machine: str, cwd: str, requested_by: str,
            reason: str, waits: str, concerns: str, dedupe_key: str, key: str = "",
            completion: ActionCompletion = "manual",
            decision: WordDecision | None = None, tab: str = "",
            item: ActionListItem | NoActionListItem = NoActionListItem.ABSENT,
            requester_aliases: frozenset[str] = _NO_REQUESTER_ALIASES) -> UserAction:
        """Create an action or update its open match."""
        now = datetime.now(timezone.utc).isoformat()
        identifier = action_id(key) if key else str(uuid4())
        record = UserAction(f"action/{identifier}", 1, title, command, machine, cwd, requested_by,
                            reason, waits, concerns, dedupe_key, "open", now, now, completion=completion,
                            decision=decision, tab=tab, item=item)
        requester_keys = requester_aliases | {requested_by}
        self.folder.mkdir(parents=True, exist_ok=True)
        with file_lock.exclusive(self.folder / ".lock"):
            records = self.list()
            for existing in records:
                if existing.key == record.key:
                    if existing.requested_by not in requester_keys or existing.dedupe_key != dedupe_key:
                        raise ActionStoreError("Another request uses this action key.")
                    return self._refile_open(existing, record) if existing.status == "open" else existing
            for existing in records:
                if (existing.status == "open" and existing.requested_by in requester_keys
                        and existing.dedupe_key == dedupe_key):
                    return self._refile_open(existing, record)
            return self._write(record)

    def get(self, key: str, *, allow_invalid_created_at: bool = False) -> UserAction:
        """Read the action with this key."""
        identity = action_id(key)
        canonical = f"action/{identity}"
        try:
            record = UserAction.decode((self.folder / f"{identity}.json").read_text(encoding="utf-8"),
                                       allow_invalid_created_at=allow_invalid_created_at)
        except FileNotFoundError:
            raise ActionNotFound(f"Unknown action: {canonical}") from None
        except (OSError, ValueError, TypeError, RecursionError) as error:
            raise ActionStoreError(f"{identity}.json: {error}") from error
        if record.key != canonical:
            raise ActionStoreError("The filename does not match the action key.")
        return record

    def withdraw(self, key: str, *, requested_by: str, reason: str,
                 requester_aliases: frozenset[str] = _NO_REQUESTER_ALIASES) -> UserAction:
        """Withdraw an open action only for its original requester."""
        if not reason.strip():
            raise ActionStoreError("Provide a withdrawal reason.")
        self.folder.mkdir(parents=True, exist_ok=True)
        with file_lock.exclusive(self.folder / ".lock"):
            record = self.get(key)
            if record.requested_by not in requester_aliases | {requested_by}:
                raise _RequesterMismatch("Another requester owns this action.")
            if record.status != "open":
                raise ActionStoreError("Only an open action can be withdrawn.")
            return self._write(replace(record, status="withdrawn", withdraw_reason=reason,
                                       updated_at=datetime.now(timezone.utc).isoformat()))

    def mark_done(self, key: str, *, evidence: str,
                  clear_revision: str | ActionClearCheck = ActionClearCheck.CURRENT_ACTION) -> UserAction:
        """Record manual completion after the signed route authorizes the user."""
        if not evidence.strip():
            raise ActionStoreError("Provide completion evidence.")
        self.folder.mkdir(parents=True, exist_ok=True)
        with file_lock.exclusive(self.folder / ".lock"):
            record = self.get(key, allow_invalid_created_at=isinstance(clear_revision, str))
            if record.status == "done":
                return record
            if record.status != "open":
                raise ActionStoreError("Only an open action can be completed.")
            if (isinstance(clear_revision, str) and clear_revision != record.clear_revision()
                    or clear_revision is ActionClearCheck.UNCHANGED_SINCE_CREATION
                    and record.created_at != record.updated_at):
                raise ActionStoreError("This action card changed. Refresh For you.")
            now = datetime.now(timezone.utc).isoformat()
            return self._write(replace(record, status="done", updated_at=now, completed_at=now, evidence=evidence))


def review_place(key: str = "") -> str:
    """Link to the open actions or select one action."""
    fields = {"type": "for-you", "show": "open"}
    if key:
        fields["item"] = key
    return REVIEW_PATH + "?" + urlencode(fields)


def card_url() -> str:
    """Return the absolute URL of the For you page."""
    from scripts.review_links import review_link

    root = review_link.review_root()
    return review_link.snapshot_url(root, root / "console") + "/" + FOR_YOU_QUERY


@dataclass(frozen=True)
class ActionRequester:
    key: str
    aliases: frozenset[str] = _NO_REQUESTER_ALIASES


def resolve_requester(reference: str) -> ActionRequester:
    """Find the key to save and the aliases that can match old actions."""
    from scripts.production import staff

    if reference in SERVICE_REQUESTER_KEYS:
        return ActionRequester(reference)
    try:
        members = staff.snapshot()
    except staff.StaffAbsent:
        return ActionRequester(reference)
    except staff.StaffRefused as error:
        raise ActionStoreError(str(error)) from error
    member = members.resolve_member_reference(reference)
    if member is staff.UnresolvedStaffName.AMBIGUOUS:
        raise ActionStoreError(f"Ambiguous staff name {reference!r}. Use a staff ID.")
    if not isinstance(member, staff.StaffRow):
        return ActionRequester(reference)
    aliases = frozenset(alias for alias in (member.name, member.current_session)
                        if alias != member.id and alias not in SERVICE_REQUESTER_KEYS
                        and members.resolve_member_reference(alias) == member)
    return ActionRequester(member.id, aliases)


class Arguments(argparse.Namespace):
    """The fields accepted by the action filer."""

    operation: str = ""
    title: str = ""
    command: str = ""
    machine: str = ""
    cwd: str = ""
    requested_by: str = ""
    reason: str = ""
    waits: str = ""
    concerns: str = ""
    dedupe_key: str = ""
    approves: str = ""
    after_go: str = ""
    if_nothing: str = ""
    tab: str = ""
    item: str | NoActionListItem = NoActionListItem.ABSENT
    id: str = ""
    json: bool = False


def _check_word_card(args: Arguments, requester: ActionRequester, folder: Path,
                     runner: review.ProcessRunner | None) -> tuple[WordDecision, list[review.QuestionKey]]:
    """Refuse tab directions and check each sentence before saving the action."""
    from scripts.console_text import check as console_text
    from scripts.notify import review

    if _TAB_DIRECTIONS.search(args.command):
        raise ActionStoreError("Put the tab in --tab, not in the command.")

    errors: list[str] = []
    keys: list[review.QuestionKey] = []
    for option, sentence in (("--you-approve", args.approves), ("--after-go", args.after_go),
                             ("--if-nothing", args.if_nothing)):
        if not sentence.strip():
            errors.append(f"{option}: provide a sentence.")
            continue
        key = console_text.draft_key("for-you", str(folder.resolve()), requester.key, args.dedupe_key, option)
        keys.append(key)
        result = console_text.check(sentence, "reply", key=key, runner=runner)
        match result:
            case review.QuestionAccepted() | review.QuestionReviewUnavailable():
                continue
            case (review.QuestionReviewFailed(details=details, failures=failures)
                  | review.QuestionAwaitingFacts(questions=details, failures=failures)):
                errors.extend(f"{option}: {detail}" for detail in details)
                errors.extend(f"{option}: {failure.rule}: {failure.quote}" for failure in failures)
                if not (details or failures):
                    errors.append(f"{option}: text check failed.")
    if errors:
        raise ActionStoreError("\n".join(errors))
    return WordDecision(args.approves, args.after_go, args.if_nothing), keys


def main(argv: list[str], *, runner: review.ProcessRunner | None = None) -> int:
    """File, list, or withdraw an action without running its command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    requester_help = "Use a staff ID, current session ID, unique staff name, or service key."
    add = commands.add_parser("add")
    for name in ("title", "command", "machine", "cwd", "reason", "waits", "concerns", "dedupe-key"):
        _ = add.add_argument("--" + name, required=True)
    _ = add.add_argument("--you-approve", dest="approves", required=True)
    _ = add.add_argument("--after-go", required=True)
    _ = add.add_argument("--if-nothing", required=True)
    _ = add.add_argument("--tab", default="", help="Use the tab name as the user sees it.")
    _ = add.add_argument("--item", default=NoActionListItem.ABSENT,
                         help="Associate a List item by ID, for example L2403.")
    _ = add.add_argument("--requested-by", required=True, help=requester_help)
    listing = commands.add_parser("list")
    _ = listing.add_argument("--json", action="store_true")
    withdraw = commands.add_parser("withdraw")
    for name in ("id", "reason"):
        _ = withdraw.add_argument("--" + name, required=True)
    _ = withdraw.add_argument("--requested-by", required=True, help=(
        "Match the stored key first, even if the staff name is ambiguous. "
        + "If the key differs, resolve the requester. " + requester_help))
    args = parser.parse_args(argv, namespace=Arguments())
    store = ActionStore()
    try:
        if args.operation == "add":
            from scripts.console_text import check as console_text

            list_item = ActionListItem.from_id(args.item) if isinstance(args.item, str) else args.item
            requester = resolve_requester(args.requested_by)
            decision, keys = _check_word_card(args, requester, store.folder, runner)
            record = store.add(title=args.title, command=args.command, machine=args.machine, cwd=args.cwd,
                               requested_by=requester.key, reason=args.reason, waits=args.waits,
                               concerns=args.concerns, dedupe_key=args.dedupe_key, requester_aliases=requester.aliases,
                               decision=decision, item=list_item,
                               tab=re.sub(r"(?:^|\s+)tab$", "", args.tab.strip(), flags=re.IGNORECASE))
            for key in keys:
                console_text.clear_refusal(key)
            print(record.key)
            print(card_url())
        elif args.operation == "withdraw":
            try:
                record = store.withdraw(args.id, requested_by=args.requested_by, reason=args.reason)
            except _RequesterMismatch:
                requester = resolve_requester(args.requested_by)
                record = store.withdraw(args.id, requested_by=requester.key, reason=args.reason,
                                        requester_aliases=requester.aliases)
            print(record.key)
        else:
            records = store.list()
            if args.json:
                print(json.dumps([record.record_fields() for record in records]))
            else:
                for record in records:
                    print(f"{record.key} {record.status} {record.title}")
    except (OSError, ValueError) as error:
        print(f"for-you: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
