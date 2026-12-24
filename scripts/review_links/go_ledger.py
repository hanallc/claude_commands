"""Keep one ledger record for each Go that nate presses in the Studio."""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
from collections import Counter
from collections.abc import Generator, Iterable, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast

from scripts.production import list_records
from scripts.lib import atomic_file, file_lock
from scripts.production import staff, the_list
from scripts.review_links import change_page, new_item_dialog

GO_PATH = f"/{change_page.CONSOLE_FOLDER}/list-go"
GO_NO_PATH = f"/{change_page.CONSOLE_FOLDER}/list-go-no"
GO_CHECK_PATH = f"/{change_page.CONSOLE_FOLDER}/go-check"
# The page asks here if the server has the Go words that the browser keeps.
GO_WORDS_PATH = f"/{change_page.CONSOLE_FOLDER}/list-go-words"
GO_RETURN_PATH = f"/{change_page.CONSOLE_FOLDER}/go-return"
LEDGER_FOLDER = "go-ledger"
CHECK_COMMAND = "~/.claude/scripts/lib/py ~/.claude/scripts/review_links/go_check.py"
RESULT_COMMAND = "~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py go-result"
GO_ID = re.compile(r"[0-9a-f]{32}")
# The file lock orders the server processes. A file lock is not reentrant across opens, so the thread lock orders
# the threads of one process and lets a holder take the ledger lock again.
_thread_lock = threading.RLock()
_holders: list[Path] = []
_sends_lock = threading.Lock()
_sends: Counter[tuple[str, str]] = Counter()
"""The item and the ask of each answer that this server saves or sends now."""


class GoRecord(TypedDict):
    go_id: str
    ask: str
    item: str
    target: str
    what: str
    time: str
    client: str
    page: str
    used: bool
    sent: dict[str, bool]
    reported: dict[str, bool]
    tracks_request: NotRequired[Literal[True]]
    origin: NotRequired[Literal["Studio"]]
    feedback: NotRequired[str]
    target_name: NotRequired[str]
    names: NotRequired[dict[str, str]]
    words_unconfirmed: NotRequired[list[str]]
    copy_fallback: NotRequired[str]


class GoCheckAnswer(TypedDict):
    ok: bool
    text: str


def token_prefix(ask_id: str) -> str:
    """Sign the Go form of one ask apart from the other List forms."""
    return "go:" + ask_id


def _path(root: Path, go_id: str) -> Path:
    if GO_ID.fullmatch(go_id) is None:
        raise ValueError("unknown go id")
    return root / LEDGER_FOLDER / f"{go_id}.json"


def _read(path: Path) -> GoRecord:
    value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    fields = cast(dict[str, object], value) if isinstance(value, dict) else {}
    states = [fields.get(name) for name in ("sent", "reported")]
    optional = {"origin", "feedback", "target_name", "names", "tracks_request", "words_unconfirmed", "copy_fallback"}
    words_unconfirmed = fields.get("words_unconfirmed", [])
    names = fields.get("names", {})
    if (fields.keys() - optional != GoRecord.__annotations__.keys() - optional
            or ("origin" in fields and fields["origin"] != "Studio") or not isinstance(fields["used"], bool)
             or ("tracks_request" in fields and fields["tracks_request"] is not True)
            or not isinstance(words_unconfirmed, list)
            or not all(isinstance(recipient, str) for recipient in cast(list[object], words_unconfirmed))
            or not isinstance(names, dict)
            or not all(isinstance(text, str) for pair in cast(dict[object, object], names).items() for text in pair)
            or not all(isinstance(text, str) for name, text in fields.items()
                       if name not in ("used", "sent", "reported", "names", "tracks_request", "words_unconfirmed"))
            or not all(isinstance(state, dict) and all(isinstance(name, str) and isinstance(done, bool)
                                                       for name, done in cast(dict[object, object], state).items())
                       for state in states)):
        raise ValueError(f"invalid go ledger record: {path.name}")
    return cast(GoRecord, cast(object, fields))


@contextmanager
def locked(root: Path) -> Generator[None]:
    """Hold the ledger lock of `root` for each process and thread; a holder can take it again."""
    with _thread_lock:
        if _holders:
            yield
            return
        folder = root / LEDGER_FOLDER
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock.exclusive(folder / ".lock"):
            _holders.append(root)
            try:
                yield
            finally:
                _ = _holders.pop()


def read(root: Path, go_id: str) -> GoRecord:
    """Read one record; each write replaces the whole file, so a read needs no lock."""
    return _read(_path(root, go_id))


def delivery_lock(root: Path, go_id: str, *, wait_seconds: float | None = None) -> AbstractContextManager[file_lock.LockResult]:
    """Protect the send and its confirmation without locking the Go check. A limited wait can yield BUSY."""
    path = _path(root, go_id).with_suffix(".lock")
    return file_lock.exclusive(path) if wait_seconds is None else file_lock.exclusive_within(path, wait_seconds)


