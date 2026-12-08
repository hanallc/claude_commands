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
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone, tzinfo
from enum import Enum
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple, NotRequired, Protocol, TypedDict, Unpack, cast

from scripts.lib import operation_deadline, process_group
from scripts.production import codex_hard_stop, development_roles

from scripts.lib.process_failure import failure_detail
from scripts.lib.process_stop import ProcessLifetime
from scripts.message import send_result, send_budget, session_send
from scripts.agents import remote
from scripts.whoami import mac_fallback_token, note_file, token_expiry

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
WORKERS_MODELS_CHANGED = "The workers model configuration changed after the quota check."
WORKERS_DEFAULT_ACCOUNT_CHANGED = "The default Claude workers account changed or is unavailable after the quota check."
QUOTA_TEST_ROLE = "QUOTA_TEST_ROLE"


def workers_move_to_claude() -> bool:
    """Read the automatic Claude fallback setting for Codex workers."""
    try:
        return conf.read("accounts").value("codex_workers.move_to_claude", conf.on_off, default=False,
                                           host_override=conf.HostOverride.IGNORED)
    except conf.Unusable:
        return False


def quota_test_role() -> str:
    """Return the test role only when HOME and the quota state are private."""
    name = os.environ.get(QUOTA_TEST_ROLE, "")
    if not development_roles.is_test_role(name):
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
    return name


def _manual_family_selection() -> bool:
    return not workers_move_to_claude() or bool(quota_test_role())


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


def _refusal_blocks_return(held: Mapping[str, refusals.AccountRefusal], readings: CodexAlertPassReadings,
                           selected: agent_accounts.KnownCodexAccount, now: datetime) -> bool:
    """An unresolved refusal keeps work off the account until allowance returns or credits pay."""
    refusal = held.get(refusals.key("codex", selected.login))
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
# The session whose user is shown a switch on their next prompt.
OWNER = "natedev"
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
    # Why the editor refused the switch to Claude this Codex episode opened with.
    switch_failed: NotRequired[str]
    # Recipient -> UTC ISO time of the last attempt, delivered or not.
    last: dict[str, str]


@dataclass(frozen=True)
class NoCodexQuotaFallback:
    """No assignments are owed back to Codex."""


@dataclass(frozen=True)
class NoFallbackHold:
    """Ordinary refusal recovery follows account readiness immediately."""


@dataclass(frozen=True)
class CreditsOffHold:
    """Keep future work on Claude until a known refill or explicit account change."""
    until: datetime


@dataclass(frozen=True)
class ScheduledMoveHold:
    """A requested Claude route lasts until this source account's weekly reset."""
    until: datetime

    def __post_init__(self) -> None:
        if self.until.utcoffset() is None:
            raise ValueError("scheduled hold needs a zone")


NO_FALLBACK_HOLD = NoFallbackHold()
DEFAULT_CLAUDE_ACCOUNT = next_moves.DefaultClaudeAccount()


@dataclass(frozen=True)
class AccountCodexQuotaFallback:
    owner: agent_accounts.KnownCodexAccount
    at: str
    moved: tuple[str, ...]
    hold: CreditsOffHold | ScheduledMoveHold | NoFallbackHold = NO_FALLBACK_HOLD
    claude_account: next_moves.ClaudeWorkersTarget | next_moves.DefaultClaudeAccount = DEFAULT_CLAUDE_ACCOUNT


@dataclass(frozen=True)
class PendingClaudeSwitch:
    """Assignments selected for a switch whose registry outcome is not yet saved."""

    owner: agent_accounts.KnownCodexAccount
    at: str
    assignment_keys: tuple[str, ...]
    hold: CreditsOffHold | ScheduledMoveHold | NoFallbackHold
    claude_account: next_moves.ClaudeWorkersTarget | next_moves.DefaultClaudeAccount
    cause: Literal["credits off", "refusal", "auto"]
    why: str
    description: str


@dataclass(frozen=True)
class UnknownOwnerCodexQuotaFallback:
    """A fallback saved before its refusing account was recorded."""

    at: str
    moved: tuple[str, ...]


CodexQuotaFallback = NoCodexQuotaFallback | AccountCodexQuotaFallback | UnknownOwnerCodexQuotaFallback
NO_CODEX_QUOTA_FALLBACK = NoCodexQuotaFallback()


class KnownRefusalNotice(TypedDict):
    kind: Literal["known"]
    login: str
    label: str
    push: NotRequired[str]
    switch_failed: NotRequired[str]
    failure_pushes: NotRequired[list[str]]


class UnknownRefusalNotice(TypedDict):
    kind: Literal["unknown"]


RefusalNotice = KnownRefusalNotice | UnknownRefusalNotice


class RestorationNoticeIdentity(TypedDict):
    fallback_at: str
    kind: Literal["routed back", "routing not restored"]


@dataclass(frozen=True)
class RestorationOutcomeOwed:
    """A finished restore whose journal row and OWNER notice are not yet saved."""

    routing: moves.RoutedBack | moves.RoutingNotRestored
    notice: str


class StoredRestorationOutcome(TypedDict):
    routing: moves.RoutedBack | moves.RoutingNotRestored
    notice: str


class ZeroEpisodeNotice(TypedDict):
    id: str
    values: dict[str, str]


type LegacyFamilyChange = Literal[
    "switch", "pending_switch", "pending_routing", "restoration_owed", "restoration_notice", "unseen", "scheduled",
]


class ClosedFamilyChange(TypedDict):
    kind: LegacyFamilyChange
    identity: str
    disposition: Literal["closed under manual family selection"]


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


class TokenDeliveryAttempt(TypedDict):
    attempted_at: str
    delivered: bool


class TokenExpiryAttempt(TokenDeliveryAttempt):
    event: str


class PreviousMacTokenLoginClaim(TypedDict):
    made: str
    failure: str


class MacTokenLoginClaim(PreviousMacTokenLoginClaim, TokenDeliveryAttempt):
    pass


class State(TypedDict):
    closed_family_changes: NotRequired[dict[str, ClosedFamilyChange]]
    workers_recovery_due: NotRequired[Literal[True]]
    # Account label ("codex1") -> its open episode.
    episodes: dict[str, Episode]
    claude_expiry: NotRequired[dict[str, ClaudeExpiryAttempt]]
    token_expiry_alerts: NotRequired[dict[str, TokenExpiryAttempt]]
    mac_token_login_claim: NotRequired[MacTokenLoginClaim]
    codex_zero: NotRequired[dict[str, CodexZeroEpisode]]
    refusal_notices: NotRequired[dict[str, RefusalNotice]]
    fallback: CodexQuotaFallback
    pending_switch: NotRequired[PendingClaudeSwitch]
    restoration_owed: NotRequired[RestorationOutcomeOwed]
    restoration_notice: NotRequired[RestorationNoticeIdentity]
    # One line per switch or switch-back the user has not been shown in OWNER.
    unseen: NotRequired[list[str]]
    pending_routing: NotRequired[moves.RoutedToClaude]
    pending_move_failures: NotRequired[list[moves.FailedMove]]
    workers_move_notices: NotRequired[dict[str, str]]
    no_worker_mode: NotRequired[bool]
    # When the last no-worker mode stop of Codex workers started, in ISO 8601.
    no_worker_stop_at: NotRequired[str]
    weekly_zero_stop_cleanups: NotRequired[dict[str, WeeklyZeroStopCleanup]]
    weekly_zero_stop_reports: NotRequired[dict[str, dict[str, SavedCleanupNotice]]]
    weekly_zero_stop_accounts: NotRequired[dict[str, WeeklyZeroStopAccount]]


class StoredFallback(TypedDict):
    at: str
    moved: list[str]
    owner: NotRequired[agent_accounts.StoredCodexAccount]
    credits_off_until: NotRequired[str]
    scheduled_move_until: NotRequired[str]
    claude_account: NotRequired[str]


class StoredState(TypedDict):
    closed_family_changes: NotRequired[dict[str, ClosedFamilyChange]]
    workers_recovery_due: NotRequired[Literal[True]]
    episodes: dict[str, Episode]
    claude_expiry: NotRequired[dict[str, ClaudeExpiryAttempt | PreviousClaudeExpiryDelivery]]
    token_expiry_alerts: NotRequired[dict[str, TokenExpiryAttempt]]
    mac_token_alerts: NotRequired[dict[str, TokenExpiryAttempt]]
    mac_token_login_claim: NotRequired[MacTokenLoginClaim | PreviousMacTokenLoginClaim]
    codex_zero: NotRequired[dict[str, CodexZeroEpisode]]
    refusal_notices: NotRequired[dict[str, RefusalNotice]]
    switch: NotRequired[StoredFallback]
    pending_switch: NotRequired[StoredPendingClaudeSwitch]
    restoration_owed: NotRequired[StoredRestorationOutcome]
    restoration_notice: NotRequired[RestorationNoticeIdentity]
    unseen: NotRequired[list[str]]
    pending_routing: NotRequired[moves.RoutedToClaude]
    pending_move_failures: NotRequired[list[moves.FailedMove]]
    workers_move_notices: NotRequired[dict[str, str]]
    no_worker_mode: NotRequired[bool]
    # When the last no-worker mode stop of Codex workers started, in ISO 8601.
    no_worker_stop_at: NotRequired[str]
    weekly_zero_stop_cleanups: NotRequired[dict[str, WeeklyZeroStopCleanup]]
    weekly_zero_stop_reports: NotRequired[dict[str, dict[str, SavedCleanupNotice]]]
    weekly_zero_stop_accounts: NotRequired[dict[str, WeeklyZeroStopAccount]]


class StoredPendingClaudeSwitch(TypedDict):
    switch: StoredFallback
    cause: Literal["credits off", "refusal", "auto"]
    why: str
    description: NotRequired[str]


def _read_fallback(value: object) -> CodexQuotaFallback:
    if not isinstance(value, dict):
        return NoCodexQuotaFallback()
    record = cast(dict[str, object], value)
    at, moved = record.get("at"), record.get("moved")
    if not isinstance(at, str) or not isinstance(moved, list):
        return NoCodexQuotaFallback()
    entries = tuple(item for item in cast(list[object], moved) if isinstance(item, str))
    owner = record.get("owner")
    if isinstance(owner, dict):
        fields = cast(dict[str, object], owner)
        home, login, label = fields.get("home"), fields.get("login"), fields.get("label")
        if isinstance(home, str) and isinstance(login, str) and isinstance(label, str):
            hold: CreditsOffHold | ScheduledMoveHold | NoFallbackHold = NO_FALLBACK_HOLD
            until = record.get("credits_off_until")
            if isinstance(until, str):
                parsed = datetime.fromisoformat(until)
                if parsed.tzinfo is not None:
                    hold = CreditsOffHold(parsed)
            scheduled = record.get("scheduled_move_until")
            if isinstance(scheduled, str):
                hold = ScheduledMoveHold(datetime.fromisoformat(scheduled))
            target = record.get("claude_account")
            destination = (next_moves.ClaudeWorkersTarget(target) if isinstance(target, str)
                           else next_moves.DefaultClaudeAccount())
            return AccountCodexQuotaFallback(agent_accounts.KnownCodexAccount(Path(home), login, note_file.canonical_label(label)), at, entries, hold, destination)
    return UnknownOwnerCodexQuotaFallback(at, entries)


def _stored_fallback(fallback: AccountCodexQuotaFallback | UnknownOwnerCodexQuotaFallback) -> StoredFallback:
    record = StoredFallback(at=fallback.at, moved=list(fallback.moved))
    if isinstance(fallback, AccountCodexQuotaFallback):
        if isinstance(fallback.claude_account, next_moves.ClaudeWorkersTarget):
            record["claude_account"] = fallback.claude_account.label
        if isinstance(fallback.hold, CreditsOffHold):
            record["credits_off_until"] = fallback.hold.until.isoformat()
        if isinstance(fallback.hold, ScheduledMoveHold):
            record["scheduled_move_until"] = fallback.hold.until.isoformat()
        record["owner"] = agent_accounts.StoredCodexAccount(home=str(fallback.owner.home),
            login=fallback.owner.login, label=fallback.owner.label)
    return record


def _close_family_change(state: State, kind: LegacyFamilyChange, identity: str) -> None:
    _ = state.setdefault("closed_family_changes", {}).setdefault(
        f"{kind}:{identity}", ClosedFamilyChange(kind=kind, identity=identity,
                                                  disposition="closed under manual family selection"))


def _close_saved_family_changes(state: State, saved: StoredState) -> bool:
    """Keep a receipt for each legacy state record and discard its pending action."""
    legacy: tuple[LegacyFamilyChange, ...] = (
        "switch", "pending_switch", "pending_routing", "restoration_owed", "restoration_notice", "unseen",
    )
    fields = cast(dict[str, object], cast(object, saved))
    changed = False
    for kind in legacy:
        if kind in fields:
            identity = hashlib.sha256(json.dumps(fields[kind], sort_keys=True).encode()).hexdigest()
            _close_family_change(state, kind, identity)
            changed = True
    fallback = saved.get("switch") or saved.get("pending_switch", {}).get("switch")
    if fallback and ("credits_off_until" in fallback
                     or any(episode["credits"] == "off" for episode in saved.get("codex_zero", {}).values())):
        state["workers_recovery_due"] = True
    for entry in (*saved.get("episodes", {}).values(), *saved.get("refusal_notices", {}).values()):
        notice = cast(dict[str, object], cast(object, entry))
        for key in ("switch_failed", "failure_pushes"):
            if key in notice:
                del notice[key]
                changed = True
    return changed


def _stored_state(state: State) -> StoredState:
    saved = StoredState(episodes=state["episodes"])
    if token_attempts := state.get("token_expiry_alerts"):
        saved["token_expiry_alerts"] = token_attempts
    if "mac_token_login_claim" in state:
        saved["mac_token_login_claim"] = state["mac_token_login_claim"]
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
    if "unseen" in state:
        saved["unseen"] = state["unseen"]
    if "pending_routing" in state:
        saved["pending_routing"] = state["pending_routing"]
    if "pending_move_failures" in state:
        saved["pending_move_failures"] = state["pending_move_failures"]
    if "workers_move_notices" in state:
        saved["workers_move_notices"] = state["workers_move_notices"]
    if "restoration_owed" in state:
        owed = state["restoration_owed"]
        routing = owed.routing.copy()
        if isinstance(routing["owner"], moves.UnknownFallbackOwner):
            routing["owner"] = "unknown"
        saved["restoration_owed"] = StoredRestorationOutcome(routing=routing, notice=owed.notice)
    if "restoration_notice" in state:
        saved["restoration_notice"] = state["restoration_notice"]
    fallback = state["fallback"]
    if not isinstance(fallback, NoCodexQuotaFallback):
        saved["switch"] = _stored_fallback(fallback)
    if "pending_switch" in state:
        pending = state["pending_switch"]
        saved["pending_switch"] = StoredPendingClaudeSwitch(switch=_stored_fallback(AccountCodexQuotaFallback(
            pending.owner, pending.at, pending.assignment_keys, pending.hold, pending.claude_account)),
            cause=pending.cause, why=pending.why, description=pending.description)
    if "closed_family_changes" in state:
        saved["closed_family_changes"] = state["closed_family_changes"]
    if "workers_recovery_due" in state:
        saved["workers_recovery_due"] = state["workers_recovery_due"]
    return saved


