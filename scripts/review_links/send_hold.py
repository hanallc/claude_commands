"""Store console saves until Undo or a recorded action ends each request.

A restart checks the receipts of interrupted actions before it releases pending requests.
A List stop keeps List sends pending. One timer retries them in due order.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import secrets
import stat
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast
from urllib.parse import urlsplit

from scripts.lib import conf
from scripts.review_links import press_order, save_fault, save_log
from scripts.lib.atomic_file import sync_folder, write_text_atomic
from scripts.list_stop import admission

HOLD_PATH = "/send-hold"
HOLD_HEADER = "X-Undo-Hold"
REQUEST_HEADER = "X-Undo-Request"
REPLAY_HEADER = "X-Undo-Replay"
# A tool that sends for an agent sets this header to "1". A POST without it is a save of nate.
AGENT_HEADER = "X-Console-Agent"
REPLAY_PROOF_HEADER = "X-Undo-Replay-Proof"
LIST_COMMIT_HEADER = "X-Undo-List-Commit"
HOLD_FOLDER = ".review-link-holds"
# Keep the body type, origin checks, agent mark, and receipt request for replay.
REVIEW_DELIVERY_RESULT_HEADER = "X-Review-Delivery-Result"
PICTURES_HEADER = "X-Save-Pictures"
PAGE_COPY_HEADER = "X-Save-Page-Copy"
# The page names the older presses of its browser that had no answer at the press.
OLDER_HEADER = "X-Save-Older"
REPLAY_HEADERS = frozenset((PICTURES_HEADER.lower(), PAGE_COPY_HEADER.lower(), OLDER_HEADER.lower(),
                            "x-review-save-attempt", "content-type", "origin", "host", "accept", AGENT_HEADER.lower(),
                            REVIEW_DELIVERY_RESULT_HEADER.lower()))
# The server waits this long after the browser's Undo time ends, so a late Undo click still wins.
RELEASE_GRACE_SECONDS = 1.0
RESULT_WAIT_SECONDS = 25.0
# The handler can still finish after this timeout.
REPLAY_TIMEOUT_SECONDS = 300.0
# A replay handler exits within this time after its answer. The result waits for the exit,
# so a page read after the result no longer hides the card of the send.
HANDLER_EXIT_SECONDS = 5.0
NO_TRACKED_PATHS: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Done:
    response: dict[str, object]
    status: int = 200
    kept: bool = False


@dataclass(frozen=True)
class NotDone:
    """No record confirms this save."""


@dataclass(frozen=True)
class Partly:
    missing: Literal["not-applied", "feedback", "owner-message", "words", "priority", "filing-receipt", "assignee-message"]


type Receipt = Done | NotDone | Partly
type Check = Callable[[str, Mapping[str, str], bytes, str], Receipt]


class StoreError(OSError):
    code: str = "console_down"


class MessagePending(OSError):
    """The server handled the save. Only its message to the producer waits."""


class AlertRoute(TypedDict):
    """Keep one recipient and key for all attempts to send an alert."""

    key: str
    recipient: str


class PendingFile(TypedDict):
    state: Literal["pending", "applying"]
    request_id: NotRequired[str]
    digest: NotRequired[str]
    path: str
    headers: dict[str, str]
    body: str
    due: float
    received: NotRequired[float]
    # The save log supplies these three fields when a POST replaces a damaged file.
    # Only the receipt check reads the first store. The order and the alerts use this POST.
    first_stored: NotRequired[float]
    log_result: NotRequired[Literal["applied", "kept by rule 3"]]
    log_reply: NotRequired[dict[str, object]]
    # The end of the last List stop, or of a failed alert. The time limit starts again there.
    approval_since: NotRequired[float]
    approval_alert: NotRequired[str]
    approval_route: NotRequired[AlertRoute]
    # The first of the tries in a row that the server could not apply.
    failed_since: NotRequired[float]
    accepted_list: NotRequired[Literal[True]]
    # The console token was valid when the server saved the send. A later server has another token.
    token_checked: NotRequired[Literal[True]]


class FiledSubmission(TypedDict):
    kind: Literal["submission"]
    submission: str


class ListPicture(TypedDict):
    kind: Literal["list"]
    keeper: str
    item: str
    # The question whose words were sent before the picture.
    question: NotRequired[str]


class ReviewPicture(TypedDict):
    kind: Literal["review"]
    row: str
    question: NotRequired[str]


class AnswerPicture(TypedDict):
    kind: Literal["answer"]
    image: str
    answer: str


class QuestionPicture(TypedDict):
    kind: Literal["question"]
    image: str
    question: str


class KillPicture(TypedDict):
    kind: Literal["kill"]
    reference: str
    recipient: str


class UnknownDestination(TypedDict):
    kind: Literal["unknown"]
    path: str


type PictureDestination = FiledSubmission | ListPicture | ReviewPicture | AnswerPicture | QuestionPicture | KillPicture | UnknownDestination


class StoredAlert(TypedDict):
    """Keep the one alert of a missing picture or a damaged file. `sent` holds the key of the confirmed alert."""

    since: float
    route: NotRequired[AlertRoute]
    sent: NotRequired[str]


class PictureBatch(TypedDict):
    count: int
    target: PictureDestination
    results: dict[str, dict[str, str]]
    page_copy_key: NotRequired[str]
    page_copy_checked: NotRequired[bool]
    page_copy_received: NotRequired[bool]
    alert: NotRequired[StoredAlert]


def unbound_page_copy(key: str, submission: str) -> None:
    raise StoreError(f"No capture store for {submission} and page copy {key}.")


def needs_copy_check(batch: PictureBatch) -> bool:
    return ("page_copy_key" in batch and not batch.get("page_copy_received") and not batch.get("page_copy_checked")
            and str(batch["count"]) not in batch["results"])


class ReplacedPresses(TypedDict):
    """An applied press and the older presses that had no answer when the user made it."""

    press: press_order.ListPress
    requests: list[str]


class ReleasedFile(TypedDict):
    kept: NotRequired[Literal[True]]
    log_offset: NotRequired[int]
    replaces: NotRequired[ReplacedPresses]
    pictures: NotRequired[PictureBatch]
    state: Literal["released"]
    status: int
    content_type: str
    body: str
    digest: NotRequired[str]
    released_at: float
    item: NotRequired[str]
    action: NotRequired[str]
    location: NotRequired[str]


class ConfirmedFile(TypedDict):
    replaces: NotRequired[ReplacedPresses]
    pictures: NotRequired[PictureBatch]
    state: Literal["confirmed"]
    digest: str
    confirmed_at: float
    # The facts of the reply. The field is absent if the reply did not prove the save.
    reply: NotRequired[dict[str, object]]


class UndoneFile(TypedDict):
    state: Literal["undone"]
    digest: NotRequired[str]
    undone_at: float


class ClosingFile(TypedDict):
    state: Literal["closing"]
    closed_at: float


class JoinedFile(TypedDict):
    state: Literal["joined"]
    hold: str
    joined_at: float


HoldFile = PendingFile | ReleasedFile | ConfirmedFile | UndoneFile | ClosingFile | JoinedFile


class NoHold(Enum):
    """The reason that a read gives no hold."""
    ABSENT = "absent"
    # The file can be the only copy of a press.
    DAMAGED = "damaged"
    # A temporary fault stopped the read.
    UNKNOWN = "unknown"


class HoldHeader(Enum):
    """The X-Send-Hold response header reports the hold status."""
    HELD = "held"
    PENDING = "pending"
    REFUSED = "refused"


class HeldFields(TypedDict):
    hold: str
    seconds: float


@dataclass(frozen=True)
class HeldResponse:
    status: int
    content_type: str
    body: bytes
    location: str = ""
    kept: bool = False
    fault: save_fault.SaveFault = save_fault.SaveFault.OTHER

    def needs_retry(self) -> bool:
        return self.status >= 500 or self._accepted_fields().get("outcome") in ("pending", "unknown") or self.waits_for_delivery()

    def waits_for_delivery(self) -> bool:
        """Say if the server applied the save and only its delivery waits."""
        return self._accepted_fields().get("pending") is True

    def _accepted_fields(self) -> dict[str, object]:
        """Read the reply of a save that has no final result. Each other reply gives no field."""
        if self.status != 202:
            return {}
        try:
            reply = cast(object, json.loads(self.body))
        except ValueError:
            return {}
        return cast(dict[str, object], reply) if isinstance(reply, dict) else {}


# The reply for a press that ended, if no fact proves that its words are saved.
CONFIRMED_BODY = b'{"hold_state": "confirmed"}'
# A Review reply starts with its mark, because the server then reads the rest from the record of the save.
REPLY_FACTS = ("review_save_record", "state", "saved", "outcome", "words_saved", "words_receipt", "keep_picture", "detail_closed",
               "unpark_outcome", "priority_outcome", "priority_request", "not_fixed_receipt", "words_delivery", "delivery",
               "delivery_pending")
KEPT_FACTS = ("applied", "kept", "action", "reason")


def reply_facts(response: HeldResponse) -> dict[str, object] | None:
    """Return the short facts of a reply that proves the save, without the words. Return None if the reply does not prove it."""
    if not 200 <= response.status < 300 or response.status == 202:
        return None
    try:
        reply = cast(object, json.loads(response.body))
    except ValueError:
        return None
    if not isinstance(reply, dict):
        return None
    fields = cast(dict[str, object], reply)
    kept = fields.get("kept") is True
    if ("hold_state" in fields or "send_failure" in fields or fields.get("pending") is True or fields.get("state") == "pending"
            or fields.get("saved") is False or fields.get("outcome", "saved") != "saved" or fields.get("words_receipt") is False
            or fields.get("words_delivery") in ("lost", "absent") or (fields.get("applied") is False and not kept)):
        return None
    return {name: fields[name] for name in REPLY_FACTS + (KEPT_FACTS if kept else ()) if name in fields}


@dataclass(frozen=True)
class FirstSave:
    """The oldest open save of an order group."""
    start: float
    saved: PendingFile
    failed_since: float | None
    waiting: int


@dataclass
class HoldTurn:
    """The thread that now changes a hold, and how many times it entered the turn."""
    thread: int
    depth: int = 0


@dataclass(frozen=True)
class UnsavedSend:
    """A send whose first write still runs. It keeps its place in the order, but no page shows it as saved."""
    due: float
    order: frozenset[str]
    outside_list: bool


@dataclass
class DirectSave:
    """The original HTTP handler owns this request until it finishes."""
    hold: str
    result: HeldResponse | HoldState = field(default_factory=lambda: HoldState.PENDING)
    # Review cards without a request ID end with the first reply.
    repeats_failure: bool = True
    follow_hold: bool = False
    reply_started: bool = False
    token_checked: bool = False

    def defer_reply(self, response: HeldResponse) -> bool:
        self.result = response
        return self.follow_hold and response.needs_retry()

    def finished(self) -> bool:
        return (isinstance(self.result, HeldResponse)
                and not (self.repeats_failure and self.result.needs_retry()))

    def save_applied(self) -> bool:
        """Say if the reply proves the save. The handler can still deliver its message."""
        result = self.result  # The handler can change it during this read.
        return isinstance(result, HeldResponse) and (result.waits_for_delivery() or result.status < 300 and not result.needs_retry())


@dataclass(frozen=True)
class ListCommit:
    path: str
    body: bytes
    proof: str


@dataclass(frozen=True)
class HoldReplayRefused:
    reason: str


@dataclass(frozen=True)
class HoldReplayUnconfirmed:
    reason: str = "The replay did not return a result."


type HoldReplayOutcome = HeldResponse | HoldReplayRefused | HoldReplayUnconfirmed
type Replay = Callable[[str, Mapping[str, str], bytes], HoldReplayOutcome]
type RecordedHoldReplay = HoldReplayOutcome
type RecordHoldReplay = Callable[[str, RecordedHoldReplay], HeldResponse]


def replay_response(_hold_id: str, outcome: RecordedHoldReplay) -> HeldResponse:
    return outcome if isinstance(outcome, HeldResponse) else failed(outcome.reason)


class HoldState(Enum):
    CONFIRMED = "confirmed"
    PENDING = "pending"
    UNDONE = "undone"
    MISSING = "missing"


class ReplayResultTiming(Enum):
    """Choose when a replay result can leave the server."""

    RELEASE_RESPONSE = "release response"
    LIST_HANDLER_EXIT = "List handler exit"


class UndoResult(Enum):
    UNDONE = "undone"
    ALREADY_SENT = "already sent"
    MISSING = "missing"


def result_keep_seconds() -> int:
    settings = conf.read_or_repository("review_links", missing_keys_from_repository=True)
    return settings.whole("save.result_keep_days") * 86400


def result_wait(page_limit_seconds: float | None = None) -> float:
    """Return how long a result read waits for a pending send.

    The answer comes before the page time limit ends, so the page knows that the send is still running.
    """
    if page_limit_seconds is None:
        try:
            page_limit_seconds = conf.read("review_links").whole("page_request_timeout_seconds")
        except (conf.Unusable, OSError):
            return 0.25
    return min(RESULT_WAIT_SECONDS, page_limit_seconds / 2)


def new_hold_id() -> str:
    return secrets.token_hex(12)


def valid_hold_id(text: str) -> bool:
    return len(text) == 24 and all(character in "0123456789abcdef" for character in text)


def action_id(request_id: str) -> str:
    """Use the hold ID in forms that need 32 hexadecimal digits."""
    return request_id.zfill(32) if valid_hold_id(request_id) else request_id


def failed(reason: str) -> HeldResponse:
    return HeldResponse(503, "application/json; charset=utf-8", json.dumps({"reason": reason}).encode("utf-8"))


def form_digest(path: str, body: bytes) -> str:
    return hashlib.sha256(path.encode() + b"\0" + body).hexdigest()


def draft_identity(body: bytes) -> bytes:
    """Ignore a renewed token when the server compares New item drafts."""
    try:
        draft = cast(dict[str, object], json.loads(body))
        del draft["token"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return body
    return json.dumps(draft, sort_keys=True).encode()


def replay_header(saved: PendingFile, name: str) -> str:
    return next((value for key, value in saved["headers"].items() if key.lower() == name.lower()), "")


def _refused(saved: ReleasedFile) -> bool:
    return 400 <= saved["status"] < 500


def released_file(response: HeldResponse) -> ReleasedFile:
    saved: ReleasedFile = {"state": "released", "status": response.status, "content_type": response.content_type,
                           "body": base64.b64encode(response.body).decode("ascii"), "released_at": time.time()}
    if response.location:
        saved["location"] = response.location
    return saved


def _orders_meet(first: frozenset[str], second: frozenset[str]) -> bool:
    """An order value that ends with `*` stands for each value with its prefix until its owner can be read."""
    return any(mine == theirs or (mine.endswith("/*") and theirs.startswith(mine[:-1]))
               or (theirs.endswith("/*") and mine.startswith(theirs[:-1]))
               for mine in first for theirs in second)


type PictureReceipt = Callable[[str, PendingFile, HeldResponse], PictureBatch]


class Holds:
    """Keep the saved sends of one server and release each one when its time ends.

    The pending ids, their timers and the releases in progress stay in memory, so an undo or a result wait for a
    pending send reads no file. A hold without a timer is read from its file: a result, an undone mark, or a send
    that the next server releases.

    `_lock` guards only the memory. `_turn` keeps the changes of one hold in order while the disk is slow.
    Take a turn before `_lock`. Do not write to the disk with `_lock` held.
    """

    def __init__(self, folder: Path, replay: Replay, *, record_replay: RecordHoldReplay = replay_response,
                 check: Check | None = None, picture_receipt: PictureReceipt | None = None,
                 other_paths: frozenset[str] = NO_TRACKED_PATHS,
                 tracked_paths: frozenset[str] = NO_TRACKED_PATHS) -> None:
        self._folder: Path = folder
        self._refusals: Path = folder.with_name(f"{folder.name}-refusals")
        # The sweep of the hold folder does not remove this file.
        self._damage_alerts: Path = folder.with_name(f"{folder.name}-damaged.json")
        self._damaged: dict[Path, StoredAlert] = self._read_damage_alerts()
        # This lock guards the damaged files and their alert file. Take no other lock with it.
        self._damage_lock: threading.Lock = threading.Lock()
        self._replay: Replay = replay
        self._check: Check | None = check
        self._picture_receipt: PictureReceipt | None = picture_receipt
        self._recovering: set[str] = set()
        self._read_retries: set[str] = set()
        self._retrying: set[str] = set()
        self._yielding: set[str] = set()
        self._retry_delays: dict[str, float] = {}
        self._targets: dict[str, save_log.Target] = {}
        self._order: dict[str, frozenset[str]] = {}
        # A save that waited behind another save starts its alert time when it comes first.
        self._behind: set[str] = set()
        self._first_since: dict[str, float] = {}
        # The alert check copies these times to the hold files, so a restart keeps them.
        self._failed_since: dict[str, float] = {}
        # The cause of the last failed try. After a restart, the next try gives it again.
        self._faults: dict[str, save_fault.SaveFault] = {}
        # The saves that the server applied. Only their delivery waits.
        self._applied: set[str] = set()
        self.list_stopped: bool = False
        # The alert time of each applied save that waits for a picture. The alert check reads no other hold file.
        self._picture_waits: dict[str, float] = {}
        # Take this lock before any hold turn or capture lock.
        self.page_copy_turn: threading.Lock = threading.Lock()
        self._page_copy_keys: dict[str, str] = {}
        self.missing_copy: Callable[[str, str], None] = unbound_page_copy
        # Each applied press with its older presses, from its hold file.
        self._replaces: dict[str, ReplacedPresses] = {}
        self._unwritten: dict[str, ReleasedFile] = {}
        self._confirmed_during_release: set[str] = set()
        self._record_outcome: RecordHoldReplay = record_replay
        self._lock: threading.Condition = threading.Condition()
        self._turns: dict[str, HoldTurn] = {}
        self._unsaved: dict[str, UnsavedSend] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._other_paths: frozenset[str] = other_paths
        self._waiting_for_list: set[str] = set()
        self._releasing: set[str] = set()
        self._active: dict[str, PendingFile] = {}
        self._direct: dict[str, DirectSave] = {}
        self._list_commits: dict[str, ListCommit] = {}
        # A replay to one of these paths carries a proof that its handler claims with replay_handler.
        self._tracked_paths: frozenset[str] = tracked_paths
        self._replay_proofs: dict[str, str] = {}
        # The replays in progress whose console token was valid when the server saved them.
        self._token_checked: set[str] = set()
        self._replay_handlers: dict[str, ReplayResultTiming] = {}
        # Results that the server could not write; the page reads them from memory.
        self._failed: dict[str, HeldResponse] = {}
        self._answering: int = 0
        self._stopping: bool = False

    @property
    def root(self) -> Path:
        """The store that the saves of these holds change."""
        return self._folder.parent

    def _file(self, hold_id: str) -> Path:
        return self._folder / f"{hold_id}.json"

    @contextmanager
    def _turn(self, hold_id: str) -> Generator[None]:
        """Let one thread at a time change this hold, so an older write cannot replace a newer one.

        The changes of other holds, and the reads, do not wait.
        """
        thread = threading.get_ident()
        with self._lock:
            _ = self._lock.wait_for(lambda: hold_id not in self._turns or self._turns[hold_id].thread == thread)
            turn = self._turns.setdefault(hold_id, HoldTurn(thread))
            turn.depth += 1
        try:
            yield
        finally:
            with self._lock:
                turn.depth -= 1
                if not turn.depth:
                    del self._turns[hold_id]
                    self._lock.notify_all()

    def _write(self, hold_id: str, saved: HoldFile) -> None:
        # A hold keeps the user's words and images, so only the owner can read it.
        if not self._folder.is_dir():
            self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            sync_folder(self._folder.parent)
        # A fixture takes its store lock before the turn. Confirmation can cancel a retry while it waits.
        with self._turn(hold_id):
            if saved["state"] == "pending" or saved["state"] == "applying":
                self._write_request(hold_id, saved)
                return
            with self._lock:
                if saved["state"] == "released" and hold_id in self._confirmed_during_release:
                    return
                text = json.dumps(saved)
            write_text_atomic(self._file(hold_id), text, new_file_mode=0o600)

    def _write_request(self, hold_id: str, saved: PendingFile) -> None:
        """Write a request that has no result yet. The caller has the turn of the hold."""
        kept: PendingFile = saved
        with self._lock:
            active = self._active.get(hold_id)
            if active is None and hold_id not in self._unsaved:
                # The send ended before this write.
                return
            if saved["state"] == "applying" and active is not None and active["state"] == "pending":
                # Preserve approval changes that arrived while the replay waited for the fixture.
                kept = {**active, "state": "applying", "request_id": hold_id}
            elif active is not None and saved is not active and (
                    "failed_since" in active
                    or any(name in saved for name in ("approval_since", "approval_route", "failed_since"))):
                if not self._unfinished(hold_id):
                    return
                kept = {**kept, "due": active["due"], "state": active["state"]}
            text = json.dumps(kept)
        write_text_atomic(self._file(hold_id), text, new_file_mode=0o600)
        with self._lock:
            if hold_id in self._active:
                self._active[hold_id] = kept

    def _request_on_disk(self, hold_id: str) -> bool:
        current = self._read_hold(self._file(hold_id))
        return not isinstance(current, NoHold) and current["state"] in ("pending", "applying")

    def _saved(self, path: Path) -> HoldFile | NoHold:
        """Report a failed read as a result, so that a scan continues with the other files."""
        try:
            return self._read_hold(path)
        except StoreError as error:
            print(f"review-links send hold {path.name}: {error}", file=sys.stderr)
            return NoHold.UNKNOWN

    def _read_hold(self, path: Path) -> HoldFile | NoHold:
        """Read one file and remember it if it is damaged. A temporary read fault changes nothing."""
        saved = self._parse_hold(path)
        self._track_damage(path, saved)
        return saved

    def _track_damage(self, path: Path, saved: HoldFile | NoHold) -> None:
        """Start the alert time at the last write of a damaged file. Forget a file that is gone or readable."""
        with self._damage_lock:
            if saved is NoHold.DAMAGED:
                if path not in self._damaged:
                    with suppress(OSError):
                        self._damaged[path] = {"since": path.stat().st_mtime}
            elif path in self._damaged:
                del self._damaged[path]
                try:
                    self._write_damage_alerts(self._damaged)
                except OSError as error:
                    print(f"review-links damaged send holds: {error}", file=sys.stderr)

    def _read_damage_alerts(self) -> dict[Path, StoredAlert]:
        try:
            alerts = cast(object, json.loads(self._damage_alerts.read_text(encoding="utf-8")))
            if not isinstance(alerts, dict):
                raise ValueError("The alert state is not an object.")
            # A start finds a damaged file again if its entry has a wrong shape.
            return {self.root / name: cast(StoredAlert, cast(object, alert))
                    for name, alert in cast(dict[str, object], alerts).items()
                    if isinstance(alert, dict) and isinstance(cast(dict[str, object], alert).get("since"), (int, float))}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            # The key of an alert does not change, so the sender skips an alert that it already sent.
            print(f"review-links damaged send holds: {error}", file=sys.stderr)
            return {}

    def _write_damage_alerts(self, alerts: Mapping[Path, StoredAlert]) -> None:
        names = {str(path.relative_to(self.root)): alert for path, alert in alerts.items()}
        write_text_atomic(self._damage_alerts, json.dumps(names), new_file_mode=0o600)

    def damaged_files(self) -> dict[Path, StoredAlert]:
        """Return each damaged file whose alert is not sent."""
        with self._damage_lock:
            return {path: alert.copy() for path, alert in self._damaged.items() if "sent" not in alert}

    def still_damaged(self, path: Path) -> bool:
        """Read the file again. A new POST or a person can replace it."""
        return self._saved(path) is NoHold.DAMAGED

    def update_damage_alert(self, path: Path, alert: StoredAlert) -> bool:
        """Save the alert outside the damaged file. Return whether the file is still damaged."""
        with self._damage_lock:
            if path not in self._damaged:
                return False
            alerts = {**self._damaged, path: alert.copy()}
            self._write_damage_alerts(alerts)
            self._damaged = alerts
            return True

    def _parse_hold(self, path: Path) -> HoldFile | NoHold:
        try:
            saved = cast(HoldFile, json.loads(path.read_text(encoding="utf-8")))
            if saved["state"] == "joined":
                if valid_hold_id(saved["hold"]) and saved["hold"] != path.stem:
                    return saved
            elif saved["state"] == "pending" or saved["state"] == "applying":
                _ = urlsplit(saved["path"])
                _ = base64.b64decode(saved["body"], validate=True)
                if not math.isfinite(saved["due"]) or not isinstance(cast(object, saved["headers"]), dict):
                    raise ValueError("Invalid deadline or headers.")
                return saved
            elif saved["state"] in ("released", "confirmed", "undone", "closing"):
                if saved["state"] == "released":
                    _ = (saved["status"] + saved["released_at"], saved["content_type"],
                         base64.b64decode(saved["body"], validate=True))
                return saved
        except FileNotFoundError:
            return NoHold.ABSENT
        except OSError as error:
            raise StoreError(str(error)) from error
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError) as error:
            print(f"review-links send hold {path.name}: {error}", file=sys.stderr)
            return NoHold.DAMAGED
        print(f"review-links send hold {path.name}: unknown state", file=sys.stderr)
        return NoHold.DAMAGED

    @contextmanager
    def answering(self) -> Generator[None]:
        """Finish a write during shutdown. The next process releases the request."""
        with self._lock:
            self._answering += 1
        try:
            yield
        finally:
            with self._lock:
                self._answering -= 1
                self._lock.notify_all()

    def has_hold(self, hold_id: str) -> bool:
        """Check for a saved request when the current Undo time is zero."""
        with self._lock:
            if hold_id in self._active or hold_id in self._failed:
                return True
        saved = self._existing(hold_id)
        return not isinstance(saved, NoHold) and saved["state"] != "closing"

    def reported_damage(self, hold_id: str) -> bool:
        """Use the last read to skip the receipt check for ordinary presses."""
        with self._damage_lock:
            return self._file(hold_id) in self._damaged or self._refusals / f"{hold_id}.json" in self._damaged

    def damaged_hold(self, hold_id: str) -> bool:
        """Check the current file, including a refusal that takes precedence."""
        return self._existing(hold_id) is NoHold.DAMAGED

    def knows_hold(self, hold_id: str) -> bool:
        """Check if this server has the hold, also while its first write or its join still runs."""
        with self._lock:
            if hold_id in self._turns:
                return True
        return self.has_hold(hold_id)

    def _existing(self, hold_id: str) -> HoldFile | NoHold:
        refusal = self._refusals / f"{hold_id}.json"
        try:
            _ = refusal.stat()
        except FileNotFoundError:
            return self._read_hold(self._file(hold_id))
        except OSError as error:
            raise StoreError(str(error)) from error
        return self._read_hold(refusal)

    def fault(self, hold_id: str) -> save_fault.SaveFault | None:
        """Name the cause if the last try of this save failed. A save that waits only for its delivery did not fail."""
        with self._lock:
            if hold_id not in self._failed_since:
                return None
            # After a restart, the hold file has only the time of the failure.
            return self._faults.get(hold_id, save_fault.SaveFault.OTHER)

    def save_applied(self, hold_id: str) -> bool:
        """Say if the server applied this save and only its delivery waits. After a restart, the next try gives it again."""
        with self._lock:
            direct = self._direct.get(hold_id)
            return hold_id in self._applied or (direct is not None and direct.save_applied())

    def canonical_hold_id(self, hold_id: str, *, wait: float | None = None) -> str:
        """Return the original hold ID for a request that joined it.

        Wait only for a write that can be a join. Raise TimeoutError if that write does not end in the wait time.
        """
        deadline = None if wait is None else time.monotonic() + wait

        def own_hold() -> bool:
            return hold_id in self._active or hold_id in self._failed or hold_id in self._unsaved

        while True:
            with self._lock:
                if own_hold():
                    return hold_id
                writing = hold_id in self._turns
            saved = self._existing(hold_id)
            if not isinstance(saved, NoHold) and saved["state"] == "joined":
                return saved["hold"]
            # A join replaces only an absent file or a "closing" mark. A new press can replace a damaged file.
            if not writing or not isinstance(saved, NoHold) and saved["state"] != "closing":
                return hold_id
            with self._lock:
                if not self._lock.wait_for(lambda: own_hold() or hold_id not in self._turns,
                                           None if deadline is None else deadline - time.monotonic()):
                    raise TimeoutError("The write of this request did not end.")

    def _held_fields(self, hold_id: str) -> HeldFields:
        with self._lock:
            timer = self._timers.get(hold_id)
            seconds = (max(0.0, self._active[hold_id]["due"] - RELEASE_GRACE_SECONDS - time.time())
                       if timer is not None and not timer.finished.is_set() else 0.0)
        return {"hold": hold_id, "seconds": seconds}

    def _join(self, request_id: str, hold_id: str) -> HeldFields:
        """Save the joined request before returning the shared hold."""
        if request_id:
            self._write(request_id, {"state": "joined", "hold": hold_id, "joined_at": time.time()})
        return self._held_fields(hold_id)

    new_item_paths: frozenset[str] = NO_TRACKED_PATHS

    def _matches_request(self, existing: HoldFile, path: str, body: bytes, digest: str) -> bool:
        previous = existing.get("digest")
        if previous == digest:
            return True
        # Main hashed the complete body. Only an unfinished hold still has its original token.
        if path in self.new_item_paths and previous == form_digest(path, body):
            return True
        if existing["state"] == "pending" or existing["state"] == "applying":
            original = base64.b64decode(existing["body"])
            if existing["path"] == path and path in self.new_item_paths:
                if form_digest(path, draft_identity(original)) == digest:
                    return True
            if not previous:
                previous = form_digest(existing["path"], original)
        return not previous or previous == digest

    def last_other_send(self, path: str, body: bytes, items: frozenset[str]) -> str:
        """Name the latest save of these items that is not this same form. An unread log makes the form a new send."""
        digest = form_digest(path, body)
        named = (items | {save_log.target(path, body).item}) - {""}
        try:
            for request in save_log.sends(self._folder.parent, named):
                with self._lock:
                    direct = self._direct.get(request)
                if (direct is not None and isinstance(direct.result, HeldResponse) and 400 <= direct.result.status < 500
                        and not direct.result.kept):
                    # The direct save can have a result before it writes the hold file.
                    continue
                if request not in save_log.sends(self._folder.parent, named):
                    continue
                # The hold file can show an undo or a refusal before the log records it.
                saved = self._existing(request)
                if isinstance(saved, NoHold):
                    return request
                if saved["state"] == "undone" or saved.get("digest") == digest:
                    continue
                if saved["state"] == "released" and saved["status"] >= 400 and not saved.get("kept"):
                    # Only the log identifies words that rule 3 kept in older files.
                    if save_log.last_records(self._folder.parent, [request])[request].result != "kept by rule 3":
                        continue
                return request
        except OSError as error:
            print(f"review-links save log: {error}", file=sys.stderr)
            return new_hold_id()
        return ""

    def request_key(self, request: str, path: str, body: bytes, *, identity: bytes = b"") -> str:
        """Choose the hold before the server reserves an action receipt."""
        if not request:
            return new_hold_id()
        with self._lock:
            active = self._active.get(request)
        existing = active or self._existing(request)
        if isinstance(existing, NoHold) or existing["state"] in ("closing", "joined"):
            return request
        digest = form_digest(path, identity or body)
        if not self._matches_request(existing, path, body, digest):
            return hashlib.sha256((request + digest).encode()).hexdigest()[:24]
        return request

    def _claim_direct(self, key: str) -> bool:
        """Mark the save as started for its own handler. Return False when its timer must send it."""
        with self._turn(key):
            with self._lock:
                if self._stopping or key not in self._timers or not self._may_start(key):
                    return False
                if self._active[key]["state"] != "pending":
                    # A press that replaces a damaged file is `applying`. Its release checks the receipt first.
                    return False
                applying: PendingFile = {**self._active[key], "state": "applying"}
            try:
                self._write(key, applying)
            except OSError as error:
                print(f"review-links direct save {key}: {error}", file=sys.stderr)
                return False
            with self._lock:
                timer = self._timers.pop(key, None)
                if timer is None:
                    # The Undo of a fixture took the timer during the write.
                    return False
                timer.cancel()
                self._releasing.add(key)
                return True

    @contextmanager
    def direct(self, path: str, headers: Mapping[str, str], body: bytes, request_id: str, *,
               token_checked: bool = False, identity: bytes = b"") -> Generator[DirectSave | HeldFields]:
        """Store a zero-delay save. Use the original handler when no earlier action must finish first."""
        # The timer of the new hold waits for this turn, so it cannot send the save first.
        with self._turn(request_id):
            existing = self.has_hold(request_id)
            held = self.hold(path, headers, body, 0, request_id=request_id, token_checked=token_checked,
                             immediate=True, identity=identity)
            key = held["hold"]
            claimed = not existing and self._claim_direct(key)
        if not claimed:
            yield held
            return
        action = DirectSave(key, token_checked=token_checked)
        with self._lock:
            self._direct[key] = action
        try:
            yield action
        finally:
            try:
                if isinstance(action.result, HeldResponse) and action.finished():
                    self._record_replay(key, action.result)
                else:
                    self._retry_reply(key, action.result if isinstance(action.result, HeldResponse) else None)
            finally:
                with self._lock:
                    del self._direct[key]
                    self._releasing.remove(key)
                    self._finish_release(key)
                    self._lock.notify_all()

    def received(self, hold_id: str) -> float:
        with self._lock:
            saved = self._active[hold_id]
            return saved.get("received", saved["due"])

    def hold(self, path: str, headers: Mapping[str, str], body: bytes, seconds: float, *,
             request_id: str = "", accepted_list: bool = False,
             token_checked: bool = False, immediate: bool = False, identity: bytes = b"") -> HeldFields:
        """Save a send or return its existing hold with the remaining Undo time.

        The return comes after the write. A second request with the same ID waits for that write.
        """
        hold_id = request_id or new_hold_id()
        if not valid_hold_id(hold_id):
            raise ValueError("Invalid hold id")
        saved: PendingFile = {
            "state": "pending", "path": path, "body": base64.b64encode(body).decode("ascii"),
            "headers": {name: value for name, value in headers.items() if name.lower() in REPLAY_HEADERS},
            "received": time.time(), "due": time.time() + (0 if immediate else seconds + RELEASE_GRACE_SECONDS)}
        if token_checked:
            saved["token_checked"] = True
        if accepted_list:
            saved["accepted_list"] = True
        digest = form_digest(path, identity or body)
        saved["digest"] = digest
        while True:
            with self._turn(hold_id):
                with self._lock:
                    active = self._active.get(hold_id)
                existing = active or self._existing(hold_id)
                if isinstance(existing, NoHold) or existing["state"] == "closing":
                    if existing is NoHold.DAMAGED:
                        try:
                            last = save_log.last_records(self.root, (hold_id,))[hold_id]
                            same_press = last.target == save_log.target(path, body)
                            if same_press and last.result == "undone":
                                self._write(hold_id, {"state": "undone", "digest": digest, "undone_at": time.time()})
                                return {"hold": hold_id, "seconds": 0}
                        except OSError as error:
                            # Without the log, the server cannot know if the action ran. The browser tries again.
                            raise StoreError(str(error)) from error
                        # The action possibly ran. Check its receipt at once, and give no Undo time.
                        saved["state"] = "applying"
                        if same_press and last.stored:
                            saved["first_stored"] = last.stored
                        if same_press and (last.result == "applied" or last.result == "kept by rule 3"):
                            saved["log_result"] = last.result
                            if last.reply is not None:
                                saved["log_reply"] = last.reply
                    if not isinstance(existing, NoHold) or existing is NoHold.DAMAGED:
                        saved["due"] = time.time()
                        seconds = 0
                    saved["request_id"] = hold_id
                    self._store(hold_id, saved, save_log.target(path, body))
                    return {"hold": hold_id, "seconds": seconds}
                if existing["state"] == "joined":
                    return self._held_fields(existing["hold"])
                if self._matches_request(existing, path, body, digest):
                    if active is None and (existing["state"] == "pending" or existing["state"] == "applying"):
                        # The write replaced the file, but its first request failed before the timer started.
                        try:
                            sync_folder(self._folder)
                        except OSError as error:
                            raise StoreError(str(error)) from error
                        self._schedule(hold_id, existing)
                    return self._held_fields(hold_id)
            hold_id = hashlib.sha256((hold_id + digest).encode()).hexdigest()[:24]

    def _store(self, hold_id: str, saved: PendingFile, target: save_log.Target) -> None:
        """Write a new send, then start its timer. The caller has the turn of the hold."""
        with self._lock:
            self._targets[hold_id] = target
        try:
            unsaved = UnsavedSend(saved["due"], self.order_values(hold_id, saved),
                                  urlsplit(saved["path"]).path in self._other_paths)
            with self._lock:
                self._unsaved[hold_id] = unsaved
                self._lock.notify_all()
            try:
                self._write(hold_id, saved)
            except OSError as error:
                raise StoreError(str(error)) from error
            save_log.record(self._folder.parent, hold_id, target, "stored", saved["due"])
            self._schedule(hold_id, saved)
        finally:
            with self._lock:
                _ = self._unsaved.pop(hold_id, None)
                if hold_id not in self._active:
                    _ = self._targets.pop(hold_id, None)
                self._lock.notify_all()

    def _unfinished(self, key: str) -> bool:
        return (key not in self._unwritten and key not in self._confirmed_during_release
                and (key not in self._direct or not self._direct[key].finished()))

    def open_saves(self) -> dict[str, PendingFile]:
        with self._lock:
            return {key: saved.copy() for key, saved in self._active.items()
                    if self._unfinished(key)}

    def _retry_later(self, hold_id: str, fault: save_fault.SaveFault | None) -> None:
        """Repeat the save. A reply that waits for a delivery proves that the server applied the save."""
        with self._lock:
            self._retrying.add(hold_id)
            if fault is not None:
                _ = self._failed_since.setdefault(hold_id, time.time())
                self._faults[hold_id] = fault
            else:
                self._forget_failure(hold_id)

    def _forget_failure(self, hold_id: str) -> None:
        _ = self._failed_since.pop(hold_id, None)
        _ = self._faults.pop(hold_id, None)

    def _retry_reply(self, hold_id: str, reply: HeldResponse | None) -> None:
        """Repeat the save. Only a pending reply keeps its place in the order and ends the failed time."""
        with self._lock:
            pending = reply is not None and reply.status == 202
            if pending:
                self.pending_retry(hold_id)
            if reply is not None and reply.waits_for_delivery():
                self._applied.add(hold_id)
            fault = reply.fault if reply is not None else save_fault.SaveFault.OTHER
            self._retry_later(hold_id, None if pending else fault)

    def first_saves(self) -> dict[str, FirstSave]:
        """Return the oldest open save of each order group and the start of its alert time."""
        with self._lock:
            # As in `_ready`, a save that yields waits for each other save of its group.
            keys = sorted((key for key in self._active if self._unfinished(key)),
                          key=lambda key: (key in self._yielding, self._active[key]["due"]))
            groups: dict[str, list[str]] = {}
            for key in keys:
                before = [group for group in groups.values() if any(self._shares_order(key, earlier) for earlier in group)]
                for group in before:
                    group.append(key)
                if not before:
                    groups[key] = [key]
            first = list(groups)
            now = time.time()
            self._first_since = {key: self._first_since.get(key, now if key in self._behind else self.received(key))
                                 for key in first}
            self._behind = set(keys) - set(first)
            return {key: FirstSave(max(self._first_since[key], self._active[key].get("approval_since", 0.0)),
                                   self._active[key].copy(), self._failed_since.get(key), len(group) - 1)
                    for key, group in groups.items()}

    def _shares_order(self, key: str, other: str) -> bool:
        return (self._outside_list(key) == self._outside_list(other)
                and _orders_meet(self._order[key], self._order[other]))

    def update_approval(self, key: str, snapshot: PendingFile) -> bool:
        """Keep the alert with the open press. A result always takes precedence."""
        with self._turn(key):
            with self._lock:
                saved = self._active.get(key)
                if saved is None or not self._unfinished(key):
                    return False
                unchanged = snapshot == saved
            # A send stays active for a short time after its result is on the disk.
            if not self._request_on_disk(key):
                return False
            if unchanged:
                return True
            self._write(key, snapshot)
            with self._lock:
                active = self._active.get(key)
                return (active is not None and self._unfinished(key)
                        and active.get("approval_route") == snapshot.get("approval_route")
                        and active.get("approval_since") == snapshot.get("approval_since"))

    def active_bodies(self, path: str) -> tuple[bytes, ...]:
        """Return the bodies of unfinished sends for this path.

        A send that is not on the disk yet is absent, because a restart would not have it.
        A direct save sets its result before the reply leaves. A page read after the reply shows the card.
        """
        with self._lock:
            finished = {key for key, action in self._direct.items() if action.finished()}
            bodies = [saved.get("body", "") for key, saved in self._active.items()
                      if saved.get("path") == path and key not in finished]
        decoded: list[bytes] = []
        for body in bodies:
            try:
                decoded.append(base64.b64decode(body))
            except (TypeError, ValueError):
                continue
        return tuple(decoded)

    @contextmanager
    def list_commit_handler(self, hold_id: str, path: str, proof: str) -> Generator[bytes | None]:
        """Give the accepted body to one handler and keep its hold active until it exits."""
        body = None
        with self._lock:
            commit = self._list_commits.get(hold_id)
            if commit is not None and path == commit.path and secrets.compare_digest(proof.encode(), commit.proof.encode()):
                del self._list_commits[hold_id]
                self._replay_handlers[hold_id] = ReplayResultTiming.LIST_HANDLER_EXIT
                body = commit.body
        try:
            yield body
        finally:
            if body is not None:
                self._finish_replay_handler(hold_id)

    def _finish_replay_handler(self, hold_id: str) -> None:
        with self._lock:
            del self._replay_handlers[hold_id]
            if hold_id not in self._releasing:
                self._finish_release(hold_id)
            self._lock.notify_all()

    def has_checked_token(self, proof: str) -> bool:
        """Report if this request replays a send whose console token was valid when the server saved it."""
        hold_id, _, secret = proof.partition(".")
        with self._lock:
            expected = self._replay_proofs.get(hold_id)
            return (hold_id in self._token_checked and expected is not None
                    and secrets.compare_digest(secret.encode(), expected.encode()))

    @contextmanager
    def replay_handler(self, proof: str) -> Generator[bool]:
        """Keep a claimed replay active until its handler exits."""
        hold_id, _, secret = proof.partition(".")
        with self._lock:
            expected = self._replay_proofs.get(hold_id)
            accepted = expected is not None and secrets.compare_digest(secret.encode(), expected.encode())
            if accepted:
                del self._replay_proofs[hold_id]
                self._replay_handlers[hold_id] = ReplayResultTiming.RELEASE_RESPONSE
        try:
            yield accepted
        finally:
            if accepted:
                self._finish_replay_handler(hold_id)

    def shared_values(self, saved: PendingFile) -> frozenset[str]:
        """A server can add values that several items share."""
        del saved
        return frozenset()

    def list_press(self, path: str, body: bytes) -> press_order.ListPress | None:
        """A server can describe a List press. Only a described press can replace an older press."""
        del path, body
        return None

    def late_press(self, hold_id: str, path: str, body: bytes) -> press_order.Answer:
        """Tell what the newer presses that already applied do to this press."""
        with self._lock:
            newer = [applied["press"] for applied in self._replaces.values() if hold_id in applied["requests"]]
        older = self.list_press(path, body) if newer else None
        if older is None:
            return press_order.Answer.APPLIES
        return max(press_order.answer(press, older) for press in newer)

    def order_values(self, hold_id: str, saved: PendingFile) -> frozenset[str]:
        """Return the values that put this request behind each earlier request with one of them."""
        # A status request can read the saved words while the owner message waits.
        item = "" if urlsplit(saved["path"]).path == "/console/review-save-failure" else self._targets[hold_id].item
        shared = self.shared_values(saved)
        return shared | {item} if item else shared

    def _schedule(self, hold_id: str, saved: PendingFile) -> None:
        with self._lock:
            self._active[hold_id] = saved
            if hold_id not in self._targets:
                self._targets[hold_id] = save_log.target(saved["path"], base64.b64decode(saved["body"]))
            unsaved = self._unsaved.pop(hold_id, None)
            self._order[hold_id] = unsaved.order if unsaved is not None else self.order_values(hold_id, saved)
            if "failed_since" in saved:
                _ = self._failed_since.setdefault(hold_id, saved["failed_since"])
            self._start_timer(hold_id, 0 if saved["state"] == "applying" else max(0.0, saved["due"] - time.time()))

    def _start_timer(self, hold_id: str, seconds: float) -> None:
        timer = threading.Timer(seconds, self._release, (hold_id,))
        timer.daemon = True
        self._timers[hold_id] = timer
        timer.start()

    def undo(self, hold_id: str) -> UndoResult:
        """Cancel a send that the server has not released.

        An undone mark replaces the saved words, so a repeated undo, after a lost answer, still says undone.
        The mark is written before the timer stops, so a failed write raises OSError and the send still leaves.
        """
        # A timer that ends during the write waits for this turn. Then it finds no hold to send.
        with self._turn(hold_id):
            waiting: tuple[PendingFile, save_log.Target] | None = None
            with self._lock:
                if hold_id in self._timers:
                    if self._active[hold_id]["state"] == "applying":
                        return UndoResult.ALREADY_SENT
                    waiting = self._active[hold_id], self._targets[hold_id]
                elif hold_id in self._releasing or hold_id in self._replay_handlers or hold_id in self._failed:
                    return UndoResult.ALREADY_SENT
            if waiting is not None:
                pending, target = waiting
                undone: UndoneFile = {"state": "undone", "undone_at": time.time()}
                if digest := pending.get("digest"):
                    undone["digest"] = digest
                self._write(hold_id, undone)
                save_log.record(self._folder.parent, hold_id, target, "undone", pending["due"])
                with self._lock:
                    if timer := self._timers.pop(hold_id, None):
                        timer.cancel()
                    _ = self._retry_delays.pop(hold_id, None)
                    self._forget_failure(hold_id)
                    del self._active[hold_id]
                    del self._targets[hold_id]
                    del self._order[hold_id]
                    self._lock.notify_all()
                return UndoResult.UNDONE
            saved = self._existing(hold_id)
        if isinstance(saved, NoHold) or saved["state"] in ("closing", "joined"):
            return UndoResult.MISSING
        return UndoResult.UNDONE if saved["state"] == "undone" else UndoResult.ALREADY_SENT

    def send_now(self, hold_id: str, *, expect_post: bool = False) -> bool:
        """Release a pending send or record that its POST must send at once."""
        with self._turn(hold_id):
            with self._lock:
                timer = self._timers.get(hold_id)
                active = self._active.get(hold_id)
                if timer is None and (not expect_post or active is not None or hold_id in self._failed):
                    return False
                if active is not None and active["state"] == "pending":
                    active["due"] = min(active["due"], time.time())
            if timer is None:
                saved = self._existing(hold_id)
                if saved is NoHold.ABSENT:
                    self._write(hold_id, {"state": "closing", "closed_at": time.time()})
                    return True
                # Keep a damaged file. Its POST has the complete press and can replace it.
                return not isinstance(saved, NoHold) and saved["state"] == "closing"
            if active is not None and active["state"] == "pending":
                try:
                    self._write(hold_id, active)
                except OSError as error:
                    print(f"review-links send now {hold_id}: {error}", file=sys.stderr)
            timer.cancel()
        threading.Thread(target=self._release, args=(hold_id,), daemon=True).start()
        return True

    def stop_if_idle(self) -> bool:
        """Stop all holds when no replay or write runs and no hold request is answered. Return whether they stopped.

        A timer that fires after the stop leaves its file pending, and the next server sends it.
        """
        with self._lock:
            if not self._stopping:
                self._stopping = not (self._releasing or self._replay_handlers or self._answering or self._turns)
            if self._stopping:
                self._lock.notify_all()
            return self._stopping

    def stop_when_idle(self, timeout: float) -> bool:
        """Wait until no replay runs and no hold request is answered, then stop all holds."""
        with self._lock:
            return self._lock.wait_for(self.stop_if_idle, timeout)

    def pending_retry(self, hold_id: str) -> None:
        """Keep the request in order after a pending reply."""
        self._retrying.add(hold_id)

    def _ready(self, hold_id: str) -> bool:
        """Give interrupted actions one attempt first within their admission group."""
        outside = self._outside_list(hold_id)
        if self._recovering:
            recovering = (key for key in self._active if key in self._recovering and self._outside_list(key) == outside)
            first = min(recovering, key=lambda key: self._active[key]["due"], default="")
            if first:
                return hold_id == first
        keys = self._order[hold_id]
        if not keys:
            return True
        group = (key for key in self._active if not keys.isdisjoint(self._order[key])
                 and self._outside_list(key) == outside)
        first = ""
        for key in group:
            if key in self._yielding:
                if key not in self._timers:
                    return False
                continue
            if not first or self._active[key]["due"] < self._active[first]["due"]:
                first = key
        return not first or first == hold_id

    def _may_start(self, hold_id: str) -> bool:
        """An earlier send of the same order group applies first, also while its first write still runs."""
        return self._ready(hold_id) and not any(
            unsaved.due < self._active[hold_id]["due"] and unsaved.outside_list == self._outside_list(hold_id)
            and _orders_meet(unsaved.order, self._order[hold_id]) for unsaved in self._unsaved.values())

    def wait_for_recovery(self) -> None:
        """Let other startup workers wait without blocking the HTTP listener."""
        with self._lock:
            _ = self._lock.wait_for(lambda: self._stopping or not self._recovering)

    def _release(self, hold_id: str) -> None:
        try:
            self._try_release(hold_id)
        except Exception as error:
            print(f"review-links send hold {hold_id}: {error}", file=sys.stderr)
            with self._lock:
                if not self._may_release(hold_id) or hold_id in self._waiting_for_list:
                    return
                self._recovering.discard(hold_id)
                self._retry_later(hold_id, save_fault.of(error))
                self._finish_release(hold_id)
                self._lock.notify_all()

    def _may_release(self, hold_id: str) -> bool:
        """Check that this thread can still release the hold. The caller has `_lock`.

        A direct save can cancel this timer and start a retry timer while this thread waits.
        """
        caller = threading.current_thread()
        timer = self._timers.get(hold_id)
        return not self._stopping and timer is not None and (not isinstance(caller, threading.Timer) or timer is caller)

    def _try_release(self, hold_id: str) -> None:
        """Wait outside List admission so a stop can drain active writers."""
        with self._lock:
            _ = self._lock.wait_for(lambda: not self._may_release(hold_id) or self._may_start(hold_id))
            if not self._may_release(hold_id):
                return
            if hold_id in self._waiting_for_list:
                return
            other = self._outside_list(hold_id)
        if other:
            self._release_admitted(hold_id)
            return
        with admission.operation(wait=False) as entered:
            if entered is admission.Admission.ADMITTED:
                self._release_admitted(hold_id)
                return
            with self._lock:
                if not self._may_release(hold_id):
                    return
                if not self._waiting_for_list:
                    self._retry_list(admission.poll_seconds())
                # Include overdue timers that have not run yet, also after a restart.
                now = time.time()
                self._waiting_for_list.add(hold_id)
                self._waiting_for_list.update(key for key in self._timers
                                              if self._active[key]["due"] <= now and not self._outside_list(key)
                                              and key not in self._retry_delays)

    def _outside_list(self, hold_id: str) -> bool:
        return urlsplit(self._active[hold_id]["path"]).path in self._other_paths

    def _retry_list(self, delay: float) -> None:
        timer = threading.Timer(delay, self._drain_list)
        timer.daemon = True
        timer.start()

    def _drain_list(self) -> None:
        """Keep one retry timer for the stop. Undo can still remove a waiting timer."""
        first = ""
        try:
            with self._lock:
                if self._stopping:
                    return
                # The timer map keeps arrival order. Recovery inserts equal times in ID order.
                self._waiting_for_list.intersection_update(self._timers)
                waiting = (key for key in self._timers if key in self._waiting_for_list and self._may_start(key))
                first = min(waiting, key=lambda key: self._active[key]["due"], default="")
                if not first:
                    if self._waiting_for_list:
                        self._retry_list(admission.poll_seconds())
                    return
            with admission.operation(wait=False) as entered:
                if entered is admission.Admission.STOPPED:
                    with self._lock:
                        if not self._stopping:
                            self._retry_list(admission.poll_seconds())
                    return
                self._release_admitted(first, after_stop=True)
        except Exception as error:
            print(f"review-links List admission {first}: {error}", file=sys.stderr)
            with self._lock:
                self._recovering.discard(first)
                self._lock.notify_all()
                if self._waiting_for_list and not self._stopping:
                    self._retry_list(1)
            return
        with self._lock:
            self._waiting_for_list.discard(first)
            if self._waiting_for_list and not self._stopping:
                self._retry_list(0)

    def _release_admitted(self, hold_id: str, *, after_stop: bool = False) -> None:
        with self._lock:
            # Wait for a running change, but take no turn. A turn would keep a server from its stop.
            _ = self._lock.wait_for(lambda: hold_id not in self._turns)
            if not after_stop and (hold_id in self._waiting_for_list or not self._may_release(hold_id)):
                return
            if self._stopping or hold_id not in self._timers:
                return
            # A new save can claim the item while a retry enters List admission.
            if hold_id in self._yielding and not self._ready(hold_id):
                self._waiting_for_list.discard(hold_id)
                self._start_timer(hold_id, 0)
                return
            del self._timers[hold_id]
            self._releasing.add(hold_id)
            released = self._unwritten.get(hold_id)
        answered = False
        try:
            if released:
                with self._turn(hold_id):
                    self._write(hold_id, released)
                    with self._lock:
                        _ = self._unwritten.pop(hold_id, None)
                        _ = self._failed.pop(hold_id, None)
            else:
                answered = self._send(hold_id)
        except Exception as error:
            print(f"review-links send hold {hold_id}: {error}", file=sys.stderr)
            self._retry_later(hold_id, save_fault.of(error))
        finally:
            with self._lock:
                if answered:
                    _ = self._lock.wait_for(lambda: hold_id not in self._replay_handlers, HANDLER_EXIT_SECONDS)
                if hold_id in self._confirmed_during_release:
                    self._confirmed_during_release.remove(hold_id)
                    self._retrying.discard(hold_id)
                self._recovering.discard(hold_id)
                self._releasing.remove(hold_id)
                _ = self._replay_proofs.pop(hold_id, None)
                self._token_checked.discard(hold_id)
                if hold_id not in self._replay_handlers:
                    self._finish_release(hold_id)
                self._lock.notify_all()

    def _finish_release(self, hold_id: str) -> None:
        if hold_id in self._retrying:
            self._retrying.remove(hold_id)
            try:
                settings = conf.read_or_repository("review_links", missing_keys_from_repository=True)
                delay = settings.whole("save.retry_seconds")
            except (conf.Unusable, OSError):
                delay = 5
            self._retry_delays[hold_id] = delay
            self._start_timer(hold_id, delay)
            return
        _ = self._retry_delays.pop(hold_id, None)
        self._forget_failure(hold_id)
        self._applied.discard(hold_id)
        del self._active[hold_id]
        del self._targets[hold_id]
        del self._order[hold_id]
        self._yielding.discard(hold_id)

    def _send(self, hold_id: str) -> bool:
        """Keep the request until its handler or its receipt supplies the result."""
        saved = self._active[hold_id]
        path, headers, body = saved["path"], saved["headers"], base64.b64decode(saved["body"])
        outcome: HoldReplayOutcome
        fault = save_fault.SaveFault.OTHER
        try:
            if saved["state"] == "applying":
                if self._check is None:
                    raise OSError("Recovery needs a receipt check.")
                try:
                    receipt = self._check(path, headers, body, hold_id)
                except (OSError, conf.Unusable):
                    raise
                except Exception as error:
                    # The handler can answer a form that the receipt reader cannot interpret.
                    print(f"review-links receipt {hold_id}: {error}", file=sys.stderr)
                    receipt = NotDone()
                if "log_result" in saved and isinstance(receipt, Done) and receipt.status >= 400:
                    # This reply asks for a new press, but the log proves that the run ended.
                    receipt = NotDone()
                if isinstance(receipt, Done):
                    response = HeldResponse(receipt.status, "application/json; charset=utf-8",
                                            json.dumps(receipt.response).encode(), kept=receipt.kept)
                    self._record_replay(hold_id, response)
                    return True
                if isinstance(receipt, NotDone) and "log_result" in saved:
                    # The run ended before the damage. Without the facts of its reply, nothing proves that the words are saved.
                    body = json.dumps(saved["log_reply"]).encode() if "log_reply" in saved else CONFIRMED_BODY
                    response = HeldResponse(200, "application/json; charset=utf-8", body,
                                            kept=saved["log_result"] == "kept by rule 3")
                    self._record_replay(hold_id, response)
                    self.confirm(hold_id)
                    return True
                # NotDone starts the action. Partly completes only its missing steps with the same ID.
            else:
                self._write(hold_id, {**saved, "state": "applying", "request_id": hold_id})
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"review-links send hold {hold_id}: {error}", file=sys.stderr)
            if isinstance(error, MessagePending):
                with self._lock:
                    self._applied.add(hold_id)
                self._retry_later(hold_id, None)
            else:
                self._retry_later(hold_id, save_fault.of(error))
            return False
        try:
            if self._check is not None:
                headers = {**headers, REQUEST_HEADER: hold_id}
            if saved.get("accepted_list"):
                outcome = self._commit_list(hold_id, path, headers, body)
            else:
                token_checked = saved.get("token_checked") is True
                if path in self._tracked_paths or token_checked:
                    proof = secrets.token_hex(32)
                    with self._lock:
                        self._replay_proofs[hold_id] = proof
                        if token_checked:
                            self._token_checked.add(hold_id)
                    headers = {**headers, REPLAY_PROOF_HEADER: f"{hold_id}.{proof}"}
                outcome = self._replay(path, headers, body)
        except (OSError, http.client.HTTPException, ValueError) as error:
            outcome = HoldReplayUnconfirmed(f"The held send failed: {error}")
            fault = save_fault.of(error)
        if not isinstance(outcome, HeldResponse):
            if self._check is not None:
                self._retry_later(hold_id, fault)
            else:
                with self._lock:
                    self._failed[hold_id] = replay_response(hold_id, outcome)
            return False
        if self._check is not None and outcome.needs_retry():
            self._retry_reply(hold_id, outcome)
            return True
        self._record_replay(hold_id, outcome)
        return True

    def _commit_list(self, hold_id: str, path: str, headers: Mapping[str, str], body: bytes) -> HoldReplayOutcome:
        proof = secrets.token_hex(32)
        with self._lock:
            self._list_commits[hold_id] = ListCommit(path, body, proof)
        try:
            return self._replay(path, {**headers, LIST_COMMIT_HEADER: proof}, hold_id.encode("ascii"))
        finally:
            with self._lock:
                _ = self._list_commits.pop(hold_id, None)

    def _record_replay(self, hold_id: str, outcome: HeldResponse) -> None:
        response = self._record_outcome(hold_id, outcome)
        released = released_file(response)
        if outcome.kept:
            released["kept"] = True
        target = self._targets[hold_id]
        released.update(item=target.item, action=target.action, log_offset=save_log.end(self._folder.parent))
        saved = self._active[hold_id]
        accepted = 200 <= response.status < 300
        count = replay_header(saved, PICTURES_HEADER)
        if count and self._picture_receipt and accepted:
            released["pictures"] = self._picture_receipt(count, saved, response)
        older = replay_header(saved, OLDER_HEADER).split()
        if older and accepted and not outcome.kept and (
                press := self.list_press(saved["path"], base64.b64decode(saved["body"]))):
            released["replaces"] = {"press": press, "requests": older}
        digest = saved.get("digest")
        if saved["path"] in self.new_item_paths:
            original = base64.b64decode(saved["body"])
            if not digest or digest == form_digest(saved["path"], original):
                digest = form_digest(saved["path"], draft_identity(original))
        released["digest"] = digest or form_digest(saved["path"], base64.b64decode(saved["body"]))
        with self._lock:
            self._track_pictures(hold_id, released)
            self._track_replaced(hold_id, released)
        try:
            self._write(hold_id, released)
        except OSError as error:
            print(f"review-links send hold {hold_id}: {error}", file=sys.stderr)
            with self._lock:
                self._failed[hold_id] = response
                self._unwritten[hold_id] = released
                self._retrying.add(hold_id)
        state: save_log.State = ("kept by rule 3" if outcome.kept else
                                 "refused" if response.status >= 400 else "applied")
        # The reason of a kept press can name the item, so its facts stay out of the log.
        save_log.record(self._folder.parent, hold_id, self._targets[hold_id], state, saved["due"],
                        reply=None if outcome.kept else reply_facts(response))

    def pictures(self, hold_id: str) -> PictureBatch:
        saved = self._existing(hold_id)
        if not isinstance(saved, NoHold) and saved["state"] in ("released", "confirmed"):
            if "pictures" in saved:
                return saved["pictures"]
        raise StoreError("The words have no picture receipt yet.")

    @contextmanager
    def picture_receipt_turn(self, hold_id: str, batch: PictureBatch) -> Generator[PictureBatch]:
        """Serialize the first screenshot receipt with the alert check and the page copy."""
        if "page_copy_key" in batch:
            with self.page_copy_turn, self._turn(hold_id):
                yield self.pictures(hold_id)
        else:
            yield batch

    def record_picture(self, hold_id: str, identity: str, result: dict[str, str]) -> None:
        with self._turn(hold_id):
            saved = self._existing(hold_id)
            if not isinstance(saved, NoHold) and saved["state"] in ("released", "confirmed"):
                if "pictures" in saved:
                    saved["pictures"]["results"][identity] = result
                    self._write(hold_id, saved)
                    with self._lock:
                        self._track_pictures(hold_id, saved)
                    return
            raise StoreError("The picture receipt is unavailable.")

    def _track_pictures(self, hold_id: str, saved: HoldFile | NoHold) -> None:
        """Remember the start of the alert time while a picture is due. The caller holds the lock."""
        if not isinstance(saved, NoHold) and saved["state"] in ("pending", "applying"):
            # The result of this save is not in its file yet.
            return
        _ = self._picture_waits.pop(hold_id, None)
        _ = self._page_copy_keys.pop(hold_id, None)
        if isinstance(saved, NoHold) or saved["state"] not in ("released", "confirmed") or "pictures" not in saved:
            return
        batch = saved["pictures"]
        try:
            # The outbox can retry the copy after the alert.
            if "page_copy_key" in batch and str(batch["count"]) not in batch["results"]:
                self._page_copy_keys[hold_id] = batch["page_copy_key"]
            if len(batch["results"]) < batch["count"] and (
                    "alert" not in batch or "sent" not in batch["alert"] or needs_copy_check(batch)):
                applied = saved["released_at"] if saved["state"] == "released" else saved["confirmed_at"]
                since = batch["alert"]["since"] if "alert" in batch else applied
                self._picture_waits[hold_id] = since
        except (KeyError, TypeError, AttributeError) as error:
            print(f"review-links pictures of send hold {hold_id}: {error}", file=sys.stderr)

    def _track_replaced(self, hold_id: str, saved: HoldFile | NoHold) -> None:
        """Remember an applied press and its older presses. The caller holds the lock."""
        if isinstance(saved, NoHold) or saved["state"] not in ("released", "confirmed") or "replaces" not in saved:
            return
        try:
            press, requests = saved["replaces"]["press"], saved["replaces"]["requests"]
            # The rule reads each field that it needs, so a value of the wrong shape stops here.
            _ = press_order.answer(press, press), hold_id in requests
            self._replaces[hold_id] = {"press": press, "requests": requests}
        except (KeyError, TypeError, AttributeError) as error:
            print(f"review-links older presses of send hold {hold_id}: {error}", file=sys.stderr)

    def picture_waits(self) -> dict[str, float]:
        """Return the start of the alert time of each applied save that waits for a picture."""
        with self._lock:
            return self._picture_waits.copy()

    def record_page_copy(self, key: str) -> tuple[str, ...]:
        """Keep the receipt after the preview expires. Only the matching holds need a disk read."""
        with self._lock:
            matches = [hold for hold, copy_key in self._page_copy_keys.items() if copy_key == key]
        submissions: list[str] = []
        for hold in matches:
            with self._turn(hold):
                with self._lock:
                    unwritten = self._unwritten.get(hold)
                saved = unwritten or self._existing(hold)
                if (not isinstance(saved, NoHold) and saved["state"] in ("released", "confirmed")
                        and "pictures" in saved and saved["pictures"].get("page_copy_key") == key):
                    batch = saved["pictures"]
                    target = batch["target"]
                    if target["kind"] != "submission" or str(batch["count"]) in batch["results"]:
                        continue
                    submissions.append(target["submission"])
                    if batch.get("page_copy_received"):
                        continue
                    batch["page_copy_received"] = True
                    if unwritten is None:
                        self._write(hold, saved)
                    with self._lock:
                        self._track_pictures(hold, saved)
        return tuple(submissions)

    def waiting_pictures(self, hold_id: str) -> PictureBatch | None:
        """Read the hold again. Return None when no picture is due or the hold file is gone."""
        with self._turn(hold_id):
            with self._lock:
                unwritten = self._unwritten.get(hold_id)
            saved = unwritten or self._existing(hold_id)
            if not isinstance(saved, NoHold) and saved["state"] in ("released", "confirmed") and "pictures" in saved:
                batch = saved["pictures"]
                target = batch["target"]
                if target["kind"] == "submission" and "page_copy_key" in batch and needs_copy_check(batch):
                    self.missing_copy(batch["page_copy_key"], target["submission"])
                    batch["page_copy_checked"] = True
                    if unwritten is None:
                        self._write(hold_id, saved)
            with self._lock:
                self._track_pictures(hold_id, saved)
                if (hold_id in self._picture_waits and not isinstance(saved, NoHold)
                        and saved["state"] in ("released", "confirmed") and "pictures" in saved):
                    return saved["pictures"]
            return None

    def update_picture_alert(self, hold_id: str, alert: StoredAlert) -> bool:
        """Change only the alert, so that no picture result is lost. Return whether a picture is still due."""
        with self._turn(hold_id):
            with self._lock:
                unwritten = self._unwritten.get(hold_id)
            saved = unwritten or self._existing(hold_id)
            if (not isinstance(saved, NoHold) and saved["state"] in ("released", "confirmed") and "pictures" in saved):
                if "sent" not in saved["pictures"].get("alert", {}):
                    saved["pictures"]["alert"] = alert
                    if unwritten is None:
                        self._write(hold_id, saved)
            with self._lock:
                self._track_pictures(hold_id, saved)
                return hold_id in self._picture_waits

    def confirm(self, hold_id: str, browser: save_log.BrowserDelay | save_log.NoBrowserDelay = save_log.NoBrowserDelay.ABSENT) -> None:
        """Keep the digest and picture receipts after the page receives the result.

        A refusal keeps its response, because another tab can still hold the words.
        """
        with self._turn(hold_id):
            with self._lock:
                unwritten = self._unwritten.get(hold_id)
            saved = unwritten or self._existing(hold_id)
            if isinstance(saved, NoHold) or saved["state"] != "released":
                return
            confirmed: ReleasedFile | ConfirmedFile = saved
            if not _refused(saved):
                confirmed = {"state": "confirmed", "digest": saved.get("digest", ""), "confirmed_at": time.time()}
                facts = reply_facts(HeldResponse(saved["status"], saved["content_type"], base64.b64decode(saved["body"])))
                if facts is not None:
                    confirmed["reply"] = facts
                if "pictures" in saved:
                    # The alert time starts when the server applies the save, not at the confirmation.
                    _ = saved["pictures"].setdefault("alert", {"since": saved["released_at"]})
                    confirmed["pictures"] = saved["pictures"]
                if "replaces" in saved:
                    confirmed["replaces"] = saved["replaces"]
            if isinstance(browser, save_log.BrowserDelay):
                target = save_log.Target(saved.get("item", ""), saved.get("action", ""))
                save_log.record(self._folder.parent, hold_id, target, "confirmed", saved["released_at"], browser,
                                offset=saved.get("log_offset", 0))
            self._write(hold_id, confirmed)
            if unwritten is None:
                return
            with self._lock:
                del self._unwritten[hold_id]
                del self._failed[hold_id]
                self._retrying.discard(hold_id)
                if timer := self._timers.pop(hold_id, None):
                    timer.cancel()
                    self._waiting_for_list.discard(hold_id)
                    self._finish_release(hold_id)
                elif hold_id in self._releasing:
                    self._confirmed_during_release.add(hold_id)
                self._lock.notify_all()

    def confirmed_facts(self, hold_id: str) -> dict[str, object] | None:
        """Return the facts of a confirmed reply, or None if the reply did not prove the save."""
        saved = self._existing(hold_id)
        return saved.get("reply") if not isinstance(saved, NoHold) and saved["state"] == "confirmed" else None

    def result(self, hold_id: str, *, wait: float = RESULT_WAIT_SECONDS) -> HeldResponse | HoldState:
        """Return the response of a released send, waiting a short time for a pending one.

        A read keeps the result, so a browser that lost the answer can read it again until the sweep deletes it.
        """
        deadline = time.monotonic() + wait
        with self._lock:
            while (hold_id in self._unsaved or hold_id in self._read_retries or hold_id in self._releasing
                   or (hold_id in self._timers and hold_id not in self._unwritten)
                   or self._replay_handlers.get(hold_id) is ReplayResultTiming.LIST_HANDLER_EXIT):
                left = deadline - time.monotonic()
                if left <= 0:
                    return HoldState.PENDING
                _ = self._lock.wait(left)
            if hold_id in self._failed:
                return self._failed[hold_id]
        saved = self._existing(hold_id)
        if isinstance(saved, NoHold):
            return HoldState.MISSING
        match saved["state"]:
            case "pending" | "applying":
                # Only a stopped server keeps a pending file without its timer; the next server sends it.
                # The wait keeps the page from asking again at once.
                time.sleep(max(0.0, deadline - time.monotonic()))
                return HoldState.PENDING
            case "undone":
                return HoldState.UNDONE
            case "confirmed":
                return HoldState.CONFIRMED
            case "closing" | "joined":
                return HoldState.MISSING
            case "released":
                return HeldResponse(saved["status"], saved["content_type"], base64.b64decode(saved["body"]),
                                    saved.get("location", ""))

    def recover(self) -> None:
        """Register all interrupted requests before any timer can enter the List.

        The server calls this before it accepts requests, so the reads with the lock held stop no page.
        """
        if not self._folder.is_dir():
            return
        with self._lock:
            for path in sorted(self._folder.glob("*.json")):
                if valid_hold_id(path.stem):
                    self._recover_one(path.stem)
        self.expire()

    def _recover_one(self, hold_id: str) -> None:
        with self._lock:
            if self._stopping or hold_id in self._failed or hold_id in self._active or hold_id in self._read_retries:
                return
        try:
            saved = self._existing(hold_id)
        except StoreError as error:
            print(f"review-links send hold {hold_id}.json: {error}", file=sys.stderr)
            with self._lock:
                self._read_retries.add(hold_id)
            timer = threading.Timer(1, self._retry_read, (hold_id,))
            timer.daemon = True
            timer.start()
            return
        if not isinstance(saved, NoHold) and (saved["state"] == "pending" or saved["state"] == "applying"):
            with self._lock:
                if saved["state"] == "applying":
                    # Only a start has no other action in progress, so only its interrupted actions go first.
                    self._recovering.add(hold_id)
                self._schedule(hold_id, saved)
        else:
            with self._lock:
                self._track_pictures(hold_id, saved)
                self._track_replaced(hold_id, saved)

    def _retry_read(self, hold_id: str) -> None:
        with self._turn(hold_id):
            with self._lock:
                self._read_retries.remove(hold_id)
            self._recover_one(hold_id)

    def _in_use(self, hold_id: str) -> bool:
        with self._lock:
            return hold_id in self._active or hold_id in self._turns

    def expire(self) -> None:
        """Keep incomplete requests and files that the server cannot read. They can hold the only copy of the words.

        The thread that accepts connections calls this. So it skips a hold in use and does not wait for its turn.
        """
        oldest = time.time() - result_keep_seconds()
        # A refusal stays as long as an applied result and its confirmation mark together.
        oldest_refusal = oldest - result_keep_seconds()
        self._expire_refusals(oldest_refusal)
        with self._damage_lock:
            damaged = list(self._damaged)
        for path in damaged:
            if not path.exists():
                # This read forgets the file. The next loops read the other files.
                _ = self._saved(path)
        if not self._folder.is_dir():
            return
        for path in self._folder.iterdir():
            if path.suffix != ".json" or not valid_hold_id(path.stem):
                # A write can rename its temporary file at any time.
                with suppress(FileNotFoundError):
                    details = path.stat()
                    if stat.S_ISREG(details.st_mode) and details.st_mtime < oldest:
                        path.unlink()
                continue
            if self._in_use(path.stem):
                continue
            with self._turn(path.stem):
                with self._lock:
                    if path.stem in self._active:
                        continue
                try:
                    saved = self._read_hold(path)
                    if not isinstance(saved, NoHold) and saved["state"] == "released":
                        if _refused(saved):
                            if saved["released_at"] < oldest_refusal:
                                path.unlink(missing_ok=True)
                        elif saved["released_at"] < oldest:
                            self.confirm(path.stem)
                    elif not isinstance(saved, NoHold) and (
                            saved["state"] == "confirmed" and saved["confirmed_at"] < oldest
                            or saved["state"] == "undone" and saved["undone_at"] < oldest
                            or saved["state"] == "joined" and saved["joined_at"] < oldest and not self.has_hold(saved["hold"])
                            or saved["state"] == "closing" and saved["closed_at"] < oldest):
                        path.unlink(missing_ok=True)
                        with self._lock:
                            _ = self._replaces.pop(path.stem, None)
                            _ = self._page_copy_keys.pop(path.stem, None)
                except (OSError, KeyError, TypeError) as error:
                    print(f"review-links send hold cleanup {path.name}: {error}", file=sys.stderr)

    def _expire_refusals(self, oldest: float) -> None:
        for path in self._refusals.glob("*.json"):
            hold_id = path.stem
            if not valid_hold_id(hold_id) or self._in_use(hold_id):
                continue
            with self._turn(hold_id):
                with self._lock:
                    if hold_id in self._releasing or hold_id in self._timers:
                        continue
                if not path.exists():
                    continue
                saved = self._saved(path)
                if isinstance(saved, NoHold) or saved["state"] != "released" or saved["released_at"] >= oldest:
                    continue
                if self._saved(self._file(hold_id)) in (NoHold.DAMAGED, NoHold.UNKNOWN):
                    # The refusal stays with the damaged words, so that a start does not lose the result.
                    continue
                try:
                    self._file(hold_id).unlink(missing_ok=True)
                    if self._folder.is_dir():
                        sync_folder(self._folder)
                    path.unlink(missing_ok=True)
                except OSError as error:
                    print(f"review-links send hold cleanup {hold_id}: {error}", file=sys.stderr)


def replay_to(address: str, port: int) -> Replay:
    """Return a replay that posts a saved send to this server through its own bound address."""
    def replay(path: str, headers: Mapping[str, str], body: bytes) -> HoldReplayOutcome:
        connection = http.client.HTTPConnection(address, port, timeout=REPLAY_TIMEOUT_SECONDS)
        try:
            try:
                connection.putrequest("POST", path, skip_host=True, skip_accept_encoding=True)
                for name, value in headers.items():
                    connection.putheader(name, value)
                connection.putheader(REPLAY_HEADER, "1")
                connection.putheader("Content-Length", str(len(body)))
                connection.connect()
            except (OSError, http.client.HTTPException, ValueError) as error:
                return HoldReplayRefused(f"The held send failed: {error}")
            connection.endheaders(body)
            answer = connection.getresponse()
            return HeldResponse(answer.status, answer.getheader("Content-Type") or "text/plain; charset=utf-8",
                                answer.read(), answer.getheader("Location") or "", answer.getheader("X-Save-Kept") == "1",
                                save_fault.read(answer.getheader(save_fault.HEADER)))
        except (OSError, http.client.HTTPException, ValueError):
            return HoldReplayUnconfirmed()
        finally:
            connection.close()
    return replay
