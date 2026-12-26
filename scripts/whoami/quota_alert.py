#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Claude gets one phone reminder when a low account lacks an account-move entry.

Codex refusal broadcasts no-worker mode when no account has capacity.
Failed phone delivery stays due until the next timer pass. Claude recovery closes
its episode silently; /quota_refresh still refreshes readings.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import asyncio
import copy
import hashlib
import json
import math
import os
import pwd
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple, NotRequired, Protocol, TypedDict, Unpack, cast

from scripts.lib import operation_deadline, process_group
from scripts.production import codex_hard_stop, development_roles, duty_alert

from scripts.lib.process_failure import failure_detail
from scripts.lib.process_stop import ProcessLifetime
from scripts.message import send_result, send_budget, session_send
from scripts.agents import remote
from scripts.whoami import note_file, token_expiry

from scripts.lib import conf, file_lock, models_registry, registry_rows  # noqa: E402

from scripts.lib.user_zone import user_zone
from scripts.alerts import switch
from scripts.whoami import agent_accounts
from scripts.accounts import claude_login, moves, next_moves, refusals, role_map
from scripts.whoami import quota_state, run_out, usage_store

from scripts.notify import review, silence

from scripts.whoami.note_file import reset_time
from scripts.whoami.agent_accounts import (ClaudeAccountsInUse, CodexHomeSource, Report,
                            codex_can_work, CodexWorkAvailable, codex_email_on_disk,
                            codex_homes, codex_live, observe_workers_home, NoWorkersHome)

if TYPE_CHECKING:
    from scripts.notify.push_texts import RenderedPush
    from scripts.accounts import accounts
    from scripts.accounts.accounts import CodexWorkersAccount
    from scripts.production import staff


@dataclass(frozen=True)
class CodexHomeReading:
    home: Path
    report: Report
    observed_at: datetime


@dataclass(frozen=True)
class CodexAlertPassReadings:
    workers: CodexWorkersAccount | NoWorkersHome
    selected_account: agent_accounts.RefusingCodexAccount | NoWorkersHome
    checked_homes: tuple[CodexHomeReading, ...]


@dataclass(frozen=True)
class ReadCurrentCodexReadings:
    """A standalone call collects one selection's live readings."""


READ_CURRENT_CODEX_READINGS = ReadCurrentCodexReadings()
UNKNOWN_REFUSAL_WINDOW = refusals.UnknownWindow()
QUEUED_WORKERS_OUTCOME = "workers wait for their queued move"
QUOTA_TEST_ROLE = "QUOTA_TEST_ROLE"


def quota_test_role() -> str:
    """Return the test role only when HOME and the quota state are private."""
    from scripts.production import staff

    name = os.environ.get(QUOTA_TEST_ROLE, "")
    if not name:
        return ""
    try:
        login_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        if Path.home().resolve() == login_home:
            return ""
        live_state = login_home / ".local/state/quota_alert.json"
        if quota_state.state_path().resolve() == live_state.resolve():
            return ""
    except (KeyError, OSError, RuntimeError):
        return ""
    try:
        member = staff.local_snapshot().resolve_member_reference(name)
    except (OSError, RuntimeError):
        return name
    if isinstance(member, staff.StaffRow) and not development_roles.is_test_kind(member.kind):
        return ""
    return name


def may_receive(member: object, test_role: str) -> bool:
    """With a test role set, only test staff may get a message."""
    from scripts.production import staff

    return not test_role or isinstance(member, staff.StaffRow) and development_roles.is_test_kind(member.kind)


WORKER_OWNER_LOOKUP_SECONDS = 0.25
# The Low quota row on the Alerts page (scripts/alerts/registry.py).
LOW_QUOTA_ALERT = 29
# The Claude weekly quota row on the Alerts page (scripts/alerts/registry.py).
CLAUDE_WEEKLY_QUOTA_ALERT = 30


def codex_alert_pass(home: Path | NoWorkersHome, reports: list[Report], observed_at: datetime) -> CodexAlertPassReadings:
    from scripts.accounts.accounts import CodexWorkersAccount

    workers = (home if isinstance(home, NoWorkersHome)
               else CodexWorkersAccount(agent_accounts.codex_home_role_label(home), home))
    identity = home if isinstance(home, NoWorkersHome) else agent_accounts.codex_account(home)
    return CodexAlertPassReadings(
        workers, identity,
        tuple(CodexHomeReading(report.source.home, copy.deepcopy(report), observed_at)
              for report in reports if isinstance(report.source, CodexHomeSource)),
    )


def resolve_codex_readings(value: CodexAlertPassReadings | ReadCurrentCodexReadings, *,
                           now: datetime) -> CodexAlertPassReadings:
    if isinstance(value, CodexAlertPassReadings):
        return value
    home = observe_workers_home()
    async def collect() -> list[Report]:
        return list(await asyncio.gather(*(codex_live(folder) for folder in codex_homes(home)
                                          if folder.is_dir() and codex_email_on_disk(folder))))
    return codex_alert_pass(home, asyncio.run(collect()), now)


@dataclass(frozen=True)
class NoSelectedCodexReading:
    @property
    def report(self) -> Report:
        return Report("Codex", problem="the selected account's current reading is unknown")


def _selected_codex_reading(readings: CodexAlertPassReadings, now: datetime) -> CodexHomeReading | NoSelectedCodexReading:
    identity = readings.selected_account
    if isinstance(identity, agent_accounts.KnownCodexAccount) and not isinstance(readings.workers, NoWorkersHome):
        max_age = timedelta(minutes=conf.read("accounts").whole("usage_stale_minutes"))
        for checked in readings.checked_homes:
            if (checked.home == readings.workers.home and checked.home == identity.home
                    and checked.report.email and checked.report.email.casefold() == identity.login.casefold()
                    and timedelta(0) <= now - checked.observed_at <= max_age):
                return checked
    return NoSelectedCodexReading()


def selected_codex_report(readings: CodexAlertPassReadings, now: datetime) -> Report:
    return _selected_codex_reading(readings, now).report


def codex_swap_line(readings: CodexAlertPassReadings, now: datetime) -> str:
    """Describe the refusal destination without asking the user to swap workers."""
    from scripts.accounts import accounts

    if isinstance(readings.workers, NoWorkersHome):
        return readings.workers.reason
    chosen = accounts.pick("codex", now, exclude=frozenset({readings.workers.label}), keep=accounts.NoKeep())
    if isinstance(chosen, accounts.PickedAccount):
        return f"workers move to {chosen.label} when Codex refuses work"
    return "no other Codex account has room until " + reset_display(chosen.earliest_reset)


def reset_display(reset: refusals.KnownReset | refusals.NoResetKnown | accounts.EarliestReset) -> str:
    from scripts.accounts import accounts

    return (reset.at.astimezone(user_zone()).strftime("%a %Y-%m-%d %H:%M %Z")
            if isinstance(reset, (refusals.KnownReset, accounts.EarliestReset)) else "an unknown reset")


def _save_codex_readings(readings: CodexAlertPassReadings, now: datetime) -> None:
    max_age = timedelta(minutes=conf.read("accounts").whole("usage_stale_minutes"))
    try:
        with usage_store.read_lock():
            held = usage_store.load()
            changed = False
            for checked in readings.checked_homes:
                if (not checked.report.problem and not checked.report.quota_problem
                        and timedelta(0) <= now - checked.observed_at <= max_age):
                    if checked.report.email:
                        previous = held.get(usage_store.key("Codex", checked.report.email), {})
                        if "weekly" in previous:
                            try:
                                if datetime.fromisoformat(previous["weekly"]["at"]) > checked.observed_at:
                                    continue
                            except ValueError:
                                pass
                    changed = usage_store.merge(held, [checked.report], checked.observed_at) or changed
            if changed:
                usage_store.write(held)
    except (OSError, ValueError) as error:
        print(f"usage store: {error}", file=sys.stderr)


def _reading_for_account(readings: CodexAlertPassReadings, identity: agent_accounts.KnownCodexAccount,
                         now: datetime) -> refusals.FreshReading | refusals.StaleReading | refusals.NoReading:
    reading = refusals.stored_reading("codex", identity.login, now)
    if isinstance(reading, refusals.FreshReading):
        max_age = timedelta(minutes=conf.read("accounts").whole("usage_stale_minutes"))
        for checked in readings.checked_homes:
            if (checked.home == identity.home and checked.report.email
                    and checked.report.email.casefold() == identity.login.casefold()
                    and not checked.report.problem and not checked.report.quota_problem
                    and timedelta(0) <= now - checked.observed_at <= max_age
                    # The store drops fractions of a second; recover this pass's exact observation time.
                    and reading.weekly.at == checked.observed_at.replace(microsecond=0)):
                return replace(reading, weekly=replace(reading.weekly, at=checked.observed_at),
                    five_hour=replace(reading.five_hour, at=checked.observed_at)
                    if isinstance(reading.five_hour, refusals.ReadingWindow) else reading.five_hour)
    return reading


def _credits_pay_after(refusal: refusals.AccountRefusal, readings: CodexAlertPassReadings,
                       selected: agent_accounts.KnownCodexAccount) -> bool:
    """Credits are on, and a reading taken after the refusal shows a credit balance."""
    if not isinstance(agent_accounts.codex_credits_setting(selected.label), agent_accounts.CreditsOn):
        return False
    for checked in readings.checked_homes:
        balance = checked.report.credit_balance
        if (checked.home != selected.home or checked.observed_at <= refusal.at or checked.report.problem
                or not checked.report.email or checked.report.email.casefold() != selected.login.casefold()
                or balance is None):
            continue
        if balance == "unlimited":
            return True
        try:
            amount = float(balance)
        except ValueError:
            continue
        if math.isfinite(amount) and amount > 0:
            return True
    return False


def _refusal_blocks_return(readings: CodexAlertPassReadings, selected: agent_accounts.KnownCodexAccount,
                           now: datetime) -> bool:
    """An unresolved refusal keeps work off the account until allowance returns or credits pay."""
    refusal = refusals.load().get(refusals.key("codex", selected.login))
    return (refusal is not None
            and not refusals.resolved(refusal, _reading_for_account(readings, selected, now), now)
            and not _credits_pay_after(refusal, readings, selected))


def _refusal_window(window: refusals.RefusalWindow,
                    reading: refusals.FreshReading | refusals.StaleReading | refusals.NoReading,
                    at: datetime) -> refusals.RefusalWindow:
    if not isinstance(window, refusals.UnknownWindow):
        return window
    if isinstance(reading, refusals.FreshReading):
        exhausted = [known for known, value in ((refusals.KnownWindow("weekly"), reading.weekly),
                                               (refusals.KnownWindow("five_hour"), reading.five_hour))
                     if isinstance(value, refusals.ReadingWindow) and value.at > at and value.left == 0]
        if len(exhausted) == 1:
            return exhausted[0]
    return window


def _finish_workers_transitions(
    now: datetime, journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL,
) -> None:
    """The timer or a resumed worker closes each expired wait once."""
    entries = moves.read_moves() if isinstance(journal, moves.ReadCurrentMoveJournal) else journal
    ended = {entry["move_id"] for entry in entries if entry["kind"] == "wait ended"}
    for entry in entries:
        if entry["tool"] != "codex" or entry["subject"] != "workers" or entry["kind"] != "waited" or entry["move_id"] in ended:
            continue
        reset = datetime.fromisoformat(entry["reset"])
        if reset <= now:
            moves.append_move(moves.WaitEndedMove(kind="wait ended", at=now.isoformat(), tool="codex",
                                                 subject="workers", move_id=entry["move_id"]))
            ended.add(entry["move_id"])


def _room_again(
    now: datetime, journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL,
) -> None:
    from scripts.accounts import accounts

    entries = moves.read_moves() if isinstance(journal, moves.ReadCurrentMoveJournal) else journal
    closed = {entry["move_id"] for entry in entries if entry["kind"] == "room again"}
    pending = [entry for entry in entries if entry["tool"] == "codex" and entry["subject"] == "workers"
               and entry["kind"] == "no room" and entry["move_id"] not in closed]
    if pending:
        chosen = accounts.pick("codex", now, keep=accounts.NoKeep())
        if isinstance(chosen, accounts.PickedAccount):
            for entry in pending:
                moves.append_move(moves.RoomAgainMove(kind="room again", at=now.isoformat(), tool="codex",
                    subject="workers", move_id=entry["move_id"], label=chosen.label))


@dataclass(frozen=True)
class ReadCurrentClaudeSelection:
    """A standalone alert call resolves its account selection before doing any work."""


READ_CURRENT_CLAUDE_SELECTION = ReadCurrentClaudeSelection()


def _selection(value: ClaudeAccountsInUse | ReadCurrentClaudeSelection) -> ClaudeAccountsInUse:
    if isinstance(value, ReadCurrentClaudeSelection):
        # Resolve only standalone calls; injected selections are already fixed.
        from scripts.accounts import accounts

        return accounts.claude_account_selection()
    return value


from scripts.production.showrunners import (
    Showrunner as Showrunner,
    ShowrunnerSettings as ShowrunnerSettings,
    load_settings_from as load_settings_from,
    registered_showrunners as registered_showrunners,
    require_complete,
    socket_for as socket_for,
)


Config = ShowrunnerSettings
STATE = quota_state.state_path()
SESSIONS = Path.home() / ".claude" / "sessions"
PROTOCOL = Path.home() / ".claude" / "docs" / "quota_alerts.md"
AGENTS = Path(__file__).resolve().parent.parent / "agents" / "models_config.sh"
# The same override models_config.sh reads; edit_registry() passes it on explicitly.
NO_WORKER_MODE_SENDER = "quota-alert"
WORKER_STOP_UNIT = "codex-worker-stop"
NO_WORKER_MODE_FYI = "FYI, no action:"
KILL_GRACE = 10


class Episode(TypedDict):
    since: str
    weekly_reset: NotRequired[str]
    reached_zero: NotRequired[bool]
    # "due" until the first low-quota user message succeeds, then its UTC ISO time.
    push: NotRequired[str]
    # UTC ISO time of the successful Codex-refusal user message.
    refusal_push: NotRequired[str]
    # Recipient -> UTC ISO time of the last attempt, delivered or not.
    last: dict[str, str]


class KnownRefusalNotice(TypedDict):
    kind: Literal["known"]
    login: str
    label: str
    push: NotRequired[str]


class UnknownRefusalNotice(TypedDict):
    kind: Literal["unknown"]


RefusalNotice = KnownRefusalNotice | UnknownRefusalNotice


class ZeroEpisodeNotice(TypedDict):
    id: str
    values: dict[str, str]


class CodexZeroEpisode(TypedDict):
    since: str
    weekly_reset: str
    credits: Literal["on", "off"]
    phone: str
    forecast_at: str
    forecast_phone: NotRequired[str]
    # Save empty-queue facts; queued advice is applied only when rendering a retry.
    notice: ZeroEpisodeNotice
    forecast_notice: NotRequired[ZeroEpisodeNotice]
    credits_off_fallback: NotRequired[Literal["waiting_for_next_entry"]]


class WeeklyZeroStopAccount(TypedDict):
    login: str
    weekly_reset: str


class PendingProcessExit(TypedDict):
    pid: int
    start: str


class UnresolvedWorkerCleanup(TypedDict):
    worker: str
    session: str
    reason: str


class PendingWorkerOwner(TypedDict):
    leader: PendingProcessExit
    session: NotRequired[str]
    daemon_sessions: NotRequired[list[str]]
    candidates: NotRequired[list[codex_hard_stop.WorkerCleanupTarget]]


class WeeklyZeroStopCleanup(TypedDict):
    home: str
    workers: list[codex_hard_stop.WorkerCleanupTarget]
    awaiting_exit: list[PendingProcessExit]
    agent: NotRequired[Literal["claude"]]
    unresolved: NotRequired[UnresolvedWorkerCleanup]
    owner_session: NotRequired[str]
    pending_owner: NotRequired[PendingWorkerOwner]
    unreadable_owner: NotRequired[PendingProcessExit]
    leader_signalled: NotRequired[bool]
    signalled_leaders: NotRequired[list[PendingProcessExit]]
    completed: NotRequired[Literal[True]]


class SavedCleanupNotice(TypedDict):
    recipient: str
    text: str


class ClaudeExpiryAttempt(TypedDict):
    weekly_reset: str
    attempted_at: str


class PreviousClaudeExpiryDelivery(TypedDict):
    weekly_reset: str
    delivered_at: str


class TokenExpiryAttempt(TypedDict):
    attempted_at: str
    delivered: bool
    event: str


class PendingClaudeWorkersMove(TypedDict):
    request: moves.RequestedMove
    phase: Literal["preparing", "routing", "recording"]
    previous_route: NotRequired[role_map.WorkersClaudeRouteDocument]
    failure: NotRequired[moves.FailedMove]
    unmoved_workers: NotRequired[list[str]]


class State(TypedDict):
    # Account label ("codex1") -> its open episode.
    episodes: dict[str, Episode]
    claude_expiry: NotRequired[dict[str, ClaudeExpiryAttempt]]
    token_expiry_alerts: NotRequired[dict[str, TokenExpiryAttempt]]
    codex_zero: NotRequired[dict[str, CodexZeroEpisode]]
    refusal_notices: NotRequired[dict[str, RefusalNotice]]
    pending_claude_workers_move: NotRequired[PendingClaudeWorkersMove]
    pending_move_failures: NotRequired[list[moves.FailedMove]]
    workers_move_notices: NotRequired[dict[str, str]]
    # The cause that alert 82 last sent for each queued move that waits, and for each account with no readable move history.
    waiting_move_faults: NotRequired[dict[str, str]]
    no_worker_mode: NotRequired[bool]
    # When the last no-worker mode stop of Codex workers started, in ISO 8601.
    no_worker_stop_at: NotRequired[str]
    weekly_zero_stop_cleanups: NotRequired[dict[str, WeeklyZeroStopCleanup]]
    weekly_zero_stop_reports: NotRequired[dict[str, dict[str, SavedCleanupNotice]]]
    weekly_zero_stop_accounts: NotRequired[dict[str, WeeklyZeroStopAccount]]


class StoredState(TypedDict):
    episodes: dict[str, Episode]
    claude_expiry: NotRequired[dict[str, ClaudeExpiryAttempt | PreviousClaudeExpiryDelivery]]
    token_expiry_alerts: NotRequired[dict[str, TokenExpiryAttempt]]
    codex_zero: NotRequired[dict[str, CodexZeroEpisode]]
    refusal_notices: NotRequired[dict[str, RefusalNotice]]
    pending_claude_workers_move: NotRequired[PendingClaudeWorkersMove]
    pending_move_failures: NotRequired[list[moves.FailedMove]]
    workers_move_notices: NotRequired[dict[str, str]]
    # The cause that alert 82 last sent for each queued move that waits, and for each account with no readable move history.
    waiting_move_faults: NotRequired[dict[str, str]]
    no_worker_mode: NotRequired[bool]
    # When the last no-worker mode stop of Codex workers started, in ISO 8601.
    no_worker_stop_at: NotRequired[str]
    weekly_zero_stop_cleanups: NotRequired[dict[str, WeeklyZeroStopCleanup]]
    weekly_zero_stop_reports: NotRequired[dict[str, dict[str, SavedCleanupNotice]]]
    weekly_zero_stop_accounts: NotRequired[dict[str, WeeklyZeroStopAccount]]


def _drop_legacy_routing(saved: StoredState) -> bool:
    """Remove old family state without interpreting its routing instructions."""
    fields = cast(dict[str, object], cast(object, saved))
    legacy = ("switch", "pending_switch", "pending_routing", "restoration_owed", "restoration_notice",
              "unseen", "closed_family_changes", "workers_recovery_due", "queued_claude_move")
    changed = any(key in fields for key in legacy)
    for notice in (*saved.get("episodes", {}).values(), *saved.get("refusal_notices", {}).values()):
        record = cast(dict[str, object], cast(object, notice))
        for key in ("switch_failed", "failure_pushes"):
            if key in record:
                del record[key]
                changed = True
    return changed


def _stored_state(state: State) -> StoredState:
    saved = StoredState(episodes=state["episodes"])
    if token_attempts := state.get("token_expiry_alerts"):
        saved["token_expiry_alerts"] = token_attempts
    if expiry_attempts := state.get("claude_expiry"):
        saved["claude_expiry"] = {label: attempt for label, attempt in expiry_attempts.items()}
    if "no_worker_mode" in state:
        saved["no_worker_mode"] = state["no_worker_mode"]
    if "no_worker_stop_at" in state:
        saved["no_worker_stop_at"] = state["no_worker_stop_at"]
    if cleanups := state.get("weekly_zero_stop_cleanups"):
        saved["weekly_zero_stop_cleanups"] = cleanups
    if reports := state.get("weekly_zero_stop_reports"):
        saved["weekly_zero_stop_reports"] = reports
    if stop_accounts := state.get("weekly_zero_stop_accounts"):
        saved["weekly_zero_stop_accounts"] = stop_accounts
    if "codex_zero" in state:
        saved["codex_zero"] = state["codex_zero"]
    if "refusal_notices" in state:
        saved["refusal_notices"] = state["refusal_notices"]
    if "pending_claude_workers_move" in state:
        saved["pending_claude_workers_move"] = state["pending_claude_workers_move"]
    if "pending_move_failures" in state:
        saved["pending_move_failures"] = state["pending_move_failures"]
    if "workers_move_notices" in state:
        saved["workers_move_notices"] = state["workers_move_notices"]
    if "waiting_move_faults" in state:
        saved["waiting_move_faults"] = state["waiting_move_faults"]
    return saved


class AgentNote(Protocol):
    path: Path
    tool: str
    label: str

    def get(self, key: str) -> str | None: ...
    def get_list(self, key: str) -> tuple[str, ...]: ...


class Job(NamedTuple):
    name: str
    recipient: str
    text: str
    kind: str


class Ask(NamedTuple):
    """What a direct user message asks: `action`, which the user decides while work goes on or takes before it can."""
    need: Literal["decision", "blocked"]
    action: str


class UserPush(NamedTuple):
    """An actionable quota notice delivered to the user's phone."""
    name: str
    rendered: RenderedPush

    @property
    def summary(self) -> str:
        return self.rendered.title

    @property
    def text(self) -> str:
        return self.rendered.body

    @property
    def ask(self) -> Ask:
        from scripts.notify.user_action import ActionRequired
        assert isinstance(self.rendered.action, ActionRequired)
        assert self.rendered.need in ("decision", "blocked")
        return Ask(self.rendered.need, self.rendered.action.text)


class QuotaStatusNote(NamedTuple):
    """Quota information recorded in the log without a phone delivery."""
    name: str
    text: str


QuotaNotice = UserPush | QuotaStatusNote


def load_config() -> Config:
    return load_settings_from(conf.path("showrunners"))


def showrunners_now() -> list[Showrunner]:
    """Every showrunner with an update timer. None when the session records cannot say who runs."""
    try:
        return require_complete(registered_showrunners())
    except OSError as error:
        print(f"quota-alert: showrunners unknown: {error}", file=sys.stderr)
        return []


@dataclass(frozen=True)
class QuotaRecipient:
    address: str
    duty: duty_alert.Recipient | None = None

    def message(self, text: str) -> str:
        return self.duty.message(text) if self.duty is not None else text


