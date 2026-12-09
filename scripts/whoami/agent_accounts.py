"""Claude and Codex account identity and weekly quota, shared by whoami and agent_notes.

Two kinds of source, and callers pick by cost:

- live: `claude auth status` plus the OAuth usage endpoint, and `codex app-server`
  over stdio. Authoritative, but each call spawns a CLI or hits the network.
- on disk: what the CLIs already wrote for the account logged in right now. Claude
  Code keeps `oauthAccount` and a `cachedUsageUtilization` snapshot in its
  `.claude.json`; Codex keeps an OIDC id_token in `auth.json` whose payload carries
  the email. Free to read, so safe on a two-minute timer.

Each credential store describes its home's current login. Every signed-in Codex
home can be read live; saved usage remains an observation, without credentials.

Nothing here returns or prints a credential: tokens are read only to be sent to
the endpoint that issued them, or decoded for the email claim.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import math
import re
import shutil
import shlex
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from enum import Enum, StrEnum
from functools import lru_cache
from importlib import import_module
from pathlib import Path
from collections.abc import Awaitable, Iterator, Mapping
from threading import Lock
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict, cast
from zoneinfo import ZoneInfo

from scripts.lib import atomic_file, conf, file_lock
from scripts.lib.agent_program import resolve_program
from scripts.maintenance.schedule import IntervalHistory

if TYPE_CHECKING:
    # The live readers import these when they run; a disk read starts faster without them.
    import asyncio
    import http.client


@dataclass(frozen=True)
class KnownCodexAccount:
    home: Path
    login: str
    label: str


@dataclass(frozen=True)
class UnknownCodexAccount:
    home: Path
    reason: str


RefusingCodexAccount = KnownCodexAccount | UnknownCodexAccount


class StoredCodexAccount(TypedDict):
    home: str
    login: str
    label: str


def codex_account(home: Path) -> RefusingCodexAccount:
    from scripts.whoami.note_file import read_notes

    login = codex_email_on_disk(home)
    if not login:
        return UnknownCodexAccount(home, "the home's sign-in cannot be read")
    for note in read_notes():
        if note.tool == "codex" and (note.get("login") or "").casefold() == login.casefold():
            return KnownCodexAccount(home, login, note.label)
    return UnknownCodexAccount(home, "the signed-in account has no named note")


@dataclass(frozen=True)
class CreditsOn:
    """This account may pay for work after its allowance is used."""


@dataclass(frozen=True)
class CreditsOff:
    """Only this account's included allowance may pay for work."""


CreditUseSetting = CreditsOn | CreditsOff
CodexCreditsSetting = CreditUseSetting


def codex_credit_accounts() -> frozenset[str]:
    """The Codex accounts that the accounts config allows to spend paid credits."""
    return frozenset(conf.read("accounts").text("codex_credit_accounts").split()) - {"none"}


def codex_credits_setting(label: str) -> CodexCreditsSetting:
    """An account not named in codex_credit_accounts uses only its included allowance."""
    return CreditsOn() if label in codex_credit_accounts() else CreditsOff()


CLAUDE_CREDIT_USE_KEY = "claude_credit_accounts"
_claude_credit_warning_lock = Lock()


@dataclass(frozen=True)
class AllClaudeCreditAccounts:
    """Every Claude account may use credits."""


@dataclass(frozen=True)
class NamedClaudeCreditAccounts:
    """Only these Claude accounts may use credits."""

    labels: frozenset[str]


def parse_claude_credit_accounts(value: str) -> AllClaudeCreditAccounts | NamedClaudeCreditAccounts:
    """Read all, none, or a list of numbered Claude labels."""
    labels = value.split()
    if labels == ["all"]:
        return AllClaudeCreditAccounts()
    if labels == ["none"]:
        return NamedClaudeCreditAccounts(frozenset())
    if labels and all(re.fullmatch(r"claude[1-9][0-9]*", label) for label in labels):
        return NamedClaudeCreditAccounts(frozenset(labels))
    raise ValueError("Use all, none, or a space-separated list of claudeN labels.")


@lru_cache(maxsize=64)
def _report_invalid_claude_credit_accounts(_stamp: conf.ConfigurationStamp | conf.UnstampedConfiguration,
                                           reason: str) -> None:
    print(f"warning: {reason} Credits stay on for every Claude account.", file=sys.stderr)


def claude_credits_setting(label: str, *, report_invalid: bool = True) -> CreditUseSetting:
    """Read the Claude credit policy. An invalid policy keeps credits on."""
    settings = conf.read("accounts")
    try:
        allowed = settings.value(CLAUDE_CREDIT_USE_KEY, parse_claude_credit_accounts,
                                 default=AllClaudeCreditAccounts(), recover_invalid=False)
    except conf.Unusable as error:
        if report_invalid:
            with _claude_credit_warning_lock:
                _report_invalid_claude_credit_accounts(settings.stamp, str(error))
        return CreditsOn()
    return CreditsOn() if isinstance(allowed, AllClaudeCreditAccounts) or label in allowed.labels else CreditsOff()


class ClaudeProviderCreditUse(StrEnum):
    """Credit use reported by Claude."""

    ENABLED = "enabled"
    DISABLED = "disabled"
    UNKNOWN = "unknown"


class ClaudeCreditsCanPay(StrEnum):
    """Whether Claude reports that credits can pay for usage."""

    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"

    @classmethod
    def decode(cls, value: object) -> ClaudeCreditsCanPay:
        if value is True or (isinstance(value, str) and value == cls.YES):
            return cls.YES
        if value is False or (isinstance(value, str) and value == cls.NO):
            return cls.NO
        return cls.UNKNOWN


class ClaudeCreditAmountUnavailable(Enum):
    UNAVAILABLE = "unavailable"


ClaudeCreditAmount = float | ClaudeCreditAmountUnavailable


@dataclass(frozen=True)
class ClaudeCreditUsage:
    """Claude's reported credit use and amounts in USD."""

    provider_use: ClaudeProviderCreditUse
    balance_usd: ClaudeCreditAmount = ClaudeCreditAmountUnavailable.UNAVAILABLE
    spent_usd: ClaudeCreditAmount = ClaudeCreditAmountUnavailable.UNAVAILABLE
    limit_usd: ClaudeCreditAmount = ClaudeCreditAmountUnavailable.UNAVAILABLE
    credits_can_pay: ClaudeCreditsCanPay = field(default=ClaudeCreditsCanPay.UNKNOWN, kw_only=True)


@dataclass(frozen=True)
class NoClaudeCreditReading:
    """No Claude credit observation is available."""


@dataclass(frozen=True)
class CodexHomeHoldingLogin:
    label: str
    home: Path
    login: str


@dataclass(frozen=True)
class CodexSetupHome:
    """No existing home holds this account's login yet."""
    label: str
    home: Path


def codex_account_home(label: str) -> CodexHomeHoldingLogin | CodexSetupHome:
    from scripts.whoami.note_file import Note, NumberedAccountLabel, parse_account_label, note_path, read_note

    parsed = parse_account_label(label)
    if not isinstance(parsed, NumberedAccountLabel) or parsed.tool != "codex":
        raise ValueError(f"accounts: {label} is not a codexN label")
    label = parsed.label
    note = read_note(note_path(label))
    login = (note.get("login") or "") if isinstance(note, Note) else ""
    if login:
        for home in codex_homes(Path.home() / ".codex"):
            if home.is_symlink() or (home / "auth.json").is_symlink():
                continue
            held = codex_email_on_disk(home)
            if held and held.casefold() == login.casefold():
                return CodexHomeHoldingLogin(label, home, held)
    return CodexSetupHome(label, Path.home() / f".codex{parsed.number}")


