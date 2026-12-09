"""Refused work outranks a last good usage reading until allowance returns."""
from __future__ import annotations

import fcntl
import json
import math
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast


from scripts.lib import conf, models_registry, registry_rows
from scripts.whoami import agent_accounts, note_file, run_out, usage_store  # noqa: E402

@dataclass(frozen=True)
class KnownReset:
    at: datetime


@dataclass(frozen=True)
class NoResetKnown:
    pass


@dataclass(frozen=True)
class NoWindow:
    pass


@dataclass(frozen=True)
class ReadingWindow:
    left: float
    reset: KnownReset | NoResetKnown
    at: datetime


@dataclass(frozen=True)
class FreshReading:
    weekly: ReadingWindow
    five_hour: ReadingWindow | NoWindow
    credits: str
    weekly_fable: ReadingWindow | NoWindow = field(default_factory=NoWindow, kw_only=True)
    claude_credits: agent_accounts.ClaudeCreditUsage | agent_accounts.NoClaudeCreditReading = field(
        default_factory=agent_accounts.NoClaudeCreditReading, kw_only=True)


@dataclass(frozen=True)
class StaleReading:
    weekly: ReadingWindow | NoWindow = field(default_factory=NoWindow)
    five_hour: ReadingWindow | NoWindow = field(default_factory=NoWindow)
    weekly_fable: ReadingWindow | NoWindow = field(default_factory=NoWindow, kw_only=True)


@dataclass(frozen=True)
class NoReading:
    pass


@dataclass(frozen=True)
class NoClaudeWeeklyCreditBlock:
    """The weekly reading and credit setting do not require refusal."""


def claude_weekly_credit_block(
    credits: agent_accounts.CreditUseSetting, reading: FreshReading | StaleReading | NoReading, now: datetime,
) -> KnownReset | NoClaudeWeeklyCreditBlock:
    """Return the reset for a current, exhausted weekly window with credits off."""
    if isinstance(credits, agent_accounts.CreditsOff) and isinstance(reading, FreshReading):
        weekly = reading.weekly
        reset = weekly.reset
        if weekly.left == 0 and isinstance(reset, KnownReset) and reset.at - run_out.WEEK <= weekly.at <= now < reset.at:
            return reset
    return NoClaudeWeeklyCreditBlock()


@dataclass(frozen=True)
class ClaudeMoveUsageBlock:
    window_name: Literal["weekly", "5-hour"]
    left: float
    reset: KnownReset | NoResetKnown


class NoClaudeMoveUsageBlock:
    """The saved usage does not block a move to this account."""


def claude_move_usage_block(
    credits: agent_accounts.CreditUseSetting, reading: FreshReading, now: datetime,
) -> ClaudeMoveUsageBlock | NoClaudeMoveUsageBlock:
    """Check included usage when paid credits cannot cover the move."""
    paid = reading.claude_credits
    if (isinstance(credits, agent_accounts.CreditsOn) and isinstance(paid, agent_accounts.ClaudeCreditUsage)
            and paid.provider_use is not agent_accounts.ClaudeProviderCreditUse.DISABLED
            and paid.credits_can_pay is not agent_accounts.ClaudeCreditsCanPay.NO
            and not isinstance(paid.balance_usd, agent_accounts.ClaudeCreditAmountUnavailable)
            and math.isfinite(paid.balance_usd) and paid.balance_usd > 0):
        return NoClaudeMoveUsageBlock()
    weekly = reading.weekly
    if weekly.left <= 0 and isinstance(weekly.reset, NoResetKnown) and weekly.at <= now:
        return ClaudeMoveUsageBlock("weekly", weekly.left, weekly.reset)
    weekly_reset = claude_weekly_credit_block(agent_accounts.CreditsOff(), reading, now)
    if isinstance(weekly_reset, KnownReset):
        return ClaudeMoveUsageBlock("weekly", weekly.left, weekly_reset)
    five = reading.five_hour
    if (isinstance(five, ReadingWindow) and five.left <= 0 and five.at <= now
            and (isinstance(five.reset, NoResetKnown) or now < five.reset.at)):
        return ClaudeMoveUsageBlock("5-hour", five.left, five.reset)
    return NoClaudeMoveUsageBlock()