def recipients(config: Config, here: str | None = None) -> list[QuotaRecipient]:
    """Recipients for five-hour, Claude no-room and blocked next-head notices."""
    from scripts.message import send
    from scripts.production import staff

    membership = staff.snapshot()
    test_role = quota_test_role()
    duty = config["always"]
    try:
        standing = duty_alert.recipient(duty, membership)
    except (OSError, ValueError) as error:
        print(f"quota-alert: cannot route {duty}: {' '.join(str(error).splitlines())}", file=sys.stderr)
        standing = None
    standing_address = standing.address if standing is not None else ""
    names = [runner["name"] for runner in showrunners_now() if runner["session"]]
    if standing is not None:
        names.insert(0, standing_address)
    excluded = send.staff_named(here, membership) if here and not here.startswith("uds:") else None
    found: dict[str, QuotaRecipient] = {}
    identities: set[str] = set()
    for target in names:
        member = send.staff_named(target, membership) if not target.startswith("uds:") else None
        if not may_receive(member, test_role):
            continue
        if isinstance(member, staff.StaffRow):
            if isinstance(excluded, staff.StaffRow) and member.id == excluded.id:
                continue
            if member.id in identities:
                continue
            identities.add(member.id)
            address = target if target == standing_address or target.startswith("session:") else str(member.id)
        elif target.startswith(("session:", "uds:")):
            address = target
        else:
            raise ValueError(f"{target}: no staff recipient")
        if address != here:
            _ = found.setdefault(address, QuotaRecipient(address, standing if address == standing_address else None))
    return list(found.values())


def _normalize_notice_text(notice: ZeroEpisodeNotice) -> None:
    notice["values"] = {key: note_file.canonical_label_text(value)
                        for key, value in notice["values"].items()}


def _write_state(state: State) -> None:
    """Save under the caller's state lock, including before a registry edit."""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_name(f".{STATE.name}.tmp")
    _ = tmp.write_text(json.dumps(_stored_state(state), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, STATE)


QUOTA_CHILD_ENVIRONMENT = (
    "HOME", QUOTA_TEST_ROLE, "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR", "CONF_DIR", "STAFF_FILE", "AGENT_NOTES_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
    "HERDR_SOCKET_PATH", "HERDR_BIN", "BROADCAST_SEND",
)


def _quota_child_environment() -> tuple[str, ...]:
    return tuple(f"{key}={os.environ[key]}" for key in QUOTA_CHILD_ENVIRONMENT if key in os.environ)


def _quota_unit(unit: str) -> str:
    if not quota_test_role():
        return unit
    scope = hashlib.sha256(os.fsencode(Path.home())).hexdigest()[:12]
    return f"{unit}-test-{scope}"


def _start_detached(what: str, script: str | Callable[[], list[str]], arguments: Callable[[], list[str]] = list, *,
                    environment: tuple[str, ...] = (), unit_options: tuple[str, ...] = ()) -> bool:
    """Start one transient unit for a script; a failed start prints one line."""
    try:
        scripts = Path(__file__).resolve().parents[1]
        child = [str(scripts / "lib/py"), str(scripts / script), *arguments()] if isinstance(script, str) else script()
        if quota_test_role():
            environment = (*_quota_child_environment(), *environment)
            unit_options = ("--expand-environment=no", *unit_options)
        command = [os.environ.get("SHUTDOWN_SYSTEMD_RUN", "systemd-run"), "--user", "--collect", "--quiet", "--no-block",
                   *unit_options,
                   "--working-directory=" + str(scripts.parent), *(f"--setenv={item}" for item in environment),
                   "--", *child]
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"quota-alert: {what} failed: {' '.join(str(error).split())}")
        return False
    if result.returncode:
        print(f"quota-alert: {what} failed: exit {result.returncode}")
        return False
    return True


def _worker_mode_text(active: bool) -> str:
    return quota_state.no_worker_notice() if active else conf.read("accounts").text("no_worker_mode_off")


def _broadcast_worker_mode(active: bool, *, stop_on_entry: bool) -> bool:
    """Announce the mode after the state lock closes.

    The duty in `no_worker_mode_fyi` gets one copy for information only.
    """
    from scripts.production import staff

    def notice() -> list[str]:
        text = _worker_mode_text(active)
        return [*(("--here",) if test_role else ()), "--from", NO_WORKER_MODE_SENDER, "--showrunners", text, "--units", text]

    test_role = quota_test_role()
    # A local retry broadcast selects only recorded test roles.
    environment = (f"BROADCAST_DELIVERY_ID={uuid.uuid4().hex}",) if test_role else ()
    if test_role:
        started = _start_detached("no-worker mode broadcast", "production/broadcast.py", notice, environment=environment)
    else:
        started = _start_detached("no-worker mode broadcast", "production/broadcast.py", notice)
    try:
        value = conf.read("accounts").text("no_worker_mode_fyi")
        if value:
            duty = duty_alert.parse("no_worker_mode_fyi", value)
            members = staff.snapshot()
            recipient = duty_alert.recipient(duty, members)
            if may_receive(members.by_id(recipient.staff_id), test_role):
                _ = _start_detached(f"no-worker mode FYI to {recipient.address}", _fyi(recipient, active))
    except (OSError, ValueError) as error:
        print(f"quota-alert: no-worker mode FYI failed: {' '.join(str(error).split())}")
    if active and stop_on_entry:
        _start_worker_stop(["stop"])
    return started


def _start_worker_stop(arguments: list[str]) -> None:
    """Start the no-worker mode stop; the unit name lets only one stop run at a time."""
    _ = _start_detached("Codex worker stop", "production/worker_capacity.py", lambda: arguments,
                        unit_options=(f"--unit={_quota_unit(WORKER_STOP_UNIT)}",))


def _worker_stop_due(state: State, *, mode_before: bool) -> bool:
    """Stamp each stop start; True when a mode that stays on is due another stop.

    A stop at mode entry can leave workers that it did not prove stopped, so the stop repeats.
    """
    if not state.get("no_worker_mode", False):
        _ = state.pop("no_worker_stop_at", None)
        return False
    now = datetime.now(timezone.utc)
    last = state.get("no_worker_stop_at")
    if mode_before and last is not None:
        try:
            wait = timedelta(minutes=conf.read("accounts").whole("no_worker_stop_repeat_minutes"))
            if now - datetime.fromisoformat(last) < wait:
                return False
        except (conf.Unusable, ValueError) as error:
            print(f"quota-alert: Codex worker stop repeat failed: {' '.join(str(error).split())}")
            return False
        state["no_worker_stop_at"] = now.isoformat()
        return True
    state["no_worker_stop_at"] = now.isoformat()
    return False


def _fyi(recipient: duty_alert.Recipient, active: bool) -> Callable[[], list[str]]:
    def command() -> list[str]:
        return session_send.send_argv(*(("--here",) if quota_test_role() else ()), "--to", recipient.address,
                                      "--from", NO_WORKER_MODE_SENDER,
                                      "--text", recipient.message(f"{NO_WORKER_MODE_FYI} {_worker_mode_text(active)}"),
                                      urgent=False, python_interpreter=session_send.PYTHON_LAUNCHER)
    return command


def _start_no_worker_mode(state: State, readiness: agent_accounts.CodexWorkReadiness,
                          destination: accounts.PickedAccount | accounts.NoAccountWithRoom) -> bool:
    """Enter only when the workers account is exhausted and no other account can work."""
    from scripts.accounts import accounts

    if (not isinstance(readiness, agent_accounts.CodexWorkExhausted)
            or not isinstance(destination, accounts.NoAccountWithRoom)):
        return False
    if socket.gethostname().split(".", 1)[0] != role_map.ROLE_MAP_HOST:
        return False
    state["no_worker_mode"] = True
    return True


@contextmanager
def state_file(*, stop_on_mode_entry: bool = True, check_stop_due: bool = True,
               announce_mode_change: bool = True) -> Generator[State]:
    """The state under an exclusive lock, written back on exit.

    alert() holds it only around its reads, writes and registry edits, never across
    a relay. Hold it during queued edits to save their result.
    """
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with open(STATE.with_name(f".{STATE.name}.lock"), "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state: State
        migrated = False
        try:
            saved = cast(StoredState, json.loads(STATE.read_text(encoding="utf-8")))
            migrated = _drop_legacy_routing(saved)
            state = State(episodes={})
            state["episodes"] = {note_file.canonical_label(label): episode for label, episode in saved.get("episodes", {}).items()}
            token_attempts = {slot: attempt for slot, attempt in saved.get("token_expiry_alerts", {}).items()
                              if not slot.startswith("mac_fallback/")}
            if token_attempts:
                state["token_expiry_alerts"] = token_attempts
            if "claude_expiry" in saved:
                state["claude_expiry"] = {
                    note_file.canonical_label(label): ClaudeExpiryAttempt(
                        weekly_reset=attempt["weekly_reset"],
                        attempted_at=attempt["attempted_at"] if "attempted_at" in attempt else attempt["delivered_at"])
                    for label, attempt in saved["claude_expiry"].items()
                }
            if "codex_zero" in saved:
                state["codex_zero"] = {note_file.canonical_label(label): episode for label, episode in saved["codex_zero"].items()}
                for episode in state["codex_zero"].values():
                    _normalize_notice_text(episode["notice"])
                    if "forecast_notice" in episode:
                        _normalize_notice_text(episode["forecast_notice"])
            if "refusal_notices" in saved:
                state["refusal_notices"] = {note_file.canonical_label(label): notice for label, notice in saved["refusal_notices"].items()}
                for notice in state["refusal_notices"].values():
                    if notice["kind"] == "known":
                        notice["label"] = note_file.canonical_label(notice["label"])
            if "workers_move_notices" in saved:
                state["workers_move_notices"] = saved["workers_move_notices"]
            if "waiting_move_faults" in saved:
                state["waiting_move_faults"] = saved["waiting_move_faults"]
            if "no_worker_mode" in saved:
                state["no_worker_mode"] = saved["no_worker_mode"]
            if "no_worker_stop_at" in saved:
                state["no_worker_stop_at"] = saved["no_worker_stop_at"]
            if "weekly_zero_stop_cleanups" in saved:
                state["weekly_zero_stop_cleanups"] = saved["weekly_zero_stop_cleanups"]
            if "weekly_zero_stop_reports" in saved:
                state["weekly_zero_stop_reports"] = saved["weekly_zero_stop_reports"]
            if "weekly_zero_stop_accounts" in saved:
                state["weekly_zero_stop_accounts"] = saved["weekly_zero_stop_accounts"]
            if "pending_claude_workers_move" in saved:
                state["pending_claude_workers_move"] = saved["pending_claude_workers_move"]
            if "pending_move_failures" in saved:
                state["pending_move_failures"] = saved["pending_move_failures"]
        except (OSError, ValueError):
            state = State(episodes={})
        before = json.dumps(_stored_state(state), sort_keys=True)
        mode_before = state.get("no_worker_mode", False)
        for episode in state["episodes"].values():
            _ = cast(dict[str, object], cast(object, episode)).pop("acknowledged", None)
        yield state
        repeat_stop = check_stop_due and _worker_stop_due(state, mode_before=mode_before)
        if migrated or json.dumps(_stored_state(state), sort_keys=True) != before:
            _write_state(state)
        mode_after = state.get("no_worker_mode", False)
    if mode_after != mode_before:
        if announce_mode_change:
            _ = _broadcast_worker_mode(mode_after, stop_on_entry=stop_on_mode_entry)
    elif repeat_stop:
        _start_worker_stop(["stop", "--repeat"])



def percent(note: AgentNote, *, whole: bool = False) -> str:
    value = note_file.remaining(note)
    if value is None:
        return "unknown"
    if not whole:
        return f"{value:g}%"
    if not 0 <= value <= 100:
        return "unknown"
    if 0 < value < 1:
        return "<1%"
    return f"{math.floor(value)}%"


def low(notes: list[AgentNote], threshold: float, *, now: datetime) -> list[AgentNote]:
    """Notes in use at or under the threshold in a window that has not reset."""
    return [note for note in notes
            if note_file.in_use(note) and note_file.ahead(note.get("resets"), now=now)
            and (value := note_file.remaining(note)) is not None and value <= threshold]


def recovered(name: str, notes: list[AgentNote], threshold: float,
              selection: ClaudeAccountsInUse, now: datetime,
              codex_readings: CodexAlertPassReadings,
              episode: Episode) -> bool:
    """Known to be out of the low state. An unknown reading is not a recovery."""
    del selection
    note = next((note for note in notes if note.label == name), None)
    parsed_label = note_file.parse_account_label(name)
    if isinstance(parsed_label, note_file.NumberedAccountLabel) and parsed_label.tool == "codex":
        reset_at = episode.get("weekly_reset")
        if reset_at:
            try:
                if datetime.fromisoformat(reset_at) <= now:
                    return True
            except ValueError:
                pass
        if episode.get("reached_zero"):
            return False
        if note is None:
            return False
        max_age = timedelta(minutes=conf.read("accounts").whole("usage_stale_minutes"))
        for checked in codex_readings.checked_homes:
            report = checked.report
            if (report.email and report.email.casefold() == (note.get("login") or "").casefold()
                    and not report.problem
                    and timedelta(0) <= now - checked.observed_at <= max_age):
                value, reset = report.weekly_remaining, report.weekly_reset
                if value is not None and reset is not None and reset > now and value > threshold:
                    return True
        reset = reset_time(note.get("resets"))
        return isinstance(reset, note_file.KnownReset) and reset.value <= now
    if isinstance(parsed_label, note_file.NumberedAccountLabel) and parsed_label.tool == "claude":
        reset_at = episode.get("weekly_reset")
        if reset_at:
            try:
                if datetime.fromisoformat(reset_at) <= now:
                    return True
            except ValueError:
                pass
        if note is None:
            return False
        value = note_file.remaining(note)
        if value is not None and math.isfinite(value) and value > threshold:
            return True
        reset = reset_time(note.get("resets"))
        return isinstance(reset, note_file.KnownReset) and reset.value <= now
    if note is None or not note_file.in_use(note):
        return True
    value = note_file.remaining(note)
    return value is not None and value > threshold


def close_recovered(state: State, notes: list[AgentNote], threshold: float,
                    selection: ClaudeAccountsInUse, now: datetime,
                    codex_readings: CodexAlertPassReadings) -> list[str]:
    """Remove the episodes whose account recovered and return their names."""
    episodes = state["episodes"]
    closed = [name for name in episodes if recovered(name, notes, threshold, selection, now, codex_readings, episodes[name])]
    for name in closed:
        del episodes[name]
        notices = state.get("refusal_notices", {})
        for home, notice in list(notices.items()):
            if notice["kind"] == "known" and notice["label"] == name:
                del notices[home]
    return closed


def registry_assignments(text: str | None = None) -> dict[str, str]:
    """Read the active family for each role profile."""
    if text is None:
        text = models_registry.registry_text()
    rows = registry_rows.configuration_rows(text)
    assignments: dict[str, str] = {}
    for row in rows:
        if row.section != "roles" or not row.key:
            continue
        role = registry_rows.parse_role_key(row.key)
        if role.setting != "model":
            continue
        _, name = registry_rows.role_write_address(role)
        assignments[name] = models_registry.parse_role_profiles(row.value)[0].family
    return assignments


@dataclass(frozen=True)
class WorkerFamilyKept:
    notice: str


def edit_registry(editor: str, *args: str) -> str | WorkerFamilyKept | None:
    """Run a validated registry editor and return its failure cause.

    The edit is live at once and never waits for main; publish_registry() pushes it later.
    A timeout stops the process group before the caller reads the result.
    """
    command = ["bash", "-c", f'source "$0" && {editor} "$@"', str(AGENTS), *args]
    timeout = conf.read("accounts").whole("quota_edit_timeout_seconds")
    publish = "0" if os.environ.get("MODELS_CONFIG_PUBLISH") == "0" else "later"
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   env={**os.environ, "MODELS_CONFIG_PUBLISH": publish}, start_new_session=True)
    except OSError as error:
        return str(error)
    with process:
        try:
            out, err = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process_group.send_process_group(process.pid, signal.SIGKILL)
            _ = process.communicate()
            return f"{editor} took longer than {timeout} s and was stopped"
    if process.returncode == 0:
        return next((WorkerFamilyKept(line) for line in out.splitlines() if line.startswith("# kept [roles] worker on ")),
                    None)
    return " ".join((err.strip() or out.strip() or f"exit {process.returncode}").split())


@dataclass(frozen=True)
class WorkersRecoveryReady:
    readings: CodexAlertPassReadings


@dataclass(frozen=True)
class WorkersRecoveryPending:
    readings: CodexAlertPassReadings


def _same_family_workers_recovery(readings: CodexAlertPassReadings, now: datetime, entries: Sequence[moves.MoveEntry]) -> WorkersRecoveryReady | WorkersRecoveryPending:
    """Check the selected account and move workers to another Codex account if needed."""
    if isinstance(readings.workers, NoWorkersHome):
        return WorkersRecoveryPending(readings)
    selected = readings.selected_account
    selected_can_work = isinstance(codex_can_work(selected_codex_report(readings, now), now, agent_accounts.codex_credits_setting(readings.workers.label)), CodexWorkAvailable)
    if isinstance(selected, agent_accounts.KnownCodexAccount):
        selected_can_work = selected_can_work and not _refusal_blocks_return(readings, selected, now)
    if not selected_can_work:
        if workers_entry_pending():
            return WorkersRecoveryPending(readings)
        from scripts.accounts import accounts

        chosen = accounts.pick("codex", now, keep=accounts.KeepAccount(readings.workers.label))
        if isinstance(chosen, accounts.NoAccountWithRoom):
            return WorkersRecoveryPending(readings)
        if chosen.dir != readings.workers.home:
            move_id = uuid.uuid4().hex
            recovery_request: moves.RequestedMove = {"kind": "requested", "scope": "group", "at": now.isoformat(),
                "tool": "codex", "subject": "workers", "move_id": move_id, "from": readings.workers.label,
                "to": chosen.label, "why": "Codex has room again", "window": "unknown"}
            moves.append_move(recovery_request)
            try:
                _swap_quota_workers(chosen.label, why=recovery_request["why"], cause=recovery_request.get("cause", "refusal"),
                                    worker_move_journal=(*entries, recovery_request))
            except (accounts.AccountsError, OSError) as error:
                if not isinstance(error, accounts.WorkerMovesStartFailed):
                    moves.append_move(moves.FailedMove(kind="failed", at=now.isoformat(), tool="codex",
                        subject="workers", move_id=move_id, reason=str(error)))
                return WorkersRecoveryPending(readings)
            readings = CodexAlertPassReadings(accounts.CodexWorkersAccount(chosen.label, chosen.dir),
                agent_accounts.codex_account(chosen.dir), readings.checked_homes)
    selected = readings.selected_account
    if isinstance(selected, agent_accounts.KnownCodexAccount) and _refusal_blocks_return(readings, selected, now):
        return WorkersRecoveryPending(readings)
    if isinstance(readings.workers, NoWorkersHome):
        return WorkersRecoveryPending(readings)
    if not isinstance(
            codex_can_work(selected_codex_report(readings, now), now, agent_accounts.codex_credits_setting(readings.workers.label)), CodexWorkAvailable):
        return WorkersRecoveryPending(readings)
    return WorkersRecoveryReady(readings)


def _recover_workers(
    state: State, now: datetime, readings: CodexAlertPassReadings, *,
    journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL,
) -> CodexAlertPassReadings:
    """Return the observed Codex workers selection after same-family recovery."""
    if isinstance(readings.workers, NoWorkersHome) or not role_map.is_role_map_host():
        return readings
    entries = moves.read_moves() if isinstance(journal, moves.ReadCurrentMoveJournal) else journal
    _finish_workers_transitions(now, entries)
    _room_again(now, entries)
    if not state.get("no_worker_mode"):
        return readings
    recovery = _same_family_workers_recovery(readings, now, entries)
    if isinstance(recovery, WorkersRecoveryReady):
        _ = state.pop("no_worker_mode", None)
    return recovery.readings


_ROLE_GROUPS: dict[str, role_map.Role] = {
    "unit": "units", "unit directors": "units", "units": "units",
    "showrunner": "showrunners", "showrunners": "showrunners",
    "producer": "producers", "producers": "producers", "worker": "workers", "workers": "workers",
}


def _claude_move_groups(roles: tuple[str, ...]) -> tuple[role_map.ClaudeGroup, ...]:
    return tuple(group for group in role_map.CLAUDE_GROUPS if any(_ROLE_GROUPS.get(role) == group for role in roles))


def _claude_roles_on_account(label: str, roles: tuple[str, ...]) -> tuple[str, ...]:
    """Keep note roles with the same account selection or with no selection."""
    selections: Mapping[str, object] = role_map.read_authoritative_role_map().groups
    current: list[str] = []
    for role in roles:
        group = _ROLE_GROUPS.get(role)
        if group is not None and group != "workers":
            effective = role_map.effective_claude_group(selections, group)
            selected = cast(role_map.StoredGroupSelection | str | None, selections.get(effective))
            target = selected["label"] if isinstance(selected, dict) else selected
            if target is not None and note_file.canonical_label(target) != label:
                continue
        current.append(role)
    return tuple(current)


def push_roles(roles: tuple[str, ...]) -> str:
    """Name note roles as the Accounts page names them, in its order: units, producers."""
    from scripts.accounts import accounts

    order = accounts.ACCOUNT_ROLE_ORDER
    names = dict.fromkeys(_ROLE_GROUPS.get(role, role) for role in roles if role)
    return ", ".join(sorted(names, key=lambda name: order.index(name) if name in order else len(order)))


def _reminder_window_left(window: refusals.ReadingWindow | refusals.NoWindow,
                          now: datetime, stale_after: timedelta) -> float | None:
    if isinstance(window, refusals.NoWindow) or not 0 <= window.left <= 100 or window.at > now:
        return None
    if isinstance(window.reset, refusals.KnownReset) and window.reset.at <= now:
        return 100
    return window.left if now - window.at <= stale_after else None