def codex_home_role_label(home: Path) -> str:
    """A signed-in account's note number, or its folder when unnamed."""
    identity = codex_account(home)
    return identity.label if isinstance(identity, KnownCodexAccount) else codex_home_display(home)


def codex_home_matches_label(home: Path, label: str) -> bool:
    """Match only a numbered account label to the home holding its login."""
    from scripts.whoami.note_file import NumberedAccountLabel, parse_account_label

    parsed = parse_account_label(label)
    if not isinstance(parsed, NumberedAccountLabel) or parsed.tool != "codex":
        return False
    return (parsed.label == codex_home_role_label(home)
            or codex_account_home(parsed.label).home == home)


ClaudeRole = Literal["showrunners", "unit directors"]


@dataclass(frozen=True)
class NumberedAccount:
    """A readable login with an account note, fit to name a destination."""

    label: str
    home: Path
    login: str


@dataclass(frozen=True)
class UnnotedLogin:
    """A signed-in home whose login has no numbered account note."""

    home: Path
    login: str


@dataclass(frozen=True)
class UnreadableIdentity:
    """A home whose signed-in identity cannot be read."""

    home: Path
    reason: str


AccountIdentity = NumberedAccount | UnnotedLogin | UnreadableIdentity


@dataclass(frozen=True)
class CheckedNamedClaudeAccount:
    """A named directory fit to read, with its numbered identity."""

    label: str
    directory: Path
    identity: NumberedAccount


@dataclass(frozen=True)
class ClaudeAccountsInUse:
    """One run's readable accounts and local sessions' logins."""

    home_directory_account: AccountIdentity
    multiple_accounts: bool
    named_accounts: tuple[CheckedNamedClaudeAccount, ...]
    live_logins: frozenset[str]
    live_directories: tuple[Path, ...] = ()

    def is_home_directory_login(self, login: str) -> bool:
        return (isinstance(self.home_directory_account, (NumberedAccount, UnnotedLogin))
                and login.casefold() == self.home_directory_account.login.casefold())

    def is_in_use(self, login: str) -> bool:
        return self.is_home_directory_login(login) or login.casefold() in self.live_logins


WEEK_MINUTES = 7 * 24 * 60
FIVE_HOUR_MINUTES = 5 * 60
EASTERN = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class Quota:
    label: str
    used_percent: float | None
    resets_at: datetime | None

    @property
    def remaining_percent(self) -> float | None:
        if self.used_percent is None or not math.isfinite(self.used_percent):
            return None
        return max(0, min(100, 100 - self.used_percent))


@dataclass(frozen=True)
class ClaudeDirectorySource:
    """A Claude reading obtained using this account directory."""

    directory: Path


@dataclass(frozen=True)
class CodexHomeSource:
    """A Codex reading obtained using this account home."""

    home: Path


@dataclass(frozen=True)
class AccountSourceUnspecified:
    """The report does not identify an account directory or home."""


@dataclass(frozen=True)
class NoCodexStartupFailure:
    """No numbered-home startup failure was detected for this report."""


@dataclass(frozen=True)
class CodexStartupFailure:
    """A numbered home did not answer initialize and needs setup."""

    home: Path
    setup_command: str

    @property
    def problem(self) -> str:
        return f"Codex did not start at {codex_home_display(self.home)}; run {self.setup_command} and try again"


CodexStartupStatus = NoCodexStartupFailure | CodexStartupFailure


@dataclass(frozen=True)
class StaleTokenSkip:
    """The weekly read was skipped because only a Claude session can renew the login."""


@dataclass(frozen=True)
class NoWeeklyReadSkip:
    """The read was not skipped for an expired login token."""


class UsageReadOutcome(str, Enum):
    """The result of the latest attempt to read a login's usage."""

    HELD = "held"
    OK = "ok"
    STALE_TOKEN = "stale_token"
    NO_LOGIN_TOKEN = "no_login_token"
    CREDENTIALS_UNAVAILABLE = "credentials_unavailable"
    REFUSED_401 = "refused_401"
    RATE_LIMITED_429 = "rate_limited_429"
    ERROR = "error"


@dataclass(frozen=True)
class UsageReadClaim:
    """This reader owns the login's attempt at this time."""

    at: datetime


@dataclass(frozen=True)
class UsageReadUnclaimed:
    """This report has no stored read claim."""


@dataclass(frozen=True)
class UsageReadHeld:
    """Another recent attempt supplies this login's reading."""


class UsageReadStore(Protocol):
    """The store claims and keeps each live usage attempt."""

    def claim_read(self, login: str, now: datetime) -> UsageReadClaim | UsageReadHeld: ...
    def finish_read(self, login: str, claim: UsageReadClaim, report: Report) -> None: ...
    def save(self, reports: list[Report], checked_at: datetime, logins: dict[str, str] | None = None) -> None: ...
    def key(self, tool: str, login: str) -> str: ...
    def store_file(self) -> Path: ...


@dataclass(frozen=True)
class KnownUsageLogin:
    """The caller already knows which login this directory holds."""

    login: str


@dataclass(frozen=True)
class UnknownUsageLogin:
    """The caller has no login to use if the identity read fails."""


@dataclass(frozen=True)
class UsageClaimFailed:
    reason: str


@dataclass(frozen=True)
class UsageSaveFailed:
    reason: str


UsageStoreWarning = UsageClaimFailed | UsageSaveFailed


@dataclass(frozen=True)
class LoginEndKnown:
    """The server time limit for a Claude login."""

    at: datetime


@dataclass(frozen=True)
class LoginEndUnknown:
    """The reading has no login end date."""


@dataclass(frozen=True)
class NoFableQuota:
    """The usage response has no readable Fable window."""


class ClaudeResetCountUnavailable(Enum):
    UNAVAILABLE = "unavailable"


ClaudeResetCount = int | ClaudeResetCountUnavailable


@dataclass(frozen=True, kw_only=True)
class ClaudeResetCounts:
    weekly: ClaudeResetCount = ClaudeResetCountUnavailable.UNAVAILABLE
    fable: ClaudeResetCount = ClaudeResetCountUnavailable.UNAVAILABLE


def usage_store_warning_line(warning: UsageStoreWarning) -> str:
    if isinstance(warning, UsageClaimFailed):
        return f"usage store: could not claim the read; {warning.reason}; read without a hold"
    return f"usage store: could not save the read; {warning.reason}; keep the live report"


@dataclass
class Report:
    """One tool's account. `problem` replaces the account lines; `quota_problem` follows them."""

    tool: str
    email: str | None = None
    plan: str | None = None
    quotas: list[Quota] = field(default_factory=list)
    weekly_fable: Quota | NoFableQuota = field(default_factory=NoFableQuota, kw_only=True)
    problem: str | None = None
    quota_problem: str | None = None
    claude_reset_counts: ClaudeResetCounts = field(default_factory=ClaudeResetCounts, kw_only=True)
    # Codex reset credits.
    limit_reset_count: int | None = None
    limit_reset_expirations: list[datetime] = field(default_factory=list)
    # The 5-hour window, kept out of `quotas`, which hold the weekly ones.
    five_hour: Quota | None = None
    # Codex credits that carry work past the weekly allowance: whole credits, "unlimited", or "null"
    # when the rate limits were read and report none. None means they were not read.
    credit_balance: str | None = None
    claude_credits: ClaudeCreditUsage | NoClaudeCreditReading = field(default_factory=NoClaudeCreditReading, kw_only=True)
    source: ClaudeDirectorySource | CodexHomeSource | AccountSourceUnspecified = field(default_factory=AccountSourceUnspecified)
    codex_startup: CodexStartupStatus = field(default_factory=NoCodexStartupFailure)
    weekly_read_skip: StaleTokenSkip | NoWeeklyReadSkip = field(default_factory=NoWeeklyReadSkip)
    usage_read_outcome: UsageReadOutcome = UsageReadOutcome.ERROR
    usage_read_claim: UsageReadClaim | UsageReadUnclaimed = field(default_factory=UsageReadUnclaimed)
    last_known_login: KnownUsageLogin | UnknownUsageLogin = field(default_factory=UnknownUsageLogin)
    store_warnings: tuple[UsageStoreWarning, ...] = ()
    login_ends_at: LoginEndKnown | LoginEndUnknown = field(default_factory=LoginEndUnknown)

    @property
    def weekly_reset(self) -> datetime | None:
        """The main weekly window's reset, not a per-model one."""
        for quota in self.quotas:
            if quota.label == "Weekly":
                return quota.resets_at
        return None

    @property
    def weekly_remaining(self) -> float | None:
        for quota in self.quotas:
            if quota.label == "Weekly":
                return quota.remaining_percent
        return None

    def usage_observed_at(self, checked_at: datetime) -> datetime:
        """Use the read claim time when the report has a claim."""
        return self.usage_read_claim.at if isinstance(self.usage_read_claim, UsageReadClaim) else checked_at


