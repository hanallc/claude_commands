"""Read, atomically edit and publish the shared model registry."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum, StrEnum
from functools import partial
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, NamedTuple, Protocol, TypedDict, cast, final

from scripts.lib import autocompact, conf, conf_reads, machines, registry_rows
from scripts.production.development_roles import base_kind, is_test_kind, staff_kind
from scripts.lib.registry_rows import COMPACT_ROLES as COMPACT_ROLES, CompactRole as CompactRole
from scripts.lib.registry_rows import parse_registry as parse_registry
from scripts.lib.registry_rows import registry_path as registry_path
from scripts.lib.operation_environment import CliConfiguration as CliConfiguration
from scripts.lib.operation_environment import OPERATION_ENVIRONMENT as OPERATION_ENVIRONMENT
from scripts.lib.operation_environment import UncapturedCliConfiguration as UncapturedCliConfiguration
from scripts.lib.operation_environment import agent_environment as agent_environment
from scripts.lib.operation_environment import decode_model_configuration
from scripts.lib.atomic_file import write_text_atomic

if TYPE_CHECKING:
    from scripts.accounts import role_map
    from scripts.lib import waiting_rows
    from scripts.production import staff
    from scripts.whoami import agent_accounts

DEFAULT_PATH = Path("~/.claude/config/models.conf").expanduser()
REGISTRY_PATH = "config/models.conf"
CLI_PATH = "config/cli.conf"


class ConfigurationSources(NamedTuple):
    path: Path
    text: str
    rows: tuple[registry_rows.RegistryRow, ...]
    cli: CliConfiguration | UncapturedCliConfiguration = UncapturedCliConfiguration()
    frozen_catalog: bool = False

    @property
    def revision(self) -> str:
        cli_text = self.cli.text if isinstance(self.cli, CliConfiguration) else ""
        return _revision(self.text, cli_text)

    @property
    def approved_roles(self) -> bool:
        keys = {row.key for row in self.rows if row.section == "roles"}
        if "worker.model" in keys:
            keys.update(key for key in ROLE_DEFAULT_KEYS if key.startswith("worker."))
        return keys.issuperset(ROLE_DEFAULT_KEYS)


def _revision(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class LaunchModelConfiguration(ConfigurationSources):
    """One configuration for a launch and its child processes."""

    __slots__: ClassVar[tuple[()]] = ()

    def environment(self, environment: Mapping[str, str]) -> dict[str, str]:
        return _environment(environment, OPERATION_ENVIRONMENT[0], self)


def roles_configured(configuration: ConfigurationSources | str) -> bool:
    """Check for the roles section, including an empty section."""
    rows = registry_rows.records(configuration) if isinstance(configuration, str) else configuration.rows
    return any(row.section == "roles" and not row.key for row in rows)


class RoleSettingValue(NamedTuple):
    value: str
    key: str


class RoleSettingAbsent(NamedTuple):
    """The registry has no setting at either address."""


def role_setting(snapshot: ConfigurationSources, role: registry_rows.RoleKind,
                 instance: str | tuple[str, ...], setting: registry_rows.RoleSettingName, *,
                 worker_kind: str = "") -> RoleSettingValue | RoleSettingAbsent:
    """Read a named role setting and fall back to the role default."""
    components = ((instance,) if instance else ()) if isinstance(instance, str) else instance
    instance_key = registry_rows.RoleKey(role, components, setting).encoded()
    _ = registry_rows.parse_role_key(instance_key)
    default_key = registry_rows.RoleKey(role, (), setting).encoded()
    saved = {row.key: row.value for row in snapshot.rows if row.section == "roles" and row.key}
    keys = (instance_key, default_key)
    if role == "worker" and worker_kind:
        pass_key = registry_rows.RoleKey(role, (_WORKER_TASKS.get(worker_kind, worker_kind),), setting).encoded()
        keys = (instance_key, pass_key, default_key) if components else (pass_key, default_key)
    for key in keys:
        if key in saved:
            return RoleSettingValue(saved[key], key)
    return RoleSettingAbsent()


class UnreadableLaunchModelConfiguration(LaunchModelConfiguration):
    """An empty snapshot that keeps the supplied model and omits the role option."""

    __slots__: ClassVar[tuple[()]] = ()


class _MigrationLaunchConfiguration(LaunchModelConfiguration):
    """Resolve models from the local cache and CLI settings from the captured pair."""

    __slots__: ClassVar[tuple[()]] = ()


class FreshLaunchConfiguration(NamedTuple):
    """The next operation must read a new registry configuration."""


FRESH_LAUNCH_CONFIGURATION = FreshLaunchConfiguration()
_cli_launch_catalog = ContextVar[LaunchModelConfiguration | FreshLaunchConfiguration](
    "cli_launch_catalog", default=FRESH_LAUNCH_CONFIGURATION)


class RegistryEditBase(ConfigurationSources):
    """The exact text and parsed rows that one editor validates and changes."""

    __slots__: ClassVar[tuple[()]] = ()

    def environment(self, environment: Mapping[str, str]) -> dict[str, str]:
        variables = _environment(environment, OPERATION_ENVIRONMENT[1], self)
        if self.frozen_catalog:
            return _environment(variables, OPERATION_ENVIRONMENT[0], self)
        return variables


class ReadOnlyProfileSnapshot(RegistryEditBase):
    """A preview uses the saved catalog and both saved configuration files."""

    __slots__: ClassVar[tuple[()]] = ()


def _encoded(configuration: LaunchModelConfiguration | RegistryEditBase) -> str:
    cli = configuration.cli
    captured = [str(cli.path), cli.text] if isinstance(cli, CliConfiguration) else []
    return json.dumps([str(configuration.path), configuration.text, captured, configuration.frozen_catalog])


def _environment(environment: Mapping[str, str], variable: str,
                 configuration: LaunchModelConfiguration | RegistryEditBase) -> dict[str, str]:
    return {**environment, variable: _encoded(configuration)}


def _snapshot(environment: Mapping[str, str], variable: str, path: Path, *,
              synchronize: bool = False, frozen_catalog: bool = False) -> ConfigurationSources:
    if encoded := environment.get(variable, ""):
        path, text, cli, frozen = decode_model_configuration(encoded)
        if isinstance(cli, UncapturedCliConfiguration):
            cli = _read_cli(_cli_path(environment))
        frozen_catalog = frozen_catalog or frozen
    else:
        cli_path = _cli_path(environment)
        marker = _configuration_move_marker(path, cli_path)
        if synchronize and (marker is None or not marker.exists()):
            _sync_catalog(path, environment)
        text, cli = _read_configuration_pair(path, cli_path, marker)
    return ConfigurationSources(path, text, registry_rows.configuration_rows(text), cli, frozen_catalog)


def _cli_path(environment: Mapping[str, str]) -> Path:
    home = Path(environment.get("HOME") or Path.home())
    return Path(environment.get("CONF_DIR") or home / ".claude/config").expanduser() / "cli.conf"


def _read_cli(path: Path) -> CliConfiguration:
    try:
        return CliConfiguration(path, path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return CliConfiguration(path, "")


def _configuration_move_marker(path: Path, cli_path: Path) -> Path | None:
    path = path.resolve()
    if not path.match(REGISTRY_PATH) or path.parent != cli_path.parent.resolve():
        return None
    checkout = path.parent.parent
    git_directory = checkout / ".git"
    if git_directory.is_file():
        pointer = git_directory.read_text(encoding="utf-8").strip()
        if not pointer.startswith("gitdir: "):
            return None
        git_directory = checkout / pointer.removeprefix("gitdir: ")
    return git_directory / "waiting-rows.move" if git_directory.is_dir() else None


class ConfigurationPair(NamedTuple):
    models: str
    cli: str
    cli_exists: bool = True

    @property
    def hashes(self) -> tuple[str, str]:
        return (hashlib.sha256(self.models.encode()).hexdigest(),
                hashlib.sha256(self.cli.encode()).hexdigest() if self.cli_exists else "absent")


class MigrationSelection(NamedTuple):
    profile: RoleProfile
    tier: str
    compact_window: str = ""


class RoleMigrationPreview(NamedTuple):
    parent: str
    before: ConfigurationPair
    after: ConfigurationPair
    diffs: dict[str, str]
    selections: dict[str, MigrationSelection]


def _configuration_at(checkout: Path, commit: str) -> ConfigurationPair:
    models = _git(checkout, "show", f"{commit}:{REGISTRY_PATH}", strip_output=False)
    cli_exists = bool(_git(checkout, "ls-tree", commit, "--", CLI_PATH))
    cli = _git(checkout, "show", f"{commit}:{CLI_PATH}", strip_output=False) if cli_exists else ""
    return ConfigurationPair(models, cli, cli_exists)


def _read_configuration_pair(path: Path, cli_path: Path, marker: Path | None) -> tuple[str, CliConfiguration]:
    if marker is None:
        return registry_text(path), _read_cli(cli_path)
    while True:
        generation = marker.parent.stat().st_mtime_ns
        if marker.exists():
            return _committed_pair(path.resolve().parent.parent, cli_path)
        text, cli = registry_text(path), _read_cli(cli_path)
        if marker.parent.stat().st_mtime_ns == generation:
            return text, cli


def _committed_pair(checkout: Path, cli_path: Path) -> tuple[str, CliConfiguration]:
    pair = _configuration_at(checkout, _git(checkout, "rev-parse", "HEAD"))
    return pair.models, CliConfiguration(cli_path, pair.cli)


def launch_configuration(environment: Mapping[str, str], *, registry: Path | None = None) -> LaunchModelConfiguration:
    """Use the parent's operation configuration, or read a new configuration."""
    return LaunchModelConfiguration(*_snapshot(
        environment, OPERATION_ENVIRONMENT[0], registry or registry_path(environment), synchronize=True))


def edit_base(environment: Mapping[str, str]) -> RegistryEditBase:
    """Start an editor operation, or continue its parent's editor operation."""
    return RegistryEditBase(*_snapshot(environment, OPERATION_ENVIRONMENT[1], registry_path(environment), synchronize=True))


def preview_snapshot(environment: Mapping[str, str] | None = None) -> ReadOnlyProfileSnapshot:
    """Freeze both configuration files without synchronizing the catalog."""
    settings = os.environ if environment is None else environment
    return ReadOnlyProfileSnapshot(*_snapshot(settings, OPERATION_ENVIRONMENT[0], registry_path(settings),
                                              frozen_catalog=True))


def _sync_catalog(path: Path, environment: Mapping[str, str]) -> None:
    if environment.get("MODELS_CONFIG_TIER_ONLY") == "1":
        return
    home = Path(environment.get("HOME", str(Path.home())))
    script = Path(__file__).resolve().parents[1] / "agents/sync_codex_catalog.sh"
    state = Path(environment.get("CODEX_CATALOG_SYNC_STATE_FILE") or home / ".local/state/codex-agent-catalog-sync/last_success")
    sources = (Path(environment.get("CODEX_CONFIG_FILE") or home / ".codex/config.toml"),
               Path(environment.get("CODEX_MODELS_CACHE_FILE") or home / ".codex/models_cache.json"))
    if not path.is_file() or not os.access(script, os.X_OK):
        return
    if state.is_file() and not any(source.exists() and source.stat().st_mtime > state.stat().st_mtime for source in sources):
        return
    try:
        result = subprocess.run([str(script), "--registry", str(path)], env=environment,
                                stdout=subprocess.DEVNULL, check=False)
        if result.returncode == 0:
            return
    except OSError:
        pass
    print("WARNING: Codex catalog sync failed; using the current model registry.", file=sys.stderr)


class LaunchSettings(NamedTuple):
    kind: Literal["claude", "codex"]
    model: str
    effort: str
    service_tier: str


def codex_model_arguments(settings: LaunchSettings) -> list[str]:
    """Build the Codex arguments for model, effort, and service tier."""
    arguments = ["--model", settings.model] if settings.model else []
    if settings.effort:
        arguments.extend(("-c", f"model_reasoning_effort={json.dumps(settings.effort)}"))
    if settings.service_tier:
        arguments.extend(("-c", f"service_tier={json.dumps(settings.service_tier)}"))
    return arguments


