"""The last good 5-hour and weekly reading of each Claude and Codex login, kept between reads.

The usage service refuses many reads (HTTP 429). Every read that succeeds is saved here, so the
accounts table has each account's newest numbers and the time they were read.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import stat
import tempfile
from time import time_ns
from bisect import bisect_left
from dataclasses import dataclass
from collections.abc import Generator, Iterable, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, TypeGuard, cast

from scripts.lib import conf
from scripts.whoami import note_file, run_out
from scripts.whoami.agent_accounts import AccountSourceUnspecified, ClaudeDirectorySource, CodexHomeSource, KnownUsageLogin, NoWeeklyReadSkip, Quota, Report, StaleTokenSkip, UsageReadOutcome, UsageReadClaim, UsageReadHeld
from scripts.whoami.agent_accounts import (CLAUDE_ACCOUNT_OVERRIDE_NAMES, FABLE_WEEKLY_QUOTA_LABEL, LoginEndUnknown,
    claude_on_disk, login_end_from_iso, login_end_iso, parse_reset)
from scripts.whoami.agent_accounts import ClaudeCreditAmountUnavailable, ClaudeCreditUsage, ClaudeProviderCreditUse, NoClaudeCreditReading, claude_usd_number
from scripts.whoami.agent_accounts import ClaudeCreditsCanPay


class StoredWindow(TypedDict):
    # Percent of the window left.
    left: float
    # When the window resets, ISO 8601 with an offset. Empty when no window is open.
    resets: str
    # When this was read, ISO 8601 with an offset.
    at: str


class StoredCredits(TypedDict):
    # As `Report.credit_balance` holds it: whole credits, "unlimited", or "null" when none is reported.
    balance: str
    # When this was read, ISO 8601 with an offset.
    at: str


class StoredClaudeCredits(TypedDict):
    provider_use: ClaudeProviderCreditUse
    credits_can_pay: ClaudeCreditsCanPay
    at: str
    balance_usd: NotRequired[float]
    spent_usd: NotRequired[float]
    limit_usd: NotRequired[float]


class StoredUsage(TypedDict, total=False):
    # Claude only: the server login time limit in UTC. Absent when unknown.
    login_ends_at: str
    # Absent beside a weekly window when the account has no 5-hour window.
    five_hour: StoredWindow
    weekly: StoredWindow
    # Claude only: the scoped weekly window for Fable.
    weekly_fable: StoredWindow
    fable_history: list[StoredWindow]
    # Codex only: the credits that carry work once an allowance is used up.
    credits: StoredCredits
    claude_credits: StoredClaudeCredits
    # The latest attempt skipped this login; successful reading timestamps stay unchanged.
    weekly_read_skip: Literal["stale_token"]
    # Identifies a later failed attempt even when authentication returns no login.
    weekly_read_skip_directory: str
    read_outcome: UsageReadOutcome
    attempted_at: str
    attempt_outcome: UsageReadOutcome



class UsageReadings(dict[str, StoredUsage]):
    """Last good readings and the login last read from each tool directory."""

    def __init__(self) -> None:
        super().__init__()
        self.directory_logins: dict[str, str] = {}


def directory_key(tool: str, directory: str) -> str:
    """Keep tool identities separate without folding case-sensitive paths."""
    return f"{tool}:{directory}"


def weekly_read_skip(usage: StoredUsage) -> StaleTokenSkip | NoWeeklyReadSkip:
    """Decode the latest attempt's skip reason without inspecting display text."""
    return StaleTokenSkip() if usage.get("weekly_read_skip") == "stale_token" else NoWeeklyReadSkip()


def latest_read_outcome(usage: StoredUsage) -> UsageReadOutcome:
    """Old stores have no failed attempt unless they hold the legacy stale-token flag."""
    return usage.get("read_outcome", UsageReadOutcome.STALE_TOKEN
                     if isinstance(weekly_read_skip(usage), StaleTokenSkip) else UsageReadOutcome.OK)


def key(tool: str, login: str) -> str:
    """Where a login's readings are kept: a Claude login as it is, a Codex login behind `codex:`.

    One address can hold an account with each tool.
    """
    folded = login.casefold()
    return f"codex:{folded}" if tool == "Codex" else folded


class LabelWindow(TypedDict):
    # Percent of the window left.
    left: float
    # When the window resets, epoch seconds; None when no window is open.
    resets_at: int | None
    # When this was read, epoch seconds.
    at: int


class FableRateSettings(TypedDict):
    lookback_us: int
    reach_us: int


class _FableRateHistory(FableRateSettings):
    changed_us: int
    first_us: int
    spans: list[tuple[int, int, float]]
    last_rise: NotRequired[tuple[int, float]]


# Microseconds since the reading and the display text. None restores the measured text.
type FableDisplayChange = tuple[int, str | None]


class LabelFableWindow(TypedDict):
    left: float
    display_text: str
    account_id: NotRequired[str]
    at: NotRequired[float]
    resets_at: NotRequired[float | None]
    display_changes: NotRequired[list[FableDisplayChange]]


