"""Build complete runtime copies and Python tools inside test fixtures."""

import ast
from dataclasses import dataclass
from functools import cache
import importlib.util
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys

from scripts.lib.helper_tree_test_support import runtime_files as runtime_files
from scripts.lib.python_startup.sitecustomize import TEST_STARTUP_FILES, TEST_RUNNER_FILES, startup_pythonpath


SOURCE = Path(__file__).resolve().parents[2]
WITHOUT_GATE_ANCESTRY = """import sys
startup = sys.modules["_devtools_python_startup"]
startup.runtime_test_proof._descends_from_gate_module = lambda: False
"""
# Model a launch outside a gate and outside an existing direct test scope.
STANDALONE_TEST_STARTUP = WITHOUT_GATE_ANCESTRY + """
startup.runtime_test_proof._direct_test_scope_enforces_deadline = lambda unit: False
"""


def copy_with_bytecode(source: Path, destination: Path) -> None:
    """Copy a source file and its cached Python bytecode when present."""
    if source.is_symlink() and source.is_dir():
        destination.symlink_to(source.readlink(), target_is_directory=True)
        return
    _ = shutil.copy2(source, destination)
    if source.suffix == ".py":
        bytecode = Path(importlib.util.cache_from_source(str(source)))
        if bytecode.exists():
            target = Path(importlib.util.cache_from_source(str(destination)))
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = shutil.copy2(bytecode, target)


@dataclass(frozen=True, slots=True)
class RuntimeEntry:
    """Describe one runtime file with the source facts that each copy reuses."""

    relative: str
    parent: str
    config: bool
    conf: bool
    python: bool
    folder_link: bool


@cache
def runtime_entries() -> tuple[RuntimeEntry, ...]:
    """Read the source facts of the runtime files once for each process."""
    entries: list[RuntimeEntry] = []
    for relative in runtime_files():
        source = SOURCE / relative
        config = relative.parts[0] == "config"
        entries.append(RuntimeEntry(str(relative), str(relative.parent), config, config and relative.suffix == ".conf",
                                    relative.suffix == ".py", source.is_symlink() and source.is_dir()))
    return tuple(entries)


def make_folders(folder: str, made: set[str], new: set[str]) -> None:
    """Make a folder and its parents, and record each folder that this call made."""
    if folder in made:
        return
    if not os.path.isdir(folder):
        make_folders(os.path.dirname(folder), made, new)
        os.mkdir(folder)
        new.add(folder)
    made.add(folder)


def copy_file(source: str, destination: str) -> None:
    """Copy file data and status, the same result as shutil.copy2 to a new path."""
    with open(source, "rb") as reader, open(destination, "wb") as writer:
        _ = writer.write(reader.read())
    shutil.copystat(source, destination)


def copy_runtime(checkout: Path, *, configuration: bool = True) -> None:
    """Copy missing runtime files and keep the fixture's existing tools."""
    from scripts.lint.memory_test_support import copy_config_file_fixture

    root = os.fspath(checkout)
    source_root = os.fspath(SOURCE)
    made: set[str] = set()
    # A folder that this call made holds only files that this call copied.
    new: set[str] = set()
    for entry in runtime_entries():
        if not configuration and entry.config:
            continue
        destination = os.path.join(root, entry.relative)
        parent = os.path.join(root, entry.parent)
        if parent not in new and os.path.exists(destination):
            continue
        make_folders(parent, made, new)
        source = os.path.join(source_root, entry.relative)
        if entry.conf:
            _ = copy_config_file_fixture(Path(source), Path(destination))
        elif entry.folder_link:
            os.symlink(os.readlink(source), destination, target_is_directory=True)
        else:
            copy_file(source, destination)
            if entry.python:
                bytecode = importlib.util.cache_from_source(source)
                if os.path.exists(bytecode):
                    target = importlib.util.cache_from_source(destination)
                    make_folders(os.path.dirname(target), made, new)
                    copy_file(bytecode, target)


def copy_startup(checkout: Path) -> None:
    """Install the shared startup files in a temporary checkout."""
    for relative in TEST_STARTUP_FILES:
        destination = checkout / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink():
            destination.unlink()
        copy_with_bytecode(SOURCE / relative, destination)


def copy_test_runner(checkout: Path) -> None:
    """Install the test runner and its dependencies in a temporary checkout."""
    for relative in TEST_RUNNER_FILES:
        destination = checkout / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink():
            destination.unlink()
        copy_with_bytecode(SOURCE / relative, destination)


