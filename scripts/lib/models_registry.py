"""Read, atomically edit and publish the shared model registry."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from contextvars import ContextVar
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, NamedTuple, cast, final, get_args

from scripts.lib import conf_reads, registry_rows
from scripts.lib.registry_rows import parse_registry as parse_registry
from scripts.lib.registry_rows import registry_path as registry_path
from scripts.lib.operation_environment import OPERATION_ENVIRONMENT as OPERATION_ENVIRONMENT
from scripts.lib.operation_environment import agent_environment as agent_environment
from scripts.lib.atomic_file import write_text_atomic

if TYPE_CHECKING:
    from scripts.lib import waiting_rows

DEFAULT_PATH = Path("~/.claude/config/models.conf").expanduser()
REGISTRY_PATH = "config/models.conf"


class LaunchModelConfiguration(NamedTuple):
    """One configuration for a launch and its child processes."""
    path: Path
    text: str
    rows: tuple[registry_rows.RegistryRow, ...]

    def environment(self, environment: Mapping[str, str]) -> dict[str, str]:
        return _environment(environment, OPERATION_ENVIRONMENT[0], self)


class UnreadableLaunchModelConfiguration(LaunchModelConfiguration):
    """An empty snapshot that keeps the supplied model and omits the role option."""

    __slots__: ClassVar[tuple[()]] = ()


class FreshLaunchConfiguration(NamedTuple):
    """The next operation must read a new registry configuration."""


FRESH_LAUNCH_CONFIGURATION = FreshLaunchConfiguration()
_cli_launch_catalog = ContextVar[LaunchModelConfiguration | FreshLaunchConfiguration](
    "cli_launch_catalog", default=FRESH_LAUNCH_CONFIGURATION)


class RegistryEditBase(NamedTuple):
    """The exact text and parsed rows that one editor validates and changes."""
    path: Path
    text: str
    rows: tuple[registry_rows.RegistryRow, ...]

    def environment(self, environment: Mapping[str, str]) -> dict[str, str]:
        return _environment(environment, OPERATION_ENVIRONMENT[1], self)


def _encoded(configuration: LaunchModelConfiguration | RegistryEditBase) -> str:
    return json.dumps([str(configuration.path), configuration.text])


def _environment(environment: Mapping[str, str], variable: str,
                 configuration: LaunchModelConfiguration | RegistryEditBase) -> dict[str, str]:
    return {**environment, variable: _encoded(configuration)}


def _snapshot(environment: Mapping[str, str], variable: str, path: Path, *,
              synchronize: bool = False) -> tuple[Path, str, tuple[registry_rows.RegistryRow, ...]]:
    if encoded := environment.get(variable, ""):
        path, text = _decoded(encoded)
    else:
        if synchronize:
            _sync_catalog(path, environment)
        text = registry_text(path)
    return path, text, tuple(registry_rows.records(text))


def launch_configuration(environment: Mapping[str, str], *, registry: Path | None = None) -> LaunchModelConfiguration:
    """Use the parent's operation configuration, or read a new configuration."""
    return LaunchModelConfiguration(*_snapshot(
        environment, OPERATION_ENVIRONMENT[0], registry or registry_path(environment), synchronize=True))


def edit_base(environment: Mapping[str, str]) -> RegistryEditBase:
    """Start an editor operation, or continue its parent's editor operation."""
    return RegistryEditBase(*_snapshot(environment, OPERATION_ENVIRONMENT[1], registry_path(environment), synchronize=True))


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


def _decoded(encoded: str) -> tuple[Path, str]:
    match cast(object, json.loads(encoded)):
        case [str() as path, str() as text]:
            return Path(path), text
        case _:
            raise ValueError("invalid model configuration; start a new operation")


class LaunchSettings(NamedTuple):
    kind: Literal["claude", "codex"]
    model: str
    effort: str
    service_tier: str


class InvalidModelRegistryValue(ValueError):
    """The registry contains or would receive an invalid model value."""


class RegistryResolverFailed(OSError):
    """The shell could not load the registry or return a settings record."""


def codex_model_arguments(settings: LaunchSettings) -> list[str]:
    """Build the Codex arguments for model, effort, and service tier."""
    arguments = ["--model", settings.model] if settings.model else []
    arguments.extend(("-c", f"model_reasoning_effort={json.dumps(settings.effort)}"))
    if settings.service_tier:
        arguments.extend(("-c", f"service_tier={json.dumps(settings.service_tier)}"))
    return arguments