@dataclass(frozen=True)
class NoRestorationAccount:
    """A description assembled outside an actual Codex account restoration."""


NO_RESTORATION_ACCOUNT = NoRestorationAccount()


class SwitchBack(NamedTuple):
    moved: list[str]
    # Re-assigned by someone since the switch, so left alone.
    kept: list[str]
    # "key (why)" for each the editor refused.
    failed: list[str]
    restored_account: agent_accounts.KnownCodexAccount | NoRestorationAccount = NO_RESTORATION_ACCOUNT

    def describe(self) -> str:
        parts = [f"moved back from Claude to Codex: {', '.join(self.moved)}" if self.moved else "",
                 f"left alone, re-assigned since the switch: {', '.join(self.kept)}" if self.kept else "",
                 f"could not move back: {', '.join(self.failed)}" if self.failed else ""]
        return "; ".join(part for part in parts if part)


@dataclass(frozen=True)
class NoCodexFallbackRestoration:
    """Nothing is owed, or the selected account cannot yet work."""


CodexFallbackRestoration = NoCodexFallbackRestoration | SwitchBack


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


def recipients(config: Config, here: str | None = None) -> list[str]:
    """Recipients for five-hour, Claude no-room and blocked next-head notices."""
    from scripts.message import send
    from scripts.production import staff

    membership = staff.snapshot()
    test_role = quota_test_role()
    names = [*config["always"], *(runner["name"] for runner in showrunners_now() if runner["session"])]
    excluded = send.staff_named(here, membership) if here and not here.startswith("uds:") else None
    found: list[str] = []
    identities: set[str] = set()
    for target in names:
        member = send.staff_named(target, membership) if not target.startswith("uds:") else None
        if test_role and (not isinstance(member, staff.StaffRow) or not development_roles.is_test_role(member.name)):
            continue
        if isinstance(member, staff.StaffRow):
            if isinstance(excluded, staff.StaffRow) and member.id == excluded.id:
                continue
            if member.id in identities:
                continue
            identities.add(member.id)
            address = target if target.startswith("session:") else str(member.id)
        elif target.startswith(("session:", "uds:")):
            address = target
        else:
            raise ValueError(f"{target}: no staff recipient")
        if address != here and address not in found:
            found.append(address)
    return found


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


def _start_detached(what: str, script: str, arguments: Callable[[], list[str]], *,
                    environment: tuple[str, ...] = (), unit_options: tuple[str, ...] = ()) -> bool:
    """Start one transient unit for a script; a failed start prints one line."""
    try:
        scripts = Path(__file__).resolve().parents[1]
        if quota_test_role():
            environment = (*_quota_child_environment(), *environment)
            unit_options = ("--expand-environment=no", *unit_options)
        command = [os.environ.get("SHUTDOWN_SYSTEMD_RUN", "systemd-run"), "--user", "--collect", "--quiet", "--no-block",
                   *unit_options,
                   "--working-directory=" + str(scripts.parent), *(f"--setenv={item}" for item in environment),
                   "--", str(scripts / "lib/py"),
                   str(scripts / script), *arguments()]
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


def _broadcast_worker_mode(active: bool, *, stop_on_entry: bool) -> None:
    """Announce the mode after the state lock closes.

    Each producer in `no_worker_mode_fyi` gets one copy marked as information only.
    """
    def notice() -> list[str]:
        text = _worker_mode_text(active)
        return [*(("--here",) if test_role else ()), "--from", NO_WORKER_MODE_SENDER, "--showrunners", text, "--units", text]

    test_role = quota_test_role()
    # A local retry broadcast selects only recorded test roles.
    environment = (f"BROADCAST_DELIVERY_ID={uuid.uuid4().hex}",) if test_role else ()
    if test_role:
        _ = _start_detached("no-worker mode broadcast", "production/broadcast.py", notice, environment=environment)
    else:
        _ = _start_detached("no-worker mode broadcast", "production/broadcast.py", notice)
    try:
        producers = conf.read("accounts").text("no_worker_mode_fyi").split()
    except conf.Unusable as error:
        print(f"quota-alert: no-worker mode FYI failed: {' '.join(str(error).split())}")
        producers = []
    for producer in producers:
        if test_role and not development_roles.is_test_role(producer):
            continue
        _ = _start_detached(f"no-worker mode FYI to {producer}", "message/send.py", _fyi(producer, active))
    if active and stop_on_entry:
        _start_worker_stop(["stop"])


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


def _fyi(producer: str, active: bool) -> Callable[[], list[str]]:
    def arguments() -> list[str]:
        return [*(("--here",) if quota_test_role() else ()), "--to", producer, "--from", NO_WORKER_MODE_SENDER,
                "--text", f"{NO_WORKER_MODE_FYI} {_worker_mode_text(active)}"]
    return arguments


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
def state_file(*, stop_on_mode_entry: bool = True, check_stop_due: bool = True) -> Generator[State]:
    """The state under an exclusive lock, written back on exit.

    alert() holds it only around its reads, writes and registry edits, never across
    a relay. Holding it across an edit is what makes a switch happen once.
    """
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with open(STATE.with_name(f".{STATE.name}.lock"), "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state: State
        migrated = False
        manual = _manual_family_selection()
        try:
            saved = cast(StoredState, json.loads(STATE.read_text(encoding="utf-8")))
            fallback = NO_CODEX_QUOTA_FALLBACK if manual else _read_fallback(saved.get("switch"))
            state = State(episodes={note_file.canonical_label(label): episode for label, episode in saved.get("episodes", {}).items()},
                          fallback=fallback)
            if "closed_family_changes" in saved:
                state["closed_family_changes"] = saved["closed_family_changes"]
            if "workers_recovery_due" in saved:
                state["workers_recovery_due"] = saved["workers_recovery_due"]
            if manual:
                migrated = _close_saved_family_changes(state, saved)
            old_mac_prefix = token_expiry.LEGACY_MAC_EXPIRY_ID + "/"
            token_attempts = dict(saved.get("token_expiry_alerts", {}))
            for slot, attempt in saved.get("mac_token_alerts", {}).items():
                if not slot.startswith(old_mac_prefix):
                    continue
                key = f"{token_expiry.MAC_TOKEN}/{slot.removeprefix(old_mac_prefix)}"
                current = token_attempts.get(key)
                if current is None or (current["event"] == attempt["event"]
                                       and attempt["delivered"] and not current["delivered"]):
                    token_attempts[key] = attempt
            if token_attempts:
                state["token_expiry_alerts"] = token_attempts
            if "mac_token_login_claim" in saved:
                claim = saved["mac_token_login_claim"]
                state["mac_token_login_claim"] = (
                    claim if "attempted_at" in claim and "delivered" in claim else
                    MacTokenLoginClaim(made=claim["made"], failure=claim["failure"],
                                       attempted_at=claim["failure"], delivered=False))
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
            if not manual and "unseen" in saved:
                state["unseen"] = saved["unseen"]
            if "workers_move_notices" in saved:
                state["workers_move_notices"] = saved["workers_move_notices"]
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
            if not manual and "pending_routing" in saved:
                state["pending_routing"] = saved["pending_routing"]
            if "pending_move_failures" in saved:
                state["pending_move_failures"] = saved["pending_move_failures"]
            if not manual and "restoration_owed" in saved:
                owed = saved["restoration_owed"]
                routing = owed["routing"].copy()
                if routing["owner"] == "unknown":
                    routing["owner"] = moves.UnknownFallbackOwner()
                state["restoration_owed"] = RestorationOutcomeOwed(routing, owed["notice"])
            if not manual and "restoration_notice" in saved:
                state["restoration_notice"] = saved["restoration_notice"]
            if not manual and "pending_switch" in saved:
                pending = saved["pending_switch"]
                intent = _read_fallback(pending["switch"])
                if isinstance(intent, AccountCodexQuotaFallback):
                    state["pending_switch"] = PendingClaudeSwitch(intent.owner, intent.at, intent.moved,
                        intent.hold, intent.claude_account, pending["cause"], pending["why"],
                        pending.get("description", f"{pending['why']} ({intent.owner.label})"))
        except (OSError, ValueError):
            state = State(episodes={}, fallback=NoCodexQuotaFallback())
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
        _broadcast_worker_mode(mode_after, stop_on_entry=stop_on_mode_entry)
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


def local_time(stamp: str) -> str:
    return datetime.fromisoformat(stamp).astimezone(user_zone()).strftime("%Y-%m-%d %H:%M")


def registry_assignments(*, text: str | None = None) -> dict[str, str]:
    """Read the family for each assignment and canonical role profile."""
    rows = registry_rows.configuration_rows(models_registry.registry_text() if text is None else text)
    assignments = {row.key: row.value for row in rows if row.section == "assignments" and row.key}
    for row in rows:
        if row.section == "roles" and row.key.endswith(".model"):
            assignments[row.key.removesuffix(".model")] = row.value.partition(":")[0]
    return assignments


def codex_work(assignments: dict[str, str], *, switchable_only: bool = False, text: str | None = None) -> list[str]:
    """Find Codex work that can use Claude."""
    if text is None:
        text = models_registry.registry_text()
    sections = models_registry.parse_registry(text)
    profiles = {row.key.removesuffix(".model") for row in registry_rows.configuration_rows(text)
                if row.section == "roles" and row.key.endswith(".model")}
    installed = sections.get("assignments", {})
    return [key for key, family in assignments.items()
            if family == "codex"
            and ((f"{key.partition('.')[0]}.claude" in sections and (not switchable_only or installed.get(key) == "codex"))
                 or (not switchable_only and key in profiles and key.startswith("worker.")))]


def _registry_row_digest(text: str) -> str:
    sections = models_registry.parse_registry(text)
    rows = sorted((section, key, value) for (section, key), value in registry_rows.values(text).items())
    return hashlib.sha256(json.dumps((sorted(sections), rows)).encode()).hexdigest()


def _store_checked_workers_registry(path: Path, before: str, after: str, description: str,
                                    digest: str, default_account: str) -> None:
    def revalidate(latest: str) -> str:
        if _registry_row_digest(latest) != digest:
            raise ValueError(WORKERS_MODELS_CHANGED)
        if default_account and _claude_workers_target_label(DEFAULT_CLAUDE_ACCOUNT) != default_account:
            raise ValueError(WORKERS_DEFAULT_ACCOUNT_CHANGED)
        return registry_rows.replay(latest, changes, False)

    if _registry_row_digest(before) != digest:
        raise ValueError(WORKERS_MODELS_CHANGED)
    changes = registry_rows.changes(before, after)
    # Keep the showrunners selection fixed until the registry save finishes.
    with moves.group_admission_lock("showrunners") if default_account else nullcontext():
        _ = models_registry.save_registry(path, before, after, description, edit_latest=revalidate)


def edit_registry(editor: str, *args: str, checked_rows: str = "", checked_default_account: str = "") -> str | None:
    """Run a validated registry editor and return its failure cause.

    The edit is live at once and never waits for main; publish_registry() pushes it later.
    A timeout stops the process group before the caller reads the result.
    """
    load = 'source "$0" || exit'
    if checked_rows:
        # Use the same editor, with a conditional save under the registry lock.
        load += """
models_registry_store() {
    local candidate="$1" status=0
    "$QUOTA_EDITOR_PYTHON" "$QUOTA_EDITOR_SCRIPT" --store-checked-workers-registry \
        "$MODELS_REGISTRY_PATH" "$candidate" "$2" "$QUOTA_CHECKED_ROWS" "$QUOTA_CHECKED_DEFAULT_ACCOUNT" \
        < <(printf '%s' "$MODELS_REGISTRY_BASE") || status=$?
    rm -f "$candidate"
    return "$status"
}
"""
    command = ["bash", "-c", load + f'\n{editor} "$@"', str(AGENTS), *args]
    timeout = conf.read("accounts").whole("quota_edit_timeout_seconds")
    publish = "0" if os.environ.get("MODELS_CONFIG_PUBLISH") == "0" else "later"
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   env={**os.environ, "MODELS_CONFIG_PUBLISH": publish,
                                        "QUOTA_EDITOR_PYTHON": sys.executable,
                                        "QUOTA_EDITOR_SCRIPT": str(Path(__file__).resolve()),
                                        "QUOTA_CHECKED_ROWS": checked_rows,
                                        "QUOTA_CHECKED_DEFAULT_ACCOUNT": checked_default_account}, start_new_session=True)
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
        return None
    return " ".join((err.strip() or out.strip() or f"exit {process.returncode}").split())


@dataclass(frozen=True)
class CodexWorkMovedToClaude:
    account: str
    assignments: tuple[str, ...]

    def log_line(self) -> str:
        return f"switched to claude for {self.account}: {', '.join(self.assignments)}"


@dataclass(frozen=True)
class NoWorkOnCodex:
    account: str

    def log_line(self) -> str:
        return f"switch to claude for {self.account}: nothing was on codex"


@dataclass(frozen=True)
class CodexWorkSwitchFailed:
    account: str
    cause: str

    def log_line(self) -> str:
        return f"switch to claude for {self.account} failed: {self.cause}"


CodexWorkSwitch = CodexWorkMovedToClaude | NoWorkOnCodex | CodexWorkSwitchFailed


def _complete_pending_claude_switch(state: State, pending: PendingClaudeSwitch) -> CodexWorkSwitch:
    try:
        current = registry_assignments()
    except OSError as error:
        return CodexWorkSwitchFailed(pending.owner.label, str(error))
    moved = tuple(key for key in pending.assignment_keys if current.get(key) == "claude")
    return _record_claude_switch(state, pending, moved)