def _claude_reminder_target_problem(
    label: str, head: next_moves.ClaudeGroupMove, families: frozenset[refusals.ModelFamily | refusals.UnknownFamily],
    now: datetime, stale_after: timedelta, saved: usage_store.UsageReadings,
    held: Mapping[str, refusals.AccountRefusal],
) -> str | None:
    """Check a reminder target with saved quota and login end time."""
    target_note = note_file.read_note(note_file.note_path(label))
    login = target_note.get("login") if isinstance(target_note, note_file.Note) else None
    if not login or not login.strip() or login in {"null", "~"}:
        return "the account note is missing or has no readable login"
    usage = saved.get(usage_store.key("Claude", login), {})
    login_end = agent_accounts.login_end_from_iso(usage.get("login_ends_at"))
    if isinstance(login_end, agent_accounts.LoginEndKnown) and login_end.at <= now:
        return "the login expired"
    outcome = usage_store.latest_read_outcome(usage)
    if outcome is agent_accounts.UsageReadOutcome.STALE_TOKEN:
        return "the last quota read found an expired login"
    if outcome is agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN:
        return "the last quota read found no login token"
    if isinstance(login_end, agent_accounts.LoginEndUnknown):
        return "the login end date is unknown"
    if not families or refusals.UNKNOWN_FAMILY in families:
        return "the role model is unknown"
    reading = refusals.usage_reading_with_age("claude", usage, now, stale_after)
    if isinstance(reading, refusals.NoReading):
        return "weekly quota is unavailable"
    weekly = _reminder_window_left(reading.weekly, now, stale_after)
    if weekly is None:
        return "weekly quota is unavailable"
    needs_fable = refusals.FABLE_FAMILY in families
    measures_fable = head.measure is next_moves.QuotaMeasure.FABLE
    fable = _reminder_window_left(reading.weekly_fable, now, stale_after)
    if (needs_fable or measures_fable) and fable is None:
        return "Fable weekly quota is unavailable"
    left = fable if measures_fable else weekly
    assert left is not None
    if left <= head.at_percent:
        return f"{left:g}% left, needs more than {head.at_percent:g}%"
    if weekly <= 0:
        return "no weekly quota left"
    if needs_fable and fable == 0:
        return "no Fable weekly quota left"
    family = next(iter(families)) if len(families) == 1 else refusals.UNKNOWN_FAMILY
    if refusals.blocking(held, "claude", login, family, reading, now) is not None:
        return "an unresolved quota refusal"
    five_hour = reading.five_hour
    if isinstance(five_hour, refusals.ReadingWindow):
        short_left = _reminder_window_left(five_hour, now, stale_after)
        if short_left is None:
            return "5-hour quota is unavailable"
        if short_left == 0 and (needs_fable or not isinstance(reading, refusals.FreshReading)
                                or isinstance(refusals.claude_move_usage_block(agent_accounts.claude_credits_setting(label),
                                                                              reading, now), refusals.ClaudeMoveUsageBlock)):
            return "no 5-hour quota left"
    return None


def _claude_reminder_history() -> role_map.RecordedAutoMoves | role_map.UnreadableAutoMoveHistory:
    """Read consumed moves when no role history recovery is pending."""
    path = role_map.groups_file().with_name("roles.jsonl")
    recovery = path.with_name(f".{path.name}.workers")
    try:
        _ = recovery.lstat()
    except FileNotFoundError:
        return role_map.read_auto_move_history(path)
    except OSError:
        pass
    return role_map.UnreadableAutoMoveHistory()


MOVE_HISTORY_UNAVAILABLE = "the move history is unavailable"
# This prefix and an account label name an unreadable move history in waiting_move_faults.
MOVE_HISTORY_FAULT = "move-history:"


def _end_history_faults(state: State) -> None:
    """Remove the saved history faults when the history can be read. With no such fault, read nothing."""
    faults = state.get("waiting_move_faults", {})
    ended = [fault_id for fault_id in faults if fault_id.startswith(MOVE_HISTORY_FAULT)]
    if ended and isinstance(_claude_reminder_history(), role_map.RecordedAutoMoves):
        for fault_id in ended:
            del faults[fault_id]


@dataclass(frozen=True)
class BlockedQueuedMove:
    """A queued move that cannot run now. The problem names the group and its targets."""

    entry: next_moves.ClaudeGroupMove
    problem: str


@dataclass(frozen=True)
class ReminderRoles:
    """What the queued moves cover for the roles of an account."""

    # The roles without a queued move, for the low quota push. It is empty when each group has one.
    without_move: str
    # The same roles for the weekly quota push. A move to only the account itself does not take a group off it.
    without_exit: str
    # Alert 82 reports these moves. Before a move is due, refusal_watch.send_waiting_move_faults sends it.
    blocked: tuple[BlockedQueuedMove, ...] = ()
    # The groups with a queue entry that can be a used one, because the move history cannot be read. Alert 82 reports them.
    unknown_groups: tuple[role_map.ClaudeGroup, ...] = ()


def _claude_reminder_roles(note: AgentNote, roles: tuple[str, ...], now: datetime) -> ReminderRoles:
    """Check the queued move of each group on the account."""
    from scripts.accounts import accounts

    groups = _claude_move_groups(roles)
    roles_text = push_roles(roles)
    if not groups:
        return ReminderRoles(roles_text, roles_text)
    entries = next_moves.read_next_moves()
    history = _claude_reminder_history()
    consumed = history.entry_ids if isinstance(history, role_map.RecordedAutoMoves) else frozenset[str]()
    heads: dict[role_map.ClaudeGroup, next_moves.ClaudeGroupMove] = {}
    for entry in entries:
        if isinstance(entry, next_moves.ClaudeGroupMove) and entry.group in groups and entry.id not in consumed:
            _ = heads.setdefault(entry.group, entry)
    if not heads:
        return ReminderRoles(roles_text, roles_text)

    def uncovered(covered: Collection[str]) -> str:
        return "" if len(covered) == len(groups) else ", ".join(role for role in roles_text.split(", ") if role not in covered)

    without_move = uncovered(heads)
    leaving = {group for group, head in heads.items() if head.to != note.label}
    if isinstance(history, role_map.UnreadableAutoMoveHistory):
        return ReminderRoles(without_move, without_move, unknown_groups=tuple(group for group in groups if group in heads))
    saved = usage_store.load()
    stale_after = timedelta(minutes=accounts.read_account_settings().whole("usage_stale_minutes"))
    try:
        held = refusals.load()
    except refusals.RefusalsError:
        return ReminderRoles(without_move, uncovered(leaving), tuple(
            BlockedQueuedMove(head, f"{group} → {head.to}: quota refusals are unavailable") for group, head in heads.items()))
    problems: dict[role_map.ClaudeGroup, str] = {}
    for group, head in heads.items():
        families = accounts.group_model_families(group)
        for label in (head.to, *head.fallback_targets):
            if label == note.label:
                own = f"{group} → {label}: already the current account"
                problems[group] = f"{problems[group]}; {own}" if group in problems else own
                break
            problem = _claude_reminder_target_problem(label, head, families, now, stale_after, saved, held)
            if problem is None:
                _ = problems.pop(group, None)
                break
            _ = problems.setdefault(group, f"{group} → {label}: {problem}")
    return ReminderRoles(without_move, uncovered(leaving),
                         tuple(BlockedQueuedMove(heads[group], problem) for group, problem in problems.items()))


def _claude_quota_sender() -> bool:
    return socket.gethostname().split(".", 1)[0] == role_map.ROLE_MAP_HOST


def claude_next_move_push(note: AgentNote, now: datetime) -> QuotaNotice:
    """A phone reminder only when an in-use account has an uncovered group."""
    from scripts.notify.push_texts import render

    if not _claude_quota_sender():
        return QuotaStatusNote(note.label, "only natedev sends Claude quota pushes")
    try:
        roles = _claude_roles_on_account(note.label, note.get_list("role"))
        if not {"units", "showrunners"}.intersection(_claude_move_groups(roles)):
            return QuotaStatusNote(note.label, "no units or showrunners use this account")
        reminder = _claude_reminder_roles(note, roles, now)
    except (role_map.RoleMapUnavailable, next_moves.NextMoveError, registry_rows.ObsoleteRoleSection, UnicodeError) as error:
        return QuotaStatusNote(note.label, str(error))
    if not reminder.without_move:
        if reminder.unknown_groups:
            return QuotaStatusNote(note.label, MOVE_HISTORY_UNAVAILABLE)
        return QuotaStatusNote(note.label, ", ".join(move.problem for move in reminder.blocked) or "what happens next is set up")
    return UserPush(note.label, render("quota.claude_next_move", account=note.label,
                                       roles=reminder.without_move, remaining=percent(note, whole=True)))


def queued_move_coverage(note: AgentNote, now: datetime) -> ReminderRoles:
    """What the queued moves cover for the groups that select this account now."""
    return _claude_reminder_roles(note, _claude_roles_on_account(note.label, note.get_list("role")), now)


def codex_next_move_push(note: AgentNote, now: datetime | None = None, *,
                         history: moves.RecordedAutoEntries | moves.UnreadableMoveJournal | moves.ReadCurrentMoveJournal
                         = moves.READ_CURRENT_MOVE_JOURNAL) -> QuotaNotice:
    from scripts.notify.push_texts import render
    from scripts.accounts import accounts

    left = note_file.remaining(note)
    if left is None or not 0 < left <= 2:
        return QuotaStatusNote(note.label, "no Codex account-move reminder outside 0–2% weekly usage left")
    at = now or datetime.now(timezone.utc)
    if isinstance(history, moves.ReadCurrentMoveJournal):
        evidence = moves.read_replay_evidence()
        if isinstance(evidence, moves.MoveReplayEvidence):
            history, _ = _workers_request_replay(evidence.history, evidence.entries)
        else:
            history = evidence
    try:
        queued = [entry for entry in _queued_workers_entries(next_moves.read_next_moves())
                  if not isinstance(history, moves.RecordedAutoEntries) or entry.id not in history.entry_ids]
    except next_moves.NextMoveError as error:
        return QuotaStatusNote(note.label, str(error))
    if queued:
        if next_moves.target_label(queued[0]) == note.label:
            return QuotaStatusNote(note.label, "the queued next entry targets the current account")
        return QuotaStatusNote(note.label, "what happens next is set up")
    credits_allowed = isinstance(agent_accounts.codex_credits_setting(note.label), agent_accounts.CreditsOn)
    chosen = _zero_destination(note.label, at, prefer_weekly_room=True, included_only=credits_allowed)
    if isinstance(chosen, accounts.PickedAccount):
        outcome_title = f"{chosen.label} next"
    elif credits_allowed:
        outcome_title = "paid credits next"
    else:
        outcome_title = "units work alone next"
    return UserPush(note.label, render("quota.codex_next_move", account=note.label,
                                      remaining=percent(note, whole=True), outcome_title=outcome_title))


@dataclass(frozen=True)
class WorkersNextMovePass:
    readings: CodexAlertPassReadings
    history: moves.RecordedAutoEntries | moves.UnreadableMoveJournal
    journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL


def run_workers_next_moves(readings: CodexAlertPassReadings, now: datetime) -> CodexAlertPassReadings:
    return _workers_next_move_pass(readings, now).readings


def _retry_pending_move_journal(state: State) -> bool:
    """Keep durable retries until the journal can prove the routing or refusal."""
    try:
        failures = state.get("pending_move_failures", [])
        while failures:
            moves.append_move(failures[0])
            del failures[0]
    except OSError as error:
        print(f"account moves: cannot record pending workers move: {error}")
        return False
    return True


@dataclass(frozen=True)
class NoTargetReading:
    """The target has no stored weekly reading."""


@dataclass(frozen=True)
class TargetReadingUnavailable:
    last_read: datetime | NoTargetReading


@dataclass(frozen=True)
class TargetHeldByShutdown:
    reason: str


@dataclass(frozen=True)
class TargetLoginRenewalFailed:
    detail: str


@dataclass(frozen=True)
class TargetLoginExpired:
    """The available evidence confirms that the login ended."""


@dataclass(frozen=True)
class TargetAccountUnavailable:
    reason: str


@dataclass(frozen=True)
class TargetAtOrBelowThreshold:
    left: float
    threshold: float


@dataclass(frozen=True)
class TargetUnresolvedRefusal:
    """The destination still holds a provider refusal."""


@dataclass(frozen=True)
class TargetPreparationRefused:
    reason: str
    # The quota that is missing, without its reset time. Alert 82 uses it as the cause.
    quota_summary: str = field(default="", compare=False, repr=False)


@dataclass(frozen=True)
class ClaudePaneMoveFailed:
    workers: tuple[str, ...]


@dataclass(frozen=True)
class TargetIsCurrentAccount:
    """The head targets the account already selected for this group."""


BlockedHeadReason = (TargetReadingUnavailable | TargetAccountUnavailable | TargetAtOrBelowThreshold
                     | TargetUnresolvedRefusal | TargetPreparationRefused | TargetIsCurrentAccount
                     | TargetLoginRenewalFailed | TargetLoginExpired | TargetHeldByShutdown | ClaudePaneMoveFailed)


@dataclass(frozen=True)
class RefreshedTargetReading:
    reading: refusals.FreshReading
    checked_at: datetime


def _usage_matches_claim(usage: usage_store.StoredUsage, claimed_at: datetime) -> bool:
    return (usage.get("attempt_outcome") == agent_accounts.UsageReadOutcome.OK
            and usage.get("attempted_at") == claimed_at.isoformat()
            and "weekly" in usage and usage["weekly"]["at"] == claimed_at.isoformat(timespec="seconds"))


def _target_read_completed_in_pass(usage: usage_store.StoredUsage, pass_started_at: datetime, checked_at: datetime) -> bool:
    try:
        claimed_at = datetime.fromisoformat(usage.get("attempted_at", ""))
    except ValueError:
        return False
    return (claimed_at.tzinfo is not None and pass_started_at <= claimed_at <= checked_at
            and _usage_matches_claim(usage, claimed_at))


def _refresh_target_reading(destination: agent_accounts.NumberedAccount, earliest: datetime,
                            now: datetime, stale_after: timedelta,
                            clock: Callable[[], datetime]) -> RefreshedTargetReading | refusals.NoReading:
    try:
        report = agent_accounts.claude_live(destination)
    except (OSError, ValueError, RuntimeError):
        return refusals.NoReading()
    claim = report.usage_read_claim
    if (report.usage_read_outcome != agent_accounts.UsageReadOutcome.OK
            or not isinstance(claim, agent_accounts.UsageReadClaim) or claim.at < earliest):
        return refusals.NoReading()
    usage = usage_store.load().get(usage_store.key("Claude", destination.login), {})
    if not _usage_matches_claim(usage, claim.at):
        return refusals.NoReading()
    checked_at = max(now, clock())
    if claim.at > checked_at:
        return refusals.NoReading()
    reading = refusals.usage_reading_with_age("claude", usage, checked_at, stale_after)
    if not isinstance(reading, refusals.FreshReading):
        return refusals.NoReading()
    next_reset = reading.weekly.reset
    if isinstance(next_reset, refusals.KnownReset) and next_reset.at <= checked_at:
        return refusals.NoReading()
    return RefreshedTargetReading(reading, checked_at)


def check_claude_move_target(
    label: str, families: frozenset[refusals.ModelFamily | refusals.UnknownFamily],
    percent: float, measure: next_moves.QuotaMeasure, now: datetime, stale_after: timedelta,
    held_refusals: Mapping[str, refusals.AccountRefusal], *, clock: Callable[[], datetime],
    dry_run: bool = False, weekly_limit: bool = False,
) -> accounts.TargetCanWork | BlockedHeadReason:
    from scripts.accounts import accounts

    family = next(iter(families)) if len(families) == 1 else refusals.UNKNOWN_FAMILY
    needs_fable = refusals.FABLE_FAMILY in families
    measures_fable = measure is next_moves.QuotaMeasure.FABLE
    try:
        destination = accounts.NamedAccount(label, accounts.claude_account_dir(label))
    except accounts.AccountsError as error:
        return TargetAccountUnavailable(str(error).splitlines()[0])
    checked_at = max(now, clock())
    sign_in = accounts.move_target_sign_in(destination, checked_at)
    if isinstance(sign_in, accounts.MoveRefused):
        return TargetPreparationRefused(sign_in.reason)
    login = sign_in.identity.login
    target_usage = usage_store.load().get(usage_store.key("Claude", login), {})
    checked_at = max(checked_at, clock())
    outcome = usage_store.latest_read_outcome(target_usage)
    target = refusals.usage_reading_with_age("claude", target_usage, checked_at, stale_after)
    weekly = target.weekly if not isinstance(target, refusals.NoReading) else refusals.NoWindow()
    last_read = weekly.at if isinstance(weekly, refusals.ReadingWindow) else NoTargetReading()
    fable = (target.weekly_fable if (needs_fable or measures_fable) and not isinstance(target, refusals.NoReading)
             else refusals.NoWindow())
    passed_resets = [window.reset.at for window in (weekly, fable)
                     if isinstance(window, refusals.ReadingWindow)
                     and isinstance(window.reset, refusals.KnownReset) and window.reset.at <= checked_at]
    if passed_resets or weekly_limit and not isinstance(target, refusals.FreshReading):
        if dry_run or _target_read_completed_in_pass(target_usage, now, checked_at):
            return TargetReadingUnavailable(last_read)
        earliest = max(passed_resets) if passed_resets else now
        refreshed = _refresh_target_reading(sign_in.identity, earliest, checked_at, stale_after, clock)
        if isinstance(refreshed, RefreshedTargetReading):
            target, checked_at = refreshed.reading, refreshed.checked_at
            outcome = agent_accounts.UsageReadOutcome.OK
        elif passed_resets:
            return TargetReadingUnavailable(last_read)
    reason: BlockedHeadReason
    if outcome in accounts.CLAUDE_LOGIN_TOKEN_UNAVAILABLE:
        attempt = accounts.login_renewal_attempts().get(label)
        stored_end = agent_accounts.login_end_from_iso(target_usage.get("login_ends_at"))
        login_end = (stored_end if isinstance(stored_end, agent_accounts.LoginEndKnown)
                     and stored_end.at > sign_in.login_end.at else sign_in.login_end)
        expiry = accounts.claude_login_expiry(label, login, login_end, outcome, attempt, checked_at)
        if expiry is not accounts.ClaudeLoginExpiry.UNPROVEN:
            reason = TargetLoginExpired()
        elif (attempt is not None and isinstance(attempt.result, accounts.LoginRenewalFailed)
              and not isinstance(attempt.result, accounts.LoginProbeExpired)):
            reason = TargetLoginRenewalFailed(attempt.result.detail)
        else:
            reason = TargetReadingUnavailable(last_read)
    elif not isinstance(target, refusals.FreshReading):
        reason = TargetReadingUnavailable(last_read)
    else:
        if measures_fable or needs_fable:
            fable = accounts.fable_weekly_reading(target, checked_at, stale_after)
        window = fable if measures_fable else target.weekly
        if isinstance(window, refusals.NoWindow):
            reason = TargetAccountUnavailable("no readable Fable weekly window")
        elif window.left <= percent:
            reason = TargetAtOrBelowThreshold(window.left, percent)
        elif target.weekly.left <= 0:
            reason = TargetAtOrBelowThreshold(0, 0)
        elif refusals.blocking(held_refusals, "claude", login, family, target, checked_at) is not None:
            reason = TargetUnresolvedRefusal()
        elif isinstance(usage := accounts.claude_move_usage_refusal(label, target, checked_at), accounts.MoveRefused):
            reason = TargetPreparationRefused(usage.reason, usage.quota_summary)
        elif needs_fable:
            if isinstance(fable, refusals.NoWindow):
                reason = TargetAccountUnavailable("no readable Fable weekly window")
            elif fable.left <= 0 or isinstance(target.five_hour, refusals.ReadingWindow) and target.five_hour.left <= 0:
                reason = TargetAtOrBelowThreshold(0, 0)
            else:
                return accounts.TargetCanWork()
        else:
            return accounts.TargetCanWork()
    return reason


def blocked_next_move_reason_key(reason: BlockedHeadReason) -> str:
    """Changing low percentages describe the same blocker until its threshold changes."""
    stable = ((type(reason).__name__, reason.threshold) if isinstance(reason, TargetAtOrBelowThreshold)
              else reason)
    return hashlib.sha256(repr(stable).encode()).hexdigest()


def blocked_next_move_line(group: str, target: str, _entry_id: str, reason: BlockedHeadReason) -> str:
    if isinstance(reason, TargetHeldByShutdown):
        return f"{group} 1 → {target} due, {reason.reason}"
    if isinstance(reason, TargetLoginExpired):
        return f"{group} 1 → {target} due, {target}'s login expired. {claude_login.step(target)}"
    if isinstance(reason, TargetLoginRenewalFailed):
        return f"{group} 1 → {target} due, {target}'s login state is unknown. A probe session failed ({reason.detail})."
    if isinstance(reason, TargetIsCurrentAccount):
        return f"{group} 1 → {target} due, {target} is already the current account"
    if isinstance(reason, ClaudePaneMoveFailed):
        changed = f"The worker family changed to Claude on {target}."
        if reason.workers:
            return f"{changed} These workers did not move: {', '.join(reason.workers)}."
        return f"{changed} The pane move failed. Worker status is unknown."
    if isinstance(reason, TargetReadingUnavailable):
        detail = ("no reading" if isinstance(reason.last_read, NoTargetReading)
                  else f"no fresh reading since {reason.last_read.astimezone(user_zone()):%H:%M}")
    elif isinstance(reason, TargetAccountUnavailable):
        detail = reason.reason
    elif isinstance(reason, TargetAtOrBelowThreshold):
        detail = f"{reason.left:g}% left, at or below {reason.threshold:g}%"
    elif isinstance(reason, TargetUnresolvedRefusal):
        detail = "an unresolved refusal"
    else:
        detail = f"preparation refused: {reason.reason}"
    return f"{group} 1 → {target} due, {target} has {detail}"


def notify_blocked_next_move(group: str, target: str, entry_id: str, reason: BlockedHeadReason,
                             now: datetime, *, left_out: str = "") -> bool:
    """Tell each recipient. The left-out address gets alert 82 for the same event."""
    text = blocked_next_move_line(group, target, entry_id, reason)
    jobs = [Job("", recipient.address, recipient.message(text), "account move blocked")
            for recipient in recipients(load_config(), left_out or None)]
    return bool(left_out and not jobs) or deliver_notice(jobs, now.isoformat())


def workers_entry_pending() -> bool:
    """Read the queued workers entries for this pass."""
    try:
        return bool(_queued_workers_entries(next_moves.read_next_moves()))
    except (OSError, next_moves.NextMoveError) as error:
        print(f"account moves: anomaly: cannot read workers entries: {error}")
        return False


def _queued_workers_entries(entries: tuple[next_moves.NextMove, ...]) -> list[next_moves.WorkersMove]:
    allow_claude = True
    if quota_test_role():
        home = Path.home().resolve()
        allow_claude = (role_map.is_role_map_host() and next_moves.next_moves_file().resolve().is_relative_to(home)
                        and models_registry.registry_path().resolve().is_relative_to(home))
    return [entry for entry in entries if isinstance(entry, next_moves.WorkersMove)
            and (allow_claude or not isinstance(entry.to, next_moves.WorkersToClaude))]


def _workers_head_blocked(entry: next_moves.WorkersMove, reason: BlockedHeadReason,
                          now: datetime, source: str = "") -> None:
    _workers_move_blocked(next_moves.target_label(entry), entry.id, reason, now, source)


def _workers_move_blocked(target: str, entry_id: str, reason: BlockedHeadReason, now: datetime,
                          source: str = "", happened: str = "the queued move did not start.") -> None:
    left_out = ""
    label = note_file.parse_account_label(source)
    if isinstance(label, note_file.NumberedAccountLabel) and label.tool == "claude":
        # basedpyright reports an import cycle with a plain import of refusal_watch.
        send_fault = cast(Callable[[str, str, str, BlockedHeadReason, str], str],
                          import_module("scripts.accounts.refusal_watch").workers_move_fault)
        left_out = send_fault(source, target, entry_id, reason, happened)
    fingerprint = blocked_next_move_reason_key(reason)
    with state_file() as state:
        notices = state.setdefault("workers_move_notices", {})
        if notices.get(entry_id) == fingerprint:
            return
        _ = notices.pop(entry_id, None)
    print(blocked_next_move_line("workers", target, entry_id, reason))
    if notify_blocked_next_move("workers", target, entry_id, reason, now, left_out=left_out):
        with state_file() as state:
            state.setdefault("workers_move_notices", {})[entry_id] = fingerprint