def _reading_window(window: usage_store.StoredWindow) -> ReadingWindow:
    at = datetime.fromisoformat(window["at"])
    if at.tzinfo is None or not math.isfinite(window["left"]):
        raise ValueError("invalid usage reading")
    reset = NoResetKnown() if not window["resets"] else KnownReset(datetime.fromisoformat(window["resets"]))
    if isinstance(reset, KnownReset) and reset.at.tzinfo is None:
        raise ValueError("reset time needs an offset")
    return ReadingWindow(window["left"], reset, at)


@dataclass(frozen=True)
class SharedClaudeWeeklyReading:
    window: usage_store.StoredWindow


@dataclass(frozen=True)
class NoSharedClaudeWeeklyReading:
    pass


def newer_shared_claude_weekly(label: str, login: str, local: usage_store.StoredWindow | None,
                              now: datetime) -> SharedClaudeWeeklyReading | NoSharedClaudeWeeklyReading:
    """Use a newer weekly observation for the same login from the shared account note."""
    parsed = note_file.parse_account_label(label)
    if not isinstance(parsed, note_file.NumberedAccountLabel) or parsed.tool != "claude" or not login:
        return NoSharedClaudeWeeklyReading()
    try:
        note = note_file.read_note(note_file.note_path(parsed.label))
    except conf.Unusable:
        return NoSharedClaudeWeeklyReading()
    if not isinstance(note, note_file.Note) or (note.get("login") or "").casefold() != login.casefold():
        return NoSharedClaudeWeeklyReading()
    left = note_file.remaining(note)
    observed = agent_accounts.parse_reset(note.get("weekly_usage_checked_at"))
    reset = agent_accounts.parse_reset(note.get("weekly_usage_resets_at"))
    if (left is None or not 0 <= left <= 100 or observed is None or observed.tzinfo is None
            or reset is None or reset.tzinfo is None or not reset - run_out.WEEK <= observed <= now < reset):
        return NoSharedClaudeWeeklyReading()
    local_at = agent_accounts.parse_reset(local["at"]) if local is not None else None
    if local_at is not None and local_at.tzinfo is not None and observed <= local_at:
        return NoSharedClaudeWeeklyReading()
    return SharedClaudeWeeklyReading(usage_store.StoredWindow(left=left, resets=reset.isoformat(), at=observed.isoformat()))


def stored_reading(tool: Literal["claude", "codex"], login: str, now: datetime, *,
                   claude_label: str = "") -> FreshReading | StaleReading | NoReading:
    """Read saved usage with the configured age limit."""
    stale_after = timedelta(minutes=conf.read("accounts").whole("usage_stale_minutes"))
    if tool == "claude" and claude_label:
        held = usage_store.load().get(usage_store.key("Claude", login), {})
        shared = newer_shared_claude_weekly(claude_label, login, held.get("weekly"), now)
        if isinstance(shared, SharedClaudeWeeklyReading):
            return usage_reading_with_age(tool, {"weekly": shared.window}, now, stale_after)
        return usage_reading_with_age(tool, held, now, stale_after)
    return stored_reading_with_age(tool, login, now, stale_after)


def stored_reading_with_age(tool: Literal["claude", "codex"], login: str, now: datetime,
                            stale_after: timedelta) -> FreshReading | StaleReading | NoReading:
    """Read saved usage with the caller's age limit."""
    held = usage_store.load().get(usage_store.key(tool.capitalize(), login), {})
    return usage_reading_with_age(tool, held, now, stale_after)


def usage_reading_with_age(tool: Literal["claude", "codex"], held: usage_store.StoredUsage, now: datetime,
                           stale_after: timedelta) -> FreshReading | StaleReading | NoReading:
    """Check the age of one account's saved usage."""
    if "weekly" not in held:
        return NoReading()
    try:
        weekly = _reading_window(held["weekly"])
        five = _reading_window(held["five_hour"]) if "five_hour" in held else NoWindow()
    except (ValueError, TypeError):
        return NoReading()
    fable: ReadingWindow | NoWindow = NoWindow()
    if tool == "claude" and "weekly_fable" in held:
        try:
            fable = _reading_window(held["weekly_fable"])
        except (ValueError, TypeError):
            pass
    if not timedelta(0) <= now - weekly.at <= stale_after:
        return StaleReading(weekly, five, weekly_fable=fable)
    credits = held["credits"]["balance"] if "credits" in held else ""
    claude_credits = (usage_store.stored_claude_credit_usage(held["claude_credits"])
                      if tool == "claude" and "claude_credits" in held else agent_accounts.NoClaudeCreditReading())
    return FreshReading(weekly, five, credits, weekly_fable=fable, claude_credits=claude_credits)