def _record_claude_switch(state: State, pending: PendingClaudeSwitch, moved: tuple[str, ...]) -> CodexWorkSwitch:
    if moved:
        previous = state["fallback"]
        owed_keys = previous.moved if not isinstance(previous, NoCodexQuotaFallback) else ()
        state["fallback"] = AccountCodexQuotaFallback(pending.owner, pending.at, tuple(dict.fromkeys((*moved, *owed_keys))),
            pending.hold, pending.claude_account)
        state["pending_routing"] = moves.RoutedToClaude(kind="routed to claude", at=pending.at,
            tool="codex", fallback_at=pending.at, owner=pending.owner.label, moved=list(moved),
            cause=pending.cause, why=pending.why)
        if isinstance(pending.claude_account, next_moves.ClaudeWorkersTarget):
            state["pending_routing"]["claude_account"] = pending.claude_account.label
        restoration = (f"and stay there until the source weekly reset at {local_time(pending.hold.until.isoformat())}."
                       if isinstance(pending.hold, ScheduledMoveHold) else "and move back when Codex recovers.")
        state.setdefault("unseen", []).append(
            f"{pending.description}: {', '.join(moved)} moved to Claude at {local_time(pending.at)}, " + restoration)
    del state["pending_switch"]
    _write_state(state)
    _ = _retry_pending_move_journal(state)
    return (CodexWorkMovedToClaude(pending.owner.label, moved) if moved
            else NoWorkOnCodex(pending.owner.label))


def switch_to_claude(state: State, note: AgentNote, stamp: str, owner: agent_accounts.KnownCodexAccount, *,
                     hold: CreditsOffHold | ScheduledMoveHold | NoFallbackHold = NO_FALLBACK_HOLD,
                     why: str = "Codex refused work for quota",
                     claude_account: next_moves.ClaudeWorkersTarget | next_moves.DefaultClaudeAccount = DEFAULT_CLAUDE_ACCOUNT,
                     checked: CheckedClaudeWorkersTarget | None = None) -> CodexWorkSwitch:
    """Move Codex assignments to Claude and report what the registry confirms."""
    if "pending_switch" in state:
        return _complete_pending_claude_switch(state, state["pending_switch"])
    episode = state["episodes"].get(note.label)
    account = f"{note.label} at {percent(note)}, resets {note.get('resets')}"
    cause: Literal["credits off", "refusal", "auto"] = (
        "auto" if isinstance(hold, ScheduledMoveHold) else
        "credits off" if isinstance(hold, CreditsOffHold) else "refusal")
    reason = why if cause == "auto" else "credits off" if cause == "credits off" else "Codex refused work for quota"
    trigger = reason
    moved: list[str] = []
    previous_route: role_map.WorkersClaudeAccount = role_map.DEFAULT_WORKERS_CLAUDE_ACCOUNT
    route_written = False
    confirmed = False
    try:
        if isinstance(claude_account, next_moves.ClaudeWorkersTarget):
            if not isinstance(hold, ScheduledMoveHold):
                raise ValueError("named Claude workers route needs a weekly reset")
            route = role_map.NamedWorkersClaudeAccount(claude_account.label, hold.until)
        else:
            route = role_map.DEFAULT_WORKERS_CLAUDE_ACCOUNT
        on_codex = (list(checked.assignments) if checked is not None
                    else codex_work(registry_assignments(), switchable_only=True))
        if on_codex:
            previous_route = role_map.read_role_map().workers_claude
            role_map.write_role_map(role_map.WorkersClaudeRouteChange(route, reason, stamp))
            route_written = True
            state["pending_switch"] = PendingClaudeSwitch(owner, stamp, tuple(on_codex), hold,
                claude_account, cause, reason, f"{trigger} ({account})")
            _write_state(state)
        error = None
        if on_codex:
            error = (edit_registry("agents_set_all_assignments", "claude", checked_rows=checked.registry_digest,
                                   checked_default_account=checked.label if isinstance(claude_account, next_moves.DefaultClaudeAccount) else "")
                     if checked is not None else edit_registry("agents_set_all_assignments", "claude"))
        # The registry, not the exit status, says what moved: one mv writes the whole switch.
        if error not in (WORKERS_MODELS_CHANGED, WORKERS_DEFAULT_ACCOUNT_CHANGED):
            moved = [key for key, family in registry_assignments().items() if key in on_codex and family == "claude"]
        confirmed = True
    except (OSError, ValueError) as failure:
        error = str(failure)
    if confirmed and not moved and route_written:
        try:
            role_map.write_role_map(role_map.WorkersClaudeRouteChange(previous_route, "Claude switch did not move work", stamp))
        except (OSError, ValueError) as failure:
            rollback_error = f"route rollback failed: {failure}"
            error = f"{error}; {rollback_error}" if error else rollback_error
    if not moved and error:
        if confirmed:
            _ = state.pop("pending_switch", None)
            _write_state(state)
        if episode is not None:
            episode["switch_failed"] = error
        notice = state.get("refusal_notices", {}).get(str(owner.home))
        if notice is not None and notice["kind"] == "known":
            notice["switch_failed"] = error
        state.setdefault("unseen", []).append(
            f"{trigger} ({account}), and the automatic switch to Claude failed at "
            + f"{local_time(stamp)}: {error}")
        return CodexWorkSwitchFailed(note.label, error)
    if not moved:
        _ = state.pop("pending_switch", None)
        return NoWorkOnCodex(note.label)
    if "pending_switch" in state:
        _ = _record_claude_switch(state, state["pending_switch"], tuple(moved))
    return CodexWorkMovedToClaude(note.label, tuple(moved))


def _complete_restoration_outcome(state: State) -> bool:
    if "restoration_owed" not in state:
        return True
    owed = state["restoration_owed"]
    try:
        moves.append_routing(owed.routing)
    except OSError as error:
        print(f"account moves: cannot record restored workers routing: {error}")
        return False
    identity = RestorationNoticeIdentity(fallback_at=owed.routing["fallback_at"], kind=owed.routing["kind"])
    if state.get("restoration_notice") != identity:
        state.setdefault("unseen", []).append(owed.notice)
        state["restoration_notice"] = identity
    del state["restoration_owed"]
    _write_state(state)
    return True


@dataclass(frozen=True)
class WorkersRecoveryReady:
    readings: CodexAlertPassReadings


@dataclass(frozen=True)
class WorkersRecoveryPending:
    readings: CodexAlertPassReadings


def _same_family_workers_recovery(readings: CodexAlertPassReadings, now: datetime, entries: Sequence[moves.MoveEntry], *,
                                  policy_fallback: bool = False) -> WorkersRecoveryReady | WorkersRecoveryPending:
    """Check the selected account and move workers to another Codex account if needed."""
    if isinstance(readings.workers, NoWorkersHome):
        return WorkersRecoveryPending(readings)
    try:
        held_refusals = refusals.load()
    except refusals.RefusalsError as error:
        print(f"quota-alert: cannot check Codex recovery refusals: {error}", file=sys.stderr)
        return WorkersRecoveryPending(readings)
    selected = readings.selected_account
    selected_can_work = isinstance(codex_can_work(selected_codex_report(readings, now), now, agent_accounts.codex_credits_setting(readings.workers.label)), CodexWorkAvailable)
    if isinstance(selected, agent_accounts.KnownCodexAccount):
        selected_can_work = selected_can_work and not _refusal_blocks_return(held_refusals, readings, selected, now)
    if not selected_can_work:
        if workers_entry_pending():
            return WorkersRecoveryPending(readings)
        from scripts.accounts import accounts

        chosen = (accounts.pick("codex", now, keep=accounts.KeepAccount(readings.workers.label), prefer_weekly_room=True)
                  if policy_fallback else accounts.pick("codex", now, keep=accounts.KeepAccount(readings.workers.label)))
        if isinstance(chosen, accounts.NoAccountWithRoom):
            return WorkersRecoveryPending(readings)
        if chosen.dir != readings.workers.home:
            move_id = uuid.uuid4().hex
            recovery_request: moves.RequestedMove = {"kind": "requested", "scope": "group", "at": now.isoformat(),
                "tool": "codex", "subject": "workers", "move_id": move_id, "from": readings.workers.label,
                "to": chosen.label, "why": "Codex has room again", "window": "unknown"}
            if policy_fallback:
                recovery_request["cause"] = "credits off"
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
            try:
                held_refusals = refusals.load()
            except refusals.RefusalsError as error:
                print(f"quota-alert: cannot check Codex recovery refusals: {error}", file=sys.stderr)
                return WorkersRecoveryPending(readings)
    selected = readings.selected_account
    if isinstance(selected, agent_accounts.KnownCodexAccount) and _refusal_blocks_return(held_refusals, readings, selected, now):
        return WorkersRecoveryPending(readings)
    if isinstance(readings.workers, NoWorkersHome):
        return WorkersRecoveryPending(readings)
    if not isinstance(
            codex_can_work(selected_codex_report(readings, now), now, agent_accounts.codex_credits_setting(readings.workers.label)), CodexWorkAvailable):
        return WorkersRecoveryPending(readings)
    return WorkersRecoveryReady(readings)


def switch_back(
    state: State, now: datetime, readings: CodexAlertPassReadings, *,
    journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL,
) -> CodexFallbackRestoration:
    """Restore owed assignments when the selected account can work on allowance or credits."""
    if not _complete_restoration_outcome(state):
        return NoCodexFallbackRestoration()
    if "pending_switch" in state:
        _ = _complete_pending_claude_switch(state, state["pending_switch"])
        if "pending_switch" in state:
            return NoCodexFallbackRestoration()
    if isinstance(readings.workers, NoWorkersHome):
        return NoCodexFallbackRestoration()
    entries = moves.read_moves() if isinstance(journal, moves.ReadCurrentMoveJournal) else journal
    _finish_workers_transitions(now, entries)
    _room_again(now, entries)
    fallback = state["fallback"]
    if isinstance(fallback, NoCodexQuotaFallback) and not state.get("no_worker_mode", False):
        return NoCodexFallbackRestoration()
    if (isinstance(fallback, AccountCodexQuotaFallback) and isinstance(fallback.hold, ScheduledMoveHold)
            and now < fallback.hold.until):
        return NoCodexFallbackRestoration()
    selected = readings.selected_account
    policy_fallback = isinstance(fallback, AccountCodexQuotaFallback) and isinstance(fallback.hold, CreditsOffHold)
    if (isinstance(fallback, AccountCodexQuotaFallback) and isinstance(fallback.hold, CreditsOffHold)
            and now < fallback.hold.until
            and isinstance(agent_accounts.codex_credits_setting(fallback.owner.label), agent_accounts.CreditsOff)
            and (not isinstance(selected, agent_accounts.KnownCodexAccount)
                 or selected.home == fallback.owner.home and selected.login.casefold() == fallback.owner.login.casefold())):
        owner_report = selected_codex_report(readings, now)
        if (owner_report.problem or owner_report.quota_problem or owner_report.weekly_remaining is None
                or not math.isfinite(owner_report.weekly_remaining) or owner_report.weekly_remaining <= 0):
            return NoCodexFallbackRestoration()

    recovery = _same_family_workers_recovery(readings, now, entries, policy_fallback=policy_fallback)
    if isinstance(recovery, WorkersRecoveryPending):
        return NoCodexFallbackRestoration()
    selected = recovery.readings.selected_account
    if isinstance(fallback, NoCodexQuotaFallback):
        _ = state.pop("no_worker_mode", None)
        return NoCodexFallbackRestoration()
    restored_account = selected if isinstance(selected, agent_accounts.KnownCodexAccount) else NO_RESTORATION_ACCOUNT
    role_map.write_role_map(role_map.WorkersClaudeRouteChange(
        role_map.DEFAULT_WORKERS_CLAUDE_ACCOUNT, "Codex recovered", now.isoformat()))
    failed_keys: list[str] = []
    try:
        current = registry_assignments()
    except OSError as error:
        failed_keys = list(fallback.moved)
        back = SwitchBack([], [], [f"{key} ({error})" for key in fallback.moved], restored_account)
    else:
        back = SwitchBack([], [], [], restored_account)
        for key in fallback.moved:
            if current.get(key) != "claude":
                back.kept.append(key)
            elif error := edit_registry("agents_set_assignment", key, "codex"):
                failed_keys.append(key)
                back.failed.append(f"{key} ({error})")
            else:
                back.moved.append(key)
    state["fallback"] = replace(fallback, moved=tuple(failed_keys)) if failed_keys else NoCodexQuotaFallback()
    if not failed_keys:
        _ = state.pop("no_worker_mode", None)
    if not failed_keys and isinstance(fallback, AccountCodexQuotaFallback):
        _ = state.get("refusal_notices", {}).pop(str(fallback.owner.home), None)
    stamp = now.isoformat(timespec="seconds")
    owner = (fallback.owner.label if isinstance(fallback, AccountCodexQuotaFallback) and fallback.owner.label != "default"
             else moves.UnknownFallbackOwner())
    if back.failed:
        routing = moves.RoutingNotRestored(kind="routing not restored", at=stamp, tool="codex",
            fallback_at=fallback.at, owner=owner, restored=back.moved, kept=back.kept,
            failed=back.failed, outcome="partial" if back.moved else "failed")
    else:
        routing = moves.RoutedBack(kind="routed back", at=stamp, tool="codex",
            fallback_at=fallback.at, owner=owner, restored=back.moved, kept=back.kept)
    state["restoration_owed"] = RestorationOutcomeOwed(routing,
        f"Codex recovered at {local_time(stamp)}: {back.describe()}.")
    _write_state(state)
    _ = _complete_restoration_outcome(state)
    return back


