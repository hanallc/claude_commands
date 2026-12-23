"""Share one ad hoc review between the sessions on this machine."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import date
from functools import cache
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast, final
from uuid import UUID, uuid4

from scripts.agents import staff_record
from scripts.herdr import herdr
from scripts.lib import atomic_file, file_lock, process_start
from scripts.message import sessions
from scripts.production import refused_actions, staff


class ReviewError(ValueError):
    """The requested review operation cannot proceed."""


class NoLocalReview(ReviewError):
    """This session has no shared document on this machine."""


class Decision(TypedDict):
    words: str
    actions: str


class ReviewProcess(TypedDict):
    pid: int
    started: str
    session: NotRequired[str]


def process_is_running(process: ReviewProcess) -> bool:
    observed = process_start.process_start(process["pid"])
    return isinstance(observed, process_start.Started) and observed.start == process["started"]


class ActiveReview(TypedDict):
    owner: NotRequired[str]
    id: str
    started: str
    source: str
    items: list[str]
    order: list[str]
    claims: dict[str, str]
    decisions: dict[str, Decision]
    participants: dict[str, ReviewProcess]
    closing: NotRequired[Literal[True]]


class ReviewHandle(TypedDict):
    owner: str
    review: str
    document: str
    remaining: int
    closing: NotRequired[Literal[True]]


class ReviewTask(TypedDict):
    item: int
    text: str
    decision: NotRequired[Decision]


class ClaimResult(TypedDict):
    remaining: int
    items: list[ReviewTask]


class ClaimedItem(ClaimResult):
    state: Literal["claimed"]
    item: int
    text: str


class NoAvailableItem(ClaimResult):
    state: Literal["busy", "complete"]


class NextItem:
    """Select the next unclaimed item in the review's order."""


class AppendItems:
    """Place new items at the end of the list."""


type SessionLiveness = sessions.LiveSessionProcess | sessions.SessionNotLive | sessions.SessionLivenessUnknown
RECORD_PREFIX = "<!-- adhoc-review "
RECORD_SUFFIX = " -->"


def session_id(text: str) -> str:
    try:
        if str(UUID(text)) == text:
            return text
    except ValueError:
        pass
    raise ReviewError("A session ID is required.")


def item_list(value: object) -> list[str]:
    if not isinstance(value, list):
        raise ReviewError("The item list must contain one text string per item.")
    items = cast(list[object], value)
    if not items or not all(isinstance(item, str) and item.strip() for item in items):
        raise ReviewError("The item list must contain one nonempty text string per item.")
    return cast(list[str], items)


def remaining(review: ActiveReview) -> int:
    return len(review["items"]) - len(review["decisions"].keys() - review["claims"].keys())


def review_tasks(review: ActiveReview) -> list[ReviewTask]:
    tasks: list[ReviewTask] = []
    for index in review["order"]:
        task = ReviewTask(item=int(index), text=review["items"][int(index) - 1])
        if (decision := review["decisions"].get(index)) is not None:
            task["decision"] = decision
        tasks.append(task)
    return tasks


def decision_document(review: ActiveReview) -> str:
    lines = [f'# Ad hoc review {review["started"]}', f'Source: {review["source"]}', '']
    for index in review["order"]:
        if (decision := review["decisions"].get(index)) is not None:
            item = review["items"][int(index) - 1]
            lines.append(f'{index}. {item.strip().splitlines()[0]} → {decision["words"]}')
            if decision["actions"]:
                lines.extend(f'   {line}' for line in decision["actions"].splitlines())
    return "\n".join(lines) + "\n"


def _save(path: Path, review: ActiveReview) -> None:
    metadata = json.dumps(review).replace("<", r"\u003c").replace(">", r"\u003e")
    atomic_file.write_text_atomic(path, RECORD_PREFIX + metadata + RECORD_SUFFIX + "\n" + decision_document(review),
                                  new_file_mode=0o600)


def _read(path: Path) -> ActiveReview:
    try:
        first = path.read_text(encoding="utf-8").split("\n", 1)[0]
    except FileNotFoundError as error:
        raise NoLocalReview("No open review for this session on this machine.") from error
    if not first.startswith(RECORD_PREFIX) or not first.endswith(RECORD_SUFFIX):
        raise ReviewError(f"Cannot read review record {path}.")
    review = cast(ActiveReview, json.loads(first[len(RECORD_PREFIX):-len(RECORD_SUFFIX)]))
    _ = review.setdefault("order", [str(index) for index in range(1, len(review["items"]) + 1)])
    _ = review.setdefault("participants", {})
    return review


