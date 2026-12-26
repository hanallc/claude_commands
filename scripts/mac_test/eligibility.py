"""Decide whether a step may run on a remote target, without the offload runner.

build_targets asks this module first. A refused step never imports offload.py.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import os
import re
from pathlib import Path
import time
from typing import TYPE_CHECKING, Literal, NewType, Protocol, cast
from urllib.parse import quote, unquote

from scripts.build_targets import target_config
from scripts.buildlog import repository, store
from scripts.lib import conf
from scripts.mac_test import cargo_manifest
from scripts.mac_test.mirror_root import RESOLVE_MAC_REPOSITORY, ResolveMacRepository

if TYPE_CHECKING:
    from scripts.mac_test import claim_state


MAC_LINUX_TARGET = "mac-linux"
# The guest route holds a repository claim on this Mac target while its run lasts.
MAC_LINUX_CLAIM_TARGET = "mac"


MacVerb = Literal["nextest", "check", "clippy", "mend-check", "mend-fix", "doc", "build"]


def local_command_eligibility(
    target: target_config.LocalTarget, repo_root: Path
) -> target_config.EligibleTarget | target_config.ExcludedTarget:
    """Read the policy for a local target."""
    registry = target_config.read_registry()
    if not target_config.target_enabled(registry, target.name):
        return target_config.ExcludedTarget(target, "off")
    repository = repository_identity(repo_root)
    if isinstance(repository, KnownRepository) and isinstance(target_config.lane_limit(
            registry, target.name, repository.policy_name), target_config.ClosedLane):
        return target_config.ExcludedTarget(target, "repo")
    return target_config.EligibleTarget(target)


def step_kind(verb: str) -> str:
    """Map a command verb to its recorded step kind."""
    return {"test": "nextest", "mend-check": "mend", "mend-fix": "mend"}.get(verb, verb)


NonBusyMacDeclineReason = Literal[
    "off",
    "repo",
    "history_key_unavailable",
    "linux_only",
    "backoff",
    "blocked",
    "held",
    "state",
    "unreachable",
    "mac_busy",
    "target does not permit this command",
    "disk",
    "copy",
    "source_changed",
    "runner",
]


RepositoryPolicyName = NewType("RepositoryPolicyName", str)


@dataclass(frozen=True)
class KnownRepository:
    """A repository with its readable name and normalized origin identity."""

    name: str
    key: str = ""

    @property
    def policy_name(self) -> RepositoryPolicyName:
        if self.key and not self.key.startswith(("git-root:", "git-dir:")):
            return RepositoryPolicyName(self.key.rsplit("/", 1)[-1])
        return RepositoryPolicyName(self.name)

    @property
    def path_key(self) -> str:
        return quote(self.key or self.name, safe="").replace(".", "%2E")


class UnknownRepository:
    """A directory that has no readable git repository identity."""


RepositoryIdentity = KnownRepository | UnknownRepository


UNKNOWN_REPOSITORY = UnknownRepository()


@dataclass(frozen=True)
class DefaultMacSettings:
    """Select the live Mac configuration unless an explicit settings path is supplied."""


DEFAULT_MAC_SETTINGS = DefaultMacSettings()


def deletes_build_output(values: Mapping[str, str]) -> bool:
    """natedev deletes old build output on this target. A settings file with no key keeps the deletion on."""
    return values.get("delete_build_output", "on") == "on"


@dataclass(frozen=True)
class SshConnectionSettings:
    """The connection settings hold the SSH host, the connection and cleanup timeouts and the unreachable wait."""
    host: str
    connect_timeout_s: float
    leftover_timeout_s: float
    unreachable_wait_s: int


@dataclass(frozen=True)
class OffloadConfig:
    """Settings that govern one remote execution decision."""

    enabled: bool
    connection: SshConnectionSettings
    probe_timeout_s: float
    unreachable_backoff_s: float
    free_floor_gib: float
    default_target_budget_gib: str
    values: dict[str, str]
    source: Path | DefaultMacSettings = DEFAULT_MAC_SETTINGS
    settings: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT

    @property
    def host(self) -> str:
        return self.connection.host

    @property
    def connect_timeout_s(self) -> float:
        return self.connection.connect_timeout_s

    @property
    def leftover_timeout_s(self) -> float:
        return self.connection.leftover_timeout_s

    @property
    def unreachable_wait_s(self) -> int:
        return self.connection.unreachable_wait_s

    @property
    def fetch_limit_mib(self) -> float:
        return float(self.values["fetch_limit_mib"])

    @property
    def abandoned_session_minutes(self) -> int:
        return int(self.values["abandoned_session_minutes"])

    @property
    def mirror_busy_backoff_s(self) -> float:
        return float(self.values["mirror_busy_backoff_s"])

    @property
    def fetch_retention_days(self) -> float:
        return float(self.values["fetch_retention_days"])


@dataclass(frozen=True)
class SshProbeSettings:
    """Read only the settings needed by an SSH evidence probe."""

    configuration: conf.ConfigRead
    unreachable_wait_s: int

    @property
    def host(self) -> str:
        return self.configuration.text("host")

    @property
    def connect_timeout_s(self) -> float:
        return self.configuration.number("connect_timeout_s")

    @property
    def probe_timeout_s(self) -> float:
        return self.configuration.number("probe_timeout_s")

    @property
    def unreachable_backoff_s(self) -> float:
        return self.configuration.number("unreachable_backoff_s")


class NoBackoff:
    """No active unreachable interval exists."""


class ActiveBackoff:
    """The last failed probe still suppresses remote work."""


@dataclass(frozen=True)
class UnreadableBackoff:
    """The backoff file exists but holds no finite time; a strict read names why."""

    reason: str


@dataclass(frozen=True)
class ReadBackoff:
    """The caller has not read backoff, so the eligibility check reads it."""


READ_BACKOFF = ReadBackoff()


BackoffState = NoBackoff | ActiveBackoff | UnreadableBackoff


NO_BACKOFF = NoBackoff()


ACTIVE_BACKOFF = ActiveBackoff()


UNREACHABLE_WAIT_KEY = "unreachable_wait_seconds"
# SSH sends a keepalive check at this interval.
SERVER_ALIVE_INTERVAL_SECONDS = 15


def _server_alive_count(wait_seconds: float) -> int:
    return math.ceil(wait_seconds / SERVER_ALIVE_INTERVAL_SECONDS)


def caller_wait_including_sleep(wait_seconds: float) -> int:
    # SSH ends one interval after the last check. The last sign can precede the last answer by one interval.
    return (_server_alive_count(wait_seconds) + 2) * SERVER_ALIVE_INTERVAL_SECONDS


def server_alive_options(unreachable_wait_s: int) -> tuple[str, ...]:
    """The SSH keepalive options: a session with no answer ends after the unreachable wait, on each route."""
    count = _server_alive_count(unreachable_wait_s)
    return ("-o", f"ServerAliveInterval={SERVER_ALIVE_INTERVAL_SECONDS}", "-o", f"ServerAliveCountMax={count}")


class SshTimeouts(Protocol):
    """The two SSH limits that every SSH and scp call takes."""

    @property
    def connect_timeout_s(self) -> float: ...

    @property
    def unreachable_wait_s(self) -> int: ...


def ssh_options(config: SshTimeouts) -> list[str]:
    """The options of every SSH and scp call: a lost connection ends after the unreachable wait."""
    return ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={config.connect_timeout_s:g}",
            *server_alive_options(config.unreachable_wait_s)]


def mac_ssh_options() -> list[str]:
    """The SSH and scp options from the Mac settings and the build target registry."""
    return ssh_options(probe_settings(conf.read("mac_test")))


@dataclass(frozen=True)
class MacOutageWindow:
    """The first missed answer and the local deadline for the same outage."""

    outage_since: float
    deadline: float


def mac_outage_window(seconds: int, at: float, now: float, *, keepalive_expired: bool = False) -> MacOutageWindow:
    """Use the unanswered SSH keepalives as elapsed time in the outage wait."""
    elapsed = (_server_alive_count(seconds) * SERVER_ALIVE_INTERVAL_SECONDS
               if keepalive_expired else 0)
    return MacOutageWindow(at - elapsed, now + seconds - elapsed)


def ssh_keepalive_expired(line: str) -> bool:
    return re.fullmatch(r"Timeout, server .+ not responding[.]?", line) is not None


def ssh_local_error(line: str) -> bool:
    """Recognize SSH errors that do not prove a missed answer."""
    return re.search(
        r"(?:^|: )(?:[Bb]ad configuration option|[Bb]ad owner or permissions|"
        + r"[Cc]an't open user config file|[Cc]ould not resolve hostname|[Pp]ermission denied)\b"
        + r"|^Host key verification failed\.", line) is not None


def ssh_transport_failed(line: str) -> bool:
    """Recognize transport diagnostics from the SSH client."""
    return ssh_keepalive_expired(line) or re.fullmatch(
        r"(?:ssh: connect to host \S+ port [0-9]+: |"
        + r"(?:client_loop: send disconnect|kex_exchange_identification(?:: (?:read|write))?|"
        + r"banner exchange: Connection to \S+ port [0-9]+): )"
        + r"(?:Connection (?:closed by remote host|reset by peer|timed out|refused)|"
        + r"Broken pipe|Operation timed out|No route to host|Network is unreachable)"
        + r"|Connection (?:to \S+ closed by remote host|closed by (?:remote host|\S+ port [0-9]+)|"
        + r"reset by \S+ port [0-9]+|timed out during banner exchange)\.?"
        + r"|Read from remote host \S+: Connection reset by peer", line) is not None


def config_path() -> Path:
    return conf.path("mac_test")


def unreachable_wait_seconds(registry: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT) -> int:
    """Read how long a machine can stay silent before its run ends as unreachable."""
    if isinstance(registry, conf.UseConfiguredValue):
        registry = target_config.read_registry(repository_if_fixture_missing=True)
    return registry.whole(UNREACHABLE_WAIT_KEY)


def probe_settings(configuration: conf.ConfigRead,
                   registry: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT) -> SshProbeSettings:
    """Build SSH probe settings from target settings and the build target registry."""
    return SshProbeSettings(configuration, unreachable_wait_seconds(registry))


def configured_ssh_target(target: str) -> target_config.SshTarget:
    """Resolve an SSH target before access to its coordination state."""
    if target == MAC_LINUX_TARGET:
        return mac_linux_target(target_config.read_registry())
    return target_config.configured_ssh_target(target)


def mac_linux_target(registry: conf.ConfigRead) -> target_config.SshTarget:
    """Read the guest registration for the gate."""
    target = MAC_LINUX_TARGET
    if (registry.text(f"kind.{target}", recover_invalid=False) != "ssh"
            or registry.text(f"platform.{target}", recover_invalid=False) != "linux"):
        raise conf.Unusable(f"{target} must use SSH and the Linux platform")
    settings = Path(registry.text(f"settings.{target}", recover_invalid=False)).expanduser()
    return target_config.SshTarget(target, "linux", registry.source.parent / settings)


def mac_linux_enabled(registry: conf.ConfigRead) -> bool:
    return not isinstance(target_config.enabled_lane_limit(registry, MAC_LINUX_TARGET, "claude_commands"),
                          target_config.ClosedLane)


def ssh_target_state_directory(target: str) -> Path:
    """Return the state path without requiring target registration."""
    return target_config.ssh_target_state_directory(target)


def state_directory(target: str = "mac") -> Path:
    target = target or "mac"
    if target != "mac":
        _ = configured_ssh_target(target)
    return ssh_target_state_directory(target)


def read_target_settings(path: Path | DefaultMacSettings = DEFAULT_MAC_SETTINGS) -> conf.ConfigRead:
    """Read only the target settings file. A policy check uses this read; it needs no registry and no wait."""
    return conf.read(config_path() if isinstance(path, DefaultMacSettings) else path.expanduser())


def read_connection_settings(path: Path | DefaultMacSettings = DEFAULT_MAC_SETTINGS) -> SshConnectionSettings:
    return connection_settings(read_target_settings(path))


def connection_settings(config: conf.ConfigRead) -> SshConnectionSettings:
    return SshConnectionSettings(config.text("host"), config.number("connect_timeout_s"),
                                 config.number("leftover_timeout_s"), unreachable_wait_seconds())


def read_config(path: Path | DefaultMacSettings = DEFAULT_MAC_SETTINGS, *, target: str = "mac") -> OffloadConfig:
    config = read_target_settings(path)
    values = config.values()
    values["mirror_busy_backoff_s"] = str(conf.read("mac_test").number("mirror_busy_backoff_s"))
    values["abandoned_session_minutes"] = str(conf.read("mac_test").whole("abandoned_session_minutes"))
    return OffloadConfig(
        enabled=target_config.target_enabled(target_config.read_registry(), target),
        connection=connection_settings(config),
        probe_timeout_s=config.number("probe_timeout_s"),
        unreachable_backoff_s=config.number("unreachable_backoff_s"),
        free_floor_gib=config.number("free_floor_gib"),
        default_target_budget_gib=config.text("target_budget_gib" if "target_budget_gib" in values else "mac_budget_gib"),
        values=values,
        source=config.source,
        settings=config,
    )


def repository_identity(repo_root: Path) -> RepositoryIdentity:
    name = repository.repo_name(str(repo_root))
    common = repository.git_common_dir(str(repo_root))
    if name is None or common is None:
        return UNKNOWN_REPOSITORY
    source = Path(repository.source_git_dir(common))
    if not (source / "config").is_file():
        return KnownRepository(name)
    key = repository.repository_key(str(source.parent))
    return KnownRepository(name) if key == store.UNKNOWN_IDENTITY else KnownRepository(name, key)


def comma_values(value: str) -> set[str]:
    return {item.strip() for item in value.split(",") if item.strip()}


def backoff_path(target: str = "mac") -> Path:
    directory = ssh_target_state_directory(target) if target == MAC_LINUX_TARGET else state_directory(target)
    return retry_deadline_path(directory)


def retry_deadline_path(directory: Path) -> Path:
    return directory / "unreachable_until"


def read_backoff(now: float, target: str = "mac", *, strict: bool = False) -> BackoffState:
    window = read_retry_window(backoff_path(target), now)
    if isinstance(window, RetryWindow):
        return ACTIVE_BACKOFF
    return window if strict else NO_BACKOFF


@dataclass(frozen=True)
class RetryWindow:
    until: float
    written_at: float


def _probe_deadline(text: str) -> float:
    until = float(text)
    if not math.isfinite(until):
        raise ValueError("backoff time is not finite")
    return until


def read_retry_window(path: Path, now: float) -> RetryWindow | NoBackoff | UnreadableBackoff:
    """Read the active retry deadline and the time of its write."""
    try:
        with path.open(encoding="utf-8") as record:
            until = _probe_deadline(record.read().strip())
            return RetryWindow(until, os.fstat(record.fileno()).st_mtime) if until > now else NO_BACKOFF
    except FileNotFoundError:
        return NO_BACKOFF
    except (OSError, UnicodeError, ValueError) as error:
        return UnreadableBackoff(str(error))


@dataclass(frozen=True)
class FailedProbe:
    """A failed probe within its retry window."""

    until: float
    written_at: float


@dataclass(frozen=True)
class NoFailedProbe:
    """No failed probe is current."""


FailedProbeState = FailedProbe | NoFailedProbe


def failed_probe_path(directory: Path) -> Path:
    return directory / "failed_probe"


def read_failed_probe(directory: Path, now: float) -> FailedProbeState:
    """Use the saved deadline, or the retry deadline for an older mark."""
    try:
        with failed_probe_path(directory).open(encoding="utf-8") as record:
            text = record.read().strip()
            written_at = os.fstat(record.fileno()).st_mtime
        if text == "failed":
            window = read_retry_window(retry_deadline_path(directory), now)
            return FailedProbe(window.until, written_at) if isinstance(window, RetryWindow) else NoFailedProbe()
        until = _probe_deadline(text)
    except (OSError, UnicodeError, ValueError):
        return NoFailedProbe()
    return FailedProbe(until, written_at) if until > now else NoFailedProbe()


def mirror_busy_path(repository: str, target: str = "mac") -> Path:
    """Keep one refusal time for each target and repository."""
    return state_directory(target) / f"mirror-busy-{quote(repository, safe='')}.until"


@dataclass(frozen=True)
class NoMirrorBusyBackoff:
    """No active mirror busy backoff exists."""


NO_MIRROR_BUSY_BACKOFF = NoMirrorBusyBackoff()


def _mirror_busy_until(path: Path, now: float) -> float | NoMirrorBusyBackoff:
    try:
        until = float(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return NO_MIRROR_BUSY_BACKOFF
    return until if math.isfinite(until) and until > now else NO_MIRROR_BUSY_BACKOFF


def read_mirror_busy(now: float, repository: str, target: str = "mac") -> BackoffState:
    until = _mirror_busy_until(mirror_busy_path(repository, target), now)
    return NO_BACKOFF if isinstance(until, NoMirrorBusyBackoff) else ACTIVE_BACKOFF


@dataclass(frozen=True)
class MirrorBusyBackoff:
    repository: str
    until: float


def active_mirror_busy(directory: Path, now: float) -> MirrorBusyBackoff | NoMirrorBusyBackoff:
    """Read the active mirror backoff with the latest end time."""
    return max((MirrorBusyBackoff(unquote(path.name[len("mirror-busy-"):-len(".until")]), until)
                for path in directory.glob("mirror-busy-*.until")
                if isinstance(until := _mirror_busy_until(path, now), float)),
               key=lambda backoff: (backoff.until, backoff.repository), default=NO_MIRROR_BUSY_BACKOFF)


@dataclass(frozen=True)
class IneligibleMacStep:
    """The reason excludes the step from Mac execution."""
    reason: NonBusyMacDeclineReason


def workspace_has_linux_only(repo_root: Path, excluded: set[str]) -> bool:
    # local_release_wait loads this module and must stay small.
    from scripts.lib import cargo_target_config

    # Cargo adds in-tree path dependencies to workspace membership.
    path = cargo_target_config.cargo_workspace_manifest([], str(repo_root.resolve()))
    root = path.parent.resolve()
    manifest = cargo_manifest.toml_table(path)
    workspace = cargo_manifest.nested_table(manifest, "workspace")
    shared = cargo_manifest.nested_table(workspace, "dependencies")
    members = set(cargo_manifest.member_directories(root, manifest))
    excluded_paths = cargo_manifest.expanded_directories(root, cargo_manifest.string_sequence(workspace, "exclude"))
    if not members:
        raise ValueError("workspace members cannot be read")
    pending = list(members)
    while pending:
        member = pending.pop()
        values = cargo_manifest.toml_table(member / "Cargo.toml")
        package = cargo_manifest.nested_table(values, "package")
        name = package.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("workspace package name cannot be read")
        if name in excluded:
            return True
        tables = [values]
        for target in cargo_manifest.nested_table(values, "target").values():
            if not isinstance(target, dict):
                raise ValueError("target dependencies cannot be read")
            tables.append(cast(dict[str, object], target))
        for table in tables:
            for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                for dependency_name, dependency in cargo_manifest.nested_table(table, section).items():
                    if not isinstance(dependency, dict):
                        if not isinstance(dependency, str):
                            raise ValueError("dependency cannot be read")
                        continue
                    definition = cast(dict[str, object], dependency)
                    base = member
                    if definition.get("workspace") is True:
                        inherited = shared.get(dependency_name)
                        if not isinstance(inherited, (str, dict)):
                            raise ValueError("workspace dependency cannot be read")
                        if isinstance(inherited, str):
                            continue
                        definition = cast(dict[str, object], inherited)
                        base = root
                    if "path" not in definition:
                        continue
                    path = definition["path"]
                    if not isinstance(path, str) or not path:
                        raise ValueError("dependency path cannot be read")
                    directory = (base / path).resolve()
                    if not cargo_manifest.within(root, directory) or directory in excluded_paths or directory in members:
                        continue
                    members.add(directory)
                    pending.append(directory)
    return False


# linux_only keeps tests and the binaries they run off the Mac. These kinds only compile,
# and only the Mac compiles macOS code, so linux_only never applies to them.
COMPILE_ONLY_STEP_KINDS = frozenset({"check", "lint", "doc"})


def linux_only_applies(kind: str) -> bool:
    """Apply linux_only to every kind that is not compile-only, and to a step with no kind."""
    return kind not in COMPILE_ONLY_STEP_KINDS


def has_linux_only(repo_root: Path, package: str, excluded: set[str]) -> bool:
    """Check the named packages. Check the workspace if the command names no package.

    linux_only keeps a package's own steps off the Mac. A package that depends on
    one still builds there, because each linux_only crate has macOS dependencies.
    """
    if package:
        return not excluded.isdisjoint(package.split(","))
    return workspace_has_linux_only(repo_root, excluded)


def linux_only_packages(config: OffloadConfig | conf.ConfigRead,
                        repository: KnownRepository) -> set[str]:
    """Read the packages named in the repository's linux_only setting."""
    key = f"linux_only.{repository.name}"
    values = (config.values.get(key, "") if isinstance(config, OffloadConfig)
              else config.value(key, str, default="", allow_blank=True))
    return comma_values(values)