def claude_model(model: str, environment: Mapping[str, str], *, timeout: float | None = None) -> str:
    """Resolve a model with the selected launch account's catalog."""
    try:
        configuration = LaunchModelConfiguration(*_snapshot(
            environment, OPERATION_ENVIRONMENT[0], registry_path(environment)))
        return _resolve_claude_model(model, configuration, environment, timeout=timeout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return model


def _resolve_claude_model(model: str, configuration: LaunchModelConfiguration,
                          environment: Mapping[str, str], *, timeout: float | None = None) -> str:
    result = subprocess.run(
        ["bash", "-c", 'source "$1" && { IFS= read -r -d "" table; _models_table_load "$table"; } && '
         + '_agents_model_slug claude "$2"', "claude-model",
         str(Path(__file__).resolve().parents[1] / "agents/models_config.sh"), model],
        input=configuration_shell(configuration, project_roles=False),
        env={**environment, "MODELS_CONFIG_TIER_ONLY": "1"}, capture_output=True, text=True, check=True, timeout=timeout)
    return result.stdout.strip()


def claude_arguments(arguments: Sequence[str], environment: Mapping[str, str]) -> list[str]:
    """Resolve model options after the caller selects the launch account."""
    resolved = list(arguments)
    for index, argument in enumerate(arguments):
        if argument == "--":
            break
        if argument == "--model":
            resolved[index + 1] = claude_model(arguments[index + 1], environment)
        elif argument.startswith("--model="):
            resolved[index] = "--model=" + claude_model(argument.partition("=")[2], environment)
    return resolved


# The one saved profile of all producers. `agents set-model producers` writes it.
PRODUCER_PROFILE_ROW = ("producer_defaults", "model")
ROLE_LAUNCH_TASKS = {
    "producer.model": "producer_defaults.model",
    "showrunner.model": "production.showrunner",
    "unit.model": "production.director",
    "worker.implement.model": "direct.impl",
    "worker.test.model": "direct.test",
    "worker.fix.model": "direct.fix",
    "worker.review.model": "direct.review",
    "designer.model": "design_roles.designer",
    "reviewer.model": "design_roles.reviewer",
}
ROLE_DEFAULT_KEYS = tuple(ROLE_LAUNCH_TASKS)
MESSAGE_REVIEW_TASK = "message_review.reviewer"
MESSAGE_REVIEW_MODEL_KEY = f"{MESSAGE_REVIEW_TASK}.model"
ROLE_READ_TASKS = {**ROLE_LAUNCH_TASKS, MESSAGE_REVIEW_MODEL_KEY: MESSAGE_REVIEW_TASK}
_WORKER_TASKS = {
    "impl": "implement", "implement": "implement", "test": "test", "fix": "fix", "review": "review",
}


class NativeDefaultEffort(NamedTuple):
    """Let the native client select its effort."""


class ConfiguredEffort(NamedTuple):
    name: str


class RoleProfile(NamedTuple):
    family: Literal["claude", "codex"]
    model: str
    effort: NativeDefaultEffort | ConfiguredEffort

    def value(self) -> str:
        effort = self.effort.name if isinstance(self.effort, ConfiguredEffort) else ""
        return f"{self.family}:{self.model}:{effort}"

    def model_pair(self) -> str:
        return f"{self.model}:{self.effort.name}" if isinstance(self.effort, ConfiguredEffort) else self.model


def role_profile(family: Literal["claude", "codex"], model: str, effort: str) -> RoleProfile:
    return RoleProfile(family, model, ConfiguredEffort(effort) if effort else NativeDefaultEffort())


def parse_role_profile(value: str) -> RoleProfile:
    match value.split(":"):
        case ["claude" | "codex" as family, model, effort] if model:
            return role_profile(family, model, effort)
        case _:
            raise ValueError("expected <family>:<model>:<effort>")


def parse_role_profiles(value: str) -> tuple[RoleProfile, ...]:
    """Read one active profile and an optional profile for the other family."""
    profiles = tuple(parse_role_profile(entry.strip()) for entry in value.split(","))
    if len(profiles) > 2 or len({entry.family for entry in profiles}) != len(profiles):
        raise ValueError("expected one profile per family")
    return profiles


def _profile_entries(profiles: Sequence[RoleProfile]) -> str:
    return ", ".join(profile.value() for profile in profiles)


def _replace_active_profile(value: str, replacement: RoleProfile) -> str:
    others = tuple(profile for profile in parse_role_profiles(value) if profile.family != replacement.family) if value else ()
    return _profile_entries((replacement, *others))


def role_profile_changes(text: str, edits: Sequence[registry_rows.RowChange]) -> list[registry_rows.RowChange]:
    """Keep the other family when changing an approved model row."""
    if not registry_rows.approved_role_form(text):
        return list(edits)
    saved = registry_rows.role_values(text)
    changes: list[registry_rows.RowChange] = []
    worker_models: dict[str, str] = {}
    for edit in edits:
        role = registry_rows.role_row_key(registry_rows.RegistryRow(edit.section, edit.key, "", ""))
        if role is None or role.setting != "model" or not edit.replacement:
            changes.append(edit)
            continue
        previous = saved.get(("roles", role.encoded()))
        if previous is None and role.role == "worker":
            previous = saved.get(("roles", "worker.model"))
        replacement = parse_role_profile(edit.replacement.partition("=")[2])
        value = _replace_active_profile(previous or "", replacement)
        changes.append(edit._replace(replacement=f"{edit.key}={value}"))
        if role.role == "worker" and role.components and role.components[0] in _WORKER_TASKS.values():
            worker_models[edit.key] = value
    if len(worker_models) == len(set(_WORKER_TASKS.values())) and len(set(worker_models.values())) == 1:
        shared = next(iter(worker_models.values()))
        changes = [edit._replace(replacement="") if edit.key in worker_models else edit for edit in changes]
        changes.append(registry_rows.RowChange("roles", "worker.model", f"worker.model={shared}"))
    return registry_rows.approved_role_edits(changes)


def parse_producer_profile(value: str) -> RoleProfile:
    match value.split(":"):
        case ["claude" | "codex" as family, model, effort] if model and effort:
            return RoleProfile(family, model, ConfiguredEffort(effort))
        case _:
            raise ValueError("expected <family>:<model>:<effort>")


class ResolvedProfile(NamedTuple):
    triple: RoleProfile
    key: str
    expanded_model: str
    revision: str
    settings: LaunchSettings


class RoleDefaultOwner(NamedTuple):
    key: str
    task: str


class AdHocProfileOwner(NamedTuple):
    key: str
    name: str


class EnrolledProfileOwner(NamedTuple):
    key: str
    name: str
    parent: str
    staff_id: str
    task: str
    enrollment_revision: str
    unique_name: bool
    kind: staff.Kind
    legacy_unit_keys: tuple[str, ...] = ()


class ProspectiveUnitOwner(NamedTuple):
    key: str
    name: str
    parent: str
    enrollment_revision: str
    unique_name: bool
    launch_intent: str
    existing_unit_keys: tuple[str, ...]
    competing_units: tuple[str, ...]
    parent_kind: staff.Kind = "showrunner"
    isolated: bool = False


ProfileOwner = RoleDefaultOwner | AdHocProfileOwner | EnrolledProfileOwner | ProspectiveUnitOwner
TEST_UNIT_PROFILE_SCOPE = "\0"


def _role_task(role: str, task: str) -> tuple[str, str]:
    role = role.removeprefix("astra-")
    if role in _WORKER_TASKS:
        return "worker", _WORKER_TASKS[role]
    if role == "worker":
        return role, _WORKER_TASKS.get(task, task)
    return role, ""


def _role_default_key(role: str, task: str) -> str:
    if role == "worker":
        if task not in _WORKER_TASKS.values():
            raise ValueError(f"unknown worker pass {task!r}")
        return f"worker.{task}.model"
    if f"{role}.model" not in ROLE_DEFAULT_KEYS:
        raise ValueError(f"unknown profile role {role!r}")
    return f"{role}.model"


def _profile_keys(role: str, name: str, parent: str, staff_id: str, task: str,
                  unique_name: bool) -> tuple[str, ...]:
    default_key = _role_default_key(role, task)
    if role == "worker" and staff_id:
        return f"worker.{registry_rows.encode_component(staff_id)}.model", default_key
    if not name or role == "worker":
        return (default_key,)
    bare_key = f"{role}.{registry_rows.encode_component(name)}.model"
    if role != "unit":
        return bare_key, default_key
    if not parent:
        return (bare_key, default_key) if unique_name else (default_key,)
    qualified_key = f"unit.{registry_rows.encode_component(parent)}/{registry_rows.encode_component(name)}.model"
    return (qualified_key, bare_key, default_key) if unique_name else (qualified_key, default_key)


def _unit_parent(record: staff.StaffSnapshot, row: staff.StaffRow) -> staff.StaffRow:
    parent = record.parent_of(row)
    if parent is None or base_kind(parent.kind) != "showrunner":
        raise ValueError(f"unit {row.name!r} ({row.id}) has no verified showrunner")
    return parent


def _unit_address(record: staff.StaffSnapshot, row: staff.StaffRow) -> str:
    return f"{_unit_parent(record, row).name}/{row.name}"


def _unit_namesakes(record: staff.StaffSnapshot, row: staff.StaffRow,
                    members: Sequence[staff.StaffRow]) -> tuple[staff.StaffRow, ...]:
    namesakes = tuple(other for other in members if other.kind == row.kind and other.name == row.name)
    if any(other.id != row.id and other.parent == row.parent for other in namesakes):
        raise ValueError(f"unit address {_unit_address(record, row)!r} has multiple owners")
    return namesakes


def _unit_profile_namesakes(record: staff.StaffSnapshot, row: staff.StaffRow) -> tuple[staff.StaffRow, ...]:
    from scripts.production import staff

    members = record.rows if is_test_kind(row.kind) else staff.active(record, "unit")
    return _unit_namesakes(record, row, members)


def _test_unit_profile_key(staff_id: str) -> str:
    return registry_rows.RoleKey("unit", (TEST_UNIT_PROFILE_SCOPE, staff_id), "model").encoded()


def _test_unit_prospective_key(parent: str, name: str) -> str:
    return registry_rows.RoleKey("unit", (TEST_UNIT_PROFILE_SCOPE + parent, name), "model").encoded()


def _live_unit_namesakes(record: staff.StaffSnapshot, row: staff.StaffRow) -> tuple[staff.StaffRow, ...]:
    from scripts.production import staff

    return tuple(other for other in staff.active(record, "unit") if other.name == row.name)


def _test_unit_legacy_keys(record: staff.StaffSnapshot, row: staff.StaffRow, parent: staff.StaffRow,
                           unique_name: bool) -> tuple[str, ...]:
    live = _live_unit_namesakes(record, row)
    staged = tuple(_test_unit_prospective_key(parent.id, name) for name in row.current_and_former_names)
    if any((owner := record.parent_of(other)) is not None and owner.name == parent.name for other in live):
        return staged
    keys = _profile_keys("unit", row.name, parent.name, row.id, "", unique_name and not live)[:-1]
    return (*staged, *keys)


def member_profile_keys(record: staff.StaffSnapshot, row: staff.StaffRow) -> tuple[str, ...]:
    """Return the named keys a staff row can own in this snapshot."""
    if base_kind(row.kind) == "unit":
        parent = _unit_parent(record, row)
        unique = len(_unit_namesakes(record, row, record.rows)) == 1
        if row.kind == "test_unit" and _live_unit_namesakes(record, row):
            unique = False
        return _profile_keys("unit", row.name, parent.name, row.id, "", unique)[:-1]
    return _profile_keys(base_kind(row.kind), row.name, "", row.id, "", True)[:-1]


def remove_retired_test_models(members: Sequence[staff.StaffRow] | None,
                               test_pins: frozenset[staff.StaffId], *,
                               pilot_reserved: Callable[[registry_rows.RoleKey, str, staff.StaffSnapshot], bool]) -> None:
    """Publish the removal of model rows whose test owners are absent."""
    from scripts.production import staff

    path = registry_path()
    try:
        before = conf_reads.read_text(path)
    except FileNotFoundError:
        return

    def candidates(text: str, record: staff.StaffSnapshot,
                   reserved: Callable[[registry_rows.RoleKey, str], bool]) -> dict[tuple[str, str], str]:
        if record.completeness is not staff.StaffCompleteness.COMPLETE:
            raise ValueError("the staff record is incomplete")
        enrolled = record.all_rows
        enrolled_ids = {row.id for row in enrolled} | {row.current_session for row in enrolled}
        enrolled_ids.update(record.design_workers.values())
        retired = () if members is None else tuple(
            row for row in members if is_test_kind(row.kind) and row.id not in enrolled_ids)
        retired_names = {(base_kind(row.kind), name) for row in retired for name in row.current_and_former_names}
        if members is None:
            retired_names.update(("showrunner", name) for identity, receipt in record.retirement_cleanup.items()
                                 if identity not in enrolled_ids and isinstance(receipt, staff.ShowrunnerRetirementReceipt)
                                 for name in receipt.test_names)
        retired_unit_keys = {_test_unit_profile_key(row.id) for row in retired if row.kind == "test_unit"}
        retired_unit_keys.update(_test_unit_prospective_key(row.parent.id, name) for row in retired
                                 if row.kind == "test_unit" and isinstance(row.parent, staff.ReportsTo)
                                 for name in row.current_and_former_names)
        worker_ids = (test_pins if members is None else {row.id for row in retired if row.kind == "test_worker"}) - enrolled_ids
        approved = registry_rows.approved_role_form(text)
        stale: dict[tuple[str, str], str] = {}
        for location, row in registry_rows.rows(text).items():
            if row.section != "roles":
                continue
            address = registry_rows.role_row_key(row, approved=approved)
            if address is None or address.setting != "model" or not address.components:
                continue
            name = address.components[-1]
            if address.role == "unit" and address.components[0].startswith(TEST_UNIT_PROFILE_SCOPE):
                if len(address.components) != 2:
                    continue
                if members is None:
                    scope = address.components[0].removeprefix(TEST_UNIT_PROFILE_SCOPE)
                    remove_scoped = staff.StaffId(scope or name) not in enrolled_ids
                else:
                    remove_scoped = address.encoded() in retired_unit_keys and _named_profile_member(address, record) is None
                if remove_scoped:
                    stale[location] = row.value
            elif address.role == "worker":
                if staff.StaffId(name) in worker_ids:
                    stale[location] = row.value
            elif ((address.role, name) in retired_names
                  or (members is None and address.encoded() in record.retired_test_model_keys)):
                namesakes = (owner for owner in enrolled
                             if base_kind(owner.kind) == address.role and name in owner.current_and_former_names)
                if len(address.components) == 2:
                    parent_name = address.components[0]
                    namesakes = (owner for owner in namesakes if (parent := record.parent_of(owner)) is None
                                 or parent_name in parent.current_and_former_names)
                    if members is not None and not any(
                            member.kind == "test_unit" and name in member.current_and_former_names
                            and (parent := record.parent_of(member)) is not None
                            and parent_name in parent.current_and_former_names
                            for member in retired):
                        continue
                if not any(namesakes) and not (members is None and address.role == "unit"
                                               and reserved(address, row.value)):
                    stale[location] = row.value
        return stale

    authority = staff.authority_snapshot()
    local_authority = staff.is_owner()
    checked_absent: set[tuple[registry_rows.RoleKey, str]] = set()

    def check_reservation(address: registry_rows.RoleKey, value: str) -> bool:
        try:
            if pilot_reserved(address, value, authority):
                return True
        except (OSError, subprocess.SubprocessError):
            print(f"Kept {address.encoded()} because the pilot intent check failed.", file=sys.stderr)
            return True
        checked_absent.add((address, value))
        return False

    def keep_unchecked(address: registry_rows.RoleKey, value: str) -> bool:
        return (address, value) not in checked_absent

    selected = candidates(before, authority, check_reservation)

    def remove(text: str, rows: Mapping[tuple[str, str], str]) -> str:
        changes = [registry_rows.RowChange(section, key, "") for section, key in rows]
        return registry_rows.replay(text, changes, False)

    def edit_latest(latest: str) -> str:
        record = staff.local_snapshot() if local_authority else authority
        confirmed = candidates(latest, record, keep_unchecked)
        targets = selected.keys() & confirmed.keys()
        if any(confirmed[location] != selected[location] for location in targets):
            raise ValueError("a retired test model row changed before cleanup")
        return remove(latest, {location: selected[location] for location in targets})

    latest = before
    if selected:
        saved = save_registry(path, before, remove(before, selected), "remove retired test model rows",
                              edit_latest=edit_latest, publish_conditionally=True)
        if saved.publication in (RegistryPublication.DEFERRED, RegistryPublication.UNCONFIRMED):
            raise OSError(saved.detail)
        latest = saved.text
    if local_authority and authority.retired_test_model_keys:
        old_roles = registry_rows.role_values(before)
        roles = registry_rows.role_values(latest) if selected else old_roles
        approved = registry_rows.approved_role_form(before)
        removed = {address.encoded() for section, key in selected
                   if (address := registry_rows.role_row_key(
                       registry_rows.RegistryRow(section, key, "", ""), approved=approved)) is not None}
        cleared: set[str] = set()
        for key in sorted(authority.retired_test_model_keys):
            if ("roles", key) in roles:
                continue
            if key not in removed:
                if ("roles", key) in old_roles:
                    continue
                try:
                    address = registry_rows.parse_role_key(key)
                except ValueError:
                    continue
                if address.role == "unit" and address.components and check_reservation(address, ""):
                    continue
            cleared.add(key)
        staff.clear_retired_test_model_keys(frozenset(cleared))


class ProfileChangePending(ValueError):
    """An owner operation still holds the profile."""


def _named_profile_member(key: registry_rows.RoleKey, record: staff.StaffSnapshot) -> staff.StaffRow | None:
    from scripts.production import staff

    if not key.components or key.encoded() in ROLE_DEFAULT_KEYS:
        return None
    name = key.components[-1]
    if key.role == "unit" and key.components[0].startswith(TEST_UNIT_PROFILE_SCOPE):
        parent = key.components[0].removeprefix(TEST_UNIT_PROFILE_SCOPE)
        if not parent:
            row = record.by_id(staff.StaffId(name))
            return row if row is not None and row.kind == "test_unit" else None
        return next((row for row in record.rows if row.kind == "test_unit" and name in row.current_and_former_names
                     and row.parent == staff.ReportsTo(staff.StaffId(parent))), None)
    if key.role == "worker":
        row = record.by_member_reference(name)
        return row if row is not None and base_kind(row.kind) == "worker" else None
    if key.role in ("designer", "reviewer"):
        role = staff.KnownWorkerRole("astra-designer" if key.role == "designer" else "astra-reviewer")
        matches = [row for row in record.rows if row.role == role and (row.name == name or row.id == name)]
    else:
        matches = [row for row in record.all_rows if base_kind(row.kind) == key.role and row.name == name]
    if key.role == "unit" and len(key.components) == 2:
        matches = [row for row in matches if (parent := record.parent_of(row)) is not None
                   and parent.name == key.components[0]]
    return matches[0] if len(matches) == 1 else None


def _unowned_test_unit_address(key: registry_rows.RoleKey, record: staff.StaffSnapshot) -> bool:
    if key.role != "unit" or len(key.components) != 2 or key.components[0].startswith(TEST_UNIT_PROFILE_SCOPE):
        return False
    parent_name, name = key.components
    if any(row.kind == "showrunner" and row.name == parent_name for row in record.rows):
        return False
    units = tuple(row for row in record.all_rows if base_kind(row.kind) == "unit" and row.name == name)
    if any((parent := record.parent_of(row)) is not None and parent.name == parent_name for row in units):
        return False
    return any(row.kind == "test_unit" for row in units) or any(
        row.name == parent_name and row.kind in ("test_showrunner", "test_unit") for row in record.rows)


def _test_profile_keys(keys: Sequence[str], record: staff.StaffSnapshot) -> tuple[str, ...]:
    return tuple(key for key in keys
                 if (row := _named_profile_member(registry_rows.parse_role_key(key), record)) is not None
                 and is_test_kind(row.kind))


def _profile_staff_snapshot() -> staff.StaffSnapshot:
    from scripts.production import staff

    try:
        return staff.initial_snapshot()
    except (staff.StaffUnreadable, conf.Unusable):
        try:
            return staff.local_snapshot()
        except (staff.StaffUnreadable, conf.Unusable):
            return staff.StaffSnapshot(())


def _require_available_profile(keys: Sequence[str], staff_id: str = "", *, test_member: bool | None = None,
                               selector: str = "", operation: str = "",
                               test_destination_only: bool = False) -> None:
    from scripts.production import staff

    named_keys = tuple(key for key in keys if key not in ROLE_DEFAULT_KEYS and key != "worker.model")
    if test_member is None and (staff_id or named_keys):
        record = _profile_staff_snapshot()
        row = record.by_member_reference(staff_id) if staff_id else None
        if row is None:
            named_keys = _test_profile_keys(named_keys, record)
            test_member = bool(named_keys)
        else:
            test_member = is_test_kind(row.kind)
    if not test_member:
        return
    pending = staff.pending_profile_owner(named_keys, staff.StaffId(staff_id), selector, operation=operation,
                                          test_destination_only=test_destination_only)
    if pending:
        raise ProfileChangePending(f"profile change pending for {', '.join(pending)}")


def resolve_profile_owner(role: str, selector: str,
                          record: staff.StaffSnapshot) -> RoleDefaultOwner | AdHocProfileOwner | EnrolledProfileOwner:
    """Resolve a selector to a verified member or an exact ad hoc profile."""
    from scripts.production import staff

    kind, task = _role_task(role, "")
    if not selector:
        return RoleDefaultOwner(_role_default_key(kind, task), task)
    if kind in ("designer", "reviewer"):
        key = f"{kind}.{registry_rows.encode_component(selector)}.model"
        return AdHocProfileOwner(key, selector)
    if kind not in ("producer", "showrunner", "unit", "worker"):
        raise ValueError(f"unknown profile role {role!r}")
    members = (*staff.active(record, kind), *staff.active(record, staff_kind(kind, test=True)))
    selected = record.by_member_reference(selector)
    owner = (selected if selected is not None and base_kind(selected.kind) == kind
             and (is_test_kind(selected.kind) or selected in members) else None)
    if owner is None:
        candidates = (*members, *(row for row in record.rows
                       if is_test_kind(row.kind) and base_kind(row.kind) == kind and row not in members))
        if kind == "unit" and "/" in selector:
            parent_name, _, name = selector.rpartition("/")
            matches = [row for row in candidates if row.name == name
                       and (parent := record.parent_of(row)) is not None and parent.name == parent_name]
            if not matches and parent_name and name:
                address = registry_rows.RoleKey("unit", (parent_name, name), "model")
                if _unowned_test_unit_address(address, record):
                    _require_available_profile((address.encoded(),), test_member=True, test_destination_only=True)
        else:
            matches = [row for row in candidates if row.name == selector]
        if len(matches) > 1:
            descriptions = [f"{_unit_address(record, row) if kind == 'unit' else row.name} ({row.id})"
                            for row in matches]
            raise ValueError(f"ambiguous {kind} {selector!r}: {', '.join(descriptions)}")
        if not matches:
            raise ValueError(f"no {kind} owns {selector!r}")
        owner = matches[0]
    if is_test_kind(owner.kind):
        _require_available_profile((), owner.id, test_member=True, selector=selector)
    parent = _unit_parent(record, owner) if kind == "unit" else record.parent_of(owner)
    parent_name = parent.name if parent is not None else ""
    if kind == "unit":
        namesakes = _unit_profile_namesakes(record, owner)
    else:
        namesakes = tuple(row for row in members if row.kind == owner.kind and row.name == owner.name)
        if owner not in namesakes:
            namesakes = (*namesakes, owner)
    unique_name = len(namesakes) == 1
    if kind == "worker":
        if not isinstance(owner.role, staff.KnownWorkerRole):
            raise ValueError(f"worker {owner.id} has no known pass")
        actual_task = _WORKER_TASKS.get(owner.role.value, "")
        if not actual_task or (task and task != actual_task):
            raise ValueError(f"worker {owner.id} does not own pass {task or owner.role.value}")
        task = actual_task
    elif kind != "unit" and not unique_name:
        raise ValueError(f"{kind} name {owner.name!r} has multiple owners")
    keys = _profile_keys(kind, owner.name, parent_name, owner.id, task, unique_name)
    key = keys[-2] if kind == "unit" and unique_name else keys[0]
    legacy_unit_keys: tuple[str, ...] = ()
    if owner.kind == "test_unit":
        assert parent is not None
        key = _test_unit_profile_key(owner.id)
        legacy_unit_keys = _test_unit_legacy_keys(record, owner, parent, unique_name)
    revision = _revision(kind, str(owner.id), owner.name, parent_name,
                         str(parent.id) if parent else "", task, *(sorted(str(row.id) for row in namesakes)))
    return EnrolledProfileOwner(key, owner.name, parent_name, str(owner.id), task, revision, unique_name, owner.kind,
                                legacy_unit_keys)


def prospective_unit_owner(name: str, parent_id: str, launch_intent: str,
                           record: staff.StaffSnapshot) -> ProspectiveUnitOwner:
    """Bind an unclaimed unit address to its verified parent and launch intent."""
    from scripts.production import staff

    if not launch_intent:
        raise ValueError("a prospective unit requires a launch intent")
    parent = record.by_id(staff.StaffId(parent_id))
    if parent is None or base_kind(parent.kind) != "showrunner" or parent not in staff.active(record, parent.kind):
        raise ValueError(f"no showrunner owns {parent_id!r}")
    kind = staff.admission_kind("unit", name, parent_kind=parent.kind)
    namesakes = [row for row in staff.active(record, kind) if row.name == name]
    if any(record.parent_of(row) == parent for row in namesakes):
        raise ValueError(f"unit address {parent.name}/{name} is already claimed")
    keys = _profile_keys("unit", name, parent.name, "", "", not namesakes)
    addresses = tuple((_unit_address(record, row), row) for row in namesakes)
    existing_keys = tuple(_profile_keys("unit", row.name, address.removesuffix(f"/{row.name}"),
                                        row.id, "", False)[0] for address, row in addresses)
    revision = _revision(parent_id, parent.name, name, launch_intent,
                         *(sorted(f"{row.id}:{address}" for address, row in addresses)))
    isolated = is_test_kind(parent.kind) and any(row.name == name for row in staff.active(record, "unit"))
    key = _test_unit_prospective_key(parent_id, name) if isolated else keys[-2]
    return ProspectiveUnitOwner(key, name, parent.name, revision, not namesakes, launch_intent,
                                existing_keys, tuple(f"{address} ({row.id})" for address, row in addresses), parent.kind,
                                isolated)


def _owner_profile_keys(role: str, task: str, owner: ProfileOwner) -> tuple[str, ...]:
    if isinstance(owner, RoleDefaultOwner):
        return (_role_default_key(role, owner.task or task),)
    if isinstance(owner, AdHocProfileOwner):
        return _profile_keys(role, owner.name, "", "", task, False)
    if isinstance(owner, ProspectiveUnitOwner):
        if owner.isolated:
            return owner.key, "unit.model"
        return _profile_keys(role, owner.name, owner.parent, "", task, owner.unique_name)
    if owner.kind == "test_unit":
        return owner.key, *owner.legacy_unit_keys, "unit.model"
    return _profile_keys(role, owner.name, owner.parent, owner.staff_id, owner.task or task, owner.unique_name)


def resolve_owned_profile(owner: ProfileOwner, snapshot: LaunchModelConfiguration | RegistryEditBase) -> ResolvedProfile:
    """Resolve a profile with the owner's verified addresses and worker pass."""
    role = registry_rows.parse_role_key(owner.key).role
    keys = _owner_profile_keys(role, "", owner)
    _require_owned_profile_available(keys, owner)
    return _resolve_profile_keys(role, keys, snapshot)


def resolve_profile(role: str, name: str, parent: str, staff_id: str, task: str,
                    snapshot: LaunchModelConfiguration | RegistryEditBase, *,
                    kind: staff.Kind | None = None,
                    requested_family: Literal["claude", "codex", "assigned"] = "assigned") -> ResolvedProfile:
    """Resolve the selected row, or its legacy equivalent, against one snapshot."""
    role, task = _role_task(role, task)
    keys = _profile_keys(role, name, parent, staff_id, task, False)
    if kind == "test_unit" and staff_id:
        keys = (_test_unit_profile_key(staff_id), "unit.model")
    _require_available_profile(keys, staff_id, test_member=is_test_kind(kind) if kind is not None else None)
    return _resolve_profile_keys(role, keys, snapshot, requested_family=requested_family)


def _resolve_profile_keys(role: str, keys: tuple[str, ...],
                          snapshot: LaunchModelConfiguration | RegistryEditBase, *,
                          requested_family: Literal["claude", "codex", "assigned"] = "assigned") -> ResolvedProfile:
    launch_task = ROLE_LAUNCH_TASKS[keys[-1]]
    saved = _role_settings(snapshot)
    approved = registry_rows.approved_role_form(snapshot.text)
    selected, key, active_family = _select_role_profile(keys, saved, requested_family, approved=approved)
    if selected is not None:
        profile = selected
    elif active_family:
        raise ValueError(f"{launch_task}: no configured {requested_family} model")
    else:
        rows = {(row.section, row.key): row.value for row in snapshot.rows if row.key}
        if role == "producer":
            key = ".".join(PRODUCER_PROFILE_ROW)
            profile = parse_producer_profile(rows.get(PRODUCER_PROFILE_ROW, ""))
        else:
            section, _, subtask = launch_task.partition(".")
            family = rows.get(("assignments", launch_task)) or rows.get(("assignments", section))
            if family not in ("claude", "codex"):
                raise ValueError(f"{launch_task}: missing or invalid family")
            key = f"{section}.{family}.{subtask}"
            model, separator, effort = rows.get((f"{section}.{family}", subtask), "").partition(":")
            if not model or (separator and not effort) or ":" in effort:
                raise ValueError(f"{key}: expected a model or model:effort")
            profile = role_profile(family, model, effort)
    settings = _resolve_settings(
        snapshot, '_agents_resolve_pair "$2" "$3" "$4" "$5"',
        [launch_task, profile.family, profile.model_pair(), key], key,
        role_tier=_profile_launch_tier(snapshot, launch_task, keys, saved=saved))
    expanded = next((row.value for row in reversed(snapshot.rows)
                     if (row.section, row.key) == ("claude.families", profile.model)), settings.model)
    if profile.family != "claude":
        expanded = settings.model
    return ResolvedProfile(profile, key, expanded, snapshot.revision, settings)


def _role_settings(snapshot: ConfigurationSources) -> dict[str, str]:
    return {row.key: row.value for row in snapshot.rows if row.section == "roles" and row.key}


def _settings_at_profile_keys(saved: Mapping[str, str], keys: tuple[str, ...],
                              setting: registry_rows.RoleSettingName) -> Generator[RoleSettingValue]:
    if not keys:
        return
    if keys[-1].startswith("worker.") and keys[-1] != "worker.model":
        keys = (*keys, "worker.model")
    for key in keys:
        address = registry_rows.parse_role_key(key)
        selected = address._replace(setting=setting).encoded()
        if selected in saved:
            yield RoleSettingValue(saved[selected], selected)


def _profile_setting(keys: tuple[str, ...], snapshot: ConfigurationSources) -> RoleSettingValue | RoleSettingAbsent:
    return _setting_at_profile_keys(snapshot, keys, "model")


def _setting_at_profile_keys(snapshot: ConfigurationSources, keys: tuple[str, ...],
                             setting: registry_rows.RoleSettingName) -> RoleSettingValue | RoleSettingAbsent:
    return next(_settings_at_profile_keys(_role_settings(snapshot), keys, setting), RoleSettingAbsent())


def _select_role_profile(keys: tuple[str, ...], saved: Mapping[str, str], family: str, *, approved: bool,
                         ) -> tuple[RoleProfile | None, str, str]:
    active_family = ""
    for setting in _settings_at_profile_keys(saved, keys, "model"):
        profiles = parse_role_profiles(setting.value)
        active_family = active_family or profiles[0].family
        for profile in profiles:
            if family in ("assigned", profile.family):
                return profile, setting.key, active_family
        if not approved:
            break
    return None, "", active_family


def _shell_role_profile(configuration: LaunchModelConfiguration, arguments: Arguments) -> str:
    """Resolve the profile and tier for one shell launch from its snapshot."""
    task = arguments.task
    default_key = (arguments.role_default_key
                   or next((key for key, name in ROLE_READ_TASKS.items() if name == task), ""))
    if arguments.role_key:
        selected = registry_rows.parse_role_key(arguments.role_key)
        selected_key = selected.encoded()
        if selected.setting != "model":
            raise ValueError(f"{arguments.role_key}: expected a model key")
        if not task and selected_key in ROLE_READ_TASKS:
            default_key = selected_key
        elif not default_key:
            default_key = registry_rows.RoleKey(selected.role, (), "model").encoded()
        task = task or ROLE_READ_TASKS.get(default_key, "")
        default = registry_rows.parse_role_key(default_key)
        if not task or selected.role != default.role or ROLE_READ_TASKS.get(default_key) != task:
            raise ValueError(f"{arguments.role_key}: profile does not match {default_key}")
        if selected_key in (default_key, "worker.model"):
            keys = (selected_key,)
        elif selected.role == "unit" and selected.components:
            parent = selected.components[0] if len(selected.components) == 2 else ""
            keys = _profile_keys("unit", selected.components[-1], parent, "", "", arguments.unique_name)
        else:
            keys = (selected_key, default_key)
    else:
        keys = (default_key,) if default_key else ()
    saved = _role_settings(configuration)
    approved = registry_rows.approved_role_form(configuration.text)
    profile, key, active_family = _select_role_profile(keys, saved, arguments.family or "assigned", approved=approved)
    if not active_family:
        assignments = {row.key: row.value for row in configuration.rows if row.section == "assignments" and row.key}
        active_family = assignments.get(task) or assignments.get(task.partition(".")[0], "")
    family, pair = (profile.family, profile.model_pair()) if profile is not None else ("", "")
    tier_keys = (default_key,) if not approved and arguments.family and not key and default_key else keys
    tier = _profile_launch_tier(configuration, task, tier_keys, saved=saved)
    fields = {"task": task, "family": family, "active_family": active_family, "pair": pair, "key": key, "tier": tier}
    return "".join(f"_role_profile_{name}={shlex.quote(value)}\n" for name, value in fields.items())


class ProfileEditScope(NamedTuple):
    keys: tuple[str, ...]
    launch_tasks: tuple[str, ...]
    addresses: tuple[tuple[str, str], ...]
    named_profile_roles: tuple[str, ...] = ()


class ConditionalProfileRows(NamedTuple):
    snapshot: RegistryEditBase
    scope: ProfileEditScope
    changes: tuple[registry_rows.RowChange, ...]


class ConditionalGroupProfileEdit(NamedTuple):
    rows: ConditionalProfileRows


class ConditionalProfileEdit(NamedTuple):
    owner: ProfileOwner
    key: str
    rows: ConditionalProfileRows
    result: ResolvedProfile


class SelectProfileOverride(NamedTuple):
    """Select the current named override for removal."""


REMOVE_PROFILE_OVERRIDE = SelectProfileOverride()


class RemoveProfileOverride(NamedTuple):
    """Remove the exact key from the prior preview."""

    key: str


class ConditionalUnitRekey(NamedTuple):
    owner: ProspectiveUnitOwner
    rows: ConditionalProfileRows
    result: ResolvedProfile


def is_named_profile_key(key: str, role: str) -> bool:
    return key.startswith(role + ".") and key.endswith(".model") and key not in ROLE_DEFAULT_KEYS and bool(
        registry_rows.parse_role_key(key).components)


def has_named_profile(owner: EnrolledProfileOwner, snapshot: LaunchModelConfiguration | RegistryEditBase) -> bool:
    role = registry_rows.parse_role_key(owner.key).role
    keys = _owner_profile_keys(role, owner.task, owner)[:-1]
    setting = _profile_setting(keys, snapshot)
    return isinstance(setting, RoleSettingValue) and setting.key in keys


def _owner_for_role_key(key: registry_rows.RoleKey) -> ProfileOwner:
    encoded = key.encoded()
    if encoded in ROLE_DEFAULT_KEYS:
        return RoleDefaultOwner(encoded, key.components[0] if key.role == "worker" else "")
    from scripts.production import staff

    if key.role in ("designer", "reviewer") and key.components:
        return AdHocProfileOwner(encoded, key.components[0])
    record = staff.initial_snapshot()
    if key.role == "unit" and key.components:
        member = _named_profile_member(key, record)
        if member is None or not is_test_kind(member.kind):
            raise ValueError(f"{encoded}: named unit profiles require a test role")
        selector = member.id
    elif key.components:
        selector = key.components[0]
    else:
        raise ValueError(f"{encoded}: expected a default or named profile")
    owner = resolve_profile_owner(key.role, selector, record)
    if isinstance(owner, EnrolledProfileOwner) and not is_test_kind(owner.kind):
        raise ValueError(f"{encoded}: named {key.role} profiles require a test role")
    return owner


def _profile_preconditions(text: str, scope: ProfileEditScope) -> dict[tuple[str, str], str]:
    addresses = set(scope.addresses)
    role_keys = {setting for key in scope.keys for setting in registry_rows.parse_role_key(key).settings()}
    option_sections: set[str] = set()
    for launch_task in scope.launch_tasks:
        section, _, subtask = launch_task.partition(".")
        addresses.update((("assignments", section), ("assignments", launch_task),
                          (f"{section}.claude", subtask), (f"{section}.codex", subtask)))
        option_sections.add(f"{section}.options")
        if section == "producer_defaults":
            addresses.add(PRODUCER_PROFILE_ROW)
    return {address: value for address, value in registry_rows.role_values(text).items()
            if (address[0] == "roles" and address[1] in role_keys)
            or (address[0] == "roles" and any(is_named_profile_key(address[1], role) for role in scope.named_profile_roles))
            or address[0] in ("claude.agents", "claude.families", "codex.agents", "codex.families")
            or address in addresses or address[0] in option_sections}


def _edit_profiles(text: str, changes: tuple[registry_rows.RowChange, ...]) -> str:
    return registry_rows.replay_role_edits(text, changes) if changes else text


def _unit_rekey_rows(owner: ProspectiveUnitOwner, snapshot: LaunchModelConfiguration | RegistryEditBase,
                     keys: tuple[str, ...]) -> ConditionalProfileRows:
    changes: tuple[registry_rows.RowChange, ...] = ()
    if not owner.unique_name and not owner.isolated:
        bare = f"unit.{registry_rows.encode_component(owner.name)}.model"
        keys = (*keys, bare, *owner.existing_unit_keys)
        parsed = registry_rows.parse_role_key(bare)
        if any(row.section == "roles" and row.key in parsed.settings() for row in snapshot.rows):
            if len(owner.existing_unit_keys) != 1:
                raise ValueError(f"ambiguous role key {bare}: {', '.join(owner.competing_units)}")
            changes = tuple(registry_rows.move_role_rows(snapshot.text, parsed,
                registry_rows.parse_role_key(owner.existing_unit_keys[0]), role_first=roles_configured(snapshot)))
    return ConditionalProfileRows(RegistryEditBase(*snapshot), ProfileEditScope(keys, (ROLE_LAUNCH_TASKS["unit.model"],), ()),
                                  changes)


def proposed_profile_configuration(edit: ConditionalProfileRows) -> LaunchModelConfiguration:
    """Read the candidate rows with the same catalog as the edit."""
    base = edit.snapshot
    text = _edit_profiles(base.text, edit.changes)
    return LaunchModelConfiguration(base.path, text, registry_rows.configuration_rows(text), base.cli, base.frozen_catalog)


def _profile_after_edit(edit: ConditionalProfileRows, role: str, keys: tuple[str, ...]) -> ResolvedProfile:
    return _resolve_profile_keys(role, keys, proposed_profile_configuration(edit))


def prepare_unit_rekey(owner: ProspectiveUnitOwner,
                       snapshot: LaunchModelConfiguration | RegistryEditBase) -> ConditionalUnitRekey:
    """Preserve an existing unit's bare profile before a namesake enrolls."""
    keys = _owner_profile_keys("unit", "", owner)
    edit = _unit_rekey_rows(owner, snapshot, keys)
    return ConditionalUnitRekey(owner, edit, _profile_after_edit(edit, "unit", keys))


def apply_unit_rekey(edit: ConditionalUnitRekey,
                     current_owner: ProspectiveUnitOwner | Callable[[], ProspectiveUnitOwner]) -> SavedRegistry:
    """Check enrollment and registry preconditions before moving rows."""
    return _apply_profile_rows(edit.rows, edit.owner.key, lambda: _require_profile_owner(edit.owner, current_owner))


def matches_profile_ownership(path: Path, transitions: Sequence[staff.ProfileRowTransition], *, after: bool) -> bool:
    from scripts.production import staff

    text = conf_reads.read_text(path)
    values = registry_rows.values(text) | registry_rows.role_values(text)
    return all(staff.profile_row_presence(values.get((row.section, row.key))) == (row.after if after else row.before)
               for row in transitions)


def publish_profile_ownership(path: Path, transitions: tuple[staff.ProfileRowTransition, ...],
                              operation: str, members: Sequence[str],
                              already_published: Callable[[], bool]) -> str:
    """Publish one conditional edit and return the revision of the saved registry."""
    from scripts.production import staff

    text = conf_reads.read_text(path)
    changes = tuple(registry_rows.RowChange(row.section, row.key,
                                          f"{row.key}={row.after.value}" if isinstance(row.after, staff.ProfileRowPresent) else "")
                    for row in transitions if row.before != row.after)
    if not changes:
        if not matches_profile_ownership(path, transitions, after=False):
            raise staff.ProfileRowsChanged("profile rows changed")
        return _revision(text)
    addresses = tuple((row.section, row.key) for row in transitions)
    before = tuple(row.before for row in transitions)
    after = tuple(row.after for row in transitions)

    def edit_latest(latest: str) -> str:
        if already_published():
            return latest
        values = registry_rows.values(latest) | registry_rows.role_values(latest)
        found = tuple(staff.profile_row_presence(values.get(address)) for address in addresses)
        if found == after:
            return latest
        if found != before:
            raise staff.ProfileRowsChanged("profile rows changed")
        return _edit_profiles(latest, changes)

    confirmed_revision = ""

    def confirm(revision: str) -> None:
        nonlocal confirmed_revision
        confirmed_revision = revision

    saved = save_registry(path, text, _edit_profiles(text, changes), f"move role profiles {operation}",
                          edit_latest=edit_latest, publish_conditionally=True, profile_operation=operation,
                          confirm_revision=confirm)
    if saved.publication in (RegistryPublication.DEFERRED, RegistryPublication.UNCONFIRMED):
        raise OSError(f"profile publication pending for {', '.join(members)}: {saved.detail}")
    return confirmed_revision if saved.publication == RegistryPublication.SHARED else _revision(saved.text)


def _require_owned_profile_available(keys: Sequence[str], owner: ProfileOwner) -> None:
    if isinstance(owner, EnrolledProfileOwner):
        _require_available_profile(keys, owner.staff_id, test_member=is_test_kind(owner.kind))
    elif isinstance(owner, ProspectiveUnitOwner):
        _require_available_profile(keys, test_member=is_test_kind(owner.parent_kind))
    elif isinstance(owner, AdHocProfileOwner):
        _require_available_profile(keys)


def prepare_profile_edit(role: str, owner: ProfileOwner, task: str,
                         snapshot: LaunchModelConfiguration | RegistryEditBase,
                         replacement: RoleProfile | SelectProfileOverride | RemoveProfileOverride, *,
                         write_key: str = "") -> ConditionalProfileEdit:
    """Prepare a row edit with its registry and ownership preconditions."""
    role, task = _role_task(role, task)
    keys = _owner_profile_keys(role, task, owner)
    _require_owned_profile_available(keys, owner)
    launch_task = ROLE_LAUNCH_TASKS[keys[-1]]
    rows = registry_rows.role_values(snapshot.text)
    key = (replacement.key if isinstance(replacement, RemoveProfileOverride) else
           write_key or next((key for key in keys[:-1] if ("roles", key) in rows), owner.key))
    if key not in keys:
        raise ValueError(f"profile owner does not own {key!r}")
    if isinstance(replacement, RoleProfile) and isinstance(owner, EnrolledProfileOwner) and owner.kind == "test_unit":
        key = owner.key
    if not isinstance(replacement, RoleProfile) and key == keys[-1]:
        raise ValueError("removing an override requires a named profile")
    checks = keys
    changes: tuple[registry_rows.RowChange, ...] = ()
    if role == "worker":
        checks = (*checks, "worker.model")
    if isinstance(owner, ProspectiveUnitOwner):
        rekey = _unit_rekey_rows(owner, snapshot, keys)
        checks, changes = rekey.scope.keys, rekey.changes
    section, stored_key = registry_rows.role_write_address(registry_rows.parse_role_key(key),
        role_first=roles_configured(snapshot), approved=registry_rows.approved_role_form(snapshot.text))
    line = ""
    if isinstance(replacement, RoleProfile):
        value = replacement.value()
        if registry_rows.approved_role_form(snapshot.text) and not isinstance(owner, ProspectiveUnitOwner):
            current = _profile_setting(keys, snapshot)
            if isinstance(current, RoleSettingValue):
                value = _replace_active_profile(current.value, replacement)
        line = f"{stored_key}={value}"
    changes = (*changes, registry_rows.RowChange(section, stored_key, line))
    scope = ProfileEditScope(checks, (launch_task,), ())
    edit = ConditionalProfileRows(RegistryEditBase(*snapshot), scope, changes)
    return ConditionalProfileEdit(owner, key, edit, _profile_after_edit(edit, role, keys))


def _require_profile_owner(expected: ProfileOwner, current: ProfileOwner | Callable[[], ProfileOwner]) -> None:
    if expected != (current() if callable(current) else current):
        raise ValueError(f"ownership of {expected.key} changed after preview")


def apply_profile_edit(edit: ConditionalProfileEdit,
                       current_owner: ProfileOwner | Callable[[], ProfileOwner]) -> SavedRegistry:
    """Check the frozen target under the registry lock before applying its edit."""
    return _apply_profile_rows(edit.rows, edit.key, lambda: _require_profile_owner(edit.owner, current_owner))


def apply_pilot_profile_edit(edit: ConditionalProfileEdit,
                             current_owner: Callable[[], ProspectiveUnitOwner]) -> SavedRegistry:
    """Publish only a new test unit profile on the shared branch."""
    owner, pilot = _pilot_profile_edit(edit)
    return publish_pilot_profile(edit.rows.snapshot.path, owner, pilot.triple,
                                 freeze_pilot_preconditions(edit), current_owner)


class PilotWritePreconditions(NamedTuple):
    """The registry rows that must match the original pilot preview."""

    rows: tuple[tuple[str, str, str], ...]


def freeze_pilot_preconditions(edit: ConditionalProfileEdit) -> PilotWritePreconditions:
    values = _profile_preconditions(edit.rows.snapshot.text, edit.rows.scope)
    return PilotWritePreconditions(tuple((section, key, value) for (section, key), value in sorted(values.items())))


def publish_pilot_profile(registry: Path, owner: ProspectiveUnitOwner, triple: RoleProfile,
                          expected: PilotWritePreconditions,
                          current_owner: Callable[[], ProspectiveUnitOwner]) -> SavedRegistry:
    """Apply a pilot intent with the preconditions saved before its first write."""
    if not is_test_kind(owner.parent_kind):
        raise ValueError("pilot publication requires a prospective test unit and test parent")
    pilot = PilotProfilePublication(owner.key, triple, owner.launch_intent)
    path, target = _pilot_repository(registry)
    keys = _owner_profile_keys("unit", "", owner)
    if not owner.unique_name and not owner.isolated:
        keys = (*keys, f"unit.{registry_rows.encode_component(owner.name)}.model", *owner.existing_unit_keys)
    scope = ProfileEditScope(keys, (ROLE_LAUNCH_TASKS["unit.model"],), ())
    values = {(section, key): value for section, key, value in expected.rows}

    def revalidate(latest: str) -> str:
        _require_profile_owner(owner, current_owner)
        if _profile_preconditions(latest, scope) != values:
            raise ValueError(f"configuration for {pilot.key} changed after preview")
        return _edit_profiles(latest, (pilot.row(latest),))

    return _save_conditional_registry(target, path, pilot.description, revalidate, pilot=pilot)


def prepare_pilot_profile_edit(owner: ProspectiveUnitOwner, snapshot: RegistryEditBase,
                               replacement: RoleProfile) -> ConditionalProfileEdit:
    """Resolve the candidate and check the target before saving an intent."""
    edit = prepare_profile_edit("unit", owner, "", snapshot, replacement)
    _ = _pilot_profile_edit(edit)
    return edit


def _pilot_profile_edit(edit: ConditionalProfileEdit) -> tuple[ProspectiveUnitOwner, PilotProfilePublication]:
    owner = edit.owner
    if (not isinstance(owner, ProspectiveUnitOwner)
            or not is_test_kind(owner.parent_kind)):
        raise ValueError("pilot publication requires a prospective test unit and test parent")
    pilot = PilotProfilePublication(owner.key, edit.result.triple, owner.launch_intent)
    values = registry_rows.role_values(edit.rows.snapshot.text)
    if (edit.key != owner.key or edit.rows.changes != (pilot.row(edit.rows.snapshot.text),)
            or any(("roles", key) in values for key in registry_rows.parse_role_key(edit.key).settings())):
        raise ValueError(f"{edit.key}: the pilot requires an absent override")
    return owner, pilot


def prepare_group_profile_edit(targets: tuple[RoleDefaultOwner, ...], snapshot: RegistryEditBase,
                               changes: tuple[registry_rows.RowChange, ...], *,
                               role: str) -> ConditionalGroupProfileEdit:
    """Prepare the group defaults for one conditional save."""
    keys = tuple(owner.key for owner in targets)
    checks = (*keys, "worker.model") if any(key.startswith("worker.") for key in keys) else keys
    scope = ProfileEditScope(checks, tuple(ROLE_LAUNCH_TASKS[key] for key in keys),
                             tuple((change.section, change.key) for change in changes), (role,))
    return ConditionalGroupProfileEdit(ConditionalProfileRows(snapshot, scope, changes))


def apply_group_profile_edit(edit: ConditionalGroupProfileEdit) -> SavedRegistry:
    """Check and save all changes to the group defaults together."""
    return _apply_profile_rows(edit.rows, "group defaults")


def _apply_profile_rows(edit: ConditionalProfileRows, label: str,
                        verify_owner: Callable[[], None] | None = None) -> SavedRegistry:
    base = edit.snapshot
    desired = _edit_profiles(base.text, edit.changes)
    expected = _profile_preconditions(base.text, edit.scope)
    desired_rows = _profile_preconditions(desired, edit.scope)

    def revalidate(latest: str) -> str:
        if verify_owner is not None:
            verify_owner()
        current = _profile_preconditions(latest, edit.scope)
        if current == desired_rows:
            intended = _edit_profiles(latest, edit.changes)
            return intended if registry_rows.values(intended) != registry_rows.values(latest) else latest
        if current != expected:
            raise ValueError(f"configuration for {label} changed after preview")
        return _edit_profiles(latest, edit.changes)

    return save_registry(base.path, base.text, desired, f"update role profile {label}",
                         edit_latest=revalidate, publish_conditionally=True)


def producer_launch_settings(*, name: str = "", staff_id: str = "", kind: staff.Kind | None = None,
                             configuration: LaunchModelConfiguration | FreshLaunchConfiguration =
                             FRESH_LAUNCH_CONFIGURATION) -> LaunchSettings:
    """Read a named producer's profile or the producer default."""
    if isinstance(configuration, FreshLaunchConfiguration):
        configuration = launch_snapshot()
    if registry_rows.approved_role_form(configuration.text) or producer_profile_is_bound(name, configuration, kind=kind):
        return resolve_profile("producer", name, "", staff_id, "", configuration, kind=kind).settings
    if isinstance(role_setting(configuration, "producer", "", "model"), RoleSettingValue):
        return resolve_profile("producer", "", "", "", "", configuration).settings
    value = next((row.value for row in reversed(configuration.rows)
                  if (row.section, row.key) == PRODUCER_PROFILE_ROW), "")
    context = ".".join(PRODUCER_PROFILE_ROW)
    try:
        profile = parse_producer_profile(value)
    except ValueError as error:
        raise ValueError(f"invalid launch settings for {context}: {error}") from error
    settings = _resolve_settings(
        configuration,
        'AGENT_FAMILY="$4"; _agents_validate_pair "$2.$3" "$4" "$5" && _agents_resolve_service_tier "$2.$3" "$4"',
        [*PRODUCER_PROFILE_ROW, profile.family, profile.model_pair()], context,
        role_tier=_role_launch_tier(configuration, context))
    if settings.effort == "unset":
        raise ValueError(f"{configuration.path}: {context}: missing effort")
    return settings


def producer_profile_is_bound(name: str, configuration: LaunchModelConfiguration, *, kind: staff.Kind | None = None) -> bool:
    """Check whether the producer has a named model row."""
    if not name:
        return False
    keys = _profile_keys("producer", name, "", "", "", False)
    approved = registry_rows.approved_role_form(configuration.text)
    if not approved:
        if kind is None:
            member = _named_profile_member(registry_rows.parse_role_key(keys[0]), _profile_staff_snapshot())
            if member is None:
                return False
            kind = member.kind
        if not is_test_kind(kind):
            return False
    setting = _profile_setting(keys, configuration)
    return isinstance(setting, RoleSettingValue) and (setting.key == keys[0] or not approved)


def launch_snapshot(environment: Mapping[str, str] | None = None) -> LaunchModelConfiguration:
    """Read the configuration of one launch: the inherited operation snapshot, or models.conf once."""
    return LaunchModelConfiguration(*_snapshot(
        os.environ if environment is None else environment, OPERATION_ENVIRONMENT[0], registry_path(environment)))


def current_launch_snapshot() -> LaunchModelConfiguration:
    """Read the current registry from disk for a configured staff start."""
    return LaunchModelConfiguration(*_snapshot(os.environ, "", registry_path()))


def optional_launch_snapshot(environment: Mapping[str, str] | None = None) -> LaunchModelConfiguration:
    """Read the configuration when the launch already has its model."""
    try:
        return launch_snapshot(environment)
    except (OSError, ValueError) as error:
        detail = " ".join(str(error).splitlines())
        print(f"anomaly: cannot read the model registry: {detail}. Use the supplied model and omit the registry window.",
              file=sys.stderr)
        return UnreadableLaunchModelConfiguration(registry_path(environment), "", ())


def launch_settings(section: str, key: str, family: Literal["claude", "codex", "assigned"] = "assigned", *,
                    configuration: LaunchModelConfiguration | FreshLaunchConfiguration = FRESH_LAUNCH_CONFIGURATION,
                    ) -> LaunchSettings:
    """Read launch settings through the existing shell resolver.

    A named family reads that family's row; a writer passes its candidate text.
    """
    if isinstance(configuration, FreshLaunchConfiguration):
        configuration = launch_snapshot()
    if section == "cli":
        return _cli_launch_settings(key, family, configuration)
    task = f"{section}.{key}"
    role_key = next((role for role, read_task in ROLE_READ_TASKS.items() if read_task == task), "")
    if role_key and roles_configured(configuration):
        keys = (role_key,)
        saved = _role_settings(configuration)
        approved = registry_rows.approved_role_form(configuration.text)
        profile, selected, active_family = _select_role_profile(keys, saved, family, approved=approved)
        if profile is not None:
            return _resolve_settings(configuration, '_agents_resolve_pair "$2" "$3" "$4" "$5"',
                                     [task, profile.family, profile.model_pair(), role_key], selected,
                                     role_tier=_profile_launch_tier(configuration, task, keys, saved=saved))
        if approved and active_family:
            raise ValueError(f"{task}: no configured {family} model")
    resolver = 'agents_resolve "$2.$3"' if family == "assigned" else '_agents_resolve_in_family "$2.$3" "$4"'
    resolver_arguments: list[str] = [] if family == "assigned" else [family]
    settings = _resolve_settings(configuration, resolver, [section, key, *resolver_arguments],
                                 task, role_tier=_role_launch_tier(configuration, task))
    if not settings.effort or settings.effort == "unset":
        raise ValueError(f"{configuration.path}: {section}.{key}: missing effort")
    return settings


def worker_launch_settings(role: str, family: Literal["claude", "codex", "assigned"] = "assigned", *,
                           configuration: LaunchModelConfiguration) -> LaunchSettings:
    """Read the configured worker pass or held design role."""
    section, key = ("design_roles", role.removeprefix("astra-")) if role.startswith("astra-") else ("direct", role)
    return launch_settings(section, key, family, configuration=configuration)


def _cli_launch_settings(key: str, family: Literal["claude", "codex", "assigned"],
                         configuration: LaunchModelConfiguration, *, host_name: str | None = None) -> LaunchSettings:
    selected = cli_family(key, configuration, host_name=host_name) if family == "assigned" else family
    setting = f"{key}.{selected}.model"
    pair = _cli_value(setting, configuration, host_name=host_name)
    tier = _cli_tier(key, configuration, host_name=host_name) if selected == "codex" else ""
    return _resolve_settings(configuration,
                             'local_cli_service_tier="$5"; _agents_resolve_pair "$2" "$3" "$4"',
                             [f"cli.{key}", selected, pair, tier], f"cli.{setting}")


def _cli_config(configuration: LaunchModelConfiguration | RegistryEditBase) -> conf.ConfigRead:
    cli = configuration.cli
    if isinstance(cli, UncapturedCliConfiguration):
        return conf.read("cli")

    def captured(_source: Path) -> conf.ConfigurationBytes:
        return conf.ConfigurationBytes(cli.text.encode(), conf.ConfigurationStamp(0, 0, 0, 0))

    config = conf.read(cli.path, load=captured)
    return replace(config, repository_allowed=False) if configuration.frozen_catalog else config


def _cli_setting_key(config: conf.ConfigRead, key: str, host_name: str | None) -> str:
    if host_name is None:
        return config.effective_key(key)
    if isinstance(config.settings, dict):
        return conf.effective_key(config.settings, key, host_name=host_name)
    return key


def _cli_setting_text(config: conf.ConfigRead, key: str, configuration: ConfigurationSources,
                      host_name: str | None) -> str:
    if host_name is None:
        return config.text(key, recover_invalid=not configuration.frozen_catalog)
    return config.value(_cli_setting_key(config, key, host_name), str, recover_invalid=False,
                        host_override=conf.HostOverride.IGNORED)


def _cli_tier(key: str, configuration: LaunchModelConfiguration | RegistryEditBase, *,
              host_name: str | None = None) -> str:
    config = _cli_config(configuration)
    tier_key = f"{key}.codex.service_tier"
    if _cli_setting_key(config, tier_key, host_name) in config.keys():
        return _cli_setting_text(config, tier_key, configuration, host_name)
    return ""


def _cli_value(key: str, configuration: LaunchModelConfiguration, *, host_name: str | None = None,
               require_saved_key: bool = False) -> str:
    config = _cli_config(configuration)
    if require_saved_key and configuration.frozen_catalog and _cli_setting_key(config, key, host_name) not in config.keys():
        raise ValueError(f"{key}: missing from the saved CLI configuration")
    token = _cli_launch_catalog.set(configuration)
    try:
        return _cli_setting_text(config, key, configuration, host_name)
    finally:
        _cli_launch_catalog.reset(token)


def cli_family(key: str, configuration: LaunchModelConfiguration | RegistryEditBase, *,
               host_name: str | None = None) -> Literal["claude", "codex"]:
    """Select the CLI family from the captured CLI choices or the legacy assignments."""
    config = _cli_config(configuration)
    candidates = (f"{key}.family", "family")
    for candidate in candidates:
        if _cli_setting_key(config, candidate, host_name) in config.keys():
            family = _cli_setting_text(config, candidate, configuration, host_name)
            break
    else:
        assignments = {row.key: row.value for row in configuration.rows if row.section == "assignments"}
        family = assignments.get(f"cli.{key}") or assignments.get("cli", "")
    if family not in ("claude", "codex"):
        raise ValueError(f"cli.{key}: no valid CLI family in {configuration.path}")
    return family


def worker_registry_tier(text: str) -> str:
    """Return the worker default without a pass override."""
    configuration = ConfigurationSources(registry_path(), text, registry_rows.configuration_rows(text))
    return _worker_registry_tier(configuration)


def _worker_registry_tier(configuration: ConfigurationSources) -> str:
    if roles_configured(configuration):
        setting = role_setting(configuration, "worker", "", "service_tier")
        if isinstance(setting, RoleSettingValue) and setting.value:
            return setting.value
    return next((row.value for row in reversed(configuration.rows)
                 if (row.section, row.key) == ("direct.options", "codex_service_tier")), "")


def codex_catalog_pins(configuration: LaunchModelConfiguration) -> Generator[tuple[str, str, str]]:
    """List the Codex models selected by the captured role and CLI settings."""
    rows = registry_rows.role_values(configuration.text)
    canonical_tasks = {task for role, task in ROLE_LAUNCH_TASKS.items() if ("roles", role) in rows
                       or (role.startswith("worker.") and ("roles", "worker.model") in rows)}
    for (section, key), value in rows.items():
        if section == "roles":
            role = registry_rows.parse_role_key(key)
            if role.setting != "model":
                continue
            for profile in parse_role_profiles(value):
                if profile.family == "codex":
                    yield key, profile.model_pair(), _role_pin_correction(role)
        elif section.endswith(".codex") and section != "cli.codex":
            function = section.removesuffix(".codex")
            task = f"{function}.{key}"
            family = rows.get(("assignments", task)) or rows.get(("assignments", function))
            if task not in canonical_tasks and family == "codex":
                yield task, value, _legacy_pin_correction(task)
        elif (section, key) == PRODUCER_PROFILE_ROW and "producer_defaults.model" not in canonical_tasks:
            family, _, pair = value.partition(":")
            if family == "codex" and pair:
                yield "producer", pair, "agents set-model producer <agent> <effort>"
    cli = configuration.cli.text if isinstance(configuration.cli, CliConfiguration) else ""
    settings = conf.settings(cli)
    config = _cli_config(configuration)
    for key in _configuration_cli_tasks(settings):
        try:
            family = cli_family(key, configuration)
        except ValueError:
            continue
        if family == "codex":
            task = f"cli.{key}"
            model = settings.get(config.effective_key(f"{key}.codex.model"))
            if model and model.value:
                yield task, model.value, _legacy_pin_correction(task)


def _legacy_pin_correction(task: str) -> str:
    return (f"/default_models {task} <agent>[:<effort>], or switch the family: "
            f"/default_models {task.partition('.')[0]} <family>")


def _role_pin_correction(key: registry_rows.RoleKey) -> str:
    if key.encoded() in ROLE_LAUNCH_TASKS or not key.components:
        return f"/default_models {ROLE_LAUNCH_TASKS.get(key.encoded(), key.role)} <agent>[:<effort>]"
    return f"agents set-model {key.role} <agent> <effort> --member {shlex.quote('/'.join(key.components))}"


COMPACT_WINDOWS = "compact_windows"


class AutomaticWindow(Enum):
    AUTO = autocompact.AUTO


CompactWindow = int | AutomaticWindow


def _compact_role_choices() -> str:
    """List registry keys with the configured display names."""
    from scripts.lib import names
    loaded = names.runtime_names()
    if not isinstance(loaded, names.Names):
        return ", ".join(COMPACT_ROLES)
    display = dict(showrunner=loaded.job("showrunner"), worker=loaded.job("worker"))
    return ", ".join(f"{key} ({display[key]})" if key in display and display[key] != key else key
                     for key in COMPACT_ROLES)


def compact_window_arguments(role: registry_rows.RoleKind, *, session_id: str = "", unit_window: str = "",
                             configuration: LaunchModelConfiguration | None = None,
                             instance: str | tuple[str, ...] = "", worker_kind: str = "",
                             member: staff.StaffRow | None = None, record: staff.StaffSnapshot | None = None,
                             profile_owner: ProfileOwner | None = None) -> list[str]:
    """Give the `--autocompact <tokens>` option for a Claude launch of `role`, or no option.

    Use a unit session's own record even when the registry is unreadable.
    An absent role key or the value `auto` leaves the window to Claude when the unit has no record.
    A bad value, or a key that names no role, prints one anomaly line.
    """
    configuration = optional_launch_snapshot() if configuration is None else configuration
    unknown = {row.key for row in configuration.rows if row.section == COMPACT_WINDOWS and row.key}
    for key in sorted(unknown):
        print(f"anomaly: {configuration.path}: {COMPACT_WINDOWS}.{key}: no role has this name. "
              + f"Use {_compact_role_choices()}.", file=sys.stderr)
    if role == "unit" and unit_window:
        return ["--autocompact", unit_window]
    if role == "unit" and session_id:
        try:
            recorded = autocompact.recorded(session_id)
        except (autocompact.BadAutocompact, OSError, UnicodeError) as error:
            print(f"anomaly: {session_id}: auto-compact record: {error}. Use the unit role window.", file=sys.stderr)
            recorded = ""
        if recorded and recorded != autocompact.AUTO:
            return ["--autocompact", recorded]
    from scripts.production import staff

    approved = registry_rows.approved_role_form(configuration.text)
    if approved and role == "worker":
        if not worker_kind and member is not None and isinstance(member.role, staff.KnownWorkerRole):
            worker_kind = member.role.value
        if worker_kind in ("astra-designer", "astra-reviewer"):
            role = registry_rows.parse_role_address(_role_task(worker_kind, "")[0]).role
            member, instance = None, ""
    keys = (registry_rows.RoleKey(role, (), "model").encoded(),)
    if approved:
        if profile_owner is not None:
            keys = _owner_profile_keys(role, worker_kind, profile_owner)
        elif member is not None and base_kind(member.kind) != "worker":
            if base_kind(member.kind) == "unit" and record is None:
                record = staff.initial_snapshot()
            if record is not None and base_kind(member.kind) == "unit" and isinstance(member.parent, staff.ReportsTo):
                parent = _unit_parent(record, member)
                unique = len(_unit_profile_namesakes(record, member)) == 1
                keys = _profile_keys(role, member.name, parent.name, "", "", unique)
                if member.kind == "test_unit":
                    keys = (_test_unit_profile_key(member.id),
                            *_test_unit_legacy_keys(record, member, parent, unique), keys[-1])
            else:
                keys = _profile_keys(role, member.name, "", "", "", True)
        else:
            components = ((instance,) if instance else ()) if isinstance(instance, str) else instance
            if member is not None:
                components = (member.id,)
            if role == "worker" and worker_kind in _WORKER_TASKS:
                keys = _profile_keys(role, "", "", components[0] if components else "", _WORKER_TASKS[worker_kind], False)
            elif components:
                keys = (registry_rows.RoleKey(role, components, "model").encoded(), *keys)
    setting = _setting_at_profile_keys(configuration, keys, "compact_window")
    if isinstance(setting, RoleSettingAbsent):
        return []
    try:
        value = autocompact.checked(setting.value)
    except autocompact.BadAutocompact as error:
        if registry_rows.approved_role_form(configuration.text):
            section, name = registry_rows.role_write_address(registry_rows.parse_role_key(setting.key),
                role_first=True, approved=True)
            key = f"{section}.{name}"
        else:
            key = setting.key if ("roles", setting.key) in registry_rows.values(configuration.text) else f"{COMPACT_WINDOWS}.{role}"
        print(f"anomaly: {configuration.path}: {key}: {error}. "
              + "Use the settings.json window.", file=sys.stderr)
        return []
    return [] if value == autocompact.AUTO else ["--autocompact", value]


def checked_compact_windows(text: str) -> dict[CompactRole, str]:
    """Read all role windows and reject invalid section headers and rows."""
    seen: set[tuple[str, str]] = set()
    section_seen = False
    approved = registry_rows.approved_role_form(text)
    for row in registry_rows.records(text):
        content = row.line.partition("#")[0].strip()
        if content.startswith("[") or (content.endswith("]") and "=" not in content):
            if re.fullmatch(r"\[[^\[\]\s]+\]", content) is None:
                raise ValueError(f"Invalid model registry section header {content!r}.")
            if row.section == COMPACT_WINDOWS:
                if section_seen:
                    raise ValueError(f"Duplicate [{COMPACT_WINDOWS}] section.")
                section_seen = True
            continue
        if row.section == COMPACT_WINDOWS:
            if not approved and row.key not in COMPACT_ROLES:
                raise ValueError(f"[{COMPACT_WINDOWS}] has an invalid role {row.key!r}.")
            try:
                key = registry_rows.parse_role_address(row.key, "compact_window")
            except ValueError:
                raise ValueError(f"[{COMPACT_WINDOWS}] has an invalid role {row.key!r}.") from None
        elif not approved and row.key:
            key = registry_rows.role_row_key(row)
            if key is None or key.setting != "compact_window":
                continue
        else:
            continue
        if not approved and key.role not in COMPACT_ROLES:
            raise ValueError(f"[{COMPACT_WINDOWS}] has an invalid role {row.key!r}.")
        if approved:
            try:
                _ = autocompact.checked(row.value)
            except autocompact.BadAutocompact as error:
                raise ValueError(f"[{row.section}] {row.key}: {error}") from error
        address = row.section, row.key
        if address in seen:
            raise ValueError(f"[{COMPACT_WINDOWS}] has more than one {row.key} row.")
        seen.add(address)
    configuration = ConfigurationSources(registry_path(), text, registry_rows.configuration_rows(text))
    windows: dict[CompactRole, str] = {}
    for role in COMPACT_ROLES:
        setting = role_setting(configuration, role, "", "compact_window")
        if isinstance(setting, RoleSettingAbsent):
            continue
        try:
            windows[role] = autocompact.checked(setting.value)
        except autocompact.BadAutocompact as error:
            section, key = ("roles", setting.key) if ("roles", setting.key) in seen else (COMPACT_WINDOWS, role)
            raise ValueError(f"[{section}] {key}: {error}") from error
    return windows


def save_compact_window(role: CompactRole, window: CompactWindow) -> SavedRegistry:
    """Validate the section and save one role through the shared registry writer."""
    value = autocompact.AUTO if window is AutomaticWindow.AUTO else autocompact.checked(str(window))
    path = registry_path()
    before = registry_text(path)
    key = registry_rows.RoleKey(role, (), "compact_window").encoded()
    changes = [registry_rows.RowChange("roles", key, f"{key}={value}")]

    def edit(text: str) -> str:
        windows = checked_compact_windows(text)
        if window is AutomaticWindow.AUTO and windows.get(role, autocompact.AUTO) == autocompact.AUTO:
            return text
        if not roles_configured(text) or registry_rows.approved_role_form(text):
            return registry_rows.replay(text, [registry_rows.RowChange(COMPACT_WINDOWS, role, f"{role}={value}")], False)
        return registry_rows.replay_role_edits(text, changes)

    return save_registry(path, before, edit(before), f"set {role} auto-compact window to {value}",
                         edit_latest=edit, read_after_failed_publish=True)


def requested_model(word: str, effort: str, configuration: RegistryEditBase) -> LaunchSettings:
    """Validate a model and effort through the launch resolver."""
    resolver = ('AGENT_FAMILY="$(_agents_agent_families_inline "$2")"; '
                'case "$AGENT_FAMILY" in claude|codex) ;; *) '
                'printf "Unknown or ambiguous model %s. Valid models: %s %s %s %s\\n" "$2" '
                '"$(_agents_section_keys_inline claude.agents)" '
                '"$(_agents_section_keys_inline claude.families)" '
                '"$(_agents_section_keys_inline codex.families)" '
                '"$(_agents_section_keys_inline codex.agents)" >&2; exit 1 ;; esac; '
                '_agents_validate_pair model "$AGENT_FAMILY" "$2:$3" && '
                'AGENT_SERVICE_TIER=""')
    return _resolve_settings(configuration, resolver, [word, effort], word)


def check_agent_value(registry: Path, context: str, family: Literal["claude", "codex"], value: str) -> None:
    """Check an agent value against the given catalog with the launch validator."""
    if context.startswith("cli."):
        configuration = _cli_launch_catalog.get()
        if isinstance(configuration, FreshLaunchConfiguration):
            configuration = LaunchModelConfiguration(*_snapshot(
                os.environ, OPERATION_ENVIRONMENT[0], registry_path()))
    else:
        configuration = RegistryEditBase(*_snapshot({}, "", registry))
    resolver = ('AGENT_FAMILY="$3"; _agents_validate_pair "$2" "$3" "$4" && '
                'AGENT_SERVICE_TIER=""')
    _ = _resolve_settings(configuration, resolver, [context, family, value], context)


def _resolve_settings(configuration: LaunchModelConfiguration | RegistryEditBase, resolver: str,
                      arguments: list[str], context: str, *, role_tier: str | None = None) -> LaunchSettings:
    environment = {**os.environ, "MODELS_CONFIG_TIER_ONLY": "1"}
    if role_tier is not None:
        environment["local_role_service_tier"] = role_tier
        environment["local_role_profile_checked"] = "1"
    result = subprocess.run(
        ["bash", "-c", 'source "$1" && { IFS= read -r -d "" table; _models_table_load "$table"; } && '
         + '{ ' + resolver + '; } && '
         + 'printf "%s\\n%s\\n%s\\n%s\\n" "$AGENT_FAMILY" "$AGENT_MODEL" "$AGENT_EFFORT" "$AGENT_SERVICE_TIER"',
         "launch-settings", str(Path(__file__).resolve().parents[1] / "agents/models_config.sh"), *arguments],
        input=configuration_shell(configuration, project_roles=False), text=True, capture_output=True, check=False,
        env=environment)
    values = result.stdout.splitlines()
    kind = values[0] if values else ""
    if result.returncode or len(values) != 4 or kind not in ("claude", "codex") or not values[1]:
        raise ValueError(result.stderr.strip() or f"invalid launch settings for {context}")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    return LaunchSettings(kind, values[1], values[2], values[3])


class SharedRegistry(NamedTuple):
    repository: Path
    git_directory: Path


class UnpublishedRegistry(NamedTuple):
    pass


class FastForwardCheckFailed(OSError):
    """The check refused the move before any change to the checkout."""


class RegistryReadSnapshot(NamedTuple):
    path: Path
    text: str

    @classmethod
    def read(cls) -> RegistryReadSnapshot:
        path = registry_path()
        return cls(path, registry_text(path))

    @contextmanager
    def share(self) -> Generator[None]:
        """Use this registry text for all readers in the current operation."""
        token = _registry_read_snapshot.set(self)
        try:
            yield
        finally:
            _registry_read_snapshot.reset(token)


class ReadRegistryFile(NamedTuple):
    """Read the live registry because the caller has no snapshot."""


_registry_read_snapshot = ContextVar[RegistryReadSnapshot | ReadRegistryFile](
    "registry_read_snapshot", default=ReadRegistryFile())


def registry_text(registry: Path | None = None) -> str:
    path = registry or registry_path()
    snapshot = _registry_read_snapshot.get()
    if isinstance(snapshot, RegistryReadSnapshot) and snapshot.path == path:
        return snapshot.text
    return conf_reads.read_text(path)


def _shell_rows(rows: tuple[registry_rows.RegistryRow, ...]) -> str:
    return "".join(f"_models_table_{name}=(" + " ".join(shlex.quote(value) for value in values) + ")\n"
                   for name, values in (("sections", [row.section for row in rows]),
                                        ("keys", [row.key for row in rows]), ("values", [row.value for row in rows])))


def configuration_shell(configuration: LaunchModelConfiguration | RegistryEditBase, *,
                        project_roles: bool = True) -> str:
    frozen_catalog = configuration.frozen_catalog and not isinstance(configuration, _MigrationLaunchConfiguration)
    approved = registry_rows.approved_role_form(configuration.text)
    rows = list(configuration.rows)
    if approved:
        old_model_sections = {f"{task.partition('.')[0]}.{family}"
                              for task in ROLE_READ_TASKS.values() for family in ("claude", "codex")}
        rows = [row for row in rows if row.section not in old_model_sections]
        sections: set[str] = set()
        for key, task in ROLE_READ_TASKS.items() if project_roles else ():
            setting = _profile_setting((key,), configuration)
            if isinstance(setting, RoleSettingAbsent):
                continue
            function, _, name = task.partition(".")
            try:
                profiles = parse_role_profiles(setting.value)
            except ValueError:
                continue
            for profile in profiles:
                section = f"{function}.{profile.family}"
                if section not in sections:
                    rows.append(registry_rows.RegistryRow(section, "", "", ""))
                    sections.add(section)
                rows.append(registry_rows.RegistryRow(section, name, profile.model_pair(), ""))
    message_review_task = (MESSAGE_REVIEW_TASK if approved
                           and isinstance(_profile_setting((MESSAGE_REVIEW_MODEL_KEY,), configuration), RoleSettingValue)
                           else "")
    return (f"MODELS_REGISTRY_PATH={shlex.quote(str(configuration.path))}\n"
            + f"MODELS_REGISTRY_BASE={shlex.quote(configuration.text)}\n"
            + f"{OPERATION_ENVIRONMENT[0]}={shlex.quote(_encoded(configuration))}\n"
            + f"_models_frozen_catalog={int(frozen_catalog)}\n"
            + f"_models_approved_role_form={int(approved)}\n"
            + f"_models_message_review_task={shlex.quote(message_review_task)}\n"
            + "_models_legacy_tasks=(" + " ".join(ROLE_LAUNCH_TASKS.values()) + ")\n"
            + "_models_role_keys=(" + " ".join(ROLE_LAUNCH_TASKS) + ")\n"
            + _shell_rows(tuple(rows)))


def _git(repo: Path, *arguments: str, input_text: str | None = None,
         environment: dict[str, str] | None = None, strip_output: bool = True) -> str:
    from scripts.lib import build_folders
    from scripts.lib.process_failure import failure_detail
    try:
        done = subprocess.run(["git", "-C", str(repo), *arguments], input=input_text, text=True,
                              capture_output=True, env=environment, timeout=60, check=False,
                              pass_fds=((build_folders.build_folder_lock_fd(Path(environment["GIT_INDEX_FILE"]).parent),)
                                        if environment is not None and "GIT_INDEX_FILE" in environment else ()))
    except subprocess.TimeoutExpired as error:
        raise OSError(f"git {' '.join(arguments)} timed out") from error
    if done.returncode:
        raise OSError(f"git {' '.join(arguments)}: {failure_detail(done)}")
    return done.stdout.strip() if strip_output else done.stdout


def _publish_repository(path: Path) -> SharedRegistry | UnpublishedRegistry:
    if path.match(REGISTRY_PATH):
        from scripts.lib import main_publish
        found = main_publish.git(path.parent, "rev-parse", "--show-toplevel", "--absolute-git-dir")
        if not found.returncode:
            top_level, git_directory = found.stdout.splitlines()
            repo = Path(top_level)
            if path == repo.resolve() / REGISTRY_PATH:
                return SharedRegistry(repo, Path(git_directory))
    return UnpublishedRegistry()


def _fetch(repo: Path, branch: str) -> str:
    """Read the branch tip from its own remote ref; every fetch in the checkout writes FETCH_HEAD."""
    tracking = f"refs/remotes/origin/{branch}"
    _ = _git(repo, "fetch", "origin", f"+refs/heads/{branch}:{tracking}")
    return _git(repo, "rev-parse", "--verify", f"{tracking}^{{commit}}")


def _fast_forward(repo: Path, path: Path, target: str, *, registry_already_shared: bool = False,
                  expected_head: str = "", replay_registry: waiting_rows.RegistryReplay = registry_rows.replay_pending) -> None:
    from scripts.lib import waiting_rows
    with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
        try:
            move = waiting_rows.move_target(repo, target, pending, fast_forward=True, allow_contained=True,
                                            expected_head=expected_head)
            if move.head == move.tip:
                return
            rows = waiting_rows.check_move(repo, move, pending, replace_registry=registry_already_shared,
                                           registry_move=True, replay_registry=replay_registry)
        except OSError as error:
            raise FastForwardCheckFailed(str(error)) from error
        try:
            waiting_rows.apply_move(repo, rows, pending)
        except OSError as error:
            raise OSError(f"registry fast-forward failed for {path}: {error}") from error


def _reconcile_shared(repo: Path, path: Path, target: str, expected_head: str, *,
                      keep_local_rows: bool = False) -> bool:
    try:
        _fast_forward(repo, path, target, registry_already_shared=not keep_local_rows, expected_head=expected_head)
    except OSError as error:
        raise OSError(f"{path} is shared, but local reconciliation failed: {error}") from error
    return True


def _registry_commit(repo: Path, parent: str, contents: str, description: str) -> str:
    """Commit just the registry through an isolated index; never touch the user's index."""
    blob = _git(repo, "hash-object", "-w", "--stdin", input_text=contents)
    return _configuration_commit(repo, parent, {REGISTRY_PATH: blob}, description)


def _configuration_commit(repo: Path, parent: str, blobs: Mapping[str, str], description: str) -> str:
    from scripts.lib import build_folders, main_publish
    with build_folders.tool_folder("models-index") as directory:
        environment = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index")}
        _ = _git(repo, "read-tree", parent, environment=environment)
        for path, blob in blobs.items():
            _ = _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}",
                     environment=environment)
        tree = _git(repo, "write-tree", environment=environment)
        return _git(repo, "commit-tree", tree, "-p", parent, "-m", main_publish.REGISTRY_SUBJECT + ' '.join(description.splitlines()))


