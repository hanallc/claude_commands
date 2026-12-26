"""Read the configured targets without loading coordination state readers."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum, StrEnum, auto
from pathlib import Path
import os
from typing import Literal
from scripts.build_targets.execution_transport import (
    CargoNextestTransport, ExecutionTransport, HanaGpuNextestTransport, SshCommandTransport, is_box_target,
)


SCRIPTS = Path(__file__).resolve().parent.parent
from scripts.lib import atomic_file, conf


Platform = Literal["linux", "macos"]

# One wait for every machine that the queue sends a run to (build_targets.conf).
UNREACHABLE_WAIT_KEY = "unreachable_wait_seconds"
MAX_UNREACHABLE_WAIT_SECONDS = 86400


def _unreachable_wait(value: str) -> int:
    seconds = conf.positive_whole(value)
    if seconds > MAX_UNREACHABLE_WAIT_SECONDS:
        raise ValueError(f"expected at most {MAX_UNREACHABLE_WAIT_SECONDS} seconds")
    return seconds


def unreachable_wait_seconds(registry: conf.ConfigRead) -> int:
    """Read how long a machine may send nothing before its run ends as unreachable."""
    return registry.value(UNREACHABLE_WAIT_KEY, _unreachable_wait, recover_invalid=False)


@dataclass(frozen=True)
class LocalTarget:
    """The local target holds its name and platform."""
    name: str
    platform: Platform


@dataclass(frozen=True)
class SshTarget:
    """The SSH target holds its name, platform, and settings path."""
    name: str
    platform: Platform
    settings: Path


Target = LocalTarget | SshTarget


@dataclass(frozen=True)
class ScalerTarget:
    """The registry names the scaler and its settings file."""
    name: str
    settings: Path


RegisteredTarget = Target | ScalerTarget


@dataclass(frozen=True)
class AnyEligibleTarget:
    """The step can use any target that supports its repository and package."""


@dataclass(frozen=True)
class LocalRequired:
    """The reason requires local execution."""
    reason: str


Routing = AnyEligibleTarget | LocalRequired
ANY_ELIGIBLE_TARGET = AnyEligibleTarget()
# A step that writes the tree runs on natedev.
WRITES_TREE = LocalRequired("step writes the tree")


@dataclass(frozen=True)
class MacOnly:
    """A producer's Mac pin: the step runs only on the Mac."""


@dataclass(frozen=True)
class PinnedTarget:
    """A producer's pin to a named target: the step runs only on that target."""

    target: str


def cargo_words(command: Sequence[str]) -> list[str] | None:
    """The words after cargo and its toolchain, past a leading env; None when the command is not cargo."""
    words = list(command)
    if words[:1] == ["env"]:
        words = words[1:]
        while words and ("=" in words[0] or words[0] == "-u"):
            words = words[2:] if words[0] == "-u" else words[1:]
    if words[:1] != ["cargo"]:
        return None
    words = words[1:]
    if words[:1] and words[0].startswith("+"):
        words = words[1:]
    return words


def command_writes_tree(command: Sequence[str]) -> bool:
    """cargo fmt, or cargo mend or clippy with --fix, writes the tree; the same rule as step_writes_tree in verify.sh."""
    words = cargo_words(command)
    if words is None:
        return False
    if words[:1] == ["fmt"]:
        return True
    if words[:1] not in (["mend"], ["clippy"]):
        return False
    options = words[1:]
    return "--fix" in (options[:options.index("--")] if "--" in options else options)


def command_is_lint(command: Sequence[str]) -> bool:
    """cargo clippy or cargo mend that only checks: the queue reads a lint step from its command, not its kind (List 2602)."""
    words = cargo_words(command)
    return words is not None and words[:1] in (["mend"], ["clippy"]) and not command_writes_tree(command)


def command_is_nextest(command: Sequence[str]) -> bool:
    """cargo nextest: the only command that a Mac copy of a natedev test step runs (List 2602)."""
    words = cargo_words(command)
    return words is not None and words[:1] == ["nextest"]


