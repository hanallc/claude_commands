"""Compare running systems with main and cache the last rebuild result."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import json
import os
import re
import stat
import sys
import syslog
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from pathlib import Path
from threading import Lock
from typing import Protocol, TextIO, cast
from urllib.parse import quote
from uuid import uuid4

from scripts.lib import atomic_file, conf_reads
from scripts.rebuild import need

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config/statusline.conf"
MACHINES = ("natedev", "mac")
CHANGE_LIMIT = 5
SHORT_REASON_LIMIT = 60
CHANGES_NOT_READ = "Changes not read yet"
REASON_NOT_READ = "reason not read"


def rebuild_names(machines: Iterable[str], reasons: Mapping[str, str] | None = None) -> str:
    """Name each waiting machine and show its short reason when supplied."""
    waiting = set(machines)
    labels: list[str] = []
    for machine in MACHINES:
        if machine not in waiting:
            continue
        label = f"rebuild {machine}"
        reason = (reasons.get(machine) or REASON_NOT_READ) if reasons is not None else ""
        labels.append(f"{label}: {reason}" if reason else label)
    return ", ".join(labels)


def short_reason(reason: str, more: int = 0) -> str:
    """Fit a reason and its remaining count in the status line."""
    words = " ".join("".join(char for char in reason if char.isprintable() or char.isspace()).split())
    suffix = f" +{more}" if more > 0 else ""
    limit = SHORT_REASON_LIMIT - len(suffix)
    if len(words) > limit:
        words = words[:limit - 1].rstrip() + "…"
    return words + suffix


@dataclass(frozen=True)
class RebuildSettings:
    """The configured source, machines, refresh interval, and evaluation time limit."""

    repo: Path
    ref: str
    natedev: str
    mac: str
    ssh: str
    interval: int
    eval_timeout: int
    eval_retry_seconds: int

    @classmethod
    def read(cls, path: Path) -> RebuildSettings:
        values = config_values(path)
        settings = cls(Path(values["rebuild.repo"]), values["rebuild.ref"],
                       values["rebuild.natedev"], values["rebuild.mac"],
                       values["rebuild.ssh"], int(values["rebuild.interval"]), int(values["rebuild.eval_timeout"]),
                       int(values["rebuild.eval_retry_seconds"]))
        if (not settings.repo.is_absolute() or settings.interval <= 0
                or settings.eval_timeout <= 0 or settings.eval_retry_seconds <= 0):
            raise ValueError("Invalid rebuild settings")
        if not all((settings.ref, settings.natedev, settings.mac, settings.ssh)):
            raise ValueError("Empty rebuild settings")
        return settings


class CommandRunner(Protocol):
    """Read a command's output within its time limit."""

    def __call__(self, command: list[str], *, timeout: int = 30) -> str: ...


command_output = need.command_output
system_path = need.system_path


@dataclass(frozen=True)
class NoExpectedSystems:
    """No evaluation result exists for reuse."""


@dataclass(frozen=True)
class ExpectedSystems:
    """The expected system paths from one commit and evaluation source."""

    commit: str
    source: tuple[str, ...]
    natedev: str
    mac: str

    def path_for(self, machine: str) -> str:
        return self.mac if machine == "mac" else self.natedev

    def details(self) -> str:
        return json.dumps({"commit": self.commit, "source": self.source,
                           "natedev": self.natedev, "mac": self.mac})


@dataclass(frozen=True)
class IncompleteExpectedSystems:
    """The configured revision when one or more cached evaluations are invalid."""

    commit: str
    source: tuple[str, ...]

    def details(self) -> str:
        return json.dumps({"commit": self.commit, "source": self.source})


@dataclass(frozen=True)
class NoEvaluationFailure:
    """No failed evaluation requires a retry delay."""


@dataclass(frozen=True)
class EvaluationFailure:
    """The failed evaluation and the machines that succeeded for the same source."""

    commit: str
    source: tuple[str, ...]
    failed_at: float
    evaluated_machines: tuple[str, ...] = ()

    def details(self) -> str:
        return json.dumps({"commit": self.commit, "source": self.source, "failed_at": self.failed_at,
                           "evaluated_machines": self.evaluated_machines})


class RunningProbeOutcome(Enum):
    """Say whether the probe ran and returned a running system path."""

    SUCCEEDED = True
    FAILED = False
    DID_NOT_RUN = None

    @classmethod
    def decode(cls, value: object) -> RunningProbeOutcome:
        if value is True:
            return cls.SUCCEEDED
        if value is False:
            return cls.FAILED
        return cls.DID_NOT_RUN


@dataclass(frozen=True)
class RunningSystemProbes:
    """Keep one probe outcome for each machine."""

    natedev: RunningProbeOutcome
    mac: RunningProbeOutcome

    def __init__(self, natedev: RunningProbeOutcome | bool = RunningProbeOutcome.DID_NOT_RUN,
                 mac: RunningProbeOutcome | bool = RunningProbeOutcome.DID_NOT_RUN) -> None:
        object.__setattr__(self, "natedev", RunningProbeOutcome.decode(natedev) if isinstance(natedev, bool) else natedev)
        object.__setattr__(self, "mac", RunningProbeOutcome.decode(mac) if isinstance(mac, bool) else mac)

    def outcome(self, machine: str) -> RunningProbeOutcome:
        return {"natedev": self.natedev, "mac": self.mac}.get(machine, RunningProbeOutcome.DID_NOT_RUN)

    def succeeded(self, machine: str) -> bool:
        return self.outcome(machine) is RunningProbeOutcome.SUCCEEDED

    def details(self) -> dict[str, bool | None]:
        return {machine: self.outcome(machine).value for machine in MACHINES}

    @classmethod
    def from_attempted_probes(cls, observations: Mapping[str, ConfirmedRunningSystem]) -> RunningSystemProbes:
        return cls("natedev" in observations, "mac" in observations)

    @classmethod
    def decode(cls, value: object) -> RunningSystemProbes:
        if not isinstance(value, dict):
            return cls()
        fields = cast(dict[str, object], value)
        return cls(RunningProbeOutcome.decode(fields.get("natedev")), RunningProbeOutcome.decode(fields.get("mac")))


def _timestamp(value: object) -> float | None:
    if type(value) in (int, float):
        number = cast(int | float, value)
        if 0 <= number < float("inf"):
            return number
    return None


@dataclass(frozen=True)
class EvaluatedSystemPath:
    """The last expected path and the revision that produced it."""

    path: str
    evaluated_at: float
    revision: str

    def details(self) -> dict[str, str | float]:
        return {"path": self.path, "evaluated_at": self.evaluated_at, "revision": self.revision}

    @classmethod
    def decode(cls, value: object) -> EvaluatedSystemPath | None:
        if not isinstance(value, dict):
            return None
        fields = cast(dict[str, object], value)
        path, revision = fields.get("path"), fields.get("revision")
        at = _timestamp(fields.get("evaluated_at"))
        if (not isinstance(path, str) or not system_path(path) or at is None
                or not isinstance(revision, str) or not REVISION.fullmatch(revision)):
            return None
        return cls(path, at, revision)


@dataclass(frozen=True)
class ConfirmedRunningSystem:
    """The running system path from the last successful probe."""

    path: str
    observed_at: float

    @classmethod
    def decode(cls, value: object) -> ConfirmedRunningSystem | None:
        if not isinstance(value, dict):
            return None
        fields = cast(dict[str, object], value)
        path, at = fields.get("path"), _timestamp(fields.get("observed_at"))
        if not isinstance(path, str) or not system_path(path) or at is None:
            return None
        return cls(path, at)


@dataclass(frozen=True)
class RebuildComparison:
    """Keep the status text and the running systems that answered."""

    row: str
    probes: RunningSystemProbes
    observations: dict[str, ConfirmedRunningSystem]

    @property
    def running_paths(self) -> dict[str, str]:
        return {machine: observed.path for machine, observed in self.observations.items()}


def _report_comparison_failure(message: str) -> None:
    print(message, file=sys.stderr)


