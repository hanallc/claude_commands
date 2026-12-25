"""Read staff launch settings and build Codex commands."""
from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Generator, Mapping, MutableMapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal, NewType, NotRequired, Protocol, TypedDict, cast

from scripts.accounts import moves, role_map
from scripts.herdr import launch_records
from scripts.lib import atomic_file, claude_flags, models_registry
from scripts.production import development_roles, staff
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.whoami.note_file import NumberedAccountLabel, parse_account_label

if TYPE_CHECKING:
    from scripts.herdr import pane_launch


ModelId = NewType("ModelId", str)
Effort = NewType("Effort", str)
Family = Literal["claude", "codex"]
DirectorRole = Literal["unit", "showrunner"]
DOCUMENT_JOB_ENV = "DOCUMENT_JOB"
UNIT_LAUNCH_INTENT_ENV = "UNIT_LAUNCH_INTENT_FILE"
KEPT_LAUNCH_ENV = "STAFF_KEPT_LAUNCH_FILE"


@dataclass(frozen=True)
class LaunchHomeFromAccount:
    """Resolve the local home from the selected account label."""


LAUNCH_HOME_FROM_ACCOUNT = LaunchHomeFromAccount()


@dataclass(frozen=True)
class ConfiguredLaunch:
    account: NumberedAccountLabel
    model: ModelId
    effort: Effort
    bound_home: Path | LaunchHomeFromAccount = LAUNCH_HOME_FROM_ACCOUNT
    service_tier: str = ""

    def arguments(self) -> list[str]:
        if self.account.tool == "claude":
            effort = ["--effort", self.effort] if self.effort else []
            return ["--model", self.model, *effort]
        return codex_command(settings=self).arguments


@dataclass(frozen=True)
class NoSavedSettings:
    """The saved launch of the conversation names no model."""


class SavedLaunchRead(Enum):
    CURRENT = "read the saved launch of the current conversation"


@dataclass(frozen=True)
class SavedLaunchOf:
    """Read the saved launch of a session that the row does not have to name."""

    session: staff.StaffId


class SavedLaunchReader(Protocol):
    def publication_for_session(self, session_id: str, *, record: staff.StaffSnapshot
                                ) -> pane_launch.LaunchPublication | None: ...
    def claude_turn_settings(self, session_id: str, *config_dirs: Path) -> tuple[str, str] | tuple[()]: ...


class KeptSettingsReader(Protocol):
    def kept_settings(self, settings: models_registry.LaunchSettings,
                      arguments: Sequence[str]) -> models_registry.LaunchSettings: ...


class LaunchConfigurationRefused(ValueError):
    """A staff launch has no complete configuration."""


@dataclass(frozen=True)
class NoUnitLaunchIntent:
    """The launch does not have a saved unit intent."""


NO_UNIT_LAUNCH_INTENT = NoUnitLaunchIntent()


class UnitLaunchIntentFile(TypedDict):
    intent_id: str
    parent_id: str
    name: str
    job: str
    checkout: str
    cast_worktree: NotRequired[str]
    enrollment_revision: str
    account: str
    home: str
    login: str
    profile: str
    key: str
    expanded_model: str
    revision: str
    model: str
    effort: str
    service_tier: str