type ConfigurationRows = Mapping[tuple[str, str], str]


def _legacy_role_profile(role: str, task: str, rows: ConfigurationRows) -> RoleProfile:
    if role == "producer":
        return parse_producer_profile(rows.get(PRODUCER_PROFILE_ROW, ""))
    function, _, name = task.partition(".")
    # Only the legacy showrunner launcher requests Claude explicitly.
    family = "claude" if role == "showrunner" else (
        rows.get(("assignments", task)) or rows.get(("assignments", function), ""))
    if family not in ("claude", "codex"):
        raise ValueError(f"{task}: no configured launch family")
    value = rows.get((f"{function}.{family}", name), "")
    model, _, effort = value.partition(":")
    if not model:
        raise ValueError(f"{task}: no configured {family} model")
    return role_profile(family, model, effort)


def _legacy_tier(rows: ConfigurationRows, task: str) -> str:
    function, _, name = task.partition(".")
    return (rows.get((f"{function}.options", f"codex_service_tier.{name}"))
            or rows.get((f"{function}.options", "codex_service_tier"), ""))


def _role_launch_tier(configuration: ConfigurationSources, task: str, selected: str = "") -> str:
    default = next((key for key, name in ROLE_LAUNCH_TASKS.items() if name == task), "")
    for key in dict.fromkeys(key for key in (selected, default) if key):
        role = registry_rows.parse_role_key(key)
        tier = role_setting(configuration, role.role, role.components, "service_tier")
        if (isinstance(tier, RoleSettingValue) and tier.value
                and (key == default or tier.key == role._replace(setting="service_tier").encoded())):
            return tier.value
    return _legacy_tier({(row.section, row.key): row.value for row in configuration.rows}, task)


