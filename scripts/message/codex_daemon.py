#!/usr/bin/env python3
"""Read each account's live Codex daemon and queue through its control socket."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import base64
import json
import math
import os
import socket
import struct
import subprocess
import time
from collections.abc import Callable, Generator, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum, StrEnum
from pathlib import Path
from typing import TypedDict, cast, final

from scripts.lib import conf, operation_deadline

_clock = time.monotonic
CLIENT_PROOF_SECONDS = 2.0


def timeout_seconds() -> float:
    """Daemon discovery budget in seconds."""
    return conf.read("codex_daemon").number("timeout_seconds")


def queue_timeout_seconds() -> float:
    """Queue request budget in seconds."""
    return conf.read("codex_daemon").number("queue_timeout_seconds")


@dataclass(frozen=True)
class CodexDaemon:
    home: Path
    socket: Path


@dataclass(frozen=True)
class DaemonSession:
    thread_id: str
    cwd: str
    status: str
    user_thread: bool = False


@dataclass(frozen=True)
class DaemonUnreadable:
    reason: str


@dataclass(frozen=True)
class DaemonRead:
    owner: CodexDaemon
    sessions: list[DaemonSession] | DaemonUnreadable


class ClientPresence(StrEnum):
    UNCHECKED = "not checked"
    ATTACHED = "attached"
    ABSENT = "absent"


@dataclass(frozen=True)
class UnknownClient:
    reason: str
    recipient: str = ""

    @property
    def warning(self) -> str:
        reason = " ".join(self.reason.split())[:300]
        return f"Codex accepted the message. Arrival is not sure for {self.recipient}. Do not send it again. {reason}"


Arrival = ClientPresence | UnknownClient
ARRIVAL_REPORT = "CODEX_ARRIVAL "


class SavedUnknownClient(TypedDict):
    recipient: str
    reason: str


SavedArrival = ClientPresence | SavedUnknownClient


def encode_arrival(state: Arrival) -> SavedArrival:
    if isinstance(state, UnknownClient):
        return SavedUnknownClient(recipient=state.recipient, reason=state.reason)
    return state


def decode_arrival(value: object) -> Arrival:
    if isinstance(value, str) and value in ClientPresence:
        return ClientPresence(value)
    fields = _as_dict(value)
    recipient, reason = fields.get("recipient"), fields.get("reason")
    if isinstance(recipient, str) and isinstance(reason, str) and recipient and reason:
        return UnknownClient(reason, recipient)
    return ClientPresence.UNCHECKED


def reported_arrival(stderr: str) -> Arrival:
    for line in reversed(stderr.splitlines()):
        if line.startswith(ARRIVAL_REPORT):
            try:
                return decode_arrival(cast(object, json.loads(line.removeprefix(ARRIVAL_REPORT))))
            except (ValueError, RecursionError):
                break
    return ClientPresence.UNCHECKED


@dataclass(frozen=True)
class Submission:
    """Save the last client check before the daemon write."""
    arrival: Arrival
    start: Callable[[Arrival], None]

    def __call__(self) -> None:
        self.start(self.arrival)


@dataclass(frozen=True)
class Queued:
    """Codex accepted the message for the requested thread."""
    arrival: Arrival = ClientPresence.UNCHECKED

    @property
    def warning(self) -> UnknownClient | None:
        return self.arrival if isinstance(self.arrival, UnknownClient) else None


@dataclass(frozen=True)
class QueueFailed:
    reason: str
    arrival: Arrival = ClientPresence.UNCHECKED


class QueueDisconnected(QueueFailed):
    """The connection ended without a response from the daemon."""


@dataclass(frozen=True)
class QueueTimedOut:
    seconds: float
    submitted: bool = False
    arrival: Arrival = ClientPresence.UNCHECKED


@dataclass(frozen=True)
class QueueUnconfirmed:
    reason: str
    arrival: Arrival = ClientPresence.UNCHECKED


QueueResult = Queued | QueueFailed | QueueTimedOut | QueueUnconfirmed


@dataclass(frozen=True)
class _OperationDeadline:
    expires_at: float
    duration_seconds: float

    @classmethod
    def starting_now(cls, duration_seconds: float) -> _OperationDeadline:
        return cls(_clock() + duration_seconds, duration_seconds)

    @property
    def timeout_reason(self) -> str:
        return f"timed out after {self.duration_seconds:g} s"

    def remaining_seconds(self) -> float:
        remaining = self.expires_at - _clock()
        if remaining <= 0:
            raise TimeoutError(self.timeout_reason)
        return remaining


@dataclass(frozen=True)
class _StartReadDeadline:
    """A standalone daemon read starts its own discovery budget."""


_START_READ_DEADLINE = _StartReadDeadline()


def account_daemon(home: Path) -> CodexDaemon:
    """Each account home holds the control socket of its daemon."""
    return CodexDaemon(home, home / "app-server-control/app-server-control.sock")


def daemons(environment: Mapping[str, str]) -> list[CodexDaemon]:
    """Use the account registry; a test socket replaces the entire discovery set."""
    configured = environment.get("ROSTER_CODEX_SOCKET")
    if configured:
        path = Path(configured).expanduser()
        return [CodexDaemon(path.parent.parent, path)]
    from scripts.whoami import agent_accounts

    return [account_daemon(home) for home in agent_accounts.codex_homes(agent_accounts.observe_workers_home())]


def read_daemons(environment: Mapping[str, str], *, timeout: float | None = None) -> list[DaemonRead]:
    """Read every account concurrently within one discovery budget, in registry order."""
    limit = _OperationDeadline.starting_now(timeout) if timeout is not None else None
    owners = daemons(environment)
    if not owners:
        return []
    deadline = _OperationDeadline.starting_now(timeout_seconds())
    if limit is not None and limit.expires_at < deadline.expires_at:
        deadline = limit
    with ThreadPoolExecutor(max_workers=len(owners)) as readers:
        pending = [readers.submit(loaded_sessions, owner.socket, deadline=deadline) for owner in owners]
        return [DaemonRead(owner, result.result()) for owner, result in zip(owners, pending)]


@dataclass(frozen=True)
class DaemonThread:
    """One client owns this loaded user thread."""

    id: str


def prove_thread(home: Path, pid: int, clients: Mapping[int, str], sessions: list[DaemonSession] | DaemonUnreadable,
                 cwd: Callable[[], str]) -> DaemonThread:
    """Match clients by loaded resume claims, then by the single remaining pair."""
    threads = {} if isinstance(sessions, DaemonUnreadable) else {
        session.thread_id: session.cwd for session in sessions if session.user_thread}

    def refusal(reason: str) -> ValueError:
        return ValueError(f"{home}: {reason}. Candidate pids {sorted(clients)}, threads {sorted(threads)}. "
                          + f"Close the other Codex session of {home}, or wait until it ends, then run the command again.")

    if isinstance(sessions, DaemonUnreadable):
        raise refusal(sessions.reason)
    if pid not in clients or len(clients) != len(threads):
        raise refusal("The client and thread counts do not match. A Codex session started with a -c option runs "
                      + "without the daemon. End that session, start it again with a plain codex resume <thread>, "
                      + "then run the command again")
    claims = {client: thread for client, thread in clients.items() if thread in threads}
    free = threads.keys() - set(claims.values())
    if len(free) != len(clients) - len(claims):
        raise refusal("Several clients claim the same thread")
    if pid in claims:
        identity = claims[pid]
    else:
        if len(free) != 1:
            raise refusal("Several clients have no claim")
        identity, = free
        try:
            folder = cwd()
        except (OSError, ValueError) as error:
            raise refusal(str(error)) from error
        if not folder or threads[identity] != folder:
            raise refusal("The working folders differ")
    return DaemonThread(identity)


def _as_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    return cast("dict[str, object]", cast("object", value))


def _as_string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _as_list(value: object) -> list[object]:
    return cast(list[object], value) if isinstance(value, list) else []


def _loads(payload: bytes) -> object:
    return json.loads(payload.decode("utf-8"))  # pyright: ignore[reportAny]


@final
class _WebSocket:
    """The small RFC 6455 subset used by the app-server control socket."""

    def __init__(self, path: Path, deadline: _OperationDeadline) -> None:
        self._deadline = deadline
        self.writes = 0
        self._socket = socket.socket(socket.AF_UNIX)
        try:
            self._prepare_operation()
            self._socket.connect(str(path))
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            self._send_bytes(
                (
                    "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                    f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                    "Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
            )
            response = bytearray()
            while not response.endswith(b"\r\n\r\n"):
                if len(response) >= 64 * 1024:
                    raise ValueError("WebSocket handshake was too large")
                response.extend(self._receive_exact(1))
            first_line = bytes(response).split(b"\r\n", 1)[0]
            if not first_line.startswith(b"HTTP/1.1 101 "):
                detail = first_line.decode("utf-8", errors="replace")
                if first_line.split()[1:2] in ([b"400"], [b"401"], [b"403"], [b"404"]):
                    raise ValueError(f"WebSocket upgrade was refused: {detail}")
                raise ConnectionError(f"WebSocket upgrade was refused: {detail}")
        except BaseException:
            self._socket.close()
            raise

    def close(self) -> None:
        self._socket.close()

    def _prepare_operation(self) -> None:
        self._socket.settimeout(self._deadline.remaining_seconds())

    def _send_bytes(self, payload: bytes, before_write: Callable[[], None] | None = None) -> None:
        self._prepare_operation()
        if before_write is not None:
            before_write()
            self._prepare_operation()
        self._socket.sendall(payload)
        self.writes += 1
        _ = self._deadline.remaining_seconds()

    def _receive_exact(self, size: int) -> bytes:
        received = bytearray()
        while len(received) < size:
            self._prepare_operation()
            chunk = self._socket.recv(size - len(received))
            if not chunk:
                raise ConnectionError("daemon closed the connection")
            received.extend(chunk)
        _ = self._deadline.remaining_seconds()
        return bytes(received)

    def _send_frame(self, opcode: int, payload: bytes, before_write: Callable[[], None] | None = None) -> None:
        mask = os.urandom(4)
        length = len(payload)
        if length < 126:
            header = bytes((0x80 | opcode, 0x80 | length))
        elif length < 65_536:
            header = bytes((0x80 | opcode, 0x80 | 126)) + struct.pack(">H", length)
        else:
            header = bytes((0x80 | opcode, 0x80 | 127)) + struct.pack(">Q", length)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self._send_bytes(header + mask + masked, before_write)

    def send(self, message: Mapping[str, object], before_write: Callable[[], None] | None = None) -> None:
        self._send_frame(0x1, json.dumps(message, separators=(",", ":")).encode("utf-8"), before_write)

    def receive(self) -> dict[str, object]:
        while True:
            first, second = self._receive_exact(2)
            opcode = first & 0x0F
            length = second & 0x7F
            if length == 126:
                length = int(struct.unpack(">H", self._receive_exact(2))[0])
            elif length == 127:
                length = int(struct.unpack(">Q", self._receive_exact(8))[0])
            mask = self._receive_exact(4) if second & 0x80 else b""
            payload = self._receive_exact(length)
            if mask:
                payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
            if opcode == 0x8:
                raise ConnectionError("daemon closed the WebSocket")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode != 0x1:
                continue
            parsed = _loads(payload)
            if not isinstance(parsed, dict):
                raise ValueError("daemon sent a non-object JSON-RPC message")
            return cast("dict[str, object]", cast("object", parsed))


@final
class _RequestRejected(ValueError):
    """The daemon refused the JSON-RPC request."""


@final
class _DaemonClient:
    def __init__(self, path: Path, deadline: _OperationDeadline) -> None:
        self._websocket = _WebSocket(path, deadline)
        self._next_id = 1

    @property
    def writes(self) -> int:
        return self._websocket.writes

    def close(self) -> None:
        self._websocket.close()

    def notify(self, method: str, params: Mapping[str, object] | None = None) -> None:
        message: dict[str, object] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = dict(params)
        self._websocket.send(message)

    def call(self, method: str, params: Mapping[str, object], *,
             before_write: Callable[[], None] | None = None) -> dict[str, object]:
        request_id = self._next_id
        self._next_id += 1
        self._websocket.send(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)}, before_write,
        )
        while True:
            response = self._websocket.receive()
            if response.get("id") != request_id:
                continue
            error = _as_dict(response.get("error"))
            if error:
                reason = _as_string(error.get("message")) or "unknown JSON-RPC error"
                raise _RequestRejected(f"{method}: {reason}")
            result = response.get("result")
            if not isinstance(result, dict):
                raise ValueError(f"{method}: response has no result object")
            return cast("dict[str, object]", cast("object", result))


def _loaded_thread_ids(client: _DaemonClient) -> list[str]:
    thread_ids: list[str] = []
    seen_cursors: set[str] = set()
    cursor = ""
    while True:
        params: dict[str, object] = {"cursor": cursor} if cursor else {}
        result = client.call("thread/loaded/list", params)
        data = result.get("data")
        if not isinstance(data, list):
            raise ValueError("thread/loaded/list: result has no data list")
        for value in cast("list[object]", data):
            if not isinstance(value, str) or not value:
                raise ValueError("thread/loaded/list: data contains an invalid thread id")
            if value not in thread_ids:
                thread_ids.append(value)
        next_cursor = result.get("nextCursor")
        if next_cursor is None or next_cursor == "":
            return thread_ids
        if not isinstance(next_cursor, str):
            raise ValueError("thread/loaded/list: nextCursor is invalid")
        if next_cursor in seen_cursors:
            raise ValueError("thread/loaded/list: nextCursor repeated")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def _read_thread(client: _DaemonClient, thread_id: str) -> DaemonSession:
    result = client.call("thread/read", {"threadId": thread_id, "includeTurns": False})
    thread = _as_dict(result.get("thread"))
    if not thread:
        raise ValueError(f"thread/read: no thread for {thread_id}")
    returned_id = _as_string(thread.get("id"))
    if not returned_id:
        raise ValueError(f"thread/read: thread {thread_id} has no id")
    if returned_id != thread_id:
        raise ValueError(f"thread/read: expected {thread_id}, received {returned_id}")
    return DaemonSession(
        user_thread=(thread.get("threadSource") == "user" and thread.get("ephemeral") is False
                     and thread.get("parentThreadId") is None),
        thread_id=returned_id,
        cwd=_as_string(thread.get("cwd")),
        status=_as_string(_as_dict(thread.get("status")).get("type")) or "unknown",
    )


def loaded_sessions(
    socket_path: Path,
    *,
    deadline: _OperationDeadline | _StartReadDeadline = _START_READ_DEADLINE,
) -> list[DaemonSession] | DaemonUnreadable:
    if isinstance(deadline, _StartReadDeadline):
        deadline = _OperationDeadline.starting_now(timeout_seconds())
    if not socket_path.exists():
        return []
    client: _DaemonClient | None = None
    try:
        client = _DaemonClient(socket_path, deadline)
        _ = client.call(
            "initialize", {"clientInfo": {"name": "roster", "version": "1"}}
        )
        client.notify("initialized")
        sessions = [
            _read_thread(client, thread_id) for thread_id in _loaded_thread_ids(client)
        ]
        _ = deadline.remaining_seconds()
        return sessions
    except TimeoutError:
        return DaemonUnreadable(deadline.timeout_reason)
    except (ConnectionRefusedError, FileNotFoundError):
        # A socket file with no listener is left by a stopped daemon, and a stopped daemon has no sessions.
        return []
    except (ConnectionError, OSError, ValueError, json.JSONDecodeError) as error:
        reason = str(error).splitlines()[0] if str(error).splitlines() else type(error).__name__
        return DaemonUnreadable(reason)
    finally:
        if client is not None:
            client.close()


def _initialize_queue_client(client: _DaemonClient) -> None:
    _ = client.call("initialize", {
        "clientInfo": {"name": "message", "version": "1"},
        "capabilities": {"experimentalApi": True},
    })
    client.notify("initialized")


def _queue_socket(socket_path: Path, thread_id: str, text: str, timeout: float,
                  *, message_id: str = "", before_request: Callable[[], None] | None = None) -> QueueResult:
    deadline = _OperationDeadline.starting_now(timeout)
    client: _DaemonClient | None = None
    before_queue: int | None = None
    try:
        client = _DaemonClient(socket_path, deadline)
        _initialize_queue_client(client)
        before_queue = client.writes
        request = {
            "threadId": thread_id,
            "clientUserMessageId": message_id or f"message-{os.urandom(16).hex()}",
            "input": [{"type": "text", "text": text}],
        }

        def before_write() -> None:
            remaining = deadline.remaining_seconds()
            if before_request is not None:
                with operation_deadline.within(time.monotonic() + remaining):
                    before_request()

        _ = client.call("thread/queue/add", request, before_write=None if before_request is None else before_write)
        _ = deadline.remaining_seconds()
        return Queued()
    except (OSError, ValueError) as error:
        submitted = before_queue is not None and client is not None and client.writes > before_queue
        if isinstance(error, TimeoutError):
            return QueueTimedOut(timeout, submitted=submitted)
        reason = str(error).splitlines()[0] if str(error).splitlines() else type(error).__name__
        if isinstance(error, _RequestRejected):
            if any(word in reason.lower() for word in ("busy", "try again", "temporarily unavailable", "overloaded")):
                return QueueDisconnected(reason)
            return QueueFailed(reason)
        if submitted:
            return QueueUnconfirmed(reason)
        if isinstance(error, OSError):
            return QueueDisconnected(reason)
        return QueueFailed(reason)
    finally:
        if client is not None:
            client.close()


class ConfiguredQueueTimeout(Enum):
    CURRENT = "current"


def client_proof_deadline() -> float:
    """Reserve at least half the remaining operation time for delivery."""
    return time.monotonic() + min(CLIENT_PROOF_SECONDS, operation_deadline.remaining() / 2)


@dataclass(frozen=True)
class AccountClients:
    claims: frozenset[str]
    problem: str

    def attachment(self, thread: str) -> Arrival:
        if thread in self.claims:
            return ClientPresence.ATTACHED
        if self.problem or self.claims:
            return UnknownClient(self.problem or "The client can show another thread after launch.", f"codex:{thread}")
        return ClientPresence.ABSENT


@dataclass(frozen=True)
class CodexClients:
    by_home: dict[Path, dict[int, str]]
    problems: list[str]

    def account(self, home: Path) -> AccountClients:
        try:
            claims = frozenset(self.by_home.get(home.resolve(strict=True), {}).values())
        except (OSError, ValueError) as error:
            return AccountClients(frozenset(), f"Cannot check Codex account {home}: {error}")
        if self.problems:
            return AccountClients(claims, "Cannot check Codex clients: " + ", ".join(self.problems))
        if "" in claims:
            return AccountClients(claims, f"A Codex client in {home} has no thread claim")
        return AccountClients(claims, "")


def scan_clients(deadline: float = math.inf) -> CodexClients:
    from scripts.herdr import pane_reader
    from scripts.herdr.herdr_types import HerdrFailure

    try:
        with operation_deadline.within(min(deadline, client_proof_deadline())):
            operation_deadline.check()
            clients = CodexClients(*pane_reader.codex_process_scan().read_claims(for_delivery=True))
            operation_deadline.check()
            return clients
    except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError) as error:
        return CodexClients({}, [str(error)])


def client_attached(daemon: CodexDaemon, thread: str, *, deadline: float = math.inf) -> Arrival:
    return scan_clients(deadline).account(daemon.home).attachment(thread)


def queue(
    daemon: CodexDaemon,
    thread_id: str,
    text: str,
    timeout: float | ConfiguredQueueTimeout = ConfiguredQueueTimeout.CURRENT,
    *,
    message_id: str = "",
    before_request: Callable[[], None] | None = None,
) -> QueueResult:
    """Queue only through the live daemon that supplied the recipient's row."""
    seconds = queue_timeout_seconds() if isinstance(timeout, ConfiguredQueueTimeout) else timeout

    arrival: Arrival = ClientPresence.UNCHECKED

    def check_client() -> None:
        nonlocal arrival
        arrival = client_attached(daemon, thread_id)
        if arrival is ClientPresence.ABSENT:
            raise ConnectionError(f"codex:{thread_id} waits for a Codex client")
        if isinstance(before_request, Submission):
            before_request.start(arrival)
        elif before_request is not None:
            before_request()

    if message_id or before_request is not None:
        result = _queue_socket(daemon.socket, thread_id, text, seconds, message_id=message_id,
                               before_request=check_client)
        return replace(result, arrival=arrival)
    return _queue_socket(daemon.socket, thread_id, text, seconds)


