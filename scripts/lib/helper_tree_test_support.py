"""Copy selected helper folders into a private fixture home."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
import importlib.util
from itertools import takewhile
from pathlib import Path
import os
import re
import shutil
import sys
from time import perf_counter
from typing import NamedTuple
import unittest

from scripts.lib import testing_folders

SOURCE = Path(__file__).resolve().parents[2]
COPY_HELPERS = (
    "scripts/lib", "scripts/buildlog", "scripts/copies", "scripts/mac_test", "scripts/message",
    "scripts/production", "scripts/agents", "scripts/direct", "scripts/hooks", "scripts/lint", "scripts/herdr",
    "scripts/build_hold", "scripts/build_queue", "scripts/build_targets", "scripts/test_times", "scripts/aws_target",
    "scripts/worktree", "scripts/alerts", "scripts/berth",
)
VERIFY_HELPERS = (*COPY_HELPERS, "scripts/whoami", "scripts/notify")
VERIFY_TEST_ENVIRONMENT = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "TZ", "TMPDIR", "TERM",
    # Keep the test runner's Python process settings in fixture subprocesses.
    "PYTHON_CPU_COUNT", "PYTHONDONTWRITEBYTECODE",
})
# Every fixture says who started its queue requests, so the queue never refuses a test run.
FIXTURE_OWNER = "test fixture"


def verify_test_environment() -> dict[str, str]:
    """Read the allowed caller settings, set the fixture locale, and name the fixture owner."""
    environment = {name: value for name, value in os.environ.items() if name in VERIFY_TEST_ENVIRONMENT}
    # A verify pin publishes its folder, so the fixture keeps this test run's marker.
    environment.update(testing_folders.run_environment())
    environment["LANG"] = environment["LC_ALL"] = "C"
    environment["CLAUDE_SESSION_NAME"] = FIXTURE_OWNER
    return environment


class CopyTime(NamedTuple):
    seconds: float
    files: int
    bytes: int


COPY_TIMES: list[CopyTime] = []


@cache
def runtime_files() -> tuple[Path, ...]:
    """List runtime files and the test modules that fixture copies need."""
    helpers = {"test_config_form.py", "test_hang_guard.py", "test_models_registry.py", "test_support.py", "test_phase.py"}
    listed: list[Path] = []
    for folder in ("scripts", "config"):
        found: list[str] = []
        # os.walk enters no folder link; it lists each link as a folder, as the catalog needs.
        for directory, folders, names in os.walk(SOURCE / folder):
            folders[:] = [name for name in folders if name != "__pycache__"]
            found.extend(link for name in folders if os.path.islink(link := os.path.join(directory, name)))
            found.extend(path for name in names
                         if (not name.endswith(".py") or not name.startswith("test_") or name in helpers)
                         and os.path.isfile(path := os.path.join(directory, name)))
        listed.extend(path.relative_to(SOURCE) for path in sorted(map(Path, found)))
    return tuple(listed)


@cache
def helper_files(folders: tuple[str, ...]) -> tuple[Path, ...]:
    """Use the shared runtime catalog for the selected folders."""
    # A text match of the first parts gives the result of Path.is_relative_to at a small part of its cost.
    selected = tuple(Path(name).parts for name in ("scripts/lib", *folders))
    return tuple(relative for relative in runtime_files()
                 if any(relative.parts[:len(folder)] == folder for folder in selected))


IMPORT = re.compile(r"^[ \t]*(?:from[ \t]+([\w.]+)[ \t]+import[ \t]*(\([^)]*\)|.*)|import[ \t]+(.*))", re.MULTILINE)


@cache
def with_imports(programs: frozenset[Path], files: tuple[Path, ...]) -> frozenset[Path]:
    """Add each file that the programs import, also inside a function."""
    # The text match reads the largest program tree in a tenth of a second; ast.parse needs seconds in each test process.
    modules: dict[str, list[Path]] = {}
    for path in files:
        if path.suffix == ".py":
            module = path.parent if path.name == "__init__.py" else path.with_suffix("")
            names = {".".join(module.parts)} | {module.name}.difference(sys.stdlib_module_names)
            for name in names:
                modules.setdefault(name, []).append(path)
    found: set[Path] = set()
    pending = list(programs)
    while pending:
        path = pending.pop()
        if path in found:
            continue
        found.add(path)
        if path.suffix != ".py":
            continue
        # An import of a module also runs the __init__.py of its package.
        pending.extend(modules.get(".".join(path.parent.parts), ()))
        for match in IMPORT.finditer((SOURCE / path).read_text(encoding="utf-8")):
            package: str | None = match.group(1)
            words: list[str] = re.findall(r"[\w.]+", match.group(2) or match.group(3) or "")
            imported = words if package is None else [package, *(f"{package}.{word}" for word in words)]
            for name in imported:
                # A relative import finds its module by the plain name.
                pending.extend(modules.get(name.lstrip("."), ()))
    return frozenset(found)


# A program that reads a file here gives it a new access time. The mount of a build folder can keep the old time.
TRAP_ROOT = Path("/dev/shm")


@dataclass(frozen=True)
class LeftOutFiles:
    """Put a link to a trap at each helper file that a fixture does not copy.

    The list names the programs that the tests start by path or by module name. The fixture also copies what they import.
    A test that reads or runs a file that is not copied fails with the name of the file, also when the program under
    test accepts the error.
    """
    list_file: Path
    traps: Path

    def install(self, installed: Path, files: tuple[Path, ...]) -> tuple[Path, ...]:
        """Link the files that the listed programs do not import. Return the files to copy."""
        named = frozenset(map(Path, self.list_file.read_text(encoding="utf-8").splitlines()))
        if absent := named.difference(files):
            raise ValueError(f"{self.list_file} names files that do not exist: {sorted(map(str, absent))}")
        used = with_imports(named, files)
        copied: list[Path] = []
        for relative in files:
            if relative in used or (SOURCE / relative).is_symlink():
                copied.append(relative)
                continue
            trap = self.traps / relative
            trap.parent.mkdir(parents=True, exist_ok=True)
            message = f"The fixture leaves out {relative}"
            # Python keeps no bytecode of a file with a syntax error, so each import reads the trap.
            _ = trap.write_text(message + "\n" if relative.suffix == ".py" else f"echo '{message}' >&2\nexit 1\n", encoding="utf-8")
            trap.chmod(0o555)
            os.utime(trap, (0, 0))
            link = installed / relative
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(trap)
        return tuple(copied)

    def watch(self, case: unittest.TestCase) -> None:
        """Fail the case at its end when a left-out file was used."""
        case.addCleanup(self._check, case.fail)

    def _check(self, fail: Callable[[str], object]) -> None:
        used: list[str] = []
        for folder, _, names in os.walk(self.traps):
            for name in names:
                trap = os.path.join(folder, name)
                if os.stat(trap).st_atime:
                    os.utime(trap, (0, 0))
                    used.append(os.path.relpath(trap, self.traps))
        if used:
            _ = fail("\n".join((f"The test uses files that its fixture leaves out. Add each program to {self.list_file}:",
                                *sorted(used))))


@cache
def verify_bytecode_files() -> dict[Path, list[str]]:
    """Group the gate's compiled helpers once for all private homes."""
    files: dict[Path, list[str]] = {}
    for relative in helper_files(VERIFY_HELPERS):
        if relative.suffix != ".py":
            continue
        folder = relative.parent / "__pycache__"
        names = files.setdefault(folder, [])
        name = Path(importlib.util.cache_from_source(relative.name)).name
        if (SOURCE / folder / name).is_file():
            names.append(name)
    return files