def claude_model(model: str, environment: Mapping[str, str], *, timeout: float | None = None) -> str:
    """Resolve a model with the selected launch account's catalog."""
    try:
        configuration = LaunchModelConfiguration(*_snapshot(
            environment, OPERATION_ENVIRONMENT[0], registry_path(environment)))
        result = subprocess.run(
            ["bash", "-c", 'source "$1" && { IFS= read -r -d "" table; _models_table_load "$table"; } && '
             + '_agents_model_slug claude "$2"', "claude-model",
             str(Path(__file__).resolve().parents[1] / "agents/models_config.sh"), model],
            input=configuration_shell(configuration),
            env={**environment, "MODELS_CONFIG_TIER_ONLY": "1"}, capture_output=True, text=True, check=True, timeout=timeout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return model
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


class ProducerProfile(NamedTuple):
    family: Literal["claude", "codex"]
    model: str
    effort: str

    def value(self) -> str:
        return f"{self.family}:{self.model}:{self.effort}"


def parse_producer_profile(value: str) -> ProducerProfile:
    match value.split(":"):
        case ["claude" | "codex" as family, model, effort] if model and effort:
            return ProducerProfile(family, model, effort)
        case _:
            raise InvalidModelRegistryValue("expected <family>:<model>:<effort>")


def producer_defaults() -> ProducerProfile:
    """Read and validate the default profile for a new producer."""
    path = registry_path()
    key = "producer_defaults.model"
    try:
        text = registry_text(path)
        profile = parse_producer_profile(parse_registry(text).get("producer_defaults", {}).get("model", ""))
        configuration = LaunchModelConfiguration(path, text, tuple(registry_rows.records(text)))
        _ = launch_settings("producer_defaults", "model", configuration=configuration)
    except (OSError, ValueError) as error:
        raise ValueError(f"{path}: {key}: {' '.join(str(error).splitlines())}") from error
    return profile


def launch_snapshot(environment: Mapping[str, str] | None = None) -> LaunchModelConfiguration:
    """Read the configuration of one launch: the inherited operation snapshot, or models.conf once."""
    return LaunchModelConfiguration(*_snapshot(
        os.environ if environment is None else environment, OPERATION_ENVIRONMENT[0], registry_path(environment)))


def current_launch_snapshot() -> LaunchModelConfiguration:
    """Read the current registry from disk for a configured staff start."""
    path = registry_path()
    text = registry_text(path)
    return LaunchModelConfiguration(path, text, tuple(registry_rows.records(text)))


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
    resolver = 'agents_resolve "$2.$3"' if family == "assigned" else '_agents_resolve_in_family "$2.$3" "$4"'
    resolver_arguments: list[str] = [] if family == "assigned" else [family]
    if section in ("producers", "producer_defaults"):
        value = next((row.value for row in reversed(configuration.rows)
                      if row.section == section and row.key == key), "")
        try:
            profile = parse_producer_profile(value)
        except InvalidModelRegistryValue as error:
            raise InvalidModelRegistryValue(f"invalid launch settings for {section}.{key}: {error}") from error
        resolver_arguments = [profile.family, f"{profile.model}:{profile.effort}"]
        resolver = ('AGENT_FAMILY="$4"; _agents_validate_pair "$2.$3" "$4" "$5" && '
                    '_agents_resolve_service_tier "$2.$3" "$4"')
    settings = _resolve_settings(configuration, resolver, [section, key, *resolver_arguments],
                                 f"{section}.{key}")
    if not settings.effort or settings.effort == "unset":
        raise InvalidModelRegistryValue(f"{configuration.path}: {section}.{key}: missing effort")
    return settings


def worker_launch_settings(role: str, family: Literal["claude", "codex", "assigned"] = "assigned", *,
                           configuration: LaunchModelConfiguration) -> LaunchSettings:
    """Read the configured worker pass or held design role."""
    section, key = ("design_roles", role.removeprefix("astra-")) if role.startswith("astra-") else ("direct", role)
    return launch_settings(section, key, family, configuration=configuration)


def _cli_launch_settings(key: str, family: Literal["claude", "codex", "assigned"],
                         configuration: LaunchModelConfiguration) -> LaunchSettings:
    selected: str = family
    if family == "assigned":
        assignments = {row.key: row.value for row in reversed(configuration.rows) if row.section == "assignments"}
        selected = assignments.get(f"cli.{key}") or assignments.get("cli", "")
    if selected not in ("claude", "codex"):
        raise InvalidModelRegistryValue(f"cli.{key}: no valid CLI family in {configuration.path}")
    setting = f"{key}.{selected}.model"
    from scripts.lib import conf
    token = _cli_launch_catalog.set(configuration)
    try:
        pair = conf.read("cli").text(setting)
    finally:
        _cli_launch_catalog.reset(token)
    return _resolve_settings(configuration, '_agents_resolve_pair "$2" "$3" "$4"',
                             [f"cli.{key}", selected, pair], f"cli.{setting}")


COMPACT_WINDOWS = "compact_windows"
CompactRole = Literal["producer", "showrunner", "unit", "worker"]
COMPACT_ROLES = cast(tuple[CompactRole, ...], get_args(CompactRole))


def _compact_role_choices() -> str:
    """List registry keys with the configured display names."""
    from scripts.lib import names
    loaded = names.runtime_names()
    if not isinstance(loaded, names.Names):
        return ", ".join(COMPACT_ROLES)
    display = dict(showrunner=loaded.job("showrunner"), worker=loaded.job("worker"))
    return ", ".join(f"{key} ({display[key]})" if key in display and display[key] != key else key
                     for key in COMPACT_ROLES)


def compact_window_arguments(role: CompactRole, *, session_id: str = "", unit_window: str = "",
                             configuration: LaunchModelConfiguration | None = None) -> list[str]:
    """Give the `--autocompact <tokens>` option for a Claude launch of `role`, or no option.

    Use a unit session's own record even when the registry is unreadable.
    An absent role key or the value `auto` leaves the window to Claude when the unit has no record.
    A bad value, or a key that names no role, prints one anomaly line.
    """
    configuration = optional_launch_snapshot() if configuration is None else configuration
    windows = {row.key: row.value for row in configuration.rows if row.section == COMPACT_WINDOWS and row.key}
    for key in sorted(windows.keys() - set(COMPACT_ROLES)):
        print(f"anomaly: {configuration.path}: {COMPACT_WINDOWS}.{key}: no role has this name. "
              + f"Use {_compact_role_choices()}.", file=sys.stderr)
    if role == "unit" and unit_window:
        return ["--autocompact", unit_window]
    if role == "unit" and session_id:
        from scripts.lib import autocompact
        try:
            recorded = autocompact.recorded(session_id)
        except (autocompact.BadAutocompact, OSError, UnicodeError) as error:
            print(f"anomaly: {session_id}: auto-compact record: {error}. Use the unit role window.", file=sys.stderr)
            recorded = ""
        if recorded and recorded != autocompact.AUTO:
            return ["--autocompact", recorded]
    if role not in windows:
        return []
    from scripts.lib import autocompact
    try:
        value = autocompact.checked(windows[role])
    except autocompact.BadAutocompact as error:
        print(f"anomaly: {configuration.path}: {COMPACT_WINDOWS}.{role}: {error}. "
              + "Use the settings.json window.", file=sys.stderr)
        return []
    return [] if value == autocompact.AUTO else ["--autocompact", value]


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
    return _resolve_settings(configuration, resolver, [word, effort], word, validation_error=ValueError)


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
                      arguments: list[str], context: str, *,
                      validation_error: type[ValueError] = InvalidModelRegistryValue) -> LaunchSettings:
    if "\0" in configuration.text:
        raise RegistryResolverFailed(f"{configuration.path}: the model registry contains a NUL byte")
    result = subprocess.run(
        ["bash", "-c", 'source "$1" || exit 2; IFS= read -r -d "" table; _models_table_load "$table" || exit 2; '
         + '{ ' + resolver + '; } && '
         + 'printf "%s\\n%s\\n%s\\n%s\\n" "$AGENT_FAMILY" "$AGENT_MODEL" "$AGENT_EFFORT" "$AGENT_SERVICE_TIER"',
         "launch-settings", str(Path(__file__).resolve().parents[1] / "agents/models_config.sh"), *arguments],
        input=configuration_shell(configuration), text=True, capture_output=True, check=False,
        env={**os.environ, "MODELS_CONFIG_TIER_ONLY": "1"})
    values = result.stdout.splitlines()
    kind = values[0] if values else ""
    if result.returncode == 1:
        raise validation_error(result.stderr.strip() or f"invalid launch settings for {context}")
    if result.returncode or len(values) != 4 or kind not in ("claude", "codex") or not values[1]:
        raise RegistryResolverFailed(result.stderr.strip() or f"invalid launch settings for {context}")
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


