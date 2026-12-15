"""The authoritative account-role map, with a read-only cache on other machines."""
from __future__ import annotations

import fcntl
import json
import os
import pwd
import re
import select
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from functools import wraps
from importlib import import_module
from pathlib import Path
from typing import Literal, NotRequired, ParamSpec, TypeVar, TypedDict, cast

from scripts.accounts import worker_names
from scripts.lib import atomic_file, conf, limit_stops, peer_reach
from scripts.lib.user_zone import user_zone
from scripts.whoami.note_file import NumberedAccountLabel, parse_account_label

ROLE_MAP_HOST = "natedev"
ClaudeGroup = Literal["units", "showrunners", "producers"]
CLAUDE_GROUPS: tuple[ClaudeGroup, ...] = ("units", "showrunners", "producers")
Role = ClaudeGroup | Literal["workers"]
RecordedRefusalWindow = Literal["weekly", "five_hour", "weekly_fable", "unknown"]


def member_account_role(group: ClaudeGroup, family: Literal["claude", "codex"]) -> Role:
    """Select the group that owns the member's account pin."""
    return "workers" if family == "codex" else group


class StoredMemberPin(TypedDict):
    group: Role
    selection: object
    label: str


def member_family_pins(value: object) -> dict[str, object]:
    """Read the family map or infer the family of a legacy flat pin."""
    if not isinstance(value, dict):
        return {}
    fields = cast(dict[str, object], value)
    label = fields.get("label")
    if isinstance(label, str) and isinstance(account := parse_account_label(label), NumberedAccountLabel):
        return {account.tool: fields}
    return fields.copy()


LIVE_MEMBER_PINS = "member_pins"
TEST_MEMBER_PINS = "test_member_pins"


@dataclass(frozen=True)
class RecordedTransitionReason:
    text: str


@dataclass(frozen=True)
class UnavailableTransitionReason:
    """A historical selection did not record its transition reason."""


TransitionReason = RecordedTransitionReason | UnavailableTransitionReason


class StoredGroupSelection(TypedDict):
    label: str
    move_id: str
    cause: Literal["by hand", "refusal", "auto"]
    window: RecordedRefusalWindow
    reset: NotRequired[str]
    why: NotRequired[str]
    at: NotRequired[str]
    source_account: NotRequired[str]


def selection_reason(selection: StoredGroupSelection) -> TransitionReason:
    if "why" in selection:
        return RecordedTransitionReason(selection["why"])
    return UnavailableTransitionReason()


class StoredGroupSelections(TypedDict, total=False):
    units: str | StoredGroupSelection
    showrunners: str | StoredGroupSelection
    producers: str | StoredGroupSelection


def effective_claude_group(groups: Mapping[str, object], group: ClaudeGroup) -> ClaudeGroup:
    """Use the showrunners account until producers have their own selection."""
    return "showrunners" if group == "producers" and "producers" not in groups else group


@dataclass(frozen=True)
class DefaultWorkersClaudeAccount:
    """Use the caller's or showrunners' account for Claude workers."""


@dataclass(frozen=True)
class NamedWorkersClaudeAccount:
    """Use this workers account until the source weekly reset."""

    label: str
    until: datetime

    def __post_init__(self) -> None:
        if re.fullmatch(r"claude[1-9][0-9]*", self.label) is None:
            raise ValueError("invalid Claude workers account")
        if self.until.tzinfo is None:
            raise ValueError("Claude workers route needs an end time with a zone")


WorkersClaudeAccount = NamedWorkersClaudeAccount | DefaultWorkersClaudeAccount
DEFAULT_WORKERS_CLAUDE_ACCOUNT = DefaultWorkersClaudeAccount()


def _workers_claude_account(fields: dict[str, object]) -> WorkersClaudeAccount:
    if "workers_claude" not in fields:
        return DEFAULT_WORKERS_CLAUDE_ACCOUNT
    route = fields["workers_claude"]
    # Older maps had only a label. They cannot keep a route open without an end.
    if isinstance(route, str):
        return DEFAULT_WORKERS_CLAUDE_ACCOUNT
    if not isinstance(route, dict):
        raise ValueError("invalid Claude workers route")
    fields = cast(dict[str, object], route)
    if "until" not in fields:
        return DEFAULT_WORKERS_CLAUDE_ACCOUNT
    label, until = fields.get("label"), fields["until"]
    if not isinstance(label, str) or not isinstance(until, str):
        raise ValueError("invalid Claude workers route")
    return NamedWorkersClaudeAccount(label, datetime.fromisoformat(until))


@dataclass(frozen=True)
class WorkersClaudeRouteChange:
    account: WorkersClaudeAccount
    why: str
    at: str


@dataclass(frozen=True)
class CurrentRoleMap:
    """The authority supplied this map during this command."""


@dataclass(frozen=True)
class CachedAfterFetchFailure:
    at: datetime
    failure: str


@dataclass(frozen=True)
class ExplicitStoredRoleMap:
    at: datetime


RoleMapProvenance = CurrentRoleMap | CachedAfterFetchFailure | ExplicitStoredRoleMap


class TestAccountDocument(TypedDict, total=False):
    claude: str
    codex: str


@dataclass(frozen=True)
class TestAccounts:
    claude: str | None = None
    codex: str | None = None

    def __post_init__(self) -> None:
        for family in ("claude", "codex"):
            label = self.claude if family == "claude" else self.codex
            if label is not None:
                account = parse_account_label(label)
                if not isinstance(account, NumberedAccountLabel) or account.tool != family:
                    raise ValueError(f"invalid {family} test account")

    def account(self, family: Literal["claude", "codex"], *, requested: str = "") -> NumberedAccountLabel:
        label = self.claude if family == "claude" else self.codex
        account = parse_account_label(label or "")
        if not isinstance(account, NumberedAccountLabel):
            raise RoleAccountUnavailable(f"missing {family} test account")
        if requested and parse_account_label(requested) != account:
            raise RoleAccountUnavailable(f"{requested}: the {family} test account is {account.label}")
        return account


@dataclass(frozen=True)
class MalformedTestAccounts:
    def account(self, family: Literal["claude", "codex"], *, requested: str = "") -> NumberedAccountLabel:
        del family, requested
        raise RoleAccountUnavailable("invalid test account route")