class FableDisplay(TypedDict):
    left: float
    text: str


class LabelUsage(TypedDict, total=False):
    five_hour: LabelWindow
    weekly: LabelWindow
    weekly_fable: LabelFableWindow


def store_file() -> Path:
    return Path.home() / ".local" / "state" / "agent-notes" / "usage.json"


@dataclass(frozen=True)
class RecentTimerUsage:
    """The timer's last reports with their original observation time."""
    reports: list[Report]
    observed_at: datetime


@dataclass(frozen=True)
class TimerUsageDue:
    """The timer must read usage before making a decision."""


class TimerReport(TypedDict):
    tool: str
    login: str
    directory: str
    problem: str
    quota_problem: str
    usage: StoredUsage


def timer_file() -> Path:
    return store_file().with_name("timer-usage.json")


def save_timer_usage(signature: str, reports: list[Report], at: datetime) -> None:
    """Keep usage only. This file must never contain credentials."""
    encoded: list[TimerReport] = []
    for report in reports:
        usage = StoredUsage()
        _ = _merge_login_end(usage, report)
        for quota in report.quotas:
            if quota.label == "Weekly" and (window := _read(quota, at)) is not None:
                usage["weekly"] = window
        if report.five_hour is not None and (window := _read(report.five_hour, at)) is not None:
            usage["five_hour"] = window
        if isinstance(report.weekly_fable, Quota) and (window := _read(report.weekly_fable, at)) is not None:
            usage["weekly_fable"] = window
        if report.credit_balance is not None:
            usage["credits"] = StoredCredits(balance=report.credit_balance, at=at.isoformat())
        _ = _merge_claude_credits(usage, report, at)
        usage["read_outcome"] = report.usage_read_outcome
        directory = (str(report.source.directory) if isinstance(report.source, ClaudeDirectorySource)
                     else str(report.source.home) if isinstance(report.source, CodexHomeSource) else "")
        encoded.append(TimerReport(tool=report.tool, login=report.email or "", directory=directory,
                                   problem=report.problem or "", quota_problem=report.quota_problem or "", usage=usage))
    _replace(timer_file(), json.dumps({"signature": signature, "at": at.isoformat(), "reports": encoded}) + "\n")


def recent_timer_usage(signature: str, now: datetime) -> RecentTimerUsage | TimerUsageDue:
    try:
        decoded = cast(object, json.loads(timer_file().read_text(encoding="utf-8")))
        if not isinstance(decoded, dict):
            return TimerUsageDue()
        saved = cast(dict[str, object], decoded)
        if saved.get("signature") != signature or not isinstance(saved.get("at"), str):
            return TimerUsageDue()
        at = datetime.fromisoformat(cast(str, saved["at"]))
        if at.tzinfo is None or not timedelta(0) <= now - at < timedelta(minutes=10):
            return TimerUsageDue()
        rows = saved.get("reports")
        if not isinstance(rows, list):
            return TimerUsageDue()
        reports: list[Report] = []
        for raw in cast(list[object], rows):
            if not isinstance(raw, dict):
                return TimerUsageDue()
            row = cast(dict[str, object], raw)
            if any(not isinstance(row.get(name), str) for name in
                   ("tool", "login", "directory", "problem", "quota_problem")) or not isinstance(row.get("usage"), dict):
                return TimerUsageDue()
            entry = cast(TimerReport, cast(object, raw))
            source = (CodexHomeSource(Path(entry["directory"])) if entry["tool"] == "Codex" else
                      ClaudeDirectorySource(Path(entry["directory"]))) if entry["directory"] else AccountSourceUnspecified()
            report = Report(entry["tool"], email=entry["login"] or None, source=source,
                            problem=entry["problem"] or None, quota_problem=entry["quota_problem"] or None,
                            usage_read_outcome=UsageReadOutcome(entry["usage"].get("read_outcome", UsageReadOutcome.ERROR)))
            report.login_ends_at = (login_end_from_iso(entry["usage"].get("login_ends_at"))
                                    if report.tool == "Claude" else LoginEndUnknown())
            for name in ("weekly", "five_hour"):
                window = _window(entry["usage"].get(name))
                if window is None:
                    if name in entry["usage"]:
                        return TimerUsageDue()
                    continue
                reset = datetime.fromisoformat(window["resets"]) if window["resets"] else None
                if (not math.isfinite(window["left"])
                        or reset is not None and (reset.tzinfo is None or reset <= now)):
                    return TimerUsageDue()
                quota = Quota("Weekly" if name == "weekly" else "5-hour", 100 - window["left"], reset)
                if name == "weekly":
                    report.quotas.append(quota)
                else:
                    report.five_hour = quota
            if report.tool == "Claude" and (fable := _window(entry["usage"].get("weekly_fable"))) is not None:
                try:
                    reset = datetime.fromisoformat(fable["resets"]) if fable["resets"] else None
                except ValueError:
                    pass
                else:
                    if 0 <= fable["left"] <= 100 and (reset is None or reset.tzinfo is not None and reset > now):
                        report.weekly_fable = Quota(FABLE_WEEKLY_QUOTA_LABEL, 100 - fable["left"], reset)
            credits = _credits(entry["usage"].get("credits"))
            report.credit_balance = credits["balance"] if credits is not None else None
            if report.tool == "Claude" and (claude_credits := _claude_credits(entry["usage"].get("claude_credits"))) is not None:
                report.claude_credits = stored_claude_credit_usage(claude_credits)
            reports.append(report)
        return RecentTimerUsage(reports, at)
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return TimerUsageDue()