def registry_text(registry: Path | None = None) -> str:
    return conf_reads.read_text(registry or registry_path())


def _shell_rows(rows: tuple[registry_rows.RegistryRow, ...]) -> str:
    return "".join(f"_models_table_{name}=(" + " ".join(shlex.quote(value) for value in values) + ")\n"
                   for name, values in (("sections", [row.section for row in rows]),
                                        ("keys", [row.key for row in rows]), ("values", [row.value for row in rows])))


def configuration_shell(configuration: LaunchModelConfiguration | RegistryEditBase) -> str:
    return (f"MODELS_REGISTRY_PATH={shlex.quote(str(configuration.path))}\n"
            + f"MODELS_REGISTRY_BASE={shlex.quote(configuration.text)}\n"
            + f"{OPERATION_ENVIRONMENT[0]}={shlex.quote(_encoded(configuration))}\n"
            + _shell_rows(configuration.rows))


def _git(repo: Path, *arguments: str, input_text: str | None = None,
         environment: dict[str, str] | None = None) -> str:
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
    return done.stdout.strip()


def _publish_repository(path: Path) -> SharedRegistry | UnpublishedRegistry:
    if path.match(REGISTRY_PATH):
        from scripts.lib import main_publish
        found = main_publish.git(path.parent, "rev-parse", "--show-toplevel", "--absolute-git-dir")
        if not found.returncode:
            paths = found.stdout.removesuffix("\n").split("\n")
            if len(paths) != 2 or any("\0" in value or not Path(value).is_absolute() for value in paths):
                raise OSError("Git returned invalid paths for the model registry.")
            repo, git_directory = map(Path, paths)
            if path == repo.resolve() / REGISTRY_PATH:
                return SharedRegistry(repo, git_directory)
    return UnpublishedRegistry()