def test_accounts(document: Mapping[str, object]) -> TestAccounts | MalformedTestAccounts:
    if "test" not in document:
        return TestAccounts()
    raw = document["test"]
    try:
        if not isinstance(raw, dict):
            raise ValueError("invalid test account route")
        fields = cast(dict[str, object], raw)
        for family, label in fields.items():
            if family not in ("claude", "codex") or not isinstance(label, str):
                raise ValueError(f"invalid {family} test account")
        return TestAccounts(cast(str | None, fields.get("claude")), cast(str | None, fields.get("codex")))
    except ValueError:
        return MalformedTestAccounts()


def reserved_test_label(test: TestAccounts | MalformedTestAccounts, family: Literal["claude", "codex"]) -> str:
    if isinstance(test, MalformedTestAccounts):
        return ""
    label = test.claude if family == "claude" else test.codex
    parsed = parse_account_label(label or "")
    return parsed.label if isinstance(parsed, NumberedAccountLabel) else ""


def check_live_account(test: TestAccounts | MalformedTestAccounts, label: str) -> None:
    parsed = parse_account_label(label)
    if isinstance(parsed, NumberedAccountLabel) and parsed.label == reserved_test_label(test, parsed.tool):
        raise RoleMapWriteRefused(f"{parsed.label}: the {parsed.tool} test route uses this account")


@dataclass(frozen=True)
class RoleMap:
    groups: StoredGroupSelections
    workers: str
    workers_claude: WorkersClaudeAccount = DEFAULT_WORKERS_CLAUDE_ACCOUNT
    provenance: RoleMapProvenance = field(default_factory=CurrentRoleMap, compare=False)
    upcoming_moves: tuple[str, ...] = ()
    test: TestAccounts | MalformedTestAccounts = field(default_factory=TestAccounts)


@dataclass(frozen=True)
class RoleMapChange:
    role: Role
    label: str
    why: str
    at: str
    move_id: str = ""
    cause: Literal["by hand", "refusal", "auto", "credits off"] = "by hand"
    window: RecordedRefusalWindow = "unknown"
    reset: str = ""


@dataclass(frozen=True)
class TestAccountRouteChange:
    claude: str
    codex: str

    def __post_init__(self) -> None:
        _ = TestAccounts(self.claude, self.codex)

    def check_live_routes(self, routes: RoleMap) -> None:
        workers_claude = routes.workers_claude
        if isinstance(workers_claude, NamedWorkersClaudeAccount) and workers_claude.until > datetime.now(timezone.utc):
            if parse_account_label(workers_claude.label) == parse_account_label(self.claude):
                raise RoleMapWriteRefused(f"{self.claude}: the live Claude workers route uses this account")
        for group in CLAUDE_GROUPS:
            selected = cast(str | StoredGroupSelection | None, routes.groups.get(group))
            label = selected["label"] if isinstance(selected, dict) else selected
            if label and parse_account_label(label) == parse_account_label(self.claude):
                raise RoleMapWriteRefused(f"{self.claude}: the live {group} group uses this account")
        if routes.workers and parse_account_label(routes.workers) == parse_account_label(self.codex):
            raise RoleMapWriteRefused(f"{self.codex}: the live workers group uses this account")


class RoleMapUnavailable(ValueError):
    """Neither the authority nor a valid saved map can be read."""


class RoleMapAnomaly(ValueError):
    """The role map contains recoverable invalid data."""


class RoleAccountUnavailable(ValueError):
    """A role has no account that can launch on this machine."""


class RoleMapWriteRefused(ValueError):
    """The authoritative write did not complete."""


class WorkersClaudeRouteDocument(TypedDict):
    label: str
    until: str


class RoleMapDocument(TypedDict):
    groups: StoredGroupSelections
    workers: str
    workers_claude: NotRequired[WorkersClaudeRouteDocument]
    upcoming_moves: NotRequired[list[str]]
    test: NotRequired[TestAccountDocument | None]


class RoleChangeDocument(TypedDict):
    role: Role
    label: str
    why: str
    at: str
    move_id: str
    cause: Literal["by hand", "refusal", "auto", "credits off"]
    window: RecordedRefusalWindow
    reset: str


class RoleHistoryEntry(TypedDict):
    at: str
    label: str
    why: str
    role: NotRequired[Role]
    group: NotRequired[Role]
    account_label: NotRequired[str]
    move_id: NotRequired[str]
    cause: NotRequired[Literal["by hand", "refusal", "auto", "credits off"]]
    window: NotRequired[RecordedRefusalWindow]
    reset: NotRequired[str]
    source_account: NotRequired[str]


def _change_document(change: RoleMapChange | WorkersClaudeRouteChange | TestAccountRouteChange
                     ) -> RoleChangeDocument | dict[str, str]:
    if isinstance(change, TestAccountRouteChange):
        return {"role": "test", "claude": change.claude, "codex": change.codex}
    if isinstance(change, WorkersClaudeRouteChange):
        return {"role": "workers_claude", "label": (change.account.label
            if isinstance(change.account, NamedWorkersClaudeAccount) else ""), "until": (change.account.until.isoformat()
            if isinstance(change.account, NamedWorkersClaudeAccount) else ""), "why": change.why, "at": change.at}
    return RoleChangeDocument(role=change.role, label=change.label, why=change.why, at=change.at,
        move_id=change.move_id, cause=change.cause, window=change.window, reset=change.reset)


class CachedRoleMap(TypedDict):
    at: str
    map: RoleMapDocument


@dataclass(frozen=True)
class MapNotRead:
    """The current command has not read the map yet."""


@dataclass(frozen=True)
class MapReadRefused:
    reason: str


@dataclass(frozen=True)
class NoLocalAccountsState:
    """The command has no cached read of the local account file."""


@dataclass
class CommandRoleMap:
    value: RoleMap | MapNotRead | MapReadRefused
    local_state: worker_names.AccountsState | NoLocalAccountsState = NoLocalAccountsState()


@dataclass(frozen=True)
class FetchRoleMap:
    """Read the authority, falling back to its last usable cache."""


@dataclass(frozen=True)
class StoredRoleMap:
    """Read local authority or saved cache without contacting a remote host."""