@dataclass(frozen=True)
class UnitLaunchIntent:
    intent_id: str
    parent_id: str
    name: str
    job: str
    checkout: Path
    enrollment_revision: str
    account: NumberedAccountLabel
    home: Path
    profile: models_registry.ResolvedProfile
    login: str
    cast_worktree: Path | Literal[""] = ""

    def __post_init__(self) -> None:
        if not (self.account.tool == self.profile.triple.family == self.profile.settings.kind) or self.account.number < 1:
            raise LaunchConfigurationRefused("unit launch intent: account does not match the profile")
        if not self.checkout.is_absolute() or not self.home.is_absolute():
            raise LaunchConfigurationRefused("unit launch intent: expected absolute checkout and account paths")
        if not self.login:
            raise LaunchConfigurationRefused("unit launch intent: missing verified login")

    def launch(self) -> ConfiguredLaunch:
        settings = self.profile.settings
        return ConfiguredLaunch(self.account, ModelId(settings.model), Effort(settings.effort), self.home)

    def to_file(self) -> UnitLaunchIntentFile:
        profile = self.profile
        fields = UnitLaunchIntentFile(intent_id=self.intent_id, parent_id=self.parent_id, name=self.name, job=self.job,
            checkout=str(self.checkout), enrollment_revision=self.enrollment_revision, account=self.account.label,
            home=str(self.home), login=self.login, profile=profile.triple.value(), key=profile.key,
            expanded_model=profile.expanded_model,
            revision=profile.revision, model=profile.settings.model, effort=profile.settings.effort,
            service_tier=profile.settings.service_tier)
        if self.cast_worktree:
            fields["cast_worktree"] = str(self.cast_worktree)
        return fields


def _intent_field(fields: Mapping[str, object], name: str) -> str:
    value = fields.get(name)
    if not isinstance(value, str):
        raise LaunchConfigurationRefused(f"unit launch intent: invalid {name}")
    return value


def read_unit_launch_intent(path: Path) -> UnitLaunchIntent | NoUnitLaunchIntent:
    """Read the saved unit launch binding."""
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NO_UNIT_LAUNCH_INTENT
    if not isinstance(raw, dict):
        raise LaunchConfigurationRefused("unit launch intent: expected an object")
    fields = cast(dict[str, object], raw)
    account = parse_account_label(_intent_field(fields, "account"))
    profile = models_registry.parse_role_profile(_intent_field(fields, "profile"))
    checkout, home = Path(_intent_field(fields, "checkout")), Path(_intent_field(fields, "home"))
    if not isinstance(account, NumberedAccountLabel):
        raise LaunchConfigurationRefused("unit launch intent: expected a numbered account")
    login = _intent_field(fields, "login")
    settings = models_registry.LaunchSettings(profile.family, _intent_field(fields, "model"),
        _intent_field(fields, "effort"), _intent_field(fields, "service_tier"))
    resolved = models_registry.ResolvedProfile(profile, _intent_field(fields, "key"),
        _intent_field(fields, "expanded_model"), _intent_field(fields, "revision"), settings)
    return UnitLaunchIntent(_intent_field(fields, "intent_id"), _intent_field(fields, "parent_id"),
        _intent_field(fields, "name"), _intent_field(fields, "job"), checkout, _intent_field(fields, "enrollment_revision"),
        account, home, resolved, login, Path(_intent_field(fields, "cast_worktree")) if "cast_worktree" in fields else "")