def linux_only_policy(config: OffloadConfig | conf.ConfigRead, repository: KnownRepository, repo_root: Path,
                      package: str, kind: str) -> KnownRepository | IneligibleMacStep:
    """Apply the repository's linux_only setting."""
    excluded = linux_only_packages(config, repository)
    if not linux_only_applies(kind):
        return repository
    try:
        if has_linux_only(repo_root, package, excluded):
            return IneligibleMacStep("linux_only")
    except (OSError, UnicodeError, ValueError):
        return IneligibleMacStep("repo")
    return repository


LINUX_SSH_OFFLOAD_REFUSED = "target does not permit this command"


def configured_step_policy(config: OffloadConfig | conf.ConfigRead, platform: target_config.Platform,
                           repository: RepositoryIdentity, repo_root: Path, package: str,
                           kind: str) -> KnownRepository | IneligibleMacStep:
    """Read the repository policy for a fixed candidate or a live probe."""
    if not target_config.uses_legacy_mac_layout(platform):
        return IneligibleMacStep(LINUX_SSH_OFFLOAD_REFUSED)
    if isinstance(repository, UnknownRepository):
        return IneligibleMacStep("repo")
    return linux_only_policy(config, repository, repo_root, package, kind)


def remote_step_kinds(kind: str) -> tuple[str, ...]:
    """Return the kinds that a command must run on its pinned target."""
    return ('check', 'test') if kind == 'final' else (kind,)