def _profile_launch_tier(configuration: ConfigurationSources, task: str, keys: tuple[str, ...], *,
                         saved: Mapping[str, str] | None = None) -> str:
    if saved is None:
        saved = _role_settings(configuration)
    setting = next(_settings_at_profile_keys(saved, keys, "service_tier"), None)
    if setting is not None and setting.value:
        return setting.value
    return _legacy_tier({(row.section, row.key): row.value for row in configuration.rows}, task)


def _migration_role_tiers(rows: ConfigurationRows, canonical: ConfigurationRows) -> dict[tuple[str, str], str]:
    mapping: dict[tuple[str, str], tuple[str, ...]] = {("direct.options", "codex_service_tier"): ("worker.service_tier",)}
    for function in ("production", "design_roles", "producer_defaults"):
        mapping[f"{function}.options", "codex_service_tier"] = tuple(
            role.removesuffix(".model") + ".service_tier"
            for role, task in ROLE_LAUNCH_TASKS.items() if task.startswith(f"{function}."))
    mapping.update({(f"{function}.options", f"codex_service_tier.{name}"):
                    (role.removesuffix(".model") + ".service_tier",)
                    for role, task in ROLE_LAUNCH_TASKS.items() for function, _, name in [task.partition(".")]})
    edits: dict[tuple[str, str], str] = {}
    for address, keys in mapping.items():
        if not (tier := rows.get(address)):
            continue
        edits[address] = ""
        for key in keys:
            if canonical.get(("roles", key)) or (key.startswith("worker.") and canonical.get(("roles", "worker.service_tier"))):
                continue
            edits["roles", key] = tier
    return edits


