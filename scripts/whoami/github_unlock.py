"""Observe GitHub unlock status and store it on this machine."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfoNotFoundError

from scripts.accounts import role_map
from scripts.agents import remote
from scripts.lib import atomic_file, conf, file_lock, user_zone


HOST_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
COMMAND_TIMEOUT_SECONDS = 2
SSH_TIMEOUT_SECONDS = 6
SHORT_INTERVAL = timedelta(minutes=5)
LATE_INTERVALS = 3
CLOCK_SKEW = timedelta(seconds=60)
GPG_ERR_NO_PIN_ENTRY = 85
UNLOCK_DAYS_KEY = "github_unlock_days"
REMOTE_OBSERVE = (
    'PATH="$PATH:/run/current-system/sw/bin:/etc/profiles/per-user/$USER/bin:/opt/homebrew/bin:/usr/local/bin" '
    '"$HOME/.claude/scripts/lib/py" -m scripts.whoami.github_unlock observe'
)


@dataclass(frozen=True)
class Warm:
    ends_at: datetime


@dataclass(frozen=True)
class Locked:
    """The cache is cold or the unlock has ended."""


@dataclass(frozen=True)
class Unknown:
    """The observation does not confirm the current unlock state."""


@dataclass(frozen=True)
class MachineUnlock:
    machine: str
    state: Warm | Locked | Unknown
    checked_at: datetime | None = None
    late: bool = False


class UnavailableUnlockTime(Enum):
    MISSING = "missing"
    UNREADABLE = "unreadable"


class Relock(Enum):
    """The result of one relock check."""

    NOT_DUE = "not due"
    COLD = "already locked"
    RELOCKED = "relocked"
    NO_SETTING = "github_unlock_days is unusable"
    FAILED = "gpg-agent reload failed"


class SshCache(Enum):
    WARM = "warm"
    COLD = "cold"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class UnlockObservation:
    unlocked_at: datetime | UnavailableUnlockTime
    # Keep the second constructor argument for existing callers.
    _legacy_lifetime_seconds: int | None = field(compare=False, repr=False)
    ssh_key_cached: SshCache
    checked_at: datetime

    def json_line(self) -> str:
        return json.dumps({
            "unlocked_at": self.unlocked_at.isoformat() if isinstance(self.unlocked_at, datetime) else self.unlocked_at.value,
            "ssh_key_cached": self.ssh_key_cached.value,
            "checked_at": self.checked_at.isoformat(),
        }) + "\n"


class ObservationUnavailable(Enum):
    VALUE = "observation unavailable"


class PublishResult(Enum):
    COMPLETE = "complete"
    BUSY = "busy"


@dataclass(frozen=True)
class PeerReadFailed:
    machine: str


class CommandUnavailable(Enum):
    VALUE = "command unavailable"


def _run(*args: str, timeout: int = COMMAND_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str] | CommandUnavailable:
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, env={**os.environ, "LC_ALL": "C"},
                              text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return CommandUnavailable.VALUE


def _unlock_days() -> int | None:
    try:
        return conf.read("accounts").whole(UNLOCK_DAYS_KEY)
    except (OSError, ValueError):
        return None


def _deadline(unlocked_at: datetime, days: int | None) -> datetime | None:
    if days is None:
        return None
    try:
        return unlocked_at + timedelta(days=days)
    except OverflowError:
        return None


def _no_agent(result: subprocess.CompletedProcess[str]) -> bool:
    return (not result.stdout.strip()
            and result.stderr.strip() == "gpg-connect-agent: no gpg-agent running in this session")


def _ssh_cache() -> SshCache:
    result = _run("gpg-connect-agent", "--no-autostart", "keyinfo --ssh-list", "/bye")
    if isinstance(result, CommandUnavailable):
        return SshCache.UNKNOWN
    if _no_agent(result):
        return SshCache.COLD
    lines = result.stdout.splitlines()
    if result.returncode != 0 or any(line == "ERR" or line.startswith("ERR ") for line in lines):
        return SshCache.UNKNOWN
    if not any(line == "OK" or line.startswith("OK ") for line in lines):
        return SshCache.UNKNOWN
    for line in lines:
        fields = line.split()
        if len(fields) >= 7 and fields[1] == "KEYINFO" and fields[6] == "1":
            return SshCache.WARM
    return SshCache.COLD


def _token_cache_is_cold() -> bool:
    result = _run("gpg", "--no-autostart", "--batch", "--yes", "--pinentry-mode", "error", "--quiet",
                  "--status-fd", "2", "--output", os.devnull, "--decrypt", str(Path.home() / ".config/gh/token.gpg"))
    if isinstance(result, CommandUnavailable) or result.returncode == 0:
        return False
    errors = re.finditer(r"^\[GNUPG:\] ERROR pkdecrypt_failed ([0-9]{1,10})$", result.stderr, re.MULTILINE)
    return any(int(error[1]) & 0xffff == GPG_ERR_NO_PIN_ENTRY for error in errors)


def _unlock_time() -> datetime | UnavailableUnlockTime:
    path = Path.home() / ".local/state/github-warmup/unlocked-at"
    try:
        epoch = int(path.read_text(encoding="utf-8").strip())
        return datetime.fromtimestamp(epoch, timezone.utc)
    except FileNotFoundError:
        return UnavailableUnlockTime.MISSING
    except (OSError, ValueError, OverflowError):
        return UnavailableUnlockTime.UNREADABLE


def observe() -> UnlockObservation:
    """Read the unlock time and cache state on this machine."""
    return UnlockObservation(_unlock_time(), None, _ssh_cache(), datetime.now(timezone.utc))


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Expected a timestamp.")
    at = datetime.fromisoformat(value)
    if at.utcoffset() is None:
        raise ValueError("Expected a time zone offset.")
    return at.astimezone(timezone.utc)


def _decode(text: str) -> UnlockObservation:
    document = cast(object, json.loads(text))
    if not isinstance(document, dict):
        raise ValueError("Expected an unlock observation.")
    fields = cast(dict[str, object], document)
    unlock = fields.get("unlocked_at")
    unlocked_at = (UnavailableUnlockTime(unlock)
                   if unlock in (UnavailableUnlockTime.MISSING.value, UnavailableUnlockTime.UNREADABLE.value)
                   else _timestamp(unlock))
    return UnlockObservation(unlocked_at, None, SshCache(fields.get("ssh_key_cached")), _timestamp(fields.get("checked_at")))


def _state_dir() -> Path:
    return Path.home() / ".local/state/github-unlock"


def _remote_read_interval() -> timedelta:
    return timedelta(minutes=conf.read("accounts").whole("github_unlock_remote_read_minutes"))


def _read_peer(machine: str) -> UnlockObservation | ObservationUnavailable:
    result = _run("ssh", "-o", "BatchMode=yes", machine, REMOTE_OBSERVE, timeout=SSH_TIMEOUT_SECONDS)
    if isinstance(result, CommandUnavailable) or result.returncode != 0:
        return ObservationUnavailable.VALUE
    try:
        return _decode(result.stdout)
    except (ValueError, OverflowError, RecursionError):
        return ObservationUnavailable.VALUE


def _peer_read_due(path: Path, now: datetime, interval: timedelta) -> bool:
    try:
        last_attempt = _timestamp(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError, OverflowError):
        return True
    return not timedelta(0) <= now - last_attempt < interval


def _machine_names() -> tuple[str, str]:
    local_alias = remote.machine_alias(remote.local_machine())
    try:
        local = local_alias.alias if isinstance(local_alias, remote.MachineAlias) else remote.this_machine()
        peer = remote.other_machine()
    except StopIteration:
        raise ValueError("Expected two configured workstations.") from None
    if (HOST_NAME.fullmatch(local) is None or HOST_NAME.fullmatch(peer) is None
            or local.casefold() == peer.casefold()):
        raise ValueError("Invalid workstation names.")
    return local, peer


def request_check(machine: str) -> None:
    """Let the next timer pass check the machine for a GitHub access step."""
    try:
        _, peer = _machine_names()
        if machine.casefold() == peer.casefold():
            (_state_dir() / f"{peer}.attempt").unlink(missing_ok=True)
    except (OSError, ValueError):
        # A failed request must not prevent the user from receiving the step.
        pass


def publish() -> PublishResult | PeerReadFailed:
    """Save the local observation and read the peer when its interval ends."""
    folder = _state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(folder / "publish.lock", wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            return PublishResult.BUSY
        machine, peer = _machine_names()
        local = observe()
        atomic_file.write_text_atomic(folder / f"{machine}.json", local.json_line())
        attempt = folder / f"{peer}.attempt"
        unanswered = folder / f"{peer}.unanswered"
        now = datetime.now(timezone.utc)
        interval = _remote_read_interval()
        if interval > SHORT_INTERVAL:
            saved = _read(folder, peer, now, LATE_INTERVALS * interval, _unlock_days())
            if not isinstance(saved.state, Warm):
                interval = SHORT_INTERVAL
        if not _peer_read_due(attempt, now, interval):
            return PublishResult.COMPLETE
        # A stop during the read must leave the read unanswered.
        unanswered.touch()
        atomic_file.write_text_atomic(attempt, now.isoformat() + "\n")
        observation = _read_peer(peer)
        if observation is ObservationUnavailable.VALUE:
            return PeerReadFailed(peer)
        atomic_file.write_text_atomic(folder / f"{peer}.json", observation.json_line())
        unanswered.unlink(missing_ok=True)
        return PublishResult.COMPLETE


def publish_when_due() -> PublishResult | PeerReadFailed:
    """Publish when the saved local check is one peer read interval old, or five minutes after a failed peer read."""
    machine, peer = _machine_names()
    folder = _state_dir()
    now = datetime.now(timezone.utc)
    interval = _remote_read_interval()
    try:
        checked_at = _decode((folder / f"{machine}.json").read_text(encoding="utf-8")).checked_at
    except (OSError, ValueError, OverflowError, RecursionError):
        return publish()
    if timedelta(0) <= now - checked_at < interval:
        if not (folder / f"{peer}.unanswered").exists() or not _peer_read_due(folder / f"{peer}.attempt", now, SHORT_INTERVAL):
            return PublishResult.COMPLETE
        request_check(peer)
    return publish()


def publish_report(publisher: Callable[[], PublishResult | PeerReadFailed]) -> str:
    """Run the publisher and return its failure text, or an empty text."""
    try:
        result = publisher()
    except (OSError, ValueError):
        return "GitHub unlock: could not publish status"
    if isinstance(result, PeerReadFailed):
        return f"GitHub unlock: could not read status from {result.machine}"
    return ""


def _read(folder: Path, machine: str, now: datetime, max_age: timedelta, days: int | None, *,
          include_stale: bool = False, checked_after: datetime | None = None) -> MachineUnlock:
    try:
        observation = _decode((folder / f"{machine}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, OverflowError, RecursionError):
        return MachineUnlock(machine, Unknown())
    checked_at = observation.checked_at
    age = now - checked_at
    if age < -CLOCK_SKEW or (checked_after is not None and checked_at <= checked_after):
        return MachineUnlock(machine, Unknown(), checked_at)
    late = age > max_age
    state = Unknown() if late and not include_stale else _state(observation, now, days)
    return MachineUnlock(machine, state, checked_at, late=late)


def _state(observation: UnlockObservation, now: datetime, days: int | None) -> Warm | Locked | Unknown:
    unlocked_at = observation.unlocked_at
    if unlocked_at is UnavailableUnlockTime.UNREADABLE:
        return Unknown()
    if observation.ssh_key_cached is SshCache.COLD:
        return Locked()
    if not isinstance(unlocked_at, datetime) or unlocked_at > observation.checked_at:
        return Unknown()
    ends_at = _deadline(unlocked_at, days)
    if ends_at is None:
        return Unknown()
    if ends_at <= now:
        return Locked()
    return Warm(ends_at) if observation.ssh_key_cached is SshCache.WARM else Unknown()


def _observation_limits(local: str, peer: str) -> dict[str, timedelta]:
    # The notes timer saves the natedev state each pass. The Mac job saves its state one time in each interval.
    interval = _remote_read_interval()
    return {local: LATE_INTERVALS * (SHORT_INTERVAL if local == role_map.ROLE_MAP_HOST else interval),
            peer: LATE_INTERVALS * interval}


def read_all(now: datetime, *, include_stale: bool = False) -> tuple[MachineUnlock, ...]:
    """Read the saved checks with the age limit for each machine."""
    try:
        machines = _machine_names()
    except (OSError, ValueError):
        return ()
    try:
        folder = _state_dir()
        limits = _observation_limits(*machines)
    except (OSError, ValueError):
        return tuple(MachineUnlock(machine, Unknown()) for machine in machines)
    days = _unlock_days()
    return tuple(_read(folder, machine, now, limits[machine], days, include_stale=include_stale) for machine in machines)


def has_warm_observation_after(machine: str, checked_after: datetime, *, now: datetime) -> bool:
    """Check for a saved warm observation after the supplied time."""
    try:
        limits = _observation_limits(*_machine_names())
        folder = _state_dir()
    except (OSError, ValueError):
        return False
    for name, max_age in limits.items():
        if name.casefold() == machine.casefold():
            reading = _read(folder, name, now, max_age, _unlock_days(), checked_after=checked_after)
            return isinstance(reading.state, Warm)
    return False


def relock() -> Relock:
    """Clear the gpg-agent cache when the unlock is older than github_unlock_days."""
    unlocked_at = _unlock_time()
    if not isinstance(unlocked_at, datetime):
        return Relock.NOT_DUE
    days = _unlock_days()
    ends_at = _deadline(unlocked_at, days)
    if ends_at is None:
        return Relock.NO_SETTING
    if datetime.now(timezone.utc) < ends_at:
        return Relock.NOT_DUE
    if _ssh_cache() is SshCache.COLD and _token_cache_is_cold():
        return Relock.COLD
    if _unlock_time() != unlocked_at or _unlock_days() != days:
        return Relock.NOT_DUE
    result = _run("gpg-connect-agent", "--no-autostart", "RELOADAGENT", "/bye")
    if isinstance(result, CommandUnavailable):
        return Relock.FAILED
    if _no_agent(result):
        return Relock.COLD
    if result.returncode != 0 or result.stdout.strip() != "OK":
        return Relock.FAILED
    return Relock.RELOCKED


def _end() -> tuple[int, str]:
    observation = observe()
    state = _state(observation, observation.checked_at, _unlock_days())
    if isinstance(state, Unknown):
        return 2, "unavailable"
    if isinstance(state, Locked):
        return 1, "locked"
    try:
        end = state.ends_at.astimezone(user_zone.user_zone())
    except (OSError, ValueError, OverflowError, ZoneInfoNotFoundError):
        return 2, "unavailable"
    return 0, f"{end:%a %m-%d %H:%M %Z}"


def main() -> int:
    match sys.argv[1:]:
        case ["observe"]:
            print(observe().json_line(), end="")
            return 0
        case ["end"]:
            code, message = _end()
            print(message)
            return code
        case ["publish"]:
            failure = publish_report(publish_when_due)
            if failure:
                print(failure, file=sys.stderr)
            return 1 if failure else 0
        case ["relock"]:
            result = relock()
            print(result.value)
            return 1 if result in (Relock.NO_SETTING, Relock.FAILED) else 0
        case _:
            print("Usage: python3 -m scripts.whoami.github_unlock (observe | end | publish | relock)", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