def _pages(client: _DaemonClient, method: str, **params: object) -> Iterator[dict[str, object]]:
    seen: set[str] = set()
    while True:
        result = client.call(method, params)
        for item in _as_list(result.get("data")):
            yield _as_dict(item)
        cursor = _as_string(result.get("nextCursor"))
        if not cursor:
            return
        if cursor in seen:
            raise ValueError(f"{method}: nextCursor repeated")
        seen.add(cursor)
        params["cursor"] = cursor


def _matches_text(value: object, text: str) -> bool:
    parts = _as_list(value)
    if len(parts) != 1:
        return False
    part = _as_dict(parts[0])
    return part.get("type") == "text" and part.get("text") == text


class BatchReceipt(Enum):
    """What one daemon read proves about a queued batch."""
    RECEIVED = "received"
    # The queue and every turn page were read to the end, and no copy is there.
    ABSENT = "absent"
    # A read failed or passed its deadline, so a copy can still be there.
    UNKNOWN = "unknown"
    # No daemon listens on the socket, so the daemon queue is gone.
    STOPPED = "stopped"


@contextmanager
def _queue_client(socket_path: Path, timeout: float) -> Generator[_DaemonClient]:
    client = _DaemonClient(socket_path, _OperationDeadline.starting_now(timeout))
    try:
        _initialize_queue_client(client)
        yield client
    finally:
        client.close()


