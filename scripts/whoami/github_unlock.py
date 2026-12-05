"""Observe GitHub unlock status and store it on this machine."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import cast

from scripts.agents import remote
from scripts.lib import atomic_file, conf, file_lock, user_zone


HOST_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
COMMAND_TIMEOUT_SECONDS = 2
SSH_TIMEOUT_SECONDS = 6
CLOCK_SKEW = timedelta(seconds=60)
CACHE_LIFETIME_OPTIONS = ("max-cache-ttl-ssh", "max-cache-ttl")
AGENT_ELAPSED = re.compile(r"(?:(\d+)-)?(?:(\d+):)?(\d{2}):(\d{2})")
AGENT_CACHE_LIMIT_UNKNOWN = "Agent cache limit unknown"
UNLOCK_DAYS_KEY = "github_unlock_days"
REMOTE_OBSERVE = (
    'PATH="$PATH:/run/current-system/sw/bin:/etc/profiles/per-user/$USER/bin:/opt/homebrew/bin:/usr/local/bin" '
    '"$HOME/.claude/scripts/lib/py" -m scripts.whoami.github_unlock observe'
)


@dataclass(frozen=True)
class Warm:
    ends_at: datetime
    cache_limit_known: bool = True


@dataclass(frozen=True)
class Locked:
    """The unlock is absent, the cache is cold, or the unlock has ended."""


@dataclass(frozen=True)
class Unknown:
    """The observation does not confirm the current unlock state."""


@dataclass(frozen=True)
class MachineUnlock:
    machine: str
    state: Warm | Locked | Unknown


class UnavailableUnlockTime(Enum):
    MISSING = "missing"
    UNREADABLE = "unreadable"


class UnavailableLifetime(Enum):
    UNKNOWN = "unknown"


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
    lifetime_seconds: int | UnavailableLifetime
    ssh_key_cached: SshCache
    checked_at: datetime

    def json_line(self) -> str:
        return json.dumps({
            "unlocked_at": self.unlocked_at.isoformat() if isinstance(self.unlocked_at, datetime) else self.unlocked_at.value,
            "lifetime_seconds": self.lifetime_seconds if isinstance(self.lifetime_seconds, int) else self.lifetime_seconds.value,
            "lifetime_verified": isinstance(self.lifetime_seconds, int),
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


def _unlock_days() -> int | UnavailableLifetime:
    try:
        return conf.read("accounts").whole(UNLOCK_DAYS_KEY)
    except (OSError, ValueError):
        return UnavailableLifetime.UNKNOWN


def _agent_start(home: Path) -> datetime | None:
    result = _run("gpg-connect-agent", "--no-autostart", "GETINFO pid", "/bye")
    if isinstance(result, CommandUnavailable) or result.returncode != 0:
        return None
    pid = re.fullmatch(r"D ([1-9][0-9]*)\nOK\n?", result.stdout)
    if pid is None:
        return None
    before = datetime.now(timezone.utc)
    process = _run("ps", "-ww", "-p", pid[1], "-o", "etime=", "-o", "args=")
    if isinstance(process, CommandUnavailable) or process.returncode != 0:
        return None
    fields = process.stdout.split()
    if len(fields) < 2 or Path(fields[1]).name != "gpg-agent":
        return None
    flags = fields[2:]
    if "--homedir" in flags:
        index = flags.index("--homedir")
        if flags[index + 1:index + 2] != [str(home)]:
            return None
        del flags[index:index + 2]
    if set(flags) - {"--daemon", "--supervised", "--use-standard-socket"}:
        return None
    elapsed = AGENT_ELAPSED.fullmatch(fields[0])
    if elapsed is None:
        return None
    days, hours, minutes, seconds = (int(value or 0) for value in elapsed.groups())
    # Subtract one second because ps rounds the elapsed time to whole seconds.
    return before - timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds + 1)


def _config_changed_at(path: Path) -> int:
    changed_at = 0
    for _ in range(40):
        changed_at = max(changed_at, path.lstat().st_ctime_ns)
        if not path.is_symlink():
            return changed_at
        path = path.parent / path.readlink()
    raise OSError("Too many gpg-agent configuration links.")


def _lifetime_seconds() -> int | UnavailableLifetime:
    home = Path(os.environ.get("GNUPGHOME") or Path.home() / ".gnupg")
    path = home / "gpg-agent.conf"
    started = _agent_start(home)
    try:
        changed_at = _config_changed_at(path)
    except OSError:
        return UnavailableLifetime.UNKNOWN
    # gpgconf reads the file. The running agent can still use an older file.
    if started is None or changed_at >= started.timestamp() * 1_000_000_000:
        return UnavailableLifetime.UNKNOWN
    result = _run("gpgconf", "--list-options", "gpg-agent")
    if isinstance(result, CommandUnavailable) or result.returncode != 0:
        return UnavailableLifetime.UNKNOWN
    try:
        if _config_changed_at(path) != changed_at:
            return UnavailableLifetime.UNKNOWN
    except OSError:
        return UnavailableLifetime.UNKNOWN
    values: dict[str, int] = {}
    for line in result.stdout.splitlines():
        fields = line.split(":")
        if len(fields) >= 10 and fields[0] in CACHE_LIFETIME_OPTIONS:
            try:
                seconds = int(fields[9])
            except ValueError:
                continue
            if seconds >= 0:
                values[fields[0]] = seconds
    return min(values.values()) if len(values) == len(CACHE_LIFETIME_OPTIONS) else UnavailableLifetime.UNKNOWN


def _ssh_cache() -> SshCache:
    result = _run("gpg-connect-agent", "--no-autostart", "keyinfo --ssh-list", "/bye")
    if isinstance(result, CommandUnavailable):
        return SshCache.UNKNOWN
    if (not result.stdout.strip()
            and result.stderr.strip() == "gpg-connect-agent: no gpg-agent running in this session"):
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
    """Read the unlock time, cache lifetime, and cache state on this machine."""
    return UnlockObservation(_unlock_time(), _lifetime_seconds(), _ssh_cache(), datetime.now(timezone.utc))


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
    seconds = fields.get("lifetime_seconds")
    if seconds == UnavailableLifetime.UNKNOWN.value:
        lifetime = UnavailableLifetime.UNKNOWN
    elif isinstance(seconds, int) and not isinstance(seconds, bool) and seconds >= 0:
        lifetime = seconds if fields.get("lifetime_verified") is True else UnavailableLifetime.UNKNOWN
    else:
        raise ValueError("Expected a cache lifetime.")
    return UnlockObservation(unlocked_at, lifetime, SshCache(fields.get("ssh_key_cached")),
                             _timestamp(fields.get("checked_at")))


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
        now = datetime.now(timezone.utc)
        if not _peer_read_due(attempt, now, _remote_read_interval()):
            return PublishResult.COMPLETE
        atomic_file.write_text_atomic(attempt, now.isoformat() + "\n")
        observation = _read_peer(peer)
        if observation is ObservationUnavailable.VALUE:
            return PeerReadFailed(peer)
        atomic_file.write_text_atomic(folder / f"{peer}.json", observation.json_line())
        return PublishResult.COMPLETE


def _read(path: Path, now: datetime, max_age: timedelta, days: int | UnavailableLifetime, *,
          checked_after: datetime | None = None) -> Warm | Locked | Unknown:
    try:
        observation = _decode(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, OverflowError, RecursionError):
        return Unknown()
    if not -CLOCK_SKEW <= now - observation.checked_at <= max_age:
        return Unknown()
    if checked_after is not None and observation.checked_at <= checked_after:
        return Unknown()
    return _state(observation, now, days)


def _state(observation: UnlockObservation, now: datetime, days: int | UnavailableLifetime) -> Warm | Locked | Unknown:
    unlocked_at = observation.unlocked_at
    if unlocked_at is UnavailableUnlockTime.UNREADABLE:
        return Unknown()
    if unlocked_at is UnavailableUnlockTime.MISSING or observation.ssh_key_cached is SshCache.COLD:
        return Locked()
    lifetime = observation.lifetime_seconds
    if unlocked_at > observation.checked_at or isinstance(days, UnavailableLifetime):
        return Unknown()
    try:
        duration = timedelta(days=days)
        if isinstance(lifetime, int) and lifetime < duration.total_seconds():
            duration = timedelta(seconds=lifetime)
        ends_at = unlocked_at + duration
    except OverflowError:
        return Unknown()
    if ends_at <= now:
        return Locked()
    return Warm(ends_at, isinstance(lifetime, int)) if observation.ssh_key_cached is SshCache.WARM else Unknown()


def _observation_max_age() -> timedelta:
    return 3 * _remote_read_interval()


def read_all(now: datetime) -> tuple[MachineUnlock, ...]:
    """Read saved observations with a maximum age of three peer intervals."""
    try:
        machines = _machine_names()
    except (OSError, ValueError):
        return ()
    try:
        folder = _state_dir()
        max_age = _observation_max_age()
    except (OSError, ValueError):
        return tuple(MachineUnlock(machine, Unknown()) for machine in machines)
    days = _unlock_days()
    return tuple(MachineUnlock(machine, _read(folder / f"{machine}.json", now, max_age, days)) for machine in machines)


def has_warm_observation_after(machine: str, checked_after: datetime, *, now: datetime) -> bool:
    """Check for a saved warm observation after the supplied time."""
    try:
        names = _machine_names()
        folder = _state_dir()
        max_age = _observation_max_age()
    except (OSError, ValueError):
        return False
    for name in names:
        if name.casefold() == machine.casefold():
            state = _read(folder / f"{name}.json", now, max_age, _unlock_days(), checked_after=checked_after)
            return isinstance(state, Warm)
    return False


def relock() -> Relock:
    """Clear the gpg-agent cache when the unlock is older than github_unlock_days."""
    unlocked_at = _unlock_time()
    if not isinstance(unlocked_at, datetime):
        return Relock.NOT_DUE
    days = _unlock_days()
    if isinstance(days, UnavailableLifetime):
        return Relock.NO_SETTING
    try:
        ends_at = unlocked_at + timedelta(days=days)
    except OverflowError:
        return Relock.NO_SETTING
    if datetime.now(timezone.utc) < ends_at:
        return Relock.NOT_DUE
    if _ssh_cache() is SshCache.COLD:
        return Relock.COLD
    if _unlock_time() != unlocked_at or _unlock_days() != days:
        return Relock.NOT_DUE
    result = _run("gpg-connect-agent", "--no-autostart", "RELOADAGENT", "/bye")
    if isinstance(result, CommandUnavailable) or result.returncode != 0 or result.stdout.strip() != "OK":
        return Relock.FAILED
    return Relock.RELOCKED


def main() -> int:
    match sys.argv[1:]:
        case ["observe"]:
            print(observe().json_line(), end="")
            return 0
        case ["end"]:
            observation = observe()
            state = _state(observation, observation.checked_at, _unlock_days())
            if not isinstance(state, Warm):
                print("locked")
                return 1
            limit = "" if state.cache_limit_known else f" ({AGENT_CACHE_LIMIT_UNKNOWN})"
            print(f"{state.ends_at.astimezone(user_zone.user_zone()):%a %m-%d %H:%M %Z}{limit}")
            return 0
        case ["relock"]:
            result = relock()
            print(result.value)
            return 1 if result in (Relock.NO_SETTING, Relock.FAILED) else 0
        case _:
            print("Usage: python3 -m scripts.whoami.github_unlock (observe | end | relock)", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