def python_tool_source(source: str) -> str:
    """Use the shared checkout rule before a generated tool imports scripts."""
    startup = SOURCE / "scripts/lib/python_startup/sitecustomize.py"
    # The import loader reads the cached bytecode; runpy.run_path compiles the whole startup source each run.
    bootstrap = ("import importlib.util, sys\n"
                 + f"_startup_spec = importlib.util.spec_from_file_location('<run_path>', {str(startup)!r})\n"
                 + "_startup = importlib.util.module_from_spec(_startup_spec)\n"
                 + "sys.modules['<run_path>'] = _startup\n"
                 + "try:\n"
                 + "    _startup_spec.loader.exec_module(_startup)\n"
                 + "finally:\n"
                 + "    del sys.modules['<run_path>']\n"
                 + "_startup.select_checkout(sys.argv)\n")
    syntax = ast.parse(source)
    position = 0
    for statement in syntax.body:
        if ((isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
             and isinstance(statement.value.value, str) and position == 0)
                or (isinstance(statement, ast.ImportFrom) and statement.module == "__future__")):
            position = statement.end_lineno or statement.lineno
        else:
            break
    lines = source.splitlines(keepends=True)
    lines.insert(position, bootstrap)
    return f"#!{sys.executable}\n" + "".join(lines)


def write_python_tool(path: Path, source: str) -> None:
    """Write a Python fixture tool with the shared startup rule."""
    _ = path.write_text(python_tool_source(source), encoding="utf-8")
    path.chmod(0o755)


def write_stdlib_tool(path: Path, source: str) -> None:
    """Write a fixture tool that imports only the standard library, so it skips the startup rule."""
    _ = path.write_text(f"#!{sys.executable} -IS\n" + source, encoding="utf-8")
    path.chmod(0o755)


def fixture_shim_source() -> str:
    """Preserve native arguments without an interpreter discovery probe."""
    startup = SOURCE / "scripts/lib/python_startup"
    return ("#!/bin/sh\nfixture_python=" + shlex.quote(sys.executable) + "\n"
            + "export PYTHONPATH=" + shlex.quote(str(startup)) + '\"${PYTHONPATH+:$PYTHONPATH}\"\n'
            + 'exec "${CLAUDE_PYTHON:-${TEST_REAL_PYTHON:-$fixture_python}}" "$@"\n')


def restore_startup_environment() -> None:
    """Keep startup active when a fixture interpreter replaces itself."""
    os.environ["PYTHONPATH"] = startup_pythonpath(os.environ.get("PYTHONPATH", ""))


def direct_test_fixture_environment(root: Path, *, seconds: int | None = None) -> dict[str, str]:
    """Give the direct test a private folder and an explicit limit."""
    from scripts.lib.testing_folders import RUN_FOLDER_ENV
    from scripts.lint.memory_test_support import write_config_fixture

    config = root / "config"
    _ = write_config_fixture(config / "build_folders.conf",
                             f"roots.build={root / 'build'}\nroots.build.natedev={root / 'build'}\n")
    if seconds is not None:
        _ = write_config_fixture(config / "test_times.conf",
                                 f"# whole: 1..\ndirect_test.time_limit_seconds={seconds}\n")
    environment = {**os.environ, "TMPDIR": str(root), "CONF_DIR": str(config),
                   "XDG_CACHE_HOME": str(root / "cache"), "CLAUDE_PYTHON": sys.executable}
    for name in ("GATE_PARENT_PID", "DEVTOOLS_GATE_PARENT_SOURCE_FD",
                 "TEST_TIMES_OUT", RUN_FOLDER_ENV):
        _ = environment.pop(name, None)
    return environment


def without_user_test_manager(root: Path, environment: dict[str, str]) -> dict[str, str]:
    """Give the child a user bus address that has no listener."""
    return {**environment, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={root / 'absent-bus'}",
            "XDG_RUNTIME_DIR": str(root / "absent-runtime")}


def run_gate_test_fixture(case: Path, arguments: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run a fixture through the same launcher as a gate module."""
    from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
    from scripts.production import gate

    log = case.parent / "gate.log"
    job = gate.start_gate_job("lib", case, arguments, SOURCE, environment, log)
    try:
        status = job.process.wait(timeout=TEST_HANG_GUARD_SECS)
    finally:
        gate.kill_job_group(job)
        job.output.close()
    return subprocess.CompletedProcess(arguments, status, log.read_text(), "")