def _probe_running_systems(settings: RebuildSettings, run: Callable[[list[str]], str],
                           clock: Callable[[], float],
                           report_failure: Callable[[str], None]) -> dict[str, ConfirmedRunningSystem]:
    observations: dict[str, ConfirmedRunningSystem] = {}
    for machine, command in (
        ("natedev", ["realpath", "/run/current-system"]),
        ("mac", ["ssh", "-o", "BatchMode=yes", settings.ssh, "realpath /run/current-system"]),
    ):
        try:
            running = run(command)
        except (OSError, ValueError):
            running = ""
        if system_path(running):
            observations[machine] = ConfirmedRunningSystem(running, clock())
        else:
            report_failure(f"rebuild comparison: {machine}: The running system probe failed.")
    return observations


def compare(settings: RebuildSettings, expected: ExpectedSystems | NoExpectedSystems,
            run: Callable[[list[str]], str] = command_output, *,
            clock: Callable[[], float] = time.time) -> RebuildComparison:
    """Compare running systems and retain failed probes as unavailable."""
    observations = _probe_running_systems(settings, run, clock, _report_comparison_failure)
    probes = RunningSystemProbes.from_attempted_probes(observations)
    paths = {machine: EvaluatedSystemPath(path, 0, expected.commit) for machine in MACHINES
             if isinstance(expected, ExpectedSystems) and system_path(path := expected.path_for(machine))}
    answer = RebuildAnswer((), False, expected, probes=probes, evaluated_system_paths=paths,
                           running_paths={machine: observed.path for machine, observed in observations.items()})
    return RebuildComparison(_project_comparison(answer).row(), probes, observations)


def row(settings: RebuildSettings, expected: ExpectedSystems | NoExpectedSystems,
        run: Callable[[list[str]], str] = command_output) -> str:
    """Return the existing status text for the current system comparison."""
    return compare(settings, expected, run).row


type OpenRebuildNeeds = tuple[need.MachineNeeds, ...]


@dataclass(frozen=True)
class RebuildNeedsNotRead:
    """The open rebuild records have not been read."""

    def __iter__(self) -> Iterator[need.MachineNeeds]:
        return iter(())


@dataclass(frozen=True)
class RebuildNeedsUnavailable:
    """The folder read failed before it could return requests."""

    reason: str

    def __iter__(self) -> Iterator[need.MachineNeeds]:
        return iter(())


@dataclass(frozen=True)
class PartialRebuildNeeds:
    """The readable requests from a folder with one or more damaged records."""

    reason: str
    summaries: OpenRebuildNeeds

    def __iter__(self) -> Iterator[need.MachineNeeds]:
        return iter(self.summaries)


type RebuildNeedsRead = OpenRebuildNeeds | RebuildNeedsNotRead | RebuildNeedsUnavailable | PartialRebuildNeeds


@dataclass(frozen=True)
class ChangesNotLoaded:
    """The answer came from a caller without a cache snapshot."""


@dataclass(frozen=True)
class RebuildAnswer:
    """The known rebuild machines and whether the cache needs a refresh.

    `compared` holds the machines whose running system differs from main;
    `needs` holds the open rebuild records or the reason they are unavailable.
    `probes` records the outcome of each machine's latest probe.
    `confirmed_systems` and `evaluated_system_paths` retain each machine’s last successful reads.
    `comparison_cache_stale` records expiry or a newer configuration.
    """

    machines: tuple[str, ...]
    refresh_due: bool
    expected: ExpectedSystems | IncompleteExpectedSystems | NoExpectedSystems = NoExpectedSystems()
    failure: EvaluationFailure | NoEvaluationFailure = NoEvaluationFailure()
    compared: tuple[str, ...] = ()
    needs: RebuildNeedsRead = RebuildNeedsNotRead()
    probes: RunningSystemProbes = RunningSystemProbes()
    running_paths: dict[str, str] = field(default_factory=dict)
    comparison_deadline: int = 0
    configured_subject: str = ""
    confirmed_systems: dict[str, ConfirmedRunningSystem] = field(default_factory=dict)
    evaluated_system_paths: dict[str, EvaluatedSystemPath] = field(default_factory=dict)
    unreadable_comparisons: frozenset[str] = frozenset()
    saved_running_paths: dict[str, str] = field(default_factory=dict)
    unavailable_observed_needs: frozenset[str] = frozenset()
    comparison_cache_stale: bool = False
    recorded_changes: dict[str, CachedChanges] | ChangesNotLoaded = field(default=ChangesNotLoaded(), compare=False)

    def row(self) -> str:
        return rebuild_names(self.machines)

    def configured_revision(self) -> str:
        if not isinstance(self.expected, NoExpectedSystems):
            return self.expected.commit
        return self.failure.commit if isinstance(self.failure, EvaluationFailure) else ""

    def current_expected_path(self, machine: str) -> str:
        revision = self.configured_revision()
        path = self.evaluated_system_paths.get(machine)
        return path.path if revision and path is not None and path.revision == revision else ""


class ComparisonEvidence(Enum):
    CURRENT = "current"
    SAVED = "saved"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class MachineRebuildNeed:
    needed: bool
    evidence: ComparisonEvidence


def machine_rebuild_need(answer: RebuildAnswer, machine: str, *, observed_need: bool = False) -> MachineRebuildNeed:
    """Clear a need only when a successful probe matches the current expected path."""
    if machine in answer.unreadable_comparisons:
        return MachineRebuildNeed(False, ComparisonEvidence.UNKNOWN)
    expected = answer.current_expected_path(machine)
    probed_path = answer.running_paths.get(machine, "") if answer.probes.succeeded(machine) else ""
    observation_unavailable = machine in answer.unavailable_observed_needs
    if expected and probed_path == expected:
        evidence = ComparisonEvidence.UNKNOWN if observation_unavailable else ComparisonEvidence.CURRENT
        return MachineRebuildNeed(False, evidence)

    confirmed = answer.confirmed_systems.get(machine)
    running = probed_path or (confirmed.path if confirmed is not None else answer.saved_running_paths.get(machine, ""))
    kept = observed_need or machine in answer.compared
    if not expected or not running:
        return MachineRebuildNeed(kept, ComparisonEvidence.UNKNOWN)
    evidence = ComparisonEvidence.CURRENT if probed_path else ComparisonEvidence.SAVED
    return MachineRebuildNeed(kept or running != expected,
                              ComparisonEvidence.UNKNOWN if observation_unavailable else evidence)


def config_values(path: Path) -> Mapping[str, str]:
    values: dict[str, str] = {}
    contents = conf_reads.read_text(path)
    for line in contents.splitlines():
        key, sep, value = line.partition("#")[0].partition("=")
        if sep:
            values[key.strip()] = value.strip()
    return conf_reads.trace_values(path, contents, values)


def cache_path(config: Path) -> Path:
    configured = config_values(config)["rebuild.cache"]
    try:
        path = Path(configured).expanduser()
    except RuntimeError as error:
        raise ValueError(f"Cannot expand the rebuild cache path {configured!r}.") from error
    if not path.is_absolute():
        raise ValueError(f"The rebuild cache path must be absolute: {configured!r}")
    if path.name in ("", ".."):
        raise ValueError(f"The rebuild cache path must name a file: {configured!r}")
    return path


def _resolve_cache(cache: Path, watch: need.SourceWatch | None = None) -> Path:
    if watch is not None:
        watch.watch(cache)
    try:
        target = cache.resolve()
    except RuntimeError as error:
        raise ValueError(f"Cannot resolve the rebuild cache path: {cache}") from error
    if not target.name or target.is_symlink():
        raise ValueError(f"Cannot resolve a rebuild cache file: {cache}")
    return target


@dataclass(frozen=True)
class Change:
    """One /etc/nixos commit that a machine's next rebuild applies.

    `session` is the local session that wrote it, from the commit's Claude-Session
    line; it is empty when that line is absent or names no known transcript.
    """

    commit: str
    at: str
    reason: str
    session: str


@dataclass(frozen=True)
class ComparedChanges:
    """The cached changes for one running system and configured revision."""

    running_path: str
    active_revision: str
    configured_revision: str
    commits: tuple[Change, ...]
    paths: tuple[str, ...] = ()
    paths_between_revisions: bool = False
    legacy_commits: dict[str, str] = field(default_factory=dict)


