"""Read the published records for the Build limits section."""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, tzinfo
from enum import Enum, StrEnum
from functools import lru_cache
from threading import Thread
from pathlib import Path
from typing import Literal, final
from urllib.parse import urlsplit

from scripts.aws_target import config as aws_config, gpu_trial_records, hana_placement_adapter, spend
from scripts.build_queue import admission_protocol as wire, admission_records as records
from scripts.build_queue import placement, queue_view, target_availability
from scripts.build_queue.admission_wire import ReservedCloudSlot
from scripts.build_queue.queue_wait import public_queue_text
from scripts.build_targets import target_config, targets
from scripts.build_targets.execution_transport import BoxTransport, HanaGpuNextestTransport
from scripts.buildlog import machine_facts, repository, store
from scripts.lib import conf, git_files
from scripts.lint.memory_admit import gpu_test_repository, gpu_test_reservation, repository_run_owner, reserved_repository_runs
from scripts.mac_test import claim_state, mac_test


@dataclass(frozen=True)
class WaitWords:
    one: str
    many: str


WORDS: Mapping[str | type[object], str | WaitWords] = {
    "title": "Build limits",
    "table": "Build limits by repository and machine",
    "repository": "Repository",
    "local": "natedev",
    "mac": "mac",
    "aws": records.AWS_LABEL,
    "cloud_gate_repository": records.CLOUD_GATE_REPOSITORY,
    "off": records.OFF_LABEL,
    "not_available": "Not available",
    "count": records.USAGE_COUNT_FORMAT,
    "limit": "Limit {limit}",
    "limit_set": "Limit set",
    "running": "{count} running",
    "occupied": "{count} in use",
    "kept": "{count} kept (leftover of a stopped run)",
    "kept_many": "{count} kept (leftovers of stopped runs)",
    "other_running": "{count} other running",
    "merge_above": "A merge run above the limit",
    "policy_key": "{name} run limit",
    "repository_run_limit": "Repository run limit",
    "uses_cloud": "Uses the AWS places",
    "memory": "Memory for builds",
    "gpu": "GPU tests",
    "gpu_limit": "The GPU limit applies to tests for this repository on natedev.",
    "admission_restart": "The admission service needs a restart.",
    "disk": "Free disk",
    "cloud": "Places",
    "money": "Money today",
    "minimum_value": "{used} · {limit} minimum",
    "gib_value": "{value} GiB",
    "money_value": "${value}",
    "bill": "bill",
    "estimate": "estimate",
    "free": "Free",
    "in_use": "In use",
    "on": "On",
    "held": "Held",
    "held_until": "Held until {time}",
    "unreachable": "Unreachable",
    "legend_run": "A run that is in progress",
    "legend_kept": "A place kept by a stopped run",
    "legend_free": "A free place",
    "legend_line": "The limit",
    "legend_wait": "A run that waits",
    "facts_link": "link {ms} ms",
    "facts_load": "load {load}/{cpus}",
    "facts_load_unreadable": "load unreadable",
    "facts_battery_full": "battery 100% charged · not in use",
    "facts_battery_mains": "battery {percent}% · not in use",
    "facts_battery_in_use": "battery {percent}% · in use",
    "facts_battery_unreadable": "battery unreadable",
    "facts_unreachable": "link unreachable",
    "facts_no_box": "no box running",
    "facts_box_running": "box running · no link or load reading",
    "facts_failed": "facts unreadable",
    "facts_missing": "facts not sampled",
    "facts_stale": "facts not sampled since {time}",
    records.TokenWaitingWaiter: WaitWords("1 run waits for permission to continue its Cargo work.",
        "{count} runs wait for permission to continue their Cargo work."),
    records.EstimateExpired: WaitWords("1 run waits because the queue needs a new memory estimate before it can start.",
        "{count} runs wait because the queue needs new memory estimates before they can start."),
    records.ReadingUnavailable: WaitWords("1 run waits because the queue cannot check whether it can start.",
        "{count} runs wait because the queue cannot check whether they can start."),
    records.MachineChoiceWait: WaitWords("1 run waits for a machine choice.", "{count} runs wait for a machine choice."),
    records.HomeHeld: WaitWords("1 run waits for the hold on natedev to end.",
        "{count} runs wait for the hold on natedev to end."),
    records.MemoryPressure: WaitWords("1 run waits while other work on the machine needs memory.",
        "{count} runs wait while other work on the machine needs memory."),
    records.PressureUnavailable: WaitWords("1 run waits because the queue cannot check whether other work needs memory.",
        "{count} runs wait because the queue cannot check whether other work needs memory."),
    records.StartSpacingWait: WaitWords("1 run waits briefly because another step just started.",
        "{count} runs wait briefly because another step just started."),
    records.BuildSpaceUnreadable: WaitWords("1 run waits because the queue cannot check how much space is free on the build disk.",
        "{count} runs wait because the queue cannot check how much space is free on the build disk."),
    records.BuildSpaceLow: WaitWords("1 run waits because the build disk has less free space than the queue requires.",
        "{count} runs wait because the build disk has less free space than the queue requires."),
    placement.CargoFolderWait: WaitWords("1 run waits for another build to release the same build folder.",
        "{count} runs wait for another build to release the same build folder."),
    records.NeedsMemory: WaitWords("1 run needs more free memory to start.", "{count} runs need more free memory to start."),
    records.GpuSlotWait: WaitWords("1 run waits because all GPU test places are in use.",
        "{count} runs wait because all GPU test places are in use."),
    records.RunLimitWait: WaitWords("1 run waits because the run limit for {repository} on {machine} is full.",
        "{count} runs wait because the run limit for {repository} on {machine} is full."),
    "lane_zero": WaitWords("1 run waits because the {repository} lane on {machine} is 0.",
        "{count} runs wait because the {repository} lane on {machine} is 0."),
    "run_limit_full": WaitWords("1 run waits because the repository run limit is full.",
        "{count} runs wait because the repository run limit is full."),
    records.BehindHead: WaitWords("1 run waits behind an earlier step in the queue.",
        "{count} runs wait behind an earlier step in the queue."),
    "remote_start": WaitWords("1 run waits while a step starts on another machine.",
        "{count} runs wait while a step starts on another machine."),
    records.ReadyForAdmission: WaitWords("1 run can start at the queue's next check.",
        "{count} runs can start at the queue's next check."),
    wire.CloudSlotWait: WaitWords("1 run waits for a place on AWS.", "{count} runs wait for a place on AWS."),
    ReservedCloudSlot: WaitWords("1 run has a place on AWS and waits for its machine to start.",
        "{count} runs have a place on AWS and wait for their machines to start."),
    "wait": WaitWords("1 run waits.", "{count} runs wait."),
}
PAGE_WORDS = {key: text for key, text in WORDS.items() if isinstance(key, str) and isinstance(text, str)}
WAIT_WORDS = {key: text for key, text in WORDS.items() if isinstance(text, WaitWords)}

LANE_SETTINGS_DOCUMENT = "build_targets"
# Each page column with one lane per repository, and its target in build_targets.conf.
REPOSITORY_LANE_TARGETS = {"natedev": "natedev", "mac": "mac", "mac_linux": "mac-linux"}
HANA_GPU_TESTS = "hana GPU tests"
CLOUD_GATE_REPOSITORY = records.CLOUD_GATE_REPOSITORY
LANE_TARGETS = ("hana-gpu", "natedev", "mac", "mac-linux", "cargo-aws", "claude-aws")


@dataclass(frozen=True)
class LaneSetting:
    key: str
    value: str
    minimum: str | None
    maximum: str | None


@dataclass(frozen=True)
class TargetSwitch:
    key: str
    value: str | None
    editable: bool


@dataclass(frozen=True)
class LaneTableSettings:
    edits: Mapping[str, Mapping[str, LaneSetting]] = field(default_factory=dict[str, dict[str, LaneSetting]])
    switches: Mapping[str, TargetSwitch] = field(default_factory=dict[str, TargetSwitch])
    quotas: Mapping[str, Mapping[str, str]] = field(default_factory=dict[str, dict[str, str]])


def switch_value(value: str) -> str:
    """Return the stored spelling of a valid target switch."""
    _ = conf.on_off(value)
    return value