def _fetch(repo: Path, branch: str) -> str:
    """Read the branch tip from its own remote ref; every fetch in the checkout writes FETCH_HEAD."""
    tracking = f"refs/remotes/origin/{branch}"
    _ = _git(repo, "fetch", "origin", f"+refs/heads/{branch}:{tracking}")
    return _git(repo, "rev-parse", "--verify", f"{tracking}^{{commit}}")


def fresh_registry_text(registry: Path) -> str:
    """Read local edits and the latest shared rows for selection before a save."""
    path = registry.resolve()
    if path != DEFAULT_PATH.resolve() or os.environ.get("MODELS_CONFIG_PUBLISH") == "0":
        return registry_text(path)
    target = _publish_repository(path)
    if not isinstance(target, SharedRegistry):
        return registry_text(path)
    repo = target.repository
    branch = _git(repo, "symbolic-ref", "--short", "HEAD")
    tip = _fetch(repo, branch)
    with _publish_lock_path(target, path).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        head = _git(repo, "rev-parse", "HEAD")
        local = registry_text(path)
        if tip == head:
            return local
        committed = _git(repo, "show", f"{head}:{REGISTRY_PATH}") + "\n"
        incoming = _git(repo, "show", f"{tip}:{REGISTRY_PATH}") + "\n"
        return registry_rows.replay_pending(committed, local, incoming)


def _fast_forward(repo: Path, path: Path, target: str, *, registry_already_shared: bool = False,
                  expected_head: str = "", replay_registry: waiting_rows.RegistryReplay = registry_rows.replay_pending,
                  assign_reconciled: Callable[[str], str] | Literal["keep shared rows"] = "keep shared rows") -> None:
    from scripts.lib import waiting_rows
    with waiting_rows.locked_journal(waiting_rows.journal_path()) as pending:
        try:
            move = waiting_rows.move_target(repo, target, pending, fast_forward=True, allow_contained=True,
                                            expected_head=expected_head)
            if move.head == move.tip:
                return
            rows = waiting_rows.check_move(repo, move, pending, replace_registry=registry_already_shared,
                                           registry_move=True, replay_registry=replay_registry)
            if callable(assign_reconciled):
                incoming = rows.plan["after"].get(REGISTRY_PATH)
                if incoming is None:
                    raise OSError(f"the move to {target} has no shared registry")
                rows.plan["after"][REGISTRY_PATH] = assign_reconciled(incoming)
        except OSError as error:
            raise FastForwardCheckFailed(str(error)) from error
        try:
            waiting_rows.apply_move(repo, rows, pending)
        except OSError as error:
            raise OSError(f"registry fast-forward failed for {path}: {error}") from error


