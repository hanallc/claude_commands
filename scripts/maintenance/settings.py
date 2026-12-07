"""Runtime schedules and deadlines for the independent agent-notes parts."""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

from scripts.lib import conf


class Part(str, Enum):
    NOTES = "notes"
    QUOTA = "quota"
    PACER = "pacer"
    REFUSALS = "refusals"
    WATCHDOG = "watchdog"
    LOGINS = "logins"
    PRUNE = "prune"
    FOLDER_SIZE = "folder_size"
    VAULT = "vault"
    VAULT_SAVE = "vault_save"


@dataclass(frozen=True)
class Schedule:
    interval_seconds: float
    timeout_seconds: float


@dataclass(frozen=True)
class InvalidPartSchedule:
    reason: str


@dataclass(frozen=True)
class UsageIntervals:
    claude_seconds: float
    codex_seconds: float


@dataclass(frozen=True)
class Settings:
    job: Schedule
    parts: dict[Part, Schedule | InvalidPartSchedule]
    vault_git_seconds: float
    vault_named_paths: int
    dispatch_seconds: float
    recovery_seconds: float
    recovery_dispatch_seconds: float
    recovery_result_seconds: float


def positive(values: dict[str, object], name: str) -> float:
    value = values.get(name)
    if isinstance(value, bool) or not isinstance(value, (float, int)) or value <= 0 or not math.isfinite(value):
        raise ValueError(f"agent-notes config: {name} must be positive")
    return float(value)


def schedule(config: conf.ConfigRead, prefix: str) -> Schedule:
    return Schedule(config.number(f"{prefix}.interval_seconds"), config.number(f"{prefix}.timeout_seconds"))


def part_schedule(config: conf.ConfigRead, part: Part) -> Schedule | InvalidPartSchedule:
    with conf.diagnostics(report=False):
        try:
            return schedule(config, f"parts.{part.value}")
        except conf.Unusable as error:
            return InvalidPartSchedule(f"Invalid [parts.{part.value}] schedule. {error}")


def part_cadence(part: Part) -> Schedule | InvalidPartSchedule:
    """Read one part's schedule and do not check the other settings."""
    return part_schedule(conf.read("agent_notes"), part)


def usage_only_intervals() -> UsageIntervals:
    """Read both Mac usage intervals from one configuration."""
    config = conf.read("agent_notes")
    key = "mac_usage.interval_seconds"
    try:
        claude_seconds = config.number(key)
        key = "mac_usage.codex_interval_seconds"
        return UsageIntervals(claude_seconds, config.number(key))
    except conf.Unusable as error:
        raise ValueError(f"{config.source}: {key} must be a finite positive number") from error


def settings() -> Settings:
    config = conf.read("agent_notes")
    return Settings(
        job=schedule(config, "job"),
        parts={part: part_schedule(config, part) for part in Part},
        vault_git_seconds=config.number("vault.git_seconds"),
        vault_named_paths=config.whole("vault.named_paths"),
        dispatch_seconds=config.number("watchdog.dispatch_seconds"),
        recovery_seconds=config.number("watchdog.recovery_seconds"),
        recovery_dispatch_seconds=config.number("watchdog.pass_dispatch_seconds"),
        recovery_result_seconds=config.number("watchdog.result_seconds"),
    )
