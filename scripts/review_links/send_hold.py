"""Hold one console send for a short time so the user can undo it, as an email client does.

The browser marks a send with the hold header. The server saves the request and answers 202 at once.
When the hold time ends, the server replays the saved request to itself; the normal handler then saves and sends.
An undo before that time replaces the saved request with an undone mark, so nothing is saved and nothing is sent.
Each hold is a file, so a server restart replays the holds that it finds, and a browser that lost its
connection reads the same result again. A replay first writes a "may have left" result, so a server that stops
during a replay never sends that request again.

A List stop keeps List sends pending. One timer retries them in due order.
"""
from __future__ import annotations

import base64
import http.client
import json
import secrets
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast
from urllib.parse import urlsplit

from scripts.lib.atomic_file import sync_folder, write_text_atomic
from scripts.list_stop import admission

HOLD_PATH = "/send-hold"
HOLD_HEADER = "X-Undo-Hold"
REQUEST_HEADER = "X-Undo-Request"
REPLAY_HEADER = "X-Undo-Replay"
REPLAY_PROOF_HEADER = "X-Undo-Replay-Proof"
LIST_COMMIT_HEADER = "X-Undo-List-Commit"
HOLD_FOLDER = ".review-link-holds"
# Keep the body type, origin checks, and receipt request for replay.
REVIEW_DELIVERY_RESULT_HEADER = "X-Review-Delivery-Result"
REPLAY_HEADERS = frozenset(("content-type", "origin", "host", "accept", REVIEW_DELIVERY_RESULT_HEADER.lower()))
# The server waits this long after the browser's Undo time ends, so a late Undo click still wins.
RELEASE_GRACE_SECONDS = 1.0
# A browser reads the result of a released send within this time; the sweep then deletes the result file.
RESULT_KEEP_SECONDS = 600.0
RESULT_WAIT_SECONDS = 25.0
# A handler that runs longer than this gives the "may have left" result.
REPLAY_TIMEOUT_SECONDS = 300.0
# A replay handler exits within this time after its answer. The result waits for the exit,
# so a page read after the result no longer hides the card of the send.
HANDLER_EXIT_SECONDS = 5.0
NO_TRACKED_PATHS: frozenset[str] = frozenset()
MAY_HAVE_LEFT = "The send may have left. Check before you send again."

class PendingFile(TypedDict):
    state: Literal["pending"]
    path: str
    headers: dict[str, str]
    body: str
    due: float
    accepted_list: NotRequired[Literal[True]]
    # The console token was valid when the server saved the send. A later server has another token.
    token_checked: NotRequired[Literal[True]]


class ReleasedFile(TypedDict):
    state: Literal["released"]
    status: int
    content_type: str
    body: str
    released_at: float
    location: NotRequired[str]


class UndoneFile(TypedDict):
    state: Literal["undone"]
    undone_at: float


class ClosingFile(TypedDict):
    state: Literal["closing"]
    closed_at: float


class JoinedFile(TypedDict):
    state: Literal["joined"]
    hold: str
    joined_at: float


HoldFile = PendingFile | ReleasedFile | UndoneFile | ClosingFile | JoinedFile


class BadFile(Enum):
    """A file in the hold folder that is not a readable hold."""
    UNREADABLE = "unreadable"


class HoldHeader(Enum):
    """The X-Send-Hold response header reports the hold status."""
    HELD = "held"
    PENDING = "pending"
    REFUSED = "refused"


class HeldFields(TypedDict):
    hold: str
    seconds: float


class HoldsStopped(Exception):
    """The server restarts, so it takes no new hold."""


@dataclass(frozen=True)
class HeldResponse:
    status: int
    content_type: str
    body: bytes
    location: str = ""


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
    reason: str = MAY_HAVE_LEFT


@dataclass(frozen=True)
class HoldReplayInterrupted:
    reason: str = MAY_HAVE_LEFT


type HoldReplayOutcome = HeldResponse | HoldReplayRefused | HoldReplayUnconfirmed
type Replay = Callable[[str, Mapping[str, str], bytes], HoldReplayOutcome]
type RecordedHoldReplay = HoldReplayOutcome | HoldReplayInterrupted
type RecordHoldReplay = Callable[[str, RecordedHoldReplay], HeldResponse]


def replay_response(_hold_id: str, outcome: RecordedHoldReplay) -> HeldResponse:
    return outcome if isinstance(outcome, HeldResponse) else failed(outcome.reason)


class HoldState(Enum):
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