@contextmanager
def read_lock() -> Generator[None]:
    """Guard claims and store writes across readers, including separate threads."""
    path = store_file().with_name("usage.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


READ_INTERVAL_SECONDS: ContextVar[float] = ContextVar("usage_read_interval_seconds", default=90)


@contextmanager
def read_cadence(interval_seconds: float) -> Generator[None]:
    """Use this pass's cadence in its tasks and worker threads, then restore it."""
    token = READ_INTERVAL_SECONDS.set(interval_seconds)
    try:
        yield
    finally:
        READ_INTERVAL_SECONDS.reset(token)


def claim_read(login: str, now: datetime) -> UsageReadClaim | UsageReadHeld:
    with read_lock():
        stored = load()
        usage = stored.setdefault(key("Claude", login), StoredUsage())
        attempted = usage.get("attempted_at", "")
        try:
            at = datetime.fromisoformat(attempted)
        except ValueError:
            at = None
        if at is not None and at.tzinfo is not None:
            age = (now - at).total_seconds()
            if age < READ_INTERVAL_SECONDS.get() or (age < 600 and usage.get("attempt_outcome") == UsageReadOutcome.RATE_LIMITED_429):
                return UsageReadHeld()
        usage["attempted_at"] = now.isoformat()
        # The claim replaces the previous attempt. A prior 429 cannot extend it.
        _ = usage.pop("attempt_outcome", None)
        write(stored)
    return UsageReadClaim(now)


def finish_read(login: str, claim: UsageReadClaim, report: Report) -> None:
    """Keep the result even when the caller does not save reports."""
    with read_lock():
        stored = load()
        usage = stored.get(key("Claude", login))
        if usage is None or usage.get("attempted_at") != claim.at.isoformat():
            return  # A newer reader owns the login now.
        usage["attempt_outcome"] = report.usage_read_outcome
        _save_readings(stored, [report], claim.at, None, attempt_changed=True)


def label_file() -> Path:
    """Return the snapshot path for Claude readings by label."""
    return store_file().with_name("by-label.json")


def _window(value: object) -> StoredWindow | None:
    if not isinstance(value, dict):
        return None
    held = cast(dict[str, object], value)
    left, resets, at = held.get("left"), held.get("resets"), held.get("at")
    if isinstance(left, bool) or not isinstance(left, (int, float)) or not isinstance(resets, str) or not isinstance(at, str):
        return None
    return StoredWindow(left=float(left), resets=resets, at=at)


def _credits(value: object) -> StoredCredits | None:
    if not isinstance(value, dict):
        return None
    held = cast(dict[str, object], value)
    balance, at = held.get("balance"), held.get("at")
    if not isinstance(balance, str) or not isinstance(at, str):
        return None
    return StoredCredits(balance=balance, at=at)


def _store_claude_credits(credits: ClaudeCreditUsage, at: str) -> StoredClaudeCredits:
    stored = StoredClaudeCredits(provider_use=credits.provider_use, credits_can_pay=credits.credits_can_pay, at=at)
    if not isinstance(credits.balance_usd, ClaudeCreditAmountUnavailable):
        stored["balance_usd"] = credits.balance_usd
    if not isinstance(credits.spent_usd, ClaudeCreditAmountUnavailable):
        stored["spent_usd"] = credits.spent_usd
    if not isinstance(credits.limit_usd, ClaudeCreditAmountUnavailable):
        stored["limit_usd"] = credits.limit_usd
    return stored


def stored_claude_credit_usage(held: StoredClaudeCredits) -> ClaudeCreditUsage:
    return ClaudeCreditUsage(held["provider_use"], claude_usd_number(held.get("balance_usd")),
                             claude_usd_number(held.get("spent_usd")), claude_usd_number(held.get("limit_usd")),
                             credits_can_pay=held["credits_can_pay"])


def _claude_credits(value: object) -> StoredClaudeCredits | None:
    if not isinstance(value, dict):
        return None
    held = cast(dict[str, object], value)
    at = held.get("at")
    if not isinstance(at, str):
        return None
    try:
        provider_use = ClaudeProviderCreditUse(held.get("provider_use"))
    except ValueError:
        provider_use = ClaudeProviderCreditUse.UNKNOWN
    return _store_claude_credits(ClaudeCreditUsage(provider_use, claude_usd_number(held.get("balance_usd")),
        claude_usd_number(held.get("spent_usd")), claude_usd_number(held.get("limit_usd")),
        credits_can_pay=ClaudeCreditsCanPay.decode(held.get("credits_can_pay"))), at)


def _merge_claude_credits(usage: StoredUsage, report: Report, at: datetime) -> bool:
    if report.tool != "Claude" or isinstance(report.claude_credits, NoClaudeCreditReading):
        return False
    current = usage.get("claude_credits")
    if current is not None:
        try:
            if at < datetime.fromisoformat(current["at"]):
                return False
        except (TypeError, ValueError):
            pass
    usage["claude_credits"] = _store_claude_credits(report.claude_credits, at.isoformat())
    return True


def load() -> UsageReadings:
    """Every login's stored readings, keyed by `key`. Empty when the file cannot be read."""
    try:
        return _load_readings()
    except (OSError, ValueError):
        return UsageReadings()


def _usage_document() -> dict[str, object]:
    decoded = cast(object, json.loads(store_file().read_text(encoding="utf-8")))
    if not isinstance(decoded, dict):
        raise ValueError("The usage store must contain an object.")
    return cast(dict[str, object], decoded)


def _load_readings() -> UsageReadings:
    decoded = _usage_document()
    stored = UsageReadings()
    links = decoded.get("_directory_logins")
    if isinstance(links, dict):
        stored.directory_logins.update({directory: login for directory, login in
            cast(dict[str, object], links).items() if isinstance(login, str) and login})
    for login, value in decoded.items():
        if login == "_directory_logins" or not isinstance(value, dict):
            continue
        held = cast(dict[str, object], value)
        usage = StoredUsage()
        if not login.startswith("codex:") and (login_end := login_end_iso(login_end_from_iso(held.get("login_ends_at")))) is not None:
            usage["login_ends_at"] = login_end
        if (five_hour := _window(held.get("five_hour"))) is not None:
            usage["five_hour"] = five_hour
        if (weekly := _window(held.get("weekly"))) is not None:
            usage["weekly"] = weekly
        if not login.startswith("codex:") and (fable := _window(held.get("weekly_fable"))) is not None:
            usage["weekly_fable"] = fable
        history = held.get("fable_history")
        if not login.startswith("codex:") and isinstance(history, list):
            usage["fable_history"] = [sample for value in cast(list[object], history)
                                      if (sample := _window(value)) is not None]
        if (credits := _credits(held.get("credits"))) is not None:
            usage["credits"] = credits
        if not login.startswith("codex:") and (claude_credits := _claude_credits(held.get("claude_credits"))) is not None:
            usage["claude_credits"] = claude_credits
        if held.get("weekly_read_skip") == "stale_token":
            usage["weekly_read_skip"] = "stale_token"
            directory = held.get("weekly_read_skip_directory")
            if isinstance(directory, str):
                usage["weekly_read_skip_directory"] = directory
        if "read_outcome" in held:
            try:
                usage["read_outcome"] = UsageReadOutcome(held["read_outcome"])
            except (ValueError, TypeError):
                usage["read_outcome"] = UsageReadOutcome.ERROR
        attempted = held.get("attempted_at")
        if isinstance(attempted, str):
            usage["attempted_at"] = attempted
        if "attempt_outcome" in held:
            try:
                usage["attempt_outcome"] = UsageReadOutcome(held["attempt_outcome"])
            except (ValueError, TypeError):
                usage["attempt_outcome"] = UsageReadOutcome.ERROR
        # Accept links from the first Phase 75 format, but write only the directory map.
        directory = held.get("read_source_directory") or held.get("weekly_read_skip_directory")
        if isinstance(directory, str):
            tool = "Codex" if login.startswith("codex:") else "Claude"
            _ = stored.directory_logins.setdefault(directory_key(tool, directory), login)
        stored[login] = usage
    return stored


def _read(quota: Quota, checked_at: datetime) -> StoredWindow | None:
    left = quota.remaining_percent
    if left is None:
        return None
    return StoredWindow(
        left=left,
        resets=quota.resets_at.isoformat() if quota.resets_at is not None else "",
        at=checked_at.isoformat(timespec="seconds"),
    )


def _merge_login_end(usage: StoredUsage, report: Report) -> bool:
    """Replace the login end date with this reading's value, including an unknown value."""
    value = login_end_iso(report.login_ends_at) if report.tool == "Claude" else None
    if value is None:
        return usage.pop("login_ends_at", None) is not None
    if usage.get("login_ends_at") == value:
        return False
    usage["login_ends_at"] = value
    return True


def _fable_time(text: str) -> datetime | None:
    at = parse_reset(text)
    return at if at is not None and at.tzinfo is not None else None


def _fable_reading(window: StoredWindow, reset: datetime) -> run_out.Reading | None:
    at = _fable_time(window["at"])
    if (at is None or not timedelta() < reset - at <= run_out.WEEK or not 0 <= window["left"] <= 100
            or _fable_time(window["resets"]) != reset):
        return None
    return run_out.Reading(at, 100 - window["left"])


def _merge_fable(usage: StoredUsage, report: Report, read_at: datetime) -> None:
    previous = usage.pop("weekly_fable", None)
    window = _read(report.weekly_fable, read_at) if isinstance(report.weekly_fable, Quota) else None
    if window is None:
        return
    usage["weekly_fable"] = window
    reset = _fable_time(window["resets"])
    if reset is None or (current := _fable_reading(window, reset)) is None:
        return
    history = list(usage.get("fable_history", ()))
    if previous is not None:
        history.append(previous)
    by_time = {sample.at: entry for entry in history if (sample := _fable_reading(entry, reset)) is not None}
    by_time[current.at] = window
    usage["fable_history"] = list(by_time.values())


def merge(stored: UsageReadings, reports: list[Report], checked_at: datetime) -> bool:
    """Save the latest attempt outcome, preserving last good numbers and times on failure.

    Returns whether anything changed.
    """
    changed = False
    for report in reports:
        if (report.usage_read_outcome in (UsageReadOutcome.HELD, UsageReadOutcome.CREDENTIALS_UNAVAILABLE)
                or report.tool not in ("Claude", "Codex")):
            continue
        if report.tool == "Claude" and isinstance(report.usage_read_claim, UsageReadClaim):
            current = stored.get(key("Claude", report.email or ""), StoredUsage())
            try:
                attempted = datetime.fromisoformat(current.get("attempted_at", ""))
            except ValueError:
                attempted = report.usage_read_claim.at
            if attempted.tzinfo is not None and report.usage_read_claim.at < attempted:
                continue
        read_at = (report.usage_read_claim.at if isinstance(report.usage_read_claim, UsageReadClaim)
                   else checked_at)
        directory = (str(report.source.directory) if isinstance(report.source, ClaudeDirectorySource)
                     else str(report.source.home) if isinstance(report.source, CodexHomeSource) else "")
        source_key = directory_key(report.tool, directory)
        login = key(report.tool, report.email) if report.email else ""
        if directory:
            if not login:
                login = stored.directory_logins.get(source_key, "")
                if not login and isinstance(report.last_known_login, KnownUsageLogin):
                    login = key(report.tool, report.last_known_login.login)
            if login and stored.directory_logins.get(source_key) != login:
                stored.directory_logins[source_key] = login
                changed = True
        if not login:
            continue
        usage = stored.setdefault(login, StoredUsage())
        changed = _merge_login_end(usage, report) or changed
        changed = _merge_claude_credits(usage, report, read_at) or changed
        if isinstance(report.weekly_read_skip, StaleTokenSkip):
            usage = stored.setdefault(login, StoredUsage())
            if "weekly_read_skip" not in usage:
                usage["weekly_read_skip"] = "stale_token"
                changed = True
            if isinstance(report.source, ClaudeDirectorySource):
                directory = str(report.source.directory)
                if usage.get("weekly_read_skip_directory") != directory:
                    usage["weekly_read_skip_directory"] = directory
                    changed = True
        elif login in stored and "weekly_read_skip" in stored[login]:
            del stored[login]["weekly_read_skip"]
            _ = stored[login].pop("weekly_read_skip_directory", None)
            changed = True
        weekly_quota = next((quota for quota in report.quotas if quota.label == "Weekly"), None)
        weekly = _read(weekly_quota, read_at) if weekly_quota is not None else None
        outcome = (UsageReadOutcome.OK if weekly is not None else UsageReadOutcome.STALE_TOKEN
                   if isinstance(report.weekly_read_skip, StaleTokenSkip) else report.usage_read_outcome)
        if usage.get("read_outcome") != outcome:
            usage["read_outcome"] = outcome
            changed = True
        if weekly is None:
            continue
        usage["weekly"] = weekly
        if report.tool == "Claude" and report.email:
            _merge_fable(usage, report, read_at)
        if report.credit_balance is not None:
            usage["credits"] = StoredCredits(
                balance=report.credit_balance, at=read_at.isoformat(timespec="seconds"),
            )
        five_hour = _read(report.five_hour, read_at) if report.five_hour is not None else None
        if five_hour is not None:
            usage["five_hour"] = five_hour
        elif report.tool == "Claude":
            # A Claude read that holds no 5-hour window found none open: all of it is left.
            usage["five_hour"] = StoredWindow(left=100.0, resets="", at=read_at.isoformat(timespec="seconds"))
        else:
            # Codex lists every window an account has, so this account has no 5-hour window.
            _ = usage.pop("five_hour", None)
        changed = True
    return changed


def write(stored: dict[str, StoredUsage]) -> None:
    """Replace the store. The caller must hold read_lock across load, merge and write."""
    encoded: dict[str, object] = dict(stored)
    if isinstance(stored, UsageReadings) and stored.directory_logins:
        encoded["_directory_logins"] = stored.directory_logins
    _replace(store_file(), json.dumps(encoded, indent=1, sort_keys=True) + "\n")


def _label_window(window: StoredWindow) -> LabelWindow | None:
    try:
        at = int(datetime.fromisoformat(window["at"]).timestamp())
        resets_at = int(datetime.fromisoformat(window["resets"]).timestamp()) if window["resets"] else None
    except ValueError:
        return None
    return LabelWindow(left=window["left"], resets_at=resets_at, at=at)


FABLE_RATE_KEYS = ("rate.lookback_minutes", "rate.last_rise_reach_minutes")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)
FABLE_DISPLAY_HORIZON = run_out.MAX_GAP


