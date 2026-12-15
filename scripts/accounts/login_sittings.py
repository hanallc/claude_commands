"""Send scheduled Claude login reminders from stored dates on the reminder host."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import IntEnum
from pathlib import Path
from typing import Literal, TextIO, cast

from scripts.accounts import accounts
from scripts.alerts import switch
from scripts.agents import remote
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.maintenance.schedule import ScheduleBusy, locked_history
from scripts.message import send_budget, send_result
from scripts.notify import push_texts, review
from scripts.whoami import agent_accounts, note_file
from scripts.whoami.quota_alert import PushFailed, PushSent


# The Login sitting row on the Alerts page (scripts/alerts/registry.py).
ALERT = 35
TEXT_ID = "accounts.login_sitting"
SENDER = "accounts"
REMINDER_STATE_FILE = ".local/state/accounts/login_sittings.json"
# The stored end can move by milliseconds between reads (List 2874).
SAME_LOGIN_END_TOLERANCE = timedelta(seconds=1)
PushKind = Literal["sitting", "safety"]


@dataclass(frozen=True, order=True)
class LoginEnd:
    machine: str
    account: str
    at: datetime


@dataclass(frozen=True)
class ReminderBatch:
    kind: PushKind
    ends: tuple[LoginEnd, ...]

    @property
    def key(self) -> str:
        dates = [(end.machine, end.account, end.at.astimezone(timezone.utc).isoformat())
                 for end in sorted(self.ends)]
        digest = hashlib.sha256(json.dumps(dates).encode()).hexdigest()
        return f"login-{self.kind}-{digest}"


@dataclass(frozen=True)
class ReminderRetired:
    """The sender accepted the retirement."""


@dataclass(frozen=True)
class ReminderRetirementFailed:
    why: str


@dataclass(frozen=True)
class ScheduledLoginRequest:
    at: datetime
    batch: ReminderBatch


@dataclass(frozen=True)
class NoLoginRequest:
    """All known login ends have been reported."""


@dataclass(frozen=True)
class LoginRequests:
    current: tuple[LoginEnd, ...]
    upcoming: ScheduledLoginRequest | NoLoginRequest


@dataclass(frozen=True)
class LoginCardThresholds:
    error: timedelta
    warning: timedelta

    @classmethod
    def read(cls, settings: conf.ConfigRead) -> LoginCardThresholds:
        return cls(timedelta(days=settings.whole("login_card.error_days")),
                   timedelta(days=settings.whole("login_card.warning_days")))


@dataclass(frozen=True)
class NoRecordedTime:
    """This event has not occurred."""


@dataclass(frozen=True)
class LoginRenewal:
    observed_at: datetime
    login_end: datetime


@dataclass(frozen=True)
class ObservedLogin:
    end: LoginEnd
    renewal: LoginRenewal | NoRecordedTime = field(default_factory=NoRecordedTime)


@dataclass(frozen=True)
class LoginDatesRead:
    """The local dates are saved."""


@dataclass(frozen=True)
class LoginReadOnOtherMachine:
    machine: str


class LoginReadExit(IntEnum):
    SAVED = 0
    FAILED = 1
    WRONG_HOST = 2
    BUSY = 4


@dataclass(frozen=True)
class SittingPolicy:
    machine: str
    first: datetime
    interval: timedelta
    margin: timedelta

    @classmethod
    def read(cls, settings: conf.ConfigRead) -> SittingPolicy:
        return cls(settings.text("login_sitting_machine"),
                   datetime.fromisoformat(settings.text("login_sitting_first")),
                   timedelta(days=settings.whole("login_sitting_interval_days")),
                   timedelta(days=settings.whole("login_safety_margin_days")))


@dataclass
class ReminderState:
    sitting: datetime | NoRecordedTime = field(default_factory=NoRecordedTime)
    named: set[LoginEnd] = field(default_factory=set)
    observed: dict[tuple[str, str], ObservedLogin] = field(default_factory=dict)
    accepted_batches: dict[str, tuple[LoginEnd, ...]] = field(default_factory=dict)
    local: tuple[LoginEnd, ...] = ()


def recorded_time(value: object) -> datetime | NoRecordedTime:
    parsed = agent_accounts.login_end_from_iso(value)
    return parsed.at if isinstance(parsed, agent_accounts.LoginEndKnown) else NoRecordedTime()


def local_dates(machine: str) -> tuple[LoginEnd, ...]:
    return tuple(LoginEnd(machine, date.label, date.at) for date in accounts.read_stored_claude_login_dates())


def load_state(path: Path, machine: str) -> ReminderState:
    try:
        return _decode_state(cast(object, json.loads(path.read_text(encoding="utf-8"))), machine)
    except FileNotFoundError:
        return ReminderState()


def _decode_state(document: object, machine: str) -> ReminderState:
    if not isinstance(document, dict):
        raise ValueError("expected reminder state")
    fields = cast(dict[str, object], document)

    def end_from_row(item: dict[str, object]) -> LoginEnd | None:
        label = item.get("label")
        host = item.get("machine")
        if not isinstance(host, str) or not isinstance(label, str):
            return None
        parsed = note_file.parse_account_label(label)
        at = recorded_time(item.get("login_ends_at"))
        if isinstance(parsed, note_file.NumberedAccountLabel) and parsed.tool == "claude" and isinstance(at, datetime):
            return LoginEnd(host, parsed.label, at)
        return None

    def ends(rows: object, *, require_complete: bool = False) -> tuple[LoginEnd, ...]:
        if not isinstance(rows, list):
            return ()
        saved = cast(list[object], rows)
        parsed = tuple(end for item in saved if isinstance(item, dict)
                       and (end := end_from_row(cast(dict[str, object], item))) is not None)
        if require_complete and len(parsed) != len(saved):
            return ()
        return parsed

    named = {end for end in ends(fields.get("named")) if end.machine == machine}
    # Use reported dates when the state has no observations.
    observed = {(end.machine, end.account): ObservedLogin(end) for end in sorted(named)}
    rows = fields.get("observed")
    if isinstance(rows, list):
        for row in cast(list[object], rows):
            if not isinstance(row, dict):
                continue
            item = cast(dict[str, object], row)
            if (end := end_from_row(item)) is not None and end.machine == machine:
                renewed_at = recorded_time(item.get("renewed_at"))
                renewed_end = recorded_time(item.get("renewed_login_end"))
                renewal = (LoginRenewal(renewed_at, renewed_end)
                           if isinstance(renewed_at, datetime) and isinstance(renewed_end, datetime)
                           else NoRecordedTime())
                observed[(end.machine, end.account)] = ObservedLogin(end, renewal)
    accepted_batches: dict[str, tuple[LoginEnd, ...]] = {}
    saved_batches = fields.get("accepted_batches")
    if isinstance(saved_batches, dict):
        for key, entries in cast(dict[object, object], saved_batches).items():
            if not isinstance(key, str) or not key or not isinstance(entries, list):
                continue
            batch_ends = ends(cast(list[object], entries), require_complete=True)
            if batch_ends:
                # Keep Mac-only batches until retirement succeeds.
                local_ends = tuple(end for end in batch_ends if end.machine == machine)
                accepted_batches[key] = local_ends or batch_ends
    local = tuple(end for end in ends(fields.get("local")) if end.machine == machine)
    return ReminderState(sitting=recorded_time(fields.get("sitting")), named=named, observed=observed,
                         accepted_batches=accepted_batches, local=local)


def _same_login_end(first: LoginEnd, second: LoginEnd) -> bool:
    return (first.machine == second.machine and first.account == second.account
            and abs(first.at - second.at) < SAME_LOGIN_END_TOLERANCE)


def _observe_dates(state: ReminderState, dates: tuple[LoginEnd, ...], now: datetime) -> None:
    current_ends = {(end.machine, end.account): end for end in dates}
    state.named = {end for end in state.named
                   if _same_login_end(current_ends.get((end.machine, end.account), end), end)}
    for end in dates:
        key = end.machine, end.account
        previous = state.observed.get(key, ObservedLogin(end))
        renewal = LoginRenewal(now, end.at) if end.at > previous.end.at else previous.renewal
        state.observed[key] = ObservedLogin(end, renewal)


def _state_fields(state: ReminderState) -> dict[str, object]:
    def stamp(at: datetime | NoRecordedTime) -> str:
        return at.isoformat() if isinstance(at, datetime) else ""

    def row(end: LoginEnd) -> dict[str, str]:
        return {"machine": end.machine, "label": end.account, "login_ends_at": end.at.isoformat()}

    def rows(ends: tuple[LoginEnd, ...] | set[LoginEnd]) -> list[dict[str, str]]:
        return [row(end) for end in sorted(ends)]

    observed: list[dict[str, str]] = []
    for key in sorted(state.observed):
        login = state.observed[key]
        item = row(login.end)
        if isinstance(login.renewal, LoginRenewal):
            item["renewed_at"] = login.renewal.observed_at.isoformat()
            item["renewed_login_end"] = login.renewal.login_end.isoformat()
        observed.append(item)

    return {"sitting": stamp(state.sitting), "named": rows(state.named), "local": rows(state.local),
            "observed": observed, "accepted_batches": {key: rows(batch) for key, batch in state.accepted_batches.items()}}


def save_state(path: Path, state: ReminderState) -> None:
    write_text_atomic(path, json.dumps(_state_fields(state)) + "\n", new_file_mode=0o600)


def main(argv: list[str], stderr: TextIO) -> int:
    """Read stored login dates for the Accounts page."""
    if argv != ["read-now"]:
        print("Usage: login_sittings read-now", file=stderr)
        return 2
    try:
        result = read_now(datetime.now(timezone.utc))
    except (OSError, ValueError, RuntimeError) as error:
        print(type(error).__name__, file=stderr)
        return LoginReadExit.FAILED
    if isinstance(result, LoginDatesRead):
        return LoginReadExit.SAVED
    if isinstance(result, ScheduleBusy):
        return LoginReadExit.BUSY
    return LoginReadExit.WRONG_HOST


def _next_sitting(now: datetime, policy: SittingPolicy, state: ReminderState) -> datetime:
    reference = max(now, state.sitting) if isinstance(state.sitting, datetime) else now
    periods = max(0, (reference - policy.first) // policy.interval)
    sitting = policy.first + periods * policy.interval
    if isinstance(state.sitting, datetime) and state.sitting >= sitting:
        return sitting + policy.interval
    return sitting


def next_login_request(now: datetime, policy: SittingPolicy, state: ReminderState,
                       dates: tuple[LoginEnd, ...]) -> ScheduledLoginRequest | NoLoginRequest:
    """Select the next sitting or safety request from the unreported dates."""
    candidates = tuple(end for end in dates if not any(_same_login_end(end, named) for named in state.named))
    if not candidates:
        return NoLoginRequest()
    first = min(candidates, key=lambda end: (end.at, end.account))
    sitting = _next_sitting(now, policy, state)
    safety = max(now, first.at - policy.margin)
    if sitting <= safety:
        ends = tuple(end for end in sorted(candidates) if end.account == first.account)
        return ScheduledLoginRequest(sitting, ReminderBatch("sitting", ends))
    ends = tuple(end for end in candidates if end.at <= safety + policy.margin)
    return ScheduledLoginRequest(safety, ReminderBatch("safety", ends))


def reminder_state_path() -> Path:
    return accounts.accounts_home() / REMINDER_STATE_FILE


def login_requests(reading: accounts.StatusReading, settings: conf.ConfigRead) -> LoginRequests:
    """Use the reminder host's reported requests and stored dates."""
    policy = SittingPolicy.read(settings)
    if remote.local_machine() != policy.machine:
        return LoginRequests((), NoLoginRequest())
    machine = remote.this_machine()
    state = load_state(reminder_state_path(), machine)
    dates = tuple(LoginEnd(machine, label.label, row.login_ends_at.at) for row in reading.rows
                  if row.tool == "claude" and isinstance(row.login_ends_at, agent_accounts.LoginEndKnown)
                  and isinstance(label := note_file.parse_account_label(row.label), note_file.NumberedAccountLabel)
                  and label.tool == "claude")
    latest = {end.account: end for end in dates}
    current = tuple(sorted(
        (end for end in state.named if _same_login_end(latest.get(end.account, end), end)),
        key=lambda end: (end.at, end.account)))
    upcoming = next_login_request(reading.checked_at, policy, state, dates) if current else NoLoginRequest()
    return LoginRequests(current, upcoming)