def target_switches(config: conf.ConfigRead) -> dict[str, TargetSwitch]:
    """Read the live switches for the target columns."""
    entries = config.settings
    if not isinstance(entries, dict):
        return {}
    switches: dict[str, TargetSwitch] = {}
    for target in LANE_TARGETS:
        key = f"enabled.{target}"
        if key not in entries and config.effective_key(key) not in entries:
            continue
        live = config.origin(key, switch_value)
        value = live.value if isinstance(live, conf.UsableLiveValue) else None
        editable = value is not None and key in entries and conf.host_override(entries, key) is None
        switches[target] = TargetSwitch(key, value, editable)
    return switches


def lane_table_settings(config: conf.ConfigRead) -> LaneTableSettings:
    """Read the stored quotas independently of the target switches."""
    quotas: dict[str, dict[str, str]] = {}
    if not isinstance(config.settings, dict):
        return LaneTableSettings()
    for key in config.settings:
        match = re.fullmatch(r"lanes\.([^.]+)\.([a-z0-9][a-z0-9_-]*)(\.gpu_tests)?", key)
        if match is None:
            continue
        target, repository, gpu_tests = match.groups()
        if target not in LANE_TARGETS or (gpu_tests and repository != "hana"):
            continue
        live = config.origin(key, str)
        if isinstance(live, conf.UsableLiveValue) and live.value.isascii() and live.value.isdecimal():
            quotas.setdefault(target, {})[HANA_GPU_TESTS if gpu_tests else repository] = live.value
    return LaneTableSettings(lane_settings(config), target_switches(config), quotas)


def editable_lane_count(value: str) -> str:
    """Return the lane count used by the plus and minus buttons."""
    if len(value) <= 64 and value.isascii() and value.isdecimal():
        return value
    raise ValueError("Enter a nonnegative whole number for the lane limit.")


def lane_settings(config: conf.ConfigRead) -> dict[str, dict[str, LaneSetting]]:
    """Map each editable cell to one existing setting and its bounds."""
    settings: dict[str, dict[str, LaneSetting]] = {machine: {} for machine in (*REPOSITORY_LANE_TARGETS, "aws")}
    entries = config.settings
    if not isinstance(entries, dict):
        return settings
    # The page disables edits while the Mac target is off.
    cells: dict[str, list[tuple[str, str]]] = {
        machine: [(match[1], key) for key in entries
                  if (match := re.fullmatch(rf"lanes\.{re.escape(target)}\.([a-z0-9][a-z0-9_-]*)", key))]
        if machine == "natedev" or target_config.target_enabled(config, target) else []
        for machine, target in REPOSITORY_LANE_TARGETS.items()}
    cells["natedev"].append((HANA_GPU_TESTS, "lanes.natedev.hana.gpu_tests"))
    cells["aws"] = [(CLOUD_GATE_REPOSITORY, "lanes.claude-aws.claude_commands"),
                    (HANA_GPU_TESTS, "lanes.hana-gpu.hana.gpu_tests")]
    cells["cargo-aws"] = [("cargo-liner", "lanes.cargo-aws.cargo-liner")]
    for machine, rows in cells.items():
        for name, key in rows:
            entry = entries.get(key)
            if entry is None or conf.host_override(entries, key) is not None:
                continue
            live = config.origin(key, editable_lane_count)
            if not isinstance(live, conf.UsableLiveValue):
                continue
            bounds = re.fullmatch(r"# whole:\s*([+-]?[0-9]+)?\s*\.\.\s*([+-]?[0-9]+)?", entry.limit)
            low, high = bounds.groups() if bounds else (None, None)
            settings.setdefault(machine, {})[name] = LaneSetting(key, live.value, str(max(0, int(low or "0"))), high)
    return settings


class ReadingState(Enum):
    OMITTED = "omitted"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class WaitGroup:
    words: WaitWords
    names: list[str] = field(default_factory=list[str])


type WaitGroups = dict[str, WaitGroup]


@dataclass(frozen=True)
class Metric:
    label: str
    used: float | None
    limit: float | None
    unit: Literal["", "GiB", "USD"] = ""
    qualifier: str = ""
    waits: Mapping[str, WaitGroup] = field(default_factory=dict[str, WaitGroup])
    unreadable: bool = False
    reserved_waiting: int = 0
    exempt_runs: int = 0


# The page payload uses JSON null for an absent Hana GPU reading.
type AbsentHanaGpuReading = Literal[None]
HANA_GPU_READING_ABSENT: AbsentHanaGpuReading = None


class CellPolicy(StrEnum):
    UNRESOLVED = "unresolved"
    CONFIGURED = "configured"
    # The cell has no lane of its own: its runs count in the shared AWS places.
    SHARED = "shared"


@dataclass
class Cell:
    limit: int | None = None
    used: int | None = None
    other_used: int = 0
    kept: int = 0
    policy: CellPolicy = CellPolicy.UNRESOLVED
    runs: list[str] = field(default_factory=list[str])
    merge_above: list[str] = field(default_factory=list[str])
    other: list[str] = field(default_factory=list[str])
    waits: WaitGroups = field(default_factory=dict[str, WaitGroup])
    note: str = ""
    show_marks: bool = True
    verify_used: int = 0
    gpu: Metric | None = None
    parent_lane_closed: bool = False


@dataclass
class RepositoryRow:
    name: str
    quiet: bool = True
    natedev: Cell = field(default_factory=Cell)
    mac: Cell = field(default_factory=Cell)
    aws: Cell = field(default_factory=Cell)
    mac_linux: Cell = field(default_factory=Cell)
    hana_gpu: Cell = field(default_factory=Cell)
    cargo_aws: Cell = field(default_factory=Cell)


@dataclass(frozen=True)
class MachineLimits:
    state: str
    shared: tuple[Metric, ...]
    waits: WaitGroups
    unattributed: int = 0
    unattributed_note: str = ""
    facts: str = ""
    unattributed_kept: int = 0
    battery: machine_facts.Battery | None = None
    off_repositories: frozenset[str] = field(default_factory=frozenset[str])


@dataclass(frozen=True)
class BuildLimits:
    """The data that the Build limits page reads."""

    natedev: MachineLimits
    mac: MachineLimits
    aws: MachineLimits
    repositories: tuple[RepositoryRow, ...]
    repositories_unavailable: bool
    unplaced: WaitGroups
    words: Mapping[str, str] = field(default_factory=lambda: PAGE_WORDS)
    mac_linux: MachineLimits | None = None
    hana_gpu: MachineLimits | None = None
    cargo_aws: MachineLimits | None = None
    lane_settings: Mapping[str, Mapping[str, LaneSetting]] = field(default_factory=dict[str, dict[str, LaneSetting]])
    lane_read_at: float = 0.0
    aws_hana_gpu: Cell | None = None
    natedev_hana_gpu: Metric | AbsentHanaGpuReading = HANA_GPU_READING_ABSENT
    shared_aws_gate_repositories: frozenset[str] = field(default_factory=frozenset[str])
    target_switches: Mapping[str, TargetSwitch] = field(default_factory=dict[str, TargetSwitch])
    stored_lane_quotas: Mapping[str, Mapping[str, str]] = field(default_factory=dict[str, dict[str, str]])

class RepositoryRowMatch(Enum):
    UNMATCHED = "unmatched"


def recorded_origin(identity: str) -> str:
    if not identity.startswith("https://"):
        return ""
    try:
        parsed = urlsplit(identity)
        return repository.remote_identity(identity, "") if parsed.hostname and parsed.path.strip("/") else ""
    except ValueError:
        return ""


@dataclass(frozen=True)
class OriginReading:
    checkout: Path
    config: Path
    device: int
    inode: int
    modified_ns: int
    remote: str | Path