def fable_account_id(login: str) -> str:
    """Identify the account in the snapshot without storing its login."""
    return hashlib.sha256(key("Claude", login).encode()).hexdigest()


def measured_fable_text(left: float) -> str:
    return f"{round(left)}%"


def _read_fable_settings() -> FableRateSettings | None:
    settings = conf.read("accounts")
    try:
        return FableRateSettings(lookback_us=settings.whole(FABLE_RATE_KEYS[0]) * 60_000_000,
                                 reach_us=settings.whole(FABLE_RATE_KEYS[1]) * 60_000_000)
    except conf.Unusable:
        return None


def _fable_rate_history(current: run_out.Reading, readings: Sequence[run_out.Reading],
                        settings: FableRateSettings) -> _FableRateHistory:
    at = current.at
    changed = at
    for reading in reversed(readings):
        if reading.used_percent != current.used_percent:
            break
        changed = reading.at

    # Use the last reading at each time.
    by_time = {reading.at: reading.used_percent for reading in readings}
    by_time[at] = current.used_percent
    points = sorted(by_time.items())
    spans: list[tuple[int, int, float]] = []
    for (before, left), (after, right) in zip(points, points[1:]):
        if after - before <= run_out.MAX_GAP and left < 100 and left <= right and right != 0:
            spans.append(((before - at) // _MICROSECOND, (after - at) // _MICROSECOND, right - left))

    result = _FableRateHistory(changed_us=(changed - at) // _MICROSECOND,
                               first_us=(points[0][0] - at) // _MICROSECOND, spans=spans, **settings)
    # Apply the reach at render time.
    step = run_out.observed_quota_rate(readings, current, at, lookback=timedelta(),
                                      last_rise_reach=at - points[0][0])
    if isinstance(step, run_out.LastStepRate):
        rise = next(when for when, _ in points if when > step.usage.first_reading_at)
        result["last_rise"] = ((rise - at) // _MICROSECOND, step.points_per_hour)
    return result


def _fable_spend(elapsed_us: int, history: _FableRateHistory) -> float | None:
    cutoff = elapsed_us - history["lookback_us"]
    used = 0.0
    duration_us = 0
    if history["first_us"] <= cutoff:
        for before, after, amount in history["spans"]:
            if cutoff < after:
                observed = after - max(before, cutoff)
                used += amount * (observed / (after - before))
                duration_us += observed
    step = history.get("last_rise")
    if used > 0:
        rate = used * 3600 / (duration_us / 1_000_000)
    elif step is not None and history["lookback_us"] <= elapsed_us - step[0] <= history["reach_us"]:
        rate = step[1]
    else:
        return None
    return rate * ((elapsed_us - history["changed_us"]) / 3_600_000_000)


def _fable_rate_boundaries(history: _FableRateHistory, end_us: int) -> list[int]:
    """Split the estimate into intervals where usage moves in one direction."""
    lookback = history["lookback_us"]
    boundaries = {0, end_us + 1, history["first_us"] + lookback}
    step = history.get("last_rise")
    if step is not None:
        boundaries.update((step[0] + lookback, step[0] + history["reach_us"] + 1))

    later_duration = 0
    later_used = 0.0
    for before, after, amount in reversed(history["spans"]):
        start, stop = before + lookback, after + lookback
        boundaries.update((start, stop))
        # With a partial span, the rate is the span rate plus a term divided by the remaining duration.
        # The estimate can peak once inside this interval when the rest of the window has a lower rate.
        duration_end = stop + later_duration
        if amount > 0 and duration_end > history["changed_us"]:
            excess = later_duration - later_used * (after - before) / amount
            if excess > 0:
                peak = duration_end - math.sqrt(excess * (duration_end - history["changed_us"]))
                if start < peak < stop:
                    boundaries.update((math.floor(peak), math.ceil(peak)))
        later_duration += after - before
        later_used += amount
    return sorted(point for point in boundaries if 0 <= point <= end_us + 1)


def _fable_display_changes(left: float, history: _FableRateHistory, end_us: int) -> list[FableDisplayChange]:
    def value(at_us: int) -> int | None:
        spent = _fable_spend(at_us, history)
        if spent is None:
            return None
        capped = min(spent, run_out.ESTIMATE_STEP_LIMIT)
        remaining = max(100 - (100 - left + capped), 0)
        return round(round(remaining, 1) * 10)

    changes: list[FableDisplayChange] = []
    previous: int | None = None
    boundaries = _fable_rate_boundaries(history, end_us)
    for start, stop in zip(boundaries, boundaries[1:]):
        at_us = start
        while at_us < stop:
            tenths = value(at_us)
            if tenths != previous:
                changes.append((at_us, f"{tenths / 10:.1f}%" if tenths is not None else None))
                previous = tenths
            times = range(at_us + 1, stop)
            at_us += 1 + bisect_left(times, True, key=lambda elapsed: value(elapsed) != tenths)
    return changes


def shown_fable_text(snapshot: LabelFableWindow, now: datetime) -> str:
    """Select the last saved display text at or before the render time."""
    at = snapshot.get("at")
    if at is not None:
        elapsed_us = (now - _EPOCH) // _MICROSECOND - round(at * 1_000_000)
        if 0 <= elapsed_us <= FABLE_DISPLAY_HORIZON // _MICROSECOND:
            for change_at, display_text in reversed(snapshot.get("display_changes", ())):
                if change_at <= elapsed_us:
                    return display_text if display_text is not None else snapshot["display_text"]
    return snapshot["display_text"]


def _label_fable_window(window: StoredWindow, history: Sequence[StoredWindow],
                        settings: FableRateSettings | None) -> LabelFableWindow | None:
    at, reset = _fable_time(window["at"]), _fable_time(window["resets"])
    if at is None or (reset is None and window["resets"]) or not 0 <= window["left"] <= 100:
        return None
    measured = window["left"]
    result = LabelFableWindow(left=measured, display_text=measured_fable_text(measured), at=at.timestamp(),
                              resets_at=reset.timestamp() if reset is not None else None)
    if settings is not None and reset is not None and timedelta() < reset - at <= run_out.WEEK:
        current = run_out.Reading(at, 100 - measured)
        readings = sorted(sample for entry in history
                          if (sample := _fable_reading(entry, reset)) is not None and sample.at < at)
        if readings:
            end_us = min(FABLE_DISPLAY_HORIZON // _MICROSECOND, (reset - at) // _MICROSECOND - 1)
            if changes := _fable_display_changes(measured, _fable_rate_history(current, readings, settings), end_us):
                result["display_changes"] = changes
    return result


def by_label(stored: dict[str, StoredUsage], logins: dict[str, str]) -> dict[str, LabelUsage]:
    """Export readings under numbered Claude labels."""
    fable_settings = cache(_read_fable_settings)
    labelled: dict[str, LabelUsage] = {}
    for label, login in sorted(logins.items()):
        parsed = note_file.parse_account_label(label)
        if not isinstance(parsed, note_file.NumberedAccountLabel) or parsed.tool != "claude":
            continue
        usage = stored.get(key("Claude", login))
        if usage is None:
            continue
        entry = LabelUsage()
        if "five_hour" in usage and (five_hour := _label_window(usage["five_hour"])) is not None:
            entry["five_hour"] = five_hour
        if "weekly" in usage and (weekly := _label_window(usage["weekly"])) is not None:
            entry["weekly"] = weekly
        if (fable := usage.get("weekly_fable")) is not None:
            window = _label_fable_window(fable, usage.get("fable_history", ()), fable_settings())
            if window is not None:
                window["account_id"] = fable_account_id(login)
                entry["weekly_fable"] = window
        if entry:
            labelled[parsed.label] = entry
    return labelled


def _snapshot_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and -math.inf < value < math.inf


def _snapshot_timestamp(value: object) -> TypeGuard[int | float]:
    # UTC epoch seconds from year 1 up to year 10000.
    return _snapshot_number(value) and -62_135_596_800 <= value < 253_402_300_800


def _display_changes(value: object) -> list[FableDisplayChange]:
    if not isinstance(value, list):
        return []
    result: list[FableDisplayChange] = []
    previous = -1
    for item in cast(list[object], value):
        if not isinstance(item, list) or len(cast(list[object], item)) != 2:
            return []
        at, display_text = cast(list[object], item)
        if not _snapshot_number(at) or at % 1 or at <= previous:
            return []
        if display_text is not None:
            if _snapshot_number(display_text) and not display_text % 1 and 0 <= display_text <= 1000:
                display_text = f"{display_text / 10:.1f}%"
            if not isinstance(display_text, str) or not re.fullmatch(r"(?:[0-9]|[1-9][0-9])\.[0-9]%|100\.0%", display_text):
                return []
        previous = int(at)
        result.append((previous, display_text))
    return result


def _read_fable_window(value: object) -> LabelFableWindow | None:
    if not isinstance(value, dict):
        return None
    entry = cast(dict[str, object], value)
    left = entry.get("left")
    if not _snapshot_number(left) or not 0 <= left <= 100:
        return None
    measured = measured_fable_text(left)
    display_text = entry.get("display_text")
    window = LabelFableWindow(left=left,
                              display_text=display_text if isinstance(display_text, str) and display_text == measured else measured)
    if isinstance(account_id := entry.get("account_id"), str):
        window["account_id"] = account_id
    at, reset = entry.get("at"), entry.get("resets_at")
    if _snapshot_timestamp(at):
        window["at"] = at
    if _snapshot_timestamp(reset):
        window["resets_at"] = reset
        if "at" in window and window["at"] < reset:
            window["display_changes"] = _display_changes(entry.get("display_changes"))
    return window


def _read_label_snapshot() -> dict[str, object]:
    try:
        value = cast(object, json.loads(label_file().read_bytes()))
    except (OSError, ValueError):
        return {}
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _fable_in_label(entry: object) -> LabelFableWindow | None:
    return _read_fable_window(cast(dict[str, object], entry).get("weekly_fable")) if isinstance(entry, dict) else None


def read_fable_snapshot() -> dict[str, LabelFableWindow]:
    """Read the measured and estimated Fable values from the same snapshot."""
    return {label: window for label, entry in _read_label_snapshot().items()
            if (window := _fable_in_label(entry)) is not None}


def latest_fable_measurements(logins: Iterable[str]) -> dict[str, StoredWindow]:
    """Read the last Fable measurement for each requested login."""
    keys = {key("Claude", login) for login in logins if login}
    if not keys:
        return {}
    try:
        stored = _usage_document()
    except (OSError, ValueError):
        return {}
    measurements: dict[str, StoredWindow] = {}
    for login in keys:
        usage = stored.get(login)
        if isinstance(usage, dict) and (window := _window(cast(dict[str, object], usage).get("weekly_fable"))) is not None:
            measurements[login] = window
    return measurements


def current_fable_window(snapshot: LabelFableWindow | None, measured: StoredWindow | None,
                         login: str) -> LabelFableWindow | None:
    """Use the matching snapshot unless the store has a newer measurement."""
    if not login:
        return None
    if snapshot is not None and snapshot.get("account_id") != fable_account_id(login):
        snapshot = None
    current = _label_fable_window(measured, (), None) if measured is not None else None
    if snapshot is None:
        return current
    if current is not None and (current_at := current.get("at")) is not None and (at := snapshot.get("at")) is not None:
        if current_at > at or (current_at == at and (current["left"], current.get("resets_at"))
                               != (snapshot["left"], snapshot.get("resets_at"))):
            return current
    return snapshot


def fresh_fable_display(window: LabelFableWindow | None, now: datetime) -> FableDisplay | None:
    """Show a status line value for ten minutes or until the reset."""
    if window is None or (at := window.get("at")) is None:
        return None
    reset = window.get("resets_at")
    if now.timestamp() - at > 600 or (reset is not None and reset <= now.timestamp()):
        return None
    return FableDisplay(left=window["left"], text=shown_fable_text(window, now))


def statusline_fable_display(label: str, *, now: datetime | None = None) -> FableDisplay | None:
    """Read the session's current Fable display."""
    if any(name in os.environ for name in CLAUDE_ACCOUNT_OVERRIDE_NAMES):
        return None
    try:
        login = claude_on_disk().email
    except (OSError, ValueError, OverflowError):
        return None
    if not login:
        return None
    snapshot = _fable_in_label(_read_label_snapshot().get(note_file.canonical_label(label)))
    measured = latest_fable_measurements((login,)).get(key("Claude", login))
    return fresh_fable_display(current_fable_window(snapshot, measured, login), now or datetime.now(timezone.utc))


def _replace(path: Path, text: str, *, modified_ns: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            _ = output.write(text)
        if modified_ns is not None:
            os.utime(temporary, ns=(modified_ns, modified_ns))
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _publish_labels(stored: UsageReadings, logins: dict[str, str] | None) -> bool:
    labels = {note_file.canonical_label(Path(source.removeprefix("Claude:")).name.removeprefix(".")): login
              for source, login in stored.directory_logins.items() if source.startswith("Claude:")}
    current = (logins if logins is not None else {note.label: login for note in note_file.read_notes()
                                                 if note.tool == "claude" and (login := note.get("login"))})
    labels.update((note_file.canonical_label(label), login) for label, login in current.items())
    if not labels and logins is None:
        return False
    # Keep a settings edit during export newer than the snapshot.
    started = time_ns()
    text = json.dumps(by_label(stored, labels), indent=1, sort_keys=True) + "\n"
    _replace(label_file(), text, modified_ns=started)
    return True


def _settings_newer_than_snapshot(settings: Path, snapshot: Path) -> bool:
    try:
        configured = settings.stat()
        exported = snapshot.stat()
    except OSError:
        return False
    return (stat.S_ISREG(configured.st_mode) and stat.S_ISREG(exported.st_mode)
            and configured.st_mtime_ns > exported.st_mtime_ns)


def refresh_fable_snapshot() -> None:
    """Refresh the saved Fable estimate when the rate settings file is newer."""
    settings = conf.path("accounts")
    snapshot = label_file()
    if not _settings_newer_than_snapshot(settings, snapshot):
        return
    with suppress(OSError, ValueError, conf.Unusable), read_lock():
        if _settings_newer_than_snapshot(settings, snapshot):
            _ = _publish_labels(_load_readings(), None)


def _save_readings(stored: UsageReadings, reports: list[Report], checked_at: datetime,
                   logins: dict[str, str] | None, *, attempt_changed: bool = False) -> None:
    if merge(stored, reports, checked_at) or attempt_changed:
        write(stored)
    if logins is not None or any(report.tool == "Claude" for report in reports):
        _ = _publish_labels(stored, logins)


def save(reports: list[Report], checked_at: datetime, logins: dict[str, str] | None = None) -> None:
    """Save usage and export the readings for the status line under the same lock."""
    with read_lock():
        _save_readings(load(), reports, checked_at, logins)