def save_unit_launch_intent(path: Path, intent: UnitLaunchIntent) -> UnitLaunchIntent:
    """Create the intent once and refuse changes to its saved binding."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = atomic_file.create_text_atomic(path, json.dumps(intent.to_file(), sort_keys=True) + "\n")
    saved = read_unit_launch_intent(path)
    if saved != intent:
        raise LaunchConfigurationRefused(f"{intent.name}: the saved unit launch binding changed")
    return intent


def bound_unit_launch(environment: Mapping[str, str]) -> UnitLaunchIntent | NoUnitLaunchIntent:
    """Read the launch binding supplied by the parent operation."""
    supplied = environment.get(UNIT_LAUNCH_INTENT_ENV)
    if not supplied:
        return NO_UNIT_LAUNCH_INTENT
    path = Path(supplied)
    if not path.is_absolute():
        raise LaunchConfigurationRefused("unit launch intent: expected an absolute intent path")
    intent = read_unit_launch_intent(path)
    if isinstance(intent, NoUnitLaunchIntent):
        raise LaunchConfigurationRefused("unit launch intent is missing")
    return intent


@contextmanager
def bind_kept_launch(launch: ConfiguredLaunch | None) -> Generator[dict[str, str]]:
    """Give the pane program the settings of a saved start. The file ends with this start."""
    if launch is None:
        yield {}
        return
    with TemporaryDirectory(prefix="kept-launch-") as folder:
        path = Path(folder) / "launch.json"
        _ = path.write_text(json.dumps({"account": launch.account.label, "model": launch.model, "effort": launch.effort}),
                            encoding="utf-8")
        yield {KEPT_LAUNCH_ENV: str(path)}


def take_kept_launch(environment: MutableMapping[str, str]) -> ConfiguredLaunch | None:
    """Read the settings of a saved start. A later start in the same pane finds no file."""
    supplied = environment.pop(KEPT_LAUNCH_ENV, "")
    try:
        fields = cast(dict[str, str], json.loads(Path(supplied).read_text(encoding="utf-8"))) if supplied else None
    except FileNotFoundError:
        fields = None
    if fields is None:
        return None
    account = parse_account_label(fields["account"])
    if not isinstance(account, NumberedAccountLabel):
        raise LaunchConfigurationRefused("saved start: expected a numbered account")
    return ConfiguredLaunch(account, ModelId(fields["model"]), Effort(fields["effort"]))


@dataclass(frozen=True)
class LaunchWithoutStaff:
    """The request does not belong to a configured staff member."""


LAUNCH_WITHOUT_STAFF = LaunchWithoutStaff()
WorkerStaffKind = Literal["worker", "test_worker"]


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
                  operation: Literal["options", "start", "resume", "fork", "interactive", "exec"] = "options",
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
        effort = ["-c", f"model_reasoning_effort={json.dumps(settings.effort)}"] if settings.effort else []
        tier = ["-c", f"service_tier={json.dumps(settings.service_tier)}"] if settings.service_tier else []
        options = ["--model", settings.model, *effort, *tier,
                   *without_settings("codex", options)]
    elif isinstance(settings, models_registry.LaunchSettings):
        if sandbox:
            effort = ["-c", f"model_reasoning_effort={json.dumps(settings.effort)}"] if settings.effort else []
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
        # A saved policy can also supply options to a noninteractive command.
        if operation in ("start", "interactive") or sandbox:
            from scripts.herdr.pane_reader import codex_option, interactive_codex

            remaining = iter(options)
            flags: set[str] = set()
            for argument in remaining:
                option, _ = codex_option(argument, remaining)
                if option == "--":
                    break
                flags.add(option)
            if interactive_codex(options) and flags.isdisjoint({"--no-daemon", "--remote", "--version", "-V", "--help", "-h"}):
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
        if environment.get(DOCUMENT_JOB_ENV):
            return LaunchWithoutStaff()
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
                      models_registry.FRESH_LAUNCH_CONFIGURATION,
                      resume_family: Family | Literal["assigned"] = "assigned",
                      saved_settings: models_registry.LaunchSettings | NoSavedSettings | SavedLaunchOf | SavedLaunchRead = SavedLaunchRead.CURRENT,
                      intent: UnitLaunchIntent | NoUnitLaunchIntent = NO_UNIT_LAUNCH_INTENT) -> ConfiguredLaunch:
    """Read the member's launch settings. A resume keeps the program of its conversation."""
    name = str(staff_id)
    try:
        record = staff.local_snapshot()
        row = record.by_id(staff_id)
        if row is None:
            raise LaunchConfigurationRefused("no staff row")
        name = row.name
        if is_test_kind(row.kind) and isinstance(intent, UnitLaunchIntent):
            if (base_kind(row.kind) != "unit" or row.name != intent.name or row.parent != staff.ReportsTo(staff.StaffId(intent.parent_id))
                    or not isinstance(row.worktree, staff.PresentWorktree) or row.worktree.path.resolve() != (intent.cast_worktree or intent.checkout)):
                raise LaunchConfigurationRefused("the bound unit launch names another staff owner")
            _ = role_map.read_authoritative_role_map().test.account(intent.account.tool, requested=intent.account.label)
            return intent.launch()
        if (isinstance(intent, UnitLaunchIntent) and row.kind == "unit" and row.name == intent.name
                and row.parent == staff.ReportsTo(staff.StaffId(intent.parent_id))):
            # The intent has its family already. This is only the check of the duty.
            _ = duty_family(row, intent.account.tool)
            return intent.launch()
        if isinstance(configuration, models_registry.FreshLaunchConfiguration):
            configuration = models_registry.current_launch_snapshot()
        settings = staff_launch_settings(row, record, configuration, worker_family=worker_family,
                                         resume_family=resume_family, saved_settings=saved_settings)
        tier = settings.service_tier
        group = moves.member_group(row)
        pin = moves.member_pin(staff_id, "workers" if settings.kind == "codex" else group,
                               test_member=development_roles.is_test_kind(row.kind))
        if isinstance(pin, NumberedAccountLabel):
            return ConfiguredLaunch(pin, ModelId(settings.model), Effort(settings.effort), service_tier=tier)
        return _launch_settings(settings, role_map.read_role_map(), group, claude_worker=base_kind(row.kind) == "worker",
                                service_tier=tier)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise LaunchConfigurationRefused(f"{name}: {' '.join(str(error).splitlines())}") from error


