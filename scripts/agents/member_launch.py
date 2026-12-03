"""Read the current account, model and effort for a staff launch."""
from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, NewType, cast

from scripts.accounts import moves, role_map
from scripts.lib import claude_flags, models_registry
from scripts.production import staff
from scripts.whoami.note_file import NumberedAccountLabel, parse_account_label


ModelId = NewType("ModelId", str)
Effort = NewType("Effort", str)
Family = Literal["claude", "codex"]
DirectorRole = Literal["unit", "showrunner"]


@dataclass(frozen=True)
class ConfiguredLaunch:
    account: NumberedAccountLabel
    model: ModelId
    effort: Effort

    def arguments(self) -> list[str]:
        flags = ["--model", self.model]
        if self.account.tool == "claude":
            return [*flags, "--effort", self.effort]
        return [*flags, "-c", f"model_reasoning_effort={json.dumps(self.effort)}"]


class LaunchConfigurationRefused(ValueError):
    """A staff launch has no complete configuration."""


@dataclass(frozen=True)
class LaunchWithoutStaff:
    """The request does not belong to a configured staff member."""


LAUNCH_WITHOUT_STAFF = LaunchWithoutStaff()


def without_settings(family: Family, arguments: Sequence[str]) -> list[str]:
    """Remove model and effort options while retaining the prompt and other options."""
    kept: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--":
            kept.extend(arguments[index:])
            break
        index += 1
        option, equals, value = argument.partition("=")
        if option in {"--model", "--effort"} or family == "codex" and option == "-m":
            if not equals and index < len(arguments) and not arguments[index].startswith("-"):
                index += 1
            continue
        if family == "codex" and option in {"-c", "--config"}:
            setting = value if equals else arguments[index] if index < len(arguments) else ""
            if setting.partition("=")[0].strip() in {"model", "model_reasoning_effort"}:
                if not equals:
                    index += 1
                continue
            if not equals and index < len(arguments):
                kept.extend((argument, arguments[index]))
                index += 1
                continue
        kept.append(argument)
    return kept


def session_reference(family: Family, arguments: Sequence[str]) -> str:
    if family == "claude":
        flags = claude_flags.parse_claude_flags(arguments)
        return flags.value(claude_flags.RESUME_FLAGS | {"--session-id"})
    options = arguments[:arguments.index("--")] if "--" in arguments else arguments
    for index, argument in enumerate(options[:-1]):
        if argument in ("resume", "--session-id"):
            return options[index + 1]
    return next((argument.partition("=")[2] for argument in options if argument.startswith("--session-id=")), "")


def launch_member(family: Family, arguments: Sequence[str], environment: Mapping[str, str],
                  directory: Path, machine: str) -> staff.StaffRow | LaunchWithoutStaff:
    """Resolve the requested session, launcher identity, or exact unit worktree."""
    try:
        record = staff.local_snapshot()
    except staff.StaffAbsent:
        return LaunchWithoutStaff()
    member_id = staff.StaffId(environment.get("STAFF_ID", ""))
    row = record.by_current_session(session_reference(family, arguments)) or record.by_id(member_id)
    if row is None and not (environment.get("HERDR_AGENT_PANE") == "1" and environment.get("UNIT_TEAM_ROLE")):
        if family == "claude" and not member_id:
            options = arguments[:arguments.index("--")] if "--" in arguments else arguments
            if "--print" in options or "-p" in options:
                return LaunchWithoutStaff()
        candidate = record.unit_by_worktree(machine, directory)
        if candidate is not None and isinstance(candidate.worktree, staff.PresentWorktree):
            row = candidate
    return row if row is not None and row.kind != "session" else LaunchWithoutStaff()