def _reconcile_shared(repo: Path, path: Path, target: str, expected_head: str, *,
                      assign_reconciled: Callable[[str], str] | Literal["keep shared rows"] = "keep shared rows") -> bool:
    try:
        _fast_forward(repo, path, target, registry_already_shared=True, expected_head=expected_head,
                      assign_reconciled=assign_reconciled)
    except OSError as error:
        raise OSError(f"{path} is shared, but local reconciliation failed: {error}") from error
    return True


def _registry_commit(repo: Path, parent: str, contents: str, description: str) -> str:
    """Commit just the registry through an isolated index; never touch the user's index."""
    from scripts.lib import build_folders, main_publish
    with build_folders.tool_folder("models-index") as directory:
        environment = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index")}
        _ = _git(repo, "read-tree", parent, environment=environment)
        blob = _git(repo, "hash-object", "-w", "--stdin", input_text=contents)
        _ = _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{REGISTRY_PATH}",
                 environment=environment)
        tree = _git(repo, "write-tree", environment=environment)
        return _git(repo, "commit-tree", tree, "-p", parent, "-m", main_publish.REGISTRY_SUBJECT + ' '.join(description.splitlines()))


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
        return registry_rows.replay(registry_rows.replay_pending(head, ordinary, target), catalog, True)

    return replay


def _publish(repo: Path, path: Path, description: str, replay_registry: waiting_rows.RegistryReplay, *,
             edit_after_fetch: Callable[[str], str] | None = None) -> bool:
    from scripts.lib import land_main, waiting_rows
    head_and_branch = _git(repo, "rev-parse", "HEAD", "--symbolic-full-name", "HEAD").splitlines()
    if len(head_and_branch) != 2 or not head_and_branch[1].startswith("refs/heads/"):
        raise OSError("registry publication refused: HEAD is not on a branch")
    base, reference = head_and_branch
    branch = reference.removeprefix("refs/heads/")
    try:
        remote = _fetch(repo, branch)
    except OSError as error:
        raise OSError(f"registry publication refused: fetch failed: {error}") from error

    def replay_assignment(head: str, local: str, incoming: str) -> str:
        replayed = replay_registry(head, local, incoming)
        return replayed if edit_after_fetch is None else edit_after_fetch(replayed)

    try:
        _fast_forward(repo, path, remote, expected_head=base, replay_registry=replay_assignment)
    except FastForwardCheckFailed as error:
        raise OSError(f"registry publication refused: fast-forward check failed: {error}") from error
    if foreign := _git(repo, "rev-list", "--abbrev-commit", f"{remote}..HEAD").split():
        raise OSError(f"registry publication refused: HEAD has {len(foreign)} commits that are not on "
                      + f"origin/{branch}: {' '.join(foreign[:5])}")
    last_error = ""
    push_limit = 3
    # Allow one local replay when the last push was accepted.
    for attempt in range(push_limit + 1):
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
            journal.restore(repo, "HEAD")
            base = _git(repo, "rev-parse", "HEAD")
            contents = registry_text(path)
            if edit_after_fetch is not None:
                edited = edit_after_fetch(contents)
                if edited != contents:
                    write_text_atomic(path, edited)
                    contents = edited
        previous = _git(repo, "show", f"{base}:{REGISTRY_PATH}") + "\n"
        if not registry_rows.changes(previous, contents):
            return False
        if attempt == push_limit:
            break
        commit = _registry_commit(repo, base, registry_rows.space_groups(contents), description)
        try:
            landed = land_main.land(repo, commit, branch)
        except (OSError, land_main.LandError) as error:
            last_error = str(error)
            try:
                remote = _fetch(repo, branch)
                ancestor = _git(repo, "merge-base", commit, remote)
                remote_text = _git(repo, "show", f"{remote}:{REGISTRY_PATH}") + "\n"
                shared = ancestor == commit or (ancestor == base and not registry_rows.changes(
                    remote_text, replay_registry(previous, contents, remote_text)))
            except OSError as retry_error:
                last_error = str(retry_error)
                break
            if shared:
                if edit_after_fetch is None or edit_after_fetch(remote_text) == remote_text:
                    return _reconcile_shared(repo, path, remote, base)
                # Record the new assignment in the same move as the accepted rows.
                _ = _reconcile_shared(repo, path, remote, base, assign_reconciled=edit_after_fetch)
                continue
            if attempt + 1 == push_limit:
                break
            try:
                _fast_forward(repo, path, remote, expected_head=base, replay_registry=replay_assignment)
            except OSError as retry_error:
                last_error = f"retry fast-forward check failed: {retry_error}"
                break
            continue
        if isinstance(landed.hook, land_main.HookFailed):
            print(land_main.hook_report(landed.hook), file=sys.stderr)
        return _reconcile_shared(repo, path, commit, base)
    raise OSError(f"{path} is edited but not shared; publish failed after at most {push_limit} tries: {last_error}")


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
        return _publish(target.repository, path, "rows written while main was busy", registry_rows.replay_pending)