WEEKLY_HISTORY_WINDOW = timedelta(days=35)


@dataclass(frozen=True)
class WeeklyUsageObservation:
    at: datetime
    left: float
    reset: datetime | None


def _usage_read_store() -> UsageReadStore:
    return cast(UsageReadStore, cast(object, import_module("scripts.whoami.usage_store")))


def _weekly_history_path(store: UsageReadStore, tool: str, login: str) -> Path:
    key = hashlib.sha256(store.key(tool, login).encode()).hexdigest()
    return store.store_file().parent / "weekly-history" / f"{key}.json"


def _read_weekly_history(path: Path) -> dict[datetime, WeeklyUsageObservation]:
    try:
        document = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    if not isinstance(document, list):
        raise ValueError(f"{path}: invalid weekly history")
    observations: dict[datetime, WeeklyUsageObservation] = {}
    for item in cast(list[object], document):
        if not isinstance(item, list):
            raise ValueError(f"{path}: invalid weekly observation")
        fields = cast(list[object], item)
        if len(fields) != 3:
            raise ValueError(f"{path}: invalid weekly observation")
        stamp, left, boundary = fields
        if (not isinstance(stamp, str) or not isinstance(left, (float, int)) or isinstance(left, bool)
                or not 0 <= left <= 100 or not (boundary is None or isinstance(boundary, str))):
            raise ValueError(f"{path}: invalid weekly observation")
        at = datetime.fromisoformat(stamp)
        reset = datetime.fromisoformat(boundary) if isinstance(boundary, str) else None
        if at.tzinfo is None or (reset is not None and reset.tzinfo is None):
            raise ValueError(f"{path}: weekly observation needs an offset")
        observations[at] = WeeklyUsageObservation(at, left, reset)
    return observations


def read_weekly_history(tool: str, login: str) -> tuple[WeeklyUsageObservation, ...]:
    """Read saved weekly observations for the login in a status row."""
    return tuple(_read_weekly_history(_weekly_history_path(_usage_read_store(), tool, login)).values())


def _retain_weekly_usage(store: UsageReadStore, reports: list[Report], checked_at: datetime) -> None:
    """Save each observation before the usage store can replace a reading."""
    cutoff = checked_at - WEEKLY_HISTORY_WINDOW
    for report in reports:
        if (report.tool not in ("Claude", "Codex") or not report.email
                or report.usage_read_outcome in (UsageReadOutcome.HELD, UsageReadOutcome.CREDENTIALS_UNAVAILABLE)
                or (left := report.weekly_remaining) is None or not 0 <= left <= 100):
            continue
        observed_at = report.usage_observed_at(checked_at).astimezone(timezone.utc)
        observation = WeeklyUsageObservation(observed_at, left, report.weekly_reset)
        path = _weekly_history_path(store, report.tool, report.email)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock.exclusive(path.with_suffix(".lock")):
            history = _read_weekly_history(path)
            if history.get(observed_at) == observation:
                continue
            history[observed_at] = observation
            rows = [(item.at.isoformat(), item.left, item.reset.isoformat() if item.reset is not None else None)
                    for item in history.values() if item.at >= cutoff]
            atomic_file.write_locked_atomic(path, json.dumps(rows, separators=(",", ":")) + "\n", mode=0o600)


def save_usage(reports: list[Report], checked_at: datetime, logins: dict[str, str] | None = None) -> None:
    """Keep the observations before saving the latest usage."""
    store = _usage_read_store()
    _retain_weekly_usage(store, reports, checked_at)
    if logins is None:
        store.save(reports, checked_at)
    else:
        store.save(reports, checked_at, logins)


# --- JSON records -------------------------------------------------------------


class ClaudeAuthStatus(TypedDict, total=False):
    loggedIn: bool
    email: str
    subscriptionType: str
    authMethod: str


class ClaudeOauth(TypedDict, total=False):
    accessToken: str
    subscriptionType: str
    # Epoch milliseconds.
    expiresAt: int
    refreshTokenExpiresAt: int | None


class ClaudeCredentials(TypedDict, total=False):
    claudeAiOauth: ClaudeOauth


class UsageWindow(TypedDict, total=False):
    utilization: float | None
    resets_at: str | None


class OauthAccount(TypedDict, total=False):
    accountUuid: str
    emailAddress: str


class CachedUsage(TypedDict, total=False):
    accountUuid: str
    fetchedAtMs: int
    utilization: dict[str, object]


class ClaudeConfig(TypedDict, total=False):
    oauthAccount: OauthAccount
    cachedUsageUtilization: CachedUsage


class CodexTokens(TypedDict, total=False):
    id_token: str


class CodexAuth(TypedDict, total=False):
    auth_mode: str
    tokens: CodexTokens


class IdTokenClaims(TypedDict, total=False):
    email: str


class CodexAccount(TypedDict, total=False):
    type: str
    email: str
    planType: str


class CodexAccountResult(TypedDict, total=False):
    account: CodexAccount | None


class CodexWindow(TypedDict, total=False):
    usedPercent: float
    windowDurationMins: int
    resetsAt: int | None


class CodexCredits(TypedDict, total=False):
    hasCredits: bool
    unlimited: bool
    balance: str | None


class CodexBucket(TypedDict, total=False):
    primary: CodexWindow | None
    secondary: CodexWindow | None
    credits: CodexCredits | None


class CodexRateLimits(TypedDict, total=False):
    rateLimits: CodexBucket
    rateLimitsByLimitId: dict[str, CodexBucket] | None
    rateLimitResetCredits: object


class RpcError(TypedDict, total=False):
    message: str


class RpcResponse(TypedDict, total=False):
    id: int
    result: dict[str, object]
    error: RpcError


# --- shared helpers ----------------------------------------------------------


def parse_reset(value: object) -> datetime | None:
    """A reset as an aware datetime, from epoch seconds or an ISO string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def login_end_from_iso(value: object) -> LoginEndKnown | LoginEndUnknown:
    """Decode a stored login end date without using the machine's zone."""
    at = parse_reset(value) if isinstance(value, str) else None
    return LoginEndKnown(at.astimezone(timezone.utc)) if at is not None and at.tzinfo is not None else LoginEndUnknown()


def login_end_iso(value: LoginEndKnown | LoginEndUnknown) -> str | None:
    """Encode a known login end date as UTC for stored and public JSON."""
    return value.at.astimezone(timezone.utc).isoformat() if isinstance(value, LoginEndKnown) else None