def checkout_origin(folder: Path, earlier: OriginReading | None, *,
                    local_remote: bool) -> OriginReading | None:
    try:
        checkout = git_files.at(folder) if local_remote else git_files.locate(folder)
        config = checkout.common_dir / "config"
        status = config.stat()
        if (earlier is not None and earlier.checkout == checkout.toplevel
                and earlier.config == config and earlier.device == status.st_dev
                and earlier.inode == status.st_ino and earlier.modified_ns == status.st_mtime_ns):
            return earlier
        value = repository.output(
            ["git", "config", "--no-includes", "--file", str(config), "--get", "remote.origin.url"],
            str(folder), repository.GIT_TIMEOUT_S)
        if value is None:
            return None
        remote = value.strip()
        identity = repository.remote_identity(remote, str(folder)) if remote else ""
        destination: str | Path
        if identity.startswith("/"):
            local_path = urlsplit(remote).path if remote.startswith("file:") else remote
            destination = (folder / Path(local_path).expanduser()).resolve()
        else:
            destination = recorded_origin(identity)
        return OriginReading(checkout.toplevel, config, status.st_dev, status.st_ino, status.st_mtime_ns, destination)
    except (OSError, ValueError, RuntimeError):
        return None


@dataclass(frozen=True)
class Origins:
    folders: Mapping[Path, OriginReading] = field(default_factory=dict[Path, OriginReading])
    resolved: Mapping[str, str] = field(default_factory=dict[str, str])
    mac_scopes: Mapping[str, str] = field(default_factory=dict[str, str])

    def resolve(self, identity: str, folder: str) -> str:
        """Use the recorded origin or the checkout's own origin."""
        return recorded_origin(identity) or self.resolved.get(identity) or self.resolved.get(folder, "")

    def refresh(self, folders: Iterable[str], *, mac_folders: Iterable[str] = ()) -> Origins:
        """Read each checkout config and reuse values for unchanged files."""
        found: dict[Path, OriginReading] = {}
        resolved: dict[str, str] = {}
        for folder in folders:
            path = Path(folder)
            if not path.is_absolute():
                continue
            for depth in range(3):
                entry = found.get(path)
                if entry is None:
                    entry = checkout_origin(path, self.folders.get(path), local_remote=depth > 0)
                    if entry is None:
                        break
                    found[path] = entry
                if depth and path != entry.checkout:
                    break
                if isinstance(entry.remote, str):
                    resolved[folder] = entry.remote
                    break
                path = entry.remote
        mac_scopes = {folder: name for folder in mac_folders
                      if Path(folder).is_absolute() and (name := repository.repo_name(folder))}
        return Origins(found, resolved, mac_scopes)


@dataclass(frozen=True)
class LegacyCloudCheckout:
    folder: str
    owner: wire.Owner


@dataclass(frozen=True)
class WaitingCheckout:
    folder: str
    pid: int
    since: float
    may_wait_on_mac: bool = False


@dataclass(frozen=True)
class ScalerCheckout:
    folder: str
    execution: str


@dataclass(frozen=True)
class GuestCheckout:
    folder: str
    assignment: str


type QueueCheckout = LegacyCloudCheckout | WaitingCheckout | ScalerCheckout | GuestCheckout


def running_scaler_target(step: records.RunningStep) -> str:
    """Name the scaler target that holds the running step."""
    if step.started_at > 0 and step.assignment_host:
        for candidate in step.placement_candidates:
            destination = candidate.destination
            if destination.provider == "scaler" and step.assignment_host in (destination.target, destination.host):
                return destination.target
    return ""


def waiting_cause(step: records.WaitingStep) -> records.WaitingStepReason:
    return step.reason.cause if isinstance(step.reason, records.HeadAdmissionStatus) else step.reason


def active_checkouts(reading: records.QueueRead) -> frozenset[QueueCheckout]:
    checkouts: set[QueueCheckout] = set()
    checkouts.update(WaitingCheckout(step.folder, step.pid, step.since,
                         isinstance(step.route, (target_config.MacOnly, target_config.PinnedTarget)))
                     for step in reading.view.waiting if step.folder and
                         (not step.project or isinstance(step.route, (target_config.MacOnly, target_config.PinnedTarget))))
    checkouts.update(ScalerCheckout(entry.step.folder, records.execution_group(entry.step, entry.owner))
                     for entry in reading.explanation.running if running_scaler_target(entry.step))
    checkouts.update(GuestCheckout(step.folder, step.assignment_key) for step in reading.view.running
                     if step.assignment_target == "mac-linux" and step.folder)
    if isinstance(reading, wire.CloudQueueRead):
        checkouts.update(LegacyCloudCheckout(row.identity.folder, row.owner) for row in reading.cloud if row.identity.folder)
    return frozenset(checkouts)


def refresh_queue_origins(origins: Origins, checkouts: frozenset[QueueCheckout]) -> Origins:
    return origins.refresh({use.folder for use in checkouts},
        mac_folders={use.folder for use in checkouts if isinstance(use, WaitingCheckout) and use.may_wait_on_mac})


def read_repository_keys() -> frozenset[str]:
    """Read the repository names for the Build limits rows."""
    return frozenset(conf.read("build_targets").text("repositories", recover_invalid=False).split())


@dataclass(frozen=True)
class RoutesRead:
    """The AWS routes were read."""


@dataclass(frozen=True)
class HanaGpuClaims:
    total: int
    gpu_tests: int


@dataclass(frozen=True)
class HanaGpuCapacity:
    limit: target_config.LaneLimit
    claims: HanaGpuClaims | ReadingState
    parent_lane_closed: bool = False


@dataclass(frozen=True)
class CloudGateDisabled:
    """The AWS target switch closes the shared gate lane."""


type CloudGateLimit = target_config.LaneLimit | CloudGateDisabled


@dataclass(frozen=True)
class Background:
    repository_keys: frozenset[str] | ReadingState
    aws_money: Metric
    cloud_slots: CloudGateLimit | ReadingState = ReadingState.OMITTED
    routes: RoutesRead | ReadingState = ReadingState.OMITTED
    aws_targets: frozenset[str] = field(default_factory=frozenset[str])
    origins: Origins = field(default_factory=Origins)
    guest_lanes: int | ReadingState = ReadingState.OMITTED
    hana_gpu: HanaGpuCapacity | ReadingState = ReadingState.OMITTED
    cargo_claims: int | ReadingState = ReadingState.OMITTED


@dataclass(frozen=True)
class AwsRoutes:
    read: RoutesRead | Literal[ReadingState.UNAVAILABLE] = RoutesRead()
    targets: frozenset[str] = field(default_factory=frozenset[str])
    gpu: HanaGpuCapacity | ReadingState = ReadingState.OMITTED
    cargo_claims: int | ReadingState = ReadingState.OMITTED


def aws_routes() -> AwsRoutes | ReadingState:
    try:
        settings = conf.read("build_targets")
        targets_read = target_config.read_targets(configuration=settings, purpose=target_config.RegistryRead.PLACEMENT)
        pinned = settings.value("pinned_targets", str, default="", allow_blank=True)
    except (OSError, ValueError):
        return ReadingState.UNAVAILABLE
    configured = {target.name: target for target in targets_read}
    route_read_failed = False
    for name in filter(None, (value.strip() for value in pinned.split(","))):
        if name not in configured:
            try:
                configured.update((target.name, target) for target in target_config.read_targets(
                    selected=name, configuration=settings, purpose=target_config.RegistryRead.PLACEMENT))
            except (OSError, ValueError):
                route_read_failed = True
    aws: set[str] = set()
    gpu: HanaGpuCapacity | ReadingState = ReadingState.OMITTED
    for target in configured.values():
        if not isinstance(target, target_config.SshTarget) or target.platform != "linux":
            continue
        try:
            transport = target_config.read_execution_transport(target)
            if isinstance(transport, BoxTransport):
                aws.add(target.name)
            if isinstance(transport, HanaGpuNextestTransport):
                total = target_config.enabled_lane_limit(settings, target.name, "hana")
                parent_lane_closed = isinstance(total, target_config.ClosedLane)
                limit = (total if parent_lane_closed else
                         target_config.lane_limit(settings, target.name, "hana", gpu_tests=True))
                paths = claim_state.state_paths(target.name)
                try:
                    claims = gpu_trial_records.read_live_gpu_claims(paths)
                except (OSError, claim_state.StateReadError):
                    occupancy = ReadingState.UNAVAILABLE
                else:
                    occupancy = HanaGpuClaims(len(claims), hana_placement_adapter.count_hana_gpu_test_claims(
                        claim.record["what"] for claim in claims))
                gpu = HanaGpuCapacity(limit, occupancy, parent_lane_closed=parent_lane_closed)
        except (OSError, ValueError, KeyError):
            route_read_failed = True
    cargo_claims: int | ReadingState = ReadingState.OMITTED
    if "cargo-aws" in target_switches(settings):
        # A claim can still hold a place after the target leaves the registry.
        paths = claim_state.StatePaths(target_config.ssh_target_state_directory("cargo-aws"), "cargo-aws", platform="linux")
        try:
            cargo_claims = len(gpu_trial_records.read_live_gpu_claims(paths))
        except (OSError, claim_state.StateReadError):
            cargo_claims = ReadingState.UNAVAILABLE
    return AwsRoutes(ReadingState.UNAVAILABLE if route_read_failed else RoutesRead(), frozenset(aws), gpu, cargo_claims)