def _recover_manual_workers(
    state: State, now: datetime, readings: CodexAlertPassReadings, *,
    journal: Sequence[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL,
) -> CodexAlertPassReadings:
    """Return the observed Codex workers selection after same-family recovery."""
    if isinstance(readings.workers, NoWorkersHome) or not role_map.is_role_map_host():
        return readings
    entries = moves.read_moves() if isinstance(journal, moves.ReadCurrentMoveJournal) else journal
    _finish_workers_transitions(now, entries)
    _room_again(now, entries)
    if not (state.get("no_worker_mode") or state.get("workers_recovery_due")):
        return readings
    recovery = _same_family_workers_recovery(readings, now, entries)
    if isinstance(recovery, WorkersRecoveryReady):
        _ = state.pop("no_worker_mode", None)
        _ = state.pop("workers_recovery_due", None)
    return recovery.readings


def _readings_after_restoration(readings: CodexAlertPassReadings, back: CodexFallbackRestoration) -> CodexAlertPassReadings:
    from scripts.accounts.accounts import CodexWorkersAccount

    if isinstance(back, SwitchBack) and isinstance(back.restored_account, agent_accounts.KnownCodexAccount):
        account = back.restored_account
        return CodexAlertPassReadings(CodexWorkersAccount(agent_accounts.codex_home_role_label(account.home), account.home),
            account, readings.checked_homes)
    return readings


def claude_roles(note: AgentNote, selection: ClaudeAccountsInUse) -> tuple[str, ...]:
    """Roles come from the account configuration written on the note."""
    del selection
    return note.get_list("role") if note.tool == "claude" else ()


def credit_line(note: AgentNote) -> str:
    """The credits Codex reports for the account, which carry work once its weekly allowance is used up."""
    name = note.label
    balance = note.get("credit_balance")
    if balance == "unlimited":
        return f"Credits on {name}: unlimited."
    try:
        return f"Credits left on {name}: {float(balance or ''):,.0f}."
    except ValueError:
        return f"No credit balance is reported for {name}."


_ROLE_GROUPS = {"unit": "units", "unit directors": "units", "units": "units",
                "showrunner": "showrunners", "showrunners": "showrunners",
                "producer": "producers", "producers": "producers", "worker": "workers", "workers": "workers"}


def push_roles(roles: tuple[str, ...]) -> str:
    """Name note roles as the Accounts page names them, in its order: units, producers."""
    from scripts.accounts import accounts

    order = accounts.ACCOUNT_ROLE_ORDER
    names = dict.fromkeys(_ROLE_GROUPS.get(role, role) for role in roles if role)
    return ", ".join(sorted(names, key=lambda name: order.index(name) if name in order else len(order)))


@dataclass(frozen=True)
class ClaudeMoveCoverage:
    uncovered: tuple[str, ...]
    blockers: tuple[tuple[str, str], ...] = ()

    def roles_text(self) -> str:
        descriptions = dict(self.blockers)
        return ", ".join(descriptions.get(role, role) for role in push_roles(self.uncovered).split(", "))


def claude_move_model_families(group: accounts.ClaudeGroup) -> frozenset[refusals.ModelFamily | refusals.UnknownFamily]:
    """Use the restart model for each producer in the move."""
    from scripts.accounts import accounts
    from scripts.production import staff

    if group != "producers":
        return accounts.group_model_families(group)
    try:
        members = accounts.live_group_members()[group]
        configuration = models_registry.launch_snapshot()
        known = refusals.registry_families(models_registry.parse_registry(configuration.text))
        names: set[str] = set()
        if members:
            owners = staff.local_snapshot()
            for member in members:
                owner = owners.by_current_session(member.session_id)
                if owner is None or owner.kind != "producer":
                    raise ValueError(f"no staff owner for producer session {member.session_id}")
                names.add(owner.name)
        settings = (models_registry.producer_launch_settings(name=name, configuration=configuration)
                    for name in sorted(names) or [""])
        return frozenset(refusals.model_family(profile.model, known) for profile in settings if profile.kind == "claude")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"quota-alert: cannot resolve producer move models: {error}", file=sys.stderr)
        return frozenset({refusals.UNKNOWN_FAMILY})


def _claude_move_coverage(account: str, roles: tuple[str, ...], now: datetime) -> ClaudeMoveCoverage:
    from scripts.accounts import accounts

    groups = tuple(group for group in role_map.CLAUDE_GROUPS
                   if any(_ROLE_GROUPS.get(role) == group for role in roles))
    if not groups:
        return ClaudeMoveCoverage(roles)
    entries = next_moves.read_next_moves()
    history = role_map.recorded_auto_moves(role_map.groups_file().with_name("roles.jsonl"))
    if not isinstance(history, role_map.RecordedAutoMoves):
        return ClaudeMoveCoverage(groups)
    heads: dict[accounts.ClaudeGroup, next_moves.ClaudeGroupMove] = {}
    for entry in entries:
        if isinstance(entry, next_moves.ClaudeGroupMove) and entry.id not in history.entry_ids:
            _ = heads.setdefault(entry.group, entry)
    stale_after = timedelta(minutes=accounts.read_account_settings().whole("usage_stale_minutes"))
    uncovered: list[str] = []
    blockers: list[tuple[str, str]] = []
    for group in role_map.CLAUDE_GROUPS:
        if group not in groups:
            continue
        head = heads.get(group)
        if head is not None and head.to != account:
            families = claude_move_model_families(group)
            if families and refusals.UNKNOWN_FAMILY not in families:
                chosen = check_claude_move_targets(head.to, head.fallback_targets, account,
                    head.at_percent, head.measure, families, now, stale_after)
                if isinstance(chosen, str) and chosen != account:
                    continue
                if not isinstance(chosen, str) and chosen:
                    label, reason = next(((label, reason) for label, reason in chosen
                                          if isinstance(reason, TargetAtOrBelowThreshold)), chosen[0])
                    blockers.append((group, f"{group}: {_reminder_target_problem(label, reason)}"))
        uncovered.append(group)
    return ClaudeMoveCoverage(tuple(uncovered), tuple(blockers))


def _claude_quota_sender() -> bool:
    return socket.gethostname().split(".", 1)[0] == role_map.ROLE_MAP_HOST


def claude_next_move_push(note: AgentNote, selection: ClaudeAccountsInUse, now: datetime | None = None) -> QuotaNotice:
    """A phone reminder only when an in-use account has an uncovered group."""
    from scripts.notify.push_texts import render

    if not _claude_quota_sender():
        return QuotaStatusNote(note.label, "only natedev sends Claude quota pushes")
    roles = claude_roles(note, selection)
    if not any(_ROLE_GROUPS.get(role) in ("units", "showrunners") for role in roles):
        return QuotaStatusNote(note.label, "no Claude group uses this account")
    try:
        coverage = _claude_move_coverage(note.label, roles, now or datetime.now(timezone.utc))
        if not coverage.uncovered:
            return QuotaStatusNote(note.label, "what happens next is set up")
    except next_moves.NextMoveError as error:
        return QuotaStatusNote(note.label, str(error))
    return UserPush(note.label, render("quota.claude_next_move", account=note.label,
                                       roles=coverage.roles_text(), remaining=percent(note, whole=True)))


def codex_next_move_push(note: AgentNote, fallback: CodexQuotaFallback = NO_CODEX_QUOTA_FALLBACK,
                         now: datetime | None = None, *,
                         history: moves.RecordedAutoEntries | moves.UnreadableMoveJournal | moves.ReadCurrentMoveJournal
                         = moves.READ_CURRENT_MOVE_JOURNAL,
                         readings: CodexAlertPassReadings | None = None) -> QuotaNotice:
    from scripts.notify.push_texts import render
    from scripts.accounts import accounts

    left = note_file.remaining(note)
    if left is None or not 0 < left <= 2:
        return QuotaStatusNote(note.label, "no Codex account-move reminder outside 0–2% weekly usage left")
    at = now or datetime.now(timezone.utc)
    if (isinstance(fallback, AccountCodexQuotaFallback) and isinstance(fallback.hold, ScheduledMoveHold)
            and at < fallback.hold.until):
        return QuotaStatusNote(note.label, "scheduled move to Claude is held until the weekly reset")
    if isinstance(history, moves.ReadCurrentMoveJournal):
        history = moves.recorded_auto_entries()
    try:
        head = _first_workers_move(history)
    except next_moves.NextMoveError as error:
        return QuotaStatusNote(note.label, str(error))
    if head is not None:
        if isinstance(history, moves.UnreadableMoveJournal):
            return QuotaStatusNote(note.label, "recorded workers moves are unavailable")
        problem = _workers_reminder_problem(head, note.label, readings, at)
        if problem is None:
            return QuotaStatusNote(note.label, "what happens next is set up")
        return UserPush(note.label, render("quota.codex_next_move", account=note.label,
            remaining=percent(note, whole=True), outcome_title=problem))
    credits_allowed = isinstance(agent_accounts.codex_credits_setting(note.label), agent_accounts.CreditsOn)
    chosen = _zero_destination(note.label, at, prefer_weekly_room=True, included_only=credits_allowed)
    if isinstance(chosen, accounts.PickedAccount):
        outcome_title = f"{chosen.label} next"
    elif credits_allowed:
        outcome_title = "paid credits next"
    else:
        outcome_title = "workers wait next" if _manual_family_selection() else "units work alone next"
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
        if "pending_routing" in state:
            moves.append_routing(state["pending_routing"])
            del state["pending_routing"]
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


@dataclass(frozen=True)
class TargetIsCurrentAccount:
    """The head targets the account already selected for this group."""


BlockedHeadReason = (TargetReadingUnavailable | TargetAccountUnavailable | TargetAtOrBelowThreshold
                     | TargetUnresolvedRefusal | TargetPreparationRefused | TargetIsCurrentAccount
                     | TargetLoginRenewalFailed | TargetHeldByShutdown)


def blocked_next_move_reason_key(reason: BlockedHeadReason) -> str:
    """Changing low percentages describe the same blocker until its threshold changes."""
    stable = ((type(reason).__name__, reason.threshold) if isinstance(reason, TargetAtOrBelowThreshold)
              else reason)
    return hashlib.sha256(repr(stable).encode()).hexdigest()


def blocked_next_move_line(group: str, target: str, _entry_id: str, reason: BlockedHeadReason) -> str:
    if isinstance(reason, TargetHeldByShutdown):
        return f"{group} 1 → {target} due, {reason.reason}"
    if isinstance(reason, TargetLoginRenewalFailed):
        return (f"{group} 1 → {target} due, {target}'s login expired, and a probe session on it failed "
                f"({reason.detail}). {claude_login.step(target)}")
    if isinstance(reason, TargetIsCurrentAccount):
        return f"{group} 1 → {target} due, {target} is already the current account"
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


def _reminder_target_problem(target: str, reason: BlockedHeadReason) -> str:
    if isinstance(reason, TargetAtOrBelowThreshold):
        return f"{target} has {reason.left:g}% left (needs more than {reason.threshold:g}%)"
    if isinstance(reason, TargetIsCurrentAccount):
        return f"{target} is the current account"
    if isinstance(reason, TargetReadingUnavailable):
        return f"{target} quota is unavailable"
    if isinstance(reason, TargetUnresolvedRefusal):
        return f"{target} has an unresolved refusal"
    if isinstance(reason, TargetLoginRenewalFailed):
        return f"{target} login renewal failed"
    if isinstance(reason, TargetPreparationRefused) and ("out of usage" in reason.reason
            or reason.reason == "no 5-hour quota or paid credits"):
        return f"{target} has no usable quota"
    return f"{target} is unavailable"


def _first_workers_move(history: moves.RecordedAutoEntries | moves.UnreadableMoveJournal
                        ) -> next_moves.WorkersMove | None:
    return next((entry for entry in next_moves.read_next_moves() if isinstance(entry, next_moves.WorkersMove)
                 and (not quota_test_role() or not isinstance(entry.to, next_moves.WorkersToClaude))
                 and (not isinstance(history, moves.RecordedAutoEntries) or entry.id not in history.entry_ids)), None)


@dataclass(frozen=True)
class RefreshedTargetReading:
    reading: refusals.FreshReading
    checked_at: datetime


RefreshClaudeTarget = Callable[[agent_accounts.NumberedAccount, datetime, usage_store.StoredUsage,
                               datetime, timedelta], RefreshedTargetReading | refusals.NoReading]


def check_claude_move_targets(label: str, fallbacks: tuple[str, ...], current: str, minimum: float,
                              measure: next_moves.QuotaMeasure,
                              families: frozenset[refusals.ModelFamily | refusals.UnknownFamily],
                              now: datetime, stale_after: timedelta, *,
                              clock: Callable[[], datetime] | None = None,
                              refresh: RefreshClaudeTarget | None = None
                              ) -> str | tuple[tuple[str, BlockedHeadReason], ...]:
    """Check targets in queue order. Only the runner supplies a refresh after a reset."""
    from scripts.accounts import accounts

    if not families or refusals.UNKNOWN_FAMILY in families:
        return tuple((candidate, TargetAccountUnavailable("the move model is unknown"))
                     for candidate in (label, *fallbacks))
    try:
        held_refusals = refusals.load()
    except refusals.RefusalsError as error:
        print(f"quota-alert: cannot read target refusals: {error}", file=sys.stderr)
        return tuple((candidate, TargetPreparationRefused(str(error))) for candidate in (label, *fallbacks))
    blocked: list[tuple[str, BlockedHeadReason]] = []
    for candidate in (label, *fallbacks):
        if candidate == current:
            return candidate
        result = _check_claude_move_target(candidate, minimum, measure, families, held_refusals, now, stale_after, clock=clock, refresh=refresh)
        if isinstance(result, accounts.TargetCanWork):
            return candidate
        blocked.append((candidate, result))
    return tuple(blocked)