def executable(name: str) -> str:
    """The snapshot timer has a smaller PATH than an interactive shell."""
    found = shutil.which(name)
    if found:
        return found
    for directory in (Path.home() / ".local/bin", Path.home() / ".cargo/bin"):
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return name


def command_json(*args: str, environment: dict[str, str] | None = None) -> object:
    command = (executable(args[0]), *args[1:])
    timeout = conf.read("accounts").whole("account_command_timeout_seconds")
    if environment is None:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    else:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=environment)
    # Claude reports a signed-out session as JSON with exit 1.
    if result.returncode and (result.returncode != 1 or args != ("claude", "auth", "status")):
        raise RuntimeError("account command failed")
    decoded = cast(object, json.loads(result.stdout))
    if result.returncode and not signed_out_answer(decoded):
        raise RuntimeError("account command failed")
    return decoded


def signed_out_answer(decoded: object) -> bool:
    return isinstance(decoded, dict) and cast(dict[str, object], decoded).get("loggedIn") is False


def claude_config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude")))


def claude_config_value(folder: Path) -> str:
    """The exact directory value passed to Claude Code when selecting a folder."""
    return str(folder)


def claude_keychain_service(config_dir: Path | None = None) -> str:
    """Claude Code's service for the selected folder, without reading its entry."""
    if config_dir is None:
        value = os.environ.get("CLAUDE_CONFIG_DIR")
        if not value:
            return "Claude Code-credentials"
    elif config_dir == Path.home() / ".claude":
        return "Claude Code-credentials"
    else:
        value = claude_config_value(config_dir)
    digest = hashlib.sha256(unicodedata.normalize("NFC", value).encode("utf-8")).hexdigest()[:8]
    return f"Claude Code-credentials-{digest}"


class ClaudeConfigLayout(Enum):
    IMPLICIT = "Claude uses the default config directory"
    EXPLICIT = "CLAUDE_CONFIG_DIR selects the config directory"


@dataclass(frozen=True)
class ClaudeConfigHome:
    directory: Path
    layout: ClaudeConfigLayout

    def settings_file(self) -> Path:
        directory = self.directory.parent if self.layout is ClaudeConfigLayout.IMPLICIT else self.directory
        return directory / ".claude.json"


def claude_home_for_directory(directory: Path) -> ClaudeConfigHome:
    """Resolve a directory from the account inventory."""
    layout = ClaudeConfigLayout.IMPLICIT if directory == Path.home() / ".claude" else ClaudeConfigLayout.EXPLICIT
    return ClaudeConfigHome(directory, layout)


CLAUDE_ACCOUNT_OVERRIDE_NAMES = (
    "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_BASE_URL",
)


def claude_config_file(config_dir: Path | ClaudeConfigHome | None = None) -> Path:
    """Return the settings file for the selected Claude home."""
    if isinstance(config_dir, ClaudeConfigHome):
        return config_dir.settings_file()
    if config_dir is not None:
        return claude_home_for_directory(config_dir).settings_file()
    if "CLAUDE_CONFIG_DIR" in os.environ:
        return ClaudeConfigHome(claude_config_dir(), ClaudeConfigLayout.EXPLICIT).settings_file()
    return ClaudeConfigHome(Path.home() / ".claude", ClaudeConfigLayout.IMPLICIT).settings_file()


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))


def workers_home() -> Path:
    """Resolve only the authoritative workers account, never the caller's home."""
    from scripts.accounts.role_map import read_role_map, RoleAccountUnavailable

    label = read_role_map().workers
    if not label:
        raise RoleAccountUnavailable("accounts: workers has no mapped account; run accounts.py set-role workers <codexN>")
    if label == "default":
        # Read old explicit selections without inventing a missing selection.
        label = codex_home_role_label(Path.home() / ".codex")
    try:
        selected = codex_account_home(label)
    except ValueError as error:
        raise RoleAccountUnavailable(str(error)) from error
    if isinstance(selected, CodexHomeHoldingLogin):
        return selected.home
    state = "not logged in" if selected.home.is_dir() else "not set up"
    step = (f"CODEX_HOME={shlex.quote(str(selected.home))} codex login" if selected.home.is_dir()
            else f"run accounts.py setup {label}")
    raise RoleAccountUnavailable(f"accounts: workers is on {label}, which is {state} on this machine; {step}")


@dataclass(frozen=True)
class NoWorkersHome:
    reason: str


def observe_workers_home() -> Path | NoWorkersHome:
    """Observe a mapped home even when signed out; never choose a replacement."""
    from scripts.accounts.role_map import read_role_map

    try:
        label = read_role_map().workers
        if not label:
            return NoWorkersHome("accounts: workers has no mapped account; run accounts.py set-role workers <codexN>")
        if label == "default":
            label = codex_home_role_label(Path.home() / ".codex")
        return codex_account_home(label).home
    except ValueError as error:
        return NoWorkersHome(str(error))


def codex_home_display(home: Path) -> str:
    """Display an account home's path using ~ within the user's home directory."""
    user_home = Path.home()
    if home == user_home:
        return "~"
    return f"~/{home.relative_to(user_home)}" if home.is_relative_to(user_home) else str(home)


def codex_homes(workers_home: Path | NoWorkersHome) -> list[Path]:
    """List account homes without an empty numbered copy of the default home's login."""
    default = Path.home() / ".codex"
    numbered: list[tuple[int, Path]] = []
    try:
        for child in Path.home().iterdir():
            match = re.fullmatch(r"\.codex([1-9][0-9]*)", child.name)
            if match is not None and child.is_dir():
                numbered.append((int(match.group(1)), child))
    except OSError:
        pass
    homes = [default, *(home for _, home in sorted(numbered))]
    if isinstance(workers_home, Path) and workers_home not in homes:
        homes.append(workers_home)
    identity = codex_account(default)
    return [home for home in homes if not (
        isinstance(identity, KnownCodexAccount) and home == Path.home() / f".{identity.label}"
        and not os.path.lexists(home / "auth.json"))]


def codex_report_in_use(report: Report, workers_home: Path | NoWorkersHome) -> bool:
    """Select the workers' home; an older report without a source needs a single home."""
    if report.tool.lower() != "codex" or isinstance(workers_home, NoWorkersHome):
        return False
    if isinstance(report.source, CodexHomeSource):
        return report.source.home == workers_home
    return isinstance(report.source, AccountSourceUnspecified) and len(codex_homes(workers_home)) == 1


@dataclass(frozen=True)
class CodexWorkAvailable:
    """Every reported allowance window has room, or credits can pay for work."""


@dataclass(frozen=True)
class CodexWorkExhausted:
    """At least one current window is used up and no credits remain."""


@dataclass(frozen=True)
class CodexWorkUnknown:
    """The reading cannot establish whether the account can work."""

    problem: str


CodexWorkReadiness = CodexWorkAvailable | CodexWorkExhausted | CodexWorkUnknown


def codex_can_work(report: Report, now: datetime, credits: CodexCreditsSetting) -> CodexWorkReadiness:
    """Decide from this live reading; an expired window supplies no allowance."""
    if report.problem or report.tool.lower() != "codex":
        return CodexWorkUnknown(report.problem or "not a Codex reading")
    balance_text = report.credit_balance
    if isinstance(credits, CreditsOn) and balance_text == "unlimited":
        return CodexWorkAvailable()
    try:
        balance = float(balance_text) if balance_text is not None else math.nan
    except ValueError:
        balance = math.nan
    if isinstance(credits, CreditsOn) and math.isfinite(balance) and balance > 0:
        return CodexWorkAvailable()
    weekly = next((quota for quota in report.quotas if quota.label == "Weekly"), None)
    # Codex returns a 5-hour window only once the account has used it, so a
    # missing 5-hour window means no use in it yet: all of it is left.
    windows = (weekly,) if report.five_hour is None else (weekly, report.five_hour)
    for window in windows:
        if (window is None or window.remaining_percent is None
                or window.resets_at is not None and (window.resets_at.tzinfo is None or window.resets_at <= now)
                or window.resets_at is None and window is not weekly):
            return CodexWorkUnknown("current 5-hour and weekly usage is unavailable; refresh and try again")
    if all(window is not None and (window.remaining_percent or 0) > 0 for window in windows):
        return CodexWorkAvailable()
    if isinstance(credits, CreditsOff) or balance_text == "null" or math.isfinite(balance) and balance == 0:
        return CodexWorkExhausted()
    return CodexWorkUnknown("credit balance is unavailable; refresh and try again")