@final
class ReviewStore:
    def __init__(self, root: Path, liveness: Callable[[str], SessionLiveness]) -> None:
        self.root = root
        self.liveness = liveness
        self.members = staff.initial_snapshot()
        self.history: dict[str, frozenset[str]] = {}

    def sessions_for(self, key: str) -> frozenset[str]:
        if key not in self.history:
            member = self.members.by_id(staff.StaffId(key))
            identities = refused_actions.member_sessions(member) if member else ()
            self.history[key] = frozenset(identity for identity in identities
                                          if (other := self.members.by_member_reference(identity)) is None
                                          or other.id == key)
        return self.history[key]

    def caller(self, session: str) -> str:
        member = self.members.by_member_reference(session)
        if member is None:
            return session
        if member.current_session != session:
            raise ReviewError(f"This conversation is no longer {member.name}. Run `resume` in the current conversation of {member.name}.")
        return member.id

    def owner_key(self, actor: str, identity: str) -> str:
        member = self.members.by_member_reference(identity)
        if member is not None:
            return member.id
        return actor if identity in self.sessions_for(actor) else identity

    def native_session(self, key: str) -> str:
        member = self.members.by_id(staff.StaffId(key))
        return member.current_session if member else key

    @contextmanager
    def locked_path(self, owner: str) -> Generator[Path]:
        if not staff_record.valid_staff_id(owner):
            raise ReviewError("Invalid review owner.")
        path = self.root / f"{owner}.md"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Keep the same lock inode when an owner ends a review and starts another.
        with file_lock.exclusive(self.root / ".lock"):
            yield path

    def read(self, path: Path, actor: str) -> ActiveReview:
        owner = path.stem
        source = path
        if not path.exists():
            candidates = (self.root / f"{identity}.md" for identity in self.sessions_for(owner))
            source = max((candidate for candidate in candidates if candidate.is_file()),
                         key=lambda candidate: (candidate.stat().st_mtime_ns, candidate.name), default=path)
        review = _read(source)
        if review.get("owner", owner) != owner:
            raise ReviewError("More than one staff member has this review identity.")
        if source != path:
            _ = source.rename(path)
        previous = self.sessions_for(actor) - {actor}
        changed = False
        for index, holder in review["claims"].items():
            if holder in previous:
                review["claims"][index] = actor
                changed = True
        participants = review["participants"]
        for identity in previous.intersection(participants):
            process = participants.pop(identity)
            process["session"] = identity
            _ = participants.setdefault(actor, process)
            changed = True
        if changed:
            _save(path, review)
        return review

    def start(self, owner: str, source: str, items: list[str]) -> ReviewHandle:
        with self.locked_path(owner) as path:
            if path.exists():
                raise ReviewError("This session already has a review record. Use resume to recover it.")
            review = ActiveReview(id=uuid4().hex, started=date.today().isoformat(), source=source,
                                  items=items, order=[str(index) for index in range(1, len(items) + 1)],
                                  claims={}, decisions={}, participants={})
            if self.members.by_id(staff.StaffId(owner)) is not None:
                review["owner"] = owner
            _save(path, review)
            return self.handle(owner, path, review)

    def handle(self, owner: str, path: Path, review: ActiveReview) -> ReviewHandle:
        handle = ReviewHandle(owner=owner, review=review["id"], document=str(path), remaining=remaining(review))
        if review.get("closing"):
            handle["closing"] = True
        return handle

    def remember_process(self, review: ActiveReview, identity: str) -> bool:
        native = self.native_session(identity)
        observed = self.liveness(native)
        saved = review["participants"].get(identity)
        process = saved
        if isinstance(observed, sessions.LiveSessionProcess):
            if isinstance(observed.started, str):
                process = ReviewProcess(pid=observed.pid, started=observed.started)
                if native != identity:
                    process["session"] = native
            elif saved is not None and observed.pid != saved["pid"]:
                process = None
        if process is None or not process_is_running(process):
            raise ReviewError("Cannot confirm your process. Try again when your session is live.")
        if saved == process:
            return False
        review["participants"][identity] = process
        return True

    def prune_claims(self, path: Path, review: ActiveReview, owner: str) -> None:
        claims = review["claims"]
        count = len(claims)
        for index, holder in tuple(claims.items()):
            if holder == owner or holder in self.sessions_for(owner):
                continue
            saved = review["participants"].get(holder)
            if saved is not None and saved.get("session", holder) != self.native_session(holder):
                try:
                    changed = self.remember_process(review, holder)
                except ReviewError:
                    del claims[index]
                else:
                    if changed:
                        _save(path, review)
            elif saved is None or not process_is_running(saved):
                del claims[index]
        if len(claims) != count:
            _save(path, review)

    def join(self, actor: str, owner: str) -> ReviewHandle:
        with self.locked_path(owner) as path:
            review = self.read(path, actor)
            if review.get("closing"):
                if actor != owner:
                    raise ReviewError("This review has ended.")
                return self.handle(owner, path, review)
            self.prune_claims(path, review, owner)
            if actor != owner and actor not in review["claims"].values() and self.remember_process(review, actor):
                _save(path, review)
            return self.handle(owner, path, review)

    @contextmanager
    def opened(self, actor: str, owner: str, review_id: str, *,
               wrap_up: bool = False) -> Generator[tuple[Path, ActiveReview]]:
        with self.locked_path(owner) as path:
            try:
                review = self.read(path, actor)
            except NoLocalReview as error:
                raise ReviewError("This review has ended.") from error
            if review["id"] != review_id:
                raise ReviewError("This review has ended. Join the new review to work on its items.")
            if review.get("closing"):
                if actor != owner or not wrap_up:
                    raise ReviewError("This review has ended.")
                yield path, review
                return
            if actor != owner and actor not in review["participants"]:
                raise ReviewError("Join this review before you use its items.")
            self.prune_claims(path, review, owner)
            yield path, review

    def claim(self, actor: str, owner: str, review_id: str, requested: int | NextItem) -> ClaimedItem | NoAvailableItem:
        with self.opened(actor, owner, review_id) as (path, review):
            return self._claim(path, review, actor, owner, requested)

    def _claim(self, path: Path, review: ActiveReview, actor: str, owner: str,
               requested: int | NextItem) -> ClaimedItem | NoAvailableItem:
        claims = review["claims"]
        current = next((index for index, holder in claims.items() if holder == actor), "")
        if isinstance(requested, int):
            if not 1 <= requested <= len(review["items"]):
                raise ReviewError(f"No item {requested}.")
            index = str(requested)
            if index in claims and claims[index] != actor:
                raise ReviewError(f"Another session holds item {requested}.")
        else:
            index = current or next((number for number in review["order"]
                                     if number not in claims and number not in review["decisions"]), "")
        if not index:
            count = remaining(review)
            return NoAvailableItem(state="busy" if count else "complete", remaining=count, items=review_tasks(review))
        if actor != owner and current != index:
            _ = self.remember_process(review, actor)
        if current and current != index:
            del claims[current]
        claims[index] = actor
        _save(path, review)
        return ClaimedItem(state="claimed", item=int(index), text=review["items"][int(index) - 1],
                           remaining=remaining(review), items=review_tasks(review))