def _workers_request_replay(history: moves.RecordedAutoEntries, rows: Sequence[moves.MoveEntry]
                            ) -> tuple[moves.RecordedAutoEntries, dict[str, moves.RecordedMoveRequest]]:
    """Use queue IDs for operator moves and retain replay for earlier requests."""
    pending: dict[str, moves.RecordedMoveRequest] = {}
    completed: set[str] = set()
    outcomes: dict[str, moves.ConfirmedMove | moves.FailedMove] = {}
    for row in rows:
        if (row["kind"] == "confirmed" or row["kind"] == "failed") and row["subject"] == "workers":
            outcomes[row["move_id"]] = row
    for row in rows:
        if row["kind"] != "requested" or row["subject"] != "workers":
            continue
        if row.get("request_id") and (row.get("cause") == "by hand"
                                     or row["tool"] == "codex" and row.get("cause") == "auto"):
            entry_id = row.get("request_id", "")
        elif row["tool"] == "codex" and row.get("cause") == "auto" and row["why"].startswith("auto: "):
            entry_id = row["why"].removeprefix("auto: ")
        else:
            continue
        outcome = outcomes.get(row["move_id"])
        if outcome is None:
            pending[entry_id] = row
        elif (outcome["kind"] == "confirmed" or outcome["reason"].startswith("superseded by ")
              or row["tool"] == "claude" and outcome.get("request_id") == entry_id):
            completed.add(entry_id)
    return (moves.RecordedAutoEntries((history.entry_ids | completed) - (pending.keys() - completed)),
            {key: request for key, request in pending.items() if key not in completed})


class WorkerSwapOptions(TypedDict, total=False):
    included_only: bool
    worker_move_journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal


def _launch_quota_worker_move(label: str, why: str, cause: moves.MoveCause) -> None:
    from scripts.accounts import accounts

    if "SHUTDOWN_SYSTEMD_RUN" not in os.environ and shutil.which("systemd-run") is None:
        # The detached child inherits the private environment.
        accounts._launch_worker_moves(label, why, cause=cause, user_command=False)  # pyright: ignore[reportPrivateUsage]
        return
    if not _start_detached("Codex worker move", "accounts/accounts.py",
                           lambda: ["move", "workers", label, "--follow-role", "--why", why, "--cause", cause],
                           unit_options=(f"--unit={_quota_unit('accounts-workers-move')}",)):
        raise accounts.WorkerMovesStartFailed("accounts: could not start the workers move")


def _swap_quota_workers(label: str, *, why: str, cause: moves.MoveCause, **options: Unpack[WorkerSwapOptions]) -> None:
    from scripts.accounts import accounts

    if not quota_test_role():
        _ = accounts.swap("workers", label, why=why, cause=cause, worker_moves="detach", **options)
        return

    target = accounts.check_codex_target(label, Path.home() / ".codex")
    included_only = options.get("included_only", False)
    credits = agent_accounts.CreditsOff() if included_only else agent_accounts.codex_credits_setting(target.label)
    # Use the same live check as Accounts before writing the role.
    report = accounts._codex_live(target.home)  # pyright: ignore[reportPrivateUsage]
    now = datetime.now(timezone.utc)
    readiness = codex_can_work(report, now, credits)
    if isinstance(readiness, agent_accounts.CodexWorkExhausted):
        raise accounts.AccountsError(f"{target.label} has no Codex capacity")
    journal = options.get("worker_move_journal", moves.READ_CURRENT_MOVE_JOURNAL)
    with accounts._workers_move_lock("schedule"):  # pyright: ignore[reportPrivateUsage]
        accounts.write_role_map(role_map.RoleMapChange("workers", target.label, why, now.isoformat(), cause))
        accounts._queue_worker_moves(target.label, journal)  # pyright: ignore[reportPrivateUsage]
        _launch_quota_worker_move(target.label, why, cause)


def _resume_quota_worker_moves(journal: Sequence[moves.MoveEntry]) -> None:
    from scripts.accounts import accounts

    if not quota_test_role():
        accounts.resume_worker_moves(journal)
        return
    with accounts._workers_move_lock("schedule"):  # pyright: ignore[reportPrivateUsage]
        pending = accounts._read_pending_worker_moves()  # pyright: ignore[reportPrivateUsage]
        requests = accounts._pending_workers_requests(journal)  # pyright: ignore[reportPrivateUsage]
        if isinstance(pending, accounts.NoPendingWorkerMoves) and not requests:
            return
        target = accounts._current_workers_target()  # pyright: ignore[reportPrivateUsage]
        request = next((entry for entry in reversed(tuple(requests.values())) if entry["to"] == target), None)
        if isinstance(pending, accounts.NoPendingWorkerMoves):
            if request is None:
                return
            accounts._queue_worker_moves(target, journal)  # pyright: ignore[reportPrivateUsage]
        why = request["why"] if request else "retry workers move"
        _launch_quota_worker_move(target, why, "auto")


@dataclass(frozen=True)
class ScheduledWorkersMove:
    entry_id: str
    now: datetime
    source: str
    journal: list[moves.MoveEntry]
    pending_requests: Mapping[str, moves.RecordedMoveRequest]


type WorkersMoveTarget = next_moves.CodexWorkersTarget | next_moves.ClaudeWorkersTarget | next_moves.WorkersToClaude


def _worker_default_profiles() -> tuple[models_registry.RoleProfile, ...]:
    text = models_registry.registry_text()
    profiles = registry_rows.role_values(text).get(("roles", "worker.model"))
    return models_registry.parse_role_profiles(profiles) if profiles is not None else ()


def _worker_family() -> str:
    profiles = _worker_default_profiles()
    return profiles[0].family if profiles else ""


@dataclass(frozen=True)
class CodexWorkersTrigger:
    codex_default: bool


def workers_move_trigger(now: datetime) -> role_map.NamedWorkersClaudeAccount | CodexWorkersTrigger:
    """Use the current named Claude account only for a Claude default."""
    try:
        family = _worker_family()
    except ValueError:
        return CodexWorkersTrigger(False)
    if family == "claude":
        route = role_map.read_role_map().workers_claude
        if isinstance(route, role_map.NamedWorkersClaudeAccount) and route.until > now:
            return route
    return CodexWorkersTrigger(family == "codex")


def _set_worker_family(family: Literal["codex", "claude"]) -> WorkerFamilyKept | None:
    if _worker_family() == family:
        return None
    from scripts.accounts import accounts

    result = edit_registry("agents_set_assignment", "direct", family, "--include-roles", "--worker-default")
    if isinstance(result, str):
        raise accounts.AccountsError(result)
    return result


def _worker_default_kept(family: Literal["codex", "claude"]) -> WorkerFamilyKept | None:
    profiles = _worker_default_profiles()
    if profiles and all(profile.family != family for profile in profiles):
        return WorkerFamilyKept(f"# kept [roles] worker on {profiles[0].family}: no {family} pair for worker.implement")
    return None


def _prepare_claude_workers_move(pending: PendingClaudeWorkersMove) -> WorkerFamilyKept | None:
    from scripts.accounts import accounts

    if (kept := _worker_default_kept("claude")) is not None:
        return kept
    request = pending["request"]
    route = role_map.claude_workers_route(str(request["to"]))
    previous: role_map.WorkersClaudeAccount = role_map.DEFAULT_WORKERS_CLAUDE_ACCOUNT
    if "previous_route" in pending:
        saved = pending["previous_route"]
        previous = role_map.NamedWorkersClaudeAccount(saved["label"], datetime.fromisoformat(saved["until"]))
    restore = role_map.WorkersClaudeRouteChange(previous, request["why"], request["at"])
    role_map.write_role_map(role_map.WorkersClaudeRouteChange(route, request["why"], request["at"]))
    try:
        kept = _set_worker_family("claude")
    except (OSError, ValueError) as error:
        try:
            role_map.write_role_map(restore)
        except (OSError, ValueError) as rollback:
            raise accounts.AccountsError(f"{error}. Route rollback failed: {rollback}") from error
        raise
    if kept is not None:
        role_map.write_role_map(restore)
    return kept


def _claude_workers_failure(request: moves.RequestedMove, reason: str, *, retire_entry: bool) -> moves.FailedMove:
    failure = moves.FailedMove(kind="failed", at=request["at"], tool="claude", subject="workers",
                               move_id=request["move_id"], reason=reason)
    if retire_entry and "request_id" in request:
        failure["request_id"] = request["request_id"]
    return failure


class QueuedClaudeWorkersMoveFailed(ValueError):
    """The move recorded its failure and attempted the blocked notice."""


def request_refused_workers_move(source: str, target: str, why: str, window: refusals.RefusalWindowName,
                                 now: datetime) -> bool:
    """Save one refusal request while the watch holds the queue lock."""
    with state_file() as state:
        if "pending_claude_workers_move" in state:
            return False
        request = moves.RequestedMove(kind="requested", scope="group", at=now.isoformat(), tool="claude",
                                      subject="workers", move_id=uuid.uuid4().hex, cause="refusal", why=why,
                                      window=window, **{"from": source, "to": target})
        state["pending_claude_workers_move"] = PendingClaudeWorkersMove(request=request, phase="preparing")
    return True


@dataclass(frozen=True)
class WorkerRefusalHandled:
    """The quota pass must leave the workers queue for the next pass."""


def _complete_claude_workers_move(*, superseded_by: str = "",
                                 notice_at: datetime | None = None) -> moves.FailedMove | WorkerFamilyKept | WorkerRefusalHandled | None:
    from scripts.accounts import accounts

    with state_file() as state:
        pending = state.get("pending_claude_workers_move")
        if pending is None:
            return None
        request = pending["request"]
        label = str(request["to"])
        cause = request.get("cause", "by hand")
        if cause == "refusal" and pending["phase"] != "recording":
            route = role_map.read_role_map(fresh=True).workers_claude
            # An interrupted move can have the new route while workers still run on the old account.
            expected = (request["from"], request["to"]) if pending["phase"] == "routing" else (request["from"],)
            if (not isinstance(route, role_map.NamedWorkersClaudeAccount) or route.label not in expected
                    or route.until <= (notice_at or datetime.now(timezone.utc))):
                del state["pending_claude_workers_move"]
                return WorkerRefusalHandled()
            # The worker mover saves the route. Keep the default profiles.
            pending["phase"] = "routing"
        if superseded_by and pending["phase"] != "recording":
            pending["failure"] = _claude_workers_failure(request, f"superseded by {superseded_by}", retire_entry=True)
            pending["phase"] = "recording"
        if pending["phase"] == "preparing":
            try:
                if (kept := _prepare_claude_workers_move(pending)) is not None:
                    del state["pending_claude_workers_move"]
                    print(kept.notice)
                    return kept
            except (accounts.AccountsError, OSError, ValueError) as error:
                pending["failure"] = _claude_workers_failure(request, str(error), retire_entry=False)
                pending["phase"] = "recording"
            else:
                pending["phase"] = "routing"

    # The pane mover takes the workers run lock. Release quota state first.
    if pending["phase"] == "routing" and label != "claude":
        try:
            result = accounts.move_workers(label, why=request["why"], follow_role=cause != "refusal",
                                           cause=cause, user_command=cause == "by hand")
            if isinstance(result, accounts.MoveRefused):
                raise accounts.AccountsError(result.reason)
            if isinstance(result, (accounts.GroupMoveStarted, accounts.GroupMoveStartFailed)):
                unmoved = list(accounts.unmoved_members(result.outcomes))
                if isinstance(result, accounts.GroupMoveStartFailed) or cause == "refusal" and unmoved:
                    pending["unmoved_workers"] = unmoved
                    raise accounts.AccountsError(result.stderr or "Claude workers could not move")
        except Exception as error:
            _ = pending.setdefault("unmoved_workers", [])
            pending["failure"] = _claude_workers_failure(request, str(error) or type(error).__name__, retire_entry=True)

    with state_file() as state:
        state["pending_claude_workers_move"] = pending
        pending["phase"] = "recording"
        _write_state(state)
        # The move ID lets append_move skip a request saved before an interruption.
        moves.append_move(request)
        failure = pending.get("failure")
        moves.append_move(failure if failure is not None else moves.ConfirmedMove(
            kind="confirmed", at=request["at"], tool="claude", subject="workers", move_id=request["move_id"]))
    if failure is not None and notice_at is not None and not failure["reason"].startswith("superseded by "):
        if cause == "refusal":
            names = ", ".join(pending.get("unmoved_workers", []))
            reason = TargetPreparationRefused(failure["reason"] + (f" ({names})" if names else ""))
        elif "unmoved_workers" in pending or "request_id" in failure:
            reason = ClaudePaneMoveFailed(tuple(pending.get("unmoved_workers", [])))
        else:
            reason = TargetPreparationRefused(failure["reason"])
        _workers_move_blocked(label, request.get("request_id", request["move_id"]), reason, notice_at, str(request["from"]),
                              "the Claude workers did not all move after a refusal." if cause == "refusal"
                              else "the queued move did not start.")
    with state_file() as state:
        del state["pending_claude_workers_move"]
    if cause == "refusal":
        return WorkerRefusalHandled()
    return failure


def _move_workers_now(target: WorkersMoveTarget, initiator: str | ScheduledWorkersMove) -> bool:
    from scripts.accounts import accounts

    queue = initiator if isinstance(initiator, ScheduledWorkersMove) else None
    now = queue.now if queue is not None else datetime.now(timezone.utc)
    why = f"{moves.WORKERS_MOVE_BY_QUEUE} {queue.entry_id}" if queue is not None else initiator
    if not isinstance(why, str) or not why.strip():
        raise ValueError("name the worker move initiator")
    label = (target.label if not isinstance(target, next_moves.WorkersToClaude) else
             target.account.label if isinstance(target.account, next_moves.ClaudeWorkersTarget) else "claude")
    family = "codex" if isinstance(target, next_moves.CodexWorkersTarget) else "claude"
    if family == "claude" and label != "claude":
        _ = accounts.claude_workers_account(label)
    routes = role_map.read_role_map()
    source = (queue.source if queue is not None else routes.workers) or "workers"
    previous_family = _worker_family()
    if queue is None and previous_family == "claude" and isinstance(routes.workers_claude, role_map.NamedWorkersClaudeAccount):
        source = routes.workers_claude.label
    cause = "auto" if queue is not None and family == "codex" else "by hand"
    request = moves.RequestedMove(kind="requested", scope="group", at=now.isoformat(), tool=family, subject="workers",
        move_id=uuid.uuid4().hex, cause=cause, why=why, window="weekly" if queue is not None else "unknown",
        **{"from": source, "to": label})
    if queue is not None:
        request["request_id"] = queue.entry_id
    if family == "claude":
        with state_file() as state:
            pending = PendingClaudeWorkersMove(request=request, phase="preparing")
            if isinstance(routes.workers_claude, role_map.NamedWorkersClaudeAccount):
                route = routes.workers_claude
                pending["previous_route"] = role_map.WorkersClaudeRouteDocument(label=route.label, until=route.until.isoformat())
            state["pending_claude_workers_move"] = pending
        result = _complete_claude_workers_move(notice_at=queue.now if queue is not None else None)
        if isinstance(result, (WorkerFamilyKept, WorkerRefusalHandled)):
            return False
        if result is not None:
            if queue is not None:
                raise QueuedClaudeWorkersMoveFailed(result["reason"])
            raise accounts.AccountsError(result["reason"])
        return True

    kept = _worker_default_kept("codex")
    if kept is not None:
        print(kept.notice)
        return False
    pending_request = queue.pending_requests.get(queue.entry_id) if queue is not None else None
    if pending_request is None:
        moves.append_move(request)
        if queue is not None:
            queue.journal.append(request)
    else:
        request_id = pending_request["move_id"]
        request["move_id"] = request_id
        why = pending_request["why"]
        cause = "by hand" if pending_request.get("cause") == "by hand" else "auto"
    journal = queue.journal if queue is not None else moves.READ_CURRENT_MOVE_JOURNAL
    try:
        if (kept := _set_worker_family("codex")) is not None:
            raise accounts.AccountsError(kept.notice)
        _swap_quota_workers(label, why=why, cause=cause, worker_move_journal=journal)
    except accounts.WorkerMovesStartFailed:
        # The role and pending pane moves are saved before the start.
        role_map.write_role_map(role_map.WorkersClaudeRouteChange(
            role_map.DEFAULT_WORKERS_CLAUDE_ACCOUNT, why, now.isoformat()))
        raise
    except (accounts.AccountsError, OSError) as error:
        with state_file() as state:
            state.setdefault("pending_move_failures", []).append(moves.FailedMove(
                kind="failed", at=now.isoformat(), tool="codex", subject="workers",
                move_id=request["move_id"], reason=str(error)))
        if previous_family == "claude" and kept is None:
            _ = _set_worker_family("claude")
        with state_file() as state:
            if not _retry_pending_move_journal(state):
                raise OSError("cannot record the refused workers move") from error
        if kept is not None:
            print(kept.notice)
            return False
        raise
    role_map.write_role_map(role_map.WorkersClaudeRouteChange(
        role_map.DEFAULT_WORKERS_CLAUDE_ACCOUNT, why, now.isoformat()))
    return True


def move_workers_now(target: WorkersMoveTarget | str, initiator: str | ScheduledWorkersMove) -> None:
    """Apply an operator workers move and record its source."""
    if isinstance(target, str):
        label = note_file.canonical_label(target)
        target = (next_moves.CodexWorkersTarget(label) if label.startswith("codex") else
                  next_moves.WorkersToClaude() if label == "claude" else next_moves.ClaudeWorkersTarget(label))
    if isinstance(initiator, ScheduledWorkersMove):
        # The queue pass already holds this lock.
        _ = _move_workers_now(target, initiator)
    else:
        with next_moves.next_moves_lock():
            if not initiator.strip():
                raise ValueError("name the worker move initiator")
            _ = _complete_claude_workers_move(superseded_by=initiator)
            with state_file() as state:
                if not _retry_pending_move_journal(state):
                    raise OSError("cannot record the previous workers move")
            _ = _move_workers_now(target, initiator)


def _finish_workers_entry(kept: tuple[next_moves.NextMove, ...], entry_id: str) -> None:
    next_moves.write_next_moves(tuple(saved for saved in kept if saved.id != entry_id))
    with state_file() as state:
        _ = state.get("workers_move_notices", {}).pop(entry_id, None)
        _ = state.get("waiting_move_faults", {}).pop(entry_id, None)