def spending(now: float) -> Metric:
    used = limit = None
    qualifier = ""
    unreadable = True
    try:
        account = conf.read("aws_target")
        limit = float(account.value("daily_limit_usd", aws_config.money, recover_invalid=False))
        directory = target_config.ssh_target_state_directory("aws")
        day = spend.read_today_spend(account.source, directory, int(now))
        if not isinstance(day, aws_config.MeasurementUnavailable):
            unreadable = False
            used = float(day.usd)
            qualifier = "bill" if day.source == "AWS bill" else "estimate"
    except (OSError, ValueError, KeyError, ArithmeticError):
        pass
    return Metric("money", used, limit, "USD", qualifier, unreadable=unreadable)


def read_cloud_slots() -> CloudGateLimit:
    registry = conf.read("build_targets")
    if not target_config.target_enabled(registry, "claude-aws"):
        return CloudGateDisabled()
    return target_config.lane_limit(registry, "claude-aws", "claude_commands")


def read_guest_lanes() -> int:
    return target_config.lane_count(target_config.lane_limit(conf.read("build_targets"), "mac-linux", "claude_commands"))


def safe_read[T](read: Callable[[], T]) -> T | ReadingState:
    try:
        return read()
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error):
        return ReadingState.UNAVAILABLE


def background(repository_keys: frozenset[str] | ReadingState, money: Metric | ReadingState,
               cloud_slots: CloudGateLimit | ReadingState, routes: AwsRoutes | ReadingState,
               origins: Origins | ReadingState, guest_lanes: int | ReadingState = ReadingState.OMITTED) -> Background:
    """Keep the facts available from each independent source."""
    aws = AwsRoutes() if isinstance(routes, ReadingState) else routes
    read = routes if isinstance(routes, ReadingState) else routes.read
    spend_metric = Metric("money", None, None, "USD", unreadable=money is ReadingState.UNAVAILABLE)
    return Background(repository_keys, spend_metric if isinstance(money, ReadingState) else money,
                      cloud_slots, read, aws.targets,
                      Origins() if isinstance(origins, ReadingState) else origins, guest_lanes,
                      hana_gpu=aws.gpu, cargo_claims=aws.cargo_claims)


def background_once(now: float, reading: records.QueueRead) -> Background:
    """Read the same sources for a one-time page."""
    return background(safe_read(read_repository_keys), safe_read(lambda: spending(now)),
                      safe_read(read_cloud_slots), safe_read(aws_routes),
                      safe_read(lambda: refresh_queue_origins(Origins(), active_checkouts(reading))),
                      safe_read(read_guest_lanes))


type RefreshKey = date | frozenset[QueueCheckout] | targets.TargetSnapshot


@dataclass(frozen=True)
class SourceSample[T]:
    value: T | ReadingState
    started_at: float
    key: RefreshKey | None


class SourceCache[T]:
    def __init__(self) -> None:
        self.sample: SourceSample[T] | None = None
        self.pending: Future[SourceSample[T]] | None = None

    def refresh(self, result: Future[SourceSample[T]], read: Callable[[], T | ReadingState],
                started_at: float, key: RefreshKey | None) -> None:
        result.set_result(SourceSample(safe_read(read), started_at, key))

    def reusable(self) -> T | ReadingState:
        return ReadingState.OMITTED if self.sample is None else self.sample.value

    def current(self, now: float, interval: float, read: Callable[[], T | ReadingState], *,
                key: RefreshKey | None = None) -> T | ReadingState:
        if self.pending is not None and self.pending.done():
            self.sample = self.pending.result()
            self.pending = None
        same_key = self.sample is not None and self.sample.key == key
        age = now - self.sample.started_at if self.sample is not None else float("inf")
        if self.pending is None and (not same_key or age >= interval):
            result: Future[SourceSample[T]] = Future()
            self.pending = result
            Thread(target=self.refresh, args=(result, read, now, key),
                   name="build-limits-refresh", daemon=True).start()
        if same_key and age < interval * 2:
            return self.reusable()
        return ReadingState.OMITTED


@final
class LimitsRefresh:
    def __init__(self, report_interval: float, token_interval: float) -> None:
        self.report_interval = report_interval
        self.token_interval = token_interval
        self.money = SourceCache[Metric]()
        self.cloud_slots = SourceCache[CloudGateLimit]()
        self.guest_lanes = SourceCache[int]()
        self.routes = SourceCache[AwsRoutes]()
        self.origins = SourceCache[Origins]()

    def current(self, reading: records.QueueRead, now: float, wall: float) -> Background:
        checkouts = active_checkouts(reading)

        def read_origins() -> Origins:
            previous = self.origins.reusable()
            cache = previous if isinstance(previous, Origins) else Origins()
            return refresh_queue_origins(cache, checkouts)

        day = datetime.fromtimestamp(wall, UTC).date()
        routes = self.routes.current(now, self.token_interval, aws_routes)
        return background(
            safe_read(read_repository_keys),
            self.money.current(now, self.report_interval, lambda: spending(wall), key=day),
            self.cloud_slots.current(now, self.report_interval, read_cloud_slots),
            routes,
            self.origins.current(now, self.token_interval, read_origins, key=checkouts),
            self.guest_lanes.current(now, self.report_interval, read_guest_lanes))


class MacClaimUse(Enum):
    """A working claim holds a live run; a kept claim holds the leftovers of a stopped run."""
    WORKING = "working"
    KEPT = "kept"


@dataclass(frozen=True)
class MacClaim:
    scope: claim_state.ClaimScope
    limit: int
    working_session: str
    use: MacClaimUse = MacClaimUse.WORKING


@dataclass(frozen=True)
class MacHeading:
    """The Mac claims without a repository row.

    Each one counts in the limit. `kept` counts the kept claims in `unattributed`.
    """
    unattributed: int = 0
    kept: int = 0
    note: str = ""
    off_repositories: frozenset[str] = field(default_factory=frozenset[str])


@dataclass(frozen=True)
class MacReading:
    claims: tuple[MacClaim, ...] = ()
    limits: Mapping[str, int] | Literal[ReadingState.UNAVAILABLE] = field(default_factory=dict[str, int])
    claims_readable: bool = False
    lanes_readable: bool = False


def mac_snapshot(snapshots: target_availability.Snapshots) -> targets.TargetSnapshot | None:
    if isinstance(snapshots, tuple):
        return next((snapshot for snapshot in snapshots
                     if isinstance(snapshot.target, target_config.SshTarget) and snapshot.target.platform == "macos"), None)
    return None