def _configuration_cli_tasks(cli: Mapping[str, conf.Setting]) -> tuple[str, ...]:
    tasks = {key.partition(".")[0] for key in cli
             if re.fullmatch(r"[a-z][a-z0-9_]*\.(claude|codex)\.model(?:\.[a-z0-9_-]+)?", key)}
    return tuple(sorted(tasks))


def _migrate_cli(rows: ConfigurationRows, source: str) -> str:
    from scripts.lib import waiting_rows

    settings = conf.settings(source)
    generic = {key: setting for key, setting in settings.items() if key == "family" or key.startswith("family.")}
    for task in _configuration_cli_tasks(settings):
        key = f"{task}.family"
        if key not in settings:
            value = ("claude" if task == "hand_made" else generic["family"].value if "family" in generic else
                     rows.get(("assignments", f"cli.{task}")) or rows.get(("assignments", "cli"), ""))
            if value:
                source = waiting_rows.append_setting(
                    source.rstrip() + "\n\n# Select the model family for this tool.\n# one of: claude, codex\n", key, value)
        if key not in settings and task != "hand_made":
            for host_key, setting in generic.items():
                if host_key != "family" and (host := f"{key}.{host_key.removeprefix('family.')}") not in settings:
                    source = waiting_rows.append_setting(
                        source.rstrip() + "\n\n# Select the model family on this host.\n# one of: claude, codex\n",
                        host, setting.value)
    return source


def _migration_configuration(repo: Path, pair: ConfigurationPair) -> _MigrationLaunchConfiguration:
    return _MigrationLaunchConfiguration(repo / REGISTRY_PATH, pair.models, registry_rows.migration_rows(pair.models),
                                        CliConfiguration(repo / CLI_PATH, pair.cli), True)


def _migration_resolved_launch(
    configuration: LaunchModelConfiguration, settings: LaunchSettings,
    claude_home: Callable[[], MigrationClaudeLaunchAccount | agent_accounts.ClaudeConfigHome],
) -> LaunchSettings:
    model = settings.model
    if settings.kind == "claude" and any(row.section == "claude.families" and row.key == model
                                         for row in configuration.rows):
        from scripts.whoami import agent_accounts

        selected = claude_home()
        directory = selected.directory if isinstance(selected, agent_accounts.ClaudeConfigHome) else selected.dir
        environment = {**os.environ, "CLAUDE_CONFIG_DIR": str(directory)}
        try:
            return settings._replace(model=_resolve_claude_model(model, configuration, environment))
        except subprocess.CalledProcessError as error:
            detail = cast(str, error.stderr).strip()
            raise ValueError(f"Claude model {model}: {detail or error}") from error
    return settings


def _migration_selection(
    configuration: LaunchModelConfiguration, settings: LaunchSettings, stored_tier: str,
    claude_home: Callable[[], MigrationClaudeLaunchAccount | agent_accounts.ClaudeConfigHome],
    *, role: registry_rows.RoleKind | None = None, profile_keys: tuple[str, ...] = (),
) -> MigrationSelection:
    settings = _migration_resolved_launch(configuration, settings, claude_home)
    tier = stored_tier if settings.kind == "claude" or stored_tier == "pace" else settings.service_tier
    window = (_setting_at_profile_keys(configuration, profile_keys, "compact_window") if profile_keys else
              role_setting(configuration, role, "", "compact_window") if role is not None else RoleSettingAbsent())
    return MigrationSelection(role_profile(settings.kind, settings.model, settings.effort), tier,
                              window.value if isinstance(window, RoleSettingValue) else "")


class _MigrationRoleLaunch(NamedTuple):
    role: registry_rows.RoleKind
    settings: LaunchSettings
    tier: str


def _migration_role_selections(configuration: LaunchModelConfiguration, *,
                               canonical: bool, producer_alternate: bool = False
                               ) -> tuple[dict[str, MigrationSelection], dict[str, str],
                                                          dict[str, _MigrationRoleLaunch]]:
    rows = registry_rows.values(configuration.text)
    selections: dict[str, MigrationSelection] = {}
    unavailable: dict[str, str] = {}
    member_launches: dict[str, _MigrationRoleLaunch] = {}
    for key, task in ROLE_LAUNCH_TASKS.items():
        role = registry_rows.parse_role_key(key).role
        label = key.removesuffix(".model")
        function, _, name = task.partition(".")
        setting = _profile_setting((key,), configuration)
        if canonical and isinstance(setting, RoleSettingValue):
            launch = _resolve_profile_keys(role, (key,), configuration).settings
        elif role == "producer":
            launch = producer_launch_settings(configuration=configuration)
        else:
            launch = launch_settings(function, name, "claude" if role == "showrunner" else "assigned",
                                     configuration=configuration)
            if role == "unit" and launch.kind != "claude":
                raise ValueError(f"unit directors launch only on claude; {task} resolves to {launch.kind} ({launch.model})")
        tier = _role_launch_tier(configuration, task, key)
        claude_home = partial(_migration_role_claude_home, role)
        selections[label] = _migration_selection(configuration, launch, tier, claude_home, profile_keys=(key,))
        if role != "worker":
            member_launches[label] = _MigrationRoleLaunch(role, launch, tier)
            if role == "producer" and not producer_alternate:
                continue
        else:
            selections[f"{label}@{launch.kind}"] = selections[label]
        alternate = "claude" if launch.kind == "codex" else "codex"
        label = f"{label}@{alternate}"
        profiles = parse_role_profiles(setting.value) if isinstance(setting, RoleSettingValue) else ()
        pair = next((profile.model_pair() for profile in profiles if profile.family == alternate),
                    rows.get((f"{function}.{alternate}", name), ""))
        if not pair:
            unavailable[label] = pair
            continue
        try:
            selected = _resolve_settings(configuration, '_agents_resolve_pair "$2" "$3" "$4"',
                                         [task, alternate, pair], task, role_tier=tier)
        except ValueError:
            unavailable[label] = pair
        else:
            selections[label] = _migration_selection(configuration, selected, tier, claude_home, profile_keys=(key,))
            if alternate == "claude":
                member_launches[label] = _MigrationRoleLaunch(role, selected, tier)
    if canonical and isinstance(_profile_setting((MESSAGE_REVIEW_MODEL_KEY,), configuration), RoleSettingValue):
        try:
            reviewer = launch_settings("message_review", "reviewer", "claude", configuration=configuration)
        except ValueError:
            model, _, effort = MIGRATION_MESSAGE_REVIEW_PROFILE.model_pair().partition(":")
            reviewer = LaunchSettings("claude", model, effort, "")
        selections[MESSAGE_REVIEW_TASK] = _migration_selection(configuration, reviewer, "",
            partial(_migration_role_claude_home, "message_review"))
    return selections, unavailable, member_launches


def _migration_pinned_selections(
    record: staff.StaffSnapshot, configuration: LaunchModelConfiguration,
    launches: Mapping[str, _MigrationRoleLaunch],
) -> dict[str, MigrationSelection]:
    from scripts.production import staff

    worker_panes = _migration_worker_accounts()
    roles = {launch.role for launch in launches.values() if launch.settings.kind == "claude"}
    selections: dict[str, MigrationSelection] = {}
    for row in record.rows:
        role = row.kind
        if role == "worker" and isinstance(row.role, staff.KnownWorkerRole) and row.role.value.startswith("astra-"):
            role = row.role.value.removeprefix("astra-")
        if role not in roles or not worker_panes.claude_member_pin(row):
            continue
        claude_home = partial(_migration_role_claude_home, role, row)
        for label, launch in launches.items():
            if launch.role == role:
                key = f"{label}@{registry_rows.encode_component(row.id)}"
                selections[key] = _migration_selection(configuration, launch.settings, launch.tier, claude_home, role=launch.role)
    return selections


def _migration_cli_selections(configuration: LaunchModelConfiguration, cli: str, *,
                              host_name: str | None = None) -> dict[str, MigrationSelection]:
    selections: dict[str, MigrationSelection] = {}
    for task in _configuration_cli_tasks(conf.settings(cli)):
        if task == "hand_made":
            pair = _cli_value("hand_made.claude.model", configuration, host_name=host_name)
            model, separator, effort = pair.partition(":")
            if not (model and separator and effort):
                raise ValueError("cli.hand_made.claude.model must be model:effort")
            launch = LaunchSettings("claude", model, effort, "")
            selections["cli.hand_made"] = _migration_selection(
                configuration, launch, "", partial(_migration_hand_made_claude_home, configuration, host_name))
            continue
        launch = _cli_launch_settings(task, "assigned", configuration, host_name=host_name)
        selections[f"cli.{task}"] = _migration_selection(
            configuration, launch, _cli_tier(task, configuration, host_name=host_name), _migration_claude_cli_home)
    return selections


def _migration_cli_hosts(*sources: str) -> list[str]:
    host_setting = re.compile(
        r"(?:family|[a-z][a-z0-9_]*\.(?:family|(?:claude|codex)\.model|codex\.service_tier)" +
        r"|hand_made\.claude\.role)\.([a-z0-9_-]+)")
    return sorted({match[1] for source in sources for key in conf.settings(source) if (match := host_setting.fullmatch(key))})


class MigrationWorkerHold(NamedTuple):
    settings: LaunchSettings
    account: str


class MigrationAccountLabel(Protocol):
    @property
    def label(self) -> str: ...


class MigrationClaudeLaunchAccount(Protocol):
    @property
    def dir(self) -> Path: ...


class MigrationWorkerProfile(Protocol):
    @property
    def account(self) -> MigrationAccountLabel: ...


class MigrationWorkerProfileReader(Protocol):
    def worker_profile(self, row: staff.StaffRow | None,
                                   settings: LaunchSettings) -> MigrationWorkerProfile: ...

    def claude_hold_label(self, director: staff.StaffRow | None, now: datetime) -> str: ...

    def claude_member_pin(self, row: staff.StaffRow) -> str: ...