def _workers_next_move_pass(readings: CodexAlertPassReadings, now: datetime) -> WorkersNextMovePass:
    """Run at most one workers entry, locking the queue before quota state."""
    from scripts.accounts import accounts

    history: moves.RecordedAutoEntries | moves.UnreadableMoveJournal = moves.RecordedAutoEntries(frozenset())
    journal: list[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL
    if not role_map.is_role_map_host():
        evidence = moves.read_replay_evidence()
        if isinstance(evidence, moves.UnreadableMoveJournal):
            return WorkersNextMovePass(readings, evidence)
        history, _ = _workers_request_replay(evidence.history, evidence.entries)
        return WorkersNextMovePass(readings, history, evidence.entries)
    try:
        with next_moves.next_moves_lock():
            failure = _complete_claude_workers_move(notice_at=now)
            if failure is not None and not isinstance(failure, (WorkerFamilyKept, WorkerRefusalHandled)):
                print(f"account moves: workers move failed: {failure['reason']}")
            with state_file() as state:
                journal_ready = _retry_pending_move_journal(state)
            if not journal_ready:
                return WorkersNextMovePass(readings, moves.UnreadableMoveJournal())
            evidence = moves.read_replay_evidence()
            if isinstance(evidence, moves.UnreadableMoveJournal):
                return WorkersNextMovePass(readings, evidence)
            history = evidence.history
            journal = list(evidence.entries)
            history, pending_requests = _workers_request_replay(history, journal)
            if isinstance(failure, WorkerRefusalHandled):
                return WorkersNextMovePass(readings, history, journal)
            entries = next_moves.read_next_moves()
            workers = _queued_workers_entries(entries)
            cut = pending_requests.get(workers[0].id) if workers else None
            trigger = workers_move_trigger(now) if workers else CodexWorkersTrigger(False)
            # A matching role can predate the request. Finish the program change before starting panes.
            resume = cut is None or isinstance(trigger, CodexWorkersTrigger) and trigger.codex_default
            if resume and cut is not None and role_map.read_role_map().workers == cut["to"]:
                # An interruption can leave the Claude route after the program change.
                role_map.write_role_map(role_map.WorkersClaudeRouteChange(
                    role_map.DEFAULT_WORKERS_CLAUDE_ACCOUNT, cut["why"], now.isoformat()))
            try:
                if resume:
                    _resume_quota_worker_moves(journal)
            except accounts.WorkerMovesStartFailed as error:
                if workers:
                    source = str(cut["from"]) if cut else (
                        trigger.label if isinstance(trigger, role_map.NamedWorkersClaudeAccount) else "")
                    _workers_head_blocked(workers[0], TargetPreparationRefused(str(error)), now, source)
                else:
                    print(f"account moves: workers pass failed: {error}")
                return WorkersNextMovePass(readings, history, journal)
            with state_file() as state:
                notices = state.get("workers_move_notices", {})
                for entry_id in list(notices):
                    if not workers or entry_id != workers[0].id:
                        del notices[entry_id]
            if not workers:
                return WorkersNextMovePass(readings, history, journal)
            head = workers[0]
            recorded_workers = {entry.id for entry in workers if entry.id in history.entry_ids}
            kept = tuple(entry for entry in entries if entry.id not in recorded_workers)
            if kept != entries:
                next_moves.write_next_moves(kept)
                with state_file() as state:
                    for finished in recorded_workers:
                        _ = state.get("workers_move_notices", {}).pop(finished, None)
                        _ = state.get("waiting_move_faults", {}).pop(finished, None)
            if head.id in history.entry_ids:
                return WorkersNextMovePass(readings, history, journal)
            if resume and cut is not None and role_map.read_role_map().workers == cut["to"]:
                return WorkersNextMovePass(readings, history, journal)
            unchanged = WorkersNextMovePass(readings, history, journal)
            stale_after = timedelta(minutes=conf.read("accounts").whole("usage_stale_minutes"))
            route = trigger
            threshold = head.at_percent
            if cut is not None:
                source_label = str(cut["from"])
            elif isinstance(route, role_map.NamedWorkersClaudeAccount):
                source_label = route.label
                if next_moves.target_label(head) == source_label:
                    _finish_workers_entry(kept, head.id)
                    return unchanged
                login = accounts.claude_login(accounts.claude_account_dir(source_label))
                source = refusals.stored_reading_with_age("claude", login, now, stale_after)
                if not isinstance(source, refusals.FreshReading) or source.weekly.left > threshold:
                    return unchanged
            else:
                owner = readings.selected_account
                report = selected_codex_report(readings, now)
                if (not isinstance(owner, agent_accounts.KnownCodexAccount)
                        or isinstance(readings.workers, NoWorkersHome)
                        or report.problem or report.quota_problem or report.weekly_remaining is None
                        or not math.isfinite(report.weekly_remaining) or report.weekly_remaining > threshold):
                    return unchanged
                source_label = owner.label
                if next_moves.target_label(head) == source_label and route.codex_default:
                    _workers_head_blocked(head, TargetIsCurrentAccount(), now, source_label)
                    return unchanged
                if isinstance(head.to, next_moves.WorkersToClaude):
                    reset = report.weekly_reset
                    if reset is None or reset.tzinfo is None or reset <= now:
                        return unchanged
            held_refusals = refusals.load()
            target_readings = readings
            if isinstance(head.to, next_moves.WorkersToClaude):
                if isinstance(route, role_map.NamedWorkersClaudeAccount) and isinstance(head.to.account, next_moves.ClaudeWorkersTarget):
                    result = check_claude_move_target(
                        head.to.account.label, accounts.group_model_families("workers"), threshold,
                        next_moves.QuotaMeasure.ALL_MODELS, now, stale_after, held_refusals,
                        clock=lambda: datetime.now(timezone.utc))
                    if not isinstance(result, accounts.TargetCanWork):
                        _workers_head_blocked(head, result, now, source_label)
                        return unchanged
            else:
                home = readings.workers.home if isinstance(readings.workers, accounts.CodexWorkersAccount) else accounts.accounts_home() / ".codex"
                try:
                    target = accounts.check_codex_target(head.to.label, home, repair=False)
                except (accounts.AccountsError, OSError) as error:
                    _workers_head_blocked(head, TargetAccountUnavailable(str(error)), now, source_label)
                    return unchanged
                identity = agent_accounts.KnownCodexAccount(target.home, target.login, target.label)
                target_readings = CodexAlertPassReadings(accounts.CodexWorkersAccount(target.label, target.home),
                                                       identity, readings.checked_homes)
                target_report = selected_codex_report(target_readings, now)
                left = target_report.weekly_remaining
                if (target_report.problem or target_report.quota_problem or left is None
                        or not math.isfinite(left) or target_report.weekly_reset is None
                        or target_report.weekly_reset <= now):
                    stored = _reading_for_account(readings, identity, now)
                    last_read = (stored.weekly.at if isinstance(stored, (refusals.FreshReading, refusals.StaleReading))
                                 and isinstance(stored.weekly, refusals.ReadingWindow) else NoTargetReading())
                    _workers_head_blocked(head, TargetReadingUnavailable(last_read), now, source_label)
                    return unchanged
                # The same account uses one reading for the trigger and the destination.
                # The swap checks its live capacity before it starts.
                if left <= threshold and not (isinstance(readings.workers, accounts.CodexWorkersAccount)
                                              and target.label == readings.workers.label):
                    _workers_head_blocked(head, TargetAtOrBelowThreshold(left, threshold), now, source_label)
                    return unchanged
                refusal = held_refusals.get(refusals.key("codex", target.login))
                if refusal is not None and not refusals.resolved(refusal, _reading_for_account(readings, identity, now), now):
                    _workers_head_blocked(head, TargetUnresolvedRefusal(), now, source_label)
                    return unchanged
            try:
                if not _move_workers_now(head.to, ScheduledWorkersMove(head.id, now, source_label, journal, pending_requests)):
                    return unchanged
            except QueuedClaudeWorkersMoveFailed:
                return unchanged
            except (accounts.AccountsError, ValueError) as error:
                _workers_head_blocked(head, TargetPreparationRefused(str(error)), now, source_label)
                return unchanged
            except OSError:
                return WorkersNextMovePass(readings, moves.UnreadableMoveJournal(), journal)
            if isinstance(head.to, next_moves.CodexWorkersTarget):
                return WorkersNextMovePass(target_readings, history, journal)
            _finish_workers_entry(kept, head.id)
            return unchanged
    except (OSError, next_moves.NextMoveError, accounts.AccountsError) as error:
        print(f"account moves: workers pass failed: {error}")
    return WorkersNextMovePass(readings, history, journal)


@dataclass(frozen=True)
class RelayOnceKey:
    value: str


def relay(recipient: str, text: str, key: str | RelayOnceKey | None) -> str | None:
    """Deliver text to one session; None when it arrived, otherwise why not."""
    timeout = conf.read("accounts").whole("quota_relay_timeout_seconds") - KILL_GRACE
    options: tuple[str, ...] = ()
    if isinstance(key, RelayOnceKey):
        options = ("--key", key.value, "--once-per-key")
    elif key:
        options = ("--key", key)
    command = session_send.send_argv("--to", recipient, "--from", "quota_alert", "--timeout", str(timeout), *options, urgent=False)
    try:
        done = subprocess.run(command, input=text, capture_output=True, text=True, timeout=send_budget.seconds(timeout),
                              check=False)
    except (subprocess.TimeoutExpired, OSError) as error:
        return str(error)
    outcome = send_result.send_outcome(done.returncode, done.stdout)
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        match outcome.header.outcome:
            case "sent" | "skipped" | "replaced" | "kept":
                return None
            case "queued":
                # refusal_watch accepts a queued copy through this header.
                return " ".join(f"QUEUED: {outcome.header.detail}".split())
            case "retry":
                return " ".join(f"RETRY: {outcome.header.detail}".split())
            case "failed" | "refused" | "held" | "pending" | "closed" | "absent":
                pass
    return " ".join(failure_detail(done).split())


@dataclass(frozen=True)
class PushSent:
    """The user delivery completed successfully."""


@dataclass(frozen=True)
class PushFailed:
    why: str


@dataclass(frozen=True)
class PushUnconfirmed:
    why: str


PushDelivery = PushSent | PushFailed | PushUnconfirmed


def _push_outcome(delivery: PushDelivery) -> str:
    if isinstance(delivery, PushSent):
        return "sent"
    if isinstance(delivery, PushUnconfirmed):
        return f"delivery unconfirmed: {delivery.why}"
    return f"not delivered: {delivery.why}"


def alert_allowed(push_id: str) -> bool:
    """False when the Alerts page switched off the alert of this push."""
    if push_id in token_expiry.ALERT_IDS:
        return token_expiry.allowed()
    return switch.allowed(CLAUDE_WEEKLY_QUOTA_ALERT if push_id == "quota.claude_expiry" else LOW_QUOTA_ALERT)


def _run_weekly_expiry_sender(
    command: list[str], user_send_timeout: float,
) -> subprocess.CompletedProcess[str] | PushFailed | PushUnconfirmed:
    try:
        timeout = send_budget.user_seconds(user_send_timeout)
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError as error:
        return PushFailed(str(error))
    try:
        with process:
            try:
                out, err = process.communicate(timeout=timeout)
            except (subprocess.TimeoutExpired, OSError, UnicodeError):
                process.kill()
                raise
    except (subprocess.TimeoutExpired, OSError, UnicodeError) as error:
        return PushUnconfirmed(str(error))
    return subprocess.CompletedProcess(command, process.returncode, out, err)


def tell_user(push: RenderedPush) -> PushDelivery:
    """Convert the sender process result into the user delivery state."""
    from scripts.notify.push_texts import user_send_argv

    expiry = push.id == "quota.claude_expiry"
    if not alert_allowed(push.id):
        return PushFailed("the Alerts switch is off") if expiry else PushSent()
    needs_confirmation = expiry or push.id in token_expiry.ALERT_IDS
    user_send_timeout = review.user_send_seconds()
    command = user_send_argv(push, timeout=user_send_timeout)
    if expiry:
        result = _run_weekly_expiry_sender(command, user_send_timeout)
        if not isinstance(result, subprocess.CompletedProcess):
            return result
        done = result
    else:
        try:
            done = subprocess.run(command, capture_output=True, text=True,
                                  timeout=send_budget.user_seconds(user_send_timeout), check=False)
        except subprocess.TimeoutExpired as error:
            return PushUnconfirmed(str(error)) if needs_confirmation else PushFailed(str(error))
        except OSError as error:
            return PushFailed(str(error))
    outcome = send_result.send_outcome(done.returncode, done.stdout)
    why = " ".join(failure_detail(done).split())
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        match outcome.header.outcome:
            case "sent":
                return PushSent()
            case "refused" | "held":
                return PushFailed(why)
            case "skipped" | "replaced":
                return PushFailed(why) if needs_confirmation else PushSent()
            case "kept":
                if not needs_confirmation:
                    return PushSent()
            case "retry":
                if not expiry:
                    return PushFailed(" ".join(f"RETRY: {outcome.header.detail}".split()))
            case "queued" | "failed" | "pending" | "closed" | "absent":
                pass
    return PushUnconfirmed(why) if needs_confirmation else PushFailed(why)


def deliver(jobs: list[Job]) -> list[str | None]:
    """Relay every job in parallel; one error or None per job, in order.

    A job's key keeps one queued copy per alert for a recipient that is not running.
    """
    if not jobs:
        return []
    keys = [f"quota {job.kind} {job.name}" if job.name else None for job in jobs]
    with ThreadPoolExecutor() as pool:
        return list(pool.map(relay, [job.recipient for job in jobs], [job.text for job in jobs], keys))


def deliver_and_record(jobs: list[Job], stamp: str) -> list[str]:
    """Stamp each alert's attempt on its episode, then deliver every job; one log line per job.

    The stamp comes first: the snapshot timer kills a run that outlasts its budget, and a kill
    after the sends but before a later stamp sent every alert again on the next run. A kill now
    costs at most one repeat.
    """
    with state_file() as state:
        for job in jobs:
            if job.kind == "alert" and job.name in state["episodes"]:
                state["episodes"][job.name]["last"][job.recipient] = stamp
    errors = deliver(jobs)
    return [f"quota {job.kind} {job.name} -> {job.recipient}: "
            + ("sent" if error is None else f"not delivered: {error}") for job, error in zip(jobs, errors)]


def deliver_notice(jobs: list[Job], stamp: str) -> bool:
    """Confirm every recipient's delivery before a caller suppresses future attempts."""
    outcomes = deliver_and_record(jobs, stamp)
    return bool(jobs) and outcomes == [f"quota {job.kind} {job.name} -> {job.recipient}: sent" for job in jobs]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _quota_clock(now: datetime | None) -> Callable[[], datetime]:
    if now is None:
        return _utc_now
    return lambda: now


def alert(notes: list[AgentNote], now: datetime | None = None, *,
          selection: ClaudeAccountsInUse | ReadCurrentClaudeSelection = READ_CURRENT_CLAUDE_SELECTION,
          codex_readings: CodexAlertPassReadings | ReadCurrentCodexReadings = READ_CURRENT_CODEX_READINGS) -> list[str]:
    """Send due notices and return one log line per attempt."""
    selection = _selection(selection)
    clock = _quota_clock(now)
    now = clock()
    codex_readings = resolve_codex_readings(codex_readings, now=now)
    _save_codex_readings(codex_readings, now)
    return _alert_for_saved_readings(notes, now, selection, codex_readings, clock)


class QuotaNote(NamedTuple):
    name: str
    rendered: RenderedPush


def _zero_destination(label: str, now: datetime, *, prefer_weekly_room: bool = False,
                      included_only: bool = False) -> accounts.PickedAccount | accounts.NoAccountWithRoom:
    from scripts.accounts import accounts
    if prefer_weekly_room:
        chosen = accounts.pick("codex", now, exclude=frozenset({label}), keep=accounts.NoKeep(), prefer_weekly_room=True)
    else:
        chosen = accounts.pick("codex", now, exclude=frozenset({label}), keep=accounts.NoKeep())
    if included_only and isinstance(chosen, accounts.PickedAccount) and accounts.codex_destination_uses_credits(chosen, now):
        resets = [window.reset.at for reason in chosen.reasons for window in (reason.weekly, reason.five_hour)
                  if isinstance(window, accounts.ReadingWindow) and isinstance(window.reset, accounts.KnownReset)
                  and window.reset.at > now]
        return accounts.NoAccountWithRoom(accounts.EarliestReset(min(resets)) if resets else accounts.NoResetKnown(), chosen.reasons)
    return chosen


def _credits_destination(chosen: accounts.PickedAccount | accounts.NoAccountWithRoom, now: datetime, *,
                         source_reset: str = "") -> str:
    from scripts.accounts import accounts
    if isinstance(chosen, accounts.PickedAccount):
        return (f"When credits run out, workers move to {chosen.label} ({chosen.weekly_left:g}% weekly usage left)."
                if not accounts.codex_destination_uses_credits(chosen, now) else
                f"When credits run out, workers move to {chosen.label} and spend its own paid credits.")
    candidates = [chosen.earliest_reset.at] if isinstance(chosen.earliest_reset, accounts.EarliestReset) else []
    if source_reset:
        reset = datetime.fromisoformat(source_reset)
        if reset.tzinfo is not None and reset > now:
            candidates.append(reset)
    waiting = "When credits run out, workers wait for Codex capacity."
    return (f"{waiting} Earliest reset {reset_display(refusals.KnownReset(min(candidates)))}."
            if candidates else waiting)


@dataclass(frozen=True)
class WorkersMovedWithoutNotice:
    """The workers moved to room before they used paid credits."""


def _cleanup_signal_ready(request: WeeklyZeroStopCleanup) -> bool:
    # Legacy requests have no signal result or pending leader record.
    return request.get("leader_signalled", "pending_owner" not in request and "unreadable_owner" not in request)


def run_weekly_zero_cleanup(home: Path, token: str,
                            cleanup: Callable[[list[codex_hard_stop.WorkerCleanupTarget]], int]) -> int:
    """Run only the cleanup recorded for this stop."""
    with state_file(stop_on_mode_entry=False) as state:
        request = state.get("weekly_zero_stop_cleanups", {}).get(token)
        if (request is None or request.get("agent") == "claude" or request["home"] != str(home) or request.get("completed")
                or not _cleanup_signal_ready(request) or request["awaiting_exit"] or "unresolved" in request
                or "pending_owner" in request or "unreadable_owner" in request):
            return 0
    result = cleanup(request["workers"])
    if result != 0:
        return result
    with state_file(stop_on_mode_entry=False) as state:
        current = state.get("weekly_zero_stop_cleanups", {}).get(token)
        if current is not None and current == request:
            current["completed"] = True
    return 0


def _weekly_zero_stop_due(state: State, owner: agent_accounts.KnownCodexAccount, clock: Callable[[], datetime],
                          credit_accounts: frozenset[str]) -> bool:
    now = clock()
    reading = refusals.stored_reading("codex", owner.login, now)
    tracked = state.setdefault("weekly_zero_stop_accounts", {})
    home = str(owner.home)
    if owner.label in credit_accounts:
        _ = tracked.pop(home, None)
        return False
    if isinstance(reading, refusals.FreshReading):
        reset = reading.weekly.reset
        if reading.weekly.left != 0 or isinstance(reset, refusals.KnownReset) and reset.at <= now:
            _ = tracked.pop(home, None)
            return False
        if isinstance(reset, refusals.KnownReset):
            tracked[home] = WeeklyZeroStopAccount(login=owner.login, weekly_reset=reset.at.isoformat())
    prior = tracked.get(home)
    if prior is None or prior["login"] != owner.login:
        return False
    if datetime.fromisoformat(prior["weekly_reset"]) <= clock():
        _ = tracked.pop(home, None)
        return False
    return True


def _exhausted_codex_accounts(state: State, readings: CodexAlertPassReadings,
                              clock: Callable[[], datetime], credit_accounts: frozenset[str]
                              ) -> list[agent_accounts.KnownCodexAccount]:
    from scripts.accounts import accounts

    tracked = state.get("weekly_zero_stop_accounts", {})
    homes = dict.fromkeys([*(str(checked.home) for checked in readings.checked_homes),
                           *(str(home) for home in codex_homes(observe_workers_home())), *tracked])
    due = [owner for home in homes if isinstance(owner := agent_accounts.codex_account(Path(home)),
                                                agent_accounts.KnownCodexAccount)
           and _weekly_zero_stop_due(state, owner, clock, credit_accounts)]
    if due:
        with accounts.hold_workers_move_for_stop() as held:
            if held is not file_lock.LockResult.ACQUIRED:
                return []
    return due


class ClaudeStopReadingChanged(Enum):
    CHANGED = "the stop no longer has the weekly reading that authorized it"


@dataclass(frozen=True)
class ExhaustedClaudeAccount:
    login: str
    label: str
    source: refusals.FreshReading
    stale_after: timedelta

    def current_reset(self, now: datetime) -> (
        refusals.KnownReset | refusals.NoClaudeWeeklyCreditBlock | ClaudeStopReadingChanged
    ):
        credits = agent_accounts.claude_credits_setting(self.label)
        if not isinstance(credits, agent_accounts.CreditsOff):
            return refusals.NoClaudeWeeklyCreditBlock()
        newest = refusals.stored_reading_with_age("claude", self.login, now, self.stale_after)
        if not isinstance(newest, refusals.FreshReading) or newest.weekly != self.source.weekly:
            return ClaudeStopReadingChanged.CHANGED
        return refusals.claude_weekly_credit_block(credits, newest, now)


@dataclass(frozen=True)
class ClaudeStopTarget:
    config: agent_accounts.ClaudeConfigHome
    identity: agent_accounts.NumberedAccount
    evidence: ExhaustedClaudeAccount

    def stop_is_due(self, now: datetime) -> bool:
        from scripts.accounts import accounts

        return (accounts.account_identity(self.config) == self.identity
                and isinstance(self.evidence.current_reset(now), refusals.KnownReset))


class PreparedClaudeMoveRunner(Protocol):
    def __call__(self, now: datetime, *, moved_groups: frozenset[role_map.ClaudeGroup],
                 source_readings: Mapping[str, refusals.FreshReading]) -> list[str]: ...


def _is_quota_stop_host() -> bool:
    return sys.platform != "darwin" and role_map.is_role_map_host()


def enforce_claude_credit_use(notes: Sequence[AgentNote], selection: ClaudeAccountsInUse, *,
                              clock: Callable[[], datetime] = _utc_now) -> list[str]:
    """Stop verified Claude processes under natedev's group selection claims."""
    if not _is_quota_stop_host():
        return []
    off: dict[str, tuple[str, agent_accounts.CreditsOff]] = {}
    for note in notes:
        label = note_file.parse_account_label(note.label)
        if (isinstance(label, note_file.NumberedAccountLabel) and label.tool == "claude"
                and isinstance(credits := agent_accounts.claude_credits_setting(label.label), agent_accounts.CreditsOff)
                and (login := note.get("login"))):
            off[login.casefold()] = (label.label, credits)
    if not off:
        return []
    from scripts.accounts import accounts

    stale_after = timedelta(minutes=conf.read("accounts").whole("usage_stale_minutes"))
    usage = usage_store.load()
    now = clock()
    exhausted: dict[str, ExhaustedClaudeAccount] = {}
    for login, (label, credits) in off.items():
        reading = refusals.usage_reading_with_age("claude", usage.get(login, {}), now, stale_after)
        if (isinstance(reading, refusals.FreshReading)
                and isinstance(refusals.claude_weekly_credit_block(credits, reading, now), refusals.KnownReset)):
            exhausted[login] = ExhaustedClaudeAccount(login, label, reading, stale_after)
    if not exhausted:
        return []

    log: list[str] = []
    identities = {agent_accounts.claude_home_for_directory(identity.home): identity for identity in
                  (selection.home_directory_account, *(account.identity for account in selection.named_accounts))
                  if isinstance(identity, agent_accounts.NumberedAccount)}
    explicit = (agent_accounts.ClaudeConfigHome(directory, agent_accounts.ClaudeConfigLayout.EXPLICIT)
                for directory in dict.fromkeys((accounts.main_config_dir(), *selection.live_directories)))
    implicit = codex_hard_stop.linked_implicit_claude_homes(
        accounts.account_dir(evidence.label) for evidence in exhausted.values())
    for config in (*explicit, *implicit):
        if config not in identities and isinstance(identity := accounts.account_identity(config),
                                                   agent_accounts.NumberedAccount):
            identities[config] = identity
    targets = [ClaudeStopTarget(config, identity, evidence) for config, identity in identities.items()
               if (evidence := exhausted.get(identity.login.casefold())) is not None and evidence.label == identity.label]
    labels = frozenset(evidence.label for evidence in exhausted.values())
    groups = accounts.group_accounts(fresh=True)
    due = frozenset(group for group in accounts.CLAUDE_GROUPS
                    if isinstance(label := accounts.group_label(groups, group), str) and label in labels)
    if due:
        run_moves = cast(PreparedClaudeMoveRunner, import_module("scripts.accounts.refusal_watch").run_auto_moves)
        log.extend(run_moves(now, moved_groups=frozenset(accounts.CLAUDE_GROUPS) - due,
            source_readings={evidence.label: evidence.source for evidence in exhausted.values()}))
    recoveries: list[tuple[ClaudeStopTarget, codex_hard_stop.ClaudeMoveProtection, tuple[ProcessLifetime, ...]]] = []
    if targets:
        local_labels = frozenset(target.identity.label for target in targets)
        with _claim_groups(_groups_on_accounts(local_labels)) as busy:
            protection = _claude_move_protection(busy)
            for target in targets:
                if target.stop_is_due(clock()):
                    if deferred := _stop_claude_account(protection.protects, target, clock):
                        recoveries.append((target, protection, deferred))
    for target, protection, deferred in recoveries:
        if target.stop_is_due(clock()):
            _ = _stop_claude_account(protection.protects, target, clock, recovery=deferred)
    return log


def _groups_on_accounts(labels: Collection[str]) -> frozenset[role_map.ClaudeGroup]:
    """The groups whose sessions run on one of these accounts: selected there, or moving away from there."""
    selections = cast(Mapping[str, object], role_map.read_role_map(fresh=True).groups)
    groups: set[role_map.ClaudeGroup] = set()
    for group in role_map.CLAUDE_GROUPS:
        selected = cast(role_map.StoredGroupSelection | str | None,
                        selections.get(role_map.effective_claude_group(selections, group)))
        if isinstance(selected, str):
            on_account = selected in labels
        else:
            on_account = selected is not None and (selected["label"] in labels
                                                   or selected.get("source_account", "") in labels)
        if on_account:
            groups.add(group)
    return frozenset(groups)


@contextmanager
def _claim_groups(groups: frozenset[role_map.ClaudeGroup]) -> Generator[frozenset[role_map.ClaudeGroup]]:
    """Claim the selection of each group for one stop step; give the groups that a running move holds."""
    from scripts.accounts import accounts

    with ExitStack() as claims:
        busy: set[role_map.ClaudeGroup] = set()
        for group in role_map.CLAUDE_GROUPS:
            if group not in groups:
                continue
            try:
                _ = claims.enter_context(accounts.claim_group_selection(group, moves.GroupLockHolder.QUOTA_CHECK))
            except accounts.GroupMoveBusy:
                busy.add(group)
        yield frozenset(busy)


def _claude_move_protection(covered_groups: frozenset[role_map.ClaudeGroup]) -> codex_hard_stop.ClaudeMoveProtection:
    from scripts.production import staff

    members = tuple(row for move in moves.read_move_progress() if move.group in role_map.CLAUDE_GROUPS
                    for row in move.members if isinstance(row.state, (moves.MoveQueued, moves.MemberMoving)))
    sessions = {row.member.reference for row in members if row.kind is moves.MoveMemberKind.NATIVE}
    staff_members = {staff.StaffId(row.member.reference) for row in members if row.kind is moves.MoveMemberKind.STAFF}
    if not covered_groups and not staff_members:
        return codex_hard_stop.ClaudeMoveProtection(frozenset(sessions))
    try:
        record = staff.local_snapshot()
    except (OSError, ValueError, staff.StaffRefused, RecursionError) as error:
        print(f"quota-alert: cannot check Claude move coverage: {error}", file=sys.stderr)
        return codex_hard_stop.ClaudeMoveProtection(frozenset(sessions), staff_coverage_unverified=True)
    covered_kinds = {group.removesuffix("s") for group in covered_groups}
    for row in record.rows:
        if row.id in staff_members or row.kind in covered_kinds:
            sessions.update((str(row.id), str(row.current_session)))
    unresolved = staff_members.difference(record.rows_by_id)
    if unresolved:
        print("quota-alert: cannot check Claude move coverage: a move member has no staff row", file=sys.stderr)
    return codex_hard_stop.ClaudeMoveProtection(frozenset(sessions), staff_coverage_unverified=bool(unresolved))


def _worker_cleanup_target(row: staff.StaffRow, record: staff.StaffSnapshot,
                           scanned: dict[str, list[str]]) -> codex_hard_stop.WorkerCleanupTarget:
    from scripts.direct import progress_history, recorder_state
    from scripts.herdr import worker_panes

    target = codex_hard_stop.WorkerCleanupTarget(worker=row.id, session=row.current_session, run="",
                                                worker_name=row.name)
    if (parent := record.parent_of(row)) is not None:
        target["director"] = parent.id
    try:
        run = worker_panes.worker_run(row, record=record, scanned=scanned)
        target["run"] = str(run)
        dispatch = progress_history.active_dispatch(row.id, run)
        if isinstance(dispatch, progress_history.ActiveDispatchUnavailable):
            target["pass_unreadable"] = dispatch.reason
        elif isinstance(dispatch, progress_history.ActiveDispatch):
            target["open_pass"] = dispatch.instance_id
    except (OSError, ValueError, recorder_state.OldRecorderState) as error:
        target["pass_unreadable"] = str(error)
    return target


def _worker_processes(leaders: dict[ProcessLifetime, PendingWorkerOwner]) -> dict[ProcessLifetime, str]:
    from scripts.herdr import pane_reader, herdr
    from scripts.herdr.herdr_types import HerdrFailure

    owners = {leader: pending["session"] for leader, pending in leaders.items() if "session" in pending}
    with operation_deadline.within(time.monotonic() + WORKER_OWNER_LOOKUP_SECONDS), herdr.observation_snapshot():
        for leader in leaders:
            if leader in owners:
                continue
            try:
                operation_deadline.check()
            except TimeoutError:
                break
            try:
                native = pane_reader.native_process(leader.pid, "codex")
                operation_deadline.check()
                if native.started == leader.start:
                    owners[leader] = native.current_identity
            except (HerdrFailure, OSError, ValueError, subprocess.TimeoutExpired):
                continue
    return owners


def _capture_account_workers(home: Path, sessions: set[str], *, include_unknown: bool, locks: ExitStack | None = None
                             ) -> list[codex_hard_stop.WorkerCleanupTarget]:
    from scripts.herdr import worker_panes
    from scripts.production import staff

    current = staff.local_snapshot()
    recorded_home = staff.SessionHome(home)
    candidates = [row for row in current.find(kind="worker")
                  if row.current_session in sessions or (include_unknown and row.home == recorded_home)]
    if not candidates:
        return []
    if locks is not None:
        for row in candidates:
            try:
                locks.enter_context(worker_panes.worker_id_lock(row.id))
            except OSError:
                # Cleanup checks the saved pass ID again.
                continue
        current = staff.local_snapshot()
    scanned = worker_panes.parent_run_index(current)
    with staff.supplied_snapshot(current):
        return [_worker_cleanup_target(row, current, scanned) for candidate in candidates
                if (row := current.by_id(candidate.id)) is not None
                and row.current_session == candidate.current_session and row.parent == candidate.parent
                and row.name == candidate.name and row.home == candidate.home]


class WorkerCleanupResolution(Enum):
    PENDING = "the worker still lacks proof"
    OBSOLETE = "the worker stopped reporting to this cleanup"
    READY = "the worker can be cleaned up"


def _verify_unresolved_cleanup(request: WeeklyZeroStopCleanup, fault: UnresolvedWorkerCleanup) -> WorkerCleanupResolution:
    from scripts.herdr import worker_panes
    from scripts.production import staff

    # Older requests used this reason when owner capture failed after the stop.
    if fault["reason"].startswith("Herdr could not prove the process owner"):
        return WorkerCleanupResolution.PENDING
    record = staff.local_snapshot()
    row = record.by_id(staff.StaffId(fault["worker"]))
    if row is None or row.current_session != fault["session"]:
        return WorkerCleanupResolution.OBSOLETE
    backend = record.backends.get(row.id)
    if backend is None:
        return WorkerCleanupResolution.PENDING
    if backend != staff.CodexBackend(Path(request["home"])):
        return WorkerCleanupResolution.OBSOLETE
    if not request["workers"]:
        # Older requests may lack a saved pass ID. Keep that pass open.
        with staff.supplied_snapshot(record):
            target = _worker_cleanup_target(row, record, worker_panes.parent_run_index(record))
        if "open_pass" in target or "pass_unreadable" in target:
            return WorkerCleanupResolution.PENDING
        _ = target.pop("director", None)
        request["workers"].append(target)
    del request["unresolved"]
    return WorkerCleanupResolution.READY


class AccountStopDeferred(Exception):
    """The account changed or a move holds the stop lock."""


def _matching_cleanup(cleanups: dict[str, WeeklyZeroStopCleanup], home: Path, leader: PendingProcessExit) -> str:
    for token, current in cleanups.items():
        if current["home"] != str(home) or current.get("completed"):
            continue
        pending = current.get("pending_owner")
        if (leader in current.get("signalled_leaders", []) or current.get("unreadable_owner") == leader
                or (pending is not None and pending["leader"] == leader)):
            return token
    return uuid.uuid4().hex


def _stop_codex_account(owner: agent_accounts.KnownCodexAccount, clock: Callable[[], datetime], *,
                        recovery: tuple[ProcessLifetime, ...] = ()) -> codex_hard_stop.HardStopReport | None:
    """Stop the natedev Codex processes of an account at zero."""
    from scripts.accounts import accounts
    from scripts.herdr import worker_panes
    from scripts.production import staff

    state: State | None = None
    captured: dict[ProcessLifetime, tuple[str, WeeklyZeroStopCleanup]] = {}
    previous: dict[str, WeeklyZeroStopCleanup] = {}
    selected: dict[int, ProcessLifetime] = {}
    with ExitStack() as locks:
        def save_request(processes: tuple[codex_hard_stop.CodexTreeProcess, ...]) -> None:
            nonlocal state
            exits: dict[ProcessLifetime, list[PendingProcessExit]] = {}
            for process in processes:
                lifetime = process.member.lifetime
                selected[lifetime.pid] = lifetime
                exits.setdefault(process.leader, []).append(PendingProcessExit(pid=lifetime.pid, start=lifetime.start))

            sessions: dict[ProcessLifetime, codex_hard_stop.RecordedCodexSession | codex_hard_stop.CodexSessionUnreadable] = {
                leader: codex_hard_stop.leader_session(owner.home, leader) for leader in exits}
            # Find each owner while its leader runs and before any lock: after the exit no lookup can find it.
            unread = {leader: PendingWorkerOwner(leader=PendingProcessExit(pid=leader.pid, start=leader.start))
                      for leader, session in sessions.items() if isinstance(session, codex_hard_stop.CodexSessionUnreadable)}
            sessions.update({leader: codex_hard_stop.RecordedCodexSession(session)
                             for leader, session in _worker_processes(unread).items()})
            daemons = {leader: threads for leader, session in sessions.items()
                       if isinstance(session, codex_hard_stop.CodexSessionUnreadable)
                       and isinstance(threads := codex_hard_stop.daemon_threads(owner.home, leader), codex_hard_stop.DaemonThreads)}
            known_sessions = {session.session for session in sessions.values()
                              if isinstance(session, codex_hard_stop.RecordedCodexSession)}
            known_sessions.update(session for threads in daemons.values() for session in threads.sessions)
            if not recovery:
                state = locks.enter_context(state_file(stop_on_mode_entry=False))
                if (agent_accounts.codex_account(owner.home) != owner or not _weekly_zero_stop_due(
                        state, owner, clock, agent_accounts.codex_credit_accounts())):
                    raise AccountStopDeferred
                if locks.enter_context(accounts.hold_workers_move_for_stop()) is not file_lock.LockResult.ACQUIRED:
                    raise AccountStopDeferred
            try:
                targets = _capture_account_workers(owner.home, known_sessions, include_unknown=any(
                    isinstance(session, codex_hard_stop.CodexSessionUnreadable) and leader not in daemons
                    for leader, session in sessions.items()),
                    locks=None if recovery else locks)
            except (OSError, ValueError) as error:
                print(f"quota-alert: cannot capture workers for {owner.label}: {error}", flush=True)
                targets = []
            if recovery:
                state = locks.enter_context(state_file(stop_on_mode_entry=False))
                if (agent_accounts.codex_account(owner.home) != owner or not _weekly_zero_stop_due(
                        state, owner, clock, agent_accounts.codex_credit_accounts())):
                    raise AccountStopDeferred
                if locks.enter_context(accounts.hold_workers_move_for_stop()) is not file_lock.LockResult.ACQUIRED:
                    raise AccountStopDeferred
                for target in targets:
                    try:
                        locks.enter_context(worker_panes.worker_id_lock(staff.StaffId(target["worker"])))
                    except OSError:
                        continue
            assert state is not None
            cleanups = state.setdefault("weekly_zero_stop_cleanups", {})
            for leader, members in exits.items():
                identity = PendingProcessExit(pid=leader.pid, start=leader.start)
                session = sessions[leader]
                pending = PendingWorkerOwner(leader=identity)
                workers: list[codex_hard_stop.WorkerCleanupTarget] = []
                if isinstance(session, codex_hard_stop.RecordedCodexSession):
                    pending["session"] = session.session
                    workers = [target for target in targets if target["session"] == session.session]
                elif (threads := daemons.get(leader)) is not None:
                    pending["daemon_sessions"] = sorted(threads.sessions)
                    workers = [target for target in targets if target["session"] in threads.sessions]
                else:
                    pending["candidates"] = targets
                token = _matching_cleanup(cleanups, owner.home, identity)
                request = WeeklyZeroStopCleanup(home=str(owner.home), workers=workers, awaiting_exit=members,
                                                pending_owner=pending, leader_signalled=False)
                if token in cleanups:
                    current = cleanups[token]
                    previous[token] = current
                    request["awaiting_exit"] = [*current["awaiting_exit"],
                        *(member for member in members if member not in current["awaiting_exit"])]
                captured[leader] = (token, request)
                if not cleanups.get(token, request).get("leader_signalled"):
                    cleanups[token] = request
            _write_state(state)

        def save_signals(signalled: tuple[ProcessLifetime, ...]) -> None:
            nonlocal state
            assert state is not None
            cleanups = state.get("weekly_zero_stop_cleanups", {})
            accepted = set(signalled)
            for leader, (token, request) in captured.items():
                earlier = previous.get(token)
                if earlier is not None and earlier.get("leader_signalled"):
                    earlier["awaiting_exit"].extend(member for member in request["awaiting_exit"]
                                                    if member not in earlier["awaiting_exit"])
                    # Keep the worker and pass records from the first accepted signal.
                    owner_evidence = earlier.get("pending_owner")
                    if (owner_evidence is not None and "session" not in owner_evidence
                            and (session := _pending_worker_owner(request).get("session")) is not None):
                        owner_evidence["session"] = session
                elif leader in accepted:
                    request["leader_signalled"] = True
                    request["signalled_leaders"] = [PendingProcessExit(pid=leader.pid, start=leader.start)]
                    cleanups[token] = request
                elif not any(ProcessLifetime(**member) in accepted for member in request["awaiting_exit"]):
                    if earlier is None:
                        del cleanups[token]
                    else:
                        cleanups[token] = earlier
            _write_state(state)
            if recovery:
                locks.close()
                state = None

        try:
            report = codex_hard_stop.stop_live(owner.home, before_signal=save_request, after_signals=save_signals,
                                               recovery=recovery)
        except AccountStopDeferred:
            return None
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"quota-alert: hard stop failed for {owner.label}: {error}", flush=True)
            return None
        if state is None:
            state = locks.enter_context(state_file(stop_on_mode_entry=False))
        cleanups = state.get("weekly_zero_stop_cleanups", {})
        confirmed = {selected[pid] for pid in report.killed if pid in selected} - set(report.awaiting_exit)
        for token in {token for token, _ in captured.values()}:
            if (request := cleanups.get(token)) is not None:
                request["awaiting_exit"] = [entry for entry in request["awaiting_exit"]
                                            if ProcessLifetime(**entry) not in confirmed]
        if captured:
            # Replace the request saved before the signal, even if the stop failed.
            _write_state(state)

    _log_account_stop(owner.label, report)
    return report