def read_mac(snapshot: targets.TargetSnapshot) -> MacReading:
    """Read claim and policy facts for one configured Mac."""
    target = snapshot.target
    assert isinstance(target, target_config.SshTarget)
    state = snapshot.states[0]
    paths = claim_state.StatePaths(target_config.ssh_target_state_directory(target.name), target.name,
                                  registry_selected=True, platform=target.platform)
    recorded = snapshot.claims
    if not recorded and isinstance(state, targets.StateUnreadable):
        # Read claims separately when the snapshot cannot identify the failed read.
        try:
            recorded = claim_state.read_claims(paths)
        except (OSError, UnicodeError, claim_state.StateReadError):
            return MacReading()
    live: dict[claim_state.ClaimIdentity, claim_state.HeldClaim] = {}
    for claim in recorded:
        if mac_test.claim_kind(claim.record) is mac_test.MacClaimKind.GUEST:
            continue
        identity = claim_state.claim_identity(claim.record)
        if identity not in live and mac_test.run_is_live(claim.record):
            live[identity] = claim
    claims: list[MacClaim] = []
    for claim in live.values():
        record = claim.record
        scope = claim.scope
        if isinstance(scope, claim_state.RepositoryScope):
            # The Mac admits a checkout under a scope that uses only its name.
            scope = claim_state.RepositoryScope(scope.name)
        # Each claim here is live, so a claim that is not kept holds work.
        kept = mac_test.run_is_kept(record)
        session = record["submitting_session"] if not record.get("cleanup_pending") and not kept else ""
        use = MacClaimUse.KEPT if kept else MacClaimUse.WORKING
        claims.append(MacClaim(scope, 1, session, use))
    path = conf.path("build_targets")
    stamp = conf.file_stamp(path)
    if isinstance(stamp, conf.ConfigurationStamp):
        try:
            limits = configured_mac_limits(path, stamp, target.name)
        except conf.Unusable:
            pass
        else:
            return MacReading(tuple(claims), limits, claims_readable=True, lanes_readable=True)
    return MacReading(tuple(claims), ReadingState.UNAVAILABLE, claims_readable=True)


@lru_cache(maxsize=16)
def configured_mac_limits(path: Path, stamp: conf.ConfigurationStamp, target: str) -> Mapping[str, int]:
    """Reuse the Mac lane limits for one version of the registry."""
    registry = conf.read(path, load=conf.read_bytes)
    if registry.stamp != stamp or not isinstance(registry.settings, dict):
        raise conf.Unusable("The target registry is unavailable or changed during the read.")
    lanes = target_config.repository_lanes(registry, target)
    return {name: target_config.lane_count(limit) for name, limit in lanes.items()}


@final
class MacRefresh:
    def __init__(self, feed_interval: float) -> None:
        self.feed_interval = feed_interval
        self.facts = SourceCache[MacReading]()

    def current(self, snapshots: target_availability.Snapshots, now: float, *, once: bool) -> MacReading | None:
        snapshot = mac_snapshot(snapshots)
        if snapshot is None:
            return None

        def read_facts() -> MacReading:
            return read_mac(snapshot)

        facts = safe_read(read_facts) if once else self.facts.current(now, self.feed_interval, read_facts, key=snapshot)
        return facts if isinstance(facts, MacReading) else None


@dataclass(frozen=True)
class VisibleWait:
    source: queue_view.WaitingBuild | wire.CloudRow
    name: str


def visible_waits(model: queue_view.QueueModel, local_names: Mapping[int, str],
                  cloud_names: Mapping[wire.Owner, str]) -> tuple[VisibleWait, ...]:
    """Use the same waits and order as the existing list."""
    waits: list[VisibleWait] = []
    for entry in queue_view.waiting_builds(model):
        if isinstance(entry, queue_view.WaitingBuild):
            name = local_names.get(entry.position, "")
        else:
            name = cloud_names.get(entry.owner, "")
        waits.append(VisibleWait(entry, clean_label(name)))
    return tuple(waits)


def clean_label(*candidates: str) -> str:
    """Keep a usable label without exposing a path."""
    return next((label for candidate in candidates if (label := public_queue_text(candidate))
                 and "/" not in label and "\\" not in label), "")


def short_name(origin: str) -> str:
    return clean_label(origin.rsplit("/", 1)[-1])


def policy_label(key: str) -> str:
    """Show the key when it is a name or a public origin."""
    if ":" not in key and key != store.UNKNOWN_IDENTITY:
        return clean_label(key)
    return recorded_origin(key).removeprefix("https://")


def wait_words(reason: records.WaitingStepReason | wire.CloudSlotWait) -> WaitWords:
    if isinstance(reason, placement.AllTargetsExcluded):
        detail = reason.text()
        return WaitWords(f"1 run waits · {detail}", "{count} runs wait · " + detail)
    if isinstance(reason, records.RunLimitWait):
        name = policy_label(reason.repository)
        machine = clean_label(reason.machine)
        if name and machine:
            words = WAIT_WORDS["lane_zero" if reason.limit == 0 else records.RunLimitWait]
            return WaitWords(words.one.format(repository=name, machine=machine),
                             words.many.format(repository=name, machine=machine, count="{count}"))
        return WAIT_WORDS["run_limit_full"]
    if isinstance(reason, records.BehindHead) and reason.head_name == "remote startup":
        return WAIT_WORDS["remote_start"]
    if isinstance(reason, wire.CloudSlotWait) and isinstance(reason.state, ReservedCloudSlot):
        return WAIT_WORDS[ReservedCloudSlot]
    return WAIT_WORDS.get(type(reason), WAIT_WORDS["wait"])


def add_wait(groups: WaitGroups, words: WaitWords, name: str, *, policy_index: int = 0) -> None:
    heading_key = f"{policy_index}:{words.one}" if policy_index else words.one
    groups.setdefault(heading_key, WaitGroup(words)).names.append(name)


def local_state(snapshots: target_availability.Snapshots, machine: str, active: bool, zone: tzinfo) -> str:
    if isinstance(snapshots, tuple):
        for snapshot in snapshots:
            if snapshot.target.name != machine or not isinstance(snapshot.target, target_config.LocalTarget):
                continue
            for state in snapshot.states:
                if isinstance(state, targets.Held):
                    if isinstance(state.end, (targets.ExpiresAt, targets.ReleaseEstimated)):
                        return PAGE_WORDS["held_until"].format(time=targets.clock(state.end.when, zone))
                    return PAGE_WORDS["held"]
                if isinstance(state, targets.Unreachable):
                    return PAGE_WORDS["unreachable"]
                if isinstance(state, targets.StateUnreadable):
                    return PAGE_WORDS["not_available"]
            if active or any(isinstance(state, targets.Running) for state in snapshot.states):
                return PAGE_WORDS["in_use"]
            return PAGE_WORDS["free"] if any(isinstance(state, targets.Free) for state in snapshot.states) else ""
    if active:
        return PAGE_WORDS["in_use"]
    return PAGE_WORDS["not_available"] if isinstance(snapshots, target_availability.SnapshotsUnreadable) else ""


def mac_state(snapshots: target_availability.Snapshots, zone: tzinfo) -> str:
    if isinstance(snapshots, target_availability.SnapshotsUnreadable):
        return PAGE_WORDS["not_available"]
    snapshot = mac_snapshot(snapshots)
    if snapshot is None:
        return ""
    state = snapshot.states[0]
    if isinstance(state, targets.SwitchedOff):
        return PAGE_WORDS["off"]
    if isinstance(state, targets.Held):
        if isinstance(state.end, targets.ExpiresAt):
            return PAGE_WORDS["held_until"].format(time=targets.clock(state.end.when, zone))
        return PAGE_WORDS["held"]
    if isinstance(state, targets.StateUnreadable):
        return PAGE_WORDS["not_available"]
    if isinstance(state, targets.Unreachable):
        return PAGE_WORDS["unreachable"]
    return PAGE_WORDS["on"]


def mac_row_name(scope: str) -> str:
    return CLOUD_GATE_REPOSITORY if scope == ".claude" else clean_label(scope)


def kept_count(claims: Sequence[MacClaim]) -> int:
    return sum(1 for claim in claims if claim.use is MacClaimUse.KEPT)