def add_items(review: ActiveReview, items: list[str], after: int | AppendItems) -> None:
    order = review["order"]
    if isinstance(after, int) and str(after) not in order:
        raise ReviewError(f"No item {after}.")
    position = order.index(str(after)) + 1 if isinstance(after, int) else len(order)
    first = len(review["items"]) + 1
    order[position:position] = [str(index) for index in range(first, first + len(items))]
    review["items"].extend(items)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start")
    _ = start.add_argument("--source", required=True)
    _ = start.add_argument("--items", required=True, type=Path, help="Read a JSON array from a file or from stdin (-).")
    _ = commands.add_parser("join").add_argument("staff_name")
    _ = commands.add_parser("resume")
    for verb in ("claim", "decide", "next", "record", "split", "add", "show", "leave", "end"):
        command = commands.add_parser(verb)
        _ = command.add_argument("owner")
        _ = command.add_argument("review")
        if verb in ("claim", "next"):
            _ = command.add_argument("--item", type=int, default=NextItem())
        elif verb in ("decide", "record"):
            _ = command.add_argument("item", type=int)
            _ = command.add_argument("decision")
            _ = command.add_argument("--actions", default="")
        elif verb == "add":
            _ = command.add_argument("text")
            _ = command.add_argument("--after", type=int, default=AppendItems())
        elif verb == "split":
            _ = command.add_argument("item", type=int)
            _ = command.add_argument("subitems", nargs="+")
        elif verb == "end":
            _ = command.add_argument("--finish", action="store_true", help="Remove the review after saving its decisions.")
    return parser.parse_args(argv)