def _end_weekly_zero_tracking(stopped: list[agent_accounts.KnownCodexAccount]) -> None:
    """Stop tracking accounts after the local stop succeeds."""
    with state_file(stop_on_mode_entry=False) as state:
        tracked = state.get("weekly_zero_stop_accounts", {})
        for owner in stopped:
            if (prior := tracked.get(str(owner.home))) is not None and prior["login"] == owner.login:
                del tracked[str(owner.home)]


def _log_account_stop(label: str, report: codex_hard_stop.HardStopReport) -> None:
    for pid in report.killed:
        print(f"quota-alert: sent SIGKILL to pid {pid} for {label}.", flush=True)
    if report.unverified:
        print(f"quota-alert: {label}: {len(report.unverified)} unverified processes"
              + f" (first pid {report.unverified[0].pid}); skipped.", flush=True)
    for failure in report.failures:
        print(f"quota-alert: {label}: pid {failure.pid}: {failure.reason}", flush=True)


def _stop_claude_account(move_guard: Callable[[codex_hard_stop.AccountProcess], bool], target: ClaudeStopTarget,
                         clock: Callable[[], datetime], *,
                         recovery: tuple[ProcessLifetime, ...] = ()) -> tuple[ProcessLifetime, ...]:
    owner = target.identity
    token = uuid.uuid4().hex
    state: State | None = None
    with ExitStack() as locks:
        def save_request(processes: tuple[codex_hard_stop.AccountStopProcess, ...]) -> None:
            nonlocal state
            state = locks.enter_context(state_file(stop_on_mode_entry=False))
            if not target.stop_is_due(clock()):
                raise PermissionError("the Claude account no longer needs a stop")
            exits = [PendingProcessExit(pid=process.member.lifetime.pid, start=process.member.lifetime.start)
                     for process in processes]
            state.setdefault("weekly_zero_stop_cleanups", {})[token] = WeeklyZeroStopCleanup(
                home=str(owner.home), agent="claude", workers=[], awaiting_exit=exits)
            _write_state(state)

        try:
            report = codex_hard_stop.stop_live(target.config, agent="claude", before_signal=save_request,
                                               move_guard=move_guard, recovery=recovery)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"quota-alert: hard stop failed for {owner.label}: {error}", flush=True)
            return ()
        _log_account_stop(owner.label, report)
        if state is None:
            state = locks.enter_context(state_file(stop_on_mode_entry=False))
        cleanups = state.get("weekly_zero_stop_cleanups", {})
        if (request := cleanups.get(token)) is None:
            return report.deferred
        if not report.killed:
            del cleanups[token]
            return report.deferred
        confirmed = set(report.killed) - {process.pid for process in report.awaiting_exit}
        request["awaiting_exit"] = [entry for entry in request["awaiting_exit"] if entry["pid"] not in confirmed]
        if not request["awaiting_exit"]:
            request["completed"] = True
        return report.deferred


def _pending_worker_owner(request: WeeklyZeroStopCleanup) -> PendingWorkerOwner:
    if "pending_owner" in request:
        return request["pending_owner"]
    assert "unreadable_owner" in request
    return PendingWorkerOwner(leader=request["unreadable_owner"])


def _resolve_worker_owners() -> None:
    with state_file(stop_on_mode_entry=False) as state:
        pending = {token: request for token, request in state.get("weekly_zero_stop_cleanups", {}).items()
                   if request.get("leader_signalled") and ("pending_owner" in request or "unreadable_owner" in request)}
    by_home: dict[Path, dict[ProcessLifetime, PendingWorkerOwner]] = {}
    for request in pending.values():
        owner = _pending_worker_owner(request)
        by_home.setdefault(Path(request["home"]), {})[ProcessLifetime(**owner["leader"])] = owner
    for home, leaders in by_home.items():
        owners = _worker_processes(leaders)
        with state_file(stop_on_mode_entry=False) as state:
            cleanups = state.get("weekly_zero_stop_cleanups", {})
            owned: dict[str, dict[str, PendingProcessExit]] = {}
            closed: list[str] = []
            resolved = [request for request in cleanups.values() if request["home"] == str(home)
                        and "owner_session" in request and not request.get("completed")]
            for token, saved in cleanups.items():
                if saved["home"] != str(home) or saved != pending.get(token):
                    continue
                owner = _pending_worker_owner(saved)
                if "daemon_sessions" in owner:
                    # The daemon's threads named the stopped workers before the signal.
                    _ = saved.pop("pending_owner", None)
                    _ = saved.pop("unreadable_owner", None)
                    _ = saved.setdefault("signalled_leaders", [owner["leader"]])
                    continue
                leader = ProcessLifetime(**owner["leader"])
                session = owners.get(leader)
                if session is None:
                    if codex_hard_stop.unconfirmed_exits({leader}):
                        saved["unreadable_owner"] = owner["leader"]
                    else:
                        print(f"quota-alert: closed stop cleanup {token}: leader pid {leader.pid} exited with no known owner.",
                              flush=True)
                        closed.append(token)
                    continue
                _ = saved.pop("pending_owner", None)
                _ = saved.pop("unreadable_owner", None)
                _ = saved.setdefault("signalled_leaders", [owner["leader"]])
                if "candidates" in owner:
                    saved["workers"] = [target for target in owner["candidates"] if target["session"] == session]
                owned.setdefault(session, {})[token] = owner["leader"]
            for token in closed:
                del cleanups[token]
            for session, group in owned.items():
                request = next((request for request in resolved if request.get("owner_session") == session
                                and any(leader in request["awaiting_exit"] for leader in group.values())), None)
                if request is None:
                    first = next(iter(group))
                    del group[first]
                    request = cleanups[first]
                    request["owner_session"] = session
                for token in group:
                    saved = cleanups.pop(token)
                    request["awaiting_exit"].extend(member for member in saved["awaiting_exit"]
                                                    if member not in request["awaiting_exit"])
                    request["workers"].extend(target for target in saved["workers"]
                                              if all(item["worker"] != target["worker"] for item in request["workers"]))
                    leaders = request.setdefault("signalled_leaders", [])
                    leaders.extend(leader for leader in saved.get("signalled_leaders", []) if leader not in leaders)


def _retry_weekly_zero_reports() -> None:
    with state_file(stop_on_mode_entry=False) as state:
        digests = set(state.get("weekly_zero_stop_reports", {}))
    digests.update(path.stem for path in (STATE.parent / "quota-stop-reports").glob("*.json"))
    for digest in sorted(digests):
        if re.fullmatch("[0-9a-f]{64}", digest):
            _ = _start_detached("Codex account stop report", "production/worker_capacity.py",
                lambda: ["retry-report", digest], unit_options=("--unit=" + _quota_unit(f"quota-codex-report-{digest}"),))


@contextmanager
def _weekly_zero_state(readings: CodexAlertPassReadings,
                       clock: Callable[[], datetime]) -> Generator[tuple[State, frozenset[str]]]:
    with state_file(stop_on_mode_entry=False) as state:
        credit_accounts = agent_accounts.codex_credit_accounts()
        yield state, credit_accounts
        if not _is_quota_stop_host():
            return
        existing = set(state.get("weekly_zero_stop_cleanups", {}))
        exhausted = _exhausted_codex_accounts(state, readings, clock, credit_accounts)

    # Retry incomplete stops even when the reading becomes stale.
    local = {owner: _stop_codex_account(owner, clock) for owner in exhausted}
    incomplete: set[agent_accounts.KnownCodexAccount] = set()
    for owner, report in local.items():
        if report is None or report.unverified or report.failures or report.awaiting_exit:
            incomplete.add(owner)
        if report is not None and report.deferred:
            later = _stop_codex_account(owner, clock, recovery=report.deferred)
            if later is None or later.unverified or later.failures or later.awaiting_exit:
                incomplete.add(owner)
    stopped = [owner for owner in exhausted if owner not in incomplete]
    if stopped:
        _end_weekly_zero_tracking(stopped)

    _retry_weekly_zero_reports()
    if not existing and not exhausted:
        return
    _resolve_worker_owners()
    with state_file(stop_on_mode_entry=False) as state:
        cleanups = state.get("weekly_zero_stop_cleanups", {})
        for token, request in list(cleanups.items()):
            if request.get("completed"):
                del cleanups[token]
                continue
            if not _cleanup_signal_ready(request):
                continue
            if request["awaiting_exit"]:
                processes = {ProcessLifetime(**process) for process in request["awaiting_exit"]}
                if codex_hard_stop.unconfirmed_exits(processes):
                    continue
                request["awaiting_exit"] = []
            if request.get("agent") == "claude":
                del cleanups[token]
                continue
            if "pending_owner" in request or "unreadable_owner" in request:
                continue
            if (fault := request.get("unresolved")) is not None:
                if token not in existing:
                    continue
                resolution = _verify_unresolved_cleanup(request, fault)
                if resolution is WorkerCleanupResolution.OBSOLETE:
                    del cleanups[token]
                if resolution is not WorkerCleanupResolution.READY:
                    continue
            if not request["workers"]:
                del cleanups[token]
                continue
            if request.get("leader_signalled"):
                for target in request["workers"]:
                    target["killed"] = True
            home = request["home"]
            _ = _start_detached("Codex account stop cleanup", "production/worker_capacity.py", lambda: ["stop"],
                environment=(f"{codex_hard_stop.CLEANUP_HOME_ENV}={home}", f"{codex_hard_stop.CLEANUP_REQUEST_ENV}={token}"),
                unit_options=("--unit=" + _quota_unit(f"quota-codex-cleanup-{token}"),))