def duty_family(row: staff.StaffRow, family: Family | Literal["assigned"]) -> Family | Literal["assigned"]:
    """Keep the holder of a delivery duty on the family of the duty, also when its model row names the other family."""
    for lock in staff.delivery_locks(row):
        kept = staff.DELIVERY_FAMILY[lock.duty]
        if family not in ("assigned", kept):
            raise LaunchConfigurationRefused(lock.refusal)
        family = kept
    return family


def staff_launch_settings(row: staff.StaffRow, record: staff.StaffSnapshot,
                          configuration: models_registry.LaunchModelConfiguration, *,
                          worker_family: Family | Literal["assigned"] = "assigned",
                          resume_family: Family | Literal["assigned"] = "assigned",
                          saved_settings: models_registry.LaunchSettings | NoSavedSettings | SavedLaunchOf | SavedLaunchRead =
                          SavedLaunchRead.CURRENT) -> models_registry.LaunchSettings:
    """Use the saved launch when a unit or a showrunner has no model for the program of its conversation."""
    resume_family = duty_family(row, resume_family)
    try:
        return _configured_settings(row, record, configuration, worker_family=worker_family, resume_family=resume_family)
    except models_registry.MissingRoleModel:
        if resume_family == "assigned" or base_kind(row.kind) not in ("unit", "showrunner"):
            raise
        if isinstance(saved_settings, SavedLaunchOf):
            row, saved_settings = replace(row, current_session=saved_settings.session), SavedLaunchRead.CURRENT
        if isinstance(saved_settings, SavedLaunchRead):
            saved_settings = saved_launch_settings(row, resume_family)
        if isinstance(saved_settings, NoSavedSettings) or saved_settings.kind != resume_family:
            raise
        return saved_settings


def profile_or_saved_launch(resolve: Callable[[], models_registry.ResolvedProfile], row: staff.StaffRow | None,
                            family: models_registry.ProfileFamily, key: str, revision: str) -> models_registry.ResolvedProfile:
    """Use the saved launch of the row when the role has no model for the program of its conversation."""
    try:
        return resolve()
    except models_registry.MissingRoleModel:
        if row is None or family == "assigned":
            raise
        settings = saved_launch_settings(row, family)
        if isinstance(settings, NoSavedSettings):
            raise
        return models_registry.ResolvedProfile(models_registry.role_profile(family, settings.model, settings.effort),
                                               key, settings.model, revision, settings)