RoleMapSource = FetchRoleMap | StoredRoleMap
_command_map: ContextVar[CommandRoleMap | MapNotRead] = ContextVar("role_map", default=MapNotRead())
_role_map_source: ContextVar[RoleMapSource] = ContextVar("role_map_source", default=FetchRoleMap())
P = ParamSpec("P")
R = TypeVar("R")


def role_map_command(function: Callable[P, R]) -> Callable[P, R]:
    """Reuse one remote observation within a command, never across commands."""
    @wraps(function)
    def command(*args: P.args, **kwargs: P.kwargs) -> R:
        if isinstance(_command_map.get(), CommandRoleMap):
            return function(*args, **kwargs)
        token = _command_map.set(CommandRoleMap(MapNotRead()))
        try:
            return function(*args, **kwargs)
        finally:
            _command_map.reset(token)
    return command


@contextmanager
def supplied_role_map(value: RoleMap) -> Generator[None]:
    """Use the caller's role map for this command only."""
    token = _command_map.set(CommandRoleMap(value))
    try:
        yield
    finally:
        _command_map.reset(token)


@contextmanager
def stored_role_map() -> Generator[None]:
    """Read local authority or saved cache only, within an independent scope."""
    source_token = _role_map_source.set(StoredRoleMap())
    map_token = _command_map.set(CommandRoleMap(MapNotRead()))
    try:
        yield
    finally:
        _command_map.reset(map_token)
        _role_map_source.reset(source_token)


def groups_file() -> Path:
    return Path.home() / ".local/state/accounts/groups.json"


def role_map_cache_file() -> Path:
    return groups_file().with_name("role_map_cache.json")


def completion_plan_file() -> Path:
    """The groups that the natedev refusal pass permits other machines to complete."""
    return groups_file().with_name("completion_plan.json")


@dataclass(frozen=True)
class LoginHome:
    path: Path


@dataclass(frozen=True)
class LoginHomeUnread:
    """The password database did not supply the current uid's home."""


def _login_home() -> LoginHome | LoginHomeUnread:
    """Read the current uid's home independently of the process's HOME."""
    try:
        return LoginHome(Path(pwd.getpwuid(os.getuid()).pw_dir))
    except (KeyError, OSError):
        return LoginHomeUnread()


def is_role_map_host() -> bool:
    if socket.gethostname().split(".", 1)[0] == ROLE_MAP_HOST:
        return True
    login_home = _login_home()
    if isinstance(login_home, LoginHomeUnread):
        return True
    try:
        return Path.home().resolve() != login_home.path.resolve()
    except (OSError, RuntimeError):
        # An unconfirmed home must never reach the real remote map.
        return True


class RemoteCommandRefused(OSError):
    """The host ran the command and supplied its refusal for the caller to report."""


@dataclass(frozen=True)
class RequestChannelLease:
    """Keep the SSH input open until the command exits or reaches this limit."""

    seconds: float


class NoRequestChannelLease(Enum):
    INHERIT_STDIN = "use the caller's stdin"


class _StdinOverride(TypedDict, total=False):
    stdin: int


def ssh_role_map(arguments: tuple[str, ...], *, machine: str = ROLE_MAP_HOST,
                 lease: RequestChannelLease | NoRequestChannelLease = NoRequestChannelLease.INHERIT_STDIN,
                 record_timeout: bool = True) -> str:
    """Run an Accounts command on the other machine."""
    configured = timeout = float(conf.read("accounts").whole("role_map_timeout_seconds"))
    command = _role_map_command_line(arguments)
    options: tuple[str, ...] = ()
    stdin: _StdinOverride = {}
    with ExitStack() as channel:
        if isinstance(lease, RequestChannelLease):
            receive, send = os.pipe()
            _ = channel.callback(os.close, receive)
            _ = channel.callback(os.close, send)
            stdin["stdin"] = receive
            options = ("-T", "-S", "none")
            timeout = min(timeout, lease.seconds)

        def call(ssh: list[str]) -> peer_reach.Reply:
            # run kills and reaps SSH on timeout before the caller can release its claims.
            result = subprocess.run(ssh, capture_output=True, text=True, timeout=timeout, **stdin)
            return result.returncode, result.stdout, result.stderr

        try:
            returncode, output, errors = peer_reach.run(machine, [command], call, options=options)
        except subprocess.TimeoutExpired:
            if record_timeout and timeout == configured:
                limit_stops.record(limit_stops.ConfigLimit("accounts", "role_map_timeout_seconds"), configured,
                                   f"accounts {arguments[0] if arguments else 'command'} on {machine}")
            raise
    if returncode:
        message = next((line.strip() for line in reversed(errors.splitlines()) if line.strip()),
                       "remote role map command failed")
        if returncode == 255:
            raise OSError(message)
        raise RemoteCommandRefused(message)
    return output


def _role_map_command_line(arguments: tuple[str, ...]) -> str:
    return "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py " + shlex.join(arguments)


@contextmanager
def hold_role_map_command(arguments: tuple[str, ...]) -> Generator[str]:
    """Keep the host command open until the caller releases its claims."""
    timeout = conf.read("accounts").whole("role_map_timeout_seconds")
    command = ("ssh", "-o", "BatchMode=yes", "-T", "-S", "none", ROLE_MAP_HOST, _role_map_command_line(arguments))
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
    ) as child:
        assert child.stdin is not None and child.stdout is not None
        try:
            deadline = time.monotonic() + timeout
            output = child.stdout.fileno()
            readable = select.poll()
            readable.register(output, select.POLLIN)
            response = b""
            while b"\n" not in response:
                if not readable.poll(max(0, deadline - time.monotonic()) * 1000):
                    raise subprocess.TimeoutExpired(command, timeout)
                part = os.read(output, 4096)
                if not part:
                    code = child.wait(timeout=max(0, deadline - time.monotonic()))
                    _ = errors.seek(0)
                    message = next((line.strip() for line in reversed(errors.read().decode(errors="replace").splitlines())
                                    if line.strip()), "The role map host did not confirm the swap.")
                    if code not in (0, 255):
                        raise RemoteCommandRefused(message)
                    raise OSError(message)
                response += part
            yield response.decode().strip()
        finally:
            child.stdin.close()
            try:
                _ = child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                child.kill()


def _object(path: Path) -> dict[str, object]:
    value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain an object")
    return cast(dict[str, object], value)