def commits_with_subjects(changes: ComparedChanges | None) -> tuple[Change, ...]:
    """Keep cached commits with displayable subjects."""
    return tuple(change for change in changes.commits if change.reason.strip()) if changes else ()


def more_changes(total: int) -> str:
    """Label the changes beyond the page limit."""
    return f"+{total - CHANGE_LIMIT} more" if total > CHANGE_LIMIT else ""


def comparison_reason(changes: ComparedChanges | None, *, configured_subject: str = "", compact: bool = False) -> str:
    """Name pending subjects or changed paths."""
    subjects = tuple(change.reason for change in commits_with_subjects(changes))
    entries = subjects or (changes.paths if changes else ())
    if not entries:
        if changes is not None and changes.paths_between_revisions:
            if changes.active_revision.endswith("-dirty"):
                return "The running build has local changes."
            return "The two revisions have the same files."
        reason = f"{CHANGES_NOT_READ} · {configured_subject}" if configured_subject else CHANGES_NOT_READ
        return short_reason(reason) if compact else reason
    prefix = ""
    if not subjects:
        compared_paths = changes is not None and changes.paths_between_revisions
        prefix = ("Files changed between revisions: " if compared_paths
                  else "Files changed in the configured commit: ")
    if compact:
        return short_reason(prefix + entries[0], len(entries) - 1)
    shown = entries[:CHANGE_LIMIT]
    more = more_changes(len(entries))
    return prefix + " · ".join((*shown, more) if more else shown)


@dataclass(frozen=True)
class RebuildChangesDisplay:
    """The commits and remaining count for a rebuild page."""

    commits: tuple[Change, ...] = ()
    more: str = ""
    fallback: str = ""

    def text(self) -> str:
        if not self.commits:
            return self.fallback
        subjects = tuple(commit.reason for commit in self.commits)
        return " · ".join((*subjects, self.more) if self.more else subjects)


def changes_for_display(answer: RebuildAnswer, machine: str, changes: ComparedChanges | None,
                        records: tuple[need.NeedRecord, ...]) -> RebuildChangesDisplay:
    """Show cached subjects for commits without a filed reason."""
    legacy_commits = changes.legacy_commits if changes else {}
    filed = {legacy_commits.get(record["nixos_commit"], record["nixos_commit"])
             for record in records if record["reason"].strip()}
    subjects = commits_with_subjects(changes)
    commits = tuple(change for change in subjects if change.commit not in filed)
    if commits:
        return RebuildChangesDisplay(commits[:CHANGE_LIMIT], more_changes(len(commits)))
    if not subjects and (not records or (machine in answer.compared and any(
            not record["reason"].strip() for record in records))):
        subject = answer.configured_subject if answer.configured_revision() not in filed else ""
        return RebuildChangesDisplay(fallback=comparison_reason(changes, configured_subject=subject))
    return RebuildChangesDisplay()


type CachedChanges = ComparedChanges | tuple[Change, ...]


BRIDGE = re.compile(r"https://claude\.ai/code/(session_[0-9A-Za-z]+)")
REVISION = need.REVISION


def changes_path(cache: Path) -> Path:
    return cache.with_name(cache.name + "-changes.json")


def sessions_path(cache: Path) -> Path:
    return cache.with_name(cache.name + "-sessions.json")


def transcript_session(bridge: str, run: CommandRunner) -> str:
    """Find the local session whose transcript records the Remote Control session `bridge`."""
    from scripts.message import session_records

    roots = sorted({path.resolve() for path in (folder / "projects" for folder in session_records.config_dirs())
                    if path.is_dir()})
    if not roots:
        return ""
    marker = f'"type":"remote_session_change","url":"https://claude.ai/code/{bridge}"'
    found = run(["rg", "--no-ignore", "--files-with-matches", "--fixed-strings", "--glob", "*.jsonl", marker,
                 *map(str, roots)], timeout=120)
    # A subagent transcript sits one folder deeper; only a session transcript names the session.
    sessions = sorted(Path(line).stem for line in found.splitlines() if Path(line).parent.parent in roots)
    return sessions[0] if sessions else ""


def machine_changes(settings: RebuildSettings, system: need.ActiveSystem, known: dict[str, str],
                    run: CommandRunner, git_output: Callable[[list[str]], str | None], *,
                    configured: str, compared: bool = False) -> ComparedChanges:
    """List pending commits or changed paths."""
    commit = system.revision.removesuffix("-dirty")
    git = ["git", "-C", str(settings.repo)]
    listing = None
    if commit == configured and configured:
        return ComparedChanges(system.path, system.revision, configured, (), paths_between_revisions=True)
    if commit:
        listing = git_output([*git, "log",
                              "--format=%H%x1f%aI%x1f%s%x1f%(trailers:key=Claude-Session,valueonly,separator=%x20)",
                              f"{commit}..{configured or settings.ref}"])
        if listing == "" and configured:
            names = git_output([*git, "diff", "--no-ext-diff", "--name-only", "-z", commit, configured, "--"])
            if names is not None:
                paths = tuple(name for name in names.split("\0") if name)
                return ComparedChanges(system.path, system.revision, configured, (), paths, paths_between_revisions=True)
            listing = None
    if listing is None and configured and (compared or commit):
        names = git_output([*git, "show", "--format=", "--diff-merges=first-parent", "--name-only", "-z", configured])
        paths = tuple(name for name in (names or "").split("\0") if name)
        return ComparedChanges(system.path, system.revision, configured, (), paths)
    changes: list[Change] = []
    for line in (listing or "").splitlines():
        fields = line.split("\x1f")
        if len(fields) != 4:
            continue
        bridge = BRIDGE.search(fields[3])
        if bridge is not None and bridge[1] not in known:
            known[bridge[1]] = transcript_session(bridge[1], run)
        changes.append(Change(fields[0], fields[1], fields[2], known[bridge[1]] if bridge is not None else ""))
    return ComparedChanges(system.path, system.revision, configured, tuple(changes))