# --- Claude ------------------------------------------------------------------


class ClaudeCredentialsUnavailable(RuntimeError):
    """This process cannot read the account credentials in its session."""


def claude_credentials(config_dir: Path | None = None) -> ClaudeCredentials:
    path = (claude_config_dir() if config_dir is None else config_dir) / ".credentials.json"
    try:
        if path.exists():
            return cast(ClaudeCredentials, json.loads(path.read_text()))
    except OSError as error:
        raise ClaudeCredentialsUnavailable("usage credentials unavailable") from error
    if sys.platform == "darwin":
        try:
            return cast(ClaudeCredentials, command_json(
                "security", "find-generic-password", "-s", claude_keychain_service(config_dir), "-w"))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            raise ClaudeCredentialsUnavailable("usage credentials unavailable") from error
    raise ClaudeCredentialsUnavailable("usage credentials unavailable")


FABLE_WEEKLY_QUOTA_LABEL = "Weekly fable"
FABLE_SCOPE_MODEL = "Fable"  # `scope.model.display_name` of the Fable entry in the usage `limits` list


def _claude_weekly_windows(usage: dict[str, object]) -> Iterator[tuple[str, dict[str, object]]]:
    weekly = usage.get("seven_day")
    if isinstance(weekly, dict):
        yield "Weekly", cast(dict[str, object], weekly)
    for name, value in usage.items():
        if name.startswith("seven_day_") and isinstance(value, dict) and "utilization" in value:
            label = "Weekly " + name.removeprefix("seven_day_").replace("_", " ")
            yield label, cast(dict[str, object], value)


def claude_usage_quotas(usage: dict[str, object]) -> list[Quota]:
    """The weekly windows in a Claude usage payload, main window first."""
    quotas: list[Quota] = []
    for label, fields in _claude_weekly_windows(usage):
        window = cast(UsageWindow, cast(object, fields))
        quotas.append(Quota(label, window.get("utilization"), parse_reset(window.get("resets_at"))))
    return quotas


def _is_fable_limit(entry: dict[str, object]) -> bool:
    scope = entry.get("scope")
    model = cast(dict[str, object], scope).get("model") if isinstance(scope, dict) else None
    return (entry.get("kind") == "weekly_scoped" and isinstance(model, dict)
            and cast(dict[str, object], model).get("display_name") == FABLE_SCOPE_MODEL)


def _claude_fable_fields(usage: dict[str, object]) -> dict[str, object]:
    """The Fable entry of the usage response's `limits` list."""
    limits = usage.get("limits")
    for entry in cast(list[object], limits) if isinstance(limits, list) else []:
        if isinstance(entry, dict) and _is_fable_limit(cast(dict[str, object], entry)):
            return cast(dict[str, object], entry)
    return {}


def claude_fable_weekly(usage: dict[str, object]) -> Quota | NoFableQuota:
    """Decode the scoped Fable window in the usage response."""
    fields = _claude_fable_fields(usage)
    reset = fields.get("resets_at")
    try:
        resets_at = _checked_claude_usage_reset(None if reset == "" else reset)
    except (OSError, OverflowError, ValueError):
        return NoFableQuota()
    used = fields.get("percent")
    if (isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 100
            or not isinstance(fields.get("is_active"), bool)):
        return NoFableQuota()
    return Quota(FABLE_WEEKLY_QUOTA_LABEL, used, resets_at)


def claude_five_hour(usage: dict[str, object]) -> Quota | None:
    held = usage.get("five_hour")
    if not isinstance(held, dict):
        return None
    window = cast(UsageWindow, cast(object, held))
    return Quota("5-hour", window.get("utilization"), parse_reset(window.get("resets_at")))


def claude_usd_number(value: object) -> ClaudeCreditAmount:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ClaudeCreditAmountUnavailable.UNAVAILABLE
    try:
        amount = float(value)
    except OverflowError:
        return ClaudeCreditAmountUnavailable.UNAVAILABLE
    return amount if math.isfinite(amount) and amount >= 0 else ClaudeCreditAmountUnavailable.UNAVAILABLE


def _claude_fields(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _claude_usd_minor(value: object, currency: object, exponent: object) -> ClaudeCreditAmount:
    if (not isinstance(currency, str) or currency.upper() != "USD" or type(exponent) is not int or exponent < 0
            or isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0):
        return ClaudeCreditAmountUnavailable.UNAVAILABLE
    try:
        return claude_usd_number(float(Decimal(str(value)).scaleb(-exponent)))
    except (DecimalException, OverflowError, ValueError):
        return ClaudeCreditAmountUnavailable.UNAVAILABLE


def _claude_spend_amount(value: object, currency: object) -> ClaudeCreditAmount:
    if isinstance(value, dict):
        money = cast(dict[str, object], value)
        minor = money.get("amount_minor")
        if type(minor) is not int:
            return ClaudeCreditAmountUnavailable.UNAVAILABLE
        return _claude_usd_minor(minor, money.get("currency"), money.get("exponent"))
    if isinstance(currency, str) and currency.upper() == "USD":
        return claude_usd_number(value)
    return ClaudeCreditAmountUnavailable.UNAVAILABLE


def claude_credit_usage(usage: Mapping[str, object]) -> ClaudeCreditUsage:
    """Decode credit fields from the same response as the usage windows."""
    spend = _claude_fields(usage.get("spend"))
    extra = _claude_fields(usage.get("extra_usage"))
    enabled = spend.get("enabled")
    if not isinstance(enabled, bool):
        enabled = extra.get("is_enabled")
    provider_use = (ClaudeProviderCreditUse.ENABLED if enabled is True else ClaudeProviderCreditUse.DISABLED
                    if enabled is False else ClaudeProviderCreditUse.UNKNOWN)
    extra_currency = extra.get("currency", "USD")
    currency = spend.get("currency", extra_currency)
    balance = _claude_spend_amount(spend.get("balance"), currency)
    used = _claude_spend_amount(spend.get("used"), currency)
    limit = _claude_spend_amount(spend.get("limit"), currency)
    if isinstance(limit, ClaudeCreditAmountUnavailable):
        limit = _claude_spend_amount(spend.get("cap"), currency)
    places = extra.get("decimal_places", 2)
    if isinstance(used, ClaudeCreditAmountUnavailable):
        used = _claude_usd_minor(extra.get("used_credits"), extra_currency, places)
    if isinstance(limit, ClaudeCreditAmountUnavailable):
        limit = _claude_usd_minor(extra.get("monthly_limit"), extra_currency, places)
    return ClaudeCreditUsage(provider_use, balance, used, limit,
                             credits_can_pay=ClaudeCreditsCanPay.decode(extra.get("credits_can_pay")))


def decode_claude_reset_count(value: object) -> ClaudeResetCount:
    return value if type(value) is int and value >= 0 else ClaudeResetCountUnavailable.UNAVAILABLE


def claude_reset_counts(usage: Mapping[str, object]) -> ClaudeResetCounts:
    """Read the normal and Fable reset counts from the grant types."""
    program = _claude_fields(usage.get("cedar_ember"))
    grants = program.get("grants")
    if not isinstance(grants, list):
        return ClaudeResetCounts()
    unavailable = ClaudeResetCountUnavailable.UNAVAILABLE
    counts: dict[str, ClaudeResetCount] = {"weekly": 0, "full": 0}
    for grant in cast(list[object], grants):
        fields = _claude_fields(grant)
        kind = fields.get("type")
        if not isinstance(kind, str) or kind not in counts:
            return ClaudeResetCounts()
        total = counts[kind]
        count = decode_claude_reset_count(fields.get("resets_left"))
        counts[kind] = total + count if isinstance(total, int) and isinstance(count, int) else unavailable
    return ClaudeResetCounts(weekly=counts["weekly"], fable=counts["full"])


def _checked_claude_usage_reset(value: object) -> datetime | None:
    if value is None:
        return None
    reset = parse_reset(value)
    if reset is None or reset.tzinfo is None:
        raise ValueError("invalid usage reset")
    return reset


def _claude_usage_payload(decoded: object) -> dict[str, object]:
    if not isinstance(decoded, dict):
        raise ValueError("invalid usage response")
    usage = cast(dict[str, object], decoded)
    for name in ("five_hour", "seven_day"):
        value = usage.get(name)
        if value is not None and not isinstance(value, dict):
            raise ValueError("invalid usage window")
    windows = [fields for _, fields in _claude_weekly_windows(usage)]
    five_hour = usage.get("five_hour")
    if isinstance(five_hour, dict):
        windows.append(cast(dict[str, object], five_hour))
    for fields in (*windows, _claude_fable_fields(usage)):
        _ = _checked_claude_usage_reset(fields.get("resets_at"))
    for fields in windows:
        used = fields.get("utilization")
        if used is not None and (isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used)):
            raise ValueError("invalid usage percent")
    return usage