# The Mac target, when the registry names no macOS target.
MAC_TARGET = "mac"


class StepFact(StrEnum):
    """What a step needs, with no machine name; the queue derives the place (List 2602)."""

    MACOS = "macos"
    LINUX_ONLY = "linux-only"


# The local reason of a linux-only step when the local machine is the only Linux machine (L2602 part a).
LINUX_ONLY_LOCAL_REASON = "the package has Linux-only code"


def linux_targets(registry: conf.ConfigRead) -> frozenset[str]:
    """The configured Linux targets, AWS included; a linux-only step goes to any free one (L2602 part a, producer 11:22)."""
    return frozenset(target.name for target in read_registered_targets(configuration=registry, purpose=RegistryRead.PLACEMENT)
                     if isinstance(target, ScalerTarget) or target.platform == "linux")


def main_macos_name(names: Sequence[str]) -> str:
    """The one Mac that takes the steps that need macOS: MAC_TARGET, else the first macOS target (List 2782).

    The order of `targets` places movable runs, so another Mac can stand before this one.
    """
    return MAC_TARGET if MAC_TARGET in names or not names else names[0]


def macos_names(registry: conf.ConfigRead) -> tuple[str, ...]:
    """MAC_TARGET and each name with the macOS platform, also one that `targets` does not name."""
    prefix = "platform."
    return tuple(sorted({MAC_TARGET, *(key.removeprefix(prefix) for key in registry.keys()
                                       if key.startswith(prefix) and registry.text(key) == "macos")}))


def macos_target(registry: conf.ConfigRead) -> str:
    """The configured macOS target, which a step that needs macOS uses."""
    return main_macos_name([target.name for target in read_targets(configuration=registry, purpose=RegistryRead.PLACEMENT)
                            if target.platform == "macos"])


def gpu_test_targets(registry: conf.ConfigRead) -> tuple[str, ...]:
    """The configured targets of a GPU-only test step; the configuration names them, never the caller (List 2602)."""
    return registry.words("gpu_test_targets")


# Where a step can run. The queue makes it from the request fields (named_machines.field_route) for its waiter record.
StepRoute = AnyEligibleTarget | LocalRequired | MacOnly | PinnedTarget
MAC_ONLY = MacOnly()


@dataclass(frozen=True)
class EligibleTarget:
    """This target is eligible for execution."""
    target: Target


@dataclass(frozen=True)
class ExcludedTarget:
    """The target is excluded for this reason."""
    target: Target
    reason: str


ConfigError = conf.Unusable


LANE_EXEMPT_UNIT_KEY = "lanes.exempt_unit"
CLOUD_GATE_OFF_REASON = "cloud gates are off (check the switch and lane in build_targets.conf)"


def lane_exempt_staff(registry: conf.ConfigRead | None = None) -> str:
    """Read the raw value of the unit that can exceed a local run limit, a staff ID or a name; give "" when none is set."""
    registry = conf.read("build_targets") if registry is None else registry
    return registry.value(LANE_EXEMPT_UNIT_KEY, str, default="")


class MacSwitchCheck(Enum):
    """Select when to check the switch for new Mac work."""

    BEFORE_CLAIM = auto()
    AT_LAUNCH_PERMISSION = auto()


def live_target_value[T](registry: conf.ConfigRead, key: str, convert: Callable[[str], T]) -> T:
    """Read a required value from the live target registry."""
    if not isinstance(registry.settings, dict):
        raise conf.Unusable(f"{registry.source}: {key}='<missing>': cannot read the live registry")
    if registry.effective_key(key) not in registry.settings:
        raise conf.Unusable(f"{registry.source}: {key}='<missing>': key is missing")
    return registry.value(key, convert, recover_invalid=False)


def target_enabled(registry: conf.ConfigRead, target: str, *,
                   missing: bool | conf.UseConfiguredValue = False, recover_missing: bool = False) -> bool:
    """Read the switch for new work on this target."""
    key = f"enabled.{target}"
    if isinstance(missing, conf.UseConfiguredValue) and not recover_missing:
        return live_target_value(registry, key, conf.on_off)
    if not recover_missing:
        registry = replace(registry, repository_allowed=False)
    return registry.value(key, conf.on_off, default=missing, recover_invalid=False)