def _zero_open_notice(label: str, report: Report, credits: agent_accounts.CodexCreditsSetting,
                      now: datetime, *, state: State,
                      workers_queued: bool) -> ZeroEpisodeNotice | WorkersMovedWithoutNotice:
    from scripts.accounts import accounts
    reset = report.weekly_reset
    assert reset is not None
    if isinstance(credits, agent_accounts.CreditsOff) and workers_queued:
        return ZeroEpisodeNotice(id="quota.codex_workers_stay",
                                 values={"account": label, "outcome": QUEUED_WORKERS_OUTCOME})
    chosen = _zero_destination(label, now, prefer_weekly_room=True,
                               included_only=isinstance(credits, agent_accounts.CreditsOn))
    if isinstance(credits, agent_accounts.CreditsOn) and isinstance(chosen, accounts.PickedAccount):
        chosen = _zero_destination(label, now, prefer_weekly_room=True, included_only=True)
    stamp = now.isoformat(timespec="seconds")
    move_failed = False
    if isinstance(chosen, accounts.PickedAccount) and not workers_queued:
        move_id = uuid.uuid4().hex
        request: moves.RequestedMove = {"kind": "requested", "scope": "group", "at": stamp, "tool": "codex",
            "subject": "workers", "move_id": move_id, "from": label, "to": chosen.label,
            "why": f"{label} weekly usage used; " + ("credits off" if isinstance(credits, agent_accounts.CreditsOff) else "move to room"), "window": "weekly", "reset": reset.isoformat()}
        request["cause"] = "credits off" if isinstance(credits, agent_accounts.CreditsOff) else "auto"
        moves.append_move(request)
        try:
            if isinstance(credits, agent_accounts.CreditsOn):
                _swap_quota_workers(chosen.label, why=request["why"], cause=request.get("cause", "refusal"),
                                    included_only=True)
            else:
                _swap_quota_workers(chosen.label, why=request["why"], cause=request.get("cause", "refusal"))
        except (accounts.AccountsError, OSError) as error:
            if not isinstance(error, accounts.WorkerMovesStartFailed):
                moves.append_move(moves.FailedMove(kind="failed", at=stamp, tool="codex", subject="workers",
                    move_id=move_id, reason=str(error)))
            move_failed = True
            chosen = accounts.NoAccountWithRoom(accounts.NoResetKnown(), chosen.reasons)
        else:
            if isinstance(credits, agent_accounts.CreditsOn):
                return WorkersMovedWithoutNotice()
            from scripts.notify.push_catalog import codex_workers_moved_title

            uses_credits = accounts.codex_destination_uses_credits(chosen, now)
            return ZeroEpisodeNotice(id="quota.codex_workers_moved", values={
                "account": label, "reset": reset_display(refusals.KnownReset(reset)), "target": chosen.label,
                "transition": codex_workers_moved_title(label, chosen.label, uses_credits=uses_credits),
                "funding": "its own paid credits" if uses_credits else f"{chosen.weekly_left:g}% weekly usage left"})
    if isinstance(credits, agent_accounts.CreditsOn):
        return _paid_credits_notice(label, report, chosen, reset)
    if isinstance(chosen, accounts.NoAccountWithRoom) and not move_failed:
        entries = moves.read_moves()
        closed = {entry["move_id"] for entry in entries if entry["kind"] == "room again"}
        if not any(entry["tool"] == "codex" and entry["subject"] == "workers" and entry["kind"] == "no room"
                   and entry["move_id"] not in closed for entry in entries):
            moves.append_move(moves.NoRoomMove(kind="no room", at=stamp, tool="codex", subject="workers",
                move_id=uuid.uuid4().hex, earliest_reset=chosen.earliest_reset.at.isoformat()
                if isinstance(chosen.earliest_reset, accounts.EarliestReset) else ""))
    candidates = [reset]
    if isinstance(chosen, accounts.NoAccountWithRoom) and isinstance(chosen.earliest_reset, accounts.EarliestReset):
        candidates.append(chosen.earliest_reset.at)
    for reason in chosen.reasons:
        for window in (reason.weekly, reason.five_hour):
            if isinstance(window, accounts.ReadingWindow) and isinstance(window.reset, accounts.KnownReset) and window.reset.at > now:
                candidates.append(window.reset.at)
    until = min(candidates)
    _ = _start_no_worker_mode(state, codex_can_work(report, now, credits), chosen)
    return ZeroEpisodeNotice(id="quota.codex_workers_stay", values={"account": label, "wait_until": until.isoformat()})


@dataclass(frozen=True)
class WorkersWaitObservation:
    paused: bool
    weekly_reset: str
    now: datetime


def _workers_stay_outcome(wait_until: str, observation: WorkersWaitObservation, *,
                         workers_queued: bool) -> str:
    if workers_queued:
        return QUEUED_WORKERS_OUTCOME
    if observation.paused:
        return "Codex workers are paused."
    try:
        reset = datetime.fromisoformat(wait_until)
        if reset.tzinfo is not None and reset > observation.now:
            return f"workers wait for Codex capacity until {reset_display(refusals.KnownReset(reset))}"
    except ValueError:
        pass
    return "workers wait for Codex capacity"


def _paid_credits_notice(label: str, report: Report,
                         chosen: accounts.PickedAccount | accounts.NoAccountWithRoom,
                         reset: datetime) -> ZeroEpisodeNotice:
    from scripts.accounts import accounts

    next_reset = (min(reset, chosen.earliest_reset.at)
                  if isinstance(chosen, accounts.NoAccountWithRoom)
                  and isinstance(chosen.earliest_reset, accounts.EarliestReset) else reset)
    try:
        balance = float(report.credit_balance or "")
        credits_left = f"{balance:,.0f}" if math.isfinite(balance) and balance >= 0 else "unknown"
    except ValueError:
        credits_left = "unlimited" if report.credit_balance == "unlimited" else "unknown"
    return ZeroEpisodeNotice(id="quota.paid_credits", values={
        "sender": "quota_alert", "account": label, "machine": remote.local_machine(), "credits": credits_left,
        "refill": reset_display(refusals.KnownReset(reset)),
        "next_reset": reset_display(refusals.KnownReset(next_reset)),
    })


def _credits_forecast_notice(label: str, reading: CodexHomeReading, now: datetime) -> ZeroEpisodeNotice:
    balance_text = reading.report.credit_balance
    try:
        balance = float(balance_text or "")
    except ValueError:
        balance = math.nan
    current = (run_out.UnlimitedCreditBalance() if balance_text == "unlimited" else
               run_out.CreditReading(reading.observed_at, balance) if math.isfinite(balance) and balance >= 0 else
               run_out.CreditBalanceUnavailable())
    observed = run_out.read_credit_readings(run_out.READINGS_LOG).get(note_file.canonical_label(label), [])
    lookback = timedelta(minutes=conf.read("accounts").whole("rate.lookback_minutes"))
    empty = run_out.credit_forecast(observed, current, now, lookback=lookback).empty
    horizon = "run-out unknown"
    if empty is run_out.RunOutWithoutTime.UNLIMITED_CREDITS:
        horizon = "have no limit"
        forecast = "Paid credits have no limit."
    elif empty is run_out.RunOutWithoutTime.NO_CREDIT_BALANCE:
        forecast = "No credit balance; the run-out time is unknown."
    elif empty is run_out.RunOutWithoutTime.CREDITS_EMPTY:
        horizon = "credits empty"
        forecast = "The paid credits are used up."
    elif isinstance(empty, run_out.RunOutAt):
        until = empty.at.astimezone(user_zone())
        time = until.strftime("%a %H:%M")
        horizon = f"until {time} {until:%Z}"
        forecast = f"{balance:,.0f} credits left; they run out about {time}."
    else:
        forecast = f"{balance:,.0f} credits left; the run-out time is unknown."
        if empty is run_out.RunOutWithoutTime.NO_USAGE_RATE and isinstance(current, run_out.CreditReading):
            usage = run_out.credits_used({label: [*observed, current]}, label,
                                         since=now - timedelta(hours=1), until=now)
            if isinstance(usage, run_out.CreditsUsed) and usage.used == 0:
                horizon = "use is zero"
                forecast = f"{balance:,.0f} credits left; none used in the last hour."
    return ZeroEpisodeNotice(id="quota.codex_credits_forecast", values={"account": label, "horizon": horizon, "forecast": forecast, "destination": ""})


def _current_notice(label: str, notice: ZeroEpisodeNotice, credit_accounts: frozenset[str],
                    *, observation: WorkersWaitObservation, workers_queued: bool = False) -> ZeroEpisodeNotice:
    """Copy pending facts for rendering; never persist the queued advice overlay."""
    values = dict(notice["values"])
    if "file" in values:
        values["file"] = note_file.note_name(label)
    if notice["id"] in ("quota.codex_workers_stay", "quota.codex_refused"):
        outcome = _workers_stay_outcome(values.get("wait_until", observation.weekly_reset), observation,
                                        workers_queued=workers_queued)
        return ZeroEpisodeNotice(id="quota.codex_workers_stay", values={"account": label, "outcome": outcome})
    if notice["id"] == "quota.paid_credits":
        from scripts.notify.push_catalog import remaining_credit_accounts

        values["credit_accounts"] = remaining_credit_accounts(label, credit_accounts)
        if workers_queued:
            del values["next_reset"]
            return ZeroEpisodeNotice(id="quota.paid_credits_queued", values=values)
    if workers_queued and notice["id"] == "quota.codex_credits_forecast":
        values["destination"] = "When credits run out, workers wait for the account move you queued."
    elif notice["id"] == "quota.codex_credits_forecast":
        values["destination"] = ("" if values["horizon"] == "have no limit" else
                                 _credits_destination(_zero_destination(label, observation.now), observation.now,
                                                      source_reset=observation.weekly_reset))
    return ZeroEpisodeNotice(id=notice["id"], values=values)


def _codex_zero_alert(config: Config, readings: CodexAlertPassReadings, clock: Callable[[], datetime]) -> list[str]:
    from scripts.notify.push_texts import render

    del config

    identity = readings.selected_account
    pushes: list[tuple[QuotaNote, Literal["phone", "forecast_phone"], str]] = []
    log: list[str] = []
    with _weekly_zero_state(readings, clock) as (state, credit_accounts):
        now = clock()
        selected = _selected_codex_reading(readings, now)
        report = selected.report
        stamp = now.isoformat(timespec="seconds")
        reset = report.weekly_reset
        at_zero = (not report.problem and not report.quota_problem and report.weekly_remaining == 0
                   and reset is not None and reset.tzinfo is not None and reset > now)
        workers_queued = workers_entry_pending()
        episodes = state.setdefault("codex_zero", {})
        for label, episode in list(episodes.items()):
            if (datetime.fromisoformat(episode["weekly_reset"]) <= now
                    or isinstance(identity, agent_accounts.KnownCodexAccount) and (identity.label != label
                        or not report.problem and not report.quota_problem and report.weekly_remaining is not None
                        and report.weekly_remaining > 0)):
                del episodes[label]
        if not isinstance(identity, agent_accounts.KnownCodexAccount):
            return log
        label = identity.label
        if at_zero and label in state["episodes"]:
            state["episodes"][label]["reached_zero"] = True
        existing_episode = label in episodes
        if not existing_episode and not at_zero:
            return log
        setting = agent_accounts.CreditsOn() if label in credit_accounts else agent_accounts.CreditsOff()

        def current_notice(notice: ZeroEpisodeNotice, *, queued: bool = False) -> ZeroEpisodeNotice:
            observation = WorkersWaitObservation(state.get("no_worker_mode", False), episodes[label]["weekly_reset"], now)
            return _current_notice(label, notice, credit_accounts, workers_queued=queued, observation=observation)

        if not existing_episode:
            assert reset is not None
            notice = _zero_open_notice(label, report, setting, now, state=state,
                                      workers_queued=workers_queued)
            if isinstance(notice, WorkersMovedWithoutNotice):
                return log
            episodes[label] = CodexZeroEpisode(since=stamp, weekly_reset=reset.isoformat(),
                credits="off" if isinstance(setting, agent_accounts.CreditsOff) else "on",
                phone="due", forecast_at=stamp, notice=notice)
            if isinstance(setting, agent_accounts.CreditsOff) and workers_queued:
                episodes[label]["credits_off_fallback"] = "waiting_for_next_entry"
            current = current_notice(notice, queued=workers_queued)
            rendered = render(current["id"], **current["values"])
            log.append(f"quota zero {label}: {rendered.title}" + (f"\n{rendered.body}" if rendered.body else ""))
        episode = episodes[label]
        if (at_zero and existing_episode
                and isinstance(setting, agent_accounts.CreditsOn) and not workers_queued):
            reconsidered = _zero_open_notice(label, report, setting, now, state=state,
                                            workers_queued=False)
            if isinstance(reconsidered, WorkersMovedWithoutNotice):
                del episodes[label]
                return log
        if isinstance(setting, agent_accounts.CreditsOn) and episode["credits"] == "off":
            episode["credits"] = "on"
            _ = episode.pop("credits_off_fallback", None)
        if (at_zero and isinstance(setting, agent_accounts.CreditsOff)
                and (episode["credits"] == "on"
                     or episode.get("credits_off_fallback") == "waiting_for_next_entry" and not workers_queued)):
            changed = _zero_open_notice(label, report, setting, now, state=state,
                                       workers_queued=workers_queued)
            assert not isinstance(changed, WorkersMovedWithoutNotice)
            episode["credits"] = "off"
            if workers_queued:
                episode["credits_off_fallback"] = "waiting_for_next_entry"
            else:
                _ = episode.pop("credits_off_fallback", None)
            episode["forecast_at"] = stamp
            _ = episode.pop("forecast_phone", None)
            _ = episode.pop("forecast_notice", None)
            if episode["phone"] == "due":
                episode["notice"] = changed
            changed = current_notice(changed, queued=workers_queued)
            result = render(changed["id"], **changed["values"])
            log.append(f"quota credits off {label}: {result.posted_body or result.posted_title}")

        # Old opening notices used values that the current templates do not accept.
        if episode["notice"]["id"] not in ("quota.paid_credits", "quota.codex_workers_moved", "quota.codex_workers_stay",
                                           "quota.codex_refused"):
            episode["notice"] = _paid_credits_notice(label, report,
                _zero_destination(label, now, prefer_weekly_room=True, included_only=True),
                report.weekly_reset or datetime.fromisoformat(episode["weekly_reset"]))
        if episode["phone"] == "due":
            notice = current_notice(episode["notice"], queued=workers_queued)
            rendered = render(notice["id"], **notice["values"])
            if existing_episode and notice["id"] == "quota.codex_workers_stay":
                log.append(f"quota zero {label}: {rendered.title}")
            pushes.append((QuotaNote(label, rendered), "phone", episode["since"]))
        fresh_forecast: ZeroEpisodeNotice | None = None
        if (at_zero and isinstance(selected, CodexHomeReading) and episode["credits"] == "on"
                and now - datetime.fromisoformat(episode["forecast_at"]) >= timedelta(hours=1)):
            notice = _credits_forecast_notice(label, selected, now)
            current = current_notice(notice, queued=workers_queued)
            rendered = render(current["id"], **current["values"])
            forecast_log = f"quota credits forecast {label}: {rendered.title}\n{rendered.body}"
            if current["values"]["destination"]:
                forecast_log += f"\n{current['values']['destination']}"
            log.append(forecast_log)
            episode["forecast_at"] = stamp
            if "forecast_phone" not in episode:
                episode["forecast_phone"] = "due"
                episode["forecast_notice"] = notice
                fresh_forecast = current
        if episode.get("forecast_phone") == "due" and "forecast_notice" in episode:
            notice = fresh_forecast if fresh_forecast is not None else current_notice(
                episode["forecast_notice"], queued=workers_queued)
            rendered = render(notice["id"], **notice["values"])
            if fresh_forecast is None and notice["values"]["destination"]:
                log.append(f"quota credits forecast {label}: {notice['values']['destination']}")
            pushes.append((QuotaNote(label, rendered), "forecast_phone", episode["since"]))
    for push, field, since in pushes:
        delivery = tell_user(push.rendered)
        with state_file() as state:
            episode = state.get("codex_zero", {}).get(push.name)
            if (isinstance(delivery, PushSent) and episode is not None
                    and episode["since"] == since and episode.get(field) == "due"):
                episode[field] = stamp
        log.append(f"quota {field} {push.name} -> user: {_push_outcome(delivery)}")
    return log


@dataclass(frozen=True)
class ClaudeExpiryThreshold:
    percent: int


class NoClaudeExpiryThreshold(Enum):
    UNAVAILABLE = "no usable expiry threshold"


def _claude_expiry_threshold() -> ClaudeExpiryThreshold | NoClaudeExpiryThreshold:
    settings = conf.read("showrunners")
    key = "claude_expiry.alert_percent"
    if isinstance(settings.settings, dict) and settings.effective_key(key) not in settings.settings:
        return NoClaudeExpiryThreshold.UNAVAILABLE
    try:
        percent = settings.whole(key)
        if not 1 <= percent <= 100:
            raise ValueError("expiry percent must be between 1 and 100")
    except ValueError as error:
        print(f"quota-alert: Claude expiry threshold unavailable: {error}", file=sys.stderr)
        return NoClaudeExpiryThreshold.UNAVAILABLE
    return ClaudeExpiryThreshold(percent)


WEEKLY_EMPTY_FORMAT = "%a %m-%d %H:%M %Z"
MIN_NEW_WEEKLY_RESET_SHIFT = run_out.WEEK / 2


@dataclass(frozen=True)
class WeeklyForecast:
    used_per_hour: float
    empty_at: datetime | None
    lasts_to_deadline: bool


def weekly_forecast(readings: list[run_out.Reading], now: datetime,
                    reset: datetime | None, *, current: run_out.Reading) -> WeeklyForecast | None:
    """Estimate weekly use from valid spans in the lookback."""
    if not now - run_out.MAX_GAP <= current.at <= now or not 0 <= current.used_percent < 100:
        return None
    latest = next((reading for reading in reversed(readings) if reading.at <= current.at), None)
    if latest is None or now - latest.at > run_out.MAX_GAP:
        return None
    if reset is not None and (reset <= now or current.at < reset - run_out.WEEK):
        return None
    readings = [reading for reading in readings if reading.at < current.at] + [current]
    rate = run_out.hourly_usage_rate(readings, now)
    if isinstance(rate, run_out.NoUsageRate):
        return None
    hours = (100 - current.used_percent) / rate.points_per_hour
    empty_at = None
    lasts_to_deadline = reset is not None and hours >= (reset - now).total_seconds() / 3600
    if reset is not None and not lasts_to_deadline:
        empty_at = now + timedelta(hours=hours)
    return WeeklyForecast(rate.points_per_hour, empty_at, lasts_to_deadline)


def _expiry_current_reading(note: AgentNote, readings: list[run_out.Reading],
                            now: datetime, left: float) -> run_out.Reading | None:
    observed = reset_time(note.get("weekly_usage_checked_at"))
    if isinstance(observed, note_file.InvalidReset):
        return None
    cutoff = observed.value if isinstance(observed, note_file.KnownReset) else now
    latest = next((reading for reading in reversed(readings) if reading.at <= cutoff), None)
    # The log retains more precision than the note for the same observation.
    if (latest is not None and (isinstance(observed, note_file.NoResetKnown) or latest.at == cutoff)
            and math.isclose(left, 100 - latest.used_percent, rel_tol=5e-6)):
        return latest
    if isinstance(observed, note_file.KnownReset):
        return run_out.Reading(observed.value, 100 - left)
    return None


@dataclass(frozen=True)
class ClaudeWeeklyExpiry:
    """The forecast that the weekly quota of an account ends before its reset."""

    empty_at: datetime
    reset: datetime


def _claude_weekly_expiry(note: AgentNote, readings: list[run_out.Reading],
                          now: datetime, threshold: ClaudeExpiryThreshold) -> ClaudeWeeklyExpiry | None:
    left, reset = note_file.remaining(note), reset_time(note.get("resets"))
    if (not note_file.in_use(note) or not isinstance(reset, note_file.KnownReset) or reset.value <= now
            or left is None or not 0 < left <= 100):
        return None
    current = _expiry_current_reading(note, readings, now, left)
    if current is None or current.used_percent < 100 - threshold.percent:
        return None
    forecast = weekly_forecast(readings, now, reset.value, current=current)
    if forecast is None or forecast.empty_at is None:
        return None
    return ClaudeWeeklyExpiry(forecast.empty_at, reset.value)