def _check_claude_move_target(label: str, minimum: float, measure: next_moves.QuotaMeasure,
                             families: frozenset[refusals.ModelFamily | refusals.UnknownFamily],
                             held_refusals: Mapping[str, refusals.AccountRefusal], now: datetime,
                             stale_after: timedelta, *, clock: Callable[[], datetime] | None = None,
                             refresh: RefreshClaudeTarget | None = None
                             ) -> accounts.TargetCanWork | BlockedHeadReason:
    """Check sign-in, current quota, and unresolved refusals for the target."""
    from scripts.accounts import accounts

    needs_fable = refusals.FABLE_FAMILY in families
    measures_fable = measure is next_moves.QuotaMeasure.FABLE
    try:
        destination = accounts.NamedAccount(label, accounts.claude_account_dir(label))
    except accounts.AccountsError as error:
        return TargetAccountUnavailable(str(error).partition("\n")[0])
    checked_at = max(now, clock()) if clock is not None else now
    sign_in = accounts.move_target_sign_in(destination, checked_at)
    if isinstance(sign_in, accounts.MoveRefused):
        return TargetPreparationRefused(sign_in.reason)
    target_usage = usage_store.load().get(usage_store.key("Claude", sign_in.login), {})
    if clock is not None:
        checked_at = max(checked_at, clock())
    target = refusals.usage_reading_with_age("claude", target_usage, checked_at, stale_after)
    weekly = target.weekly if not isinstance(target, refusals.NoReading) else refusals.NoWindow()
    last_read = weekly.at if isinstance(weekly, refusals.ReadingWindow) else NoTargetReading()
    five_hour = target.five_hour if not isinstance(target, refusals.NoReading) else refusals.NoWindow()
    five_hour_reset = five_hour.reset if isinstance(five_hour, refusals.ReadingWindow) else refusals.NoResetKnown()
    fable = (target.weekly_fable if (needs_fable or measures_fable) and not isinstance(target, refusals.NoReading)
             else refusals.NoWindow())
    passed_resets = [window.reset.at for window in (weekly, five_hour, fable)
                     if isinstance(window, refusals.ReadingWindow)
                     and isinstance(window.reset, refusals.KnownReset) and window.reset.at <= checked_at]
    if passed_resets:
        if refresh is None:
            return TargetReadingUnavailable(last_read)
        refreshed = refresh(sign_in, max(passed_resets), target_usage, checked_at, stale_after)
        if isinstance(refreshed, refusals.NoReading):
            return TargetReadingUnavailable(last_read)
        target, checked_at = refreshed.reading, refreshed.checked_at
        updated = target.five_hour
        if (isinstance(five_hour_reset, refusals.KnownReset) and five_hour_reset.at <= checked_at
                and (not isinstance(updated, refusals.ReadingWindow) or updated.at < five_hour_reset.at)):
            return TargetReadingUnavailable(last_read)
        if (isinstance(updated, refusals.ReadingWindow) and isinstance(updated.reset, refusals.KnownReset)
                and updated.reset.at <= checked_at):
            return TargetReadingUnavailable(last_read)
    elif usage_store.latest_read_outcome(target_usage) in (agent_accounts.UsageReadOutcome.STALE_TOKEN,
                                                          agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN):
        attempt = accounts.login_renewal_attempts().get(label)
        if attempt is not None and isinstance(attempt.result, accounts.LoginRenewalFailed):
            return TargetLoginRenewalFailed(attempt.result.detail)
        return TargetReadingUnavailable(last_read)
    if not isinstance(target, refusals.FreshReading):
        return TargetReadingUnavailable(last_read)
    if measures_fable or needs_fable:
        fable = accounts.fable_weekly_reading(target, checked_at, stale_after)
    window = fable if measures_fable else target.weekly
    if isinstance(window, refusals.NoWindow):
        return TargetAccountUnavailable("no readable Fable weekly window")
    if window.left <= minimum:
        return TargetAtOrBelowThreshold(window.left, minimum)
    if target.weekly.left <= 0:
        return TargetAtOrBelowThreshold(0, 0)
    if any(refusals.blocking(held_refusals, "claude", sign_in.login, family, target, checked_at)
           for family in families):
        return TargetUnresolvedRefusal()
    usage = accounts.claude_move_usage_refusal(label, target, checked_at)
    if isinstance(usage, accounts.MoveRefused):
        return TargetPreparationRefused(usage.reason)
    if needs_fable:
        if isinstance(fable, refusals.NoWindow):
            return TargetAccountUnavailable("no readable Fable weekly window")
        if fable.left <= 0 or isinstance(target.five_hour, refusals.ReadingWindow) and target.five_hour.left <= 0:
            return TargetAtOrBelowThreshold(0, 0)
    return accounts.TargetCanWork()


def _check_codex_move_target(label: str, threshold: float, readings: CodexAlertPassReadings,
                             now: datetime) -> CodexAlertPassReadings | BlockedHeadReason:
    from scripts.accounts import accounts

    if isinstance(readings.workers, NoWorkersHome):
        return TargetAccountUnavailable(readings.workers.reason)
    try:
        target = accounts.check_codex_target(label, readings.workers.home, repair=False)
    except (accounts.AccountsError, OSError) as error:
        return TargetAccountUnavailable(str(error))
    identity = agent_accounts.KnownCodexAccount(target.home, target.login, target.label)
    target_readings = CodexAlertPassReadings(accounts.CodexWorkersAccount(target.label, target.home),
                                             identity, readings.checked_homes)
    report = selected_codex_report(target_readings, now)
    left = report.weekly_remaining
    stored = _reading_for_account(readings, identity, now)
    last_read = (stored.weekly.at if isinstance(stored, (refusals.FreshReading, refusals.StaleReading))
                 and isinstance(stored.weekly, refusals.ReadingWindow) else NoTargetReading())
    if (report.problem or report.quota_problem or left is None or not 0 <= left <= 100
            or report.weekly_reset is None or report.weekly_reset.tzinfo is None or report.weekly_reset <= now):
        return TargetReadingUnavailable(last_read)
    if left <= threshold:
        return TargetAtOrBelowThreshold(left, threshold)
    capacity = agent_accounts.codex_can_work(report, now, agent_accounts.codex_credits_setting(label))
    if isinstance(capacity, agent_accounts.CodexWorkUnknown):
        return TargetReadingUnavailable(last_read)
    if isinstance(capacity, agent_accounts.CodexWorkExhausted):
        return TargetPreparationRefused("no 5-hour quota or paid credits")
    try:
        refusal = refusals.load().get(refusals.key("codex", target.login))
    except refusals.RefusalsError as error:
        print(f"quota-alert: cannot read target refusals: {error}", file=sys.stderr)
        return TargetPreparationRefused(str(error))
    if refusal is not None and not refusals.resolved(refusal, stored, now):
        return TargetUnresolvedRefusal()
    return target_readings


@dataclass(frozen=True)
class CheckedClaudeWorkersTarget:
    label: str
    assignments: tuple[str, ...]
    registry_digest: str


def _claude_workers_target_label(target: next_moves.ClaudeWorkersTarget | next_moves.DefaultClaudeAccount
                                 ) -> str | TargetAccountUnavailable:
    from scripts.accounts import accounts

    if isinstance(target, next_moves.ClaudeWorkersTarget):
        return target.label
    try:
        return accounts.current_move_account("showrunners")
    except (OSError, ValueError) as error:
        return TargetAccountUnavailable(str(error))


def _check_claude_workers_target(label: str, now: datetime) -> CheckedClaudeWorkersTarget | BlockedHeadReason:
    from scripts.accounts import accounts

    try:
        configuration = models_registry.current_launch_snapshot()
        sections = models_registry.parse_registry(configuration.text)
        assignments = sections.get("assignments", {})
        switched = codex_work(assignments, switchable_only=True, text=configuration.text)
        tasks: set[tuple[str, str]] = set()
        for assignment in switched:
            section, _, task = assignment.partition(".")
            if task:
                tasks.add((section, task))
            else:
                tasks.update((section, name) for name in sections.get(f"{section}.codex", {})
                             if f"{section}.{name}" not in assignments)
        known = refusals.registry_families(sections)
        families = frozenset(refusals.model_family(
            models_registry.launch_settings(section, task, "claude", configuration=configuration).model, known)
            for section, task in sorted(tasks))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"quota-alert: cannot resolve workers move models: {error}", file=sys.stderr)
        return TargetAccountUnavailable("the workers model is unknown")
    if not families or refusals.UNKNOWN_FAMILY in families:
        return TargetAccountUnavailable("the workers model is unknown")
    stale_after = timedelta(minutes=accounts.read_account_settings().whole("usage_stale_minutes"))
    checked = check_claude_move_targets(label, (), "", 0, next_moves.QuotaMeasure.ALL_MODELS,
                                       families, now, stale_after)
    if not isinstance(checked, str):
        return checked[0][1]
    return CheckedClaudeWorkersTarget(checked, tuple(switched), _registry_row_digest(configuration.text))


def _workers_reminder_problem(head: next_moves.WorkersMove, current: str,
                              readings: CodexAlertPassReadings | None, now: datetime) -> str | None:
    target = next_moves.target_label(head)
    if target == current:
        return _reminder_target_problem(target, TargetIsCurrentAccount())
    if isinstance(head.to, next_moves.WorkersToClaude):
        label = _claude_workers_target_label(head.to.account)
        if isinstance(label, TargetAccountUnavailable):
            return _reminder_target_problem(target, label)
        capacity = _check_claude_workers_target(label, now)
        if isinstance(capacity, CheckedClaudeWorkersTarget):
            return None
        if isinstance(capacity, TargetAccountUnavailable) and capacity.reason == "the workers model is unknown":
            return f"{label}: {capacity.reason}"
        return _reminder_target_problem(label, capacity)
    if readings is None:
        return _reminder_target_problem(target, TargetReadingUnavailable(NoTargetReading()))
    checked = _check_codex_move_target(target, head.at_percent, readings, now)
    return None if isinstance(checked, CodexAlertPassReadings) else _reminder_target_problem(target, checked)


def notify_blocked_next_move(group: str, target: str, entry_id: str, reason: BlockedHeadReason,
                             now: datetime) -> bool:
    config = load_config()
    text = blocked_next_move_line(group, target, entry_id, reason)
    return deliver_notice([Job("", recipient, text, "account move blocked")
        for recipient in recipients(config)], now.isoformat())


def workers_entry_pending() -> bool:
    """Read the queued workers entries for this pass."""
    try:
        return any(isinstance(entry, next_moves.WorkersMove)
                   and (not quota_test_role() or not isinstance(entry.to, next_moves.WorkersToClaude))
                   for entry in next_moves.read_next_moves())
    except (OSError, next_moves.NextMoveError) as error:
        print(f"account moves: anomaly: cannot read workers entries: {error}")
        return False


def _discard_queued_family_changes(entries: tuple[next_moves.NextMove, ...]) -> tuple[next_moves.NextMove, ...]:
    """Close the old Claude requests before the next account move can run."""
    kept: list[next_moves.NextMove] = []
    closed: list[str] = []
    for entry in entries:
        if isinstance(entry, next_moves.WorkersMove) and isinstance(entry.to, next_moves.WorkersToClaude):
            closed.append(entry.id)
        else:
            kept.append(entry)
    if not closed:
        return entries
    with state_file() as state:
        for entry_id in closed:
            _close_family_change(state, "scheduled", entry_id)
            _ = state.get("workers_move_notices", {}).pop(entry_id, None)
    remaining = tuple(kept)
    next_moves.write_next_moves(remaining)
    return remaining


def _workers_head_blocked(entry: next_moves.WorkersMove, reason: BlockedHeadReason,
                          now: datetime) -> None:
    fingerprint = blocked_next_move_reason_key(reason)
    with state_file() as state:
        notices = state.setdefault("workers_move_notices", {})
        if notices.get(entry.id) == fingerprint:
            return
        _ = notices.pop(entry.id, None)
    target = next_moves.target_label(entry)
    print(blocked_next_move_line("workers", target, entry.id, reason))
    if notify_blocked_next_move("workers", target, entry.id, reason, now):
        with state_file() as state:
            state.setdefault("workers_move_notices", {})[entry.id] = fingerprint


def _workers_request_replay(history: moves.RecordedAutoEntries, rows: Sequence[moves.MoveEntry]
                            ) -> tuple[moves.RecordedAutoEntries, dict[str, moves.RecordedMoveRequest]]:
    """A request without a result stays due, also when its role write is done: the move was cut."""
    pending: dict[str, moves.RecordedMoveRequest] = {}
    completed: set[str] = set()
    for index, row in enumerate(rows):
        if (row["kind"] != "requested" or row["tool"] != "codex" or row["subject"] != "workers"
                or row.get("cause") != "auto" or not row["why"].startswith("auto: ")):
            continue
        entry_id = row["why"].removeprefix("auto: ")
        later_rows = [later for later in rows[index + 1:] if later["move_id"] == row["move_id"]]
        if later_rows:
            if any(later["kind"] == "confirmed" or later["kind"] == "failed"
                   and later["reason"].startswith("superseded by ") for later in later_rows):
                completed.add(entry_id)
        else:
            pending[entry_id] = row
    return (moves.RecordedAutoEntries((history.entry_ids | completed) - (pending.keys() - completed)),
            {key: request for key, request in pending.items() if key not in completed})


def _start_workers_request(entry: next_moves.WorkersMove, request: moves.RecordedMoveRequest,
                           label: str, now: datetime, journal: Sequence[moves.MoveEntry]) -> bool | None:
    """Write the role and start detached moves; keep the entry until the moves end.

    False: the swap was refused and the entry stays. None: the refusal is not in the journal yet.
    """
    from scripts.accounts import accounts

    try:
        _swap_quota_workers(label, why=request["why"], cause="auto", worker_move_journal=journal)
    except accounts.WorkerMovesStartFailed as error:
        _workers_head_blocked(entry, TargetPreparationRefused(str(error)), now)
        return False
    except (accounts.AccountsError, OSError) as error:
        failure = moves.FailedMove(kind="failed", at=now.isoformat(timespec="seconds"), tool="codex",
            subject="workers", move_id=request["move_id"], reason=str(error))
        # Save the refusal before attempting the journal append. A retry
        # must record it before requested rows can consume log entries.
        with state_file() as state:
            state.setdefault("pending_move_failures", []).append(failure)
        with state_file() as state:
            journal_ready = _retry_pending_move_journal(state)
        _workers_head_blocked(entry, TargetPreparationRefused(str(error)), now)
        return False if journal_ready else None
    return True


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
        _launch_quota_worker_move(target, request["why"] if request else "retry workers move", "auto")