RefusalWindowName = Literal["weekly", "five_hour", "weekly_fable", "unknown"]


@dataclass(frozen=True)
class KnownWindow:
    name: Literal["weekly", "five_hour"]


@dataclass(frozen=True)
class FableWeeklyWindow:
    name: Literal["weekly_fable"] = field(default="weekly_fable", init=False)


@dataclass(frozen=True)
class UnknownWindow:
    pass


RefusalWindow = KnownWindow | FableWeeklyWindow | UnknownWindow


def refusal_window(name: RefusalWindowName) -> RefusalWindow:
    if name == "unknown":
        return UnknownWindow()
    if name == "weekly_fable":
        return FableWeeklyWindow()
    return KnownWindow(name)


def window_name(window: RefusalWindow) -> RefusalWindowName:
    return "unknown" if isinstance(window, UnknownWindow) else window.name


def move_window(window: RefusalWindow) -> Literal["weekly", "five_hour", "unknown"]:
    """Use the weekly category in a Codex move record."""
    if isinstance(window, UnknownWindow):
        return "unknown"
    return "weekly" if isinstance(window, FableWeeklyWindow) else window.name


@dataclass(frozen=True)
class ModelFamily:
    """One Claude model family, such as fable or opus, in lower case."""

    name: str


@dataclass(frozen=True)
class AllModels:
    """The refusal blocks every model on the account."""


@dataclass(frozen=True)
class UnknownFamily:
    """The caller does not know the model family of its work."""


UNKNOWN_FAMILY = UnknownFamily()
ALL_MODELS = AllModels()
FABLE_FAMILY = ModelFamily("fable")
# The provider resets a model family's allowance at most one week after a refusal.
FAMILY_WINDOW = timedelta(days=7)


def claude_families() -> frozenset[str]:
    """Read the family names in [claude.families] of the model registry; an unreadable registry names none."""
    try:
        # Resolve the registry from this call's HOME, as a launch does.
        sections = registry_rows.parse_registry(models_registry.registry_text(models_registry.registry_path(os.environ)))
    except (OSError, ValueError):
        return frozenset()
    return registry_families(sections)


def registry_families(sections: Mapping[str, Mapping[str, str]]) -> frozenset[str]:
    """Take the family names from the keys of [claude.families] in parsed registry sections."""
    return frozenset(name.casefold() for name in sections.get("claude.families", {}))


def model_family(model: str, families: frozenset[str]) -> ModelFamily | UnknownFamily:
    """Name the family of a Claude model ID or alias, such as claude-fable-5-2 or opus.

    Only a name in `families` is a family; any other model, such as opusplan or default, has an unknown family.
    """
    words = model.casefold().partition("[")[0].split("-")
    return next((ModelFamily(word) for word in words if word in families), UNKNOWN_FAMILY)


@dataclass(frozen=True)
class AccountRefusal:
    tool: Literal["claude", "codex"]
    login: str
    window: RefusalWindow
    reset: KnownReset | NoResetKnown
    at: datetime
    family: ModelFamily | AllModels = ALL_MODELS


class RefusalWire(TypedDict):
    tool: str
    login: str
    window: str
    reset: str
    at: str
    family: NotRequired[str]


class RefusalsError(ValueError):
    pass


def store_file() -> Path:
    return Path.home() / ".local" / "state" / "accounts" / "refusals.json"


def key(tool: str, login: str) -> str:
    """The store key of an all-model refusal."""
    return f"{tool.casefold()}:{login.casefold()}"


def refusal_key(refusal: AccountRefusal) -> str:
    """A family refusal has its own key, so it never replaces the all-model record."""
    identity = key(refusal.tool, refusal.login)
    return identity + ":" + refusal.family.name if isinstance(refusal.family, ModelFamily) else identity


def _time(text: str) -> datetime:
    try:
        value = datetime.fromisoformat(text)
    except ValueError as error:
        raise RefusalsError("invalid refusal time") from error
    if value.tzinfo is None:
        raise RefusalsError("refusal time needs an offset")
    return value