def write_changes(config: Path, run: CommandRunner | None = None) -> None:
    """Record pending changes and the session that wrote each commit."""
    output = command_output if run is None else run

    def git_output(command: list[str]) -> str | None:
        # Existing output runners use empty text for failure.
        return need.command_result(command) if run is None else run(command) or None

    try:
        settings = RebuildSettings.read(config)
        cache = _resolve_cache(cache_path(config))
        log = config_values(config)["rebuild.generations"]
    except (OSError, ValueError, KeyError):
        return
    cache.parent.mkdir(parents=True, exist_ok=True)
    with changes_path(cache).with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            known = cast(dict[str, str], json.loads(sessions_path(cache).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            known = {}
        answer = _with_rebuild_needs(_read_resolved_cache(config, cache, time.time))
        configured = answer.configured_revision()
        prefixes = {commit for summary in answer.needs for record in summary.records
                    if need.SHORT_COMMIT.fullmatch(commit := record["nixos_commit"])}
        legacy_commits = {prefix: commit for prefix in sorted(prefixes)
                          if (commit := need.resolve_legacy_commit(prefix, settings.repo, output))}
        updates: dict[str, CachedChanges] = {}
        for machine in MACHINES:
            system = need.active_system(output(need.active_probe(machine, log=log, ssh=settings.ssh)))
            if system is not None:
                try:
                    need.clear_running_needs(machine, system, settings.repo, output, legacy_commits=legacy_commits)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    print(f"rebuild needs: {error}", file=sys.stderr)
                changes = machine_changes(settings, system, known, output, git_output, configured=configured,
                                          compared=machine in answer.compared
                                          and system.path == answer.running_paths.get(machine))
                updates[machine] = replace(changes, legacy_commits=legacy_commits)
        atomic_file.write_text_atomic(sessions_path(cache), json.dumps(known))
        try:
            with _lock_cache_directory(cache, writable=True) as directory:
                comparison = _read_comparison_file(config, directory)
                if comparison.source is not ComparisonSource.MANIFEST:
                    return
                committed = _read_committed_records(directory, comparison)
                current = _decode_comparison(config, cache, comparison, time.time)
                changes = committed.changes | updates
                observations = _next_observations(current, committed, current, changes)
                _ = _publish_cache(config, directory, comparison, committed, observations, changes)
        except (OSError, ValueError, RecursionError) as error:
            _report_comparison_failure(f"rebuild cache: {cache}: Could not publish the changes: {error}")


def _decode_commits(value: object) -> tuple[Change, ...]:
    if not isinstance(value, list):
        raise ValueError("Expected a list of commits.")
    commits: list[Change] = []
    for item in cast(list[object], value):
        if not isinstance(item, dict) or not all(isinstance(text, str) for text in cast(dict[str, object], item).values()):
            raise ValueError("Expected text in each commit.")
        commits.append(Change(**cast(dict[str, str], item)))
    return tuple(commits)


def _decode_recorded_changes(value: object) -> tuple[CachedChanges, bool]:
    if not isinstance(value, dict):
        return _decode_commits(value), True
    fields = cast(dict[str, object], value)
    if "active_revision" not in fields:
        # Older caches did not verify the active generation.
        return _decode_commits(fields["commits"]), True
    running_path, running, configured = fields["running_path"], fields["active_revision"], fields["configured_revision"]
    if (not isinstance(running_path, str) or not system_path(running_path)
            or not isinstance(running, str) or (running and not REVISION.fullmatch(running.removesuffix("-dirty")))
            or not isinstance(configured, str) or (configured and not REVISION.fullmatch(configured))):
        raise ValueError("Invalid running path or revision.")
    paths = fields.get("paths", [])
    if not isinstance(paths, list) or not all(isinstance(name, str) and name for name in cast(list[object], paths)):
        raise ValueError("Invalid list of changed paths.")
    compared_paths = fields.get("paths_between_revisions", False)
    aliases = fields.get("legacy_commits", {})
    if not isinstance(compared_paths, bool) or not isinstance(aliases, dict):
        raise ValueError("Invalid comparison details.")
    alias_fields = cast(dict[str, object], aliases)
    legacy_commits = {prefix: commit for prefix, commit in alias_fields.items()
                      if need.SHORT_COMMIT.fullmatch(prefix) and isinstance(commit, str)
                      and need.FULL_NEED_COMMIT.fullmatch(commit) and commit.startswith(prefix)}
    changes = ComparedChanges(running_path, running, configured, _decode_commits(fields["commits"]),
                              tuple(cast(list[str], paths)), compared_paths, legacy_commits)
    return changes, len(legacy_commits) == len(alias_fields)


@dataclass(frozen=True)
class ChangesRecord:
    """The usable changes and whether the entire record decoded."""

    machines: dict[str, CachedChanges]
    complete: bool


def _read_changes(directory: CacheDirectory, filename: str, *, required: bool,
                  watch: need.SourceWatch | None = None) -> ChangesRecord:
    return _read_changes_record(directory.cache, directory.open_text, filename, required=required, watch=watch)


def _read_changes_record(cache: Path, open_text: Callable[[str], TextIO], filename: str, *,
                         required: bool, watch: need.SourceWatch | None = None) -> ChangesRecord:
    path = cache.parent / filename if filename else cache
    try:
        if not filename:
            raise ValueError("Invalid changes reference.")
        if watch is not None:
            watch.watch(path)
        with open_text(filename) as stream:
            value = cast(object, json.load(stream))
        if not isinstance(value, dict):
            raise ValueError("Invalid changes record.")
        result: dict[str, CachedChanges] = {}
        complete = True
        for machine, changes in cast(dict[str, object], value).items():
            try:
                result[machine], decoded_all = _decode_recorded_changes(changes)
                complete &= decoded_all
            except (ValueError, KeyError, TypeError, RecursionError):
                complete = False
        if not complete and watch is not None:
            watch.mark_incomplete()
        return ChangesRecord(result, complete)
    except FileNotFoundError:
        if watch is not None and (required or not watch.verified_absence(path)):
            watch.mark_incomplete()
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        if watch is not None:
            watch.mark_incomplete()
    return ChangesRecord({}, False)


def read_recorded_changes(config: Path, *, watch: need.SourceWatch | None = None,
                          answer: RebuildAnswer | None = None) -> dict[str, CachedChanges]:
    """Return the changes from the answer's snapshot or read a fresh snapshot."""
    if answer is not None and isinstance(answer.recorded_changes, dict):
        return answer.recorded_changes
    try:
        cache = _resolve_cache(cache_path(config), watch)
        with _lock_cache_directory(cache, watch=watch) as directory:
            comparison = _read_comparison_file(config, directory, watch)
            return _read_comparison_changes(directory, comparison, watch).machines
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError):
        if watch is not None:
            watch.mark_incomplete()
        return {}


def read_changes(config: Path = DEFAULT_CONFIG) -> dict[str, tuple[Change, ...]]:
    """Read the recorded commit list for each machine."""
    return {machine: changes.commits if isinstance(changes, ComparedChanges) else changes
            for machine, changes in read_recorded_changes(config).items()}


def matched_changes(answer: RebuildAnswer, machine: str, cached: CachedChanges | None) -> ComparedChanges | None:
    """Return changes only if the cache names both systems compared."""
    configured = answer.configured_revision()
    if (isinstance(cached, ComparedChanges) and configured and cached.configured_revision == configured
            and answer.probes.succeeded(machine) and cached.running_path == answer.running_paths.get(machine)):
        return cached
    return None


def _with_saved_running_paths(answer: RebuildAnswer,
                              read_changes: Callable[[], Mapping[str, CachedChanges]]) -> RebuildAnswer:
    """Use a recorded path when the comparison cache has no running path for a machine."""
    missing = tuple(machine for machine in MACHINES if machine not in answer.unreadable_comparisons
                    and machine not in answer.confirmed_systems and machine not in answer.running_paths
                    and machine not in answer.saved_running_paths and machine not in answer.compared
                    and not answer.probes.succeeded(machine) and answer.current_expected_path(machine))
    if not missing:
        return answer
    recorded = read_changes()
    paths = {machine: record.running_path for machine in missing
             if isinstance(record := recorded.get(machine), ComparedChanges)}
    return replace(answer, saved_running_paths=answer.saved_running_paths | paths)


def read_compared_changes(config: Path, answer: RebuildAnswer, *,
                          watch: need.SourceWatch | None = None) -> dict[str, ComparedChanges]:
    """Read change lists that match the two systems compared."""
    if not answer.configured_revision():
        return {}
    return {machine: changes for machine, cached in read_recorded_changes(config, watch=watch, answer=answer).items()
            if (changes := matched_changes(answer, machine, cached)) is not None}


def read(config: Path = DEFAULT_CONFIG, *, clock: Callable[[], float] = time.time,
         watch: need.SourceWatch | None = None) -> RebuildAnswer:
    """Combine the cached comparison with open rebuild needs."""
    return _with_rebuild_needs(_read_cache(config, clock, watch=watch), watch)


def _with_rebuild_needs(answer: RebuildAnswer, watch: need.SourceWatch | None = None) -> RebuildAnswer:
    errors: list[str] = []
    try:
        needs = tuple(need.read_needs(errors) if watch is None else need.read_needs(errors, watch=watch))
        machines = set(answer.machines) | {summary.newest["machine"] for summary in needs}
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        return replace(answer, needs=RebuildNeedsUnavailable(str(error)))
    return replace(answer, machines=tuple(machine for machine in MACHINES if machine in machines),
                   needs=PartialRebuildNeeds("\n".join(errors), needs) if errors else needs)


_cache_path_failures: dict[Path, str] = {}
_cache_path_failure_lock = Lock()


def _report_cache_path_failure(config: Path, source: Path, error: Exception) -> None:
    message = f"rebuild cache: {source}: {error}"
    with _cache_path_failure_lock:
        if _cache_path_failures.get(config) != message:
            _cache_path_failures[config] = message
            _report_comparison_failure(message)


def observed_need_path(cache: Path, machine: str) -> Path:
    return cache.with_name(f"{cache.name}-observed-needs-{machine}.json")


@dataclass
class CacheDirectory:
    """The directory inode that protects one or more rebuild caches."""

    cache: Path
    descriptor: int
    release_failed: bool = False

    def open_text(self, filename: str) -> TextIO:
        def open_child(name: str, flags: int) -> int:
            if name == self.cache.name:
                flags |= os.O_NOFOLLOW
            return os.open(name, flags | os.O_NONBLOCK, dir_fd=self.descriptor)

        return open(filename, encoding="utf-8", opener=open_child)


@contextmanager
def _lock_cache_directory(cache: Path, *, writable: bool = False,
                          report_failure: Callable[[str], None] = _report_comparison_failure,
                          watch: need.SourceWatch | None = None) -> Generator[CacheDirectory]:
    """Lock the existing directory before accessing any cache records."""
    try:
        descriptor = os.open(cache.parent, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        if watch is not None:
            watch.watch(_watched_source(cache.parent))
            watch.watch(cache.parent)
            if not watch.verified_absence(cache.parent):
                watch.mark_incomplete()
        raise

    directory = CacheDirectory(cache, descriptor)

    def release_failure(operation: str, error: OSError) -> None:
        directory.release_failed = True
        report_failure(f"rebuild cache: {cache}: Could not {operation} the cache directory: {error}")
        if watch is not None:
            watch.mark_incomplete()

    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX if writable else fcntl.LOCK_SH)
        try:
            yield directory
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError as error:
                release_failure("unlock", error)
    finally:
        try:
            os.close(descriptor)
        except OSError as error:
            release_failure("close", error)


class ComparisonSource(Enum):
    """The record format or the reason no comparison can be read."""

    ABSENT = "absent"
    DAMAGED = "damaged"
    LEGACY = "legacy"
    MANIFEST = "manifest"
@dataclass(frozen=True)
class ComparisonFile:
    """The comparison fields and age, independent of changes publication."""

    line: str
    deadline: int
    evaluated_at_ns: int
    fields: dict[str, object]
    source: ComparisonSource

    def reference(self, kind: str) -> str:
        manifest = self.fields.get("manifest")
        if isinstance(manifest, dict):
            fields = cast(dict[str, object], manifest)
            value = fields.get(kind)
            if (fields.get("version") == 1 and isinstance(value, str)
                    and re.fullmatch(rf"\.rebuild-{kind}-[0-9a-f]{{32}}\.json", value)):
                return value
        return ""


class ObservedNeed(Enum):
    """The last saved need or the reason it cannot establish a need."""

    MISSING = None
    NEEDED = True
    CLEAR = False
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class NeedObservation:
    """The observed need and the immutable record that proves it."""

    state: ObservedNeed
    reference: str = ""
    close_failed: bool = False


def _report_observation_failure(cache: Path, machine: str, error: Exception,
                                report_failure: Callable[[str], None], watch: need.SourceWatch | None) -> None:
    report_failure(f"rebuild observed needs: {cache}: {machine}: {error}")
    if watch is not None:
        watch.mark_incomplete()


def _read_observed_need(directory: CacheDirectory, comparison: ComparisonFile, machine: str,
                        report_failure: Callable[[str], None], watch: need.SourceWatch | None) -> NeedObservation:
    return _read_observation(directory.cache, directory.open_text, comparison.reference(machine), machine, False,
                             report_failure, watch)


def _read_observation(cache: Path, open_text: Callable[[str], TextIO], filename: str, machine: str,
                      legacy: bool, report_failure: Callable[[str], None],
                      watch: need.SourceWatch | None) -> NeedObservation:
    path = cache.parent / filename if filename else cache
    state = ObservedNeed.UNKNOWN

    def report(error: Exception) -> None:
        _report_observation_failure(cache, machine, error, report_failure, watch)

    try:
        if not filename:
            raise ValueError("Invalid observation reference.")
        if watch is not None:
            watch.watch(path)
        stream = open_text(filename)
    except FileNotFoundError as error:
        if legacy and (watch is None or watch.verified_absence(path)):
            return NeedObservation(ObservedNeed.MISSING)
        report(error)
        return NeedObservation(state)
    except (OSError, ValueError) as error:
        report(error)
        return NeedObservation(state)

    reference = ""
    close_failed = False
    try:
        content = stream.read()
        value = cast(object, json.loads(content)) if content else ""
        if value is True:
            state = ObservedNeed.NEEDED
        elif value is False:
            state = ObservedNeed.CLEAR
        elif value == "unknown" and not legacy:
            state = ObservedNeed.UNKNOWN
        elif (legacy and not content) or (not legacy and value is None):
            state = ObservedNeed.MISSING
        else:
            raise ValueError("Invalid observed rebuild need.")
        if not legacy:
            reference = filename
        if state is ObservedNeed.UNKNOWN and watch is not None:
            watch.mark_incomplete()
    except (OSError, ValueError, RecursionError) as error:
        report(error)
    finally:
        try:
            stream.close()
        except (OSError, ValueError) as error:
            report(error)
            close_failed = True
    return NeedObservation(state, reference, close_failed)


@dataclass(frozen=True)
class CommittedRecords:
    """The observations and changes read from published records."""

    observations: dict[str, NeedObservation]
    changes_record: ChangesRecord

    @property
    def changes(self) -> dict[str, CachedChanges]:
        return self.changes_record.machines


def _read_comparison_changes(directory: CacheDirectory, comparison: ComparisonFile,
                             watch: need.SourceWatch | None) -> ChangesRecord:
    if comparison.source is ComparisonSource.MANIFEST:
        return _read_changes(directory, comparison.reference("changes"), required=True, watch=watch)
    return ChangesRecord({}, False)


def _read_committed_records(directory: CacheDirectory, comparison: ComparisonFile, *,
                            report_failure: Callable[[str], None] = _report_comparison_failure,
                            watch: need.SourceWatch | None = None) -> CommittedRecords:
    if comparison.source is not ComparisonSource.MANIFEST:
        return CommittedRecords(dict.fromkeys(MACHINES, NeedObservation(ObservedNeed.UNKNOWN)), ChangesRecord({}, False))
    observations = {machine: _read_observed_need(directory, comparison, machine, report_failure, watch)
                    for machine in MACHINES}
    return CommittedRecords(observations, _read_comparison_changes(directory, comparison, watch))


def _project_comparison(answer: RebuildAnswer) -> RebuildAnswer:
    compared = tuple(machine for machine in MACHINES if machine_rebuild_need(answer, machine).needed)
    return replace(answer, machines=compared, compared=compared)


def _with_committed_records(answer: RebuildAnswer, records: CommittedRecords) -> RebuildAnswer:
    answer = _with_saved_running_paths(answer, lambda: records.changes)
    compared = tuple(machine for machine, observation in records.observations.items()
                     if machine_rebuild_need(answer, machine,
                                             observed_need=observation.state is ObservedNeed.NEEDED).needed)
    unavailable = frozenset(machine for machine, observation in records.observations.items()
                            if observation.state is ObservedNeed.UNKNOWN or observation.close_failed)
    return replace(answer, machines=compared, compared=compared, recorded_changes=records.changes,
                   unavailable_observed_needs=unavailable)


def _next_observations(current: RebuildAnswer, committed: CommittedRecords, updated: RebuildAnswer,
                       changes: dict[str, CachedChanges]) -> dict[str, ObservedNeed]:
    prior = _with_committed_records(current, committed)
    updated = _with_saved_running_paths(updated, lambda: changes)
    observations: dict[str, ObservedNeed] = {}
    for machine, observation in committed.observations.items():
        if machine in updated.unreadable_comparisons or not updated.configured_revision():
            state = observation.state
        else:
            need_now = machine_rebuild_need(updated, machine, observed_need=machine in prior.compared)
            if need_now.needed:
                state = ObservedNeed.NEEDED
            elif need_now.evidence is ComparisonEvidence.CURRENT:
                state = ObservedNeed.CLEAR
            else:
                state = observation.state
        observations[machine] = ObservedNeed.CLEAR if state is ObservedNeed.MISSING else state
    return observations


def _read_cache(config: Path, clock: Callable[[], float], *, watch: need.SourceWatch | None = None) -> RebuildAnswer:
    try:
        if watch is not None:
            watch.watch(config)
        cache = _resolve_cache(cache_path(config), watch)
    except (OSError, ValueError, KeyError) as error:
        _report_cache_path_failure(config, config, error)
        return RebuildAnswer((), False, recorded_changes={})
    return _read_resolved_cache(config, cache, clock, watch=watch)


def _read_resolved_cache(config: Path, cache: Path, clock: Callable[[], float], *,
                         watch: need.SourceWatch | None = None) -> RebuildAnswer:
    try:
        with _lock_cache_directory(cache, watch=watch) as directory:
            comparison = _read_comparison_file(config, directory, watch)
            answer = _decode_comparison(config, cache, comparison, clock)
            records = _read_committed_records(directory, comparison, watch=watch)
            answer = _with_committed_records(answer, records)
    except FileNotFoundError:
        return RebuildAnswer((), True, unavailable_observed_needs=frozenset(MACHINES), recorded_changes={})
    except OSError as error:
        _report_cache_path_failure(config, cache, error)
        if watch is not None:
            watch.mark_incomplete()
        return RebuildAnswer((), True, unavailable_observed_needs=frozenset(MACHINES), recorded_changes={})
    if directory.release_failed:
        return replace(answer, unavailable_observed_needs=frozenset(MACHINES))
    return answer


@dataclass(frozen=True)
class DecodedMachineComparison:
    """The validated fields from one machine's cache record."""

    needs_rebuild: bool
    probe: bool | None
    confirmed: ConfirmedRunningSystem | None
    expected: EvaluatedSystemPath | None


class RebuildNeedMarker(Enum):
    ABSENT = "absent"
    VALID = "valid"
    INVALID = "invalid"


def _read_need_markers(line: str, cache: Path) -> dict[str, RebuildNeedMarker]:
    markers: dict[str, RebuildNeedMarker] = {}
    if not line:
        return markers
    for marker in line.split(", "):
        words = marker.split(maxsplit=2)
        if len(words) < 2 or words[1] not in MACHINES:
            _report_comparison_failure(f"rebuild cache: {cache}: Unknown machine in need marker {marker!r}.")
            continue
        machine = words[1]
        valid = machine not in markers and marker == f"rebuild {machine}"
        markers[machine] = RebuildNeedMarker.VALID if valid else RebuildNeedMarker.INVALID
    return markers


def _decode_machine_comparison(machine: str, marker: RebuildNeedMarker, *,
                               outcomes: Mapping[str, object], observed: Mapping[str, object],
                               evaluations: Mapping[str, object],
                               requires_expected_path: bool) -> DecodedMachineComparison | None:
    outcome = outcomes.get(machine)
    reading = ConfirmedRunningSystem.decode(observed.get(machine))
    path = EvaluatedSystemPath.decode(evaluations.get(machine))
    if (marker is RebuildNeedMarker.INVALID
            or machine not in outcomes or (outcome is not None and not isinstance(outcome, bool))
            or ((outcome is True or machine in observed) and reading is None)
            or ((machine in evaluations or requires_expected_path) and path is None)):
        return None
    return DecodedMachineComparison(marker is RebuildNeedMarker.VALID, outcome, reading, path)


def _read_comparison_file(config: Path, directory: CacheDirectory,
                          watch: need.SourceWatch | None = None, *,
                          legacy: bool = False) -> ComparisonFile:
    cache = directory.cache
    try:
        if watch is not None:
            watch.watch(cache)
        with directory.open_text(cache.name) as stream:
            lines = stream.read().splitlines()
            stamp = os.fstat(stream.fileno()).st_mtime_ns if legacy else 0
    except FileNotFoundError as error:
        if not legacy:
            _report_cache_path_failure(config, cache, error)
        if watch is not None and not watch.verified_absence(cache):
            watch.mark_incomplete()
        return ComparisonFile("", 0, 0, {}, ComparisonSource.ABSENT)
    except (OSError, ValueError) as error:
        _report_cache_path_failure(config, cache, error)
        if watch is not None:
            watch.mark_incomplete()
        return ComparisonFile("", 0, 0, {}, ComparisonSource.DAMAGED)
    with _cache_path_failure_lock:
        _ = _cache_path_failures.pop(config, None)
    try:
        if len(lines) < 4 or not lines[1].isascii() or not lines[1].isdecimal():
            raise ValueError("Invalid comparison header.")
        deadline = int(lines[1])
        value = cast(object, json.loads(lines[3]))
        if not isinstance(value, dict):
            raise ValueError("Invalid comparison fields.")
        fields = cast(dict[str, object], value)
        if "manifest" in fields:
            started = fields.get("comparison_started_ns")
            age = started if type(started) is int and started >= 0 else 0
            return ComparisonFile(lines[0], deadline, age, fields, ComparisonSource.MANIFEST)
        if not legacy or "comparison_started_ns" in fields or not all(
            isinstance(fields.get(name), dict)
            for name in ("running_system_probes", "confirmed_running_systems", "evaluated_system_paths")
        ):
            raise ValueError("Invalid legacy comparison fields.")
        return ComparisonFile(lines[0], deadline, stamp, fields, ComparisonSource.LEGACY)
    except (ValueError, RecursionError):
        if watch is not None:
            watch.mark_incomplete()
        return ComparisonFile("", 0, 0, {}, ComparisonSource.DAMAGED)


def _decode_comparison(config: Path, cache: Path, comparison: ComparisonFile,
                       clock: Callable[[], float]) -> RebuildAnswer:
    """Validate the comparison fields without opening any sibling files."""
    details = comparison.fields
    try:
        deadline = comparison.deadline
        cache_stale = deadline <= clock() or config.stat().st_mtime_ns > comparison.evaluated_at_ns
        markers = _read_need_markers(comparison.line, cache)
        probe_fields = details.get("running_system_probes")
        confirmed = details.get("confirmed_running_systems")
        evaluated = details.get("evaluated_system_paths")
        if not (isinstance(probe_fields, dict) and isinstance(confirmed, dict) and isinstance(evaluated, dict)):
            return RebuildAnswer((), True)
        outcomes = cast(dict[str, object], probe_fields)
        observed = cast(dict[str, object], confirmed)
        evaluations = cast(dict[str, object], evaluated)
        commit, source = details.get("commit"), details.get("source")
        failed_at = _timestamp(details.get("failed_at"))
        current_revision = commit if isinstance(commit, str) and REVISION.fullmatch(commit) else ""
        requires_expected_path = bool(current_revision) and failed_at is None

        valid_outcomes: dict[str, object] = {}
        compared: list[str] = []
        running_paths: dict[str, str] = {}
        confirmed_systems: dict[str, ConfirmedRunningSystem] = {}
        evaluated_system_paths: dict[str, EvaluatedSystemPath] = {}
        for machine in MACHINES:
            record = _decode_machine_comparison(
                machine, markers.get(machine, RebuildNeedMarker.ABSENT), outcomes=outcomes,
                observed=observed, evaluations=evaluations, requires_expected_path=requires_expected_path)
            if record is None:
                continue
            valid_outcomes[machine] = record.probe
            if record.needs_rebuild:
                compared.append(machine)
            if record.confirmed is not None:
                confirmed_systems[machine] = record.confirmed
                if record.probe is True:
                    running_paths[machine] = record.confirmed.path
            if record.expected is not None:
                evaluated_system_paths[machine] = record.expected

        expected: ExpectedSystems | IncompleteExpectedSystems | NoExpectedSystems = NoExpectedSystems()
        failure: EvaluationFailure | NoEvaluationFailure = NoEvaluationFailure()
        configured_subject = ""
        if (current_revision
                and isinstance(source, list) and all(isinstance(item, str) for item in cast(list[object], source))):
            evaluation_source = tuple(cast(list[str], source))
            current = {machine: path.path for machine, path in evaluated_system_paths.items()
                       if path.revision == current_revision}
            subject = details.get("configured_subject")
            if isinstance(subject, str):
                configured_subject = subject
            if failed_at is not None:
                failure = EvaluationFailure(current_revision, evaluation_source, failed_at, tuple(current))
            elif all(machine in current for machine in MACHINES):
                expected = ExpectedSystems(current_revision, evaluation_source, current["natedev"], current["mac"])
            else:
                expected = IncompleteExpectedSystems(current_revision, evaluation_source)
        unreadable = frozenset(MACHINES) - valid_outcomes.keys()
        refresh_due = cache_stale or bool(unreadable) or isinstance(expected, IncompleteExpectedSystems)
        return RebuildAnswer(tuple(compared), refresh_due,
                             expected, failure, tuple(compared),
                             probes=RunningSystemProbes.decode(valid_outcomes), running_paths=running_paths,
                             comparison_deadline=deadline,
                             configured_subject=configured_subject, confirmed_systems=confirmed_systems,
                             evaluated_system_paths=evaluated_system_paths, unreadable_comparisons=unreadable,
                             comparison_cache_stale=cache_stale)
    except (OSError, ValueError, RecursionError):
        return RebuildAnswer((), True)


def _watched_source(path: Path) -> Path:
    """The path itself, or for one that does not exist yet its nearest folder that does."""
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def _write_cache_record(directory: CacheDirectory, kind: str, content: str) -> str:
    """Create and synchronize a complete sibling record."""
    filename = f".rebuild-{kind}-{uuid4().hex}.json"
    descriptor = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory.descriptor)
    try:
        try:
            data = content.encode("utf-8")
            if os.write(descriptor, data) != len(data):
                raise OSError("Short write in the rebuild cache.")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except BaseException:
        _remove_cache_record(directory, filename)
        raise
    return filename