def _report_anomaly(message: str) -> None:
    print(f"accounts: anomaly: {message}", file=sys.stderr)


def _refuse_anomaly(message: str) -> None:
    raise RoleMapAnomaly(message)


def _groups(
    raw: dict[str, object],
    report_anomaly: Callable[[str], None] = _report_anomaly,
) -> StoredGroupSelections:
    groups = StoredGroupSelections()
    for group in CLAUDE_GROUPS:
        if group not in raw:
            continue
        value = raw[group]
        if isinstance(value, str):
            if value not in ("default", "~/.claude") and re.fullmatch(r"claude ?[1-9][0-9]*", value) is None:
                raise ValueError(f"invalid {group} account")
            groups[group] = value
            continue
        if not isinstance(value, dict):
            raise ValueError(f"invalid {group} account")
        fields = cast(dict[str, object], value)
        if re.fullmatch(r"claude ?[1-9][0-9]*", str(fields.get("label", ""))) is None:
            raise ValueError(f"invalid {group} account")
        if (not isinstance(fields.get("move_id"), str) or not fields["move_id"]
                or fields.get("cause") not in ("by hand", "refusal", "auto")
                or fields.get("window") not in ("weekly", "five_hour", "weekly_fable", "unknown")):
            report_anomaly(f"invalid {group} transition metadata")
            groups[group] = cast(str, fields["label"])
            continue
        selected = StoredGroupSelection(label=cast(str, fields["label"]), move_id=cast(str, fields["move_id"]),
            cause=cast(Literal["by hand", "refusal", "auto"], fields["cause"]),
            window=cast(RecordedRefusalWindow, fields["window"]))
        for key in ("reset", "at"):
            if key not in fields:
                continue
            try:
                stamp = fields[key]
                if not isinstance(stamp, str) or datetime.fromisoformat(stamp).tzinfo is None:
                    raise ValueError
            except ValueError:
                report_anomaly(f"invalid {group} {key}")
            else:
                selected[key] = stamp
        if "why" in fields:
            why = fields["why"]
            if isinstance(why, str):
                selected["why"] = why
            else:
                report_anomaly(f"invalid {group} reason")
        source = _numbered_source(fields.get("source_account"), group)
        if isinstance(source, NumberedAccountLabel):
            selected["source_account"] = source.label
        groups[group] = selected
    return groups


def _decode_role_map(text: str, report_anomaly: Callable[[str], None]) -> RoleMap:
    value = cast(object, json.loads(text))
    if not isinstance(value, dict):
        raise ValueError("role map must contain an object")
    fields = cast(dict[str, object], value)
    groups, workers = fields.get("groups"), fields.get("workers")
    if not isinstance(groups, dict) or not isinstance(workers, str):
        raise ValueError("invalid role map")
    upcoming = fields.get("upcoming_moves", [])
    if not isinstance(upcoming, list) or not all(isinstance(line, str) for line in cast(list[object], upcoming)):
        raise ValueError("invalid upcoming moves")
    return RoleMap(_groups(cast(dict[str, object], groups), report_anomaly),
                   workers, _workers_claude_account(fields),
                   upcoming_moves=tuple(cast(list[str], upcoming)), test=test_accounts(fields))


def decode_role_map(text: str) -> RoleMap:
    """Decode the role map and report recoverable anomalies."""
    return _decode_role_map(text, _report_anomaly)


def decode_role_map_strict(text: str) -> RoleMap:
    """Refuse a supplied role map if it contains an anomaly."""
    return _decode_role_map(text, _refuse_anomaly)


def _map_document(value: RoleMap) -> RoleMapDocument:
    document = RoleMapDocument(groups=value.groups, workers=value.workers)
    if value.upcoming_moves:
        document["upcoming_moves"] = list(value.upcoming_moves)
    if isinstance(value.workers_claude, NamedWorkersClaudeAccount):
        document["workers_claude"] = WorkersClaudeRouteDocument(
            label=value.workers_claude.label, until=value.workers_claude.until.isoformat())
    if isinstance(value.test, MalformedTestAccounts):
        document["test"] = None
    else:
        test = TestAccountDocument()
        if value.test.claude is not None:
            test["claude"] = value.test.claude
        if value.test.codex is not None:
            test["codex"] = value.test.codex
        if test:
            document["test"] = test
    return document


def encode_role_map(value: RoleMap, *, include_test: bool = True) -> str:
    document = _map_document(value)
    if not include_test:
        _ = document.pop("test", None)
    return json.dumps(document, sort_keys=True)


def _group_document() -> dict[str, object]:
    try:
        return _object(groups_file())
    except FileNotFoundError:
        return {}


def _local_role_map() -> RoleMap:
    raw = _group_document()
    try:
        values = worker_names.configuration(worker_names.read_accounts_document())
    except FileNotFoundError:
        values = {}
    workers = values.get("workers", "")
    if not isinstance(workers, str):
        raise ValueError("invalid workers account")
    return RoleMap(_groups(raw), workers, _workers_claude_account(values), test=test_accounts(raw))