def _migration_worker_accounts() -> MigrationWorkerProfileReader:
    worker_panes = import_module("scripts.herdr.worker_panes")
    return cast(MigrationWorkerProfileReader, worker_panes._migration_worker_accounts)


class MigrationClaudeAccountReader(Protocol):
    def account_identity(self, config_dir: Path | agent_accounts.ClaudeConfigHome) -> agent_accounts.AccountIdentity: ...

    def claude_workers_account(self, label: str) -> MigrationClaudeLaunchAccount: ...

    def group_accounts(self) -> Mapping[str, object]: ...

    def account_for_group_launch(self, role: Literal["unit", "showrunner"], *, resume: bool,
                                 prepare: bool) -> MigrationClaudeLaunchAccount: ...


def _migration_group_claude_home(accounts: MigrationClaudeAccountReader,
                                 group: role_map.ClaudeGroup) -> MigrationClaudeLaunchAccount:
    from scripts.accounts import role_map

    if group == "producers":
        groups = accounts.group_accounts()
        group = role_map.effective_claude_group(groups, group)
        if group == "producers":
            label = groups.get(group)
            if isinstance(label, str):
                return accounts.claude_workers_account(label)
            raise ValueError("accounts: the producers group has no numbered Claude account")
    return accounts.account_for_group_launch("unit" if group == "units" else "showrunner",
                                             resume=False, prepare=False)


def _migration_hand_made_claude_home(configuration: LaunchModelConfiguration,
                                   host_name: str | None) -> MigrationClaudeLaunchAccount:
    from scripts.accounts import role_map

    group = cast(role_map.ClaudeGroup, _cli_value("hand_made.claude.role", configuration, host_name=host_name))
    accounts = cast(MigrationClaudeAccountReader, cast(object, import_module("scripts.accounts.accounts")))
    with role_map.stored_role_map():
        return _migration_group_claude_home(accounts, group)


def _migration_claude_cli_home() -> MigrationClaudeLaunchAccount | agent_accounts.ClaudeConfigHome:
    from scripts.accounts import role_map
    from scripts.whoami import agent_accounts

    accounts = cast(MigrationClaudeAccountReader, cast(object, import_module("scripts.accounts.accounts")))
    with role_map.stored_role_map():
        target = role_map.read_role_map().workers_claude
        if isinstance(target, role_map.NamedWorkersClaudeAccount) and datetime.now(timezone.utc) < target.until:
            return accounts.claude_workers_account(target.label)
        if configured := os.environ.get("CLAUDE_CONFIG_DIR"):
            home = agent_accounts.ClaudeConfigHome(Path(configured).expanduser(), agent_accounts.ClaudeConfigLayout.EXPLICIT)
            identity = accounts.account_identity(home)
            if not isinstance(identity, agent_accounts.NumberedAccount):
                raise ValueError("accounts: caller has no numbered Claude account")
            return accounts.claude_workers_account(identity.label)
        home = Path.home() / ".claude"
        if agent_accounts.claude_on_disk(home).email is not None:
            return agent_accounts.ClaudeConfigHome(home, agent_accounts.ClaudeConfigLayout.IMPLICIT)
        return accounts.account_for_group_launch("showrunner", resume=False, prepare=False)


def _migration_role_claude_home(
    role: str, row: staff.StaffRow | None = None,
) -> MigrationClaudeLaunchAccount | agent_accounts.ClaudeConfigHome:
    from scripts.accounts import role_map
    from scripts.whoami import agent_accounts

    accounts = cast(MigrationClaudeAccountReader, cast(object, import_module("scripts.accounts.accounts")))
    with role_map.stored_role_map():
        routes = role_map.read_role_map()
        if row is not None:
            worker_panes = _migration_worker_accounts()
            if pin := worker_panes.claude_member_pin(row):
                return accounts.claude_workers_account(pin)
        target = routes.workers_claude
        if (role in ("worker", "designer", "reviewer") and isinstance(target, role_map.NamedWorkersClaudeAccount)
                and datetime.now(timezone.utc) < target.until):
            return accounts.claude_workers_account(target.label)
        if role in ("designer", "reviewer"):
            return accounts.account_for_group_launch("showrunner", resume=False, prepare=False)
        group = "producers" if role == "producer" else "units" if role in ("unit", "message_review") else "showrunners"
        if role_map.effective_claude_group(routes.groups, group) in routes.groups:
            return _migration_group_claude_home(accounts, group)
        if configured := os.environ.get("CLAUDE_CONFIG_DIR"):
            return agent_accounts.ClaudeConfigHome(Path(configured).expanduser(), agent_accounts.ClaudeConfigLayout.EXPLICIT)
        return agent_accounts.ClaudeConfigHome(Path.home() / ".claude", agent_accounts.ClaudeConfigLayout.IMPLICIT)


def _migration_worker_hold_account(settings: LaunchSettings, row: staff.StaffRow | None, *,
                                   canonical: bool) -> str:
    from scripts.accounts import role_map

    if not canonical and settings.kind == "codex":
        return role_map.read_role_map().workers
    worker_panes = _migration_worker_accounts()
    if canonical:
        return worker_panes.worker_profile(row, settings).account.label
    return worker_panes.claude_hold_label(row, datetime.now(timezone.utc))


def _migration_worker_hold_settings(configuration: LaunchModelConfiguration, record: staff.StaffSnapshot, *,
                                    canonical: bool) -> dict[str, MigrationWorkerHold]:
    from scripts.production import staff

    role_keys = {row.key for row in configuration.rows if row.section == "roles"}
    pass_holds: dict[str, MigrationWorkerHold] = {}
    accounts: dict[tuple[str, str], str] = {}

    def account_for(launch: LaunchSettings, row: staff.StaffRow | None) -> str:
        if not canonical and launch.kind == "codex":
            row = None
        address = launch.kind, row.id if row is not None else ""
        if address not in accounts:
            accounts[address] = _migration_worker_hold_account(launch, row, canonical=canonical)
        return accounts[address]

    for role, task in ROLE_LAUNCH_TASKS.items():
        if not role.startswith("worker."):
            continue
        launch = worker_launch_settings(task.partition(".")[2], configuration=configuration)
        if launch.kind == "codex" and _role_launch_tier(configuration, task) == "pace":
            # The pacer's decision can change during the preview.
            launch = launch._replace(service_tier="pace")
        pass_holds[role] = MigrationWorkerHold(launch, account_for(launch, None))
    claude_home = partial(_migration_role_claude_home, "worker")
    settings = {key.removesuffix(".model"): MigrationWorkerHold(
        _migration_resolved_launch(configuration, hold.settings, claude_home), hold.account)
        for key, hold in pass_holds.items()}
    for row in record.rows:
        if row.kind in ("unit", "showrunner"):
            for key, hold in pass_holds.items():
                pass_label = key.removesuffix(".model")
                account = hold.account
                if not canonical and hold.settings.kind == "claude":
                    account = account_for(hold.settings, row)
                label = f"{row.kind}.{registry_rows.encode_component(row.id)}.{pass_label}"
                settings[label] = MigrationWorkerHold(settings[pass_label].settings, account)
            continue
        if row.kind != "worker" or (isinstance(row.role, staff.KnownWorkerRole) and row.role.value.startswith("astra-")):
            continue
        member = registry_rows.RoleKey("worker", (row.id,), "model")
        member_key = member.encoded()
        member_label = member_key.removesuffix(".model")
        has_member_settings = canonical and not role_keys.isdisjoint(member.settings())
        claude_home = partial(_migration_role_claude_home, "worker", row)
        for key, hold in pass_holds.items():
            launch = hold.settings
            if has_member_settings:
                keys = (member_key, key)
                launch = _resolve_profile_keys("worker", keys, configuration).settings
                tier = _profile_launch_tier(configuration, ROLE_LAUNCH_TASKS[key], keys)
                if launch.kind == "codex" and tier == "pace":
                    launch = launch._replace(service_tier="pace")
            account_owner = row
            if not canonical and launch.kind == "claude":
                # The director checks legacy holds before the worker account is selected.
                account_owner = record.by_id(row.parent.id) if isinstance(row.parent, staff.ReportsTo) else None
            launch = _migration_resolved_launch(configuration, launch, claude_home)
            label = f"{member_label}.{key.removeprefix('worker.').removesuffix('.model')}"
            settings[label] = MigrationWorkerHold(launch, account_for(launch, account_owner))
    return settings


def _role_window_comments(text: str) -> str:
    """Put a format comment before each role compact window."""
    lines: list[str] = []
    section = ""
    for line in text.splitlines(keepends=True):
        content = line.partition("#")[0].strip()
        if content.startswith("[") and content.endswith("]"):
            section = content
        if section == "[compact_windows]" and "=" in content and not lines[-1].lstrip().startswith(
                ("# whole:", "# range:", "# text:")):
            if lines and "=" in lines[-1].partition("#")[0]:
                lines.append("\n")
            lines.append("# text: auto or a token count\n")
        lines.append(line)
    return "".join(lines)


MIGRATION_ROLE_PROFILE_FORMAT = "family:model:effort for one or both families"


def _role_migration_candidate(before: ConfigurationPair) -> ConfigurationPair:
    """Convert either installed form without changing its settings."""
    rows = registry_rows.values(before.models)
    if registry_rows.approved_role_form(before.models):
        return before._replace(cli=_migrate_cli(rows, before.cli))
    canonical = {(row.section, row.key): row.value for row in registry_rows.migration_rows(before.models) if row.key}
    tier_edits = _migration_role_tiers(rows, canonical)
    settings = {key: value for (section, key), value in (tier_edits | canonical).items()
                if section == "roles" and not key.endswith(".code_mode")}
    for key, task in ROLE_LAUNCH_TASKS.items():
        address = registry_rows.parse_role_key(key)
        value = settings.get(key) or (settings.get("worker.model") if address.role == "worker" else "")
        profiles = (parse_role_profiles(value) if value else (_legacy_role_profile(address.role, task, rows),))
        if address.role != "producer" and len(profiles) == 1:
            alternate = "claude" if profiles[0].family == "codex" else "codex"
            function, _, name = task.partition(".")
            model, _, effort = rows.get((f"{function}.{alternate}", name), "").partition(":")
            if model:
                profiles = (*profiles, role_profile(alternate, model, effort))
        settings[key] = _profile_entries(profiles)
    shared = settings.get("worker.model") or settings["worker.implement.model"]
    settings["worker.model"] = shared
    for key in ROLE_DEFAULT_KEYS:
        if key.startswith("worker.") and settings[key] == shared:
            del settings[key]

    removed = frozenset({"roles", "assignments", "role_service_tiers", COMPACT_WINDOWS,
        "producer_defaults", "production.claude", "production.codex", "design_roles.claude", "design_roles.codex",
        "direct.claude", "direct.codex"})
    source = registry_rows.without_sections(before.models, removed)
    source = registry_rows.replay(source, [registry_rows.RowChange(section, key, "")
        for (section, key), value in tier_edits.items() if not value and section not in removed], False)

    groups: dict[str, list[str]] = {}
    headers = {"roles": "# Set the active model first. Add the other family after a comma.\n",
               "compact_windows": "# Use auto or a token count from 100k to 1M.\n",
               "service_tiers": "# Apply these settings to Codex profiles.\n"}
    limits = {"roles": MIGRATION_ROLE_PROFILE_FORMAT, COMPACT_WINDOWS: "auto or a token count"}
    for key, value in settings.items():
        address = registry_rows.parse_role_key(key)
        section, name = registry_rows.role_write_address(address, role_first=True, approved=True)
        comment = (f"# text: {limits[section]}\n" if section in limits else "# one of: default, fast, flex, pace\n")
        groups.setdefault(section, []).append(f"{comment}{name}={value}\n")
    prefix = "# Model settings for the agent launchers.\n\n"
    for section in ("roles", COMPACT_WINDOWS, "service_tiers"):
        if lines := groups.get(section):
            prefix += f"[{section}]\n{headers.get(section, '')}" + "\n".join(lines) + "\n"
    name = re.search(r"^\s*\[", source, re.MULTILINE)
    remainder = source[name.start():].lstrip("\n") if name else ""
    return ConfigurationPair(prefix + remainder, _migrate_cli(rows, before.cli))


def _migration_named_owner(key: registry_rows.RoleKey, record: staff.StaffSnapshot) -> staff.StaffRow | None:
    role, components = key.role, key.components
    if role == "worker":
        return next((row for row in record.rows if row.kind == role and row.id == components[0]), None)
    members = [row for row in record.rows if row.kind == role and row.name == components[-1]]
    if len(components) == 2:
        members = [row for row in members if (parent := record.parent_of(row)) is not None
                   and parent.name == components[0]]
    return members[0] if len(members) == 1 else None


def _migration_named_selections(configuration: LaunchModelConfiguration,
                                record: staff.StaffSnapshot, named_keys: set[str]) -> dict[str, MigrationSelection]:
    selections: dict[str, MigrationSelection] = {}
    for key in sorted(named_keys):
        address = registry_rows.parse_role_key(key)
        if not address.components:
            continue
        role = address.role
        claude_home = partial(_migration_role_claude_home, role, _migration_named_owner(address, record))
        defaults = (tuple(default for default in ROLE_LAUNCH_TASKS if default.startswith("worker."))
                    if role == "worker" else (_role_default_key(role, ""),))
        for default in defaults:
            keys = (key, default)
            launch = _resolve_profile_keys(role, keys, configuration).settings
            tier = _profile_launch_tier(configuration, ROLE_LAUNCH_TASKS[default], keys)
            label = key.removesuffix(".model")
            if role == "worker":
                label = f"{label}.{default.removeprefix('worker.').removesuffix('.model')}"
            selections[label] = _migration_selection(configuration, launch, tier, claude_home, profile_keys=keys)
    return selections


def _verify_role_migration(repo: Path, before: ConfigurationPair, after: ConfigurationPair, *,
                           publication: bool, preview: bool
                           ) -> tuple[ConfigurationPair, dict[str, MigrationSelection]]:
    from scripts.accounts import role_map
    from scripts.production import staff

    current = _migration_configuration(repo, before)
    has_assignments = any(row.section == "assignments" for row in current.rows)
    role_first = current.approved_roles or (roles_configured(current) and not has_assignments)
    legacy = current if role_first else current._replace(rows=tuple(
        row for row in current.rows if row.section != "roles" or not row.key.endswith(".model")))
    proposed = _migration_configuration(repo, after)
    if _worker_registry_tier(current) != _worker_registry_tier(proposed):
        raise ValueError("effective migration settings changed: the pacer's worker default tier")
    try:
        record = staff.local_snapshot()
    except staff.StaffAbsent:
        record = staff.StaffSnapshot(())
    selections, legacy_unavailable, legacy_launches = _migration_role_selections(legacy, canonical=role_first)
    candidate, candidate_unavailable, candidate_launches = _migration_role_selections(proposed, canonical=True)
    def named_settings(configuration: LaunchModelConfiguration) -> dict[registry_rows.RoleKey, str]:
        return {address: row.value for row in configuration.rows
                if row.section == "roles" and row.key and (address := registry_rows.parse_role_key(row.key)).components
                and address.setting in registry_rows.ROLE_SECTIONS
                and address._replace(setting="model").encoded() not in ROLE_READ_TASKS}

    current_named, proposed_named = named_settings(current), named_settings(proposed)
    if differences := sorted(key.encoded() for key in current_named.keys() | proposed_named.keys()
                             if current_named.get(key) != proposed_named.get(key)):
        raise ValueError(f"effective migration settings changed: {', '.join(differences)}")
    named_keys = {key._replace(setting="model").encoded() for key in current_named}
    selections.update(_migration_named_selections(current, record, named_keys))
    candidate.update(_migration_named_selections(proposed, record, named_keys))
    # A host without an override uses the same settings as the unsuffixed keys.
    for host in ("", *_migration_cli_hosts(before.cli, after.cli)):
        suffix = f"@{host}" if host else ""
        selections.update({key + suffix: value for key, value in
                           _migration_cli_selections(current, before.cli, host_name=host).items()})
        candidate.update({key + suffix: value for key, value in
                          _migration_cli_selections(proposed, after.cli, host_name=host).items()})
    legacy_choices = {**selections, **legacy_unavailable}
    candidate_choices = {**candidate, **candidate_unavailable}
    if differences := sorted(key for key in legacy_choices.keys() | candidate_choices.keys()
                             if legacy_choices.get(key) != candidate_choices.get(key)):
        raise ValueError(f"effective migration settings changed: {', '.join(differences)}")
    with role_map.stored_role_map():
        legacy_holds = _migration_worker_hold_settings(legacy, record, canonical=role_first)
        candidate_holds = _migration_worker_hold_settings(proposed, record, canonical=True)
    if differences := [key for key, settings in legacy_holds.items() if settings != candidate_holds[key]]:
        raise ValueError(f"effective migration worker hold settings changed: {', '.join(differences)}")
    legacy_pins = _migration_pinned_selections(record, legacy, legacy_launches)
    candidate_pins = _migration_pinned_selections(record, proposed, candidate_launches)
    if differences := sorted(key for key in legacy_pins.keys() | candidate_pins.keys()
                             if legacy_pins.get(key) != candidate_pins.get(key)):
        raise ValueError(f"effective migration settings changed: {', '.join(differences)}")
    selections.update(legacy_pins)
    if publication and not registry_rows.approved_role_form(before.models):
        after = _migration_publication_edits(after)
        if preview:
            proposed = _migration_configuration(repo, after)
            roles, unavailable, launches = _migration_role_selections(proposed, canonical=True, producer_alternate=True)
            for key in unavailable:
                _ = selections.pop(key, None)
            selections.update(roles)
            selections.update(_migration_named_selections(proposed, record, named_keys))
            selections.update(_migration_pinned_selections(record, proposed, launches))
    return after, selections


MIGRATION_APPROVED_PROFILES = (
    ("producer", role_profile("codex", "astra", "medium")),
    ("showrunner", role_profile("codex", "sol", "high")),
    ("worker.review", role_profile("claude", "", "")),
)
MIGRATION_MESSAGE_REVIEW_PROFILE = role_profile("claude", "opus", "medium")


def _migration_publication_edits(pure: ConfigurationPair) -> ConfigurationPair:
    """Apply the approved edits to the converted role profiles."""
    roles = registry_rows.parse_registry(pure.models).get("roles", {})
    models = pure.models
    if MESSAGE_REVIEW_TASK not in roles:
        unit = roles.get("unit", "")
        unit_line = f"unit={unit}\n"
        lines = models.splitlines(keepends=True)
        in_roles = False
        for index, line in enumerate(lines):
            if line.startswith("["):
                in_roles = line == "[roles]\n"
            if in_roles and unit and line == unit_line:
                reviewer_line = f"{MESSAGE_REVIEW_TASK}={MIGRATION_MESSAGE_REVIEW_PROFILE.value()}\n"
                lines[index + 1:index + 1] = ["\n", f"# text: {MIGRATION_ROLE_PROFILE_FORMAT}\n", reviewer_line]
                models = "".join(lines)
                break
        else:
            raise ValueError("Publication requires the canonical [roles] unit line (unit=family:model:effort).")
    edits: list[registry_rows.RowChange] = []
    for key, replacement in MIGRATION_APPROVED_PROFILES:
        value = roles.get(key, roles["worker"])
        profiles = parse_role_profiles(value)
        if replacement.model:
            if profiles[0].family == replacement.family:
                continue
            updated = (profiles[0], replacement)
        else:
            updated = tuple(profile._replace(effort=NativeDefaultEffort()) if profile.family == replacement.family
                            and profile.effort == ConfiguredEffort("xhigh") else profile for profile in profiles)
        if updated != profiles:
            edits.append(registry_rows.RowChange("roles", key, f"{key}={_profile_entries(updated)}"))
    return pure._replace(models=registry_rows.replay(models, edits, False) if edits else models)


def _verified_migration(repo: Path, before: ConfigurationPair, *,
                        publication: bool, preview: bool = False) -> tuple[ConfigurationPair, dict[str, MigrationSelection]]:
    pure = _role_migration_candidate(before)
    return _verify_role_migration(repo, before, pure, publication=publication, preview=preview)


def preview_role_migration(repo: Path, base: str = "HEAD", *, publication: bool = False) -> RoleMigrationPreview:
    """Build and compare the candidate files from one committed revision."""
    from difflib import unified_diff

    parent = _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}")
    before = _configuration_at(repo, parent)
    after, selections = _verified_migration(repo, before, publication=publication, preview=True)
    diffs = {path: "".join(unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                      f"a/{path}", f"b/{path}"))
             for path, old, new in ((REGISTRY_PATH, before.models, after.models), (CLI_PATH, before.cli, after.cli))}
    return RoleMigrationPreview(parent, before, after, diffs, selections)


MIGRATION_HOST_CHECKS = frozenset(("named_worker_holds", "quota", "rendered_notices", "launch_tier",
                                  "pacer_history", "catalog_warnings", "native_director_counts"))


class MigrationHostProof(NamedTuple):
    host: str
    reader_revision: str
    models_hash: str
    cli_hash: str
    checks: frozenset[str]


class MigrationProofRecord(TypedDict):
    host: str
    reader_revision: str
    models_hash: str
    cli_hash: str
    checks: list[str]