def place_mac_counts(mac: MacReading, rows: dict[str, RepositoryRow], names: Mapping[str, str]) -> MacHeading:
    """Put each confirmed claim in its repository row or in the heading."""
    by_row: dict[str, list[MacClaim]] = {}
    unattributed: list[MacClaim] = []
    show_free = mac.claims_readable
    missing_scope = False
    for claim in mac.claims:
        if isinstance(claim.scope, claim_state.RepositoryScope):
            name = mac_row_name(claim.scope.name)
            if name not in rows:
                unattributed.append(claim)
                if not name:
                    show_free = False
                    missing_scope = True
                continue
            by_row.setdefault(name, []).append(claim)
        else:
            unattributed.append(claim)
            show_free = False

    limits_by_row: dict[str, dict[str, int]] = {}
    rules_readable = mac.limits is not ReadingState.UNAVAILABLE
    limits: Mapping[str, int] = {} if mac.limits is ReadingState.UNAVAILABLE else mac.limits
    for scope, limit in limits.items():
        name = mac_row_name(scope)
        if name in rows:
            limits_by_row.setdefault(name, {})[scope] = limit

    for name, claims in by_row.items():
        row = rows[name]
        row.quiet = False
        row.mac.used = len(claims)
        row.mac.kept = kept_count(claims)
        row.mac.runs.extend(label for claim in claims
                            if claim.working_session and (label := clean_label(names.get(claim.working_session, ""))))
        first = claims[0]
        if show_free and mac.lanes_readable:
            limits = limits_by_row.get(name, {})
            if len(limits) <= 1:
                row.mac.limit = next(iter(limits.values()), 0)
                row.mac.policy = CellPolicy.CONFIGURED
        elif (show_free and isinstance(first.scope, claim_state.RepositoryScope)
                and not (limits_by_row.get(name, {}).keys() - {first.scope.name}) and len(claims) <= first.limit
                and all(claim.scope == first.scope and claim.limit == first.limit for claim in claims)):
            row.mac.limit = first.limit
            row.mac.policy = CellPolicy.CONFIGURED

    if show_free and rules_readable:
        for name, scopes in limits_by_row.items():
            if name not in by_row and len(scopes) == 1:
                limit = next(iter(scopes.values()))
                cell = rows[name].mac
                cell.used, cell.limit, cell.policy = 0, limit, CellPolicy.CONFIGURED
    off: frozenset[str] = frozenset()
    if mac.claims_readable and rules_readable:
        off = frozenset(rows.keys() - limits_by_row.keys() - by_row.keys())
    return MacHeading(len(unattributed), kept_count(unattributed),
                      "A Mac claim has no repository name that this page can show." if missing_scope else "", off)


def machine_facts_display(saved: machine_facts.SavedFacts | machine_facts.FactsUnread,
                          machine: machine_facts.Machine, now: float,
                          zone: tzinfo) -> tuple[str, machine_facts.Battery | None]:
    """Read the facts line and the battery shown under the machine heading."""
    if isinstance(saved, machine_facts.FactsUnread) or machine not in saved["machines"]:
        return PAGE_WORDS["facts_missing"], None
    if now - saved["written"] > machine_facts.STALE_SECONDS:
        sampled = datetime.fromtimestamp(saved["written"], zone).strftime("%H:%M")
        return PAGE_WORDS["facts_stale"].format(time=sampled), None
    facts = saved["machines"][machine]
    state = facts["state"]
    if state != "read" and state != "load_unreadable":
        return PAGE_WORDS["facts_" + state], None
    parts: list[str] = []
    link_ms = facts["link_ms"]
    if link_ms is not None:
        parts.append(PAGE_WORDS["facts_link"].format(ms="<1" if link_ms < 1 else f"{link_ms:.0f}"))
    load, cpus = facts["load"], facts["cpus"]
    parts.append(PAGE_WORDS["facts_load"].format(load=f"{load:.1f}", cpus=cpus)
                 if state == "read" and load is not None and cpus is not None else PAGE_WORDS["facts_load_unreadable"])
    battery = facts["battery"]
    if battery == "unreadable":
        parts.append(PAGE_WORDS["facts_battery_unreadable"])
    return " · ".join(parts), battery if isinstance(battery, dict) else None


