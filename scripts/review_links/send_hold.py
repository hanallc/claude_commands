"""Hold one console send for a short time so the user can undo it, as an email client does.

The browser marks a send with the hold header. The server saves the request and answers 202 at once.
When the hold time ends, the server replays the saved request to itself; the normal handler then saves and sends.
An undo before that time replaces the saved request with an undone mark, so nothing is saved and nothing is sent.
Each hold is a file, so a server restart replays the holds that it finds, and a browser that lost its
connection reads the same result again. A replay first writes a "may have left" result, so a server that stops
during a replay never sends that request again.
"""
from __future__ import annotations

import base64
import hashlib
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

from scripts.lib.atomic_file import sync_folder, write_text_atomic

HOLD_PATH = "/send-hold"
HOLD_HEADER = "X-Undo-Hold"
REQUEST_HEADER = "X-Undo-Request"
REPLAY_HEADER = "X-Undo-Replay"
SAVE_ATTEMPT_HEADER = "X-Review-Save-Attempt"
HOLD_FOLDER = ".review-link-holds"
# The request headers that a replay needs. The handlers read the body, its type, and the origin checks.
REPLAY_HEADERS = frozenset(("content-type", "origin", "host", "accept", SAVE_ATTEMPT_HEADER.lower(), REQUEST_HEADER.lower()))
# The server waits this long after the browser's Undo time ends, so a late Undo click still wins.
RELEASE_GRACE_SECONDS = 1.0
# A browser reads the result of a released send within this time; the sweep then deletes the result file.
RESULT_KEEP_SECONDS = 600.0
RESULT_WAIT_SECONDS = 25.0
# A handler that runs longer than this gives the "may have left" result.
REPLAY_TIMEOUT_SECONDS = 300.0
MAY_HAVE_LEFT = "The send may have left. Check before you send again."

class ControlAttempts(TypedDict, total=False):
    control_attempts: dict[str, str]


class PendingFile(ControlAttempts):
    state: Literal["pending"]
    path: str
    headers: dict[str, str]
    body: str
    due: float
    close_requested: NotRequired[bool]


class ReleasedFile(ControlAttempts):
    state: Literal["released"]
    status: int
    content_type: str
    body: str
    released_at: float
    close_requested: NotRequired[bool]


class UndoneFile(ControlAttempts):
    state: Literal["undone"]
    undone_at: float


class ClosingFile(ControlAttempts):
    state: Literal["closing"]
    closed_at: float


HoldFile = PendingFile | ReleasedFile | UndoneFile | ClosingFile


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


@dataclass(frozen=True)
class HoldReplayRefused:
    reason: str


@dataclass(frozen=True)
class HoldReplayUnconfirmed:
    reason: str = MAY_HAVE_LEFT


type HoldReplayOutcome = HeldResponse | HoldReplayRefused | HoldReplayUnconfirmed
type Replay = Callable[[str, Mapping[str, str], bytes], HoldReplayOutcome]
type RecordHoldReplay = Callable[[str, HoldReplayOutcome], HeldResponse]


def replay_response(_hold_id: str, outcome: HoldReplayOutcome) -> HeldResponse:
    return outcome if isinstance(outcome, HeldResponse) else failed(outcome.reason)


class HoldState(Enum):
    PENDING = "pending"
    UNDONE = "undone"
    MISSING = "missing"


class UndoResult(Enum):
    UNDONE = "undone"
    ALREADY_SENT = "already sent"
    MISSING = "missing"


class HoldControlReceipt(Enum):
    CLOSE_REQUESTED = "close requested"
    UNDONE = "undone"
    NO_CONTROL_RECEIPT = "no control receipt"


def new_hold_id() -> str:
    return secrets.token_hex(12)


def save_attempt_hold_id(attempt: str) -> str:
    return hashlib.sha256(f'page-save:{attempt}'.encode('ascii')).hexdigest()[:24]