def _workers_next_move_pass(readings: CodexAlertPassReadings, now: datetime) -> WorkersNextMovePass:
    """Run at most one workers entry, locking the log before fallback state."""
    from scripts.accounts import accounts

    history: moves.RecordedAutoEntries | moves.UnreadableMoveJournal = moves.RecordedAutoEntries(frozenset())
    journal: list[moves.MoveEntry] | moves.ReadCurrentMoveJournal = moves.READ_CURRENT_MOVE_JOURNAL
    if not role_map.is_role_map_host():
        evidence = moves.read_replay_evidence()
        if isinstance(evidence, moves.UnreadableMoveJournal):
            return WorkersNextMovePass(readings, evidence)
        return WorkersNextMovePass(readings, evidence.history, evidence.entries)
    try:
        with next_moves.next_moves_lock():
            with state_file() as state:
                if "pending_switch" in state:
                    _ = _complete_pending_claude_switch(state, state["pending_switch"])
                    if "pending_switch" in state:
                        return WorkersNextMovePass(readings, moves.UnreadableMoveJournal())
                journal_ready = _retry_pending_move_journal(state)
            if not journal_ready:
                return WorkersNextMovePass(readings, moves.UnreadableMoveJournal())
            evidence = moves.read_replay_evidence()
            if isinstance(evidence, moves.UnreadableMoveJournal):
                return WorkersNextMovePass(readings, evidence)
            history = evidence.history
            journal = list(evidence.entries)
            history, pending_requests = _workers_request_replay(history, journal)
            entries = next_moves.read_next_moves()
            if quota_test_role():
                entries = _discard_queued_family_changes(entries)
            workers = [entry for entry in entries if isinstance(entry, next_moves.WorkersMove)]
            try:
                _resume_quota_worker_moves(journal)
            except accounts.WorkerMovesStartFailed as error:
                if workers:
                    _workers_head_blocked(workers[0], TargetPreparationRefused(str(error)), now)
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
            kept = tuple(entry for entry in entries if entry.id not in history.entry_ids)
            if kept != entries:
                next_moves.write_next_moves(kept)
            if head.id in history.entry_ids:
                with state_file() as state:
                    _ = state.get("workers_move_notices", {}).pop(head.id, None)
                return WorkersNextMovePass(readings, history, journal)
            cut = pending_requests.get(head.id)
            if cut is not None and role_map.read_role_map().workers == cut["to"]:
                return WorkersNextMovePass(readings, history, journal)
            with state_file() as state:
                fallback = state["fallback"]
                if (isinstance(fallback, AccountCodexQuotaFallback)
                        and isinstance(fallback.hold, ScheduledMoveHold) and now < fallback.hold.until):
                    return WorkersNextMovePass(readings, history, journal)
            owner = readings.selected_account
            report = selected_codex_report(readings, now)
            if (not isinstance(owner, agent_accounts.KnownCodexAccount)
                    or isinstance(readings.workers, NoWorkersHome)
                    or report.problem or report.quota_problem or report.weekly_remaining is None
                    or not math.isfinite(report.weekly_remaining)):
                return WorkersNextMovePass(readings, history, journal)
            threshold = head.at_percent
            for entry in (head,):
                if report.weekly_remaining > entry.at_percent:
                    continue
                if next_moves.target_label(entry) == owner.label:
                    _workers_head_blocked(entry, TargetIsCurrentAccount(), now)
                    continue
                stamp = now.isoformat(timespec="seconds")
                why = f"auto: {entry.id}"
                if isinstance(entry.to, next_moves.WorkersToClaude):
                    label = _claude_workers_target_label(entry.to.account)
                    capacity = label if isinstance(label, TargetAccountUnavailable) else _check_claude_workers_target(label, now)
                    if not isinstance(capacity, CheckedClaudeWorkersTarget):
                        _workers_head_blocked(entry, capacity, now)
                        continue
                    reset = report.weekly_reset
                    if reset is None or reset.tzinfo is None or reset <= now:
                        continue
                    note = CodexQuotaAccountNote(note_file.note_path(owner.label),
                        {"weekly_remaining_usage": str(report.weekly_remaining), "resets": reset.isoformat()}, owner.label)
                    with state_file() as state:
                        fallback = state["fallback"]
                        if (isinstance(fallback, AccountCodexQuotaFallback)
                                and isinstance(fallback.hold, ScheduledMoveHold) and now < fallback.hold.until):
                            continue
                        result = switch_to_claude(state, note, stamp, owner, hold=ScheduledMoveHold(reset), why=why,
                                                  claude_account=entry.to.account, checked=capacity)
                        journal_ready = "pending_routing" not in state
                    if not journal_ready:
                        return WorkersNextMovePass(readings, moves.UnreadableMoveJournal(), journal)
                    if isinstance(result, CodexWorkSwitchFailed):
                        _workers_head_blocked(entry, TargetPreparationRefused(result.cause), now)
                    if not isinstance(result, CodexWorkMovedToClaude):
                        continue
                else:
                    target_readings = _check_codex_move_target(entry.to.label, threshold, readings, now)
                    if not isinstance(target_readings, CodexAlertPassReadings):
                        _workers_head_blocked(entry, target_readings, now)
                        continue
                    target_label = entry.to.label
                    if entry.id in pending_requests:
                        request = pending_requests[entry.id]
                    else:
                        move_id = uuid.uuid4().hex
                        new_request: moves.RequestedMove = {"kind": "requested", "scope": "group",
                            "at": stamp, "tool": "codex", "subject": "workers", "move_id": move_id,
                            "cause": "auto", "why": why, "from": owner.label, "to": target_label, "window": "weekly"}
                        moves.append_move(new_request)
                        journal.append(new_request)
                        request = new_request
                    finished = _start_workers_request(entry, request, target_label, now, journal)
                    if finished is None:
                        return WorkersNextMovePass(readings, moves.UnreadableMoveJournal(), journal)
                    if not finished:
                        continue
                    return WorkersNextMovePass(target_readings, history, journal)
                next_moves.write_next_moves(tuple(saved for saved in kept if saved.id != entry.id))
                with state_file() as state:
                    _ = state.get("workers_move_notices", {}).pop(entry.id, None)
                return WorkersNextMovePass(readings, history, journal)
    except (OSError, next_moves.NextMoveError, accounts.AccountsError) as error:
        print(f"account moves: workers pass failed: {error}")
    return WorkersNextMovePass(readings, history, journal)


def refusal_push(note: AgentNote, switch: CodexQuotaFallback, failed: str | None, already: bool) -> QuotaNotice:
    """The one direct user message sent when Codex refuses this episode."""
    from scripts.notify.push_texts import render

    if not isinstance(switch, NoCodexQuotaFallback):
        verb = "had already moved" if already else "moved"
        outcome = f"New work {verb} to Claude, the other coding assistant"
    elif failed:
        outcome = "New work could not move to Claude, the other coding assistant"
    else:
        outcome = "No delegated work needed to move to Claude, the other coding assistant"
    name = note.label
    credits = credit_line(note).replace(f" on {name}", "")
    if not isinstance(switch, NoCodexQuotaFallback) or not failed:
        return QuotaStatusNote(name, f"Codex refused work on {name}. {credits} {outcome}.")
    return UserPush(name, render("quota.codex_refused", account=name))


@dataclass(frozen=True)
class RelayOnceKey:
    value: str


def relay(recipient: str, text: str, key: str | RelayOnceKey | None) -> str | None:
    """Deliver text to one session; None when it arrived, otherwise why not."""
    timeout = conf.read("accounts").whole("quota_relay_timeout_seconds") - KILL_GRACE
    command = session_send.send_argv("--to", recipient, "--from", "quota_alert", "--timeout", str(timeout))
    if isinstance(key, RelayOnceKey):
        command.extend(("--key", key.value, "--once-per-key"))
    elif key:
        command.extend(("--key", key))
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
        return token_expiry.allowed(push_id)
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
    if _manual_family_selection():
        candidates = [chosen.earliest_reset.at] if isinstance(chosen.earliest_reset, accounts.EarliestReset) else []
        if source_reset:
            reset = datetime.fromisoformat(source_reset)
            if reset.tzinfo is not None and reset > now:
                candidates.append(reset)
        waiting = "When credits run out, workers wait for Codex capacity."
        return (f"{waiting} Earliest reset {reset_display(refusals.KnownReset(min(candidates)))}."
                if candidates else waiting)
    return f"When they run out, Codex work moves to Claude, the other coding assistant, until {reset_display(chosen.earliest_reset)}."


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


def _freshest_claude_weekly(local: usage_store.StoredUsage, mac: usage_store.StoredUsage,
                           now: datetime, stale_after: timedelta) -> refusals.FreshReading | refusals.NoReading:
    readings = (refusals.usage_reading_with_age("claude", usage, now, stale_after) for usage in (local, mac))
    # Prefer a reading above zero when the observation times are equal.
    return max((reading for reading in readings if isinstance(reading, refusals.FreshReading)),
               default=refusals.NoReading(), key=lambda reading: (reading.weekly.at, reading.weekly.left != 0))


class ClaudeStopReadingChanged(Enum):
    CHANGED = "the stop no longer has the weekly reading that authorized it"


@dataclass(frozen=True)
class ExhaustedClaudeAccount:
    login: str
    label: str
    source: refusals.FreshReading
    mac_usage: usage_store.StoredUsage
    stale_after: timedelta

    def current_reset(self, now: datetime) -> (
        refusals.KnownReset | refusals.NoClaudeWeeklyCreditBlock | ClaudeStopReadingChanged
    ):
        credits = agent_accounts.claude_credits_setting(self.label)
        if not isinstance(credits, agent_accounts.CreditsOff):
            return refusals.NoClaudeWeeklyCreditBlock()
        newest = _freshest_claude_weekly(usage_store.load().get(self.login, {}), self.mac_usage, now, self.stale_after)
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


def enforce_claude_credit_use(notes: Sequence[AgentNote], selection: ClaudeAccountsInUse, *,
                              clock: Callable[[], datetime] = _utc_now) -> list[str]:
    """Stop verified Claude processes under natedev's group selection claims."""
    if sys.platform == "darwin" or not role_map.is_role_map_host():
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
    mac_available = accounts.is_mac_stop_authority()
    mac_usage: dict[str, usage_store.StoredUsage] = {}
    log: list[str] = []
    if mac_available:
        try:
            mac_usage = accounts.read_mac_claude_weekly(off)
        except (OSError, ValueError, subprocess.SubprocessError):
            mac_available = False
            log.append("quota-alert: Mac Claude usage unavailable; Mac stops deferred until the next pass.")
    usage = usage_store.load()
    now = clock()
    exhausted: dict[str, ExhaustedClaudeAccount] = {}
    for login, (label, credits) in off.items():
        peer = mac_usage.get(login, {})
        reading = _freshest_claude_weekly(usage.get(login, {}), peer, now, stale_after)
        if (isinstance(reading, refusals.FreshReading)
                and isinstance(refusals.claude_weekly_credit_block(credits, reading, now), refusals.KnownReset)):
            exhausted[login] = ExhaustedClaudeAccount(login, label, reading, peer, stale_after)
    if not exhausted:
        return log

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
    if mac_available:
        log.extend(_stop_exhausted_claude_on_mac(exhausted.values(), clock))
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


def _stop_exhausted_claude_on_mac(exhausted: Collection[ExhaustedClaudeAccount],
                                 clock: Callable[[], datetime]) -> list[str]:
    log: list[str] = []
    for evidence in exhausted:
        with _claim_groups(_groups_on_accounts((evidence.label,))) as busy:
            if not _stop_one_exhausted_claude_on_mac(evidence, clock, busy, log):
                break
    return log