def result_wait(page_limit_seconds: float) -> float:
    """Return how long a result read waits for a pending send.

    The answer comes before the page time limit ends, so the page knows that the send is still running.
    """
    return min(RESULT_WAIT_SECONDS, page_limit_seconds / 2)


def new_hold_id() -> str:
    return secrets.token_hex(12)


def valid_hold_id(text: str) -> bool:
    return len(text) == 24 and all(character in "0123456789abcdef" for character in text)


def failed(reason: str) -> HeldResponse:
    return HeldResponse(503, "application/json; charset=utf-8", json.dumps({"reason": reason}).encode("utf-8"))


REPLAY_GUARD_RESPONSE = failed(MAY_HAVE_LEFT)


def released_file(response: HeldResponse) -> ReleasedFile:
    saved: ReleasedFile = {"state": "released", "status": response.status, "content_type": response.content_type,
                           "body": base64.b64encode(response.body).decode("ascii"), "released_at": time.time()}
    if response.location:
        saved["location"] = response.location
    return saved


class Holds:
    """Keep the saved sends of one server and release each one when its time ends.

    The pending ids, their timers and the releases in progress stay in memory, so an undo or a result wait for a
    pending send reads no file. A hold without a timer is read from its file: a result, an undone mark, or a send
    that the next server releases.
    """

    def __init__(self, folder: Path, replay: Replay, *, record_replay: RecordHoldReplay = replay_response,
                 other_paths: frozenset[str] = NO_TRACKED_PATHS,
                 tracked_paths: frozenset[str] = NO_TRACKED_PATHS) -> None:
        self._folder: Path = folder
        self._refusals: Path = folder.with_name(f"{folder.name}-refusals")
        self._replay: Replay = replay
        self._record_outcome: RecordHoldReplay = record_replay
        self._lock: threading.Condition = threading.Condition()
        self._timers: dict[str, threading.Timer] = {}
        self._other_paths: frozenset[str] = other_paths
        self._waiting_for_list: set[str] = set()
        self._releasing: set[str] = set()
        self._active: dict[str, PendingFile] = {}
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

    def _file(self, hold_id: str) -> Path:
        return self._folder / f"{hold_id}.json"

    def _write(self, hold_id: str, saved: HoldFile) -> None:
        # A hold keeps the user's words and images, so only the owner can read it.
        self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_text_atomic(self._file(hold_id), json.dumps(saved), new_file_mode=0o600)

    def _saved(self, path: Path) -> HoldFile | BadFile:
        """Read one hold file, or name it on stderr when it is not a hold."""
        try:
            saved = cast(HoldFile, json.loads(path.read_text(encoding="utf-8")))
            if saved["state"] == "joined":
                if valid_hold_id(saved["hold"]) and saved["hold"] != path.stem:
                    return saved
            elif saved["state"] in ("pending", "released", "undone", "closing"):
                return saved
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"review-links send hold {path.name}: {error}", file=sys.stderr)
            return BadFile.UNREADABLE
        print(f"review-links send hold {path.name}: unknown state", file=sys.stderr)
        return BadFile.UNREADABLE

    @contextmanager
    def answering(self) -> Generator[None]:
        """Keep the server from a restart while a request saves a hold or answers it.

        Raise HoldsStopped after a stop, because the browser could then lose the answer of a saved hold.
        """
        with self._lock:
            if self._stopping:
                raise HoldsStopped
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
            return saved is not BadFile.UNREADABLE and saved["state"] != "closing"

    def _existing(self, hold_id: str) -> HoldFile | BadFile:
        refusal = self._refusals / f"{hold_id}.json"
        if refusal.exists():
            return self._saved(refusal)
        path = self._file(hold_id)
        return self._saved(path) if path.exists() else BadFile.UNREADABLE

    def canonical_hold_id(self, hold_id: str) -> str:
        """Return the original hold ID for a request that joined it."""
        with self._lock:
            if hold_id in self._active or hold_id in self._failed:
                return hold_id
            saved = self._existing(hold_id)
            return saved["hold"] if saved is not BadFile.UNREADABLE and saved["state"] == "joined" else hold_id

    def _held_fields(self, hold_id: str) -> HeldFields:
        timer = self._timers.get(hold_id)
        seconds = (max(0.0, self._active[hold_id]["due"] - RELEASE_GRACE_SECONDS - time.time())
                   if timer is not None and not timer.finished.is_set() else 0.0)
        return {"hold": hold_id, "seconds": seconds}

    def _join(self, request_id: str, hold_id: str) -> HeldFields:
        """Save the joined request before returning the shared hold."""
        if request_id:
            self._write(request_id, {"state": "joined", "hold": hold_id, "joined_at": time.time()})
        return self._held_fields(hold_id)

    def hold(self, path: str, headers: Mapping[str, str], body: bytes, seconds: float, *,
             request_id: str = "", validate_list: Callable[[], None] | None = None,
             token_checked: bool = False) -> HeldFields:
        """Save a send or return its existing hold with the remaining Undo time."""
        hold_id = request_id or new_hold_id()
        if not valid_hold_id(hold_id):
            raise ValueError("Invalid hold id")
        saved: PendingFile = {
            "state": "pending", "path": path, "body": base64.b64encode(body).decode("ascii"),
            "headers": {name: value for name, value in headers.items() if name.lower() in REPLAY_HEADERS},
            "due": time.time() + seconds + RELEASE_GRACE_SECONDS}
        if token_checked:
            saved["token_checked"] = True
        with self._lock:
            if hold_id in self._active or hold_id in self._failed:
                return self._held_fields(hold_id)
            existing = self._existing(hold_id)
            if existing is not BadFile.UNREADABLE:
                if existing["state"] == "joined":
                    return self._held_fields(existing["hold"])
                if existing["state"] != "closing":
                    return {"hold": hold_id, "seconds": 0}
                saved["due"] = time.time()
                seconds = 0
            if validate_list is not None:
                validate_list()
                saved["accepted_list"] = True
            self._write(hold_id, saved)
            self._schedule(hold_id, saved)
        return {"hold": hold_id, "seconds": seconds}

    def active_bodies(self, path: str) -> tuple[bytes, ...]:
        """Return the bodies of scheduled sends and replays for this path."""
        with self._lock:
            bodies = [saved.get("body", "") for saved in self._active.values() if saved.get("path") == path]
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
                del self._active[hold_id]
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

    def _schedule(self, hold_id: str, saved: PendingFile) -> None:
        self._active[hold_id] = saved
        self._start_timer(hold_id, max(0.0, saved["due"] - time.time()))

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
        with self._lock:
            timer = self._timers.get(hold_id)
            if timer is not None:
                undone: UndoneFile = {"state": "undone", "undone_at": time.time()}
                self._write(hold_id, undone)
                del self._timers[hold_id]
                del self._active[hold_id]
                timer.cancel()
                return UndoResult.UNDONE
            if hold_id in self._releasing or hold_id in self._replay_handlers or hold_id in self._failed:
                return UndoResult.ALREADY_SENT
            saved = self._existing(hold_id)
        if saved is BadFile.UNREADABLE or saved["state"] in ("closing", "joined"):
            return UndoResult.MISSING
        return UndoResult.UNDONE if saved["state"] == "undone" else UndoResult.ALREADY_SENT

    def send_now(self, hold_id: str, *, expect_post: bool = False) -> bool:
        """Release a pending send or record that its POST must send at once."""
        with self._lock:
            timer = self._timers.get(hold_id)
            if timer is None:
                if not expect_post or hold_id in self._active or hold_id in self._failed:
                    return False
                saved = self._existing(hold_id)
                if saved is BadFile.UNREADABLE:
                    self._write(hold_id, {"state": "closing", "closed_at": time.time()})
                    return True
                return saved["state"] == "closing"
            saved = self._active[hold_id]
            saved["due"] = min(saved["due"], time.time())
            timer.cancel()
        threading.Thread(target=self._release, args=(hold_id,), daemon=True).start()
        return True

    def stop_if_idle(self) -> bool:
        """Stop all holds when no replay runs and no hold request is answered. Return whether they stopped.

        A timer that fires after the stop leaves its file pending, and the next server sends it.
        """
        with self._lock:
            self._stopping = not self._releasing and not self._replay_handlers and not self._answering
            return self._stopping

    def stop_when_idle(self, timeout: float) -> bool:
        """Wait until no replay runs and no hold request is answered, then stop all holds."""
        with self._lock:
            return self._lock.wait_for(self.stop_if_idle, timeout)

    def _release(self, hold_id: str) -> None:
        """Keep independent timers until a List stop delays a send."""
        with self._lock:
            if self._stopping or hold_id not in self._timers:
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
                if self._stopping or hold_id not in self._timers:
                    return
                if not self._waiting_for_list:
                    self._retry_list(admission.poll_seconds())
                # Include overdue timers that have not run yet, also after a restart.
                now = time.time()
                self._waiting_for_list.add(hold_id)
                self._waiting_for_list.update(key for key in self._timers
                                              if self._active[key]["due"] <= now and not self._outside_list(key))

    def _outside_list(self, hold_id: str) -> bool:
        return urlsplit(self._active[hold_id]["path"]).path in self._other_paths

    def _retry_list(self, delay: float) -> None:
        timer = threading.Timer(delay, self._drain_list)
        timer.daemon = True
        timer.start()

    def _drain_list(self) -> None:
        """Keep one retry timer for the stop. Undo can still remove a waiting timer."""
        with self._lock:
            if self._stopping:
                return
            # The timer map keeps arrival order. Recovery inserts equal times in ID order.
            waiting = (key for key in self._timers if key in self._waiting_for_list)
            first = min(waiting, key=lambda key: self._active[key]["due"], default="")
            if not first:
                self._waiting_for_list.clear()
                return
        with admission.operation(wait=False) as entered:
            if entered is admission.Admission.STOPPED:
                with self._lock:
                    if not self._stopping:
                        self._retry_list(admission.poll_seconds())
                return
            try:
                self._release_admitted(first, after_stop=True)
            finally:
                with self._lock:
                    self._waiting_for_list.discard(first)
                    if self._waiting_for_list and not self._stopping:
                        self._retry_list(0)

    def _release_admitted(self, hold_id: str, *, after_stop: bool = False) -> None:
        with self._lock:
            if not after_stop and hold_id in self._waiting_for_list:
                return
            if self._stopping or self._timers.pop(hold_id, None) is None:
                return
            self._releasing.add(hold_id)
        answered = False
        try:
            answered = self._send(hold_id)
        finally:
            with self._lock:
                if answered:
                    _ = self._lock.wait_for(lambda: hold_id not in self._replay_handlers, HANDLER_EXIT_SECONDS)
                self._releasing.remove(hold_id)
                _ = self._replay_proofs.pop(hold_id, None)
                self._token_checked.discard(hold_id)
                if hold_id not in self._replay_handlers:
                    del self._active[hold_id]
                self._lock.notify_all()

    def _send(self, hold_id: str) -> bool:
        """Replay the held send. Return whether its handler answered."""
        guarded = False
        answered = False
        outcome: HoldReplayOutcome = HoldReplayRefused("The held send could not start.")
        try:
            try:
                saved = cast(PendingFile, json.loads(self._file(hold_id).read_text(encoding="utf-8")))
                path, headers, body = saved["path"], saved["headers"], base64.b64decode(saved["body"])
                # The guard prevents a second replay if the server stops during the request.
                self._write(hold_id, released_file(REPLAY_GUARD_RESPONSE))
            except (OSError, ValueError, KeyError, TypeError) as error:
                print(f"review-links send hold {hold_id}: {error}", file=sys.stderr)
                outcome = HoldReplayRefused(f"The held send failed: {error}")
            else:
                guarded = True
                outcome = HoldReplayUnconfirmed()
                try:
                    if saved.get("accepted_list") is True:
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
                        answered = True
                except TimeoutError:
                    # The handler can still finish after the replay stops waiting.
                    pass
                except (OSError, http.client.HTTPException, ValueError) as error:
                    outcome = HoldReplayUnconfirmed(f"The held send failed: {error}")
        finally:
            self._record_replay(hold_id, outcome, guarded=guarded)
        return answered

    def _commit_list(self, hold_id: str, path: str, headers: Mapping[str, str], body: bytes) -> HoldReplayOutcome:
        proof = secrets.token_hex(32)
        with self._lock:
            self._list_commits[hold_id] = ListCommit(path, body, proof)
        try:
            return self._replay(path, {**headers, LIST_COMMIT_HEADER: proof}, hold_id.encode("ascii"))
        finally:
            with self._lock:
                _ = self._list_commits.pop(hold_id, None)

    def _record_replay(self, hold_id: str, outcome: HoldReplayOutcome, *, guarded: bool) -> None:
        response = self._record_outcome(hold_id, outcome)
        released = released_file(response)
        try:
            if guarded:
                self._write(hold_id, released)
            else:
                # Record the refusal outside the hold folder before removing the pending file.
                self._refusals.mkdir(mode=0o700, exist_ok=True)
                write_text_atomic(self._refusals / f"{hold_id}.json", json.dumps(released), new_file_mode=0o600)
                sync_folder(self._refusals.parent)
        except OSError as error:
            print(f"review-links send hold {hold_id}: {error}", file=sys.stderr)
            with self._lock:
                self._failed[hold_id] = response
        finally:
            if not guarded:
                try:
                    self._file(hold_id).unlink(missing_ok=True)
                except OSError as error:
                    print(f"review-links send hold cleanup {hold_id}: {error}", file=sys.stderr)

    def result(self, hold_id: str, *, wait: float = RESULT_WAIT_SECONDS) -> HeldResponse | HoldState:
        """Return the response of a released send, waiting a short time for a pending one.

        A read keeps the result, so a browser that lost the answer can read it again until the sweep deletes it.
        """
        deadline = time.monotonic() + wait
        with self._lock:
            while (hold_id in self._timers or hold_id in self._releasing
                   or self._replay_handlers.get(hold_id) is ReplayResultTiming.LIST_HANDLER_EXIT):
                left = deadline - time.monotonic()
                if left <= 0:
                    return HoldState.PENDING
                _ = self._lock.wait(left)
            if hold_id in self._failed:
                return self._failed[hold_id]
            saved = self._existing(hold_id)
        if saved is BadFile.UNREADABLE:
            return HoldState.MISSING
        match saved["state"]:
            case "pending":
                # Only a stopped server keeps a pending file without its timer; the next server sends it.
                # The wait keeps the page from asking again at once.
                time.sleep(max(0.0, deadline - time.monotonic()))
                return HoldState.PENDING
            case "undone":
                return HoldState.UNDONE
            case "closing" | "joined":
                return HoldState.MISSING
            case "released":
                return HeldResponse(saved["status"], saved["content_type"], base64.b64decode(saved["body"]),
                                    saved.get("location", ""))

    def recover(self) -> None:
        """Schedule pending holds and record interrupted replays."""
        if not self._folder.is_dir():
            return
        guard = released_file(REPLAY_GUARD_RESPONSE)
        interrupted: list[str] = []
        with self._lock:
            for path in sorted(self._folder.glob("*.json")):
                hold_id = path.stem
                if not valid_hold_id(hold_id) or hold_id in self._failed or hold_id in self._active:
                    continue
                saved = self._existing(hold_id)
                if saved is BadFile.UNREADABLE:
                    continue
                if saved["state"] == "pending":
                    self._schedule(hold_id, saved)
                elif (saved["state"] == "released" and saved["status"] == guard["status"]
                      and saved["content_type"] == guard["content_type"] and saved["body"] == guard["body"]):
                    interrupted.append(hold_id)
        for hold_id in interrupted:
            _ = self._record_outcome(hold_id, HoldReplayInterrupted())
        self.expire()

    def expire(self) -> None:
        """Delete each result and undone mark older than RESULT_KEEP_SECONDS, and each file that is not a hold.

        The folder is private to the holds, so a bad hold, or an old temporary file of a cut write, goes too.
        """
        oldest = time.time() - RESULT_KEEP_SECONDS
        self._expire_refusals(oldest)
        if not self._folder.is_dir():
            return
        with self._lock:
            busy = set(self._active)
        # A released or undone file does not change again, so the reads need no lock.
        for path in self._folder.iterdir():
            if path.stem in busy:
                continue
            if path.suffix != ".json" or not valid_hold_id(path.stem):
                if path.is_file() and path.stat().st_mtime < oldest:
                    path.unlink(missing_ok=True)
                continue
            saved = self._saved(path)
            if saved is BadFile.UNREADABLE:
                path.unlink(missing_ok=True)
            elif saved["state"] == "released" and saved["released_at"] < oldest:
                path.unlink(missing_ok=True)
            elif saved["state"] == "undone" and saved["undone_at"] < oldest:
                path.unlink(missing_ok=True)
            elif saved["state"] == "joined" and saved["joined_at"] < oldest and not self.has_hold(saved["hold"]):
                path.unlink(missing_ok=True)
            elif saved["state"] == "closing" and saved["closed_at"] < oldest:
                with self._lock:
                    current = self._existing(path.stem)
                    if current == saved:
                        path.unlink(missing_ok=True)

    def _expire_refusals(self, oldest: float) -> None:
        for path in self._refusals.glob("*.json"):
            hold_id = path.stem
            if not valid_hold_id(hold_id):
                continue
            with self._lock:
                if hold_id in self._releasing or hold_id in self._timers or not path.exists():
                    continue
                saved = self._saved(path)
                if saved is BadFile.UNREADABLE or saved["state"] != "released" or saved["released_at"] >= oldest:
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
                                answer.read(), answer.getheader("Location") or "")
        except (OSError, http.client.HTTPException, ValueError):
            return HoldReplayUnconfirmed()
        finally:
            connection.close()
    return replay