def closed_ask(entry: GoRecord, *, for_delivery: bool = False
               ) -> tuple[staff.StaffId, list_records.ListItem, list_records.Ask] | None:
    """Match the ledger entry to a closed ask. Only delivery can use a choice."""
    keeper, _, identity = entry["item"].partition("/")
    try:
        item = list_records.load(staff.StaffId(keeper), identity)
    except (OSError, ValueError):
        return None
    ask = next((ask for ask in item.asks if ask.go_id and ask.go_id == entry["go_id"]), None)
    if ask is None or (ask.ask_id, ask.target, ask.what) != (entry["ask"], entry["target"], entry["what"]):
        return None
    if ask.kind is list_records.AskKind.CHOICE and not for_delivery:
        return None
    return staff.StaffId(keeper), item, ask


def record(root: Path, *, ask: list_records.Ask, item: str, recipients: Iterable[staff.StaffId], client: str, page: str,
           moment: datetime, feedback: str = "", target_name: str = "", names: Mapping[str, str] | None = None,
           copy_fallback: staff.StaffId | None = None, go_id: str = "") -> GoRecord:
    """Write the unused, unsent record before the List saves the Go."""
    entry: GoRecord = {"go_id": go_id or secrets.token_hex(16), "ask": ask.ask_id, "item": item, "target": ask.target,
                       "what": ask.what, "time": moment.isoformat(), "client": client, "page": page, "used": False,
                       "sent": dict.fromkeys(recipients, False), "reported": dict.fromkeys(recipients, False),
                       "origin": "Studio"}
    if copy_fallback is not None:
        entry["copy_fallback"] = copy_fallback
    if ask.kind is list_records.AskKind.GO:
        entry["tracks_request"] = True
    if feedback:
        entry["feedback"] = feedback
    if target_name:
        entry["target_name"] = target_name
    if names:
        entry["names"] = dict(names)
    path = _path(root, entry["go_id"])
    with locked(root):
        if not atomic_file.create_text_atomic(path, json.dumps(entry, ensure_ascii=False)):
            if go_id:
                saved = read(root, go_id)
                if (saved["ask"] == ask.ask_id and saved["item"] == item
                        and saved.get("feedback", "") == feedback):
                    return saved
            raise OSError("the go id already exists")
    return entry


def remove(root: Path, go_id: str) -> None:
    """Remove a record whose ask did not close."""
    with locked(root):
        _path(root, go_id).unlink(missing_ok=True)


def mark_sent(root: Path, go_id: str, recipients: Iterable[staff.StaffId],
              unconfirmed_words: set[staff.StaffId]) -> None:
    """Save accepted Go sends and track which recipients still need words confirmation."""
    with locked(root):
        path = _path(root, go_id)
        entry = _read(path)
        sent = dict.fromkeys((str(recipient) for recipient in recipients), True)
        entry["sent"].update(sent)
        pending = set(entry.get("words_unconfirmed", ())).difference(sent).union(unconfirmed_words)
        if pending:
            entry["words_unconfirmed"] = sorted(pending)
        else:
            _ = entry.pop("words_unconfirmed", None)
        atomic_file.write_text_atomic(path, json.dumps(entry, ensure_ascii=False))


def mark_reported(root: Path, go_id: str, recipients: Iterable[staff.StaffId]) -> None:
    """Mark each recipient that the server reported to nate as not delivered."""
    with locked(root):
        path = _path(root, go_id)
        entry = _read(path)
        entry["reported"].update(dict.fromkeys(recipients, True))
        atomic_file.write_text_atomic(path, json.dumps(entry, ensure_ascii=False))


class GoSend:
    """Hold one answer from its save to the end of its send, so the pages do not call the send unconfirmed.

    The send leaves the block before the page gets the result. A press without a send leaves it at the end of the request.
    """

    def __init__(self, root: Path) -> None:
        self._root: Path = root
        self._ask: tuple[str, str] | None = None

    def __enter__(self) -> GoSend:
        return self

    def start(self, item: str, ask_id: str) -> None:
        self._ask = (item, ask_id)
        with _sends_lock:
            _sends[self._ask] += 1

    def draw_again(self) -> None:
        """Change the stamp of an unconfirmed record. The pages keep a row while the stamp of its record stays the same."""
        if self._ask is None:
            return
        item, ask_id = self._ask
        keeper, _, identity = item.partition("/")
        with suppress(OSError, ValueError):
            for ask in list_records.load(staff.StaffId(keeper), identity).asks:
                if ask.ask_id == ask_id and ask.go_id and is_unsent(read(self._root, ask.go_id)):
                    os.utime(_path(self._root, ask.go_id))

    def end(self) -> None:
        if self._ask is None:
            return
        with _sends_lock:
            _sends[self._ask] -= 1
            if not _sends[self._ask]:
                del _sends[self._ask]
        self.draw_again()
        self._ask = None

    def __exit__(self, *_error: object) -> None:
        self.end()


