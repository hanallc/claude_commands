"""Private memory readings for tests that use the admission gate."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from enum import Enum
import os
import re
import shutil
import tempfile
import time
from functools import cache, lru_cache
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

from scripts.build_hold.override_guard import require_checkout
from scripts.lib import build_folders, conf, conf_fixture, conf_reads
from scripts.lib.atomic_file import atomic_sample
from scripts.lib.git_test_support import NO_DETACHED_MAINTENANCE
from scripts.lib.helper_tree_test_support import FIXTURE_OWNER

def require_prefix_before_legacy(*paths: Path) -> None:
    """Prove the prefix is held when the caller takes a legacy lock."""
    for path in paths:
        names = build_folders.path_change_names((path,))
        if not names:
            raise AssertionError(f"{path}: the fixture has no managed prefix")
        with build_folders.independent_publications():
            try:
                with build_folders.hold_publication_names(names):
                    pass
            except build_folders.PublicationNameHeld:
                continue
        raise AssertionError(f"{path}: the prefix must precede the legacy lock")

if TYPE_CHECKING:
    from scripts.build_queue.admission_records import AdmissionPolicy, MemoryConfig

require_checkout(Path(__file__))


ADMISSION_CONFIG_FIXTURE = Path(__file__).with_name("fixtures") / "build_admission.conf"


@cache
def admission_configuration_fixture() -> MemoryConfig:
    """Read the explicit fixture settings without using the committed template."""
    from unittest.mock import patch

    from scripts.build_queue.admission_records import read_memory_config
    from scripts.build_targets.exempt_test_support import exempt_staff

    with patch.dict(os.environ, {"CONF_DIR": str(ADMISSION_CONFIG_FIXTURE.parent)}), exempt_staff():
        return read_memory_config(report=False)


def admission_policy_fixture() -> AdmissionPolicy:
    return admission_configuration_fixture().policy


# The committed configuration folder; each fixture copy reads its templates here.
_CONFIG_ROOT = Path(__file__).resolve().parents[2] / "config"
_ROLE_CONFIG_FIXTURES = Path(conf_fixture.__file__).with_name("fixtures") / "role_migration" / "migrated"
_ROLE_CONFIG_NAMES = frozenset(("models.conf", "cli.conf"))


def _template(name: str) -> Path:
    if name == ADMISSION_CONFIG_FIXTURE.name:
        return ADMISSION_CONFIG_FIXTURE
    if name in _ROLE_CONFIG_NAMES:
        return _ROLE_CONFIG_FIXTURES / f"{name}.fixture"
    return _CONFIG_ROOT / name


# Every SSH route reads these build target registry keys: the unreachable wait, and for an rsync copy
# the stall limit. 45 seconds gives an SSH keepalive count of 3.
UNREACHABLE_WAIT_FIXTURE_SECONDS = 45
UNREACHABLE_WAIT_LINES = f"# whole: 1..86400\nunreachable_wait_seconds={UNREACHABLE_WAIT_FIXTURE_SECONDS}\n"


def stall_timeout_lines(seconds: int = 120) -> str:
    """The copy stall key of a fixture build_targets.conf, with its limit line."""
    return f"# whole: 1..2147483647\nstall_timeout_seconds={seconds}\n"


UNREACHABLE_WAIT_FIXTURE = UNREACHABLE_WAIT_LINES + stall_timeout_lines()


def fixture_config_lines(source: Path, existing: str, overrides: str) -> list[str]:
    text = source.read_text(encoding="utf-8") if source.exists() else ""
    return conf_fixture.config_lines(source.name.removesuffix(".fixture"), text, existing, overrides,
                                     settings=conf.settings, decimal=conf.decimal,
                                     explicit=source == ADMISSION_CONFIG_FIXTURE)


def shifted_config_lines(source: str) -> tuple[str, ...]:
    return conf_fixture.shifted_config_lines(source, conf.settings, conf.decimal)


def write_config_fixture(path: Path, overrides: str = "", *, template: str | None = None) -> int:
    """Write the merged configuration to the private fixture path."""
    source = _template(f"{template}.conf" if template else path.name)
    existing = path.read_text() if path.exists() else ""
    lines = fixture_config_lines(source, existing, overrides)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines) + "\n"
    # A fixture service can read the file at any time, so a reader sees the old file or the new one.
    atomic_sample(path, text)
    return len(text)


@contextmanager
def mac_on_configuration(overrides: str = "") -> Generator[Path]:
    """Use a private copy of the configuration folder with the Mac target on and the given settings."""
    # The live switch changes when the Mac is away, so a test that needs the Mac sets its own switch.
    with tempfile.TemporaryDirectory() as directory:
        folder = Path(directory)
        _ = shutil.copytree(conf.directory(), folder, dirs_exist_ok=True)
        _ = write_config_fixture(folder / "build_targets.conf", "enabled.mac=on\n" + overrides)
        with mock.patch.dict(os.environ, {"CONF_DIR": str(folder)}):
            yield folder


def write_main_checkout_fixture(directory: Path, word: str, checkout: Path) -> None:
    """Add a main checkout to a private configuration folder."""
    _ = write_config_fixture(directory / "build_folders.conf", conf_fixture.main_checkout_setting(word, checkout))


def copy_config_file_fixture(source: Path, destination: Path) -> Path:
    """Copy one config with shifted numbers and pinned words."""
    text = _copied_config_text(source.name.removesuffix(".fixture"), _template_text(source),
                               source == ADMISSION_CONFIG_FIXTURE)
    _ = destination.write_text(text, encoding="utf-8")
    return destination


# A file timestamp moves in coarse ticks, so a file changed this recently can change again with the same state.
# Such a template is read each time; only a settled template keeps its text in the process.
_SETTLED_TEMPLATE_NS = 2_000_000_000
_TEMPLATE_TEXTS: dict[tuple[str, int, int, int, int], str] = {}
_TEMPLATE_NAMES: dict[tuple[str, int, int, int, int], tuple[str, ...]] = {}


def _settled_state(path: Path) -> tuple[str, int, int, int, int] | None:
    """Name a settled file by its state. A new or a recently changed file has no name and is read again."""
    try:
        state = path.stat()
    except OSError:
        return None
    if time.clock_gettime_ns(time.CLOCK_REALTIME) - max(state.st_mtime_ns, state.st_ctime_ns) < _SETTLED_TEMPLATE_NS:
        return None
    return str(path), state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns


def _template_text(source: Path) -> str:
    """Read a template once for each of its settled states: every fixture copies the same templates."""
    key = _settled_state(source)
    if key is not None and (text := _TEMPLATE_TEXTS.get(key)) is not None:
        return text
    try:
        text = source.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    if key is not None:
        _TEMPLATE_TEXTS[key] = text
    return text


def _template_names(folder: Path) -> tuple[str, ...]:
    """List the config templates of a folder once for each of its settled states."""
    key = _settled_state(folder)
    if key is not None and (names := _TEMPLATE_NAMES.get(key)) is not None:
        return names
    names = tuple(sorted({source.name for source in folder.glob("*.conf")} | {ADMISSION_CONFIG_FIXTURE.name}))
    if key is not None:
        _TEMPLATE_NAMES[key] = names
    return names


@lru_cache(maxsize=256)
def _copied_config_text(name: str, text: str, explicit: bool) -> str:
    """Keep each merged copy by its source text: every fixture copies the same templates many times."""
    return "\n".join(conf_fixture.config_lines(name, text, settings=conf.settings, decimal=conf.decimal,
                                              explicit=explicit)) + "\n"


def copy_config_fixture(source: Path, destination: Path) -> Path:
    """Copy the committed configuration folder into a private fixture."""
    def copy_file(original: str, target: str) -> str:
        path = Path(original)
        if path.name.endswith(".conf"):
            fixture = _template(path.name) if path.parent == _CONFIG_ROOT and path.name in _ROLE_CONFIG_NAMES else path
            return str(copy_config_file_fixture(fixture, Path(target)))
        return shutil.copy2(original, target)

    return shutil.copytree(source, destination, copy_function=copy_file)


def write_config_fault(path: Path, source: str) -> int:
    """Keep revision limits when a test supplies a partial or damaged config."""
    template = _template(path.name)
    limits: dict[str, str] = {}
    previous = ""
    for line in template.read_text().splitlines():
        key, separator, _ = line.partition("=")
        if separator:
            limits[key.strip()] = previous if previous.startswith(("# whole:", "# range:", "# one of:")) else ""
        previous = line.strip()
    lines: list[str] = []
    for line in source.splitlines():
        key = line.partition("=")[0].strip()
        if limit := limits.get(key):
            lines.append(limit)
        lines.append(line)
    return path.write_text("\n".join(lines) + "\n")


class ConfigFixtureRefused(ValueError):
    """The configuration folder is not a private folder that only the test owns."""


def commit_config_fixture(path: Path) -> None:
    """Give the private configuration a known-good git revision for fault tests.

    The folder must be under the temporary root and outside every other git repository.
    No caller GIT_* variable reaches git, so the commit can go only to the folder's own repository.
    """
    import subprocess
    from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

    folder = path.parent.resolve()
    temporary_root = Path(tempfile.gettempdir()).resolve()
    if folder == temporary_root or not folder.is_relative_to(temporary_root):
        raise ConfigFixtureRefused(f"{folder} is not a private folder under {temporary_root}")
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    environment |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **NO_DETACHED_MAINTENANCE}
    enclosing = subprocess.run(["git", "-C", str(folder), "rev-parse", "--show-toplevel"], capture_output=True,
                               text=True, env=environment, timeout=TEST_HANG_GUARD_SECS)
    if enclosing.returncode == 0 and Path(enclosing.stdout.strip()).resolve() != folder:
        raise ConfigFixtureRefused(f"{folder} is inside the git repository {enclosing.stdout.strip()}")
    environment |= {"GIT_DIR": str(folder / ".git"), "GIT_WORK_TREE": str(folder)}
    for arguments in (("init", "-q"), ("config", "user.name", "Config fixture"),
                      ("config", "user.email", "fixture@example.invalid"),
                      ("add", path.name), ("commit", "-qm", "known good configuration")):
        _ = subprocess.run(["git", "-C", str(folder), *arguments], check=True,
                           capture_output=True, env=environment, timeout=TEST_HANG_GUARD_SECS)


class FixtureConfigValues(Enum):
    """Choose shifted or exact template values before build root isolation."""

    SHIFTED = "shift inherited values"
    EXACT = "copy committed bytes"


_BUILD_ROOT_ASSIGNMENT = re.compile(r"^([ \t]*roots\.build(?:\.[^=\s]+)?[ \t]*=)")


def write_private_build_roots(path: Path, build_root: Path, *, hosts: tuple[str, ...] = ()) -> None:
    """Set the default build root and all host overrides in a fixture file."""
    if path.is_symlink():
        raise ConfigFixtureRefused(f"{path} is a symbolic link")
    source = path.read_text(encoding="utf-8")
    lines: list[str] = []
    for line in source.splitlines(keepends=True):
        if match := _BUILD_ROOT_ASSIGNMENT.match(line):
            if lines and lines[-1].lstrip().startswith(conf_fixture.LIMIT_PREFIXES):
                _ = lines.pop()
                if lines and lines[-1].startswith(conf_reads.SHIFT_MARK):
                    _ = lines.pop()
                lines.append("\n")
            ending = "\n" if line.endswith("\n") else ""
            line = f"{match[1]}{build_root}{ending}"
        lines.append(line)
    updated = "".join(lines)
    existing = conf.settings(updated)
    keys = ("roots.build", *(f"roots.build.{host}" for host in hosts))
    missing = [f"{key}={build_root}" for key in keys if key not in existing]
    if missing:
        separator = "\n\n" if lines and lines[-1].lstrip().startswith(conf_fixture.LIMIT_PREFIXES) else "\n"
        updated = updated.rstrip("\n") + separator + "\n".join(missing) + "\n"
    if updated != source:
        # A fixture reader sees the old or the new file; a disposable fixture needs no fsync.
        atomic_sample(path, updated)


def _has_private_build_roots(path: Path, owner: Path) -> bool:
    """Check that each build root resolves below the fixture directory."""
    if path.is_symlink():
        raise ConfigFixtureRefused(f"{path} is a symbolic link")
    settings = conf.settings(path.read_text(encoding="utf-8"))
    if "roots.build" not in settings:
        return False
    for key, setting in settings.items():
        if key != "roots.build" and not key.startswith("roots.build."):
            continue
        root = Path(setting.value)
        if not root.is_absolute() or setting.limit.startswith(conf_fixture.LIMIT_PREFIXES):
            return False
        resolved = root.resolve()
        if resolved == owner or not resolved.is_relative_to(owner):
            return False
    return True


def _private_fixture_directory(folder: Path) -> Path:
    """Find the private temporary directory that contains the configuration."""
    temporary_roots = {Path(path).resolve() for path in (tempfile.gettempdir(), "/tmp", "/var/tmp", "/dev/shm")}
    # A test-run parent on the build disk holds private test folders as a temporary root does.
    temporary_roots.update(parent for parent in folder.parents
                           if parent.name in (build_folders.TEST_RUNS_NAME, build_folders.GATE_TEST_RUNS_NAME))
    for parent in (folder, *folder.parents):
        if not any(parent != base and parent.is_relative_to(base) for base in temporary_roots):
            break
        try:
            metadata = parent.stat()
        except FileNotFoundError:
            continue
        if parent.is_dir() and metadata.st_uid == os.geteuid() and not metadata.st_mode & 0o077:
            return parent
    raise ConfigFixtureRefused(f"{folder} is outside a private temporary fixture")


def config_environment(root: Path, *, values: FixtureConfigValues = FixtureConfigValues.SHIFTED) -> dict[str, str]:
    """Give subprocess fixtures a configuration folder with the requested values."""
    folder = root.resolve()
    owner = _private_fixture_directory(folder)
    made = False
    for name in _template_names(_template("build_targets.conf").parent):
        # Each fixture call checks every template, so the check uses plain strings.
        if not os.path.lexists(path := os.path.join(folder, name)):
            destination = Path(path)
            if not made:
                folder.mkdir(parents=True, exist_ok=True)
                made = True
            if values is FixtureConfigValues.EXACT:
                _ = shutil.copyfile(_template(name), destination)
            else:
                _ = copy_config_file_fixture(_template(name), destination)
            if name == "folder_model.conf":
                _ = destination.write_text(private_folder_model(destination.read_text(encoding="utf-8")), encoding="utf-8")
        if name == "build_folders.conf" and not _has_private_build_roots(Path(path), owner):
            default_root = folder / "build"
            resolved = default_root.resolve()
            if not resolved.is_relative_to(owner) or resolved == owner:
                raise ConfigFixtureRefused(f"{default_root} resolves outside the fixture")
            write_private_build_roots(Path(path), default_root)
    # An empty pin clears the caller's pin when this overlay updates an environment.
    return {"CONF_DIR": str(folder), "MODELS_CONFIG_FILE": ""}


def private_folder_model(text: str) -> str:
    """Set each area of the folder model to none, so that a fixture never reads the live disk."""
    kept = "".join(line for line in text.splitlines(keepends=True) if not line.startswith("areas."))
    return kept + "".join(f"areas.{area}=none\n" for area in ("home", "root", "build"))


def memory_gate_shell_environment() -> dict[str, str]:
    """Keep the parent reservation out of a memory gate fixture shell."""
    return {name: value for name, value in os.environ.items() if name != "BUILDLOG_RESERVED_STEP"}


def gate_isolation_environment(root: Path) -> dict[str, str]:
    """Keep a gate subprocess outside the caller's holds and session records."""
    return {
        **config_environment(root),
        **private_ci_environment(root),
        "BUILD_HOLD_DIR": str(root / "holders"),
        "BUILD_HOLD_RELEASE_DIR": str(root / "release"),
        "STAFF_FILE": str(root / "staff.json"),
        "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "",
        "BUILDLOG_HOLD_WAIT_FILE": "", "BUILDLOG_HOLD_WAITER_FILE": "",
        # The fixture names its own owner and drops the caller's, so a test never reads the owner around it.
        "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "", "BUILDLOG_OWNER_STAFF_ID": "",
        "CLAUDE_SESSION_NAME": FIXTURE_OWNER,
    }