def live_machine_switched_off(target: str) -> bool:
    """Read an explicit off switch without consulting Git history."""
    try:
        return not target_enabled(read_registry(), target, missing=conf.UseConfiguredValue.CURRENT)
    except conf.Unusable:
        return False


def lane_repository_name(repository: str) -> str:
    """Use the same lane name for the Claude checkout and both aliases."""
    name = repository.lower()
    return "claude_commands" if name in {"claude", ".claude"} else name


@dataclass(frozen=True)
class MissingLane:
    key: str

    def reason(self, *, local: bool = False) -> str:
        lane = "local lane" if local else "lane"
        return f"The {lane} is missing. Set {self.key} in build_targets.conf."


@dataclass(frozen=True)
class ClosedLane:
    pass


@dataclass(frozen=True)
class CappedLane:
    count: int


type LaneLimit = ClosedLane | CappedLane


def lane_count(limit: LaneLimit) -> int:
    """Convert a lane to the count used in existing queue records and page data."""
    match limit:
        case ClosedLane():
            return 0
        case CappedLane(count):
            return count


def lane_key(target: str, repository: str, *, gpu_tests: bool = False) -> str:
    """Name the lane for the target and repository."""
    key = f"lanes.{target}.{lane_repository_name(repository)}"
    return f"{key}.gpu_tests" if gpu_tests else key


def lane_key_is_missing(registry: conf.ConfigRead, key: str) -> bool:
    """Check for an absent key in the readable live registry."""
    return isinstance(registry.settings, dict) and registry.effective_key(key) not in registry.settings


def lane_limit(registry: conf.ConfigRead, target: str, repository: str, *, gpu_tests: bool = False,
               required: bool = False) -> LaneLimit:
    """Read the configured lane. A missing lane is closed."""
    key = lane_key(target, repository, gpu_tests=gpu_tests)

    def limit(raw: str) -> LaneLimit:
        if raw not in {"0", "1"} and (target == MAC_TARGET or registry.values().get(f"platform.{target}") == "macos"
                or registered_gate_guest(registry, target, repository)):
            raise ValueError("expected 0 or 1")
        if not raw.isascii() or not raw.isdecimal():
            raise ValueError("expected 0 or a positive integer")
        count = int(raw)
        return CappedLane(count) if count else ClosedLane()

    if required:
        return live_target_value(registry, key, limit)
    return replace(registry, repository_allowed=False).value(key, limit, default=ClosedLane(), recover_invalid=False)


def repository_lanes(registry: conf.ConfigRead, target: str, *, gpu_tests: bool = False) -> dict[str, LaneLimit]:
    """Read the configured lane for each repository on the target."""
    prefix = f"lanes.{target}."
    names = (key.removeprefix(prefix) for key in registry.values() if key.startswith(prefix))
    return {name.removesuffix(".gpu_tests"): lane_limit(registry, target, name.removesuffix(".gpu_tests"),
                                                       gpu_tests=gpu_tests)
            for name in names if name.endswith(".gpu_tests") == gpu_tests}


def enabled_lane_limit(registry: conf.ConfigRead, target: str, repository: str, *, required: bool = False) -> LaneLimit:
    """Return zero when the target switch denies new work."""
    recover_switch = (not required and registry.repository_allowed and lane_key_is_missing(registry, f"enabled.{target}")
                      and registered_gate_guest(registry, target, repository))
    missing = conf.UseConfiguredValue.CURRENT if required or recover_switch else False
    return (lane_limit(registry, target, repository, required=required)
            if target_enabled(registry, target, missing=missing, recover_missing=recover_switch) else ClosedLane())


class LiveConfiguration(Enum):
    CURRENT = auto()


@dataclass
class CommandConfiguration:
    """Configuration reads retained only during one short command."""

    configurations: dict[Path, conf.ConfigRead] = field(default_factory=dict)
    settings_paths: dict[Path, Path] = field(default_factory=dict)