def sending(entry: GoRecord) -> bool:
    """Tell if this server saves or sends this answer now."""
    with _sends_lock:
        return (entry["item"], entry["ask"]) in _sends


def is_unsent(entry: GoRecord) -> bool:
    return not all(entry["sent"].values()) or bool(entry.get("words_unconfirmed"))


def unsent(root: Path) -> tuple[str, ...]:
    """Find each Go with an unsent message or unconfirmed words."""
    found: list[str] = []
    for path in sorted((root / LEDGER_FOLDER).glob("*.json")):
        try:
            entry = read(root, path.stem)
        except (OSError, ValueError):
            continue
        if is_unsent(entry):
            found.append(entry["go_id"])
    return tuple(found)


def check(root: Path, go_id: str, caller: str) -> GoCheckAnswer:
    """Accept one use by the target session and mark the record used."""
    with locked(root):
        try:
            path = _path(root, go_id)
            entry = _read(path)
        except (FileNotFoundError, ValueError):
            return {"ok": False, "text": "no Go has this id."}
        found = closed_ask(entry)
        if found is None:
            return {"ok": False, "text": "the List has no closed ask for this Go."}
        if entry["target"] != caller:
            return {"ok": False, "text": "this Go is for another session."}
        if entry["used"]:
            return {"ok": False, "text": "this Go was already used."}
        if entry.get("tracks_request"):
            keeper, item, ask = found
            if ask.state in (list_records.GoState.RUNNING, list_records.GoState.DONE, list_records.GoState.REFUSED):
                return {"ok": False, "text": "this Go was already used."}
            try:
                _ = the_list.start_go(keeper, item.id, ask.ask_id, go_id, caller=staff.StaffId(caller))
            except (OSError, ValueError) as error:
                return {"ok": False, "text": str(error)}
        entry["used"] = True
        try:
            atomic_file.write_text_atomic(path, json.dumps(entry, ensure_ascii=False))
        except atomic_file.AtomicDurabilityUnconfirmed:
            pass  # atomic_file raises this only after os.replace, so the used mark is on disk.
        except OSError:
            if not entry.get("tracks_request"):
                raise
            # The List's running state already prevents a second use.
        return {"ok": True, "text": entry["what"]}


def give_back(root: Path, keeper: staff.StaffId, identity: str, ask_id: str, *, reason: str, caller: staff.StaffRow
              ) -> GoCheckAnswer:
    """Free a used Go whose action did not start, so its target can check it again.

    The ledger record changes first. After a stop between the two writes, the List still has the Go as running.
    A check then refuses the Go, and the same command completes the return.
    """
    with locked(root):
        try:
            ask = next((ask for ask in list_records.load(keeper, identity).asks if ask.ask_id == ask_id), None)
            if ask is None:
                return {"ok": False, "text": f"{identity} has no ask {ask_id}"}
            the_list.require_go_return(ask, reason, caller=caller)
            path = _path(root, ask.go_id)
            entry = _read(path)
        except (FileNotFoundError, ValueError) as error:
            return {"ok": False, "text": "no Go has this id." if isinstance(error, FileNotFoundError) else str(error)}
        if ask.state is list_records.GoState.GIVEN and not entry["used"]:
            return {"ok": True, "text": ask.state}  # The Go still waits for its start.
        if entry["used"]:
            entry["used"] = False
            with suppress(atomic_file.AtomicDurabilityUnconfirmed):  # The new record is on disk.
                atomic_file.write_text_atomic(path, json.dumps(entry, ensure_ascii=False))
        try:
            returned = the_list.return_go(keeper, identity, ask_id, ask.go_id, reason=reason, caller=caller)
        except ValueError as error:
            return {"ok": False, "text": str(error)}
        return {"ok": True, "text": returned.state}


def message(item: list_records.ListItem, ask: list_records.Ask, entry: GoRecord, agent: str) -> str:
    """Send the selected answer or the grant and its check command. A Go also names the command that returns it."""
    if isinstance(ask.status, list_records.ChoiceAnswered):
        message = f"nate answered {ask.status.answer} on item {item.number}.\nQuestion: {ask.what}"
        return new_item_dialog.append_feedback(message, entry.get("feedback", ""))
    button = "Go" if ask.kind is list_records.AskKind.GO else "Approved"
    go_id = entry["go_id"]
    agent = entry.get("target_name", agent)
    message = (f"{entry.get('origin', 'List page')}: nate pressed {button} for item {item.number}.\n"
            + f"What: {ask.what}\n"
            + f"For: {agent}. Only {agent} can use it, once.\n"
            + f"Go id: {go_id}\n"
            + f"Run this check before you act: {CHECK_COMMAND} {go_id}")
    if ask.kind is list_records.AskKind.GO:
        message += (f"\nIf no part of the action ran, return the Go: {RESULT_COMMAND} {item.id} {ask.ask_id}"
                    + f' --state {the_list.GO_NOT_STARTED} --result "<reason>"')
    return new_item_dialog.append_feedback(message, entry.get("feedback", ""))