def _stop_one_exhausted_claude_on_mac(evidence: ExhaustedClaudeAccount, clock: Callable[[], datetime],
                                     busy_groups: frozenset[role_map.ClaudeGroup], log: list[str]) -> bool:
    """Stop one account's processes on the Mac; give False when the Mac did not answer."""
    selections = role_map.read_role_map(fresh=True).groups
    label = evidence.label
    prepared: frozenset[role_map.ClaudeGroup] = frozenset(
        group for group in role_map.CLAUDE_GROUPS
        if isinstance(selected := cast(role_map.StoredGroupSelection | str | None, selections.get(group)), dict)
        and selected.get("source_account") == label and selected["label"] != label)
    protection = _claude_move_protection(busy_groups | prepared)
    for home in (f".{label}", ".claude"):
        now = clock()
        reset = evidence.current_reset(now)
        if not isinstance(reset, refusals.KnownReset):
            break
        weekly_zero = codex_hard_stop.WeeklyZero("Claude", evidence.login, evidence.source.weekly.at)
        request = codex_hard_stop.MacClaudeStopRequest(home, weekly_zero, protection)
        lease = role_map.RequestChannelLease((reset.at - now).total_seconds())
        try:
            text = role_map.ssh_role_map(("claude-stop-local", request.encode()), machine="mac", lease=lease)
            report = codex_hard_stop.decode_mac_stop_report(text)
        except role_map.RemoteCommandRefused:
            log.append(f"quota-alert: {label}: Mac stop not done for {home}; retry next pass.")
            continue
        except (OSError, ValueError, subprocess.SubprocessError):
            log.append(f"quota-alert: {label}: Mac stop not confirmed for {home}; retry next pass.")
            return False
        _log_account_stop(f"{label} on mac", report)
        if report.failures or report.awaiting_exit or report.unverified:
            log.append(f"quota-alert: {label}: Mac stop incomplete for {home}; retry next pass.")
    return True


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
    from scripts.herdr import herdr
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
                native = herdr.native_process(leader.pid, "codex")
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
            if not recovery:
                state = locks.enter_context(state_file(stop_on_mode_entry=False))
                if (agent_accounts.codex_account(owner.home) != owner or not _weekly_zero_stop_due(
                        state, owner, clock, agent_accounts.codex_credit_accounts())):
                    raise AccountStopDeferred
                if locks.enter_context(accounts.hold_workers_move_for_stop()) is not file_lock.LockResult.ACQUIRED:
                    raise AccountStopDeferred
            exits: dict[ProcessLifetime, list[PendingProcessExit]] = {}
            for process in processes:
                lifetime = process.member.lifetime
                selected[lifetime.pid] = lifetime
                exits.setdefault(process.leader, []).append(PendingProcessExit(pid=lifetime.pid, start=lifetime.start))

            sessions = {leader: codex_hard_stop.leader_session(owner.home, leader) for leader in exits}
            known_sessions = {session.session for session in sessions.values()
                              if isinstance(session, codex_hard_stop.RecordedCodexSession)}
            try:
                targets = _capture_account_workers(owner.home, known_sessions, include_unknown=any(
                    isinstance(session, codex_hard_stop.CodexSessionUnreadable) for session in sessions.values()),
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


def _stop_codex_on_mac(owner: agent_accounts.KnownCodexAccount, clock: Callable[[], datetime]) -> bool:
    """Stop the Mac Codex processes of an account natedev found at zero; return True when none is left."""
    now = clock()
    reading = refusals.stored_reading("codex", owner.login, now)
    weekly = reading.weekly if isinstance(reading, (refusals.FreshReading, refusals.StaleReading)) else None
    if not isinstance(weekly, refusals.ReadingWindow):
        return False
    if weekly.left != 0 or not isinstance(weekly.reset, refusals.KnownReset) or weekly.reset.at <= now:
        return True
    request = codex_hard_stop.MacCodexStopRequest(codex_hard_stop.WeeklyZero("Codex", owner.login, weekly.at))
    lease = role_map.RequestChannelLease((weekly.reset.at - now).total_seconds())
    try:
        text = role_map.ssh_role_map(("codex-stop-local", request.encode()), machine="mac", lease=lease)
        report = codex_hard_stop.decode_mac_stop_report(text)
    except role_map.RemoteCommandRefused:
        print(f"quota-alert: {owner.label}: Mac Codex stop not done; retry next pass.", flush=True)
        return False
    except (OSError, ValueError, subprocess.SubprocessError):
        print(f"quota-alert: {owner.label}: Mac Codex stop not confirmed; retry next pass.", flush=True)
        return False
    _log_account_stop(f"{owner.label} on mac", report)
    if report.failures or report.awaiting_exit or report.unverified:
        print(f"quota-alert: {owner.label}: Mac Codex stop incomplete; retry next pass.", flush=True)
        return False
    return True


def _end_weekly_zero_tracking(stopped: list[agent_accounts.KnownCodexAccount]) -> None:
    """Stop tracking each account whose stops all reported done."""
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
            resolved = [request for request in cleanups.values() if request["home"] == str(home)
                        and "owner_session" in request and not request.get("completed")]
            for token, saved in cleanups.items():
                if saved["home"] != str(home) or saved != pending.get(token):
                    continue
                owner = _pending_worker_owner(saved)
                session = owners.get(ProcessLifetime(**owner["leader"]))
                if session is None:
                    saved["unreadable_owner"] = owner["leader"]
                    continue
                _ = saved.pop("pending_owner", None)
                _ = saved.pop("unreadable_owner", None)
                _ = saved.setdefault("signalled_leaders", [owner["leader"]])
                if "candidates" in owner:
                    saved["workers"] = [target for target in owner["candidates"] if target["session"] == session]
                owned.setdefault(session, {})[token] = owner["leader"]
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
    from scripts.accounts import accounts

    with state_file(stop_on_mode_entry=False) as state:
        credit_accounts = agent_accounts.codex_credit_accounts()
        yield state, credit_accounts
        existing = set(state.get("weekly_zero_stop_cleanups", {}))
        exhausted = _exhausted_codex_accounts(state, readings, clock, credit_accounts)

    # Keep an account tracked until each stop reports done, so a stale reading still retries.
    local = {owner: _stop_codex_account(owner, clock) for owner in exhausted}
    incomplete: set[agent_accounts.KnownCodexAccount] = set()
    if exhausted and accounts.is_mac_stop_authority():
        incomplete.update(owner for owner in exhausted if not _stop_codex_on_mac(owner, clock))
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
                      now: datetime, *, state: State, owner: agent_accounts.KnownCodexAccount,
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
    if (isinstance(chosen, accounts.PickedAccount) and not workers_queued
            and isinstance(state["fallback"], NoCodexQuotaFallback)):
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
    if _manual_family_selection():
        _ = _start_no_worker_mode(state, codex_can_work(report, now, credits), chosen)
        return ZeroEpisodeNotice(id="quota.codex_workers_stay", values={"account": label, "wait_until": until.isoformat()})
    note = CodexQuotaAccountNote(note_file.note_path(label), {"weekly_remaining_usage": "0", "resets": reset.isoformat()}, label)
    switched = switch_to_claude(state, note, stamp, owner, hold=CreditsOffHold(until))
    _ = _start_no_worker_mode(state, codex_can_work(report, now, credits), chosen)
    if isinstance(switched, CodexWorkSwitchFailed):
        return ZeroEpisodeNotice(id="quota.codex_refused", values={"account": label})
    return ZeroEpisodeNotice(id="quota.codex_workers_stay", values={"account": label, "outcome": _self_actualize_outcome()})


def _self_actualize_outcome() -> str:
    """Give the workers-stay outcome when no-worker mode starts."""
    return f"we're in self-actualize mode; worker work moves to {_units_account()}"


def _units_account() -> str:
    """Name the Claude account of the units group. Never raise: unknown gives generic words."""
    from scripts.accounts import accounts

    try:
        label = accounts.group_label(accounts.group_accounts(), "units")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return "the units account"
    parsed = note_file.parse_account_label(label) if isinstance(label, str) else None
    if isinstance(parsed, note_file.NumberedAccountLabel) and parsed.tool == "claude":
        return parsed.label
    return "the units account"


@dataclass(frozen=True)
class WorkersWaitObservation:
    paused: bool
    weekly_reset: str
    now: datetime


def _manual_workers_stay(wait_until: str, observation: WorkersWaitObservation, *,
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
    destination = ("" if balance_text == "unlimited" or _manual_family_selection()
                   else _credits_destination(_zero_destination(label, now), now))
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
    return ZeroEpisodeNotice(id="quota.codex_credits_forecast", values={"account": label, "horizon": horizon, "forecast": forecast, "destination": destination})


def _current_notice(label: str, notice: ZeroEpisodeNotice, credit_accounts: frozenset[str],
                    *, observation: WorkersWaitObservation, workers_queued: bool = False) -> ZeroEpisodeNotice:
    """Copy pending facts for rendering; never persist the queued advice overlay."""
    values = dict(notice["values"])
    if "file" in values:
        values["file"] = note_file.note_name(label)
    manual = _manual_family_selection()
    saved_wait = notice["id"] == "quota.codex_workers_stay" and "wait_until" in values
    if saved_wait or manual and notice["id"] in ("quota.codex_workers_stay", "quota.codex_refused"):
        # Legacy zero episodes used the refusal template for a failed family edit.
        outcome = _manual_workers_stay(values.get("wait_until", observation.weekly_reset), observation,
                                       workers_queued=workers_queued)
        return ZeroEpisodeNotice(id="quota.codex_workers_stay", values={"account": label, "outcome": outcome})
    if notice["id"] == "quota.codex_workers_stay":
        # An episode saved before the one-line text also holds reset, reason and fallback, and old outcome words.
        outcome = values["outcome"]
        if outcome == "work could not move":
            return ZeroEpisodeNotice(id="quota.codex_refused", values={"account": values["account"]})
        outcome = {"work moves to Claude": _self_actualize_outcome(),
                   "workers wait for their next entry": QUEUED_WORKERS_OUTCOME}.get(outcome, outcome)
        values = {"account": values["account"], "outcome": outcome}
    if notice["id"] == "quota.paid_credits":
        from scripts.notify.push_catalog import remaining_credit_accounts

        values["credit_accounts"] = remaining_credit_accounts(label, credit_accounts)
        if workers_queued:
            del values["next_reset"]
            return ZeroEpisodeNotice(id="quota.paid_credits_queued", values=values)
    if workers_queued and notice["id"] == "quota.codex_credits_forecast":
        values["destination"] = "When credits run out, workers wait for the account move you queued."
    elif manual and notice["id"] == "quota.codex_credits_forecast":
        values["destination"] = ("" if values["horizon"] == "have no limit" else
                                 _credits_destination(_zero_destination(label, observation.now), observation.now,
                                                      source_reset=observation.weekly_reset))
    return ZeroEpisodeNotice(id=notice["id"], values=values)


def _codex_zero_alert(config: Config, readings: CodexAlertPassReadings, clock: Callable[[], datetime],
                      history: moves.RecordedAutoEntries | moves.UnreadableMoveJournal) -> list[str]:
    from scripts.accounts import accounts
    from scripts.notify.push_texts import render

    del config

    identity = readings.selected_account
    pushes: list[tuple[QuotaNote, Literal["phone", "forecast_phone"], str]] = []
    log: list[str] = []
    manual = _manual_family_selection()
    with _weekly_zero_state(readings, clock) as (state, credit_accounts):
        now = clock()
        selected = _selected_codex_reading(readings, now)
        report = selected.report
        stamp = now.isoformat(timespec="seconds")
        reset = report.weekly_reset
        at_zero = (not report.problem and not report.quota_problem and report.weekly_remaining == 0
                   and reset is not None and reset.tzinfo is not None and reset > now)
        workers_queued = workers_entry_pending()
        fallback = state["fallback"]
        if (isinstance(fallback, AccountCodexQuotaFallback) and isinstance(fallback.hold, ScheduledMoveHold)
                and now < fallback.hold.until):
            return log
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
            notice = _zero_open_notice(label, report, setting, now, state=state, owner=identity,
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
                and isinstance(setting, agent_accounts.CreditsOn) and not workers_queued
                and isinstance(state["fallback"], NoCodexQuotaFallback)):
            reconsidered = _zero_open_notice(label, report, setting, now, state=state, owner=identity,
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
            changed = _zero_open_notice(label, report, setting, now, state=state, owner=identity,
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
            if manual:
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
            saved_notice = episode["notice"]
            if not manual and "wait_until" not in saved_notice["values"]:
                episode["notice"] = current_notice(saved_notice)
            notice = current_notice(episode["notice"], queued=workers_queued)
            if (notice["id"] == "quota.codex_workers_stay"
                    and episode["notice"]["values"].get("outcome") == QUEUED_WORKERS_OUTCOME and workers_queued
                    and notice["values"]["outcome"] == QUEUED_WORKERS_OUTCOME
                    and isinstance(history, moves.RecordedAutoEntries)):
                try:
                    head = _first_workers_move(history)
                except next_moves.NextMoveError:
                    head = None
                if head is not None:
                    problem = _workers_reminder_problem(head, label, readings, now)
                    if problem is not None:
                        notice["values"]["outcome"] = problem
                    else:
                        notice = None
            if notice is not None and (notice["id"] != "quota.codex_refused" or (
                    not workers_queued and isinstance(accounts.pick("codex", now), accounts.NoAccountWithRoom))):
                rendered = render(notice["id"], **notice["values"])
                if manual and existing_episode and notice["id"] == "quota.codex_workers_stay":
                    log.append(f"quota zero {label}: {rendered.title}")
                pushes.append((QuotaNote(label, rendered), "phone", episode["since"]))
        fresh_forecast: ZeroEpisodeNotice | None = None
        if (at_zero and isinstance(selected, CodexHomeReading) and episode["credits"] == "on"
                and now - datetime.fromisoformat(episode["forecast_at"]) >= timedelta(hours=1)):
            notice = _credits_forecast_notice(label, selected, now)
            current = current_notice(notice, queued=workers_queued)
            rendered = render(current["id"], **current["values"])
            forecast_log = f"quota credits forecast {label}: {rendered.title}\n{rendered.body}"
            if manual and current["values"]["destination"]:
                forecast_log += f"\n{current['values']['destination']}"
            log.append(forecast_log)
            episode["forecast_at"] = stamp
            if "forecast_phone" not in episode:
                episode["forecast_phone"] = "due"
                episode["forecast_notice"] = notice
                fresh_forecast = current
        if episode.get("forecast_phone") == "due" and "forecast_notice" in episode:
            if not manual:
                episode["forecast_notice"] = current_notice(episode["forecast_notice"])
            notice = fresh_forecast if manual and fresh_forecast is not None else current_notice(
                episode["forecast_notice"], queued=workers_queued)
            rendered = render(notice["id"], **notice["values"])
            if manual and fresh_forecast is None and notice["values"]["destination"]:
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


def _send_claude_expiry(note: AgentNote, readings: list[run_out.Reading],
                        now: datetime, threshold: ClaudeExpiryThreshold) -> list[str]:
    from scripts.accounts import accounts
    from scripts.notify.push_texts import render

    left, reset = note_file.remaining(note), reset_time(note.get("resets"))
    if (not note_file.in_use(note) or not isinstance(reset, note_file.KnownReset) or reset.value <= now
            or left is None or not 0 < left <= 100):
        return []
    current = _expiry_current_reading(note, readings, now, left)
    if current is None or current.used_percent < 100 - threshold.percent:
        return []
    forecast = weekly_forecast(readings, now, reset.value, current=current)
    if forecast is None or forecast.empty_at is None:
        return []
    label = note.label
    roles = note.get_list("role")
    try:
        coverage = _claude_move_coverage(label, roles, now)
        if roles and not coverage.uncovered:
            return []
    except next_moves.NextMoveError:
        return []
    if silence.active() or not alert_allowed("quota.claude_expiry"):
        return []
    zone = user_zone()
    empty_at = forecast.empty_at.astimezone(zone)
    local_now = now.astimezone(zone)
    # Use the preceding date for future forecasts to keep the weekday and time.
    reference = empty_at - timedelta(days=1) if empty_at.date() > local_now.date() else local_now
    display = accounts.compact_account_time(empty_at, zone, reference)
    push = render("quota.claude_expiry", account=label, roles=coverage.roles_text(), empty_at=display)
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
                        and reset.value - previous_reset.value < MIN_NEW_WEEKLY_RESET_SHIFT):
                    return []
            attempt = ClaudeExpiryAttempt(weekly_reset=reset.value.isoformat(),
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


def _token_retry_due(attempt: TokenDeliveryAttempt, now: datetime) -> bool:
    last = reset_time(attempt["attempted_at"])
    return not attempt["delivered"] and (not isinstance(last, note_file.KnownReset) or now >= last.value + timedelta(days=1))


def _deliver_token_attempt(push: RenderedPush, attempt: TokenDeliveryAttempt, *,
                           expiry_slot: str | None = None) -> list[str]:
    delivery = tell_user(push)
    if not isinstance(delivery, PushUnconfirmed):
        with state_file() as state:
            alerts = state.get("token_expiry_alerts", {})
            current = state.get("mac_token_login_claim") if expiry_slot is None else alerts.get(expiry_slot)
            if current is not None and current == attempt:
                if isinstance(delivery, PushSent):
                    current["delivered"] = True
                elif expiry_slot is None:
                    _ = state.pop("mac_token_login_claim", None)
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


def _send_mac_token_login(now: datetime, zone: tzinfo) -> list[str]:
    from scripts.notify.push_texts import render

    with state_file() as state:
        token = mac_fallback_token.read()
        if not isinstance(token, mac_fallback_token.MacFallbackToken) or not token.recently_checked(now):
            return []
        failure = token.active_login_failure(now)
        if not isinstance(failure, datetime):
            return []
        previous = state.get("mac_token_login_claim")
        if previous is not None:
            claimed_made = reset_time(previous["made"])
            if isinstance(claimed_made, note_file.KnownReset) and claimed_made.value > token.made:
                return []
            if isinstance(claimed_made, note_file.KnownReset) and claimed_made.value == token.made:
                claimed_failure = reset_time(previous["failure"])
                if isinstance(claimed_failure, note_file.KnownReset):
                    if failure < claimed_failure.value:
                        return []
                    good = token.last_good_use
                    if not isinstance(good, datetime) or good <= claimed_failure.value:
                        if not _token_retry_due(previous, now):
                            return []
                        failure = claimed_failure.value
        claim = MacTokenLoginClaim(made=token.made.isoformat(), failure=failure.isoformat(),
                                  attempted_at=now.isoformat(), delivered=False)
        state["mac_token_login_claim"] = claim
    time = failure.astimezone(zone).strftime(WEEKLY_EMPTY_FORMAT)
    return _deliver_token_attempt(render(token_expiry.MAC_LOGIN_ID, time=time), claim)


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
    mac = mac_fallback_token.read()
    if isinstance(mac, mac_fallback_token.MacFallbackToken) and mac.recently_checked(now):
        if isinstance(mac.active_login_failure(now), datetime):
            log += _send_mac_token_login(now, zone)
        tokens.insert(0, (token_expiry.mac_token(mac, mac_fallback_token.Unknown.VALUE), mac.made.isoformat()))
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
        end_date = token.end_date(zone)
        if lead is not None and end_date is not None:
            push = render(token_expiry.EXPIRY_ALERT_ID, token=token.name, date=end_date.isoformat())
            log += _send_token_expiry(push, f"{token.key}/{lead}", event, now)
    return log


def _alert_for_saved_readings(notes: list[AgentNote], now: datetime, selection: ClaudeAccountsInUse,
                              codex_readings: CodexAlertPassReadings, clock: Callable[[], datetime]) -> list[str]:
    stamp = now.isoformat(timespec="seconds")
    config = load_config()
    threshold = config["threshold_percent"]
    pushes: list[UserPush] = []
    workers_pass = _workers_next_move_pass(codex_readings, now)
    workers_history = workers_pass.history
    codex_readings = workers_pass.readings
    log = _codex_zero_alert(config, codex_readings, clock, workers_history)
    log += enforce_claude_credit_use(notes, selection, clock=clock)
    with state_file() as state:
        episodes = state["episodes"]
        _ = close_recovered(state, notes, threshold, selection, now, codex_readings)
        if _manual_family_selection():
            back = NoCodexFallbackRestoration()
            codex_readings = _recover_manual_workers(state, now, codex_readings, journal=workers_pass.journal)
        else:
            back = switch_back(state, now, codex_readings, journal=workers_pass.journal)
            codex_readings = _readings_after_restoration(codex_readings, back)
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
                push = (claude_next_move_push(note, selection, now) if note.tool == "claude"
                        else codex_next_move_push(note, state["fallback"], now, history=workers_history, readings=codex_readings))
                if isinstance(push, UserPush):
                    pushes.append(push)
                else:
                    log.append(f"quota status {name}: {push.text}")
    if isinstance(back, SwitchBack):
        log.append(f"switch to claude undone: {back.describe()}")
    expiry_threshold = _claude_expiry_threshold() if _claude_quota_sender() else NoClaudeExpiryThreshold.UNAVAILABLE
    with ThreadPoolExecutor() as pool:
        push_futures = [pool.submit(tell_user, push.rendered) for push in pushes]
        expiry_futures = []
        if isinstance(expiry_threshold, ClaudeExpiryThreshold) and not silence.active():
            readings = run_out.read_readings(run_out.READINGS_LOG)
            expiry_futures = [pool.submit(_send_claude_expiry, note, readings.get(note.label, []), now, expiry_threshold)
                              for note in notes if note.tool == "claude"]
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


@dataclass
class CodexQuotaAccountNote:
    path: Path
    fields: dict[str, str]
    label: str
    tool: str = "codex"

    def get(self, key: str) -> str | None:
        return self.fields.get(key)

    def get_list(self, key: str) -> tuple[str, ...]:
        del key
        return ()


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
    quota_notice: QuotaNotice
    notice: KnownRefusalNotice
    failures_to_stamp: tuple[str, ...]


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
class RoutedRefusal:
    lines: list[str]
    outcome: RefusalOutcome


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
    test_role = quota_test_role()
    now = now or datetime.now(timezone.utc)
    readings = resolve_codex_readings(selection, now=now)
    routed = _route_refusal(notes, refusing_account, now, readings=readings, window=window, refused_at=refused_at)
    if isinstance(routed, RefusalNotHandled):
        return routed
    if not isinstance(stopped, StoppedWorker):
        return RefusalRecordedAndRouted(routed.lines)
    key = (RelayOnceKey(f"quota-refusal:{stopped.worker}:{refused_at.at.astimezone(timezone.utc).isoformat()}")
           if test_role and isinstance(refused_at, RefusedAt) else None)
    error = relay(f"session:{stopped.session_id}", stopped_worker_relay(stopped.worker, routed.outcome), key)
    prefix = f"quota relay {stopped.worker} -> {stopped.session_id}: "
    if not error:
        return RefusalRecordedAndRouted([f"{prefix}sent", *routed.lines])
    if test_role and error.startswith("QUEUED:"):
        return RefusalRecordedAndRouted([f"{prefix}{error}", *routed.lines])
    return RefusalNotHandled([f"{prefix}not delivered: {error}", *routed.lines])


def _route_refusal(notes: list[AgentNote], refusing_account: agent_accounts.RefusingCodexAccount,
                   now: datetime, *, readings: CodexAlertPassReadings, window: refusals.RefusalWindow,
                   refused_at: RefusedAt | RefusalTimeUnknown) -> RoutedRefusal | RefusalNotHandled:
    """Record a provider refusal and apply the current quota policy."""
    from scripts.accounts import accounts

    manual = _manual_family_selection()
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
                + f"{refusing_account.reason}." + ("" if manual else " Nothing switched to Claude."))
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
    note = next((note for note in notes if note.tool == "codex"
                 and (note.get("login") or "").casefold() == refusing_account.login.casefold()),
                CodexQuotaAccountNote(note_file.note_path(name), {}, name))
    pending_head = workers_entry_pending()
    selected = readings.selected_account
    account_status = ("the outgoing account" if isinstance(selected, agent_accounts.KnownCodexAccount)
                      else "an account whose worker selection is unknown")
    transition_line = ""
    no_room = ""
    no_codex_destination = False
    source_reset = reset
    if manual and isinstance(reset, refusals.KnownReset) and reset.at <= now:
        source_reset = refusals.NoResetKnown()
    next_reset = source_reset
    with state_file() as state:
        if "pending_switch" in state:
            _ = _complete_pending_claude_switch(state, state["pending_switch"])
        current_workers = readings.workers if manual else accounts.role_account("workers")
        owns_role = (not isinstance(current_workers, NoWorkersHome) and current_workers.home == refusing_account.home
                     and isinstance(selected, agent_accounts.KnownCodexAccount) and selected.home == refusing_account.home
                     and selected.login.casefold() == refusing_account.login.casefold()
                     and not isinstance(readings.workers, NoWorkersHome)
                     and selected.home == readings.workers.home)
        if owns_role and not isinstance(readings.workers, NoWorkersHome):
            readiness = codex_can_work(selected_codex_report(readings, now), now,
                                       agent_accounts.codex_credits_setting(readings.workers.label))
            entries = moves.read_moves()
            if manual and pending_head:
                spare = accounts.pick("codex", now, exclude=frozenset({readings.workers.label}), keep=accounts.NoKeep())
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
                return RoutedRefusal([f"workers wait for their queued move; {name} refusal recorded" if manual else
                                      f"workers next entry is pending; {name} refusal recorded without a fallback move"], outcome)
            else:
                if isinstance(readiness, CodexWorkAvailable):
                    line = f"{name} refused work; its allowance or paid credits can still serve workers."
                    return RoutedRefusal([line if manual else line + " Nothing switched to Claude."], outcome)
                chosen = accounts.pick("codex", now, exclude=frozenset({readings.workers.label}), keep=accounts.NoKeep())
                if isinstance(chosen, accounts.PickedAccount):
                    move_id = uuid.uuid4().hex
                    reason = f"{name} refused ({window_name} limit until {reset_display(reset)})"
                    request: moves.RequestedMove = {"kind": "requested", "scope": "group", "at": stamp, "tool": "codex",
                        "subject": "workers", "move_id": move_id, "from": readings.workers.label, "to": chosen.label,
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
                        if not manual:
                            no_room += "; using Claude fallback"
                    else:
                        transition_line = f"workers moved from {name} to {chosen.label}: {reason}"
                        outcome = WorkersMoved(chosen.label)
                else:
                    no_codex_destination = True
                    closed = {entry["move_id"] for entry in entries if entry["kind"] == "room again"}
                    pending = any(entry["tool"] == "codex" and entry["subject"] == "workers" and entry["kind"] == "no room"
                                  and entry["move_id"] not in closed for entry in entries)
                    if not pending:
                        moves.append_move(moves.NoRoomMove(kind="no room", at=stamp, tool="codex", subject="workers",
                            move_id=uuid.uuid4().hex, earliest_reset=chosen.earliest_reset.at.isoformat()
                            if isinstance(chosen.earliest_reset, accounts.EarliestReset) else ""))
                    no_room = accounts.no_room_line("codex", chosen)
                    if manual:
                        next_reset = _earlier_future_reset(source_reset, chosen.earliest_reset, now)
                    if _start_no_worker_mode(state, readiness, chosen):
                        outcome = NO_WORKER_MODE_STARTED
        if pending_head and not transition_line:
            return RoutedRefusal([f"workers wait for their queued move; {name} refusal recorded" if manual else
                                      f"workers next entry is pending; {name} refusal recorded without a fallback move"], outcome)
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
            if manual:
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
                delivery = RefusalNoticeDelivery(log, push, notice, ())
            else:
                fallback = state["fallback"]
                try:
                    already = (not isinstance(fallback, NoCodexQuotaFallback)
                               and not codex_work(registry_assignments()))
                except OSError:
                    already = False
                log: list[str] = [no_room] if owns_role else []
                if owns_role and not already:
                    if episode is not None:
                        _ = episode.pop("switch_failed", None)
                    _ = notice.pop("switch_failed", None)
                    log.append(switch_to_claude(state, note, stamp, refusing_account).log_line())
                    fallback = state["fallback"]
                elif owns_role:
                    log.append(f"{name} refused work for quota; assignments already use Claude")
                else:
                    log.append(f"{name} refused work for quota on {account_status}; nothing switched")
                moved = owns_role and not already and isinstance(fallback, AccountCodexQuotaFallback)
                failed = None
                if owns_role:
                    failed = notice.get("switch_failed") or (episode.get("switch_failed") if episode is not None else None)
                    push = refusal_push(note, fallback, failed, already)
                    if isinstance(push, UserPush) and not no_codex_destination:
                        return RoutedRefusal(log, outcome)
                else:
                    text = f"Codex refused work on {name}, {account_status}. Nothing switched to Claude."
                    status = QuotaStatusNote(name, text)
                    if "push" not in notice:
                        log.append(f"quota status {status.name}: {status.text}")
                        notice["push"] = stamp
                    return RoutedRefusal(log, outcome)
                new_failure = owns_role and not already and failed is not None and failed not in notice.get("failure_pushes", [])
                if not moved and not new_failure and ("push" in notice or episode is not None and "refusal_push" in episode):
                    return RoutedRefusal(log, outcome)
                delivery = RefusalNoticeDelivery(log, push, notice, (failed,) if failed is not None else ())
    if isinstance(delivery, WorkersTransitionDelivery):
        return RoutedRefusal([delivery.text], outcome)
    log = delivery.lines
    quota_notice = delivery.quota_notice
    if isinstance(quota_notice, QuotaStatusNote):
        log.append(f"quota status {quota_notice.name}: {quota_notice.text}")
    else:
        push_delivery = tell_user(quota_notice.rendered)
        log.append(f"quota refusal {name} -> user: {_push_outcome(push_delivery)}")
        if not isinstance(push_delivery, PushSent):
            return RefusalNotHandled(log) if manual else RoutedRefusal(log, outcome)
    with state_file() as state:
        notices = state.setdefault("refusal_notices", {})
        delivery.notice["push"] = stamp
        if delivery.failures_to_stamp:
            delivery.notice.setdefault("failure_pushes", []).extend(delivery.failures_to_stamp)
        notices[home] = delivery.notice
        if name in state["episodes"]:
            state["episodes"][name]["refusal_push"] = stamp
    return RoutedRefusal(log, outcome)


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
    if _manual_family_selection():
        with state_file(check_stop_due=False) as state:
            closed = close_recovered(state, notes, threshold, selection, now, codex_readings)
        lines = [f"{name}: alert closed" for name in closed]
        lines += [f"{note.label}: {percent(note)} left, resets {note.get('resets')}"
                  for note in notes if note_file.in_use(note)]
        return [*lines, "notes refreshed; nobody was told"]
    with state_file() as state:
        mode_before = state.get("no_worker_mode", False)
        closed = close_recovered(state, notes, threshold, selection, now, codex_readings)
        back = switch_back(state, now, codex_readings)
        codex_readings = _readings_after_restoration(codex_readings, back)
        workers_back = mode_before and not state.get("no_worker_mode", False)
    lines = [f"{name}: alert closed" for name in closed]
    lines += [f"switch to claude undone: {back.describe()}"] if isinstance(back, SwitchBack) else []
    lines += _alert_for_saved_readings(notes, now, selection, codex_readings, clock)
    lines += [f"{note.label}: {percent(note)} left, resets {note.get('resets')}"
              for note in notes if note_file.in_use(note)]
    return [*lines, "notes refreshed; workers-back notice sent" if workers_back else "notes refreshed; nobody was told"]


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


def notice(here: Callable[[], str | None] = current_session) -> str | None:
    """The switches OWNER's user has not been shown, now marked seen; None when none are due here.

    It runs on every prompt of every session in /etc/nixos, so the session lookup,
    which walks the process tree, comes after a read of the state without its lock.
    """
    try:
        if not cast(State, json.loads(STATE.read_text(encoding="utf-8"))).get("unseen"):
            return None
    except (OSError, ValueError):
        return None
    if here() != OWNER:
        return None
    with state_file() as state:
        return " ".join(state.pop("unseen", [])) or None


def main() -> None:
    if len(sys.argv) == 7 and sys.argv[1] == "--store-checked-workers-registry":
        _, _, registry, candidate, description, digest, default_account = sys.argv
        try:
            _store_checked_workers_registry(Path(registry), sys.stdin.read(), Path(candidate).read_text(),
                                            description, digest, default_account)
        except (OSError, ValueError) as error:
            sys.exit(str(error))
        return
    match sys.argv[1:2]:
        case ["notice"] if len(sys.argv) == 2:
            if text := notice():
                print(json.dumps({"systemMessage": text, "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": f"The user was just shown this quota notice: {text} Mention it to them in "
                                         + "one line before anything else this turn; the gap it leaves is theirs "
                                         + "to address.",
                }}))
        case _:
            sys.exit(f"usage: {Path(__file__).name} notice")


if __name__ == "__main__":
    main()