def run(store: ReviewStore, actor: str, args: argparse.Namespace) -> None:
    verb = cast(str, args.command)
    if verb == "start":
        source = cast(str, args.source).strip()
        input_path = cast(Path, args.items)
        text = sys.stdin.read() if input_path == Path("-") else input_path.read_text(encoding="utf-8")
        items = item_list(cast(object, json.loads(text)))
        print(json.dumps(store.start(actor, source, items)))
        return
    if verb == "resume":
        print(json.dumps(store.join(actor, actor)))
        return
    if verb == "join":
        name = cast(str, args.staff_name)
        owner = sessions.staff_recipient(name, store.members)
        if isinstance(owner, sessions.StaffNameMissing):
            raise ReviewError(f"No staff member named {name!r}.")
        print(json.dumps(store.join(actor, owner.id)))
        return

    owner_id = store.owner_key(actor, cast(str, args.owner))
    review_id = cast(str, args.review)
    if verb in ("claim", "decide") and actor != owner_id:
        raise ReviewError("Use next and record after you join a review.")
    if verb in ("next", "record", "leave") and actor == owner_id:
        raise ReviewError("The owner uses claim, decide, and end.")
    if verb in ("claim", "next"):
        print(json.dumps(store.claim(actor, owner_id, review_id, cast(int | NextItem, args.item))))
        return

    if verb == "end" and actor != owner_id:
        raise ReviewError("Only the owner can end the review. Use leave to release your claim.")
    with store.opened(actor, owner_id, review_id, wrap_up=verb == "end") as (path, review):
        if verb == "end":
            if cast(bool, args.finish):
                if not review.get("closing"):
                    raise ReviewError("End the review and save the final decisions first.")
                atomic_file.remove_dead_temporary_files(path)
                path.unlink()
                return
            if not review.get("closing"):
                review["closing"] = True
                _save(path, review)
        if verb in ("show", "end"):
            print(decision_document(review), end="")
            return
        if verb in ("decide", "record"):
            index = str(cast(int, args.item))
            words = cast(str, args.decision).strip()
            if review["claims"].get(index) != actor or not words:
                raise ReviewError("Recording a decision requires your current claim and a nonempty decision.")
            review["decisions"][index] = Decision(words=words, actions=cast(str, args.actions).strip())
            del review["claims"][index]
        elif verb == "add":
            add_items(review, item_list([cast(str, args.text)]), cast(int | AppendItems, args.after))
        elif verb == "split":
            item = cast(int, args.item)
            parts = item_list(cast(object, args.subitems))
            if review["claims"].get(str(item)) != actor or len(parts) < 2:
                raise ReviewError("Split your claimed item into at least two subitems.")
            if str(item) in review["decisions"]:
                raise ReviewError("A decided item cannot be split. Add the new items after it.")
            review["items"][item - 1] = parts[0]
            add_items(review, parts[1:], item)
        else:
            review["claims"] = {index: holder for index, holder in review["claims"].items() if holder != actor}
            del review["participants"][actor]
        _save(path, review)
        print(json.dumps({"remaining": remaining(review)}))


def codex_liveness(thread: str) -> SessionLiveness:
    """Find the process that runs a Codex thread. The Claude registry has no record of it."""
    observed = herdr.read_conversation(thread, "codex")
    if isinstance(observed, herdr.StoppedConversation):
        return sessions.SessionNotLive()
    if isinstance(observed, herdr.UnknownConversation):
        return sessions.SessionLivenessUnknown(observed.reason)
    if not observed.pids:
        return sessions.SessionLivenessUnknown(f"no process is known for Codex thread {thread}")
    pid = observed.pids[0]
    start = process_start.process_start(pid)
    return (sessions.LiveSessionProcess(pid, start.start) if isinstance(start, process_start.Started)
            else sessions.LiveSessionProcess(pid))


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    read_registry = cache(sessions.read_registry)

    def observe(session: str) -> SessionLiveness:
        observed = sessions.session_liveness(session, read_registry())
        return codex_liveness(session) if isinstance(observed, sessions.SessionNotLive) else observed

    try:
        caller = session_id(staff.caller_identity())
        store = ReviewStore(Path.home() / ".local/state/adhoc_review/.shared", observe)
        run(store, store.caller(caller), args)
    except (OSError, ValueError, KeyError, TypeError, staff.StaffRefused) as error:
        print(f"adhoc review: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