def link_verify_bytecode(home: Path) -> None:
    """Keep cache folders private so a child can replace a link without changing the checkout."""
    for folder, names in verify_bytecode_files().items():
        destination = home / ".claude" / folder
        destination.mkdir()
        for name in names:
            (destination / name).symlink_to(SOURCE / folder / name)


def copy_helpers(home: Path, *folders: str, left_out: LeftOutFiles | None = None) -> Path:
    """Copy helper folders without replacing the fixture's existing stubs."""
    began = perf_counter()
    installed = home / ".claude"
    installed.mkdir(parents=True, exist_ok=True)
    count = size = 0
    files = helper_files(tuple(folders))
    selected_files = frozenset(files)
    if left_out is not None:
        files = left_out.install(installed, files)
    # A folder that mkdir made or found real stays real: the copy adds links only where no path exists.
    real_folders: set[Path] = set()
    for relative in files:
        destination = installed / relative
        if destination.is_symlink():
            target = Path(os.readlink(destination))
            if target.is_absolute() or not destination.resolve().is_relative_to(installed):
                raise ValueError(f"The fixture helper path leaves the copied tree: {destination}")
            continue
        for parent in destination.parents:
            if parent == home or parent in real_folders:
                break
            if parent.is_symlink():
                raise ValueError(f"The fixture helper path is a link: {parent}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        real_folders.update(takewhile(lambda parent: parent != home, destination.parents))
        if not destination.exists():
            source = SOURCE / relative
            if not source.is_symlink():
                _ = shutil.copy2(source, destination)
            elif (resolved := source.resolve()).is_dir():
                target = Path(os.readlink(source))
                if (target.is_absolute() or not resolved.is_relative_to(SOURCE)
                        or not any(member.is_relative_to(resolved.relative_to(SOURCE)) for member in selected_files)):
                    raise ValueError(f"The fixture helper directory has no private copy: {source}")
                copied_directory = installed / resolved.relative_to(SOURCE)
                destination.symlink_to(os.path.relpath(copied_directory, destination.parent), target_is_directory=True)
            elif (not (target := Path(os.readlink(source))).is_absolute() and resolved.is_relative_to(SOURCE)
                    and resolved.relative_to(SOURCE) in selected_files):
                destination.symlink_to(target)
            else:
                _ = shutil.copy2(source, destination)
            count += 1
            size += destination.lstat().st_size
    COPY_TIMES.append(CopyTime(perf_counter() - began, count, size))
    return installed / "scripts"