def _send_claude_expiry(note: AgentNote, readings: list[run_out.Reading],
                        now: datetime, threshold: ClaudeExpiryThreshold) -> list[str]:
    """Tell the user about the groups that select this account now and have no queued move off it.

    A group with a move that runs selects the new account already, but the note can keep its role until the next notes pass.
    A blocked move, or an entry that can be a used one, goes to alert 82.
    """
    from scripts.accounts import accounts
    from scripts.notify.push_texts import render

    expiry = _claude_weekly_expiry(note, readings, now, threshold)
    if expiry is None:
        return []
    label = note.label
    try:
        without_exit = queued_move_coverage(note, now).without_exit
    except (role_map.RoleMapUnavailable, registry_rows.ObsoleteRoleSection) as error:
        return [f"quota Claude expiry {label}: {error}"]
    except (next_moves.NextMoveError, UnicodeError):
        return []
    if not without_exit or silence.active() or not alert_allowed("quota.claude_expiry"):
        return []
    zone = user_zone()
    empty_at = expiry.empty_at.astimezone(zone)
    local_now = now.astimezone(zone)
    # Use the preceding date for future forecasts to keep the weekday and time.
    reference = empty_at - timedelta(days=1) if empty_at.date() > local_now.date() else local_now
    display = accounts.compact_account_time(empty_at, zone, reference)
    push = render("quota.claude_expiry", account=label, roles=without_exit, empty_at=display)
    lock_path = STATE.with_name(f".{STATE.name}.claude-expiry-{label}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(lock_path, wait=False) as held:
        if held is file_lock.LockResult.BUSY:
            return []
        with state_file() as state:
            attempts = state.setdefault("claude_expiry", {})
            previous = attempts.get(label)
            if previous is not None:
                previous_reset = reset_time(previous["weekly_reset"])
                if (isinstance(previous_reset, note_file.KnownReset)
                        and expiry.reset - previous_reset.value < MIN_NEW_WEEKLY_RESET_SHIFT):
                    return []
            attempt = ClaudeExpiryAttempt(weekly_reset=expiry.reset.isoformat(),
                                          attempted_at=datetime.now(timezone.utc).isoformat())
            attempts[label] = attempt
        delivery = tell_user(push)
        if isinstance(delivery, PushFailed):
            with state_file() as state:
                attempts = state.get("claude_expiry", {})
                if attempts.get(label) == attempt:
                    if previous is None:
                        del attempts[label]
                    else:
                        attempts[label] = previous
    return [f"quota Claude expiry {label} -> user: {_push_outcome(delivery)}"]


def _token_retry_due(attempt: TokenExpiryAttempt, now: datetime) -> bool:
    last = reset_time(attempt["attempted_at"])
    return not attempt["delivered"] and (not isinstance(last, note_file.KnownReset) or now >= last.value + timedelta(days=1))


def _deliver_token_attempt(push: RenderedPush, attempt: TokenExpiryAttempt, *, expiry_slot: str) -> list[str]:
    delivery = tell_user(push)
    if not isinstance(delivery, PushUnconfirmed):
        with state_file() as state:
            alerts = state.get("token_expiry_alerts", {})
            current = alerts.get(expiry_slot)
            if current is not None and current == attempt:
                if isinstance(delivery, PushSent):
                    current["delivered"] = True
                else:
                    del alerts[expiry_slot]
    return [f"{push.id} -> user: {_push_outcome(delivery)}"]


def _send_token_expiry(push: RenderedPush, slot: str, event: str, now: datetime) -> list[str]:
    with state_file() as state:
        alerts = state.setdefault("token_expiry_alerts", {})
        previous = alerts.get(slot)
        if previous is not None and previous["event"] == event and not _token_retry_due(previous, now):
            return []
        attempt = TokenExpiryAttempt(event=event, attempted_at=now.isoformat(), delivered=False)
        alerts[slot] = attempt
    return _deliver_token_attempt(push, attempt, expiry_slot=slot)


def token_alerts(now: datetime) -> list[str]:
    from scripts.notify.push_texts import render

    if not _claude_quota_sender() or silence.active():
        return []
    settings = conf.read("showrunners")
    keys = settings.settings if isinstance(settings.settings, dict) else ()
    configured = token_expiry.configured_tokens(keys, settings.values)
    tokens = [(token, token.ends.day.isoformat()) for token in configured
              if isinstance(token.ends, token_expiry.CalendarEnd)]
    missing = ", ".join(token.source for token in configured if isinstance(token.ends, token_expiry.EndUnavailable))
    log: list[str] = []
    zone = user_zone()
    if missing:
        log.append(f"quota-alert: anomaly: token end dates unavailable: {missing}")
    if not tokens:
        return log
    try:
        leads = token_expiry.expiry_days(settings.values("token_expiry.lead_days").get("token_expiry.lead_days", ""))
    except (OSError, ValueError):
        return [*log, "quota-alert: token expiry days unavailable"]
    for token, event in tokens:
        lead = token.expiry_lead(now, zone, leads)
        end_date = token.end_date()
        if lead is not None and end_date is not None:
            push = render(token_expiry.EXPIRY_ALERT_ID, token=token.name, date=end_date.isoformat())
            log += _send_token_expiry(push, f"{token.key}/{lead}", event, now)
    return log


def _alert_for_saved_readings(notes: list[AgentNote], now: datetime, selection: ClaudeAccountsInUse,
                              codex_readings: CodexAlertPassReadings, clock: Callable[[], datetime]) -> list[str]:
    config = load_config()
    threshold = config["threshold_percent"]
    pushes: list[UserPush] = []
    workers_pass = _workers_next_move_pass(codex_readings, now)
    workers_history = workers_pass.history
    codex_readings = workers_pass.readings
    log = _codex_zero_alert(config, codex_readings, clock)
    log += enforce_claude_credit_use(notes, selection, clock=clock)
    if _claude_quota_sender() and not quota_test_role():
        renew_logins = cast(Callable[[], None], import_module("scripts.whoami.agent_notes").renew_logins)
        renew_logins()
        # The probe can save a reading after the pass starts.
        now = max(now, clock())
    stamp = now.isoformat(timespec="seconds")
    with state_file() as state:
        episodes = state["episodes"]
        _end_history_faults(state)
        _ = close_recovered(state, notes, threshold, selection, now, codex_readings)
        codex_readings = _recover_workers(state, now, codex_readings, journal=workers_pass.journal)
        for note in [*low([note for note in notes if note.tool != "codex"], threshold, now=now),
                     *_low_codex_notes(notes, threshold, codex_readings, now)]:
            name = note.label
            if name not in episodes:
                episodes[name] = {"since": stamp, "push": "due", "last": {}}
                if note.tool == "codex":
                    reset = selected_codex_report(codex_readings, now).weekly_reset
                    if reset is not None:
                        episodes[name]["weekly_reset"] = reset.isoformat()
                elif note.tool == "claude":
                    reset = reset_time(note.get("resets"))
                    if isinstance(reset, note_file.KnownReset):
                        episodes[name]["weekly_reset"] = reset.value.isoformat()
            episode = episodes[name]
            if note.tool == "codex" and note_file.remaining(note) == 0:
                episode["reached_zero"] = True
            if episode.get("push") == "due":
                push = (claude_next_move_push(note, now) if note.tool == "claude"
                        else codex_next_move_push(note, now, history=workers_history))
                if isinstance(push, UserPush):
                    pushes.append(push)
                else:
                    log.append(f"quota status {name}: {push.text}")
    expiry_threshold = _claude_expiry_threshold() if _claude_quota_sender() else NoClaudeExpiryThreshold.UNAVAILABLE
    with ThreadPoolExecutor() as pool:
        push_futures = [pool.submit(tell_user, push.rendered) for push in pushes]
        claude_notes = [note for note in notes if note.tool == "claude"]
        # Alert 82 is not a phone alert, so a silent phone does not hold it.
        ending = low(claude_notes, threshold, now=now)
        expiry_futures = []
        if isinstance(expiry_threshold, ClaudeExpiryThreshold):
            readings = run_out.read_readings(run_out.READINGS_LOG)
            ending += [note for note in claude_notes if note not in ending
                       and _claude_weekly_expiry(note, readings.get(note.label, []), now, expiry_threshold) is not None]
            if not silence.active():
                expiry_futures = [pool.submit(_send_claude_expiry, note, readings.get(note.label, []), now, expiry_threshold)
                                  for note in claude_notes]
        if ending and _claude_quota_sender():
            # One task checks both causes, so one entry gets one message.
            send_waiting_move_faults = cast(Callable[[Sequence[AgentNote], datetime], list[str]],
                                            import_module("scripts.accounts.refusal_watch").send_waiting_move_faults)
            expiry_futures.append(pool.submit(send_waiting_move_faults, ending, now))
        push_deliveries = [future.result() for future in push_futures]
    if pushes:
        with state_file() as state:
            for push, delivery in zip(pushes, push_deliveries):
                episode = state["episodes"].get(push.name)
                if isinstance(delivery, PushSent) and episode is not None and episode.get("push") == "due":
                    episode["push"] = stamp
                outcome = "sent" if isinstance(delivery, PushSent) else f"not delivered: {delivery.why}"
                log.append(f"quota push {push.name} -> user: {outcome}")
    for future in expiry_futures:
        log.extend(future.result())
    log.extend(token_alerts(now))
    return log


def _low_codex_notes(notes: list[AgentNote], threshold: float,
                     readings: CodexAlertPassReadings, now: datetime) -> list[AgentNote]:
    identity = readings.selected_account
    report = selected_codex_report(readings, now)
    if not isinstance(identity, agent_accounts.KnownCodexAccount) or report.problem:
        return []
    left, reset = report.weekly_remaining, report.weekly_reset
    if left is None or not math.isfinite(left) or not 0 <= left <= threshold or reset is None or reset.tzinfo is None or reset <= now:
        return []
    return [note for note in notes if note.tool == "codex"
            and (note.get("login") or "").casefold() == identity.login.casefold()]


@dataclass(frozen=True)
class WorkersTransitionDelivery:
    text: str


@dataclass(frozen=True)
class RefusedAt:
    at: datetime


@dataclass(frozen=True)
class RefusalTimeUnknown:
    """Use the alert pass's observation time when no refusal time was handed in."""


REFUSAL_TIME_UNKNOWN = RefusalTimeUnknown()


@dataclass(frozen=True)
class RefusalNoticeDelivery:
    lines: list[str]
    push: UserPush
    notice: KnownRefusalNotice


@dataclass(frozen=True)
class StoppedWorker:
    """A worker whose open pass the refusal stopped, and the director session to tell."""

    session_id: str
    worker: str


@dataclass(frozen=True)
class StoppedWorkerUnknown:
    """The refusal did not stop a worker with a known director."""


STOPPED_WORKER_UNKNOWN = StoppedWorkerUnknown()


@dataclass(frozen=True)
class WorkersMoved:
    account: str


@dataclass(frozen=True)
class WorkersWaitForReset:
    reset: str


@dataclass(frozen=True)
class NoWorkerModeStarted:
    """No account had room, so this host turned on no-worker mode."""


@dataclass(frozen=True)
class RefusalOutcomeUnknown:
    """The route did not decide where the workers go."""


RefusalOutcome = WorkersMoved | WorkersWaitForReset | NoWorkerModeStarted | RefusalOutcomeUnknown
REFUSAL_OUTCOME_UNKNOWN = RefusalOutcomeUnknown()
NO_WORKER_MODE_STARTED = NoWorkerModeStarted()


def _earlier_future_reset(source: refusals.KnownReset | refusals.NoResetKnown,
                          spare: accounts.EarliestReset | refusals.NoResetKnown,
                          now: datetime) -> refusals.KnownReset | refusals.NoResetKnown:
    from scripts.accounts import accounts

    if (isinstance(spare, accounts.EarliestReset) and spare.at > now
            and (not isinstance(source, refusals.KnownReset) or spare.at < source.at)):
        return refusals.KnownReset(spare.at)
    return source


@dataclass(frozen=True)
class NoRefusalPushRequired:
    """This refusal needs no new phone alert."""


@dataclass(frozen=True)
class RoutedRefusal:
    lines: list[str]
    outcome: RefusalOutcome
    phone: PushDelivery | NoRefusalPushRequired = NoRefusalPushRequired()


def stopped_worker_relay(worker: str, outcome: RefusalOutcome) -> str:
    """The director's notice for a worker whose pass a quota refusal stopped."""
    if isinstance(outcome, NoWorkerModeStarted):
        return (f"Codex refused worker {worker} for quota. No-worker mode started. "
                + "The stop of the Codex workers ends its pass as canceled. Do not rerun its assign command.")
    happened = (f"Workers moved to {outcome.account}, and the move resumes the pass. "
                if isinstance(outcome, WorkersMoved) else
                f"Workers wait for the reset at {outcome.reset}. " if isinstance(outcome, WorkersWaitForReset) else "")
    return f"Codex refused worker {worker} for quota. Its pass stays open. {happened}Do not rerun its assign command."


@dataclass(frozen=True)
class RefusalRecordedAndRouted:
    lines: list[str]


@dataclass(frozen=True)
class RefusalNotHandled:
    lines: list[str]


def blocked(notes: list[AgentNote], refusing_account: agent_accounts.RefusingCodexAccount,
            now: datetime | None = None, *,
            selection: CodexAlertPassReadings | ReadCurrentCodexReadings = READ_CURRENT_CODEX_READINGS,
            window: refusals.RefusalWindow = UNKNOWN_REFUSAL_WINDOW,
            refused_at: RefusedAt | RefusalTimeUnknown = REFUSAL_TIME_UNKNOWN,
            stopped: StoppedWorker | StoppedWorkerUnknown = STOPPED_WORKER_UNKNOWN,
            ) -> RefusalRecordedAndRouted | RefusalNotHandled:
    del notes
    test_role = quota_test_role()
    now = now or datetime.now(timezone.utc)
    readings = resolve_codex_readings(selection, now=now)
    routed = _route_refusal(refusing_account, now, readings=readings, window=window, refused_at=refused_at)
    lines = routed.lines
    if isinstance(stopped, StoppedWorker):
        key = (RelayOnceKey(f"quota-refusal:{stopped.worker}:{refused_at.at.astimezone(timezone.utc).isoformat()}")
               if test_role and isinstance(refused_at, RefusedAt) else None)
        error = relay(f"session:{stopped.session_id}", stopped_worker_relay(stopped.worker, routed.outcome), key)
        prefix = f"quota relay {stopped.worker} -> {stopped.session_id}: "
        if error and not (test_role and error.startswith("QUEUED:")):
            return RefusalNotHandled([f"{prefix}not delivered: {error}", *lines])
        lines = [f"{prefix}{error or 'sent'}", *lines]
    if isinstance(routed.phone, (PushFailed, PushUnconfirmed)):
        return RefusalNotHandled(lines)
    return RefusalRecordedAndRouted(lines)


def _route_refusal(refusing_account: agent_accounts.RefusingCodexAccount,
                   now: datetime, *, readings: CodexAlertPassReadings, window: refusals.RefusalWindow,
                   refused_at: RefusedAt | RefusalTimeUnknown) -> RoutedRefusal:
    """Record a provider refusal and apply the current quota policy."""
    from scripts.accounts import accounts

    refusal_time = refused_at.at if isinstance(refused_at, RefusedAt) else now
    _save_codex_readings(readings, now)
    _finish_workers_transitions(now)
    stamp = now.isoformat(timespec="seconds")
    outcome: RefusalOutcome = REFUSAL_OUTCOME_UNKNOWN
    home = str(refusing_account.home)
    if isinstance(refusing_account, agent_accounts.UnknownCodexAccount):
        with state_file() as state:
            notices = state.setdefault("refusal_notices", {})
            previous = notices.get(home)
            if previous is not None and previous["kind"] == "unknown":
                return RoutedRefusal([f"Codex refusal at {home}: unknown account already reported"], outcome)
            notices[home] = UnknownRefusalNotice(kind="unknown")
        text = (f"Codex refused work for quota at {home}; refusing account unknown: "
                + f"{refusing_account.reason}.")
        return RoutedRefusal([text], outcome)
    name = refusing_account.label
    reading = refusals.stored_reading("codex", refusing_account.login, now)
    window = _refusal_window(window, _reading_for_account(readings, refusing_account, now), refusal_time)
    window_name = refusals.window_name(window)
    journal_window = refusals.move_window(window)
    reset: refusals.KnownReset | refusals.NoResetKnown = refusals.NoResetKnown()
    if isinstance(reading, (refusals.FreshReading, refusals.StaleReading)):
        match window_name:
            case "weekly":
                held_window = reading.weekly
            case "five_hour":
                held_window = reading.five_hour
            case "weekly_fable" if isinstance(reading, refusals.FreshReading):
                held_window = reading.weekly_fable
            case _:
                held_window = refusals.NoWindow()
        if isinstance(held_window, refusals.ReadingWindow):
            reset = held_window.reset
    refusals.write_refusal(refusals.AccountRefusal("codex", refusing_account.login, window, reset, refusal_time))
    pending_head = workers_entry_pending()
    selected = readings.selected_account
    account_status = ("the outgoing account" if isinstance(selected, agent_accounts.KnownCodexAccount)
                      else "an account whose worker selection is unknown")
    transition_line = ""
    no_room = ""
    source_reset = reset
    if isinstance(reset, refusals.KnownReset) and reset.at <= now:
        source_reset = refusals.NoResetKnown()
    next_reset = source_reset
    with state_file() as state:
        workers = readings.workers
        owns_role = (not isinstance(workers, NoWorkersHome) and workers.home == refusing_account.home
                     and isinstance(selected, agent_accounts.KnownCodexAccount) and selected.home == workers.home
                     and selected.login.casefold() == refusing_account.login.casefold())
        if owns_role and not isinstance(workers, NoWorkersHome):
            try:
                mapped = role_map.read_role_map(fresh=True).workers
                owns_role = mapped == workers.label or (mapped == "default" and workers.home == Path.home() / ".codex")
            except role_map.RoleMapUnavailable:
                # The saved reading can outlive a move. Require current ownership before changing the workers role.
                owns_role = False
        if owns_role and not isinstance(workers, NoWorkersHome):
            readiness = codex_can_work(selected_codex_report(readings, now), now,
                                       agent_accounts.codex_credits_setting(workers.label))
            entries = moves.read_moves()
            if pending_head:
                spare = accounts.pick("codex", now, exclude=frozenset({workers.label}), keep=accounts.NoKeep())
                if isinstance(spare, accounts.NoAccountWithRoom):
                    next_reset = _earlier_future_reset(source_reset, spare.earliest_reset, now)
            if (isinstance(source_reset, refusals.KnownReset) and (pending_head
                    or window_name == "five_hour"
                    and timedelta(0) < source_reset.at - now < timedelta(minutes=20))):
                window_text = "5-hour" if window_name == "five_hour" else window_name
                outcome = WorkersWaitForReset(reset_display(next_reset))
                if any(entry["tool"] == "codex" and entry["subject"] == "workers" and entry["kind"] == "waited"
                       and entry["reset"] == source_reset.at.isoformat() for entry in entries):
                    return RoutedRefusal([f"workers already wait for {name}'s {window_text} reset"], outcome)
                move_id = uuid.uuid4().hex
                moves.append_move(moves.WaitedMove(kind="waited", at=stamp, tool="codex", subject="workers",
                    move_id=move_id, window=journal_window, reset=source_reset.at.isoformat()))
                transition_line = f"workers wait for {name}'s {window_text} reset at {reset_display(source_reset)}"
            elif pending_head:
                if isinstance(next_reset, refusals.KnownReset):
                    outcome = WorkersWaitForReset(reset_display(next_reset))
                return RoutedRefusal([f"workers wait for their queued move; {name} refusal recorded"], outcome)
            else:
                if isinstance(readiness, CodexWorkAvailable):
                    line = f"{name} refused work; its allowance or paid credits can still serve workers."
                    return RoutedRefusal([line], outcome)
                chosen = accounts.pick("codex", now, exclude=frozenset({workers.label}), keep=accounts.NoKeep())
                if isinstance(chosen, accounts.PickedAccount):
                    move_id = uuid.uuid4().hex
                    reason = f"{name} refused ({window_name} limit until {reset_display(reset)})"
                    request: moves.RequestedMove = {"kind": "requested", "scope": "group", "at": stamp, "tool": "codex",
                        "subject": "workers", "move_id": move_id, "from": workers.label, "to": chosen.label,
                        "why": reason, "window": journal_window}
                    if isinstance(reset, refusals.KnownReset):
                        request["reset"] = reset.at.isoformat()
                    moves.append_move(request)
                    try:
                        _swap_quota_workers(chosen.label, why=request["why"], cause=request.get("cause", "refusal"))
                    except (accounts.AccountsError, OSError) as error:
                        if not isinstance(error, accounts.WorkerMovesStartFailed):
                            moves.append_move(moves.FailedMove(kind="failed", at=stamp, tool="codex", subject="workers",
                                move_id=move_id, reason=str(error)))
                        no_room = f"workers could not move from {name} to {chosen.label}: {error}"
                    else:
                        transition_line = f"workers moved from {name} to {chosen.label}: {reason}"
                        outcome = WorkersMoved(chosen.label)
                else:
                    closed = {entry["move_id"] for entry in entries if entry["kind"] == "room again"}
                    pending = any(entry["tool"] == "codex" and entry["subject"] == "workers" and entry["kind"] == "no room"
                                  and entry["move_id"] not in closed for entry in entries)
                    if not pending:
                        moves.append_move(moves.NoRoomMove(kind="no room", at=stamp, tool="codex", subject="workers",
                            move_id=uuid.uuid4().hex, earliest_reset=chosen.earliest_reset.at.isoformat()
                            if isinstance(chosen.earliest_reset, accounts.EarliestReset) else ""))
                    no_room = accounts.no_room_line("codex", chosen)
                    next_reset = _earlier_future_reset(source_reset, chosen.earliest_reset, now)
                    if _start_no_worker_mode(state, readiness, chosen):
                        outcome = NO_WORKER_MODE_STARTED
        if pending_head and not transition_line:
            return RoutedRefusal([f"workers wait for their queued move; {name} refusal recorded"], outcome)
        if transition_line:
            delivery: WorkersTransitionDelivery | RefusalNoticeDelivery = WorkersTransitionDelivery(transition_line)
        else:
            notices = state.setdefault("refusal_notices", {})
            previous = notices.get(home)
            if previous is not None and previous["kind"] == "unknown":
                del notices[home]
                previous = None
            episode = state["episodes"].get(name)
            notice = (previous if previous is not None and previous["kind"] == "known"
                      and previous["login"].casefold() == refusing_account.login.casefold()
                      else KnownRefusalNotice(kind="known", login=refusing_account.login, label=name))
            notices[home] = notice
            if not owns_role:
                log = [f"{name} refused work for quota on {account_status}"]
                if "push" not in notice:
                    notice["push"] = stamp
                return RoutedRefusal(log, outcome)
            log = [no_room] if no_room else []
            status = "Codex workers are paused." if state.get("no_worker_mode", False) else "The affected work is waiting."
            if isinstance(next_reset, refusals.KnownReset) and next_reset.at > now:
                status += f" Earliest reset {reset_display(next_reset)}."
            log.append(f"{name} refused work for quota. {status}")
            if "push" in notice or episode is not None and "refusal_push" in episode:
                return RoutedRefusal(log, outcome)
            from scripts.notify.push_texts import render

            push = UserPush(name, render("quota.codex_refused", account=name, outcome=status))
            delivery = RefusalNoticeDelivery(log, push, notice)
    if isinstance(delivery, WorkersTransitionDelivery):
        return RoutedRefusal([delivery.text], outcome)
    log = delivery.lines
    push_delivery = tell_user(delivery.push.rendered)
    log.append(f"quota refusal {name} -> user: {_push_outcome(push_delivery)}")
    if not isinstance(push_delivery, PushSent):
        return RoutedRefusal(log, outcome, push_delivery)
    with state_file() as state:
        notices = state.setdefault("refusal_notices", {})
        delivery.notice["push"] = stamp
        notices[home] = delivery.notice
        if name in state["episodes"]:
            state["episodes"][name]["refusal_push"] = stamp
    return RoutedRefusal(log, outcome, push_delivery)


def refresh(notes: list[AgentNote], here: str | None, now: datetime | None = None, *,
            selection: ClaudeAccountsInUse | ReadCurrentClaudeSelection = READ_CURRENT_CLAUDE_SELECTION,
            codex_readings: CodexAlertPassReadings | ReadCurrentCodexReadings = READ_CURRENT_CODEX_READINGS) -> list[str]:
    """Refresh readings according to the current quota policy."""
    del here
    selection = _selection(selection)
    clock = _quota_clock(now)
    now = clock()
    codex_readings = resolve_codex_readings(codex_readings, now=now)
    _save_codex_readings(codex_readings, now)
    threshold = load_config()["threshold_percent"]
    with state_file(check_stop_due=False, announce_mode_change=False) as state:
        mode_before = state.get("no_worker_mode", False)
        closed = close_recovered(state, notes, threshold, selection, now, codex_readings)
        _ = _recover_workers(state, now, codex_readings)
        workers_back = mode_before and not state.get("no_worker_mode", False)
    lines = [f"{name}: alert closed" for name in closed]
    lines += [f"{note.label}: {percent(note)} left, resets {note.get('resets')}"
              for note in notes if note_file.in_use(note)]
    if not workers_back:
        return [*lines, "notes refreshed; nobody was told"]
    notice_started = _broadcast_worker_mode(False, stop_on_entry=False)
    return [*lines, "notes refreshed; workers-back notice sent" if notice_started else
            "notes refreshed; workers-back notice could not start"]


def current_session() -> str | None:
    """Return the current staff name of this process's Claude owner."""
    from scripts.production import staff

    pid = os.getppid()
    while pid > 1:
        try:
            identity = cast(dict[str, str], json.loads((SESSIONS / f"{pid}.json").read_text(encoding="utf-8"))).get("sessionId", "")
            owner = staff.snapshot().by_current_session(identity)
            return owner.name if owner is not None else None
        except (OSError, ValueError):
            pass
        found = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, check=False)
        try:
            pid = int(found.stdout.strip())
        except ValueError:
            return None
    return None


class ConsoleMoveArguments(argparse.Namespace):
    log: Path = Path()
    label: str = ""


@role_map.role_map_command
def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    command = parser.add_subparsers(required=True).add_parser("console-group-move")
    _ = command.add_argument("--log", type=Path, required=True)
    _ = command.add_argument("--requester", default="", help=argparse.SUPPRESS)
    _ = command.add_argument("group", choices=("workers",))
    _ = command.add_argument("label")
    options = parser.parse_args(argv, namespace=ConsoleMoveArguments())
    label = note_file.canonical_label(options.label)
    with (options.log.open("a", encoding="utf-8") as output,
          redirect_stdout(output), redirect_stderr(output)):
        try:
            move_workers_now(label, initiator=moves.WORKERS_MOVE_BY_CONSOLE)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(error, file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