def verb_kind(verb: MacVerb) -> str:
    return "test" if verb == "nextest" else "lint" if verb in ("clippy", "mend-check", "mend-fix") else verb


def recorded_step_kind(step: str) -> str:
    """Map a recorded step to its command kind; a recorded mend is the mend-check verb."""
    return verb_kind(cast(MacVerb, "mend-check" if step == "mend" else step))


def mac_step_eligibility(config: OffloadConfig | conf.ConfigRead, repo_root: Path, package: str,
                         verb: MacVerb, target: str = "", *, kind: str = "",
                         backoff: BackoffState | ReadBackoff = READ_BACKOFF,
                         switch_check: target_config.MacSwitchCheck = target_config.MacSwitchCheck.BEFORE_CLAIM,
                         mac_repository: claim_state.MacMirrorIdentity | claim_state.WholeMacScope
                         | ResolveMacRepository = RESOLVE_MAC_REPOSITORY
                         ) -> KnownRepository | IneligibleMacStep:
    """Share repository, package/workspace and backoff rules with eligible --kind."""
    platform = configured_ssh_target(target).platform if target else "macos"
    if not target_config.uses_legacy_mac_layout(platform):
        return IneligibleMacStep(LINUX_SSH_OFFLOAD_REFUSED)
    registry = target_config.read_registry()
    if (not target_config.target_enabled(registry, target or "mac")
            and switch_check is target_config.MacSwitchCheck.BEFORE_CLAIM):
        return IneligibleMacStep("off")
    # A late import: most importers of this module never ask about a Mac step.
    from scripts.mac_test import claim_state

    if isinstance(mac_repository, ResolveMacRepository):
        mac_repository = claim_state.mac_repository_identity(str(repo_root))
    if isinstance(mac_repository, claim_state.WholeMacScope):
        return IneligibleMacStep("repo")
    repository = KnownRepository(mac_repository.mirror_name, mac_repository.key)
    if isinstance(target_config.lane_limit(registry, target or "mac", repository.policy_name), target_config.ClosedLane):
        return IneligibleMacStep("repo")
    policy = linux_only_policy(config, repository, repo_root, package, kind or verb_kind(verb))
    if isinstance(policy, IneligibleMacStep):
        return policy
    return backoff_eligibility(policy, target, backoff)


def backoff_eligibility(repository: KnownRepository, target: str,
                        backoff: BackoffState | ReadBackoff) -> KnownRepository | IneligibleMacStep:
    """Refuse a step while backoff is active or unreadable; read it unless the caller has."""
    current = read_backoff(time.time(), target) if isinstance(backoff, ReadBackoff) else backoff
    if isinstance(current, UnreadableBackoff):
        return IneligibleMacStep("state")
    if isinstance(current, ActiveBackoff):
        return IneligibleMacStep("backoff")
    return repository


def linux_version_decline_path(target: str, repository_name: str) -> Path:
    """Use one decline record for each repository name."""
    return state_directory(target) / f"version-decline-{repository_name}"