def build_limits(reading: records.QueueRead, snapshots: target_availability.Snapshots,
                 waits: Sequence[VisibleWait], cloud_names: Mapping[wire.Owner, str],
                 names: Mapping[str, str], saved: Background, zone: tzinfo, *,
                 mac: MacReading | None = None,
                 facts: machine_facts.SavedFacts | machine_facts.FactsUnread = machine_facts.FactsUnread.VALUE,
                 cap_bytes: int | None = None, hana_gpu_running: bool = False,
                 settings: Mapping[str, Mapping[str, LaneSetting]] | None = None,
                 lane_read_at: float = 0.0, table_settings: LaneTableSettings | None = None) -> BuildLimits:
    explanation = reading.explanation
    occupancy = explanation.local_occupancy
    inputs = replace(explanation.decided_from,
        reservations=occupancy.reservations if occupancy is not None else (),
        verify_run_owners=occupancy.verify_run_owners if occupancy is not None else {})
    local_note = PAGE_WORDS["admission_restart"] if occupancy is None else ""
    policy = explanation.policy.repository_runs
    local = inputs.local_machine
    table = table_settings or LaneTableSettings()
    separate_hana = "hana-gpu" in table.switches
    settings = {machine: cells for machine, cells in (settings or {}).items()
                if machine != "natedev" or local == "natedev"}
    prefix = ("natedev" if policy.configured else local) + "."
    local_limits = {key.removeprefix(prefix): limit for key, limit in policy.by_machine_and_repository.items()
                    if key.startswith(prefix)}
    origins = saved.origins
    keys = saved.repository_keys if isinstance(saved.repository_keys, frozenset) else ()
    rows = {name: RepositoryRow(name) for key in keys if (name := short_name(key))}
    if table.switches:
        for quotas in table.quotas.values():
            for repository in quotas.keys() - {HANA_GPU_TESTS}:
                if repository not in rows:
                    rows[repository] = RepositoryRow(repository)
    local_waits: WaitGroups = {}
    hana_gpu_waits: WaitGroups = {}
    aws_hana_gpu_waits: WaitGroups = {}
    hana_target_waits: WaitGroups = {}
    cargo_waits: WaitGroups = {}
    separate_cargo = "cargo-aws" in table.switches
    if separate_cargo and "cargo-liner" in rows:
        cargo = rows["cargo-liner"].cargo_aws
        quota = table.quotas.get("cargo-aws", {}).get("cargo-liner")
        if quota is not None:
            cargo.limit = int(quota)
            cargo.policy = CellPolicy.CONFIGURED
        if isinstance(saved.cargo_claims, int):
            cargo.used = saved.cargo_claims
        elif saved.cargo_claims is ReadingState.UNAVAILABLE or saved.routes is ReadingState.UNAVAILABLE:
            cargo.note = PAGE_WORDS["not_available"]
    mac_waits: WaitGroups = {}
    mac_linux_waits: WaitGroups = {}
    aws_waits: WaitGroups = {}
    unplaced: WaitGroups = {}
    metric_waits: dict[str, WaitGroups] = {}
    gpu = explanation.policy.gpu_tests
    gpu_used: Counter[str] = Counter()
    mac_targets = {"mac"}
    if isinstance(snapshots, tuple):
        mac_targets.update(snapshot.target.name for snapshot in snapshots if snapshot.target.platform == "macos")

    def repository_row(word: str) -> str | RepositoryRowMatch:
        name = target_config.lane_repository_name(word)
        return name if name in rows else RepositoryRowMatch.UNMATCHED

    def remote_repository_row(word: str, folder: str) -> str | RepositoryRowMatch:
        # Older remote records can omit the repository word.
        return repository_row(word or short_name(origins.resolve("", folder)))

    def remote_wait(machine: str, name: str | RepositoryRowMatch, step: str, *, scaler: bool = False) -> WaitGroups:
        if machine == "mac-linux":
            return rows[name].mac_linux.waits if isinstance(name, str) else mac_linux_waits
        if machine == "cargo-aws" and separate_cargo:
            return rows["cargo-liner"].cargo_aws.waits if "cargo-liner" in rows else cargo_waits
        if machine == "hana-gpu" and step in records.TEST_BINARY_STEPS:
            return aws_hana_gpu_waits
        if machine == "hana-gpu" and separate_hana:
            return rows[name].hana_gpu.waits if isinstance(name, str) else hana_target_waits
        if scaler or machine == "hana-gpu" or machine in saved.aws_targets:
            return rows[name].aws.waits if isinstance(name, str) else aws_waits
        return unplaced

    gpu_claims = saved.hana_gpu.claims if isinstance(saved.hana_gpu, HanaGpuCapacity) else ReadingState.OMITTED
    aws_hana_gpu = Cell(limit=0, used=0, policy=CellPolicy.CONFIGURED) if isinstance(saved.routes, RoutesRead) else None
    if isinstance(saved.hana_gpu, HanaGpuCapacity):
        aws_hana_gpu = Cell(limit=target_config.lane_count(saved.hana_gpu.limit),
                            used=gpu_claims.gpu_tests if isinstance(gpu_claims, HanaGpuClaims) else None,
                            policy=CellPolicy.CONFIGURED,
                            parent_lane_closed=saved.hana_gpu.parent_lane_closed)
    elif hana_gpu_running or "hana-gpu" in saved.aws_targets:
        aws_hana_gpu = Cell()
    if separate_hana and "hana" in rows and isinstance(gpu_claims, HanaGpuClaims):
        rows["hana"].hana_gpu.used = gpu_claims.total - gpu_claims.gpu_tests

    def lane_key(word: str) -> str:
        return target_config.lane_repository_name(word) if policy.configured else word

    row_lanes = rows.keys() & local_limits.keys()
    admitted_lanes: dict[str, set[str]] = {}
    for word, owners in reserved_repository_runs(inputs, policy).items():
        key = lane_key(word)
        if key in local_limits:
            for owner in owners:
                admitted_lanes.setdefault(owner, set()).add(key)

    run_labels: dict[str, tuple[str, str]] = {}
    gpu_owners: set[str] = set()
    for reservation in inputs.reservations:
        owner = repository_run_owner(reservation)
        waiter = reservation.get("queue_waiter")
        word = gpu_test_repository(reservation)
        key = lane_key(word)
        if key in local_limits and reservation["step"] in records.REPOSITORY_GATE_STEPS:
            # A lane counts its gate steps.
            admitted_lanes.setdefault(owner, set()).add(key)
        if gpu_test_reservation(reservation, gpu):
            count_key = gpu.count_key(word)
            gpu_used[count_key] += 1
            if target_config.lane_repository_name(word) == "hana":
                gpu_owners.add(owner)
        recorded_unit = reservation.get("unit", "") or (waiter.get("unit", "") if waiter is not None else "")
        session = waiter.get("session_id", "") if waiter is not None else reservation.get("session_id", "")
        session_name = waiter.get("session_name", "") if waiter is not None else reservation.get("session_name", "")
        _ = run_labels.setdefault(owner, (clean_label(recorded_unit, names.get(session, ""), session_name), recorded_unit))

    verify_owners = {owner for owners in inputs.verify_run_owners.values() for owner in owners}
    row_lane_owners: dict[str, set[str]] = {}
    for owner, lanes in admitted_lanes.items():
        if len(lanes) == 1 and (name := next(iter(lanes))) in row_lanes:
            row_lane_owners.setdefault(name, set()).add(owner)
    row_owners = {owner for owners in row_lane_owners.values() for owner in owners}
    unattributed_owners = (run_labels.keys() | verify_owners) - row_owners - gpu_owners

    shared_gate_rows = {CLOUD_GATE_REPOSITORY} & rows.keys()
    policy_wait_indices: dict[str, int] = {}
    waiting_words = {(waiter["pid"], waiter["since"]): word for _, waiter in reading.ordered
                     if (word := waiter.get("repository_name", ""))}

    def record_wait(destination: WaitGroups, reason: records.WaitingStepReason | wire.CloudSlotWait, name: str) -> None:
        # Keep each policy group separate without publishing private keys.
        policy_index = (policy_wait_indices.setdefault(reason.repository, len(policy_wait_indices) + 1)
                        if isinstance(reason, records.RunLimitWait) else 0)
        add_wait(destination, wait_words(reason), name, policy_index=policy_index)

    for visible in waits:
        entry = visible.source
        if isinstance(entry, wire.CloudRow):
            if isinstance(entry.wait, wire.CloudSlotWait):
                name = remote_repository_row("", entry.identity.folder)
                if isinstance(name, str):
                    shared_gate_rows.add(name)
                    destination = rows[name].aws.waits
                else:
                    destination = metric_waits.setdefault("cloud", {})
                record_wait(destination, entry.wait, visible.name)
            continue
        step = entry.step
        pinned = step.route.target if isinstance(step.route, target_config.PinnedTarget) else (
            step.placement_targets[0] if len(step.placement_targets) == 1 else local)
        reason = waiting_cause(step)
        word = waiting_words.get((step.pid, step.since), step.project)
        scaler_targets = {candidate.destination.target for candidate in step.placement_candidates
                          if candidate.destination.provider == "scaler"
                          and not isinstance(candidate.eligibility, placement.FixedExclusion)}
        machine = reason.machine if isinstance(reason, records.RunLimitWait) else pinned
        lane_word = reason.repository if isinstance(reason, records.RunLimitWait) else word
        name = (remote_repository_row(lane_word, step.folder) if scaler_targets or machine != local
                else RepositoryRowMatch.UNMATCHED)
        if scaler_targets and isinstance(name, str):
            shared_gate_rows.add(name)
        if (machine in mac_targets or (not isinstance(reason, records.RunLimitWait)
                                       and isinstance(step.route, target_config.MacOnly))):
            scope = reason.repository if isinstance(reason, records.RunLimitWait) else origins.mac_scopes.get(step.folder, "")
            mac_name = repository_row(mac_row_name(scope)) if scope else name
            destination = rows[mac_name].mac.waits if isinstance(mac_name, str) else mac_waits
        elif machine != local:
            destination = remote_wait(machine, name, step.step, scaler=machine in scaler_targets)
        elif isinstance(reason, records.RunLimitWait):
            key = lane_key(reason.repository)
            destination = rows[key].natedev.waits if key in row_lanes else local_waits
        elif isinstance(reason, records.GpuSlotWait):
            gpu_word = word or (next(iter(gpu.repositories)) if len(gpu.repositories) == 1 else "")
            destination = hana_gpu_waits if target_config.lane_repository_name(gpu_word) == "hana" else local_waits
        elif (key := lane_key(word)) in row_lanes and (
                step.step in records.REPOSITORY_GATE_STEPS or not isinstance(step.verify, records.NotVerifyCall)):
            destination = rows[key].natedev.waits
        elif isinstance(reason, (records.BuildSpaceLow, records.BuildSpaceUnreadable)):
            destination = metric_waits.setdefault("disk", {})
        elif isinstance(reason, (records.NeedsMemory, records.MemoryPressure, records.PressureUnavailable)):
            destination = metric_waits.setdefault("memory", {})
        else:
            destination = local_waits
        record_wait(destination, reason, visible.name)

    cloud_gate_disabled = isinstance(saved.cloud_slots, CloudGateDisabled)
    match saved.cloud_slots:
        case CloudGateDisabled():
            cloud_slots = 0
        case ReadingState() as state:
            cloud_slots = state
        case lane:
            cloud_slots = target_config.lane_count(lane)
    cloud_used = cloud_waiting = aws_unattributed = 0

    def record_cloud_run(name: str, label: str) -> None:
        shared_gate_rows.add(name)
        cell = rows[name].aws
        if name == "hana" and aws_hana_gpu is None and isinstance(saved.routes, ReadingState):
            return
        cell.policy = CellPolicy.SHARED
        cell.other_used += 1
        if label:
            cell.other.append(label)
        cell.note = PAGE_WORDS["uses_cloud"]

    scaler_executions: set[str] = set()
    for entry in explanation.running:
        step = entry.step
        if not running_scaler_target(step):
            continue
        execution = records.execution_group(step, entry.owner)
        if execution in scaler_executions:
            continue
        scaler_executions.add(execution)
        if isinstance(name := remote_repository_row(step.project, step.folder), str):
            record_cloud_run(name, clean_label(names.get(step.session_id, ""), step.unit, step.session_name, name))
        else:
            aws_unattributed += 1
    if isinstance(reading, wire.CloudQueueRead):
        if not cloud_gate_disabled:
            cloud_slots = reading.cloud_slots
        for cloud in reading.cloud:
            name = remote_repository_row("", cloud.identity.folder)
            if isinstance(name, str):
                shared_gate_rows.add(name)
            if isinstance(cloud.wait, wire.CloudSlotWait):
                if isinstance(cloud.wait.state, ReservedCloudSlot):
                    cloud_used += 1
                    cloud_waiting += 1
                continue
            cloud_used += 1
            if isinstance(name, str):
                record_cloud_run(name, clean_label(cloud_names.get(cloud.owner, ""), cloud.identity.unit, name))
            else:
                aws_unattributed += 1
        # The service count also holds runs on a scaler target, which have no cloud row.
        cloud_used = max(cloud_used, reading.cloud_slots_used)
    cloud_used = max(cloud_used, len(scaler_executions))

    shared: list[Metric] = []
    for name, row in rows.items():
        owners = row_lane_owners.get(name, set[str]())
        cell = row.natedev
        if name in row_lanes:
            cell.limit = local_limits[name]
            cell.policy = CellPolicy.CONFIGURED
        if name in row_lanes:
            cell.used = len(owners) if occupancy is not None else None
        cell.verify_used = len(owners & verify_owners)
        for owner in sorted(owners):
            label, recorded_unit = run_labels.get(owner, ("", ""))
            if (cell.limit is not None and len(owners) - cell.limit > len(cell.merge_above)
                    and recorded_unit and recorded_unit == policy.exempt_unit):
                cell.merge_above.append(label)
            elif label:
                cell.runs.append(label)
    hana_gpu_keys = {gpu.count_key(key) for key in gpu.repositories
                     if target_config.lane_repository_name(key) == "hana"}
    natedev_hana_gpu: Metric | AbsentHanaGpuReading = HANA_GPU_READING_ABSENT
    for count_key in sorted({gpu.count_key(word) for word in gpu.repositories}):
        limit = gpu.limit(count_key)
        used = gpu_used[count_key] if occupancy is not None else None
        if count_key in hana_gpu_keys:
            natedev_hana_gpu = Metric("gpu", used, limit, waits=hana_gpu_waits)
        else:
            shared.append(Metric("gpu", used, limit))
    if hana_gpu_waits and natedev_hana_gpu is HANA_GPU_READING_ABSENT:
        natedev_hana_gpu = Metric("gpu", None, None, waits=hana_gpu_waits)
    if isinstance(natedev_hana_gpu, Metric) and "hana" in rows:
        rows["hana"].natedev.gpu = natedev_hana_gpu

    for name, item in rows.items():
        if cloud_gate_disabled and name in shared_gate_rows:
            item.aws.parent_lane_closed = True
        if (isinstance(saved.routes, RoutesRead) and name not in shared_gate_rows
                and item.aws.policy is CellPolicy.UNRESOLVED and not item.aws.waits):
            item.aws.limit = 0
        for cell in (item.natedev, item.mac, item.aws):
            if cell.policy is CellPolicy.SHARED:
                cell.runs.extend(cell.other)
                if cell is item.natedev and cell.used is not None:
                    cell.used += cell.other_used
                else:
                    cell.used = cell.other_used
                cell.other.clear()
                cell.other_used = 0
            if cell.used or cell.limit not in (0, None) or cell.waits or cell.runs or cell.other_used or cell.gpu:
                item.quiet = False
        if item.mac_linux.waits or item.hana_gpu.waits or item.hana_gpu.used or item.cargo_aws.waits or item.cargo_aws.used:
            item.quiet = False
        if local_note:
            item.natedev.used = None
            item.natedev.note = local_note

    if aws_hana_gpu_waits:
        if aws_hana_gpu is None:
            aws_hana_gpu = Cell()
        aws_hana_gpu.waits = aws_hana_gpu_waits
    mac_heading = place_mac_counts(mac, rows, names) if mac is not None else MacHeading()
    room = explanation.room
    memory_used = room.cap_use / records.GIB if isinstance(room, records.MemoryRoom) else None
    memory_cap = cap_bytes / records.GIB if cap_bytes is not None else None
    limits = [Metric("memory", memory_used, memory_cap, "GiB", waits=metric_waits.get("memory", {}),
                     unreadable=isinstance(room, records.ReadingUnavailable))]
    disk = inputs.build_space
    disk_waits = metric_waits.get("disk", {})
    if isinstance(disk, records.BuildSpaceLow):
        limits.append(Metric("disk", disk.free_gib, disk.floor_gib, "GiB", "minimum", disk_waits))
    elif disk_waits:
        limits.append(Metric("disk", None, None, waits=disk_waits))
    aws_active = cloud_used or hana_gpu_running or (isinstance(gpu_claims, HanaGpuClaims) and gpu_claims.total)
    aws_state = (PAGE_WORDS["in_use"] if aws_active else
                 PAGE_WORDS["not_available"] if saved.routes is ReadingState.UNAVAILABLE else "")
    cloud = Metric("cloud", cloud_used if not isinstance(cloud_slots, ReadingState) else None,
                   cloud_slots if isinstance(cloud_slots, int) else None,
                   waits=metric_waits.get("cloud", {}),
                   unreadable=cloud_slots is ReadingState.UNAVAILABLE, reserved_waiting=cloud_waiting)
    first_rows = {CLOUD_GATE_REPOSITORY: 0, "hana": 1}

    local_facts, local_battery = machine_facts_display(facts, "natedev", explanation.now, zone)
    mac_facts, mac_battery = machine_facts_display(facts, "mac", explanation.now, zone)
    aws_facts, aws_battery = machine_facts_display(facts, "aws", explanation.now, zone)
    guest_counts: Counter[str] = Counter()
    guest_unattributed = 0
    for step in reading.view.running:
        if step.assignment_target == "mac-linux":
            word = step.project or (CLOUD_GATE_REPOSITORY if not step.folder else "")
            name = remote_repository_row(word, step.folder)
            if isinstance(name, str):
                guest_counts[name] += 1
            else:
                guest_unattributed += 1
    for name, count in guest_counts.items():
        rows[name].mac_linux.used = count
        rows[name].quiet = False
    guest_shared: tuple[Metric, ...] = ()
    if isinstance(saved.guest_lanes, int):
        if CLOUD_GATE_REPOSITORY in rows:
            guest = rows[CLOUD_GATE_REPOSITORY].mac_linux
            guest.limit = saved.guest_lanes
            guest.used = guest_counts[CLOUD_GATE_REPOSITORY]
            guest.policy = CellPolicy.CONFIGURED
        else:
            guest_shared = (Metric(PAGE_WORDS["repository_run_limit"], None, saved.guest_lanes),)
    show_mac_linux = (bool(guest_counts) or guest_unattributed or isinstance(saved.guest_lanes, int) or bool(mac_linux_waits)
                      or any(item.mac_linux.waits for item in rows.values()))
    return BuildLimits(MachineLimits(local_state(snapshots, local, bool(inputs.reservations), zone),
                                    (*limits, *shared), local_waits, len(unattributed_owners), local_note, local_facts,
                                    battery=local_battery),
                       MachineLimits(mac_state(snapshots, zone), (), mac_waits, mac_heading.unattributed,
                                     mac_heading.note, mac_facts, unattributed_kept=mac_heading.kept,
                                     battery=mac_battery, off_repositories=mac_heading.off_repositories),
                       MachineLimits(aws_state, (cloud, saved.aws_money), aws_waits, aws_unattributed, facts=aws_facts,
                                     battery=aws_battery),
                       tuple(sorted(rows.values(), key=lambda item: (first_rows.get(item.name, len(first_rows)),
                                                                     item.name.casefold(), item.name))),
                       saved.repository_keys is ReadingState.UNAVAILABLE, unplaced,
                       mac_linux=MachineLimits("", guest_shared, mac_linux_waits, guest_unattributed)
                           if show_mac_linux else None,
                       hana_gpu=MachineLimits("", (), hana_target_waits) if separate_hana else None,
                       cargo_aws=MachineLimits("", (), cargo_waits) if separate_cargo else None,
                       lane_settings=settings, lane_read_at=lane_read_at, aws_hana_gpu=aws_hana_gpu,
                       natedev_hana_gpu=natedev_hana_gpu,
                       shared_aws_gate_repositories=frozenset(shared_gate_rows),
                       target_switches=table.switches, stored_lane_quotas=table.quotas)