def _atomic_write(path: Path, contents: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            _ = output.write(contents)
        _ = temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _cached_role_map() -> tuple[RoleMap, datetime]:
    saved = _object(role_map_cache_file())
    at = saved["at"]
    if not isinstance(at, str):
        raise ValueError("invalid cache time")
    stamp = datetime.fromisoformat(at)
    if stamp.tzinfo is None:
        raise ValueError("invalid cache time")
    return decode_role_map(json.dumps(saved["map"])), stamp


def read_authoritative_role_map() -> RoleMap:
    """Read the current role map in memory."""
    try:
        if is_role_map_host():
            return _local_role_map()
        return decode_role_map_strict(ssh_role_map(("role-map-read",), record_timeout=False))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        raise RoleMapUnavailable(f"accounts: cannot verify the role map from {ROLE_MAP_HOST}: {error}") from error


def read_role_map(*, fresh: bool = False) -> RoleMap:
    scope = MapNotRead() if fresh else _command_map.get()
    local_state: worker_names.AccountsState | NoLocalAccountsState = NoLocalAccountsState()
    try:
        if isinstance(scope, CommandRoleMap):
            if not isinstance(scope.local_state, NoLocalAccountsState) and scope.local_state != worker_names.accounts_state():
                scope.value = MapNotRead()
            if isinstance(scope.value, RoleMap):
                return scope.value
            if isinstance(scope.value, MapReadRefused):
                raise RoleMapUnavailable(scope.value.reason)
        if is_role_map_host():
            if isinstance(scope, CommandRoleMap):
                local_state = worker_names.accounts_state()
            result = _local_role_map()
        elif not fresh and isinstance(_role_map_source.get(), StoredRoleMap):
            result, stamp = _cached_role_map()
            result = replace(result, provenance=ExplicitStoredRoleMap(stamp))
            _map_observer.get()(result.provenance)
        else:
            try:
                result = decode_role_map(ssh_role_map(("role-map-read",)))
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                result, stamp = _cached_role_map()
                provenance = CachedAfterFetchFailure(stamp, str(error))
                result = replace(result, provenance=provenance)
                _map_observer.get()(provenance)
                print(cached_map_warning(provenance), file=sys.stderr)
            else:
                saved_map = CachedRoleMap(at=datetime.now(timezone.utc).isoformat(),
                    map=_map_document(result))
                _atomic_write(role_map_cache_file(), json.dumps(saved_map) + "\n")
    except RoleMapUnavailable:
        raise
    except (OSError, ValueError, KeyError) as error:
        reason = f"accounts: cannot read role map from {ROLE_MAP_HOST}; no usable map"
        if isinstance(scope, CommandRoleMap):
            scope.local_state = local_state
            scope.value = MapReadRefused(reason)
        raise RoleMapUnavailable(reason) from error
    if isinstance(scope, CommandRoleMap):
        scope.local_state = local_state
        scope.value = result
    return result


def observed_map_provenance() -> RoleMapProvenance:
    """Return the provenance of the same memoized read used by this command."""
    scope = _command_map.get()
    return scope.value.provenance if isinstance(scope, CommandRoleMap) and isinstance(scope.value, RoleMap) else CurrentRoleMap()


@contextmanager
def observe_map_reads(observer: Callable[[RoleMapProvenance], None]) -> Generator[None]:
    token = _map_observer.set(observer)
    try:
        yield
    finally:
        _map_observer.reset(token)


def _ignore_map_read(_provenance: RoleMapProvenance) -> None:
    pass


_map_observer: ContextVar[Callable[[RoleMapProvenance], None]] = ContextVar(
    "map_observer", default=_ignore_map_read)


def cached_map_warning(provenance: CachedAfterFetchFailure) -> str:
    stamp = provenance.at.astimezone(user_zone()).strftime('%Y-%m-%d %H:%M %Z')
    return f"role map from {stamp}; {ROLE_MAP_HOST} fetch failed: {provenance.failure}"


def decode_role_map_change(text: str) -> RoleMapChange | WorkersClaudeRouteChange | TestAccountRouteChange:
    value = cast(object, json.loads(text))
    if not isinstance(value, dict):
        raise ValueError("role change must contain an object")
    fields = cast(dict[str, object], value)
    role, label, why, at = (fields.get(key) for key in ("role", "label", "why", "at"))
    if role == "test":
        claude, codex = fields.get("claude"), fields.get("codex")
        if not isinstance(claude, str) or not isinstance(codex, str) or set(fields) != {"role", "claude", "codex"}:
            raise ValueError("test account change requires one Claude label and one Codex label")
        return TestAccountRouteChange(claude, codex)
    if role == "workers_claude":
        if not all(isinstance(item, str) for item in (label, why, at)):
            raise ValueError("invalid Claude workers route change")
        if datetime.fromisoformat(cast(str, at)).tzinfo is None:
            raise ValueError("invalid route change time")
        until = fields.get("until")
        if label and not isinstance(until, str):
            raise ValueError("Claude workers route needs an end time")
        return WorkersClaudeRouteChange(NamedWorkersClaudeAccount(cast(str, label), datetime.fromisoformat(cast(str, until))) if label
            else DEFAULT_WORKERS_CLAUDE_ACCOUNT, cast(str, why), cast(str, at))
    if role not in ("units", "showrunners", "producers", "workers") or not all(isinstance(item, str) for item in (label, why, at)):
        raise ValueError("invalid role change")
    move_id, reset = fields.get("move_id", ""), fields.get("reset", "")
    cause, window = fields.get("cause", "by hand"), fields.get("window", "unknown")
    if (not isinstance(move_id, str) or not isinstance(reset, str)
            or cause not in ("by hand", "refusal", "auto", "credits off")
            or window not in ("weekly", "five_hour", "weekly_fable", "unknown")):
        raise ValueError("invalid role change")
    if role != "workers" and cause == "credits off":
        raise ValueError("credits off is a workers transition cause")
    change = RoleMapChange(role, cast(str, label), cast(str, why), cast(str, at), move_id, cause, window, reset)
    if datetime.fromisoformat(change.at).tzinfo is None:
        raise ValueError("invalid role change")
    prefix = "codex" if change.role == "workers" else "claude"
    if not change.label.startswith(prefix) or not change.label[len(prefix):].isdigit() or int(change.label[len(prefix):]) < 1:
        raise ValueError("invalid role account")
    return change


@contextmanager
def _groups_lock() -> Generator[None]:
    path = groups_file().with_suffix(".lock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def group_map_write_lock() -> Generator[None]:
    """Recover swap history before a writer replaces either selection."""
    with _groups_lock():
        intent = _role_swap_intent()
        if intent.exists():
            with worker_names.roles_lock():
                _recover_role_swap_intent(intent)
        yield


@dataclass(frozen=True)
class UnrecordedSelectionSource:
    """No numbered source account is available for the selection."""


SelectionSource = NumberedAccountLabel | UnrecordedSelectionSource
LegacyGroupSourceResolver = Callable[[ClaudeGroup, str], SelectionSource]


def _no_legacy_group_source(_group: ClaudeGroup, _label: str) -> UnrecordedSelectionSource:
    return UnrecordedSelectionSource()


def _numbered_source(value: object, role: Role) -> SelectionSource:
    if isinstance(value, str):
        source = parse_account_label(value)
        if isinstance(source, NumberedAccountLabel) and source.tool == ("codex" if role == "workers" else "claude"):
            return source
    return UnrecordedSelectionSource()


def _selected_source(
    values: Mapping[str, object], role: Role, resolve_legacy_group_source: LegacyGroupSourceResolver,
) -> SelectionSource:
    key = role if role == "workers" else effective_claude_group(values, role)
    previous = values.get(key)
    if isinstance(previous, dict):
        previous = cast(dict[str, object], previous).get("label")
    if key != "workers" and isinstance(previous, str) and previous in ("default", "~/.claude"):
        return resolve_legacy_group_source(key, previous)
    return _numbered_source(previous, role)


def named_move_source(role: Role, cause: str, reason: str) -> SelectionSource:
    """Read the source account named in a move reason."""
    if cause == "refusal":
        label, separator, _ = reason.partition(" refused: ")
    elif cause == "auto":
        label, separator, _ = reason.partition(" at ")
    else:
        return UnrecordedSelectionSource()
    return _numbered_source(label, role) if separator else UnrecordedSelectionSource()


def _stored_group_selection(change: RoleMapChange, source: SelectionSource) -> StoredGroupSelection:
    assert change.cause != "credits off"
    selection = StoredGroupSelection(label=change.label, move_id=change.move_id,
        cause=change.cause, window=change.window, why=change.why, at=change.at)
    if change.reset:
        selection["reset"] = change.reset
    if isinstance(source, NumberedAccountLabel):
        selection["source_account"] = source.label
    return selection


def _role_history_entry(change: RoleMapChange, source: SelectionSource) -> RoleHistoryEntry:
    row = RoleHistoryEntry(at=change.at, label=change.label, why=change.why)
    if change.role == "workers":
        row["role"] = "workers"
        row["account_label"] = change.label
    else:
        row["group"] = change.role
    if change.move_id:
        row["move_id"] = change.move_id
    row["cause"] = change.cause
    row["window"] = change.window
    if change.reset:
        row["reset"] = change.reset
    if isinstance(source, NumberedAccountLabel):
        row["source_account"] = source.label
    return row


def _recover_locked_role_history(history: Path) -> None:
    if history.with_name(f".{history.name}.workers").exists():
        with history.open("r+", encoding="utf-8") as source:
            fcntl.flock(source.fileno(), fcntl.LOCK_EX)
            _ = worker_names.migrate_locked_journal(source, history)


def forward_role_map_write(change: RoleMapChange, *options: str) -> str:
    """Send a selection request to the authority and report transport failures."""
    try:
        return ssh_role_map(("role-map-write", json.dumps(_change_document(change), sort_keys=True), *options))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise RoleMapWriteRefused(f"accounts: {ROLE_MAP_HOST} refused {change.role} → {change.label}") from error


def write_role_map(
    change: RoleMapChange | WorkersClaudeRouteChange | TestAccountRouteChange, *,
    resolve_legacy_group_source: LegacyGroupSourceResolver = _no_legacy_group_source,
) -> None:
    change = decode_role_map_change(json.dumps(_change_document(change)))
    if isinstance(change, TestAccountRouteChange):
        _write_test_account_route(change)
        return
    if isinstance(change, WorkersClaudeRouteChange):
        _write_workers_claude_route(change)
        return
    source = named_move_source(change.role, change.cause, change.why)
    if not is_role_map_host():
        _ = forward_role_map_write(change)
        _update_command_map(((change, source),))
        return
    _write_role_changes((change,), f"{change.role} → {change.label}", resolve_legacy_group_source)


def write_role_swap(changes: tuple[RoleMapChange, RoleMapChange], *,
                    resolve_legacy_group_source: LegacyGroupSourceResolver) -> None:
    """Write both Claude selections to the host's group map at once."""
    first, second = changes
    if (not is_role_map_host() or first.role == second.role
            or first.role == "workers" or second.role == "workers"):
        raise RoleMapWriteRefused("accounts: the role swap requires two Claude roles on the role map host")
    _write_role_changes(changes, f"{first.role} and {second.role}", resolve_legacy_group_source)


def recover_role_swap_history(selections: tuple[tuple[ClaudeGroup, str], tuple[ClaudeGroup, str]]) -> bool:
    """Restore missing history for both current selections before members move."""
    with group_map_write_lock(), worker_names.roles_lock():
        raw_groups = _object(groups_file())
        groups = _groups({group: raw_groups[group] for group, _ in selections if group in raw_groups}, _refuse_anomaly)
        expected: list[RoleHistoryEntry] = []
        for group, selection_id in selections:
            selection = cast(str | StoredGroupSelection | None, groups.get(group))
            if not isinstance(selection, dict) or selection["move_id"] != selection_id:
                return False
            if "why" not in selection or "at" not in selection:
                raise ValueError(f"The saved swap for {group} has no reason or time.")
            change = RoleMapChange(group, selection["label"], selection["why"], selection["at"], selection_id,
                                   selection["cause"], selection["window"], selection.get("reset", ""))
            expected.append(_role_history_entry(change, _numbered_source(selection.get("source_account"), group)))
        _append_missing_role_history(expected)
    return True


def _role_swap_intent() -> Path:
    return groups_file().with_name("role-swap-intent.json")


def _recover_role_swap_intent(intent: Path) -> None:
    raw = cast(object, json.loads(intent.read_text(encoding="utf-8")))
    if not isinstance(raw, list) or len(cast(list[object], raw)) != 2:
        raise ValueError("The saved role swap intent is invalid.")
    entries: list[RoleHistoryEntry] = []
    groups = _object(groups_file()) if groups_file().exists() else {}
    published = True
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            raise ValueError("The saved role swap intent is invalid.")
        row = cast(dict[str, object], item)
        group, selection_id = row.get("group"), row.get("move_id")
        if group not in CLAUDE_GROUPS or not isinstance(selection_id, str):
            raise ValueError("The saved role swap intent is invalid.")
        selected = groups.get(group)
        published &= isinstance(selected, dict) and cast(dict[str, object], selected).get("move_id") == selection_id
        entries.append(cast(RoleHistoryEntry, cast(object, row)))
    if published:
        _append_missing_role_history(entries)
    intent.unlink()


def _append_missing_role_history(entries: list[RoleHistoryEntry]) -> None:
    history = groups_file().with_name("roles.jsonl")
    _recover_locked_role_history(history)
    descriptor = os.open(history, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "a+b") as journal:
        fcntl.flock(journal.fileno(), fcntl.LOCK_EX)
        _ = journal.seek(0)
        recorded: set[tuple[str, str]] = set()
        for line in journal:
            try:
                raw = cast(object, json.loads(line))
            except ValueError:
                continue
            if isinstance(raw, dict):
                row = cast(dict[str, object], raw)
                group, selection_id = row.get("group"), row.get("move_id")
                if isinstance(group, str) and isinstance(selection_id, str):
                    recorded.add((group, selection_id))
        for entry in entries:
            if (entry.get("group"), entry.get("move_id")) not in recorded:
                append_journal_line(journal.fileno(), json.dumps(entry, sort_keys=True), valid_row=lambda _row: True)
        os.fsync(journal.fileno())
    atomic_file.sync_folder(history.parent)


def _write_role_changes(changes: tuple[RoleMapChange, ...], description: str,
                        resolve_legacy_group_source: LegacyGroupSourceResolver) -> None:
    history = groups_file().with_name("roles.jsonl")
    try:
        with group_map_write_lock(), worker_names.roles_lock() as state:
            workers = changes[0].role == "workers"
            path = state.file if workers else groups_file()
            previous = path.read_text(encoding="utf-8") if path.exists() else None
            values = _object(path) if previous else {}
            test = test_accounts(_group_document() if workers else values)
            for change in changes:
                check_live_account(test, change.label)
            _recover_locked_role_history(history)
            size = history.stat().st_size if history.exists() else -1
            if workers:
                values = worker_names.configuration(values)
            resolved: list[tuple[RoleMapChange, SelectionSource]] = []
            for change in changes:
                source = named_move_source(change.role, change.cause, change.why)
                if isinstance(source, UnrecordedSelectionSource):
                    source = _selected_source(values, change.role, resolve_legacy_group_source)
                resolved.append((change, source))
            for change, source in resolved:
                values[change.role] = change.label if workers else _stored_group_selection(change, source)
            entries = [_role_history_entry(change, source) for change, source in resolved]
            intent = _role_swap_intent() if len(changes) == 2 else None
            if intent is not None:
                atomic_file.write_locked_atomic(intent, json.dumps(entries), mode=0o600)
            try:
                document = json.dumps(values, sort_keys=True) + "\n"
                if intent is None:
                    _atomic_write(path, document)
                else:
                    atomic_file.write_locked_atomic(path, document, mode=0o600)
                history.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                descriptor = os.open(history, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(descriptor, "a", encoding="utf-8") as output:
                    fcntl.flock(output.fileno(), fcntl.LOCK_EX)
                    for row in entries:
                        append_journal_line(output.fileno(), json.dumps(row, sort_keys=True), valid_row=lambda _row: True)
                    if intent is not None:
                        os.fsync(output.fileno())
                if intent is not None:
                    atomic_file.sync_folder(history.parent)
            except OSError:
                if size < 0:
                    history.unlink(missing_ok=True)
                elif history.exists():
                    with history.open("r+b") as output:
                        _ = output.truncate(size)
                        if intent is not None:
                            os.fsync(output.fileno())
                if previous is None:
                    path.unlink(missing_ok=True)
                elif intent is None:
                    _atomic_write(path, previous)
                else:
                    atomic_file.write_locked_atomic(path, previous, mode=0o600)
                if intent is not None:
                    intent.unlink()
                raise
            if intent is not None:
                intent.unlink()
    except RoleMapWriteRefused:
        raise
    except (OSError, ValueError) as error:
        raise RoleMapWriteRefused(f"accounts: could not write {description} on {ROLE_MAP_HOST}") from error
    _update_command_map(resolved)


def _update_command_map(changes: Iterable[tuple[RoleMapChange, SelectionSource]]) -> None:
    scope = _command_map.get()
    if isinstance(scope, CommandRoleMap) and isinstance(scope.value, RoleMap):
        groups = scope.value.groups.copy()
        workers = scope.value.workers
        for change, source in changes:
            if change.role == "workers":
                workers = change.label
            else:
                groups[change.role] = _stored_group_selection(change, source)
        scope.value = RoleMap(groups, workers, scope.value.workers_claude, test=scope.value.test)


def _write_workers_claude_route(change: WorkersClaudeRouteChange) -> None:
    """Write the route through the same authority and locks as the workers role."""
    try:
        if not is_role_map_host():
            _ = ssh_role_map(("role-map-write", json.dumps(_change_document(change), sort_keys=True)))
        else:
            with group_map_write_lock(), worker_names.roles_lock() as state:
                path = state.file
                stored = _object(path) if path.exists() else {}
                values = worker_names.configuration(stored)
                if isinstance(change.account, NamedWorkersClaudeAccount):
                    check_live_account(test_accounts(_group_document()), change.account.label)
                    values["workers_claude"] = {"label": change.account.label, "until": change.account.until.isoformat()}
                else:
                    _ = values.pop("workers_claude", None)
                # A refusal can ask for the route it already has; the file then keeps its bytes and time.
                if values != stored:
                    _atomic_write(path, json.dumps(values, sort_keys=True) + "\n")
    except RoleMapWriteRefused:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise RoleMapWriteRefused(f"accounts: could not write Claude workers route on {ROLE_MAP_HOST}") from error
    scope = _command_map.get()
    if isinstance(scope, CommandRoleMap) and isinstance(scope.value, RoleMap):
        scope.value = replace(scope.value, workers_claude=change.account)


def _checked_test_account_route(change: TestAccountRouteChange) -> RoleMap:
    routes = _local_role_map()
    change.check_live_routes(routes)
    check_live_member_pin_accounts = cast(Callable[[TestAccountRouteChange], None],
        getattr(import_module("scripts.accounts.moves"), "check_live_member_pin_accounts"))
    check_live_member_pin_accounts(change)
    return routes


def preview_test_account_route(change: TestAccountRouteChange) -> RoleMap:
    with _groups_lock(), worker_names.roles_lock():
        return _checked_test_account_route(change)


def _write_test_account_route(change: TestAccountRouteChange) -> None:
    try:
        if not is_role_map_host():
            _ = ssh_role_map(("role-map-write", json.dumps(_change_document(change), sort_keys=True)))
        else:
            with group_map_write_lock(), worker_names.roles_lock():
                _ = _checked_test_account_route(change)
                path = groups_file()
                document = _object(path) if path.exists() else {}
                route = {"claude": change.claude, "codex": change.codex}
                if document.get("test") != route:
                    document["test"] = route
                    _atomic_write(path, json.dumps(document, sort_keys=True) + "\n")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise RoleMapWriteRefused(f"accounts: could not write the test route on {ROLE_MAP_HOST}: {error}") from error
    scope = _command_map.get()
    if isinstance(scope, CommandRoleMap) and isinstance(scope.value, RoleMap):
        scope.value = replace(scope.value, test=TestAccounts(change.claude, change.codex))


def append_journal_line(descriptor: int, document: str, *, valid_row: Callable[[object], bool]) -> None:
    """Write a complete encoded row on an O_APPEND descriptor under its flock."""
    flags = fcntl.fcntl(descriptor, fcntl.F_GETFL)
    _ = fcntl.fcntl(descriptor, fcntl.F_SETFL, flags | os.O_APPEND)
    data = (document + "\n").encode("utf-8")
    size = os.lseek(descriptor, 0, os.SEEK_END)
    torn = b""
    if size:
        tail = os.pread(descriptor, size, 0)
        if not tail.endswith(b"\n"):
            final = tail.rsplit(b"\n", 1)[-1]
            try:
                if not valid_row(cast(object, json.loads(final))):
                    raise ValueError("invalid journal row")
            except (ValueError, UnicodeError):
                torn = final
            else:
                data = b"\n" + data
    start = size - len(torn)
    if torn:
        os.ftruncate(descriptor, start)
    try:
        _write_journal_bytes(descriptor, data)
    except OSError:
        os.ftruncate(descriptor, start)
        if torn:
            _write_journal_bytes(descriptor, torn)
        raise


def _write_journal_bytes(descriptor: int, data: bytes) -> None:
    while data:
        count = os.write(descriptor, data)
        if count <= 0:
            raise OSError("journal append made no progress")
        data = data[count:]


@dataclass(frozen=True)
class UnreadableAutoMoveHistory:
    """Replay protection is unavailable, so no log entry may run this pass."""


@dataclass(frozen=True)
class RecordedAutoMoves:
    entry_ids: frozenset[str]


def recorded_auto_moves(path: Path) -> RecordedAutoMoves | UnreadableAutoMoveHistory:
    """Recover the journal, then read the IDs of recorded auto moves."""
    try:
        worker_names.recover_pending_journal(path, role_history=True)
    except (OSError, ValueError) as error:
        print(f"account moves: anomaly: cannot read recorded auto moves: {error}")
        return UnreadableAutoMoveHistory()
    return read_auto_move_history(path)


def read_auto_move_history(path: Path) -> RecordedAutoMoves | UnreadableAutoMoveHistory:
    """Read the IDs of recorded auto moves from the current journal."""
    try:
        text = path.read_bytes()
        lines = text.splitlines(keepends=True)
    except FileNotFoundError:
        return RecordedAutoMoves(frozenset())
    except (OSError, ValueError) as error:
        print(f"account moves: anomaly: cannot read recorded auto moves: {error}")
        return UnreadableAutoMoveHistory()
    consumed: set[str] = set()
    try:
        for index, line in enumerate(lines):
            try:
                raw = cast(object, json.loads(line))
            except (ValueError, UnicodeError):
                if index == len(lines) - 1 and not line.endswith(b"\n"):
                    print(f"account moves: skipping torn final line in {path}")
                    continue
                raise
            if not isinstance(raw, dict):
                continue
            fields = cast(dict[str, object], raw)
            why = fields.get("why")
            if (fields.get("cause") == "auto" and fields.get("group") in CLAUDE_GROUPS
                    and isinstance(why, str) and why.startswith("auto: ")):
                consumed.add(why.removeprefix("auto: "))
    except ValueError as error:
        print(f"account moves: anomaly: cannot read recorded auto moves: {error}")
        return UnreadableAutoMoveHistory()
    return RecordedAutoMoves(frozenset(consumed))


@dataclass(frozen=True)
class AutoMoveTarget:
    entry_id: str
    group: ClaudeGroup
    label: str


def repair_selected_auto_moves(entries: tuple[AutoMoveTarget, ...], now: datetime, *,
                               dry_run: bool = False) -> RecordedAutoMoves | UnreadableAutoMoveHistory:
    """Keep replay evidence for choices saved before their history append."""
    history = groups_file().with_name("roles.jsonl")
    try:
        with (nullcontext() if dry_run else _groups_lock()), (nullcontext() if dry_run else worker_names.roles_lock()):
            if dry_run:
                recorded = recorded_auto_moves(history)
            else:
                _recover_locked_role_history(history)
                recorded = read_auto_move_history(history)
            if isinstance(recorded, UnreadableAutoMoveHistory):
                return recorded
            path = groups_file()
            selections = _groups(_object(path)) if path.exists() else StoredGroupSelections()
            consumed = set(recorded.entry_ids)
            missing: list[RoleHistoryEntry] = []
            for entry in entries:
                if entry.group == "producers":
                    selected = selections.get("producers")
                else:
                    selected = selections.get("units") if entry.group == "units" else selections.get("showrunners")
                if (selected is None or isinstance(selected, str) or selected["cause"] != "auto"
                        or selected.get("why") != "auto: " + entry.entry_id
                        or selected["label"] != entry.label):
                    continue
                if entry.entry_id not in consumed:
                    change = RoleMapChange(entry.group, selected["label"], "auto: " + entry.entry_id,
                        selected.get("at", now.isoformat()), selected["move_id"], "auto",
                        selected["window"], selected.get("reset", ""))
                    missing.append(_role_history_entry(change, _numbered_source(selected.get("source_account"), entry.group)))
                consumed.add(entry.entry_id)
            if missing and not dry_run:
                descriptor = os.open(history, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(descriptor, "a", encoding="utf-8") as output:
                    fcntl.flock(output.fileno(), fcntl.LOCK_EX)
                    for row in missing:
                        append_journal_line(output.fileno(), json.dumps(row, sort_keys=True), valid_row=lambda _row: True)
            return RecordedAutoMoves(frozenset(consumed))
    except (OSError, ValueError) as error:
        print(f"account moves: anomaly: cannot read recorded auto moves: {error}")
        return UnreadableAutoMoveHistory()