COMMAND_CONFIGURATION: ContextVar[LiveConfiguration | CommandConfiguration] = ContextVar(
    "build_target_command_configuration", default=LiveConfiguration.CURRENT)


@contextmanager
def command_configuration() -> Generator[None]:
    """Share configuration reads until the command returns."""
    token = COMMAND_CONFIGURATION.set(CommandConfiguration())
    try:
        yield
    finally:
        COMMAND_CONFIGURATION.reset(token)


def read_registry(path: Path | None = None, *, repository_if_fixture_missing: bool = False) -> conf.ConfigRead:
    """Read the registry once during a command with shared configuration."""
    current = COMMAND_CONFIGURATION.get()
    if not isinstance(current, CommandConfiguration):
        if path is None and repository_if_fixture_missing:
            return conf.read_or_repository("build_targets")
        return conf.read("build_targets" if path is None else path)
    registry = conf.path("build_targets") if path is None else path
    if path is None and repository_if_fixture_missing and "CONF_DIR" in os.environ and not registry.exists():
        return conf.read_or_repository("build_targets")
    if registry not in current.configurations:
        current.configurations[registry] = conf.read(registry)
    return current.configurations[registry]


def require_target_name(target: str) -> None:
    if target in (".", "..") or Path(target).name != target:
        raise ConfigError(f"invalid target name: {target}")


def ssh_target_state_directory(target: str) -> Path:
    """Return the absolute state path for a target."""
    require_target_name(target)
    if target != "mac":
        return build_targets_state_root() / target
    configured = os.environ.get("MAC_TEST_STATE_DIR", "~/.local/state/mac-test")
    return Path(configured).expanduser().absolute()


def build_targets_state_root() -> Path:
    """Return the absolute state root for SSH build targets."""
    configured = os.environ.get("BUILD_TARGETS_STATE_DIR")
    root = Path(configured).expanduser() if configured else Path.home() / ".local/state/build-targets"
    return root.absolute()


def provision_mac_linux_state_root(root: Path) -> None:
    """Create the root and sync each directory entry up to home or the filesystem root."""
    root = root.absolute()
    home = Path.home().absolute()
    boundary = home if root.is_relative_to(home) else Path(root.anchor)
    folders = (root, *root.parents)
    for folder in reversed(folders[:folders.index(boundary)]):
        if folder.is_symlink():
            raise OSError(f"The Mac Linux state root path {folder} is a symbolic link. Use a real directory")
    for folder in reversed(folders):
        if not folder.is_dir():
            folder.mkdir(exist_ok=True)
    for folder in folders:
        if folder == boundary:
            break
        atomic_file.sync_folder(folder.parent)


def mac_linux_end_proof_journal() -> Path:
    """Return the journal for guest launch and end proof."""
    return ssh_target_state_directory("mac-linux") / "end-proofs.jsonl"


def uses_legacy_mac_layout(platform: Platform) -> bool:
    """Mac targets retain one mirror per source repository name."""
    return platform == "macos"


class RegistryRead(Enum):
    REQUIRE_SETTINGS_FILES = auto()
    PLACEMENT = auto()
    STRICT_PLACEMENT = auto()


def _target_names(value: str) -> tuple[str, ...]:
    names = tuple(name.strip() for name in value.split(","))
    if not all(names) or len(set(names)) != len(names):
        raise ConfigError("expected distinct target names")
    return names


def _target_kind(value: str) -> Literal["local", "ssh", "scaler"]:
    if value not in ("local", "ssh", "scaler"):
        raise ValueError(f"expected local, ssh or scaler, got {value!r}")
    return value


def _target_platform(value: str) -> Platform:
    if value not in ("linux", "macos"):
        raise ValueError(f"expected linux or macos, got {value!r}")
    return value