class RegistryPublication(StrEnum):
    SHARED = "confirmed"
    DEFERRED = "deferred"
    LOCAL_ONLY = "disabled"
    UNCONFIRMED = "unconfirmed"
    RETRY_REQUIRED = "requires retry"


class SavedRegistry(NamedTuple):
    text: str
    changed: bool
    publication: RegistryPublication
    detail: str = ""


class RegistryTextEdit(NamedTuple):
    before: str
    after: str
    additive_catalog: bool = False


def store_registry(registry: Path, before: str, after: str, description: str, *,
                   additive_catalog: bool = False) -> str:
    """Save the registry and report a publication failure to existing callers."""
    return _published_text(save_registry(registry, RegistryTextEdit(before, after, additive_catalog), description))


def _published_text(saved: SavedRegistry) -> str:
    if saved.publication == RegistryPublication.UNCONFIRMED:
        raise OSError(f"the rows are live; main does not have them yet: {saved.detail}; the notes timer tries again")
    return saved.text


def _assignment_pending(repo: Path, text: str, assignment: registry_rows.RowChange) -> bool:
    head = _git(repo, "show", f"HEAD:{REGISTRY_PATH}")
    return any((row.section, row.key) == (assignment.section, assignment.key)
               for row in registry_rows.changes(head, text))


def _deferred_save(repo: Path, saved: SavedRegistry, edit: RegistryTextEdit | registry_rows.RowChange) -> SavedRegistry:
    if isinstance(edit, RegistryTextEdit) or _assignment_pending(repo, saved.text, edit):
        return saved
    branch = _git(repo, "symbolic-ref", "--short", "HEAD")
    shared = _git(repo, "show", f"{_fetch(repo, branch)}:{REGISTRY_PATH}")
    if registry_rows.changes(shared, registry_rows.replay(shared, [edit], False)):
        return saved._replace(publication=RegistryPublication.RETRY_REQUIRED,
                              detail="publication is deferred and the shared row differs")
    return saved