def valid_hold_id(text: str) -> bool:
    return len(text) == 24 and all(character in "0123456789abcdef" for character in text)


def failed(reason: str) -> HeldResponse:
    return HeldResponse(503, "application/json; charset=utf-8", json.dumps({"reason": reason}).encode("utf-8"))


REPLAY_GUARD_RESPONSE = failed(MAY_HAVE_LEFT)


def released_file(response: HeldResponse) -> ReleasedFile:
    return {"state": "released", "status": response.status, "content_type": response.content_type,
            "body": base64.b64encode(response.body).decode("ascii"), "released_at": time.time()}


class Holds:
    """Keep the saved sends of one server and release each one when its time ends.

    The pending ids, their timers and the releases in progress stay in memory, so an undo or a result wait for a
    pending send reads no file. A hold without a timer is read from its file: a result, an undone mark, or a send
    that the next server releases.
    """

    def __init__(self, folder: Path, replay: Replay, *, record_replay: RecordHoldReplay = replay_response,
                 record_undo: Callable[[str], None] = lambda _hold_id: None) -> None:
        self._folder: Path = folder
        self._refusals: Path = folder.with_name(f"{folder.name}-refusals")
        self._controls: Path = folder.with_name(f"{folder.name}-controls")
        self._replay: Replay = replay
        self._record_outcome: RecordHoldReplay = record_replay
        self._record_undo: Callable[[str], None] = record_undo
        self._lock: threading.Condition = threading.Condition()
        self._timers: dict[str, threading.Timer] = {}
        self._releasing: set[str] = set()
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
            if saved["state"] in ("pending", "released", "undone", "closing"):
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

    def has_hold(self, hold_id: str) -> bool:
        """Check for a saved request when the current Undo time is zero."""
        with self._lock:
            if hold_id in self._timers or hold_id in self._releasing or hold_id in self._failed:
                return True
            saved = self._existing(hold_id)
            return saved is not BadFile.UNREADABLE and saved["state"] != "closing"

    def _existing(self, hold_id: str) -> HoldFile | BadFile:
        refusal = self._refusals / f"{hold_id}.json"
        if refusal.exists():
            return self._saved(refusal)
        path = self._file(hold_id)
        return self._saved(path) if path.exists() else BadFile.UNREADABLE

    def hold(self, path: str, headers: Mapping[str, str], body: bytes, seconds: float, *,
             request_id: str = "") -> HeldFields:
        """Save a send or return its existing hold with the remaining Undo time."""
        hold_id = request_id or new_hold_id()
        if not valid_hold_id(hold_id):
            raise ValueError("Invalid hold id")
        saved: PendingFile = {
            "state": "pending", "path": path, "body": base64.b64encode(body).decode("ascii"),
            "headers": {name: value for name, value in headers.items() if name.lower() in REPLAY_HEADERS},
            "due": time.time() + seconds + RELEASE_GRACE_SECONDS}
        with self._lock:
            if hold_id in self._releasing or hold_id in self._failed:
                return {"hold": hold_id, "seconds": 0}
            timer = self._timers.get(hold_id)
            existing = self._existing(hold_id)
            if timer is not None:
                remaining = (max(0.0, existing["due"] - RELEASE_GRACE_SECONDS - time.time())
                             if existing is not BadFile.UNREADABLE and existing["state"] == "pending"
                             and not timer.finished.is_set() else 0.0)
                return {"hold": hold_id, "seconds": remaining}
            if existing is not BadFile.UNREADABLE:
                if existing["state"] != "closing":
                    return {"hold": hold_id, "seconds": 0}
                saved["due"] = time.time()
                saved["close_requested"] = True
                if "control_attempts" in existing:
                    saved["control_attempts"] = existing["control_attempts"]
                seconds = 0
            self._write(hold_id, saved)
            self._schedule(hold_id, saved["due"])
        return {"hold": hold_id, "seconds": seconds}

    def _schedule(self, hold_id: str, due: float) -> None:
        timer = threading.Timer(max(0.0, due - time.time()), self._release, (hold_id,))
        timer.daemon = True
        self._timers[hold_id] = timer
        timer.start()

    def undo(self, hold_id: str, *, attempt: str = "") -> UndoResult:
        """Cancel a send that the server has not released.

        An undone mark replaces the saved words, so a repeated undo, after a lost answer, still says undone.
        The mark is written before the timer stops, so a failed write raises OSError and the send still leaves.
        """
        with self._lock:
            timer = self._timers.get(hold_id)
            if timer is not None:
                saved = self._existing(hold_id)
                undone: UndoneFile = {"state": "undone", "undone_at": time.time()}
                if saved is not BadFile.UNREADABLE and "control_attempts" in saved:
                    undone["control_attempts"] = saved["control_attempts"]
                _ = self._mark_control(undone, attempt, HoldControlReceipt.UNDONE)
                self._write(hold_id, undone)
                del self._timers[hold_id]
                timer.cancel()
            elif hold_id in self._releasing or hold_id in self._failed:
                return UndoResult.ALREADY_SENT
            else:
                saved = self._existing(hold_id)
                if saved is BadFile.UNREADABLE or saved["state"] == "closing":
                    return UndoResult.MISSING
                if saved["state"] != "undone":
                    return UndoResult.ALREADY_SENT
                if self._mark_control(saved, attempt, HoldControlReceipt.UNDONE):
                    self._write(hold_id, saved)
        try:
            self._record_undo(hold_id)
        except (OSError, ValueError) as error:
            print(f"review-links send hold Undo {hold_id}: {error}", file=sys.stderr)
        return UndoResult.UNDONE

    def control_receipt(self, hold_id: str, *, attempt: str = "") -> HoldControlReceipt:
        """Read the persisted control for this hold without replaying the send."""
        if not valid_hold_id(hold_id):
            return HoldControlReceipt.NO_CONTROL_RECEIPT
        with self._lock:
            archived = self._archived_controls(hold_id)
            if (recorded := archived.get(attempt)) is not None:
                return HoldControlReceipt(recorded)
            saved = self._existing(hold_id)
            if saved is not BadFile.UNREADABLE:
                if not attempt:
                    return self._control(saved)
                if recorded := saved.get("control_attempts", {}).get(attempt):
                    return HoldControlReceipt(recorded)
            return HoldControlReceipt.NO_CONTROL_RECEIPT

    def _archived_controls(self, hold_id: str) -> dict[str, str]:
        try:
            stored = (self._controls / hold_id).read_text(encoding="ascii")
        except FileNotFoundError:
            return {}
        if stored in (HoldControlReceipt.UNDONE.value, HoldControlReceipt.CLOSE_REQUESTED.value):
            return {"": stored}
        try:
            controls = cast(object, json.loads(stored))
            if isinstance(controls, dict):
                records = cast(dict[str, object], controls)
                return {attempt: HoldControlReceipt(receipt).value for attempt, receipt in records.items()}
        except (ValueError, RecursionError) as error:
            raise OSError("The retained hold controls cannot be read.") from error
        raise OSError("The retained hold controls must contain receipt records.")

    @staticmethod
    def _mark_control(saved: HoldFile, attempt: str, receipt: HoldControlReceipt) -> bool:
        if not attempt or attempt in saved.get("control_attempts", {}):
            return False
        saved["control_attempts"] = {**saved.get("control_attempts", {}), attempt: receipt.value}
        return True

    def _control(self, saved: HoldFile | BadFile) -> HoldControlReceipt:
        if saved is BadFile.UNREADABLE:
            return HoldControlReceipt.NO_CONTROL_RECEIPT
        if saved["state"] == "undone":
            return HoldControlReceipt.UNDONE
        if saved["state"] == "closing" or (saved["state"] in ("pending", "released")
                                           and saved.get("close_requested") is True):
            return HoldControlReceipt.CLOSE_REQUESTED
        return HoldControlReceipt.NO_CONTROL_RECEIPT

    def _retain_control(self, hold_id: str, saved: HoldFile) -> None:
        receipt = self._control(saved)
        attempts = saved.get("control_attempts", {})
        if receipt is HoldControlReceipt.NO_CONTROL_RECEIPT and not attempts:
            return
        self._write_controls(hold_id, {"": receipt.value, **attempts, **self._archived_controls(hold_id)})

    def _write_controls(self, hold_id: str, controls: dict[str, str]) -> None:
        self._controls.mkdir(mode=0o700, exist_ok=True)
        sync_folder(self._controls.parent)
        write_text_atomic(self._controls / hold_id, json.dumps(controls), new_file_mode=0o600)

    def send_now(self, hold_id: str, *, expect_post: bool = False, attempt: str = "") -> bool:
        """Release a pending send or record that its POST must send at once."""
        with self._lock:
            timer = self._timers.get(hold_id)
            if timer is None:
                if hold_id in self._releasing or hold_id in self._failed:
                    return False
                if archived := self._archived_controls(hold_id):
                    if attempt and attempt not in archived and archived.get("") == HoldControlReceipt.UNDONE.value:
                        self._write_controls(hold_id, {**archived, attempt: HoldControlReceipt.UNDONE.value})
                    return False
                saved = self._existing(hold_id)
                if saved is not BadFile.UNREADABLE and saved["state"] == "undone":
                    if self._mark_control(saved, attempt, HoldControlReceipt.UNDONE):
                        self._write(hold_id, saved)
                    return False
                if not expect_post:
                    return False
                if saved is BadFile.UNREADABLE:
                    closing: ClosingFile = {"state": "closing", "closed_at": time.time()}
                    _ = self._mark_control(closing, attempt, HoldControlReceipt.CLOSE_REQUESTED)
                    self._write(hold_id, closing)
                    return True
                if saved["state"] == "closing" and self._mark_control(saved, attempt, HoldControlReceipt.CLOSE_REQUESTED):
                    self._write(hold_id, saved)
                return saved["state"] == "closing"
            if attempt or expect_post:
                saved = self._existing(hold_id)
                if saved is BadFile.UNREADABLE or saved["state"] != "pending":
                    raise OSError("The pending send could not be read for release.")
                _ = self._mark_control(saved, attempt, HoldControlReceipt.CLOSE_REQUESTED)
                self._write(hold_id, {**saved, "due": time.time(), "close_requested": True})
            timer.cancel()
        threading.Thread(target=self._release, args=(hold_id,), daemon=True).start()
        return True

    def stop_if_idle(self) -> bool:
        """Stop all holds when no replay runs and no hold request is answered. Return whether they stopped.

        A timer that fires after the stop leaves its file pending, and the next server sends it.
        """
        with self._lock:
            self._stopping = not self._releasing and not self._answering
            return self._stopping

    def _release(self, hold_id: str) -> None:
        with self._lock:
            if self._stopping or self._timers.pop(hold_id, None) is None:
                return
            self._releasing.add(hold_id)
        try:
            self._send(hold_id)
        finally:
            with self._lock:
                self._releasing.discard(hold_id)
                self._lock.notify_all()

    def _send(self, hold_id: str) -> None:
        guarded = False
        close_requested = False
        attempts: dict[str, str] = {}
        outcome: HoldReplayOutcome = HoldReplayRefused("The held send could not start.")
        try:
            try:
                saved = cast(PendingFile, json.loads(self._file(hold_id).read_text(encoding="utf-8")))
                close_requested = saved.get("close_requested") is True
                attempts = saved.get("control_attempts", {})
                path, headers, body = saved["path"], saved["headers"], base64.b64decode(saved["body"])
                # The guard prevents a second replay if the server stops during the request.
                guard = released_file(REPLAY_GUARD_RESPONSE)
                if close_requested:
                    guard["close_requested"] = True
                if attempts:
                    guard["control_attempts"] = attempts
                self._write(hold_id, guard)
            except (OSError, ValueError, KeyError, TypeError) as error:
                print(f"review-links send hold {hold_id}: {error}", file=sys.stderr)
                outcome = HoldReplayRefused(f"The held send failed: {error}")
            else:
                guarded = True
                outcome = HoldReplayUnconfirmed()
                try:
                    outcome = self._replay(path, headers, body)
                except TimeoutError:
                    # The handler can still finish after the replay stops waiting.
                    pass
                except (OSError, http.client.HTTPException, ValueError) as error:
                    outcome = HoldReplayUnconfirmed(f"The held send failed: {error}")
        finally:
            self._record_replay(hold_id, outcome, guarded=guarded, close_requested=close_requested, attempts=attempts)

    def _record_replay(self, hold_id: str, outcome: HoldReplayOutcome, *, guarded: bool, close_requested: bool,
                       attempts: dict[str, str]) -> None:
        response = self._record_outcome(hold_id, outcome)
        released = released_file(response)
        if close_requested:
            released["close_requested"] = True
        if attempts:
            released["control_attempts"] = attempts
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
            while hold_id in self._timers or hold_id in self._releasing:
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
            case "closing":
                return HoldState.MISSING
            case "released":
                return HeldResponse(saved["status"], saved["content_type"], base64.b64decode(saved["body"]))

    def recover(self) -> None:
        """Schedule pending holds and record interrupted replays."""
        if not self._folder.is_dir():
            return
        guard = released_file(REPLAY_GUARD_RESPONSE)
        interrupted: list[str] = []
        with self._lock:
            for path in sorted(self._folder.glob("*.json")):
                hold_id = path.stem
                if not valid_hold_id(hold_id) or hold_id in self._failed or hold_id in self._releasing:
                    continue
                saved = self._existing(hold_id)
                if saved is BadFile.UNREADABLE:
                    continue
                if saved["state"] == "pending":
                    self._schedule(hold_id, saved["due"])
                elif (saved["state"] == "released" and saved["status"] == guard["status"]
                      and saved["content_type"] == guard["content_type"] and saved["body"] == guard["body"]):
                    interrupted.append(hold_id)
        for hold_id in interrupted:
            _ = self._record_outcome(hold_id, HoldReplayUnconfirmed())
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
            busy = self._timers.keys() | self._releasing
        for path in self._folder.iterdir():
            hold_id = path.stem
            if hold_id in busy:
                continue
            if path.suffix != ".json" or not valid_hold_id(hold_id):
                if path.is_file() and path.stat().st_mtime < oldest:
                    path.unlink(missing_ok=True)
                continue
            try:
                self._expire_hold(path, oldest)
            except (OSError, ValueError) as error:
                print(f"review-links send hold cleanup {hold_id}: {error}", file=sys.stderr)

    def _expire_hold(self, path: Path, oldest: float) -> None:
        hold_id = path.stem
        saved = self._saved(path)
        if saved is not BadFile.UNREADABLE and saved["state"] == "undone" and saved["undone_at"] < oldest:
            self._record_undo(hold_id)
        with self._lock:
            if hold_id in self._timers or hold_id in self._releasing or self._saved(path) != saved:
                return
            match saved:
                case BadFile.UNREADABLE:
                    path.unlink(missing_ok=True)
                    return
                case {"state": "released", "released_at": stamp} | {"state": "undone", "undone_at": stamp} | {
                    "state": "closing", "closed_at": stamp
                } if stamp < oldest:
                    self._retain_control(hold_id, saved)
                    path.unlink(missing_ok=True)
                case _:
                    pass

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
                    self._retain_control(hold_id, saved)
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
                                answer.read())
        except (OSError, http.client.HTTPException, ValueError):
            return HoldReplayUnconfirmed()
        finally:
            connection.close()
    return replay