def _queue_entries(client: _DaemonClient, thread_id: str) -> Iterator[dict[str, object]]:
    return _pages(client, "thread/queue/list", threadId=thread_id)


def _user_messages(client: _DaemonClient, thread_id: str) -> Iterator[dict[str, object]]:
    for turn in _pages(client, "thread/turns/list", threadId=thread_id, itemsView="full", limit=20):
        for item in map(_as_dict, _as_list(turn.get("items"))):
            if item.get("type") == "userMessage":
                yield item


def batch_received(socket_path: Path, thread_id: str, message_id: str, text: str, *, timeout: float) -> BatchReceipt:
    """Find the batch in the daemon queue or in the thread's turns, and tell a complete miss from a failed read."""
    if not thread_id or not message_id:
        return BatchReceipt.UNKNOWN
    try:
        with _queue_client(socket_path, timeout) as client:
            for entry in _queue_entries(client, thread_id):
                if entry.get("clientUserMessageId") == message_id and _matches_text(entry.get("input"), text):
                    return BatchReceipt.RECEIVED
            for item in _user_messages(client, thread_id):
                if item.get("clientId") == message_id and _matches_text(item.get("content"), text):
                    return BatchReceipt.RECEIVED
    except (ConnectionRefusedError, FileNotFoundError):
        return BatchReceipt.STOPPED
    except (OSError, ValueError):
        return BatchReceipt.UNKNOWN
    return BatchReceipt.ABSENT