def load() -> dict[str, AccountRefusal]:
    path = store_file()
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise RefusalsError(f"refusal store unreadable: {error}") from error
    if not isinstance(raw, dict):
        raise RefusalsError("refusal store must be an object")
    result: dict[str, AccountRefusal] = {}
    for value in cast(dict[str, object], raw).values():
        if not isinstance(value, dict):
            raise RefusalsError("invalid account refusal")
        held = cast(dict[str, object], value)
        if not all(isinstance(held.get(name), str) for name in ("tool", "login", "window", "reset", "at")):
            raise RefusalsError("invalid account refusal fields")
        wire = cast(RefusalWire, cast(object, held))
        if wire["tool"] not in {"claude", "codex"} or not wire["login"] or wire["window"] not in {
            "weekly", "five_hour", "weekly_fable", "unknown",
        }:
            raise RefusalsError("invalid account refusal identity or window")
        window = refusal_window(cast(RefusalWindowName, wire["window"]))
        reset = KnownReset(_time(wire["reset"])) if wire["reset"] else NoResetKnown()
        family = held.get("family", "")
        if not isinstance(family, str) or family and not family.isalpha():
            raise RefusalsError("invalid account refusal family")
        refusal = AccountRefusal(cast(Literal["claude", "codex"], wire["tool"]), wire["login"], window, reset, _time(wire["at"]),
                                 ModelFamily(family.casefold()) if family else ALL_MODELS)
        result[refusal_key(refusal)] = refusal
    return result


def _wire(refusal: AccountRefusal) -> RefusalWire:
    wire = RefusalWire(tool=refusal.tool, login=refusal.login,
        window=window_name(refusal.window),
        reset=refusal.reset.at.isoformat() if isinstance(refusal.reset, KnownReset) else "", at=refusal.at.isoformat())
    if isinstance(refusal.family, ModelFamily):
        wire["family"] = refusal.family.name
    return wire


def write_refusal(refusal: AccountRefusal) -> None:
    """Merge one account under a lock and replace the store atomically."""
    path = store_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        held = load()
        identity = refusal_key(refusal)
        previous = held.get(identity)
        if previous is not None and previous.at > refusal.at:
            return
        held[identity] = refusal
        wire = {identity: _wire(item) for identity, item in held.items()}
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".refusals-")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                _ = output.write(json.dumps(wire, indent=2, sort_keys=True) + "\n")
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)


def resolved(refusal: AccountRefusal, reading: FreshReading | StaleReading | NoReading, now: datetime) -> bool:
    if isinstance(refusal.family, ModelFamily) or isinstance(refusal.window, FableWeeklyWindow):
        # A family refusal resolves at its reset.
        return now >= (refusal.reset.at if isinstance(refusal.reset, KnownReset) else refusal.at + FAMILY_WINDOW)
    if isinstance(refusal.window, KnownWindow) and isinstance(refusal.reset, KnownReset) and refusal.reset.at <= now:
        return True
    if not isinstance(reading, FreshReading):
        return False
    if isinstance(refusal.window, KnownWindow):
        window = reading.weekly if refusal.window.name == "weekly" else reading.five_hour
        return (isinstance(window, ReadingWindow) and window.at > refusal.at
                and (window.left > 0 and (isinstance(window.reset, NoResetKnown) or window.reset != refusal.reset)
                     or isinstance(window.reset, KnownReset)
                     and isinstance(refusal.reset, KnownReset) and window.reset.at > refusal.reset.at))
    windows = ((reading.weekly,) if isinstance(reading.five_hour, NoWindow)
               else (reading.weekly, reading.five_hour))
    return all(window.at > refusal.at and window.left > 0 for window in windows)


def applies_to_family(scope: ModelFamily | AllModels, family: ModelFamily | UnknownFamily) -> bool:
    return isinstance(scope, AllModels) or isinstance(family, UnknownFamily) or scope == family


def applicable(held: Mapping[str, AccountRefusal], tool: str, login: str,
               family: ModelFamily | UnknownFamily) -> tuple[AccountRefusal, ...]:
    """The account's refusals that apply to work of this family; an unknown family takes every refusal."""
    return tuple(refusal for refusal in held.values()
                 if key(refusal.tool, refusal.login) == key(tool, login)
                 and applies_to_family(refusal.family, family))


def blocking(held: Mapping[str, AccountRefusal], tool: str, login: str, family: ModelFamily | UnknownFamily,
             reading: FreshReading | StaleReading | NoReading, now: datetime) -> AccountRefusal | None:
    """The first unresolved refusal that keeps work of this family off the account."""
    return next((refusal for refusal in applicable(held, tool, login, family)
                 if not resolved(refusal, reading, now)), None)