class MigrationJournalEntry(NamedTuple):
    migration_id: str
    branch: str
    parent: str
    before_hashes: tuple[str, str]
    candidate_blobs: tuple[str, str]
    target_commit: str
    preview_parent: str
    pending_hosts: tuple[str, ...] = ()

    @classmethod
    def read(cls, path: Path) -> MigrationJournalEntry | None:
        try:
            fields = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return None
        if "target_commit" not in fields:
            return None
        before_models, before_cli = cast(list[str], fields["before_hashes"])
        models_blob, cli_blob = cast(list[str], fields["candidate_blobs"])
        parent = cast(str, fields["parent"])
        return cls(cast(str, fields["migration_id"]), cast(str, fields["branch"]), parent,
                   (before_models, before_cli), (models_blob, cli_blob), cast(str, fields["target_commit"]),
                   cast(str, fields.get("preview_parent", parent)), tuple(cast(list[str], fields.get("pending_hosts", []))))

    def write(self, path: Path) -> None:
        write_text_atomic(path, json.dumps(self._asdict()) + "\n", new_file_mode=0o600)


class MigrationHostReceipt(NamedTuple):
    host: str
    reader_revision: str
    configuration_revision: str
    models_hash: str
    cli_hash: str
    cli_selections: dict[str, MigrationSelection]


class MigrationReceiptRecord(TypedDict):
    host: str
    reader_revision: str
    configuration_revision: str
    models_hash: str
    cli_hash: str


def deployed_reader_revision() -> str:
    """Read the deployed configuration reader revision."""
    return _git(Path(__file__).resolve().parents[2], "rev-parse", "HEAD")


def _migration_path(repo: Path, key: str) -> Path:
    name = hashlib.sha256(key.encode()).hexdigest()
    directory = _git(repo, "rev-parse", "--path-format=absolute", "--git-dir")
    return Path(directory) / f"role-migration-{name}.json"


def _migration_blobs(repo: Path, commit: str) -> tuple[str, str]:
    models, cli = (_git(repo, "ls-tree", "--format=%(objectname)", commit, "--", path)
                   for path in (REGISTRY_PATH, CLI_PATH))
    return models, cli


def _verify_migration_commit(repo: Path, entry: MigrationJournalEntry) -> None:
    saved = _migration_blobs(repo, entry.target_commit)
    parent = _git(repo, "show", "-s", "--format=%P", entry.target_commit).partition(" ")[0]
    if saved != entry.candidate_blobs or parent != entry.parent:
        raise ValueError("the migration commit differs from its journal")


def _contains_commit(repo: Path, tip: str, commit: str) -> bool:
    return _git(repo, "merge-base", tip, commit) == commit


def _migration_host_aliases() -> dict[str, str]:
    return {name.casefold(): workstation.alias for workstation in machines.workstations()
            for name in (workstation.alias, *workstation.host_names)}


def _require_migration_proofs(candidate: ConfigurationPair, proofs: Sequence[MigrationHostProof],
                              hosts: Sequence[str] | None = None) -> tuple[str, ...]:
    hashes = candidate.hashes
    complete = [proof for proof in proofs if proof.reader_revision and (proof.models_hash, proof.cli_hash) == hashes
                and MIGRATION_HOST_CHECKS <= proof.checks]
    if hosts is None:
        if len({proof.host for proof in complete if proof.host}) < 2 or len(complete) != len(proofs):
            raise ValueError("the candidate pair needs complete proofs from both hosts")
        return ()
    aliases = _migration_host_aliases()
    proven = {aliases.get(proof.host.casefold(), proof.host.casefold()) for proof in complete if proof.host}
    required = {aliases.get(host.casefold(), host.casefold()) for host in hosts if host}
    if not required or not required <= proven:
        raise ValueError("the candidate pair needs a complete proof for each requested host and at least one host")
    return tuple(sorted(set(aliases.values()) - proven))


def _migration_move(repo: Path, target: str, pending: waiting_rows.LockedJournal) -> None:
    from scripts.lib import waiting_rows

    move = waiting_rows.move_target(repo, target, pending, fast_forward=True, allow_contained=True)
    if move.head != move.tip:
        rows = waiting_rows.check_move(repo, move, pending, configuration_pair=True)
        waiting_rows.apply_move(repo, rows, pending)


def _migration_base_matches(blobs: tuple[str, str], before_blobs: tuple[str, str],
                            candidate_blobs: tuple[str, str]) -> bool:
    return all(current in (before, after) for current, before, after in
               zip(blobs, before_blobs, candidate_blobs, strict=True))


class MigrationPublicationBase(NamedTuple):
    """Use the journal or HEAD when the caller omits a base revision."""

    revision: str


def _migration_publication_pair(repo: Path, preview: RoleMigrationPreview | MigrationPublicationBase,
                                entry: MigrationJournalEntry | None) -> tuple[str, ConfigurationPair, ConfigurationPair]:
    if isinstance(preview, MigrationPublicationBase):
        if entry is not None:
            _verify_migration_commit(repo, entry)
            if preview.revision and _git(repo, "rev-parse", "--verify", f"{preview.revision}^{{commit}}") != entry.preview_parent:
                raise ValueError("the requested migration base differs from its journal")
            before = _configuration_at(repo, entry.preview_parent)
            if before.hashes != entry.before_hashes:
                raise ValueError("the migration base differs from its journal")
            return entry.preview_parent, before, _configuration_at(repo, entry.target_commit)
        revision = preview.revision or "HEAD"
        parent = _git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}")
        before = _configuration_at(repo, parent)
        after, _ = _verified_migration(repo, before, publication=True)
        return parent, before, after
    if _configuration_at(repo, preview.parent) != preview.before:
        raise ValueError("the migration preview does not match its base")
    after, _ = _verified_migration(repo, preview.before, publication=True)
    if after != preview.after:
        raise ValueError("the migration preview does not match the approved candidate")
    return preview.parent, preview.before, after


def publish_role_migration(repo: Path, migration_id: str, preview: RoleMigrationPreview | MigrationPublicationBase,
                           proofs: Sequence[MigrationHostProof], *, hosts: Sequence[str] | None = None) -> str:
    """Publish the verified pair with one conditional branch update."""
    from scripts.lib import land_main, main_push_lock, waiting_rows

    if not migration_id:
        raise ValueError("a migration ID is required")
    repo = repo.resolve()
    journal_path = _migration_path(repo, migration_id)
    with (main_push_lock.main_push_lock(repo),
          _registry_publication_lock(journal_path.with_suffix(".lock")),
          waiting_rows.locked_journal(waiting_rows.journal_path()) as pending):
        branch = _git(repo, "symbolic-ref", "--short", "HEAD")
        entry = MigrationJournalEntry.read(journal_path)
        parent, before, after = _migration_publication_pair(repo, preview, entry)
        pending_hosts = _require_migration_proofs(after, proofs, hosts)
        before_blobs = _migration_blobs(repo, parent)
        blobs = (_git(repo, "hash-object", "-w", "--stdin", input_text=after.models),
                 _git(repo, "hash-object", "-w", "--stdin", input_text=after.cli))
        if entry is not None and (entry.migration_id, entry.branch, entry.before_hashes, entry.candidate_blobs) != (
                migration_id, branch, before.hashes, blobs):
            raise ValueError("the migration ID belongs to a different candidate")
        failure = "remote branch changed during publication"
        for attempts_left in range(3, -1, -1):
            tip = _fetch(repo, branch)
            head = _git(repo, "rev-parse", "HEAD")
            head_blobs = _migration_blobs(repo, head)
            if not _migration_base_matches(head_blobs, before_blobs, blobs):
                raise ValueError("the local configuration revision differs from the migration preview")
            if entry is not None and _contains_commit(repo, tip, entry.target_commit):
                _verify_migration_commit(repo, entry)
                _migration_move(repo, entry.target_commit, pending)
                return entry.target_commit
            remote_blobs = _migration_blobs(repo, tip)
            if not _migration_base_matches(remote_blobs, before_blobs, blobs):
                raise ValueError("a configuration file changed after the migration preview")
            move = waiting_rows.move_target(repo, tip, pending, fast_forward=True)
            if not _migration_base_matches(_migration_blobs(repo, move.head), before_blobs, blobs):
                raise ValueError("the local configuration revision differs from the migration preview")
            if remote_blobs == blobs:
                if hosts is not None:
                    tip_parent = _git(repo, "show", "-s", "--format=%P", tip).partition(" ")[0]
                    MigrationJournalEntry(migration_id, branch, tip_parent, before.hashes, blobs, tip, parent,
                                          pending_hosts).write(journal_path)
                _migration_move(repo, tip, pending)
                return tip
            if not attempts_left:
                break
            if entry is None or entry.parent != tip:
                target = _configuration_commit(repo, tip, dict(zip((REGISTRY_PATH, CLI_PATH), blobs, strict=True)),
                                               f"migrate role configuration {migration_id}")
                entry = MigrationJournalEntry(migration_id, branch, tip, before.hashes, blobs, target, parent,
                                              pending_hosts)
                entry.write(journal_path)
            trial = waiting_rows.move_target(repo, entry.target_commit, pending, fast_forward=True)
            _ = waiting_rows.check_move(repo, trial, pending, configuration_pair=True)
            _verify_migration_commit(repo, entry)
            try:
                landed = land_main.land(repo, entry.target_commit, branch)
            except (OSError, land_main.LandError) as error:
                failure = str(error)
                continue
            if isinstance(landed.hook, land_main.HookFailed):
                print(land_main.hook_report(landed.hook), file=sys.stderr)
            _migration_move(repo, entry.target_commit, pending)
            return entry.target_commit
        raise OSError(f"migration publication unconfirmed: {failure}")


def _record_migration_receipt(repo: Path, text: str) -> None:
    record = cast(MigrationReceiptRecord, json.loads(text))
    host, revision = record["host"], record["configuration_revision"]
    path = _migration_path(repo, f"host:{revision}:{host}")
    write_text_atomic(path, text + "\n", new_file_mode=0o600)
    for journal in path.parent.glob("role-migration-*.json"):
        entry = MigrationJournalEntry.read(journal)
        if entry is None or entry.target_commit != revision or not entry.pending_hosts:
            continue
        alias = _migration_host_aliases().get(host.casefold(), host.casefold())
        if (alias not in entry.pending_hosts or not record["reader_revision"]
                or (record["models_hash"], record["cli_hash"]) != _configuration_at(repo, revision).hashes):
            continue
        with _registry_publication_lock(journal.with_suffix(".lock")):
            current = MigrationJournalEntry.read(journal)
            if current is not None and current.target_commit == revision and alias in current.pending_hosts:
                current._replace(pending_hosts=tuple(name for name in current.pending_hosts if name != alias)).write(journal)


def reconcile_role_migration(repo: Path, commit: str, host: str) -> MigrationHostReceipt:
    """Verify and record one host's installed configuration pair."""
    from scripts.lib import waiting_rows

    repo = repo.resolve()
    try:
        revision = _git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}")
    except OSError:
        _ = _fetch(repo, _git(repo, "symbolic-ref", "--short", "HEAD"))
        revision = _git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}")
    expected = _configuration_at(repo, revision)
    models_path, cli_path = repo / REGISTRY_PATH, repo / CLI_PATH
    with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
        _migration_move(repo, revision, pending)
        models, cli = _read_configuration_pair(models_path, cli_path, waiting_rows.move_marker(repo))
        pair = ConfigurationPair(models, cli.text, cli_path.exists())
        if pair != expected:
            raise ValueError("the installed configuration pair differs from the migration commit")
        selections = _migration_cli_selections(_migration_configuration(repo, pair), pair.cli)
        receipt = MigrationHostReceipt(host, deployed_reader_revision(), revision, *pair.hashes, selections)
    _record_migration_receipt(repo, json.dumps(receipt._asdict()))
    return receipt


def _catalog_replay(before: str, written: str, catalog: list[registry_rows.RowChange]) -> waiting_rows.RegistryReplay:
    values = registry_rows.values(written)
    undo = registry_rows.changes(written, before)

    def replay(head: str, local: str, target: str) -> str:
        committed, current = registry_rows.values(head), registry_rows.values(local)
        catalog_text = registry_rows.replay(head, catalog, True)
        catalog_values = registry_rows.values(catalog_text)
        prior = [row for row in registry_rows.changes(catalog_text, head)
                 if current.get((row.section, row.key)) == catalog_values.get((row.section, row.key))]
        prior += [row for row in undo if current.get(key := (row.section, row.key)) == values.get(key) != committed.get(key)]
        ordinary = registry_rows.replay(local, prior, False)
        merged = registry_rows.replay(registry_rows.replay_pending(head, ordinary, target), catalog, True)
        return _role_window_comments(merged)

    return replay


class PendingRegistryCommit(NamedTuple):
    """A commit receipt is unavailable."""


@dataclass(frozen=True)
class ConfirmedRegistryCommit:
    commit_id: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", self.commit_id):
            raise ValueError("invalid registry commit ID")


class PublishedRegistry(NamedTuple):
    changed: bool
    revision: str
    receipt: PendingRegistryCommit | ConfirmedRegistryCommit = PendingRegistryCommit()


class PilotProfilePublication(NamedTuple):
    key: str
    triple: RoleProfile
    intent_id: str

    @property
    def description(self) -> str:
        return f"update role profile {self.key} for pilot intent {self.intent_id}"

    def row(self, text: str) -> registry_rows.RowChange:
        section, key = registry_rows.role_write_address(registry_rows.parse_role_key(self.key),
            role_first=roles_configured(text), approved=registry_rows.approved_role_form(text))
        return registry_rows.RowChange(section, key, f"{key}={self.triple.value()}")


def _pilot_repository(registry: Path) -> tuple[Path, SharedRegistry]:
    path = registry.resolve()
    target = _publish_repository(path)
    if (not isinstance(target, SharedRegistry) or path != DEFAULT_PATH.resolve()
            or os.environ.get("MODELS_CONFIG_PUBLISH") in ("0", "later")):
        raise ValueError("pilot profile publication requires the shared registry")
    return path, target


def _pilot_commit(repo: Path, tip: str, pilot: PilotProfilePublication) -> PendingRegistryCommit | ConfirmedRegistryCommit:
    from scripts.lib import main_publish

    commit = _git(repo, "log", "-1", "--format=%H", "--fixed-strings",
                  f"--grep={main_publish.REGISTRY_SUBJECT}{pilot.description}", tip, "--", REGISTRY_PATH)
    if not commit:
        return PendingRegistryCommit()
    before = _git(repo, "show", f"{commit}^:{REGISTRY_PATH}", strip_output=False)
    after = _git(repo, "show", f"{commit}:{REGISTRY_PATH}", strip_output=False)
    if (_git(repo, "show", "-s", "--format=%s", commit) != main_publish.REGISTRY_SUBJECT + pilot.description
            or _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", commit) != REGISTRY_PATH
            or ("roles", pilot.key) in registry_rows.role_values(before)
            or registry_rows.changes(before, after) != [pilot.row(before)]):
        raise ValueError(f"{pilot.key}: the pilot publication receipt is invalid")
    return ConfirmedRegistryCommit(commit)


def pilot_profile_commit(registry: Path, pilot: PilotProfilePublication) -> PendingRegistryCommit | ConfirmedRegistryCommit:
    """Verify the installed receipt and the row at the current shared revision."""
    from scripts.lib import main_push_lock

    _, target = _pilot_repository(registry)
    if (production := main_push_lock.running_merge(target.repository)) is not None:
        raise OSError(f"A merge of {production} runs now. Run the same command again when it ends.")
    repo = target.repository
    head = _git(repo, "rev-parse", "HEAD")
    commit = _pilot_commit(repo, head, pilot)
    if isinstance(commit, ConfirmedRegistryCommit):
        branch = _git(repo, "symbolic-ref", "HEAD")
        shared = _git(repo, "ls-remote", "--exit-code", "origin", branch).partition("\t")[0]
        if shared != head:
            raise OSError("the host has not received the shared registry revision")
        _require_shared_pilot_row(_git(repo, "show", f"{shared}:{REGISTRY_PATH}", strip_output=False), pilot)
    return commit


def _require_shared_pilot_row(text: str, pilot: PilotProfilePublication) -> None:
    if registry_rows.role_values(text).get(("roles", pilot.key)) != pilot.triple.value():
        raise ValueError(f"{pilot.key}: the published pilot row changed")


@contextmanager
def _registry_publication_lock(path: Path) -> Generator[None]:
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _publish(repo: Path, path: Path, description: str, replay_registry: waiting_rows.RegistryReplay, *,
             edit_after_fetch: Callable[[str], str] | None = None,
             local_lock: Path | None = None,
             pilot: PilotProfilePublication | None = None) -> PublishedRegistry:
    from scripts.lib import land_main, waiting_rows

    def local_edit() -> AbstractContextManager[None]:
        return _registry_publication_lock(local_lock) if local_lock is not None else nullcontext()

    with local_edit():
        head_and_branch = _git(repo, "rev-parse", "HEAD", "--symbolic-full-name", "HEAD").splitlines()
    if len(head_and_branch) != 2 or not head_and_branch[1].startswith("refs/heads/"):
        raise OSError("registry publication refused: HEAD is not on a branch")
    base, reference = head_and_branch
    branch = reference.removeprefix("refs/heads/")
    try:
        remote = _fetch(repo, branch)
    except OSError as error:
        raise OSError(f"registry publication refused: fetch failed: {error}") from error
    try:
        with local_edit():
            _fast_forward(repo, path, remote, expected_head=base, replay_registry=replay_registry)
            if foreign := _git(repo, "rev-list", "--abbrev-commit", f"{remote}..HEAD").split():
                raise OSError(f"registry publication refused: HEAD has {len(foreign)} commits that are not on "
                              + f"origin/{branch}: {' '.join(foreign[:5])}")
    except FastForwardCheckFailed as error:
        raise OSError(f"registry publication refused: fast-forward check failed: {error}") from error

    def reconcile(confirmed: str, expected_head: str, receipt: ConfirmedRegistryCommit) -> PublishedRegistry:
        with local_edit():
            if pilot is None:
                changed = _reconcile_shared(repo, path, confirmed, expected_head, keep_local_rows=local_lock is not None)
            else:
                _fast_forward(repo, path, confirmed, expected_head=expected_head, replay_registry=replay_registry)
                changed = True
        return PublishedRegistry(changed, confirmed, receipt)

    last_error = ""
    for attempt in range(3):
        with local_edit(), ExitStack() as journal_lock:
            journal = journal_lock.enter_context(waiting_rows.locked_journal(waiting_rows.journal_path()))
            journal.restore(repo, "HEAD")
            base = _git(repo, "rev-parse", "HEAD")
            previous = _git(repo, "show", f"{base}:{REGISTRY_PATH}", strip_output=False)
            if pilot is not None:
                assert edit_after_fetch is not None
                latest = conf_reads.read_text(path)
                installed = _pilot_commit(repo, base, pilot)
                if isinstance(installed, ConfirmedRegistryCommit):
                    _require_shared_pilot_row(previous, pilot)
                    _require_shared_pilot_row(latest, pilot)
                    return PublishedRegistry(False, base, installed)
                if ("roles", pilot.key) in registry_rows.role_values(latest):
                    raise ValueError(f"{pilot.key}: the pilot requires an absent override")
                contents = edit_after_fetch(previous)
                if registry_rows.changes(previous, contents) != [pilot.row(previous)]:
                    raise ValueError(f"{pilot.key}: only the new pilot row can change")
            elif edit_after_fetch is not None:
                latest = conf_reads.read_text(path)
                contents = edit_after_fetch(latest)
                if edit_after_fetch(previous) == previous:
                    if contents != latest:
                        raise ValueError("the local configuration differs from the confirmed profile")
                    return PublishedRegistry(False, base)
            else:
                contents = registry_text(path)
            if local_lock is None:
                journal_lock.close()
            if not registry_rows.changes(previous, contents):
                return PublishedRegistry(False, base)
            commit = _registry_commit(repo, base, contents if pilot is not None else registry_rows.space_groups(contents),
                                      description)
        try:
            landed = land_main.land(repo, commit, branch)
        except (OSError, land_main.LandError) as error:
            last_error = str(error)
            try:
                remote = _fetch(repo, branch)
                ancestor = _git(repo, "merge-base", commit, remote)
                remote_text = _git(repo, "show", f"{remote}:{REGISTRY_PATH}") + "\n"
                shared = ancestor == commit or (edit_after_fetch is None and ancestor == base and not registry_rows.changes(
                    remote_text, replay_registry(previous, contents, remote_text)))
            except OSError as retry_error:
                last_error = str(retry_error)
                break
            if shared:
                if pilot is not None:
                    _require_shared_pilot_row(remote_text, pilot)
                elif edit_after_fetch is not None and edit_after_fetch(remote_text) != remote_text:
                    raise ValueError("the shared configuration changed after publication")
                receipt = ConfirmedRegistryCommit(commit if ancestor == commit else remote)
                return reconcile(remote, base, receipt)
            try:
                if attempt < 2:
                    with local_edit():
                        _fast_forward(repo, path, remote, expected_head=base, replay_registry=replay_registry)
            except OSError as retry_error:
                last_error = f"retry fast-forward check failed: {retry_error}"
                break
            continue
        if isinstance(landed.hook, land_main.HookFailed):
            print(land_main.hook_report(landed.hook), file=sys.stderr)
        confirmed = commit
        if edit_after_fetch is not None and isinstance(landed.push, land_main.AlreadyLanded):
            confirmed = _fetch(repo, branch)
            remote_text = _git(repo, "show", f"{confirmed}:{REGISTRY_PATH}", strip_output=False)
            if pilot is not None:
                published = _pilot_commit(repo, confirmed, pilot)
                if isinstance(published, PendingRegistryCommit):
                    raise ValueError(f"{pilot.key}: no shared pilot publication receipt")
                _require_shared_pilot_row(remote_text, pilot)
                return reconcile(confirmed, base, published)
            if edit_after_fetch(remote_text) != remote_text:
                raise ValueError("the shared configuration changed after publication")
        return reconcile(confirmed, base, ConfirmedRegistryCommit(confirmed))
    state = "is edited but not shared; " if edit_after_fetch is None else ""
    raise OSError(f"{path}: {state}publish failed after at most 3 tries: {last_error}")


