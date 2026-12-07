"""Read staff launch settings and build Codex commands."""
from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, NewType, cast

from scripts.accounts import moves, role_map
from scripts.lib import claude_flags, models_registry
from scripts.production import development_roles, staff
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
        if self.account.tool == "claude":
            return ["--model", self.model, "--effort", self.effort]
        return codex_command(settings=self).arguments


class LaunchConfigurationRefused(ValueError):
    """A staff launch has no complete configuration."""


@dataclass(frozen=True)
class LaunchWithoutStaff:
    """The request does not belong to a configured staff member."""


LAUNCH_WITHOUT_STAFF = LaunchWithoutStaff()
_EMPTY_ENVIRONMENT: Mapping[str, str] = {}


@dataclass(frozen=True)
class CodexCommand:
    program: str
    arguments: list[str]
    environment: dict[str, str]

    @property
    def argv(self) -> list[str]:
        return [self.program, *self.arguments]


def codex_command(arguments: Sequence[str] = (), *,
                  operation: Literal["start", "resume", "fork", "interactive", "exec"] = "start",
                  identity: str = "", program: str = "codex",
                  settings: models_registry.LaunchSettings | ConfiguredLaunch | LaunchWithoutStaff = LAUNCH_WITHOUT_STAFF,
                  sandbox: str = "", trust_folder: Path | str = "",
                  working_dir: str = "", output: str = "",
                  environment: Mapping[str, str] = _EMPTY_ENVIRONMENT,
                  codex_home: Path | str = "") -> CodexCommand:
    """Build the Codex command from the selected launch settings and account."""
    options = list(arguments)
    if operation in ("interactive", "exec") and isinstance(settings, models_registry.LaunchSettings):
        model = ["-m", settings.model] if settings.model else []
        effort = ["-c", f"model_reasoning_effort={json.dumps(settings.effort)}"] if settings.effort else []
        tier = ["-c", f"service_tier={json.dumps(settings.service_tier)}"] if settings.service_tier else []
        options[:0] = [*model, *effort, *tier]
    elif isinstance(settings, ConfiguredLaunch):
        options = ["--model", settings.model, "-c", f"model_reasoning_effort={json.dumps(settings.effort)}",
                   *without_settings("codex", options)]
    elif isinstance(settings, models_registry.LaunchSettings):
        if sandbox:
            effort = ["-c", f"model_reasoning_effort={json.dumps(settings.effort)}"]
            tier = ["-c", f"service_tier={json.dumps(settings.service_tier)}"] if settings.service_tier else []
            options[:0] = ["--model", settings.model, "--sandbox", sandbox, "--ask-for-approval", "never",
                           *effort, "-c", "notice.hide_rate_limit_model_nudge=true", *tier]
        else:
            options[:0] = models_registry.codex_model_arguments(settings)
    if trust_folder:
        from scripts.agents.codex_trust import trust_config

        folder = Path(trust_folder).resolve()
        options[:0] = ["-C", str(folder), "-c", trust_config(folder)]
    if operation == "exec":
        options = ["exec", *options, "--ephemeral", "--sandbox", sandbox, "-C", working_dir, "-o", output, "-"]
    else:
        if sandbox:
            options.insert(0, "--no-daemon")
        if operation in ("resume", "fork"):
            options[:0] = [operation, identity]
    env = dict(environment)
    if codex_home:
        env["CODEX_HOME"] = str(codex_home)
    return CodexCommand(program, options, env)