def reminder_push(ends: tuple[LoginEnd, ...]) -> push_texts.RenderedPush:
    zone = user_zone()
    lines = [f"{end.account}: {end.at.astimezone(zone):%a %m-%d}"
             for end in sorted(ends, key=lambda end: (end.account, end.at))]
    return push_texts.render(TEXT_ID, accounts="\n".join(lines))


def send_push(batch: ReminderBatch) -> PushSent | PushFailed:
    if not switch.allowed(ALERT):
        return PushSent()
    push = reminder_push(batch.ends)
    limit = review.user_send_seconds()
    try:
        done = subprocess.run(push_texts.user_send_argv(push, sender=SENDER, key=batch.key, timeout=limit),
                              capture_output=True, text=True, timeout=send_budget.user_seconds(limit), check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return PushFailed(str(error).splitlines()[0])
    result = send_result.send_outcome(done.returncode, done.stdout)
    if isinstance(result, send_result.ConfirmedSendOutcome) and result.header.outcome in ("sent", "skipped", "kept", "replaced"):
        return PushSent()
    return PushFailed(f"send.py did not accept the login reminder (exit {done.returncode})")


def retire_push(key: str) -> ReminderRetired | ReminderRetirementFailed:
    try:
        done = subprocess.run(push_texts.user_retire_argv(SENDER, key), capture_output=True,
                              timeout=send_budget.user_seconds(review.user_send_seconds()), check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return ReminderRetirementFailed(str(error).splitlines()[0])
    if done.returncode == 0:
        return ReminderRetired()
    return ReminderRetirementFailed(f"send.py did not retire the login reminder (exit {done.returncode})")


def run(now: datetime, *, configuration: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
        machine: Callable[[], str] = remote.local_machine,
        read_local: Callable[[str], tuple[LoginEnd, ...]] = local_dates,
        send: Callable[[ReminderBatch], PushSent | PushFailed] = send_push,
        retire: Callable[[str], ReminderRetired | ReminderRetirementFailed] = retire_push,
        state_path: Path | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT) -> list[str]:
    settings = conf.read("accounts") if isinstance(configuration, conf.UseConfiguredValue) else configuration
    local_host = machine()
    policy = SittingPolicy.read(settings)
    if local_host != policy.machine:
        return []
    path = reminder_state_path() if isinstance(state_path, conf.UseConfiguredValue) else state_path
    with locked_history(path.with_suffix("")) as history:
        if isinstance(history, ScheduleBusy):
            return []
        return _run_claimed(now, policy, path, remote.this_machine(), read_local, send, retire)


def read_now(now: datetime, *,
             configuration: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
             machine: Callable[[], str] = remote.local_machine,
             read_local: Callable[[str], tuple[LoginEnd, ...]] = local_dates,
             state_path: Path | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT
             ) -> LoginDatesRead | ScheduleBusy | LoginReadOnOtherMachine:
    """Save current dates during a single manual pass."""
    settings = conf.read("accounts") if isinstance(configuration, conf.UseConfiguredValue) else configuration
    policy = SittingPolicy.read(settings)
    if machine() != policy.machine:
        return LoginReadOnOtherMachine(policy.machine)
    path = reminder_state_path() if isinstance(state_path, conf.UseConfiguredValue) else state_path
    with locked_history(path.with_suffix("")) as history:
        if isinstance(history, ScheduleBusy):
            return history
        local_alias = remote.this_machine()
        state = load_state(path, local_alias)
        _read_local_claimed(now, path, state, local_alias, read_local)
        return LoginDatesRead()


def _read_local_claimed(now: datetime, path: Path, state: ReminderState, local_alias: str,
                        read_local: Callable[[str], tuple[LoginEnd, ...]]) -> None:
    state.local = read_local(local_alias)
    _observe_dates(state, state.local, now)
    save_state(path, state)


def _run_claimed(now: datetime, policy: SittingPolicy, path: Path, local_alias: str,
                read_local: Callable[[str], tuple[LoginEnd, ...]],
                send: Callable[[ReminderBatch], PushSent | PushFailed],
                retire: Callable[[str], ReminderRetired | ReminderRetirementFailed]) -> list[str]:
    """Read, send, and save while the caller holds the reminder lock."""
    state = load_state(path, local_alias)
    lines: list[str] = []
    try:
        _read_local_claimed(now, path, state, local_alias, read_local)
    finally:
        # Use only saved observations, even if a read or save fails.
        state = load_state(path, local_alias)
        saved_ends = {identity: login.end for identity, login in state.observed.items()}
        batches = tuple(state.accepted_batches.items())
        for key, batch in batches:
            if any(end.machine == local_alias and _same_login_end(saved_ends.get((end.machine, end.account), end), end)
                   for end in batch):
                continue
            outcome = retire(key)
            if isinstance(outcome, ReminderRetirementFailed):
                lines.append(f"login sittings: retirement failed: {outcome.why}")
            else:
                del state.accepted_batches[key]
                lines.append("login sittings: reminder retired")
        if len(state.accepted_batches) < len(batches):
            save_state(path, state)

    def deliver(request: ScheduledLoginRequest) -> bool:
        batch = request.batch
        delivery = send(batch)
        if isinstance(delivery, PushFailed):
            lines.append(f"login sittings: {batch.kind} push failed: {delivery.why}")
            return False
        state.named.update(batch.ends)
        state.accepted_batches[batch.key] = batch.ends
        lines.append(f"login sittings: {batch.kind} reminder accepted")
        return True

    dates = state.local
    request = next_login_request(now, policy, state, dates)
    sitting = _next_sitting(now, policy, state)
    if sitting <= now:
        if isinstance(request, ScheduledLoginRequest) and not deliver(request):
            return lines
        state.sitting = sitting
        save_state(path, state)
        request = next_login_request(now, policy, state, dates)
    if isinstance(request, ScheduledLoginRequest) and request.at <= now and deliver(request):
        save_state(path, state)
    return lines


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], sys.stderr))