def _publish_lock_path(target: SharedRegistry | UnpublishedRegistry, path: Path) -> Path:
    if isinstance(target, SharedRegistry):
        return target.git_directory / "models-config.publish.lock"
    return path.with_name(path.name + ".lock")


def _on_main(target: SharedRegistry) -> bool:
    return _git(target.repository, "symbolic-ref", "--short", "HEAD") == "main"


def publish_pending(registry: Path, *, leave_to_merge: bool = False) -> bool:
    """Publish rows that main does not have yet; return False at once when main is busy.

    With `leave_to_merge`, also return False while a merge runs: its push adds the rows to main.
    """
    from scripts.lib import main_push_lock, waiting_rows
    path = registry.resolve()
    target = _publish_repository(path)
    if (not isinstance(target, SharedRegistry) or path != DEFAULT_PATH.resolve()
            or os.environ.get("MODELS_CONFIG_PUBLISH") == "0"):
        return False
    if leave_to_merge and main_push_lock.merge_running(target.repository):
        return False
    head = _git(target.repository, "show", f"HEAD:{REGISTRY_PATH}") + "\n"
    if not waiting_rows.move_marker(target.repository).exists() and not registry_rows.changes(head, registry_text(path)):
        return False
    with ExitStack() as locks:
        if _on_main(target):
            try:
                locks.enter_context(main_push_lock.main_push_lock(target.repository, wait=False))
            except BlockingIOError:
                return False
        lock = locks.enter_context(_publish_lock_path(target, path).open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _publish(target.repository, path, "rows written while main was busy", registry_rows.replay_pending).changed


class RegistryPublication(StrEnum):
    SHARED = "confirmed"
    DEFERRED = "deferred"
    LOCAL_ONLY = "disabled"
    UNCONFIRMED = "unconfirmed"


class SavedRegistry(NamedTuple):
    text: str
    changed: bool
    publication: RegistryPublication
    detail: str = ""
    receipt: PendingRegistryCommit | ConfirmedRegistryCommit = PendingRegistryCommit()

    @property
    def commit_id(self) -> str | None:
        return self.receipt.commit_id if isinstance(self.receipt, ConfirmedRegistryCommit) else None


def store_registry(registry: Path, before: str, after: str, description: str, *,
                   additive_catalog: bool = False) -> str:
    """Save the registry and report a publication failure to existing callers."""
    saved = save_registry(registry, before, after, description, additive_catalog=additive_catalog)
    if saved.publication == RegistryPublication.UNCONFIRMED:
        raise OSError(f"the rows are live; main does not have them yet: {saved.detail}; the notes timer tries again")
    return saved.text


def _check_migration_editor(before: str, latest: str, changes: Sequence[registry_rows.RowChange]) -> None:
    if not changes or not roles_configured(latest):
        return
    approved = registry_rows.approved_role_form(latest)
    current = registry_rows.role_values(latest)
    if not approved and not all(("roles", key) in current for key in ROLE_DEFAULT_KEYS):
        return
    if (registry_rows.approved_role_form(before) if approved
            else all(("roles", key) in registry_rows.role_values(before) for key in ROLE_DEFAULT_KEYS)):
        return
    for change in changes:
        section, key = change.section, change.key
        function = section.partition(".")[0]
        if ((section == "assignments" and key.partition(".")[0] in ("cli", "direct", "production", "design_roles"))
                or (section, key) == PRODUCER_PROFILE_ROW or section in ("cli.claude", "cli.codex")
                or any(f"{function}.{key}" == task and section in (f"{function}.claude", f"{function}.codex")
                       for task in ROLE_LAUNCH_TASKS.values())
                or (approved and (section == "role_service_tiers"
                    or (section == "roles" and key.rpartition(".")[2] in registry_rows.ROLE_SETTINGS)))
                or (section == f"{function}.options" and key.partition(".")[0] == "codex_service_tier"
                    and function in ("cli", "direct", "production", "design_roles", "producer_defaults"))):
            raise ValueError("role configuration changed during this edit. Read the current settings and retry.")


def save_registry(registry: Path, before: str, after: str, description: str, *,
                  additive_catalog: bool = False, edit_latest: Callable[[str], str] | None = None,
                  read_after_failed_publish: bool = False, publish_conditionally: bool = False,
                  profile_operation: str = "", confirm_revision: Callable[[str], None] | None = None) -> SavedRegistry:
    """Return the local save and the outcome of publication."""
    path = registry.resolve()
    approved = registry_rows.approved_role_form(after)
    if not additive_catalog and not approved:
        role_edits = [change for change in registry_rows.changes(before, after)
                      if change.section == "roles" and change.key.rpartition(".")[2] in registry_rows.ROLE_SETTINGS]
        if role_edits:
            after = registry_rows.replay_role_edits(after, role_edits)
    changes = [row for row in registry_rows.changes(before, after)
               if not additive_catalog or row.section in ("codex.agents", "codex.families")]
    named_keys = tuple(role._replace(setting="model").encoded() for row in changes
                         if (role := registry_rows.role_row_key(registry_rows.RegistryRow(
                             row.section, row.key, "", ""), approved=approved)) is not None
                         and role.components and role.encoded() not in ROLE_DEFAULT_KEYS)
    if named_keys:
        from scripts.production import staff

        record = _profile_staff_snapshot()
        profile_keys = _test_profile_keys(named_keys, record)
        unowned_keys = tuple(key for key in named_keys
                             if _unowned_test_unit_address(registry_rows.parse_role_key(key), record))

        def check_profiles() -> None:
            if profile_keys:
                _require_available_profile(profile_keys, test_member=True, operation=profile_operation)
            if unowned_keys:
                _require_available_profile(unowned_keys, test_member=True, operation=profile_operation,
                                           test_destination_only=True)

        check_profiles()
        if (profile_keys or unowned_keys) and staff.is_owner():
            validate = edit_latest

            def check_fence(latest: str) -> str:
                check_profiles()
                return (validate(latest) if validate is not None else
                        registry_rows.replay(latest, changes, additive_catalog))

            edit_latest = check_fence
    replay = registry_rows.replay_pending
    target = _publish_repository(path)
    lock_path = _publish_lock_path(target, path)
    publish = os.environ.get("MODELS_CONFIG_PUBLISH")
    shared = isinstance(target, SharedRegistry) and path == DEFAULT_PATH.resolve()
    if (publish_conditionally and edit_latest is not None and shared and isinstance(target, SharedRegistry)
            and publish not in ("0", "later")):
        return _save_conditional_registry(target, path, description, edit_latest, profile_operation=profile_operation,
                                          confirm_revision=confirm_revision)
    with ExitStack() as locks:
        lock = locks.enter_context(lock_path.open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        if isinstance(target, SharedRegistry):
            from scripts.lib import waiting_rows
            journal = locks.enter_context(waiting_rows.locked_journal(waiting_rows.journal_path()))
            journal.restore(target.repository, "HEAD")
        latest = conf_reads.read_text(path) if edit_latest is not None else registry_text(path)
        _check_migration_editor(before, latest, changes)
        if edit_latest is not None:
            before, after = latest, edit_latest(latest)
            changes = registry_rows.changes(before, after)
        result = registry_rows.replay(latest, changes, additive_catalog) if changes else latest
        changed = registry_rows.values(latest) != registry_rows.values(result)
        if additive_catalog:
            formatted = _role_window_comments(result)
            if changes or formatted != result:
                replay = _catalog_replay(latest, formatted, changes)
            changed = changed or formatted != result
            result = formatted
        if changed:
            if latest == before and not additive_catalog:
                result = registry_rows.space_groups(after)
            write_text_atomic(path, result)
    if not shared or not isinstance(target, SharedRegistry):
        return SavedRegistry(result, changed, RegistryPublication.LOCAL_ONLY)
    if publish == "0":
        return SavedRegistry(result, changed, RegistryPublication.LOCAL_ONLY)
    if publish == "later":
        return SavedRegistry(result, changed, RegistryPublication.DEFERRED)
    from scripts.lib import main_push_lock
    try:
        if main_push_lock.merge_running(target.repository):
            # Main must not move under a merge; its push publishes the rows.
            return SavedRegistry(result, changed, RegistryPublication.DEFERRED, "the running merge adds the rows to main")
        with ExitStack() as locks:
            if _on_main(target):
                locks.enter_context(main_push_lock.main_push_lock(target.repository))
            lock = locks.enter_context(lock_path.open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                publication = _publish(target.repository, path, description, replay)
            except (OSError, subprocess.SubprocessError):
                if read_after_failed_publish:
                    try:
                        result = conf_reads.read_text(path)
                    except (OSError, UnicodeError) as error:
                        raise ValueError(f"Cannot read the registry after publication failed. {error}") from error
                raise
            result = registry_text(path)
    except (OSError, subprocess.SubprocessError) as error:
        return SavedRegistry(result, changed, RegistryPublication.UNCONFIRMED, " ".join(str(error).splitlines()))
    return SavedRegistry(result, changed, RegistryPublication.SHARED, receipt=publication.receipt)


def _save_conditional_registry(target: SharedRegistry, path: Path, description: str,
                               edit_latest: Callable[[str], str], *,
                               profile_operation: str = "", confirm_revision: Callable[[str], None] | None = None,
                               pilot: PilotProfilePublication | None = None) -> SavedRegistry:
    """Validate against the shared tip before committing a conditional row edit."""
    from scripts.lib import main_push_lock

    def merge_pending() -> SavedRegistry:
        assert pilot is not None
        commit = _pilot_commit(target.repository, "HEAD", pilot)
        return SavedRegistry(conf_reads.read_text(path), False, RegistryPublication.DEFERRED,
                             "retry after the running merge", receipt=commit)

    try:
        if pilot is not None and main_push_lock.merge_running(target.repository):
            return merge_pending()
        with ExitStack() as locks:
            lock_path = _publish_lock_path(target, path)
            if not profile_operation:
                if _on_main(target):
                    locks.enter_context(main_push_lock.main_push_lock(target.repository, wait=pilot is None))
                locks.enter_context(_registry_publication_lock(lock_path))
            if main_push_lock.merge_running(target.repository):
                if pilot is not None:
                    return merge_pending()
                return SavedRegistry(conf_reads.read_text(path), False, RegistryPublication.UNCONFIRMED,
                                     "retry the same edit after the running merge")
            result = _publish(target.repository, path, description, registry_rows.replay_pending,
                              edit_after_fetch=edit_latest, local_lock=lock_path if profile_operation else None,
                              pilot=pilot)
            if confirm_revision is not None:
                confirm_revision(result.revision)
            return SavedRegistry(conf_reads.read_text(path), result.changed, RegistryPublication.SHARED,
                                 receipt=result.receipt)
    except BlockingIOError as error:
        if pilot is not None:
            commit = _pilot_commit(target.repository, "HEAD", pilot)
            return SavedRegistry(conf_reads.read_text(path), False, RegistryPublication.DEFERRED,
                                 "the registry publication lock is busy", receipt=commit)
        return SavedRegistry(conf_reads.read_text(path), False, RegistryPublication.UNCONFIRMED,
                             " ".join(str(error).splitlines()))
    except (OSError, subprocess.SubprocessError) as error:
        return SavedRegistry(conf_reads.read_text(path), False, RegistryPublication.UNCONFIRMED,
                             " ".join(str(error).splitlines()))


@final
class Arguments(argparse.Namespace):
    command: str = ""
    registry: Path
    before: Path = Path("/dev/stdin")
    after: Path = Path()
    description: str = "update registry"
    additive_catalog: bool = False
    launch: bool = False
    no_role_projection: bool = False
    launch_configuration_stdin: bool = False
    edit: bool = False
    family: str = ""
    task: str = ""
    role_key: str = ""
    role_default_key: str = ""
    unique_name: bool = False
    value: str = ""
    keys_only: bool = False
    repo: Path
    migration_base: str = ""
    migration_id: str = ""
    migration_proof: Path | None = None
    migration_target: str = ""
    host: str = ""
    hosts: str | None = None

    def __init__(self) -> None:
        super().__init__()
        self.registry = registry_path()
        self.repo = Path.cwd()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("command", choices=(
        "store", "catalog", "shell", "worker-window", "cli-rows", "cli-tier", "cli-value", "cli-family", "cli-refresh",
        "role-store", "role-tier", "role-profile", "changed-rows", "codex-pins", "migration-preview", "migration-publish",
        "migration-reconcile", "migration-reader-revision"))
    _ = parser.add_argument("--launch", action="store_true")
    _ = parser.add_argument("--no-role-projection", action="store_true")
    _ = parser.add_argument("--launch-configuration-stdin", action="store_true")
    _ = parser.add_argument("--edit", action="store_true")
    _ = parser.add_argument("--registry", type=Path)
    _ = parser.add_argument("--before", type=Path, default=Path("/dev/stdin"))
    _ = parser.add_argument("--after", type=Path, default=Path())
    _ = parser.add_argument("--description", default="update registry")
    _ = parser.add_argument("--additive-catalog", action="store_true")
    _ = parser.add_argument("--family", choices=("codex", "claude"))
    _ = parser.add_argument("--task", default="")
    _ = parser.add_argument("--role-key", default="")
    _ = parser.add_argument("--role-default-key", default="")
    _ = parser.add_argument("--unique-name", action="store_true")
    _ = parser.add_argument("--value", default="")
    _ = parser.add_argument("--keys-only", action="store_true")
    _ = parser.add_argument("--repo", type=Path, default=Path.cwd())
    _ = parser.add_argument("--migration-base", default="")
    _ = parser.add_argument("--migration-id", default="")
    _ = parser.add_argument("--migration-proof", type=Path, help="publication proofs or a reconciliation receipt to import")
    _ = parser.add_argument("--migration-target", default="")
    _ = parser.add_argument("--host", default="")
    _ = parser.add_argument("--hosts", help="comma-separated host names to prove before publication")
    arguments = parser.parse_args(namespace=Arguments())
    try:
        if arguments.command == "migration-reader-revision":
            print(deployed_reader_revision())
            return 0
        if arguments.command == "migration-preview":
            preview = preview_role_migration(arguments.repo, arguments.migration_base or "HEAD", publication=True)
            print(json.dumps({"parent": preview.parent, "before_hashes": preview.before.hashes,
                              "candidate_hashes": preview.after.hashes, "diffs": preview.diffs,
                              "selections": {key: {"profile": value.profile.value(), "tier": value.tier,
                                                   "compact_window": value.compact_window}
                                             for key, value in preview.selections.items()}}, indent=2))
            return 0
        if arguments.command == "migration-publish":
            if (proof_path := arguments.migration_proof) is None:
                raise ValueError("migration publication needs a proof file")
            records = cast(list[MigrationProofRecord], json.loads(proof_path.read_text(encoding="utf-8")))
            proofs = tuple(MigrationHostProof(proof["host"], proof["reader_revision"], proof["models_hash"],
                                             proof["cli_hash"], frozenset(proof["checks"])) for proof in records)
            base = MigrationPublicationBase(arguments.migration_base)
            hosts = None if arguments.hosts is None else tuple(host.strip() for host in arguments.hosts.split(","))
            print(publish_role_migration(arguments.repo, arguments.migration_id, base, proofs, hosts=hosts))
            return 0
        if arguments.command == "migration-reconcile":
            if arguments.migration_proof is not None:
                text = arguments.migration_proof.read_text(encoding="utf-8").rstrip("\n")
                _record_migration_receipt(arguments.repo, text)
                print(text)
                return 0
            if not arguments.migration_target or not arguments.host:
                raise ValueError("migration reconciliation needs a target commit and host")
            receipt = reconcile_role_migration(arguments.repo, arguments.migration_target, arguments.host)
            print(json.dumps(receipt._asdict(), indent=2))
            return 0
        if arguments.command == "cli-refresh":
            snapshot = decode_model_configuration(os.environ.get(OPERATION_ENVIRONMENT[0], ""))
            updated = RegistryEditBase(
                snapshot.path, snapshot.text, (), _read_cli(_cli_path(os.environ)), snapshot.frozen_catalog)
            print(f"{OPERATION_ENVIRONMENT[0]}={shlex.quote(_encoded(updated))}")
            return 0
        if arguments.command in ("cli-tier", "cli-value", "cli-family", "cli-rows"):
            configuration = launch_snapshot()
            if arguments.command == "cli-tier":
                print(_cli_tier(arguments.task, configuration))
                return 0
            if arguments.command == "cli-family":
                print(cli_family(arguments.task, configuration))
                return 0
            if arguments.command == "cli-value":
                print(_cli_value(arguments.task, configuration, require_saved_key=True))
                return 0
            catalog = _cli_launch_catalog.set(configuration)
            try:
                return _print_cli_rows(arguments, _cli_config(configuration))
            finally:
                _cli_launch_catalog.reset(catalog)
        if arguments.command == "codex-pins":
            for pin in codex_catalog_pins(launch_snapshot()):
                print(*pin, sep="\t")
            return 0
        if arguments.command == "role-tier":
            configuration = LaunchModelConfiguration(*_snapshot(
                os.environ, OPERATION_ENVIRONMENT[0], arguments.registry))
            print(_role_launch_tier(configuration, arguments.task, arguments.role_key))
            return 0
        if arguments.command == "role-profile" or (arguments.command == "shell" and arguments.launch):
            variable = OPERATION_ENVIRONMENT[0]
            environment = ({**os.environ, variable: sys.stdin.read()} if arguments.launch_configuration_stdin
                           else os.environ)
            configuration = LaunchModelConfiguration(*_snapshot(
                environment, variable, arguments.registry, synchronize=arguments.launch))
            resolve_role = arguments.command == "role-profile" or (
                roles_configured(configuration)
                and (bool(arguments.role_key) or arguments.task in ROLE_READ_TASKS.values()))
            profile = _shell_role_profile(configuration, arguments) if resolve_role else ""
            if arguments.launch:
                print(configuration_shell(configuration,
                                          project_roles=not (arguments.no_role_projection or arguments.task
                                                             or arguments.role_key)), end="")
            print(profile, end="")
            return 0
        if arguments.command == "role-store":
            key = registry_rows.parse_role_key(arguments.task)
            if key.setting != "model":
                raise ValueError(f"{key.encoded()}: role-store requires a model key")
            owner = _owner_for_role_key(key)
            base = RegistryEditBase(*_snapshot(os.environ, OPERATION_ENVIRONMENT[0], arguments.registry,
                                               synchronize=True))
            edit = prepare_profile_edit(key.role, owner, "", base, parse_role_profile(arguments.value),
                                        write_key=key.encoded())
            receipt = apply_profile_edit(edit, lambda: _owner_for_role_key(key))
            if receipt.publication == RegistryPublication.UNCONFIRMED:
                raise OSError(f"role profile publication unconfirmed: {receipt.detail}")
            updated = RegistryEditBase(base.path, receipt.text, registry_rows.configuration_rows(receipt.text), base.cli,
                                       base.frozen_catalog)
            print(configuration_shell(updated), end="")
            return 0
        if arguments.command == "worker-window":
            configuration = LaunchModelConfiguration(*_snapshot(
                os.environ, OPERATION_ENVIRONMENT[0], arguments.registry))
            section, _, task = arguments.task.partition(".")
            worker_kind = task if section == "direct" else f"astra-{task}" if section == "design_roles" else ""
            print(" ".join(compact_window_arguments("worker", configuration=configuration, worker_kind=worker_kind)))
            return 0
        if arguments.command == "shell":
            if arguments.edit:
                configuration = RegistryEditBase(*_snapshot(
                    os.environ, OPERATION_ENVIRONMENT[1], arguments.registry, synchronize=True))
            else:
                configuration = RegistryEditBase(*_snapshot(os.environ, "", arguments.registry))
            print(configuration_shell(configuration), end="")
            return 0
        conf_reads.record("models")
        before = arguments.before.read_text(encoding="utf-8")
        after = arguments.after.read_text(encoding="utf-8")
        if arguments.command == "changed-rows":
            for row in registry_rows.changes(before, after):
                print(f"[{row.section}] {row.key}")
        elif arguments.command == "catalog":
            print(registry_rows.catalog_text(before, after), end="")
        else:
            text = store_registry(arguments.registry, before, after, arguments.description,
                                  additive_catalog=arguments.additive_catalog)
            print(configuration_shell(RegistryEditBase(arguments.registry, text, registry_rows.configuration_rows(text))),
                  end="")
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


def _print_cli_rows(arguments: Arguments, config: conf.ConfigRead) -> int:
    suffix = f".{arguments.family}.model"
    for key in config.keys():
        task = key.removesuffix(suffix)
        if task == key or "." in task or task == "hand_made":
            continue
        if arguments.keys_only:
            print(task)
        else:
            value = config.origin(key, str, use_file_limits=False)
            if isinstance(value, conf.UnavailableValue):
                raise conf.Unusable(value.reason)
            print(f"{task}={value.value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