def configured_launch(staff_id: staff.StaffId, *, worker_family: Family | Literal["assigned"] = "assigned",
                      configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration =
                      models_registry.FRESH_LAUNCH_CONFIGURATION) -> ConfiguredLaunch:
    """Read the member's launch settings without inspecting the current session."""
    name = str(staff_id)
    try:
        row = staff.local_snapshot().by_id(staff_id)
        if row is None:
            raise LaunchConfigurationRefused("no staff row")
        name = row.name
        if isinstance(configuration, models_registry.FreshLaunchConfiguration):
            configuration = models_registry.current_launch_snapshot()
        if row.kind == "producer":
            settings = models_registry.launch_settings("producers", row.name, configuration=configuration)
        elif row.kind == "worker":
            if not isinstance(row.role, staff.KnownWorkerRole):
                raise LaunchConfigurationRefused("the worker role is missing")
            settings = models_registry.worker_launch_settings(row.role.value, worker_family, configuration=configuration)
        elif row.kind in ("unit", "showrunner"):
            settings = _director_settings(row.kind, configuration)
        else:
            raise LaunchConfigurationRefused("the session has no configured role")
        group = moves.member_group(row)
        pin = moves.member_pin(staff_id, "workers" if settings.kind == "codex" else group)
        if isinstance(pin, NumberedAccountLabel):
            return ConfiguredLaunch(pin, ModelId(settings.model), Effort(settings.effort))
        return _launch_settings(settings, role_map.read_role_map(), group, claude_worker=row.kind == "worker")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise LaunchConfigurationRefused(f"{name}: {' '.join(str(error).splitlines())}") from error


def director_launch(role: DirectorRole) -> ConfiguredLaunch:
    """Read the role settings for a director before staff admission."""
    try:
        settings = _director_settings(role, models_registry.current_launch_snapshot())
        return _launch_settings(settings, role_map.read_role_map(),
                                "units" if role == "unit" else "showrunners")
    except (OSError, ValueError) as error:
        raise LaunchConfigurationRefused(f"{role}: {' '.join(str(error).splitlines())}") from error


def worker_launch(role: staff.WorkerRole, family: Family, *,
                  member: staff.StaffId | LaunchWithoutStaff = LAUNCH_WITHOUT_STAFF,
                  configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration =
                  models_registry.FRESH_LAUNCH_CONFIGURATION) -> ConfiguredLaunch:
    """Read the worker role settings before staff admission."""
    try:
        if isinstance(configuration, models_registry.FreshLaunchConfiguration):
            configuration = models_registry.current_launch_snapshot()
        settings = models_registry.worker_launch_settings(role, family, configuration=configuration)
        if not isinstance(member, LaunchWithoutStaff):
            pin = moves.member_pin(member, "workers" if settings.kind == "codex" else "showrunners")
            if isinstance(pin, NumberedAccountLabel):
                return ConfiguredLaunch(pin, ModelId(settings.model), Effort(settings.effort))
        return _launch_settings(settings, role_map.read_role_map(), "showrunners", claude_worker=True)
    except (OSError, ValueError) as error:
        raise LaunchConfigurationRefused(f"{role}: {' '.join(str(error).splitlines())}") from error


def producer_launch(name: str, *,
                    configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration =
                    models_registry.FRESH_LAUNCH_CONFIGURATION) -> ConfiguredLaunch:
    """Read the named profile before producer admission."""
    try:
        if isinstance(configuration, models_registry.FreshLaunchConfiguration):
            configuration = models_registry.current_launch_snapshot()
        settings = models_registry.launch_settings("producers", name, configuration=configuration)
        return _launch_settings(settings, role_map.read_role_map(), "producers")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise LaunchConfigurationRefused(f"{name}: {' '.join(str(error).splitlines())}") from error


def _director_settings(role: DirectorRole, configuration: models_registry.LaunchModelConfiguration
                       ) -> models_registry.LaunchSettings:
    return models_registry.launch_settings("production", "director" if role == "unit" else "showrunner",
                                           "claude", configuration=configuration)


def _launch_settings(settings: models_registry.LaunchSettings, routes: role_map.RoleMap,
                     group: role_map.ClaudeGroup, *, claude_worker: bool = False) -> ConfiguredLaunch:
    if settings.kind == "codex":
        label = routes.workers
    elif (claude_worker and isinstance(routes.workers_claude, role_map.NamedWorkersClaudeAccount)
          and datetime.now(timezone.utc) < routes.workers_claude.until):
        label = routes.workers_claude.label
    else:
        group = role_map.effective_claude_group(routes.groups, group)
        selection = cast(str | role_map.StoredGroupSelection, routes.groups.get(group, ""))
        label = selection["label"] if isinstance(selection, dict) else selection
    account = parse_account_label(label)
    if not isinstance(account, NumberedAccountLabel) or account.tool != settings.kind:
        raise LaunchConfigurationRefused(f"missing numbered account for {'workers' if settings.kind == 'codex' else group}")
    return ConfiguredLaunch(account, ModelId(settings.model), Effort(settings.effort))