def _settings_path(value: str, registry: Path) -> Path:
    if not value:
        raise ValueError("expected a settings file")
    current = COMMAND_CONFIGURATION.get()
    paths = current.settings_paths if isinstance(current, CommandConfiguration) else {}
    try:
        path = registry.parent / Path(value).expanduser()
        if path not in paths:
            paths[path] = path.resolve()
    except RuntimeError as error:
        raise ValueError(str(error)) from error
    return paths[path]


def _registry_value[Value](config: conf.ConfigRead, key: str, convert: Callable[[str], Value],
                           purpose: RegistryRead) -> Value:
    if purpose is RegistryRead.PLACEMENT:
        return config.value(key, convert)
    if purpose is RegistryRead.STRICT_PLACEMENT:
        try:
            return live_target_value(config, key, convert)
        except conf.InvalidKey as error:
            raise ConfigError(f"{config.source}: {key}: {error}") from error
    value = config.value(key, str, default="", allow_blank=True)
    try:
        return convert(value)
    except (OSError, ValueError) as error:
        raise ConfigError(f"{key}: {error} in {config.source}") from error


def _read_target(config: conf.ConfigRead, name: str, purpose: RegistryRead) -> RegisteredTarget:
    if purpose is not RegistryRead.REQUIRE_SETTINGS_FILES:
        require_target_name(name)
    kind = _registry_value(config, f"kind.{name}", _target_kind, purpose)
    if kind == "local":
        return LocalTarget(name, _registry_value(config, f"platform.{name}", _target_platform, purpose))
    key = f"settings.{name}"
    settings = _registry_value(config, key, lambda value: _settings_path(value, config.source), purpose)
    if purpose is RegistryRead.REQUIRE_SETTINGS_FILES and not settings.is_file():
        raise ConfigError(f"{key}: settings file does not exist: {settings}")
    if kind == "scaler":
        return ScalerTarget(name, settings)
    if name == "aws" or settings.name == "aws_target.conf":
        raise ConfigError("The permanent AWS builder was removed; use cloud gates")
    return SshTarget(name, _registry_value(config, f"platform.{name}", _target_platform, purpose), settings)


def pinned_target_names(configuration: conf.ConfigRead) -> tuple[str, ...]:
    """Read the names that a caller can select explicitly."""
    pinned = configuration.value("pinned_targets", str, default="", allow_blank=True)
    return tuple(name for item in pinned.split(",") if (name := item.strip()))


def machine_names(configuration: conf.ConfigRead) -> tuple[str, ...]:
    """Every machine a producer can pin a run to: the registered targets and the pinned-only targets (List 2602)."""
    names = _registry_value(configuration, "targets", _target_names, RegistryRead.REQUIRE_SETTINGS_FILES)
    return tuple(dict.fromkeys((*names, *pinned_target_names(configuration))))


def read_targets(path: Path | None = None, *, selected: str = "", target_name: str = "",
                 purpose: RegistryRead = RegistryRead.REQUIRE_SETTINGS_FILES,
                 configuration: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT
                 ) -> tuple[Target, ...]:
    """Read the targets that local and SSH commands can use."""
    return tuple(target for target in read_registered_targets(path, selected=selected, target_name=target_name,
        purpose=purpose, configuration=configuration) if not isinstance(target, ScalerTarget))


def is_gate_guest(target: RegisteredTarget, *, inspect_settings: bool = True) -> bool:
    """Identify the Linux guest protocol from the SSH settings."""
    if not isinstance(target, SshTarget) or target.platform != "linux":
        return False
    if target.settings.name == conf.path("mac_linux").name:
        return True
    if not inspect_settings or not target.settings.is_file():
        return False
    try:
        keys = conf.read(target.settings).keys()
    except (OSError, conf.Unusable):
        return False
    return "ssh.hops" in keys and "guest.user" in keys


def local_gate_target(registry: conf.ConfigRead) -> LocalTarget:
    """Read the local provider for gate placement without checking remote settings files."""
    local = tuple(target for target in read_targets(purpose=RegistryRead.PLACEMENT, configuration=registry)
                  if isinstance(target, LocalTarget))
    if len(local) != 1:
        names = ", ".join(target.name for target in local) or "none"
        raise ConfigError(f"The live .claude checkout needs one local target. The registry lists: {names}")
    return local[0]