def saved_launch_settings(row: staff.StaffRow, family: Family) -> models_registry.LaunchSettings | NoSavedSettings:
    """Read the model and effort that the current conversation started with."""
    pane_record = cast(SavedLaunchReader, cast(object, import_module("scripts.agents.pane_record")))
    worker_panes = cast(KeptSettingsReader, cast(object, import_module("scripts.herdr.worker_panes")))
    session = str(row.current_session)
    publication = pane_record.publication_for_session(session, record=staff.StaffSnapshot((row,)))
    settings = models_registry.LaunchSettings(family, "", "", "")
    # The newest launch of the member can belong to its session on the other program.
    if publication is not None and launch_records.launched_kind(entry := publication.entry) == family:
        flags = ["--model", entry["model"]] if entry["model"] else []
        settings = worker_panes.kept_settings(settings, [*flags, *entry.get("codex_policy", [])])
    if family == "claude":
        # The saved launch of a Claude session keeps no effort.
        homes = (row.home.path,) if isinstance(row.home, staff.SessionHome) else ()
        turn = pane_record.claude_turn_settings(session, *homes)
        if turn:
            model, effort = turn
            settings = settings._replace(model=settings.model or model, effort=settings.effort or effort)
    return settings if settings.model else NoSavedSettings()


def _configured_settings(row: staff.StaffRow, record: staff.StaffSnapshot,
                         configuration: models_registry.LaunchModelConfiguration, *,
                         worker_family: Family | Literal["assigned"],
                         resume_family: Family | Literal["assigned"]) -> models_registry.LaunchSettings:
    """Resolve the current settings for a continuing staff member."""
    kind = base_kind(row.kind)
    if kind == "producer":
        return models_registry.producer_launch_settings(name=row.name, staff_id=row.id, kind=row.kind,
                                                        configuration=configuration)
    if kind == "worker":
        if not isinstance(row.role, staff.KnownWorkerRole):
            raise LaunchConfigurationRefused("the worker role is missing")
        if row.role.value.startswith("astra-"):
            return models_registry.worker_launch_settings(row.role.value, worker_family, configuration=configuration)
        return models_registry.resolve_profile(
            "worker", row.name, "", row.id, row.role.value, configuration, kind=row.kind,
            requested_family=worker_family).settings
    if kind == "unit" and not isinstance(row.parent, staff.ReportsTo):
        if not is_test_kind(row.kind) or not any(
                item.section == "roles" and models_registry.is_named_profile_key(item.key, kind)
                for item in configuration.rows):
            return director_launch_settings(kind, configuration, requested_family=resume_family)
    if kind in ("showrunner", "unit"):
        owner = models_registry.resolve_profile_owner(kind, row.id, record)
        return models_registry.resolve_owned_profile(owner, configuration, requested_family=resume_family).settings
    raise LaunchConfigurationRefused("the session has no configured role")


def director_launch(role: DirectorRole, *, test_role: bool = False,
                    settings: models_registry.LaunchSettings | None = None) -> ConfiguredLaunch:
    """Read the role settings for a director before staff admission. A caller can give the settings of the member."""
    try:
        if settings is None:
            settings = director_launch_settings(role, models_registry.current_launch_snapshot())
        tier = settings.service_tier
        if test_role:
            account = role_map.read_authoritative_role_map().test.account(settings.kind)
            return ConfiguredLaunch(account, ModelId(settings.model), Effort(settings.effort), service_tier=tier)
        return _launch_settings(settings, role_map.read_role_map(),
                                "units" if role == "unit" else "showrunners", service_tier=tier)
    except (OSError, ValueError) as error:
        raise LaunchConfigurationRefused(f"{role}: {' '.join(str(error).splitlines())}") from error