CLAUDE_USAGE_COMPATIBLE_VERSION = "2.1.334"
_claude_version_lock = Lock()


@lru_cache(maxsize=8)
def _claude_usage_client_version(program: Path) -> str:
    try:
        version = subprocess.run(
            (str(program), "--version"), stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return CLAUDE_USAGE_COMPATIBLE_VERSION
    match = re.fullmatch(r"([0-9]+\.[0-9]+\.[0-9]+)(?: \(Claude Code\))?", version.stdout.strip())
    return match[1] if version.returncode == 0 and match is not None else CLAUDE_USAGE_COMPATIBLE_VERSION


def _claude_usage_headers(token: str) -> dict[str, str]:
    version = CLAUDE_USAGE_COMPATIBLE_VERSION
    try:
        program = Path(resolve_program("claude", override=os.environ.get("CLAUDE_BIN", ""))).resolve()
    except (OSError, RuntimeError):
        pass
    else:
        with _claude_version_lock:
            version = _claude_usage_client_version(program)
    return {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": f"claude-cli/{version} (external, cli)",
    }


def claude_live(config_dir: Path | NumberedAccount | None = None, *, use_disk_identity: bool = False) -> Report:
    """Read usage. Check a supplied numbered account before claiming a read."""
    import urllib.error
    import urllib.request
    store = _usage_read_store()

    selection = config_dir
    if isinstance(config_dir, NumberedAccount):
        config_dir = config_dir.home
        use_disk_identity = True
    report = Report("Claude", source=ClaudeDirectorySource(
        claude_config_dir() if config_dir is None else config_dir,
    ))
    stored_credentials: ClaudeCredentials = {}
    try:
        disk = claude_on_disk(config_dir) if use_disk_identity and config_dir is not None else Report("Claude")
        if disk.email:
            try:
                stored_credentials = claude_credentials(config_dir)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                pass
        subscription = stored_credentials.get("claudeAiOauth", {}).get("subscriptionType")
        if disk.email and isinstance(subscription, str) and subscription:
            # The usage endpoint checks the stored token. Do not start a CLI to read this login again.
            status: object = {"loggedIn": True, "email": disk.email, "authMethod": "claude.ai",
                              "subscriptionType": subscription}
        elif config_dir is None:
            status = command_json("claude", "auth", "status")
        else:
            environment = {key: value for key, value in os.environ.items() if not key.startswith("CLAUDE_")}
            if config_dir != Path.home() / ".claude":
                environment["CLAUDE_CONFIG_DIR"] = claude_config_value(config_dir)
            status = command_json("claude", "auth", "status", environment=environment)
        account = cast(ClaudeAuthStatus, status)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        report.problem = "Account unavailable (claude auth status failed)"
        return report
    signed_in_login = account.get("email")
    if (not account.get("loggedIn") or isinstance(selection, NumberedAccount)
            and (not isinstance(signed_in_login, str) or signed_in_login.casefold() != selection.login.casefold())):
        report.usage_read_outcome = UsageReadOutcome.CREDENTIALS_UNAVAILABLE
        report.problem = "Login credentials unavailable in this session"
        return report
    report.email = signed_in_login
    report.plan = account.get("subscriptionType") or account.get("authMethod")
    if account.get("authMethod") != "claude.ai":
        report.quota_problem = "Weekly quota: unavailable for this authentication method"
        return report
    claim: UsageReadClaim | UsageReadHeld = UsageReadHeld()
    try:
        token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") if config_dir is None else None
        if not token:
            if not stored_credentials:
                stored_credentials = claude_credentials() if config_dir is None else claude_credentials(config_dir)
            oauth = stored_credentials.get("claudeAiOauth", {})
            login_end = oauth.get("refreshTokenExpiresAt")
            if login_end is not None:
                report.login_ends_at = LoginEndKnown(datetime.fromtimestamp(login_end / 1000, timezone.utc))
            token = oauth.get("accessToken")
            expires = oauth.get("expiresAt")
            # Only a Claude session refreshes a stored token, so an idle account's goes stale.
            # The service answers a stale one with 429 or 401; asking with it only adds refused calls.
            if token and isinstance(expires, int) and expires / 1000 <= time.time():
                report.weekly_read_skip = StaleTokenSkip()
                report.usage_read_outcome = UsageReadOutcome.STALE_TOKEN
                report.quota_problem = "Weekly quota: not read (stale token; a Claude session on this account refreshes it)"
                return report
        if not token:
            report.usage_read_outcome = UsageReadOutcome.NO_LOGIN_TOKEN
            report.quota_problem = "Weekly quota: not read (no login token; start a Claude session on this account)"
            return report
        if not report.email:
            raise RuntimeError("usage login unavailable")
        try:
            claim = store.claim_read(report.email, datetime.now(timezone.utc))
        except (OSError, ValueError) as error:
            report.store_warnings += (UsageClaimFailed(str(error)),)
            print(usage_store_warning_line(report.store_warnings[-1]), file=sys.stderr)
        else:
            if isinstance(claim, UsageReadHeld):
                report.usage_read_outcome = UsageReadOutcome.HELD
                return report
            report.usage_read_claim = claim
        request = urllib.request.Request(
            "https://api.anthropic.com/api/oauth/usage?cedar_ember=1",
            headers=_claude_usage_headers(token),
        )
        opened = cast("http.client.HTTPResponse", urllib.request.urlopen(
            request, timeout=conf.read("accounts").whole("claude_usage_timeout_seconds")))
        with opened as response:
            usage = _claude_usage_payload(cast(object, json.loads(response.read())))
        quotas = claude_usage_quotas(usage)
        five_hour = claude_five_hour(usage)
        weekly_fable = claude_fable_weekly(usage)
        report.quotas = quotas
        report.five_hour = five_hour
        report.weekly_fable = weekly_fable
        report.claude_credits = claude_credit_usage(usage)
        report.claude_reset_counts = claude_reset_counts(usage)
        if any(quota.label == "Weekly" and quota.remaining_percent is not None for quota in report.quotas):
            report.usage_read_outcome = UsageReadOutcome.OK
        if not any(quota.label == "Weekly" for quota in report.quotas):
            report.quota_problem = "Weekly quota: unavailable"
    except ClaudeCredentialsUnavailable:
        report.usage_read_outcome = UsageReadOutcome.CREDENTIALS_UNAVAILABLE
        report.quota_problem = "Weekly quota: not read (login credentials unavailable in this session)"
    except urllib.error.HTTPError as error:
        report.usage_read_outcome = (UsageReadOutcome.REFUSED_401 if error.code == 401 else
                                     UsageReadOutcome.RATE_LIMITED_429 if error.code == 429 else UsageReadOutcome.ERROR)
        report.quota_problem = f"Weekly quota: unavailable (HTTP {error.code}; try Claude /usage)"
    except (OSError, OverflowError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        report.quota_problem = "Weekly quota: unavailable (could not read live usage; try Claude /usage)"
    finally:
        if report.email and isinstance(claim, UsageReadClaim):
            try:
                _retain_weekly_usage(store, [report], claim.at)
                store.finish_read(report.email, claim, report)
            except (OSError, ValueError) as error:
                report.store_warnings += (UsageSaveFailed(str(error)),)
                print(usage_store_warning_line(report.store_warnings[-1]), file=sys.stderr)
    return report


def claude_on_disk(config_dir: Path | ClaudeConfigHome | None = None) -> Report:
    """The logged-in Claude account and the usage Claude Code last cached for it.

    The cache is trusted only when its accountUuid is the logged-in account's, so
    a snapshot left over from before an account switch is never attributed to the
    account that replaced it.
    """
    report = Report("Claude")
    try:
        decoded = cast(object, json.loads(claude_config_file(config_dir).read_text()))
    except (OSError, ValueError):
        report.problem = "Account unavailable (could not read Claude config)"
        return report
    if not isinstance(decoded, dict):
        report.problem = "Account unavailable (could not read Claude config)"
        return report
    config = cast(dict[str, object], cast(object, decoded))
    decoded_account = config.get("oauthAccount")
    if decoded_account is not None and not isinstance(decoded_account, dict):
        report.problem = "Account unavailable (could not read Claude config)"
        return report
    if decoded_account is None:
        report.problem = "Not logged in"
        return report
    account = cast(dict[str, object], cast(object, decoded_account))
    email = account.get("emailAddress")
    if not isinstance(email, str) or not email:
        report.problem = "Not logged in"
        return report
    report.email = email
    decoded_cached = config.get("cachedUsageUtilization")
    if decoded_cached is not None and not isinstance(decoded_cached, dict):
        report.quota_problem = "Weekly quota: cached usage unreadable"
        return report
    cached = (
        cast(dict[str, object], cast(object, decoded_cached))
        if decoded_cached
        else None
    )
    utilization = cached.get("utilization") if cached is not None else None
    if utilization is not None and not isinstance(utilization, dict):
        report.quota_problem = "Weekly quota: cached usage unreadable"
        return report
    if cached is not None and cached.get("accountUuid") == account.get("accountUuid"):
        report.quotas = claude_usage_quotas(
            cast(dict[str, object], cast(object, utilization or {}))
        )
    else:
        report.quota_problem = "Weekly quota: no cached usage for this account"
    return report


# --- Codex -------------------------------------------------------------------


def codex_email_on_disk(home: Path | None = None) -> str | None:
    """The email claim of the id_token in Codex's auth.json, if logged in with ChatGPT."""
    try:
        decoded = cast(
            object,
            json.loads(((home or codex_home()) / "auth.json").read_text()),
        )
    except (OSError, ValueError):
        return None
    if not isinstance(decoded, dict):
        return None
    auth = cast(dict[str, object], cast(object, decoded))
    decoded_tokens = auth.get("tokens")
    if not isinstance(decoded_tokens, dict):
        return None
    tokens = cast(dict[str, object], cast(object, decoded_tokens))
    token = tokens.get("id_token", "")
    if not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        decoded_claims = cast(
            object,
            json.loads(base64.urlsafe_b64decode(payload)),
        )
    except (binascii.Error, ValueError):
        return None
    if not isinstance(decoded_claims, dict):
        return None
    claims = cast(dict[str, object], cast(object, decoded_claims))
    email = claims.get("email")
    return email if isinstance(email, str) and email else None


class CodexAccountClosed(RuntimeError):
    """The server closed its output before answering a request."""


class CodexAccountClient:
    """A `codex app-server` over stdio, spoken to one JSON-RPC request at a time."""

    process: asyncio.subprocess.Process

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process

    async def send(self, message: dict[str, object]) -> None:
        stdin = self.process.stdin
        if stdin is None:
            raise RuntimeError("account API has no stdin")
        stdin.write((json.dumps(message) + "\n").encode())
        await stdin.drain()

    async def request(
        self, identifier: int, method: str, params: dict[str, object], *, timeout_seconds: float = 20,
    ) -> object:
        import asyncio
        await self.send({"id": identifier, "method": method, "params": params})
        stdout = self.process.stdout
        if stdout is None:
            raise RuntimeError("account API has no stdout")

        async def receive() -> object:
            while raw := await stdout.readline():
                response = cast(RpcResponse, json.loads(raw))
                if response.get("id") == identifier:
                    if "error" in response:
                        raise RuntimeError("account API request failed")
                    return cast(object, response.get("result", {}))
            raise CodexAccountClosed("account API closed")

        return await asyncio.wait_for(receive(), timeout=timeout_seconds)

    async def close(self) -> None:
        import asyncio
        if self.process.returncode is not None:
            return
        try:
            self.process.terminate()
        except ProcessLookupError:
            pass
        try:
            _ = await asyncio.wait_for(self.process.wait(), timeout=conf.read("accounts").whole("codex_close_timeout_seconds"))
        except asyncio.TimeoutError:
            self.process.kill()
            _ = await self.process.wait()


def codex_weekly_quotas(usage: CodexRateLimits) -> list[Quota]:
    buckets = usage.get("rateLimitsByLimitId") or {"codex": usage.get("rateLimits", {})}
    quotas: list[Quota] = []
    for name, bucket in buckets.items():
        for window in (bucket.get("primary"), bucket.get("secondary")):
            if window and window.get("windowDurationMins") == WEEK_MINUTES:
                label = "Weekly" if name == "codex" else f"Weekly ({name})"
                quotas.append(Quota(label, window.get("usedPercent"), parse_reset(window.get("resetsAt"))))
    return quotas


def codex_credits(usage: CodexRateLimits) -> str:
    """The main Codex bucket's credit balance as Report.credit_balance holds it."""
    bucket = (usage.get("rateLimitsByLimitId") or {}).get("codex") or usage.get("rateLimits", {})
    credits = bucket.get("credits")
    if not credits:
        return "null"
    if credits.get("unlimited"):
        return "unlimited"
    try:
        return f"{float(credits.get('balance') or ''):.0f}"
    except ValueError:
        return "null" if credits.get("hasCredits") else "0"


def codex_five_hour(usage: CodexRateLimits) -> Quota | None:
    """The main Codex bucket's 5-hour window."""
    bucket = (usage.get("rateLimitsByLimitId") or {}).get("codex") or usage.get("rateLimits", {})
    for window in (bucket.get("primary"), bucket.get("secondary")):
        if window and window.get("windowDurationMins") == FIVE_HOUR_MINUTES:
            return Quota("5-hour", window.get("usedPercent"), parse_reset(window.get("resetsAt")))
    return None


CODEX_HOME_PREPARATION_SECONDS = 1200.0


@dataclass(frozen=True)
class CodexHomePrepared:
    """The home's server answered initialize after its startup work."""


@dataclass(frozen=True)
class CodexHomePreparationFailed:
    """Startup could not finish within the setup limit."""

    problem: str


CodexHomePreparation = CodexHomePrepared | CodexHomePreparationFailed


async def prepare_codex_home(home: Path) -> CodexHomePreparation:
    """Let Codex finish its own session index, retrying servers that exit unanswered."""
    import asyncio
    deadline = time.monotonic() + CODEX_HOME_PREPARATION_SECONDS
    reason = "initialize was not answered"
    while deadline - time.monotonic() > 0:
        server: CodexAccountClient | None = None
        try:
            server = CodexAccountClient(await asyncio.create_subprocess_exec(
                executable("codex"), "app-server", "--listen", "stdio://",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env={**os.environ, "CODEX_HOME": str(home)},
            ))
            _ = await server.request(
                1, "initialize", {"clientInfo": {"name": "accounts-setup", "version": "1.0"}},
                timeout_seconds=max(0.01, deadline - time.monotonic()),
            )
            await server.send({"method": "initialized"})
            return CodexHomePrepared()
        except asyncio.TimeoutError:
            reason = "initialize was not answered"
            break
        except OSError as error:
            return CodexHomePreparationFailed(f"Codex did not start at {codex_home_display(home)}: {error}")
        except CodexAccountClosed as error:
            reason = str(error) or type(error).__name__
        except (RuntimeError, ValueError, KeyError) as error:
            reason = str(error) or type(error).__name__
            break
        finally:
            if server is not None:
                await server.close()
        await asyncio.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    return CodexHomePreparationFailed(
        f"Codex did not start at {codex_home_display(home)} within {CODEX_HOME_PREPARATION_SECONDS:g}s: "
        + f"{reason}; rerun setup to finish its session index"
    )


async def codex_live(home: Path) -> Report:
    import asyncio
    report = Report("Codex", source=CodexHomeSource(home))
    server: CodexAccountClient | None = None
    initialized = False
    try:
        server = CodexAccountClient(await asyncio.create_subprocess_exec(
            executable("codex"), "app-server", "--listen", "stdio://",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "CODEX_HOME": str(home)},
        ))
        _ = await server.request(1, "initialize", {"clientInfo": {"name": "whoami", "version": "1.0"}})
        initialized = True
        await server.send({"method": "initialized"})
        result = cast(CodexAccountResult, await server.request(2, "account/read", {"refreshToken": False}))
        account = result.get("account")
        if not account:
            report.problem = "Not logged in"
            return report
        report.email = account.get("email") or account.get("type")
        report.plan = account.get("planType")
        if account.get("type") != "chatgpt":
            report.quota_problem = "Weekly quota: unavailable for this authentication method"
            return report
        try:
            usage = cast(CodexRateLimits, await server.request(3, "account/rateLimits/read", {}))
            report.quotas = codex_weekly_quotas(usage)
            report.five_hour = codex_five_hour(usage)
            report.credit_balance = codex_credits(usage)
            reset_credits(report, usage.get("rateLimitResetCredits"))
            if any(quota.label == "Weekly" and quota.remaining_percent is not None for quota in report.quotas):
                report.usage_read_outcome = UsageReadOutcome.OK
            if not report.quotas:
                report.quota_problem = "Weekly quota: unavailable (no weekly window returned)"
        except (OSError, ValueError, KeyError, RuntimeError, asyncio.TimeoutError):
            report.quota_problem = "Weekly quota: unavailable (Codex usage API failed)"
    except (OSError, ValueError, KeyError, RuntimeError, asyncio.TimeoutError):
        numbered = re.fullmatch(r"\.codex([1-9][0-9]*)", home.name)
        if not initialized and home.parent == Path.home() and numbered is not None:
            report.codex_startup = CodexStartupFailure(
                home, f"~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py setup codex{numbered.group(1)}",
            )
            report.problem = report.codex_startup.problem
        elif report.email is None:
            report.problem = "Account/weekly quota unavailable (Codex account API failed)"
        else:
            report.quota_problem = "Weekly quota: unavailable (Codex usage API failed)"
    finally:
        if server is not None:
            await server.close()
    return report


def reset_credits(report: Report, summary: object) -> None:
    """Count comes from the summary; detail rows can be absent or capped."""
    if not isinstance(summary, dict):
        return
    fields = cast(dict[str, object], summary)
    count = fields.get("availableCount")
    if type(count) is not int or count < 0:
        return
    report.limit_reset_count = count
    report.limit_reset_expirations = []
    if count == 0:
        return
    credits = cast(list[object], fields.get("credits") or [])
    for item in credits:
        if isinstance(item, dict):
            credit = cast(dict[str, object], item)
        else:
            continue
        if credit.get("status") == "available":
            expires = parse_reset(credit.get("expiresAt"))
            if expires is not None:
                report.limit_reset_expirations.append(expires)
    report.limit_reset_expirations.sort()


@dataclass(frozen=True)
class UnscheduledUsageReads:
    """Read every selected account; its normal claim guard still applies."""


UNSCHEDULED_USAGE_READS = UnscheduledUsageReads()


@dataclass(frozen=True)
class ScheduledUsageReads:
    """Track account attempt times and the interval for each tool."""

    history: IntervalHistory
    interval_seconds: float
    codex_interval_seconds: float


async def live_reports(selection: ClaudeAccountsInUse, workers_home: Path | NoWorkersHome, *,
                       schedule: ScheduledUsageReads | UnscheduledUsageReads = UNSCHEDULED_USAGE_READS) -> list[Report]:
    """Live Claude directories and every Codex home, fetched concurrently."""
    import asyncio
    homes = codex_homes(workers_home)
    directories = list(dict.fromkeys([
        *(named.directory for named in selection.named_accounts),
        *selection.live_directories,
    ]))
    home_login = claude_on_disk(Path.home() / ".claude").email
    if home_login and Path.home() / ".claude" not in directories:
        directories.append(Path.home() / ".claude")
    if isinstance(schedule, ScheduledUsageReads):
        checked_at = time.time()
        directories = [directory for directory in directories
                       if schedule.history.is_due(str(directory), schedule.interval_seconds, checked_at)]
        homes = [home for home in homes
                 if schedule.history.is_due(str(home), schedule.codex_interval_seconds, checked_at)]

    async def read_account(directory: Path, reading: Awaitable[Report]) -> Report:
        started_at = time.time() if isinstance(schedule, ScheduledUsageReads) else 0
        try:
            report = await reading
        except Exception:
            if isinstance(schedule, ScheduledUsageReads):
                schedule.history.record(str(directory), started_at)
            raise
        if isinstance(schedule, ScheduledUsageReads) and report.usage_read_outcome != UsageReadOutcome.HELD:
            at = (report.usage_read_claim.at.timestamp()
                  if isinstance(report.usage_read_claim, UsageReadClaim) else started_at)
            schedule.history.record(str(directory), at)
        return report

    reports = list(await asyncio.gather(
        *(read_account(directory, asyncio.to_thread(claude_live, directory, use_disk_identity=True))
          for directory in directories),
        *(read_account(home, codex_live(home)) for home in homes),
    ))
    known = {named.directory: named.identity.login for named in selection.named_accounts}
    if home_login:
        known[Path.home() / ".claude"] = home_login
    for report in reports:
        if isinstance(report.source, ClaudeDirectorySource) and report.source.directory in known:
            report.last_known_login = KnownUsageLogin(known[report.source.directory])
    return reports