def private_ci_environment(root: Path) -> dict[str, str]:
    """Keep CI slice readings inside the private fixture."""
    ci = root / "ci.slice"
    ci.mkdir(exist_ok=True)
    for name, value in (("memory.current", "0"), ("memory.stat", "anon 0\nshmem 0\ninactive_file 0\n"), ("memory.max", str(40 * 1024**3)),
                        ("memory.swap.current", "0"), ("cgroup.procs", "")):
        path = ci / name
        if not path.exists():
            _ = path.write_text(value)
    return {"BUILDLOG_CI_CGROUP": str(ci)}


def write_pressure_reading(path: Path, *, full_avg10: float = 0.0, some_avg10: float = 0.0) -> None:
    """Write both pressure classes for the real admission reader."""
    _ = path.write_text(
        f"some avg10={some_avg10} avg60=0.00 avg300=0.00 total=0\n"
        + f"full avg10={full_avg10} avg60=0.00 avg300=0.00 total=0\n"
    )


def fake_memory_readings(root: Path, *, available_kib: int = 67108864,
                         total_kib: int = 67108864, full_avg10: float = 0.0,
                         swap_total_kib: int = 0, swap_free_kib: int = 0, some_avg10: float = 0.0) -> dict[str, str]:
    meminfo = root / "meminfo"
    pressure = root / "pressure"
    vmstat = root / "vmstat"
    _ = vmstat.write_text("pswpin 0\n")
    _ = meminfo.write_text(f"MemTotal: {total_kib} kB\nMemAvailable: {available_kib} kB\n"
                          + f"SwapTotal: {swap_total_kib} kB\nSwapFree: {swap_free_kib} kB\n")
    write_pressure_reading(pressure, full_avg10=full_avg10, some_avg10=some_avg10)
    return {
        **config_environment(root),
        **private_ci_environment(root),
        "BUILDLOG_MEMINFO": str(meminfo),
        "BUILDLOG_VMSTAT": str(vmstat),
        "BUILDLOG_BUILDS_CGROUP": str(root / "builds.slice"),
        "BUILDLOG_MEMORY_PRESSURE": str(pressure),
        "BUILDLOG_LIVE_MEMORY_TRIPWIRE": os.environ.get("BUILDLOG_LIVE_MEMORY_TRIPWIRE",
                                                         str(root / "live-memory-reads.jsonl")),
    }