def local_target() -> LocalTarget:
    """Return the one local target: the home machine, which runs the build queue."""
    local = tuple(target for target in read_targets() if isinstance(target, LocalTarget))
    if len(local) != 1:
        raise ConfigError(f"targets: expected one local target, found {len(local)}")
    return local[0]


def read_registered_targets(path: Path | None = None, *, selected: str = "", target_name: str = "",
                            purpose: RegistryRead = RegistryRead.REQUIRE_SETTINGS_FILES,
                            configuration: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT
                            ) -> tuple[RegisteredTarget, ...]:
    """Read the local, SSH, and scaler entries in the target registry."""
    if selected and target_name and selected != target_name:
        raise ConfigError("expected one selected target")
    selected = selected or target_name
    if isinstance(configuration, conf.UseConfiguredValue):
        configuration = read_registry(path)
    names = _registry_value(configuration, "targets", _target_names, purpose)
    pinned = bool(selected and selected not in names and selected in pinned_target_names(configuration))
    targets: list[RegisteredTarget] = []
    for name in (selected,) if pinned else names:
        if selected and name != selected:
            continue
        try:
            if name == "cargo-aws" and not selected and not target_enabled(configuration, name):
                continue
            target = _read_target(configuration, name, purpose)
            if not (pinned and isinstance(target, ScalerTarget)):
                targets.append(target)
        except ConfigError:
            if selected or purpose is not RegistryRead.PLACEMENT:
                raise
    return tuple(targets)


def registered_gate_guest(registry: conf.ConfigRead, name: str, repository: str) -> bool:
    """Check whether the selected registration uses the guest protocol."""
    try:
        # A lane-only configuration uses the repository registrations.
        if lane_key_is_missing(registry, "targets"):
            registry = read_registry(SCRIPTS.parent / "config" / "build_targets.conf")
        targets = read_registered_targets(selected=name, purpose=RegistryRead.PLACEMENT, configuration=registry)
        # Only Claude lanes read custom guest settings.
        return any(is_gate_guest(target, inspect_settings=lane_repository_name(repository) == "claude_commands")
                   for target in targets)
    except (OSError, ConfigError):
        return False


def configured_ssh_target(target: str) -> SshTarget:
    """Resolve one SSH target before access to its coordination state."""
    for configured in read_targets(selected=target, purpose=RegistryRead.PLACEMENT):
        if configured.name == target and isinstance(configured, SshTarget):
            require_target_name(target)
            if is_box_target(target) and not configured.settings.is_file():
                raise ConfigError(f"settings.{target}: settings file does not exist: {configured.settings}")
            return configured
    raise ConfigError(f"unknown SSH target: {target}")


def read_execution_transport(target: SshTarget, *,
                             configuration: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT
                             ) -> ExecutionTransport:
    """Select the transport before reading connection settings."""
    def transport_kind(value: str) -> str:
        if value == "ssh":
            return value
        if value == "hana-gpu" and target.platform == "linux" and is_box_target(target.name):
            return value
        raise ValueError("expected ssh or the Linux hana-gpu target")

    settings = conf.read(target.settings) if isinstance(configuration, conf.UseConfiguredValue) else configuration
    transport = settings.value("execution_transport", transport_kind, default="ssh",
                               recover_invalid=not is_box_target(target.name))
    if transport == "hana-gpu":
        if target.name == "cargo-aws":
            return CargoNextestTransport(target.settings, target.name)
        return HanaGpuNextestTransport(target.settings, target.name)
    return SshCommandTransport(target.settings)


def configured_hold_target(given: str | None) -> Target:
    """Select a configured machine that has a build queue."""
    configuration = conf.read_or_repository("build_targets")
    selected = given if given is not None else configuration.text("default_target")
    targets = read_targets(configuration=configuration)
    for target in targets:
        if target.name == selected:
            return target
    raise ConfigError(f"unknown hold target {selected}; valid targets: {', '.join(target.name for target in targets)}")