def worker_launch(role: staff.WorkerRole, family: Family, *,
                  member: staff.StaffRow | staff.StaffId | LaunchWithoutStaff = LAUNCH_WITHOUT_STAFF,
                  name: str = "",
                  kind: WorkerStaffKind = "worker",
                  configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration =
                  models_registry.FRESH_LAUNCH_CONFIGURATION) -> ConfiguredLaunch:
    """Read the worker role settings before staff admission."""
    try:
        if isinstance(configuration, models_registry.FreshLaunchConfiguration):
            configuration = models_registry.current_launch_snapshot()
        member_kind = member.kind if isinstance(member, staff.StaffRow) else kind
        test_role = member_kind == "test_worker"
        if not isinstance(member, LaunchWithoutStaff) and not role.startswith("astra-"):
            identity = member.id if isinstance(member, staff.StaffRow) else member
            profile_name = member.name if isinstance(member, staff.StaffRow) else name if test_role else ""
            settings = models_registry.resolve_profile(
                "worker", profile_name, "", identity, role, configuration, kind=member_kind, requested_family=family).settings
        else:
            settings = models_registry.worker_launch_settings(role, family, configuration=configuration)
        tier = settings.service_tier
        group = "workers" if settings.kind == "codex" else "showrunners"
        if isinstance(member, LaunchWithoutStaff) and test_role:
            account = moves.test_member_account(group)
            return ConfiguredLaunch(account, ModelId(settings.model), Effort(settings.effort), service_tier=tier)
        if not isinstance(member, LaunchWithoutStaff):
            member_id = member.id if isinstance(member, staff.StaffRow) else member
            pin = moves.member_pin(member_id, group, test_member=test_role)
            if isinstance(pin, NumberedAccountLabel):
                return ConfiguredLaunch(pin, ModelId(settings.model), Effort(settings.effort), service_tier=tier)
        return live_worker_account(settings, service_tier=tier)
    except (OSError, ValueError) as error:
        raise LaunchConfigurationRefused(f"{role}: {' '.join(str(error).splitlines())}") from error


def live_worker_account(settings: models_registry.LaunchSettings, *, service_tier: str = "") -> ConfiguredLaunch:
    """Select the live worker account for the requested family."""
    return _launch_settings(settings, role_map.read_role_map(), "showrunners", claude_worker=True, service_tier=service_tier)


def document_job_account(settings: models_registry.LaunchSettings) -> ConfiguredLaunch:
    """Select the test account for the document job."""
    account = role_map.read_authoritative_role_map().test.account(settings.kind)
    return ConfiguredLaunch(account, ModelId(settings.model), Effort(settings.effort))


def producer_launch(name: str, *,
                    kind: staff.Kind | None = None,
                    configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration =
                    models_registry.FRESH_LAUNCH_CONFIGURATION) -> ConfiguredLaunch:
    """Read the producer profile before the admission of the named producer."""
    try:
        if isinstance(configuration, models_registry.FreshLaunchConfiguration):
            configuration = models_registry.current_launch_snapshot()
        if kind is None:
            row = staff.initial_snapshot().resolve_member_reference(name)
            kind = (row.kind if isinstance(row, staff.StaffRow) and base_kind(row.kind) == "producer"
                    else staff.admission_kind("producer", name))
        settings = models_registry.producer_launch_settings(name=name, kind=kind, configuration=configuration)
        tier = settings.service_tier
        if is_test_kind(kind):
            account = role_map.read_authoritative_role_map().test.account(settings.kind)
            return ConfiguredLaunch(account, ModelId(settings.model), Effort(settings.effort), service_tier=tier)
        return _launch_settings(settings, role_map.read_role_map(), "producers", service_tier=tier)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise LaunchConfigurationRefused(f"{name}: {' '.join(str(error).splitlines())}") from error


def director_launch_settings(role: DirectorRole, configuration: models_registry.LaunchModelConfiguration, *,
                             requested_family: Family | Literal["assigned"] = "assigned"
                            ) -> models_registry.LaunchSettings:
    """Resolve the settings for a director launch."""
    return models_registry.resolve_profile(role, "", "", "", "", configuration, requested_family=requested_family).settings


def _launch_settings(settings: models_registry.LaunchSettings, routes: role_map.RoleMap,
                     group: role_map.ClaudeGroup, *, claude_worker: bool = False, service_tier: str = "") -> ConfiguredLaunch:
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
    return ConfiguredLaunch(account, ModelId(settings.model), Effort(settings.effort), service_tier=service_tier)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