@dataclass(frozen=True)
class AcceptedInput:
    """One input that the daemon holds for a conversation. The ID is empty if the client gave none."""
    message_id: str
    text: str


def _input_text(value: object) -> str:
    """Keep each text part as it is. Name each other part on its own line."""
    lines: list[str] = []
    for part in map(_as_dict, _as_list(value)):
        kind = _as_string(part.get("type")) or "unknown"
        if kind == "text":
            lines.append(_as_string(part.get("text")))
            continue
        source = next((found for name in ("path", "name", "url") if (found := _as_string(part.get(name)))), "")
        lines.append(f"[{kind}: {'the embedded data did not move' if source.startswith('data:') else source or 'no source'}]")
    return "\n".join(lines)


def _queued_input(entry: dict[str, object]) -> AcceptedInput:
    return AcceptedInput(_as_string(entry.get("clientUserMessageId")), _input_text(entry.get("input")))


def _failure(error: OSError | ValueError) -> DaemonUnreadable:
    return DaemonUnreadable(" ".join(str(error).split()) or type(error).__name__)


def queued_inputs(socket_path: Path, thread_id: str, *, timeout: float) -> tuple[AcceptedInput, ...] | DaemonUnreadable:
    """Read the inputs whose turn did not start. A stopped daemon holds none."""
    try:
        with _queue_client(socket_path, timeout) as client:
            return tuple(map(_queued_input, _queue_entries(client, thread_id)))
    except (ConnectionRefusedError, FileNotFoundError):
        return ()
    except (OSError, ValueError) as error:
        return _failure(error)


def held_inputs(socket_path: Path, thread_id: str, *, timeout: float) -> tuple[AcceptedInput, ...] | DaemonUnreadable:
    """Read the queued inputs, then the inputs of all turns. An input can move only in that direction."""
    try:
        with _queue_client(socket_path, timeout) as client:
            queued = [*map(_queued_input, _queue_entries(client, thread_id))]
            return (*queued, *(AcceptedInput(_as_string(item.get("clientId")), _input_text(item.get("content")))
                               for item in _user_messages(client, thread_id)))
    except (OSError, ValueError) as error:
        return _failure(error)