def save_registry(registry: Path, edit: RegistryTextEdit | registry_rows.RowChange, description: str) -> SavedRegistry:
    """Return the local save and the outcome of publication."""
    path = registry.resolve()
    additive_catalog = isinstance(edit, RegistryTextEdit) and edit.additive_catalog
    if isinstance(edit, RegistryTextEdit):
        changes = [row for row in registry_rows.changes(edit.before, edit.after)
                   if not additive_catalog or row.section in ("codex.agents", "codex.families")]
    else:
        changes = [edit]
    replay = registry_rows.replay_pending
    target = _publish_repository(path)
    lock_path = _publish_lock_path(target, path)
    with ExitStack() as locks:
        lock = locks.enter_context(lock_path.open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        if isinstance(target, SharedRegistry):
            from scripts.lib import waiting_rows
            journal = locks.enter_context(waiting_rows.locked_journal(waiting_rows.journal_path()))
            journal.restore(target.repository, "HEAD")
        latest = registry_text(path)
        result = registry_rows.replay(latest, changes, additive_catalog) if changes else latest
        if changes and additive_catalog:
            replay = _catalog_replay(latest, result, changes)
        changed = registry_rows.values(latest) != registry_rows.values(result)
        if changed:
            if isinstance(edit, RegistryTextEdit) and latest == edit.before and not additive_catalog:
                result = registry_rows.space_groups(edit.after)
            write_text_atomic(path, result)
    if not isinstance(target, SharedRegistry) or path != DEFAULT_PATH.resolve():
        return SavedRegistry(result, changed, RegistryPublication.LOCAL_ONLY)
    publish = os.environ.get("MODELS_CONFIG_PUBLISH")
    if publish == "0":
        return SavedRegistry(result, changed, RegistryPublication.LOCAL_ONLY)
    from scripts.lib import main_push_lock
    try:
        if publish == "later":
            return _deferred_save(target.repository, SavedRegistry(result, changed, RegistryPublication.DEFERRED), edit)
        if main_push_lock.merge_running(target.repository):
            # Main must not move under a merge; its push publishes the rows.
            return _deferred_save(target.repository, SavedRegistry(result, changed, RegistryPublication.DEFERRED,
                                  "the running merge adds the rows to main"), edit)
        with ExitStack() as locks:
            if _on_main(target):
                locks.enter_context(main_push_lock.main_push_lock(target.repository))
            lock = locks.enter_context(lock_path.open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
            if isinstance(edit, registry_rows.RowChange):
                def apply_requested(text: str) -> str:
                    edited = registry_rows.replay(text, changes, additive_catalog)
                    return edited if registry_rows.changes(text, edited) else text

                _ = _publish(target.repository, path, description, replay, edit_after_fetch=apply_requested)
            else:
                _ = _publish(target.repository, path, description, replay)
            result = registry_text(path)
    except (OSError, subprocess.SubprocessError) as error:
        try:
            actual = registry_text(path)
        except (OSError, UnicodeError) as read_error:
            raise error from read_error
        detail = " ".join(str(error).splitlines())
        if isinstance(edit, registry_rows.RowChange):
            try:
                pending = _assignment_pending(target.repository, actual, edit)
            except (OSError, subprocess.SubprocessError):
                pending = False
            if not pending or registry_rows.changes(actual, registry_rows.replay(actual, [edit], False)):
                return SavedRegistry(actual, False, RegistryPublication.RETRY_REQUIRED, detail)
        return SavedRegistry(actual, changed, RegistryPublication.UNCONFIRMED, detail)
    return SavedRegistry(result, changed, RegistryPublication.SHARED)


def _producer_candidate(assignment: registry_rows.RowChange, *,
                        configuration: LaunchModelConfiguration | RegistryEditBase | None = None
                        ) -> tuple[Path, str, str, LaunchSettings]:
    if configuration is None:
        path = registry_path()
        before = registry_text(path)
    else:
        path, before = configuration.path, configuration.text
    after = registry_rows.replay(before, [assignment], False)
    settings = launch_settings(assignment.section, assignment.key,
                               configuration=LaunchModelConfiguration(path, after, tuple(registry_rows.records(after))))
    return path, before, after, settings


def producer_settings(name: str, family: str, model: str, effort: str, *,
                      configuration: LaunchModelConfiguration | None = None) -> LaunchSettings:
    """Validate one producer's candidate settings without a write."""
    assignment = registry_rows.RowChange("producers", name, f"{name}={family}:{model}:{effort}")
    return _producer_candidate(assignment, configuration=configuration)[3]


def store_producer(name: str, family: str, model: str, effort: str, *,
                   edit_base: RegistryEditBase | Literal["local registry"] = "local registry") -> LaunchSettings:
    """Validate one producer's settings and publish its row."""
    configuration = None if edit_base == "local registry" else edit_base
    requested = f"{family}:{model}:{effort}"
    assignment = registry_rows.RowChange("producers", name, f"{name}={requested}")
    path, before, after, settings = _producer_candidate(assignment, configuration=configuration)
    description = f"{name} producer uses {requested}"
    if configuration is None:
        _ = store_registry(path, before, after, description)
    else:
        saved = save_registry(path, assignment, description)
        if saved.publication == RegistryPublication.RETRY_REQUIRED:
            raise OSError(saved.detail)
        if saved.publication == RegistryPublication.UNCONFIRMED:
            raise OSError(f"publication unconfirmed: {saved.detail}")
        if parse_registry(saved.text).get("producers", {}).get(name) != requested:
            raise OSError(f"Expected {requested} in the local registry.")
        if saved.publication == RegistryPublication.DEFERRED:
            detail = f". {saved.detail.capitalize()}." if saved.detail else "."
            print(f"{name}: publication is deferred{detail}", file=sys.stderr)
    return settings


def rename_producer(old: str, new: str, profile: ProducerProfile, *, keep_old: bool = False) -> None:
    """Publish the new producer key and remove the old key when permitted."""
    path = registry_path()
    before = registry_text(path)
    rows = parse_registry(before).get("producers", {})
    if (not keep_old and old in rows and rows[old] != profile.value()) or (new in rows and rows[new] != profile.value()):
        raise ValueError(f"{path}: producer settings changed during rename")
    edits = [] if keep_old else [registry_rows.RowChange("producers", old, "")]
    edits.append(registry_rows.RowChange("producers", new, f"{new}={profile.value()}"))
    _ = store_registry(path, before, registry_rows.replay(before, edits, False), f"rename producer {old} to {new}")


def remove_producer(name: str, profile: ProducerProfile) -> None:
    """Remove the key after the lifecycle operation saves its value."""
    path = registry_path()
    before = registry_text(path)
    rows = parse_registry(before).get("producers", {})
    if name in rows and rows[name] != profile.value():
        raise ValueError(f"{path}: producer settings changed during retirement")
    edits = [registry_rows.RowChange("producers", name, "")]
    _ = store_registry(path, before, registry_rows.replay(before, edits, False), f"retire producer {name}")


def remove_failed_clone_profile(name: str, profile: ProducerProfile) -> None:
    """Remove a failed clone's profile from the registry that owns it."""
    from scripts.lib import main_push_lock
    path = registry_path().resolve()
    target = _publish_repository(path)
    if not isinstance(target, SharedRegistry) or path != DEFAULT_PATH.resolve():
        remove_producer(name, profile)
        return
    if os.environ.get("MODELS_CONFIG_PUBLISH") in ("0", "later"):
        raise OSError(f"{name}: cannot confirm removal while registry publication is disabled or deferred")

    def remove(text: str) -> str:
        rows = parse_registry(text).get("producers", {})
        if name not in rows:
            return text
        if rows[name] != profile.value():
            raise ValueError(f"{path}: {name}'s producer profile changed")
        return registry_rows.replay(text, [registry_rows.RowChange("producers", name, "")], False)

    def replay(head: str, local: str, shared: str) -> str:
        return registry_rows.replay_pending(head, remove(local), remove(shared))

    with ExitStack() as locks:
        if _on_main(target):
            locks.enter_context(main_push_lock.main_push_lock(target.repository))
        lock = locks.enter_context(_publish_lock_path(target, path).open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        _ = _publish(target.repository, path, f"remove failed producer clone {name}", replay, edit_after_fetch=remove)
        if name in parse_registry(registry_text(path)).get("producers", {}):
            raise OSError(f"{name}: the producer profile remains after publication")


@final
class Arguments(argparse.Namespace):
    command: str = ""
    registry: Path
    before: Path = Path("/dev/stdin")
    after: Path = Path()
    description: str = "update registry"
    additive_catalog: bool = False
    launch: bool = False
    edit: bool = False
    family: str = ""
    task: str = ""
    keys_only: bool = False

    def __init__(self) -> None:
        super().__init__()
        self.registry = registry_path()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("command", choices=(
        "store", "catalog", "shell", "worker-window", "cli-rows", "cli-tier", "changed-rows"))
    _ = parser.add_argument("--launch", action="store_true")
    _ = parser.add_argument("--edit", action="store_true")
    _ = parser.add_argument("--registry", type=Path)
    _ = parser.add_argument("--before", type=Path, default=Path("/dev/stdin"))
    _ = parser.add_argument("--after", type=Path, default=Path())
    _ = parser.add_argument("--description", default="update registry")
    _ = parser.add_argument("--additive-catalog", action="store_true")
    _ = parser.add_argument("--family", choices=("codex", "claude"))
    _ = parser.add_argument("--task", default="")
    _ = parser.add_argument("--keys-only", action="store_true")
    arguments = parser.parse_args(namespace=Arguments())
    try:
        if arguments.command == "cli-tier":
            from scripts.lib import conf
            config = conf.read("cli")
            key = f"{arguments.task}.codex.service_tier"
            if config.effective_key(key) in config.keys():
                print(config.text(key))
            return 0
        if arguments.command == "cli-rows":
            from scripts.lib import conf
            config = conf.read("cli")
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
        if arguments.command == "worker-window":
            configuration = LaunchModelConfiguration(*_snapshot(
                os.environ, OPERATION_ENVIRONMENT[0], arguments.registry))
            print(" ".join(compact_window_arguments("worker", configuration=configuration)))
            return 0
        if arguments.command == "shell":
            if arguments.launch:
                configuration = LaunchModelConfiguration(*_snapshot(
                    os.environ, OPERATION_ENVIRONMENT[0], arguments.registry, synchronize=True))
            elif arguments.edit:
                configuration = RegistryEditBase(*_snapshot(
                    os.environ, OPERATION_ENVIRONMENT[1], arguments.registry, synchronize=True))
            else:
                configuration = RegistryEditBase(*_snapshot({}, "", arguments.registry))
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
            print(configuration_shell(RegistryEditBase(arguments.registry, text, tuple(registry_rows.records(text)))), end="")
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