def _changes_fields(changes: Mapping[str, CachedChanges]) -> dict[str, object]:
    return {machine: asdict(record) if isinstance(record, ComparedChanges)
            else [asdict(change) for change in record] for machine, record in changes.items()}


def _publish_cache(config: Path, directory: CacheDirectory, comparison: ComparisonFile, committed: CommittedRecords,
                   observations: dict[str, ObservedNeed], changes: dict[str, CachedChanges], *,
                   next_comparison: ComparisonFile | None = None) -> ComparisonFile:
    """Publish the comparison, observations, and changes with one replacement."""
    descriptor = directory.descriptor
    references: dict[str, str] = {}
    created: list[str] = []
    replacement_started = False

    def prepare(kind: str, content: str) -> str:
        try:
            name = _write_cache_record(directory, kind, content)
        except OSError as error:
            raise OSError(f"{directory.cache}: {kind}: {error}") from error
        created.append(name)
        return name

    try:
        for machine, state in observations.items():
            previous = committed.observations[machine]
            if previous.reference and previous.state is state:
                references[machine] = previous.reference
            else:
                content = "true\n" if state is ObservedNeed.NEEDED else json.dumps(state.value)
                references[machine] = prepare(machine, content)
        previous_changes = comparison.reference("changes")
        if previous_changes and committed.changes_record.complete and changes == committed.changes:
            references["changes"] = previous_changes
        else:
            references["changes"] = prepare("changes", json.dumps(_changes_fields(changes)))
        if not created and next_comparison is None:
            return comparison
        os.fsync(descriptor)
        updated = comparison if next_comparison is None else next_comparison
        fields = {**updated.fields, "comparison_started_ns": updated.evaluated_at_ns,
                  "manifest": {"version": 1, **references}}
        source = str(_watched_source(config))
        content = f"{updated.line}\n{updated.deadline}\n{source}\n{json.dumps(fields)}\n"
        staged = prepare("manifest", content)
        try:
            current = os.stat(directory.cache.name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(current.st_mode):
                raise OSError("The resolved rebuild cache became a symlink.")
        # An interrupt can arrive after the rename and before os.replace returns.
        replacement_started = True
        os.replace(staged, directory.cache.name, src_dir_fd=descriptor, dst_dir_fd=descriptor)
        try:
            os.fsync(descriptor)
        except OSError as error:
            raise atomic_file.AtomicDurabilityUnconfirmed(f"New cache is visible. Durability is unconfirmed: {error}") from error
        superseded = {comparison.reference(kind) for kind in references} - set(references.values()) - {""}
        for name in superseded:
            _remove_cache_record(directory, name)
        return replace(updated, fields=fields, source=ComparisonSource.MANIFEST)
    finally:
        if not replacement_started:
            for name in created:
                _remove_cache_record(directory, name)


def _remove_cache_record(directory: CacheDirectory, filename: str) -> None:
    try:
        os.unlink(filename, dir_fd=directory.descriptor)
    except FileNotFoundError:
        pass
    except OSError as error:
        _report_comparison_failure(f"rebuild cache: {directory.cache}: Could not remove {filename}: {error}")


def write_status_cache(cache: Path, line: str, due: str, sources: list[Path], began: int, details: str = "") -> None:
    """Replace the cache with the answer, deadline, source paths, and optional result details."""
    cache.parent.mkdir(parents=True, exist_ok=True)
    scratch = cache.with_name(f".{cache.name}.{os.getpid()}")
    named = dict.fromkeys(str(_watched_source(path)) for path in sources)
    _ = scratch.write_text("\n".join([line, due, *named, *([details] if details else [])]) + "\n", encoding="utf-8")
    os.utime(scratch, ns=(began, began))
    _ = scratch.replace(cache)


def _refresh_expected_systems(settings: RebuildSettings, answer: RebuildAnswer, commit: str,
                              paths: dict[str, EvaluatedSystemPath], run: CommandRunner,
                              clock: Callable[[], float],
                              report_failure: Callable[[str], None]) -> ExpectedSystems | EvaluationFailure:
    """Evaluate each missing path and save the successful paths with their own times."""
    source = (str(settings.repo), settings.ref, settings.natedev, settings.mac)
    previous = answer.expected
    if isinstance(previous, ExpectedSystems) and previous.commit == commit and previous.source == source:
        return previous
    current: dict[str, EvaluatedSystemPath] = {}
    failure = answer.failure
    previous_source = failure.source if isinstance(failure, EvaluationFailure) else (
        previous.source if not isinstance(previous, NoExpectedSystems) else source
    )
    if previous_source != source:
        paths.clear()
    if isinstance(failure, EvaluationFailure) and failure.commit == commit and failure.source == source:
        if clock() < failure.failed_at + settings.eval_retry_seconds:
            return failure
        current = {machine: path for machine, path in paths.items() if path.revision == commit}
    elif isinstance(previous, IncompleteExpectedSystems) and previous.commit == commit and previous.source == source:
        current = {machine: path for machine, path in paths.items() if path.revision == commit}

    flake = f"git+file://{quote(str(settings.repo))}?rev={commit}"
    attributes = {
        "natedev": f"nixosConfigurations.{json.dumps(settings.natedev)}.config.system.build.toplevel.outPath",
        "mac": f"darwinConfigurations.{json.dumps(settings.mac)}.system.outPath",
    }
    for machine, attribute in attributes.items():
        if machine in current:
            continue
        expression = f"(builtins.getFlake {json.dumps(flake)}).{attribute}"
        try:
            output = run(["nix", "eval", "--json", "--no-write-lock-file", "--expr", expression],
                         timeout=settings.eval_timeout)
            path = cast(object, json.loads(output))
        except (OSError, ValueError, RecursionError):
            path = ""
        if isinstance(path, str) and system_path(path):
            current[machine] = EvaluatedSystemPath(path, clock(), commit)
        else:
            report_failure(f"rebuild comparison: {machine}: The expected system evaluation failed.")
    paths.update(current)
    if "natedev" in current and "mac" in current:
        return ExpectedSystems(commit, source, current["natedev"].path, current["mac"].path)
    return EvaluationFailure(commit, source, clock(), tuple(current))


def write(config: Path, run: CommandRunner = command_output, *, clock: Callable[[], float] = time.time,
          report_failure: Callable[[str], None] = _report_comparison_failure) -> None:
    """Refresh the configured cache without concurrent evaluations."""
    try:
        cache = _resolve_cache(cache_path(config))
    except (OSError, ValueError, KeyError):
        return
    cache.parent.mkdir(parents=True, exist_ok=True)
    with cache.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            with _lock_cache_directory(cache, report_failure=report_failure) as directory:
                comparison = _read_comparison_file(config, directory)
                answer = _decode_comparison(config, cache, comparison, clock)
            if not answer.refresh_due:
                return
            began = time.time_ns()
            due = 0
            prepared: RebuildAnswer | None = None
            observed: dict[str, ConfirmedRunningSystem] = {}
            try:
                settings = RebuildSettings.read(config)
                resolved = run(["git", "-C", str(settings.repo), "show", "-s", "--format=%H%x00%s",
                                "--end-of-options", f"{settings.ref}^{{commit}}"])
                commit, _, subject = resolved.partition("\0")
                if REVISION.fullmatch(commit):
                    evaluated_paths = answer.evaluated_system_paths.copy()
                    evaluation = _refresh_expected_systems(settings, answer, commit, evaluated_paths, run, clock, report_failure)
                    observed = _probe_running_systems(settings, run, clock, report_failure)
                    prepared = replace(
                        answer, configured_subject=answer.configured_subject if evaluation is answer.failure else subject,
                        expected=NoExpectedSystems() if isinstance(evaluation, EvaluationFailure) else evaluation,
                        failure=evaluation if isinstance(evaluation, EvaluationFailure) else NoEvaluationFailure(),
                        evaluated_system_paths=evaluated_paths, unreadable_comparisons=frozenset(),
                    )
                due = int(clock()) + settings.interval
            except (OSError, ValueError, KeyError):
                pass

            with _lock_cache_directory(cache, writable=True, report_failure=report_failure) as directory:
                comparison = _read_comparison_file(config, directory)
                if prepared is None and comparison.source is not ComparisonSource.MANIFEST:
                    return
                committed = _read_committed_records(directory, comparison, report_failure=report_failure)
                current = _decode_comparison(config, cache, comparison, clock)
                probes = (RunningSystemProbes() if prepared is None
                          else RunningSystemProbes.from_attempted_probes(observed))
                updated = replace(
                    current if prepared is None else prepared, compared=current.compared, probes=probes,
                    confirmed_systems=current.confirmed_systems | observed,
                    running_paths={machine: system.path for machine, system in observed.items()},
                )
                fields = _comparison_fields(updated)
                observations = _next_observations(current, committed, updated, committed.changes)
                row = _project_comparison(updated).row()
                next_comparison = ComparisonFile(row, due, began, fields, ComparisonSource.MANIFEST)
                _ = _publish_cache(config, directory, comparison, committed, observations, committed.changes,
                                   next_comparison=next_comparison)
        except (OSError, ValueError, RecursionError) as error:
            report_failure(f"rebuild cache: {cache}: Could not publish the comparison: {error}")


def _comparison_fields(answer: RebuildAnswer) -> dict[str, object]:
    evaluation = answer.failure if isinstance(answer.failure, EvaluationFailure) else answer.expected
    fields = cast(dict[str, object], json.loads(evaluation.details())) if not isinstance(evaluation, NoExpectedSystems) else {}
    fields["configured_subject"] = answer.configured_subject
    fields["running_system_probes"] = answer.probes.details()
    fields["confirmed_running_systems"] = {machine: asdict(system) for machine, system in answer.confirmed_systems.items()}
    fields["evaluated_system_paths"] = {machine: system.details() for machine, system in answer.evaluated_system_paths.items()}
    return fields


def _legacy_sources(target: Path, caches: tuple[Path, ...]) -> CommittedRecords:
    observations: dict[str, NeedObservation] = dict.fromkeys(MACHINES, NeedObservation(ObservedNeed.MISSING))
    changes: dict[str, CachedChanges] = {}
    priority = (ObservedNeed.MISSING, ObservedNeed.CLEAR, ObservedNeed.UNKNOWN, ObservedNeed.NEEDED)

    def open_record(filename: str, flags: int) -> int:
        return os.open(filename, flags | os.O_NONBLOCK)

    def open_text(filename: str) -> TextIO:
        return open(filename, encoding="utf-8", opener=open_record)

    def found(path: Path) -> bool:
        try:
            _ = path.lstat()
        except FileNotFoundError:
            return False
        print(f"Legacy record {path}")
        return True

    for cache in dict.fromkeys(caches):
        for machine in MACHINES:
            path = observed_need_path(cache, machine)
            if found(path):
                observation = _read_observation(target, open_text, str(path), machine, True,
                                                _report_comparison_failure, None)
                if priority.index(observation.state) > priority.index(observations[machine].state):
                    observations[machine] = observation

        path = changes_path(cache)
        if found(path):
            record = _read_changes_record(target, open_text, str(path), required=False)
            if not record.complete:
                print(f"Could not read the complete changes record {path}.", file=sys.stderr)
            changes.update(record.machines)
    return CommittedRecords(observations, ChangesRecord(changes, True))


def _print_migration_plan(target: Path, comparison: ComparisonFile, records: CommittedRecords) -> None:
    print(f"Manifest for {target}")
    print(json.dumps({
        "version": 1,
        "comparison": comparison.fields,
        "comparison_started_ns": comparison.evaluated_at_ns,
        "deadline": comparison.deadline,
        "row": comparison.line,
        "observed_needs": {machine: record.state.value for machine, record in records.observations.items()},
        "changes": _changes_fields(records.changes),
    }, indent=2))


def migrate_legacy(cache: Path, legacy_from: Iterable[Path], *, apply: bool, config: Path) -> int:
    """Preview or publish legacy records from the named cache paths."""
    try:
        sources = tuple(Path.cwd() / path.expanduser() for path in (cache, *legacy_from))
        if any(path.name in ("", "..") for path in sources):
            raise ValueError("Each cache path must name a file.")
        target = _resolve_cache(sources[0])
        empty_comparison = ComparisonFile("", 0, 0, _comparison_fields(RebuildAnswer((), True)),
                                          ComparisonSource.ABSENT)
        records = None
        with ExitStack() as lock:
            try:
                directory = lock.enter_context(_lock_cache_directory(target, writable=apply))
            except FileNotFoundError:
                records = _legacy_sources(target, sources)
                if not apply:
                    _print_migration_plan(target, empty_comparison, records)
                    print("Preview complete. --apply creates the cache folder and publishes the manifest.")
                    return 0
                target.parent.mkdir(parents=True, exist_ok=True)
                directory = lock.enter_context(_lock_cache_directory(target, writable=True))

            comparison = _read_comparison_file(config, directory, legacy=True)
            if comparison.source is ComparisonSource.MANIFEST:
                print(f"Manifest already exists at {target}.")
            else:
                if comparison.source is ComparisonSource.DAMAGED:
                    raise ValueError(f"Cannot verify that {target} has no manifest.")
                if comparison.source is ComparisonSource.LEGACY:
                    print(f"Legacy comparison {target}")
                else:
                    comparison = empty_comparison

                if records is None:
                    records = _legacy_sources(target, sources)
                _print_migration_plan(target, comparison, records)
                if apply:
                    observations = {machine: record.state for machine, record in records.observations.items()}
                    _ = _publish_cache(config, directory, comparison, records, observations, records.changes)
                    print(f"Published manifest at {target}.")
                else:
                    print("Preview complete. Use --apply to publish the manifest.")
        return 1 if directory.release_failed else 0
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Cannot migrate the rebuild cache {cache}. {error}", file=sys.stderr)
        return 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("mode", choices=("read", "refresh", "migrate-legacy"))
    _ = parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    _ = parser.add_argument("--cache", type=Path, help="Cache to migrate.")
    _ = parser.add_argument("--legacy-from", type=Path, action="append", default=[],
                            help="Additional cache path with legacy records.")
    _ = parser.add_argument("--apply", action="store_true", help="Publish the migrated manifest.")
    args = parser.parse_args(argv)
    config = cast(Path, getattr(args, "config"))
    mode = cast(str, getattr(args, "mode"))
    cache = cast(Path | None, getattr(args, "cache"))
    legacy_from = cast(list[Path], getattr(args, "legacy_from"))
    apply = cast(bool, getattr(args, "apply"))
    if mode == "migrate-legacy":
        if cache is None:
            parser.error("migrate-legacy requires --cache.")
        return migrate_legacy(cache, legacy_from, apply=apply, config=config)
    if cache is not None or legacy_from or apply:
        parser.error("--cache, --legacy-from and --apply require migrate-legacy.")
    if mode == "read":
        for machine in read(config).machines:
            print(machine)
    else:
        def report_failure(message: str) -> None:
            syslog.syslog(syslog.LOG_WARNING, message)

        syslog.openlog("rebuild-refresh")
        write(config, command_output, report_failure=report_failure)
        write_changes(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