def main(arguments: list[str]) -> int:
    """Run a Codex launch requested by a shell script."""
    from scripts.lib import nix_env
    from scripts.lib.agent_program import resolve_program

    dry_run = arguments[:1] == ["--dry-run"]
    if dry_run:
        arguments = arguments[1:]
    program = ""
    if arguments[:1] == ["--program"] and len(arguments) >= 2:
        _, program, *arguments = arguments
    if len(arguments) < 5 or arguments[0] not in ("interactive", "write", "readonly"):
        print("member_launch: expected [--dry-run] [--program PROGRAM] MODE HOME MODEL EFFORT TIER [REQUEST...]", file=sys.stderr)
        return 2
    mode, home, model, effort, tier, *request = arguments
    if mode != "interactive" and len(request) < 2:
        print("member_launch: expected a working directory and an output file", file=sys.stderr)
        return 2
    try:
        settings = models_registry.LaunchSettings("codex", model, effort, tier)
        program = program or resolve_program("codex")
        if mode == "interactive":
            command = codex_command(request, operation="interactive", program=program,
                                    settings=settings, codex_home=home)
        else:
            directory, output, *extra = request
            command = codex_command(extra, operation="exec", program=program, settings=settings, codex_home=home,
                                    sandbox="danger-full-access" if mode == "write" else "read-only",
                                    working_dir=directory, output=output)
        launch = ["exec", "/usr/bin/env", f"CODEX_HOME={command.environment['CODEX_HOME']}", *command.argv]
        if dry_run:
            lib = Path(__file__).parent / ".." / "lib"
            formatted = subprocess.check_output(
                ["bash", "-c", 'printf "%q " "$@"', "bash", str(lib / "py"), str(lib / "nix_env.py"), *launch],
                text=True)
            print(formatted.rstrip(" "), end="")
            return 0
        return nix_env.main(launch)
    except OSError as error:
        print(error, file=sys.stderr)
        return 1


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
            settings = models_registry.producer_launch_settings(configuration=configuration)
        elif row.kind == "worker":
            if not isinstance(row.role, staff.KnownWorkerRole):
                raise LaunchConfigurationRefused("the worker role is missing")
            settings = models_registry.worker_launch_settings(row.role.value, worker_family, configuration=configuration)
        elif row.kind in ("unit", "showrunner"):
            settings = director_launch_settings(row.kind, configuration)
        else:
            raise LaunchConfigurationRefused("the session has no configured role")
        group = moves.member_group(row)
        pin = moves.member_pin(staff_id, "workers" if settings.kind == "codex" else group,
                               test_pin=development_roles.is_test_role(row.name))
        if isinstance(pin, NumberedAccountLabel):
            return ConfiguredLaunch(pin, ModelId(settings.model), Effort(settings.effort))
        return _launch_settings(settings, role_map.read_role_map(), group, claude_worker=row.kind == "worker")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise LaunchConfigurationRefused(f"{name}: {' '.join(str(error).splitlines())}") from error


def director_launch(role: DirectorRole) -> ConfiguredLaunch:
    """Read the role settings for a director before staff admission."""
    try:
        settings = director_launch_settings(role, models_registry.current_launch_snapshot())
        return _launch_settings(settings, role_map.read_role_map(),
                                "units" if role == "unit" else "showrunners")
    except (OSError, ValueError) as error:
        raise LaunchConfigurationRefused(f"{role}: {' '.join(str(error).splitlines())}") from error


def worker_launch(role: staff.WorkerRole, family: Family, *,
                  member: staff.StaffRow | staff.StaffId | LaunchWithoutStaff = LAUNCH_WITHOUT_STAFF,
                  configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration =
                  models_registry.FRESH_LAUNCH_CONFIGURATION) -> ConfiguredLaunch:
    """Read the worker role settings before staff admission."""
    try:
        if isinstance(configuration, models_registry.FreshLaunchConfiguration):
            configuration = models_registry.current_launch_snapshot()
        settings = models_registry.worker_launch_settings(role, family, configuration=configuration)
        if not isinstance(member, LaunchWithoutStaff):
            member_id = member.id if isinstance(member, staff.StaffRow) else member
            test_role = isinstance(member, staff.StaffRow) and development_roles.is_test_role(member.name)
            pin = moves.member_pin(member_id, "workers" if settings.kind == "codex" else "showrunners", test_pin=test_role)
            if isinstance(pin, NumberedAccountLabel):
                return ConfiguredLaunch(pin, ModelId(settings.model), Effort(settings.effort))
        return _launch_settings(settings, role_map.read_role_map(), "showrunners", claude_worker=True)
    except (OSError, ValueError) as error:
        raise LaunchConfigurationRefused(f"{role}: {' '.join(str(error).splitlines())}") from error


def producer_launch(name: str, *,
                    configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration =
                    models_registry.FRESH_LAUNCH_CONFIGURATION) -> ConfiguredLaunch:
    """Read the producer profile before the admission of the named producer."""
    try:
        if isinstance(configuration, models_registry.FreshLaunchConfiguration):
            configuration = models_registry.current_launch_snapshot()
        settings = models_registry.producer_launch_settings(configuration=configuration)
        return _launch_settings(settings, role_map.read_role_map(), "producers")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise LaunchConfigurationRefused(f"{name}: {' '.join(str(error).splitlines())}") from error


def director_launch_settings(role: DirectorRole, configuration: models_registry.LaunchModelConfiguration
                             ) -> models_registry.LaunchSettings:
    """Resolve the model and effort for a director launch."""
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


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
