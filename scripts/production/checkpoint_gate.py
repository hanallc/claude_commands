"""Run checkpoint tests and record and deliver after-merge gate results."""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tomllib
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from glob import escape as glob_escape
from itertools import takewhile
from pathlib import Path
from threading import Thread
from typing import Literal, NamedTuple, NotRequired, Protocol, TypedDict, cast, overload

from scripts.aws_target.daily_limit import OUTSIDE_DAILY_LIMIT_FLAG
from scripts.build_queue import placement
from scripts.buildlog.parse import NOT_RESULT, SUMMARY, summary_counts
from scripts.buildlog.parse import PASSED as NEXTEST_PASSED, TEST_LINE as NEXTEST_RESULT
from scripts.copies import copies
from scripts.direct.verify_metadata import CargoMetadata
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.build_steps import (
    GATE_MACHINE_FAILURE_STATUS, GATE_PRELAUNCH_REFUSED_STATUS, GATE_SCRIPTS, GATE_UNSETTLED_LAUNCH_STATUS, OtherCommand,
    command_program, parse_command_program, verify_command,
)
from scripts.lib.cargo_target_config import cargo_home_folder, cargo_workspace_manifest
from scripts.lib.process_failure import failure_detail
from scripts.lib.step_report import report as report
from scripts.message import session_send
from scripts.message.send_result import ConfirmedSendOutcome, SendState, send_outcome
from scripts.production import merge_bisect, production_log, showrunners, staff
from scripts.production.production_doc import ProductionDocument

CHANGED_CRATES_AND_DEPENDENTS = ("changed crates and their dependents",)
TREE_CHANGED_STATUS = 77
MAIN_GATE_ENV = "CLAUDE_MAIN_GATE"
_TEST_RUN_KIND = ContextVar[placement.RunKind]("checkpoint_test_run_kind", default=placement.STANDARD_RUN)


@contextmanager
def merge_test_run() -> Generator[None]:
    """Mark the tests in one merge run."""
    token = _TEST_RUN_KIND.set(placement.MERGE_TEST_RUN)
    try:
        yield
    finally:
        _TEST_RUN_KIND.reset(token)


@contextmanager
def merge_first_run(order: placement.MergeFirst | placement.NotMergeFirst) -> Generator[None]:
    """Give nate's Merge first order to each step that the merge starts (List 408)."""
    if isinstance(order, placement.NotMergeFirst):
        yield
        return
    values = order.environment()
    os.environ.update(values)
    try:
        yield
    finally:
        for name in values:
            _ = os.environ.pop(name, None)


_FAIL_FAST = ContextVar[bool]("checkpoint_fail_fast", default=False)


@contextmanager
def fail_fast_run() -> Generator[None]:
    """End each gate step at its first module that fails again alone (List 2714)."""
    token = _FAIL_FAST.set(True)
    try:
        yield
    finally:
        _FAIL_FAST.reset(token)


def fail_fast_command(command: list[str]) -> list[str]:
    """Add --fail-fast to a gate command in a fail fast run. The step keeps its own command and failure names."""
    return [*command, "--fail-fast"] if _FAIL_FAST.get() and runs_gate(command) else command


class Stop(Exception):
    def __init__(self, step: str, state: str, detail: str, message: str) -> None:
        super().__init__(detail)
        self.step: str = step
        self.state: str = state
        self.detail: str = detail
        self.message: str = message


class OriginUnreachable(Stop):
    """ssh opened no connection to the remote, so the command sent nothing (List 2831)."""

    def __init__(self, step: str, detail: str) -> None:
        super().__init__(step, "failed", detail, "no connection opened, so nothing was sent; run the same command again")


def tool(name: str, fallback: Path, override: str) -> str:
    return os.environ.get(override) or shutil.which(name) or str(fallback)


type PromotionCiPolicy = Literal["cargo-liner", "standard"]


class CiRecord(NamedTuple):
    merges_collected: int
    tip: str
    policy: PromotionCiPolicy = "standard"


class NoCiRecord(NamedTuple):
    pass


class InvalidCiRecord(ValueError):
    pass


def read_ci_record(state_dir: Path) -> CiRecord | NoCiRecord:
    path = state_dir / "ci_points.json"
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoCiRecord()
    if not isinstance(raw, dict):
        raise InvalidCiRecord(f"invalid {path}")
    fields = cast(dict[str, object], raw)
    count, tip = fields.get("count"), fields.get("tip")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0 or not isinstance(tip, str):
        raise InvalidCiRecord(f"invalid {path}")
    policy = fields.get("policy", "standard")
    if policy not in ("standard", "cargo-liner"):
        raise InvalidCiRecord(f"invalid {path}")
    return CiRecord(count, tip, "cargo-liner" if policy == "cargo-liner" else "standard")


def require_promotion_ci(owner: staff.StaffRow, tip: str, policy: PromotionCiPolicy) -> None:
    """Require a collected verdict for the commit that will be published."""
    state_dir = showrunners.session_state_dir(owner.id) / "waiting_state"
    try:
        record = read_ci_record(state_dir)
    except (OSError, ValueError) as error:
        raise Stop("promote", "held", str(error), "collect CI and retry promotion") from error
    if not isinstance(record, CiRecord) or record.policy != policy or record.tip != tip:
        detail = (f"collect cargo-liner CI on the integration tip before promoting {tip}"
                  if policy == "cargo-liner" else f"collect {owner.name} CI on {tip} before promotion")
        raise Stop("promote", "held", detail, "collect CI and retry promotion")


class CheckpointTestStep(NamedTuple):
    label: str
    command: list[str]
    folder: Path


class RedStep(NamedTuple):
    """A red command and the tests or gate modules its output names; empty names mean the whole command."""

    step: CheckpointTestStep
    names: frozenset[str]
    mac_only: bool = False


class RedCheckpointTests(Stop):
    """The unresolved commands that prevent a checkpoint publication."""

    def __init__(self, detail: str, message: str, red: tuple[RedStep, ...]) -> None:
        super().__init__("red", "failed", detail, message)
        self.red: tuple[RedStep, ...] = red


class CargoPackage(NamedTuple):
    folder: Path
    name: str
    has_declared_examples: bool
    has_workspace: bool


class CargoWorkspace(NamedTuple):
    pass


class SelectionError(ValueError):
    pass


class SelectionTreeFault(SelectionError):
    def __init__(self, detail: str, path: Path) -> None:
        super().__init__(detail)
        self.path: Path = path


class SelectionToolFault(SelectionError):
    pass


def read_cargo_package(folder: Path) -> CargoPackage | CargoWorkspace:
    path = folder / "Cargo.toml"
    try:
        manifest = cast(dict[str, object], tomllib.loads(path.read_text(encoding="utf-8")))
    except (tomllib.TOMLDecodeError, UnicodeError, FileNotFoundError, IsADirectoryError) as error:
        raise SelectionTreeFault(f"{path}: {error}", path) from error
    except OSError as error:
        raise SelectionToolFault(str(error)) from error
    if "package" not in manifest:
        if isinstance(manifest.get("workspace"), dict):
            return CargoWorkspace()
        raise SelectionTreeFault(f"{path} has no Cargo package or workspace table", path)
    package = manifest["package"]
    name = cast(dict[str, object], package).get("name") if isinstance(package, dict) else None
    if not isinstance(name, str) or not name:
        raise SelectionTreeFault(f"{path} has no valid Cargo package name", path)
    return CargoPackage(folder, name, "example" in manifest, isinstance(manifest.get("workspace"), dict))


# Cargo prints the cause after the workspace or dependency that referred to it.
_CARGO_MANIFEST_ERROR = re.compile(
    r"(?:failed to (?:parse|read) manifest at|errors in .* manifest) `([^`]+)`|^current: ([^\n]+/Cargo\.toml)$",
    re.MULTILINE,
)


def _cargo_metadata(folder: Path, targets: dict[Path, tuple[tuple[str, Path], ...]]) -> CargoMetadata:
    try:
        result = subprocess.run(["cargo", "metadata", "--no-deps", "--format-version", "1"], cwd=folder,
                                capture_output=True, text=True, check=False)
    except (OSError, UnicodeError) as error:
        raise SelectionToolFault(str(error)) from error
    if result.returncode:
        detail = failure_detail(result)
        paths = [match[1] or match[2] for match in _CARGO_MANIFEST_ERROR.finditer(result.stderr)]
        machine_error = re.search(r"Permission denied|Input/output error|No space left on device", result.stderr)
        if paths and not machine_error:
            raise SelectionTreeFault(detail, folder / paths[-1])
        raise SelectionToolFault(detail)
    try:
        metadata = cast(CargoMetadata, json.loads(result.stdout))
        targets.update({Path(package["manifest_path"]).resolve(): tuple(
            (target["name"], Path(target["src_path"]).resolve())
            for target in package["targets"] if "example" in target["kind"]
        ) for package in metadata["packages"]})
        return metadata
    except (ValueError, KeyError, TypeError) as error:
        raise SelectionToolFault(str(error)) from error


_SOURCE_LINK = re.compile(
    r'(?:#\s*\[\s*path\s*=\s*|\binclude(?:_str|_bytes)?\s*!\s*[(\[{]\s*)(?:r#*)?"([^"]+)"'
)


def _linked_sources(checkout: Path, members: set[Path], changed: set[Path]) -> set[Path]:
    try:
        result = subprocess.run(["git", "grep", "-lzE", r"path[[:space:]]*(=|$)|include(_str|_bytes)?[[:space:]]*(!|$)",
                                 "--", "*.rs"], cwd=checkout, capture_output=True, text=True)
        if result.returncode not in (0, 1):
            raise SelectionToolFault(failure_detail(result))
        links: dict[Path, set[Path]] = {}
        suffixes: dict[tuple[str, ...], set[Path]] = {}
        for name in result.stdout.split("\0"):
            source = checkout / name
            if not name or members.isdisjoint(source.parents):
                continue
            for match in _SOURCE_LINK.finditer(source.read_text(encoding="utf-8")):
                target = (source.parent / match[1]).resolve()
                if target.exists():
                    links.setdefault(target, set()).add(source)
                else:
                    # An inline module can change the base folder of a path attribute.
                    parts = Path(match[1]).parts
                    while parts and parts[0] == "..":
                        parts = parts[1:]
                    if parts:
                        suffixes.setdefault(parts, set()).add(source)
    except (OSError, UnicodeError) as error:
        raise SelectionToolFault(str(error)) from error
    pending = list(changed)
    sources = changed.copy()
    while pending:
        path = pending.pop()
        users = links.get(path.resolve(), set()).copy()
        for index in range(len(path.parts)):
            users.update(suffixes.get(path.parts[index:], ()))
        pending.extend(users - sources)
        sources.update(users)
    return sources


def _workspace_tests(checkout: Path, changed: set[Path], metadata: CargoMetadata) -> dict[Path, str]:
    try:
        packages = {package["id"]: package for package in metadata["packages"]}
        members = {Path(packages[key]["manifest_path"]).resolve().parent: packages[key]
                   for key in metadata["workspace_members"]}
        dependents: dict[Path, set[Path]] = {}
        for folder, package in members.items():
            for dependency in package["dependencies"]:
                if "path" in dependency:
                    dependents.setdefault(Path(dependency["path"]).resolve(), set()).add(folder)
        folders = set(members)
        selected: set[Path] = set()
        for path in _linked_sources(checkout, folders, changed):
            owner = next((parent for parent in path.parents if parent in folders), checkout)
            if owner == checkout and path.suffix != ".md":
                selected = folders
                break
            if owner in folders:
                selected.add(owner)
        pending = list(selected)
        while pending:
            for user in dependents.get(pending.pop(), ()):
                if user not in selected:
                    selected.add(user)
                    pending.append(user)
        return {folder: members[folder]["name"] for folder in selected}
    except (KeyError, TypeError) as error:
        raise SelectionToolFault(str(error)) from error


def test_steps(production: ProductionDocument, paths: tuple[str, ...],
               merge_tests: tuple[tuple[str, ...], ...]) -> list[CheckpointTestStep]:
    checkout = production.checkout.resolve()
    manifests: dict[Path, CargoPackage | CargoWorkspace] = {}
    targets: dict[Path, tuple[tuple[str, Path], ...]] = {}
    packages: dict[Path, str] = {}
    expand = CHANGED_CRATES_AND_DEPENDENTS in merge_tests
    if expand:
        metadata = _cargo_metadata(checkout, targets)
        packages = _workspace_tests(checkout, {checkout / raw for raw in paths}, metadata)
        merge_tests = tuple(command for command in merge_tests if command != CHANGED_CRATES_AND_DEPENDENTS)
    example_paths: dict[CargoPackage, set[Path]] = {}
    for raw in paths:
        path = checkout / raw
        selected_package: CargoPackage | None = None
        for parent in path.parents:
            if not parent.is_relative_to(checkout):
                break
            manifest = parent / "Cargo.toml"
            package = manifests.get(manifest)
            if package is None:
                if not (manifest.exists() or manifest.is_symlink()):
                    continue
                package = manifests[manifest] = read_cargo_package(parent)
            if isinstance(package, CargoWorkspace):
                break
            if parent == checkout or not package.has_workspace:
                selected_package = package
                break
            # Keep the nearest standalone package if no enclosing package tests it.
            if selected_package is None:
                selected_package = package
        if selected_package is not None:
            if expand and path.suffix == ".md" and selected_package.folder not in packages:
                continue
            packages[selected_package.folder] = selected_package.name
            if selected_package.has_declared_examples or path.is_relative_to(selected_package.folder / "examples"):
                example_paths.setdefault(selected_package, set()).add(path)
    verify = tool("verify.sh", Path.home() / ".claude/scripts/direct/verify.sh", "MERGE_CHECKPOINT_VERIFY")
    verify_command = [verify] if os.access(verify, os.X_OK) else ["bash", verify]
    steps = [CheckpointTestStep(f"package {name}", [*verify_command, "test", name], folder)
             for folder, name in sorted(packages.items())]
    for package, changed in sorted(example_paths.items()):
        manifest = (package.folder / "Cargo.toml").resolve()
        if manifest not in targets:
            _ = _cargo_metadata(package.folder, targets)
            _ = targets.setdefault(manifest, ())
        selected: set[str] = set()
        for path in changed:
            resolved = path.resolve()
            matches = {name for name, source in targets[manifest]
                       if resolved == source or (source.name == "main.rs"
                           and source.parent.parent == manifest.parent / "examples"
                           and resolved.is_relative_to(source.parent))}
            if not matches and path.is_relative_to(package.folder / "examples"):
                selected = {name for name, _ in targets[manifest]}
                break
            selected.update(matches)
        for name in sorted(selected):
            steps.append(CheckpointTestStep(f"example {package.name}/{name}",
                                            [*verify_command, "example", package.name, "--name", name], package.folder))
    steps.extend(CheckpointTestStep(f"merge test {index}", list(command), checkout)
                 for index, command in enumerate(merge_tests, 1))
    return steps


def checkpoint_gate_targets(command: Sequence[str], folder: Path) -> tuple[str, ...]:
    """Report unavailable placement as a blocked checkpoint."""
    # Many commands import this module and run no gate; first_step adds about 0.06 CPU s (cache on), so it loads here.
    from scripts.build_queue.first_step import FirstStepRefused, gate_targets
    try:
        return gate_targets(command[copies.gate_program_start(command):], folder).names
    except FirstStepRefused as error:
        reason = str(error)
        raise Stop("test", "blocked", reason, reason) from error


def is_gate_command(command: Sequence[str]) -> bool:
    """Name gate.py as the program after an env prefix."""
    return command_program(gate_command_words(command)) in GATE_SCRIPTS


def gate_copy_command(command: Sequence[str]) -> list[str]:
    """Point the gate at the copy that copies.py prepares."""
    arguments = list(command)
    for index, word in enumerate(command):
        option, equals, _ = word.partition("=")
        if option in ("--checkout", "--repo"):
            if equals:
                arguments[index] = f"{option}={{tree}}"
            elif index + 1 < len(arguments):
                arguments[index + 1] = "{tree}"
    return arguments


def main_gate_command(command: Sequence[str]) -> list[str]:
    """Give only the test gate the mark. Copies saves the env prefix with the child command."""
    start = copies.gate_program_start(command)
    if not copies.is_test_gate(command[start:]):
        return list(command)
    prefix = command[:start] or ["env"]
    return [*prefix, f"{MAIN_GATE_ENV}=1", *command[start:]]


def gate_step_command(command: list[str], folder: Path, locks: tuple[int, ...]) -> list[str]:
    """Place a gate in its prepared checkout and keep the existing copy leases.

    gate-step reads the configured targets itself: names passed here would ask the queue
    for named machines, which only a showrunner can do (List 845).
    """
    scripts = Path(__file__).resolve().parents[1]
    start = copies.gate_program_start(command)
    return [str(scripts / "lib/py"), str(scripts / "copies/copies.py"), "gate-step",
            "--repo", str(folder.absolute()),
            *(word for fd in locks for word in ("--lease-fd", str(fd))),
            *merge_test_options(command),
            *command[:start], "--", *command[start:]]


def merge_test_options(command: Sequence[str]) -> tuple[str, ...]:
    """Mark a gate that runs tests in a merge checkpoint (List 1670)."""
    if isinstance(_TEST_RUN_KIND.get(), placement.MergeTestRun) and copies.is_test_gate(gate_command_words(command)):
        return (copies.MERGE_TEST_FLAG,)
    return ()


def merge_test_environment() -> dict[str, str]:
    """Mark every queued step of a command that runs in a merge test (List 1670, List 2714).

    A verify command, a cargo command and a gate with no gate route all get the mark. Each step that they queue
    is a merge test step, so every step of a merge search run is first in the queue.
    """
    if isinstance(_TEST_RUN_KIND.get(), placement.MergeTestRun):
        return {placement.MERGE_TEST_RUN_ENV: "1"}
    return {}


class HandoffState(Enum):
    """OPEN: no command took the environment yet. TAKEN: one verify command took it."""

    OPEN = "open"
    TAKEN = "taken"


class FirstStepHolder(Protocol):
    """The holder of a first-step grant; it alone records what happened to its grant."""

    def adopted(self) -> None: ...

    def returned(self) -> None: ...


@dataclass
class FirstStepHandoff:
    """The environment that lets the first verify command of a run adopt a grant that its caller holds (List 2714)."""

    environment: Mapping[str, str]
    holder: FirstStepHolder
    state: HandoffState = HandoffState.OPEN

    def run(self, launch: Callable[[Mapping[str, str]], subprocess.CompletedProcess[str]]
            ) -> subprocess.CompletedProcess[str] | None:
        """Launch the first caller with the environment and tell the holder when it returned; later callers get None."""
        if self.state is HandoffState.TAKEN:
            return None
        self.state = HandoffState.TAKEN
        self.holder.adopted()
        try:
            return launch(self.environment)
        finally:
            self.holder.returned()


_FIRST_STEP_HANDOFF = ContextVar[FirstStepHandoff | None]("checkpoint_first_step_handoff", default=None)


@contextmanager
def first_step_handoff(handoff: FirstStepHandoff) -> Generator[None]:
    """Give handoff to the first verify command that this context runs."""
    token = _FIRST_STEP_HANDOFF.set(handoff)
    try:
        yield
    finally:
        _FIRST_STEP_HANDOFF.reset(token)


class GateStepLaunch(NamedTuple):
    """One gate step with its own checkout, lease descriptors and environment."""
    command: list[str]
    folder: Path
    locks: tuple[int, ...]
    environment: dict[str, str]


def supervisor_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Keep a relative parent configuration path valid in the checkout."""
    result = dict(environment)
    if config := result.get("CONF_DIR"):
        result["CONF_DIR"] = str(Path(config).expanduser().absolute())
    return result


def run_gate_step_commands(launches: Sequence[GateStepLaunch]) -> tuple[subprocess.CompletedProcess[str], ...]:
    """Start every gate step at one time; an interrupt stops each supervisor and waits for it."""
    outputs: list[tuple[str, str]] = [("", "")] * len(launches)
    errors: list[BaseException] = []
    with ExitStack() as running:
        children: list[subprocess.Popen[str]] = []
        readers: list[Thread] = []

        def drain(index: int) -> None:
            try:
                outputs[index] = children[index].communicate()
            except BaseException as error:
                errors.append(error)

        try:
            for launch in launches:
                children.append(running.enter_context(subprocess.Popen(
                    launch.command, cwd=launch.folder, env=supervisor_environment(launch.environment), stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, pass_fds=launch.locks)))
            readers.extend(Thread(target=drain, args=(index,), daemon=True) for index in range(len(children)))
            for reader in readers:
                reader.start()
            for reader in readers:
                reader.join()
        except BaseException:
            for child in children:
                with suppress(Exception):
                    child.send_signal(signal.SIGINT)
            for reader in readers:
                while reader.is_alive():
                    try:
                        reader.join()
                    except KeyboardInterrupt:
                        continue
            raise
    if errors:
        raise errors[0]
    return tuple(subprocess.CompletedProcess(launch.command, cast(int, child.returncode), stdout, stderr)
                 for launch, child, (stdout, stderr) in zip(launches, children, outputs, strict=True))


def run_gate_step_command(command: list[str], folder: Path, locks: tuple[int, ...]) -> subprocess.CompletedProcess[str]:
    """Interrupt the supervisor so it can stop and reap its gate."""
    with subprocess.Popen(command, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, pass_fds=locks, env=supervisor_environment(os.environ)) as child:
        try:
            stdout, stderr = child.communicate()
        except BaseException:
            signal_attempt_finished = False
            drain_output = True
            while True:
                try:
                    if not signal_attempt_finished:
                        with suppress(Exception):
                            child.send_signal(signal.SIGINT)
                        signal_attempt_finished = True
                    if drain_output:
                        try:
                            _ = child.communicate()
                            break
                        except Exception:
                            drain_output = False
                    # Close the pipes so a writer cannot block while we wait.
                    for stream in (child.stdout, child.stderr):
                        if stream is not None:
                            with suppress(Exception):
                                stream.close()
                    with suppress(Exception):
                        _ = child.wait()
                    break
                except KeyboardInterrupt:
                    continue
            raise
        return subprocess.CompletedProcess(command, cast(int, child.returncode), stdout, stderr)


def run_test_command(command: list[str], folder: Path, *, merge_head: str = "",
                     raise_start_errors: bool = False) -> subprocess.CompletedProcess[str]:
    command = fail_fast_command(command)
    if isinstance(_TEST_RUN_KIND.get(), placement.MergeTestRun):
        command = main_gate_command(command)
    locks = copies.COMMAND_LOCKS.get()
    submitted = command
    scripts = Path(__file__).resolve().parents[1]
    start = copies.gate_program_start(command)
    use_copy = bool(merge_head) and is_gate_command(command)
    if use_copy:
        submitted = [str(scripts / "lib/py"), str(scripts / "copies/copies.py"), "run",
                     "--repo", str(folder.resolve()), "--commit", merge_head, *merge_test_options(command),
                     *command[:start], "--", *gate_copy_command(command[start:])]
    try:
        if not use_copy and is_gate_command(command) and checkpoint_gate_targets(command, folder):
            submitted = gate_step_command(command, folder, locks)
            return run_gate_step_command(submitted, folder, locks)
        # A copy run with --merge-test marks its own steps.
        merge_test = {} if use_copy and merge_test_options(command) else merge_test_environment()
        if use_copy and (config := os.environ.get("CONF_DIR")) and not Path(config).expanduser().is_absolute():
            return subprocess.run(submitted, cwd=folder, capture_output=True, text=True, check=False, pass_fds=locks,
                                  env={**supervisor_environment(os.environ), **merge_test})
        handoff = _FIRST_STEP_HANDOFF.get()
        if (handoff is not None and not use_copy and not isinstance(verify_command(command), OtherCommand)
                and (completed := handoff.run(lambda adopted: subprocess.run(
                    submitted, cwd=folder, capture_output=True, text=True, check=False, pass_fds=locks,
                    env={**os.environ, **merge_test, **adopted}))) is not None):
            return completed
        if os.environ.get("BUILDLOG_FIRST_STEP_ASSIGNMENT") and not isinstance(verify_command(command), OtherCommand):
            # Give the prepared assignment to one Verify process. Later commands request their own placement.
            environment = {**os.environ, **merge_test}
            for name in ("BUILDLOG_FIRST_STEP_ASSIGNMENT", "BUILDLOG_FIRST_STEP_ROUTE", "BUILDLOG_FIRST_STEP_SINCE"):
                _ = os.environ.pop(name, None)
            return subprocess.run(submitted, cwd=folder, capture_output=True, text=True, check=False, pass_fds=locks,
                                  env=environment)
        if merge_test:
            return subprocess.run(submitted, cwd=folder, capture_output=True, text=True, check=False, pass_fds=locks,
                                  env={**os.environ, **merge_test})
        return subprocess.run(submitted, cwd=folder, capture_output=True, text=True, check=False, pass_fds=locks)
    except OSError as error:
        if raise_start_errors and not use_copy:
            raise
        return subprocess.CompletedProcess(command, 127, "", f"{error}\n")


NEXTEST_FLAKY = re.compile(r"^[ \t]*FLAKY \d+/\d+ (\[[^\r\n]+)", re.MULTILINE)
VERIFY_MEMORY_RETRY = re.compile(r"^killed for memory: (.+); retrying once$", re.MULTILINE)
TERMINAL_COLOR = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def verify_retry_names(output: str) -> frozenset[str]:
    """Read nextest passes after retries and Verify memory retries."""
    output = TERMINAL_COLOR.sub("", output)
    names = set(VERIFY_MEMORY_RETRY.findall(output))
    for line in output.splitlines():
        flaky = NEXTEST_FLAKY.match(line)
        result = NEXTEST_RESULT.match(f"PASS {flaky[1]}" if flaky else line)
        if result:
            attempt, status, _, _, binary, test = result.groups()
            if status in NEXTEST_PASSED and (flaky or (attempt and int(attempt) > 1)):
                names.add(f"{binary} {test}")
    return frozenset(names)


def _nextest_failures(output: str, retried: frozenset[str]) -> dict[str, str]:
    """Keep one final failure row per binary and test."""
    failures: dict[str, str] = {}
    for line in output.splitlines():
        row = NEXTEST_RESULT.match(TERMINAL_COLOR.sub("", line))
        if not row:
            continue
        _, status, _, progress, binary, test = row.groups()
        if (status in NEXTEST_PASSED or status in NOT_RESULT or status == "SLOW"
                or (progress and "/" not in progress)):
            continue
        name = f"{binary} {test}"
        if name not in retried:
            failures[name] = line
    return failures


def _filter_names(failures: Mapping[str, str]) -> frozenset[str]:
    return frozenset(name.partition(" ")[2] for name in failures)


def failed_tests(output: str) -> frozenset[str]:
    """Return the test names that Verify can use as filters."""
    return _filter_names(_nextest_failures(output, verify_retry_names(output)))


def _confirmed_failures(output: str) -> dict[str, str]:
    """Use only the final list from one complete nextest run for a filtered retry."""
    text = TERMINAL_COLOR.sub("", output)
    if VERIFY_MEMORY_RETRY.search(text):
        return {}
    lines = text.splitlines()
    summaries = [(i, match) for i, line in enumerate(lines) if (match := SUMMARY.match(line))]
    if len(summaries) != 1:
        return {}
    index, summary = summaries[0]
    if summary[0].startswith("/", summary.end(1)):
        return {}
    for prefix in ("Nextest run ID ", "Starting "):
        starts = [i for i, line in enumerate(lines) if line.lstrip().startswith(prefix)]
        if len(starts) > 1 or (starts and starts[0] > index):
            return {}
    rows = takewhile(lambda line: not line.startswith("error: test run failed"), lines[index + 1:])
    failures = _nextest_failures("\n".join(rows), frozenset())
    if len(_filter_names(failures)) != summary_counts(summary[2])["failed"]:
        return {}
    # A test can print its own summary before the real run stops.
    return failures if _nextest_failures(text, verify_retry_names(text)).keys() <= failures.keys() else {}


# The gate starts its headings at column 0 and indents module output.
GATE_RED = re.compile(r"^--- (\S+) (?:rerun alone )?exit=(?P<status>-?\d+) ---$", re.MULTILINE)
GATE_RED_ALONE = re.compile(r"^--- (\S+) rerun alone exit=(?P<status>-?\d+) ---$", re.MULTILINE)
GATE_GREEN_ALONE = re.compile(r"^--- (\S+) passed on rerun alone; first run exit=-?\d+ ---$", re.MULTILINE)


def runs_gate(command: Sequence[str]) -> bool:
    return any(Path(word).name in GATE_SCRIPTS for word in command)


def red_names(command: Sequence[str], output: str) -> frozenset[str]:
    """Return the failed modules for a gate command or the failed nextest tests for another command."""
    if not runs_gate(command):
        return failed_tests(output)
    green = frozenset(GATE_GREEN_ALONE.findall(output))
    return frozenset(match[1] for match in GATE_RED.finditer(output) if match["status"] != "0") - green


def mac_gate_red(step: CheckpointTestStep, result: subprocess.CompletedProcess[str],
                 names: frozenset[str]) -> bool:
    """Require a Mac guest result with named test failures."""
    if not names or result.returncode != 1 or not is_gate_command(step.command):
        return False
    lines = result.stderr.splitlines()
    # gate.py writes this heading before the failed Mac Linux guest jobs.
    if "Mac Linux guest gate failed" not in lines or any(line.startswith("REFUSED: ") for line in lines):
        return False
    guest_jobs = "\n".join(lines[lines.index("Mac Linux guest gate failed") + 1:])
    failures = [(match[1], match["status"]) for match in GATE_RED.finditer(guest_jobs) if match["status"] != "0"]
    return (names == frozenset(name for name, _ in failures)
            and all(name.endswith(".py") and status == "1" for name, status in failures))


def gate_rerun_red(command: Sequence[str], output: str) -> frozenset[str]:
    """Read modules that failed before passing a rerun."""
    return frozenset(GATE_GREEN_ALONE.findall(output)) if runs_gate(command) else frozenset()


def gate_command_words(command: Sequence[str]) -> Sequence[str]:
    """Read the gate command after a leading env with assignments."""
    return command[copies.gate_program_start(command):]


def batch_module_command(red: RedStep, checkout: Path, probe: Path) -> list[str] | None:
    """Select the red modules. Keep the environment and a checkout of dot."""
    command = red.step.command
    program = parse_command_program(gate_command_words(command), keep_path=True)
    if isinstance(program, OtherCommand) or Path(program[0]).name != "gate.py" or not red.names:
        return None
    options = list(program[1])
    checkout_option: list[str] = []
    if "--checkout" in options:
        index = options.index("--checkout")
        checkout_option = options[index:index + 2]
        if checkout_option != ["--checkout", "."]:
            return None
        del options[index:index + 2]
    # The probe keeps nate's words, so the queue puts it outside daily_limit_usd as it puts the gate.
    daily_limit_option: list[str] = []
    if OUTSIDE_DAILY_LIMIT_FLAG in options:
        index = options.index(OUTSIDE_DAILY_LIMIT_FLAG)
        daily_limit_option = options[index:index + 2]
        del options[index:index + 2]
    if any(word not in {"--tests-only", "--affected", "--full"} for word in options):
        return None
    for name in red.names:
        path = Path(name)
        if (not re.fullmatch(r"[\w./-]+\.py", name) or name.startswith(("/", "-", "."))
                or ".." in path.parts or len(path.parts) < 2):
            return None
    prefix = command[:len(command) - len(program[1])]
    script = Path(program[0])
    if script.is_absolute() and script.is_relative_to(checkout):
        prefix[-1] = str(probe / script.relative_to(checkout))
    return [*prefix, *checkout_option, "--tests-only", *daily_limit_option,
            *(word for name in sorted(red.names) for word in ("--module", name))]


def batch_probe_reproduced(command: Sequence[str], output: str, modules: frozenset[str]) -> bool:
    """Require an ordinary test failure for each selected module."""
    return (red_names(command, output) == modules
            and all(match["status"] == "1" for match in GATE_RED.finditer(output) if match[1] in modules))


def only_tests(command: list[str], names: frozenset[str]) -> list[str]:
    """Restrict the command to the named gate modules, or tests with verify.sh --filter or nextest -E test(=name)."""
    if runs_gate(command):
        return [*command, *(word for name in sorted(names) for word in ("--module", name))]
    if any(Path(word).name == "verify.sh" for word in command):
        return [*command, *(word for name in sorted(names) for word in ("--filter", name))]
    return [*command, *(word for name in sorted(names) for word in ("-E", f"test(={name})"))]


def narrowed(red: RedStep) -> CheckpointTestStep:
    """Return the red command limited to its red names, or the whole command when it names none."""
    return red.step._replace(command=only_tests(red.step.command, red.names)) if red.names else red.step


class SplitRed(NamedTuple):
    """The red names of a checkpoint merge, split into the unit's own red and the red already on the base."""

    unit: tuple[RedStep, ...]
    base: tuple[RedStep, ...]


def split_base_red(red: RedCheckpointTests, base_steps: Sequence[CheckpointTestStep], log: Path, *,
                   merge_head: str) -> SplitRed:
    """Run each red command on the checked-out base, limited to its red names, and split the names.

    A command that the base does not select, such as a package the checkpoint adds, stays the unit's red.
    A name stays the unit's red unless the base run names it red too. A command with no names
    is the base's red only when the whole command is red on the base.
    """
    selected = {(tuple(step.command), step.folder) for step in base_steps}
    unit: list[RedStep] = []
    base: list[RedStep] = []
    with log.open("a", encoding="utf-8") as output:
        for red_step in red.red:
            step = red_step.step
            if (tuple(step.command), step.folder) not in selected:
                unit.append(red_step)
                continue
            try:
                result = run_test_command(narrowed(red_step).command, step.folder, merge_head=merge_head,
                                          raise_start_errors=True)
            except OSError as error:
                # A command that cannot start on the base, such as a package the merge adds, is the unit's red.
                _ = output.write(f"{step.label.replace(' ', '_')}_BASE_EXIT=not started: {error}\n")
                unit.append(red_step)
                continue
            _ = output.write(result.stdout + result.stderr)
            _ = output.write(f"{step.label.replace(' ', '_')}_BASE_EXIT={result.returncode}\n")
            output.flush()
            stop_test_without_result(step, result, log, merge_head=merge_head)
            if test_passed(result):
                unit.append(red_step)
            elif not red_step.names:
                base.append(red_step)
            else:
                base_names = red_names(step.command, result.stdout + result.stderr)
                on_base = base_names & red_step.names
                if on_base:
                    base.append(RedStep(step, on_base, red_step.mac_only and mac_gate_red(step, result, base_names)))
                if red_step.names - on_base:
                    unit.append(RedStep(step, red_step.names - on_base))
    return SplitRed(tuple(unit), tuple(base))


def red_labels(red: Sequence[RedStep]) -> str:
    return ", ".join(item.step.label + (f" ({', '.join(sorted(item.names))})" if item.names else "") for item in red)


def stop_test_without_result(step: CheckpointTestStep, result: subprocess.CompletedProcess[str], log: Path, *,
                             merge_head: str) -> None:
    if result.returncode == TREE_CHANGED_STATUS:
        raise Stop("test", "cancelled", f"{step.label} cancelled because the tree changed; log {log}",
                   f"resubmit this checkpoint after your edits are done; test log: {log}")
    if not is_gate_command(step.command):
        return
    if result.returncode == GATE_UNSETTLED_LAUNCH_STATUS:
        raise Stop("test", "blocked", f"{step.label} waits for launch settlement with gate status {result.returncode}. Log {log}",
                   f"Check the launch settlement in {log}.")
    if result.returncode in (GATE_MACHINE_FAILURE_STATUS, GATE_PRELAUNCH_REFUSED_STATUS):
        raise Stop("test", "blocked", f"{step.label} {PLACEMENT_FAULT}. Gate status {result.returncode}. Log {log}",
                   f"Check the gate placement in {log}.")
    if merge_head and result.returncode in (copies.COPY_ERROR_STATUS, 127):
        raise Stop("test", "blocked", f"{step.label} could not start. Copy status {result.returncode}. Log {log}",
                   f"Check the gate copy and placement in {log}.")


def run_checkpoint_test_steps(production: ProductionDocument, paths: tuple[str, ...],
                              merge_tests: tuple[tuple[str, ...], ...], flakes: frozenset[str],
                              flaky_tests: frozenset[str], log: Path, *,
                              ledger: ProductionDocument | None = None, merge_head: str = "") -> str:
    """Select checkpoint commands and run them with the flake rules."""
    return run_test_steps(ledger or production, test_steps(production, paths, merge_tests), flakes, flaky_tests, log,
                          merge_head=merge_head)


def run_logged_step(step: CheckpointTestStep, log: Path, *, merge_head: str = "",
                    require_result: bool = True) -> subprocess.CompletedProcess[str]:
    with log.open("a", encoding="utf-8") as output:
        if not require_result:
            _ = output.write(f"[{step.folder}] {shlex.join(step.command)}\n")
        result = run_test_command(step.command, step.folder, merge_head=merge_head)
        _ = output.write(result.stdout + result.stderr)
        _ = output.write(f"{step.label.replace(' ', '_')}_EXIT={result.returncode}\n")
    if require_result:
        stop_test_without_result(step, result, log, merge_head=merge_head)
    return result


def package_test_folder(folder: Path) -> Path:
    """Use the workspace root when it preserves the package's Cargo config."""
    try:
        package = folder.resolve()
        cwd = str(package)
        manifest = cargo_workspace_manifest([], cwd, cargo_home_folder(cwd, os.environ))
        workspace = manifest.parent.resolve()
        for directory in (package, *package.parents):
            if workspace.is_relative_to(directory):
                break
            config = directory / ".cargo"
            if (config / "config.toml").is_file() or (config / "config").is_file():
                return folder
        return workspace
    except (OSError, ValueError):
        # Let Verify report discovery errors from the package folder.
        return folder


def test_group_call(steps: Sequence[CheckpointTestStep], folder: Path) -> CheckpointTestStep:
    first = steps[0]
    if len(steps) == 1:
        return first._replace(folder=folder)
    names = [step.command[-1] for step in steps]
    command = [*first.command[:-1], ",".join(names)]
    return CheckpointTestStep(f"packages {', '.join(names)}", command, folder)


def nextest_package(name: str) -> str:
    return name.partition(" ")[0].partition("::")[0]


class JoinedPackageFailure(subprocess.CompletedProcess[str]):
    """Keep the shared summary check with the failure rows for one package."""

    def __init__(self, step: CheckpointTestStep, status: int, rows: Mapping[str, str], complete: bool) -> None:
        super().__init__(step.command, status, "\n".join(rows.values()) + "\n", "")
        self.complete: bool = complete


class PackageResult(NamedTuple):
    step: CheckpointTestStep
    result: subprocess.CompletedProcess[str]
    retried: frozenset[str]
    names: frozenset[str] = frozenset()


def ordinary_test_failure(status: int) -> bool:
    return 0 < status < 125 and status != TREE_CHANGED_STATUS


def package_rounds(packages: Sequence[CheckpointTestStep], folder: Path,
                   run: Callable[[CheckpointTestStep], subprocess.CompletedProcess[str]],
                   ) -> Generator[list[PackageResult]]:
    """Yield the results that each call proves. Only status zero proves a pass."""
    retries: dict[str, set[str]] = {step.command[-1]: set() for step in packages}
    while len(packages) > 1:
        call = test_group_call(packages, folder)
        result = run(call)
        if result.returncode and not ordinary_test_failure(result.returncode):
            break
        output = result.stdout + "\n" + result.stderr
        retried = verify_retry_names(output)
        current = {step.command[-1]: step for step in packages}
        for name in retried:
            package = nextest_package(name)
            retries[package if package in current else packages[0].command[-1]].add(name)
        if test_passed(result):
            yield [PackageResult(step, result, frozenset(retries[key])) for key, step in current.items()]
            return
        failures: dict[str, dict[str, str]] = {}
        confirmed = _confirmed_failures(output)
        for name, line in (confirmed or _nextest_failures(output, retried)).items():
            package = nextest_package(name)
            if package in current:
                failures.setdefault(package, {})[name] = line
        if not failures:
            break
        reds: list[PackageResult] = []
        for key, step in current.items():
            if rows := failures.get(key):
                red = JoinedPackageFailure(step, result.returncode, rows, bool(confirmed))
                reds.append(PackageResult(step, red, frozenset(retries[key]), frozenset(rows)))
        yield reds
        packages = [step for key, step in current.items() if key not in failures]
    for step in packages:
        yield [PackageResult(step, run(step._replace(folder=folder)), frozenset(retries[step.command[-1]]))]


def package_test_results(packages: Sequence[CheckpointTestStep], folder: Path, log: Path, *, batch: bool = False
                         ) -> Generator[tuple[CheckpointTestStep, subprocess.CompletedProcess[str]]]:
    def run(step: CheckpointTestStep) -> subprocess.CompletedProcess[str]:
        return run_logged_step(step, log, require_result=not step.label.startswith("packages "))

    for results in package_rounds(packages, folder, run):
        if batch and len(results) > 1 and results[0].names:
            raise unit_red(tuple(RedStep(row.step, failed_tests(row.result.stdout)) for row in results), log)
        for row in results:
            yield row.step, row.result


def test_call_groups(steps: Sequence[CheckpointTestStep]
                     ) -> Generator[tuple[Path, Sequence[CheckpointTestStep]]]:
    """Group package tests by the folder where Verify can run them."""
    packages = tuple(takewhile(lambda step: step.label.startswith("package "), steps))
    by_folder: dict[Path, list[CheckpointTestStep]] = {}
    for step in packages:
        by_folder.setdefault(package_test_folder(step.folder), []).append(step)
    yield from by_folder.items()
    for step in steps[len(packages):]:
        yield step.folder, (step,)


def first_test_call(steps: Sequence[CheckpointTestStep]) -> CheckpointTestStep | None:
    """Return the first command that the checkpoint will run."""
    for folder, group in test_call_groups(steps):
        return test_group_call(group, folder)
    return None


def initial_test_results(steps: Sequence[CheckpointTestStep], log: Path, *, merge_head: str, batch: bool
                         ) -> Generator[tuple[CheckpointTestStep, subprocess.CompletedProcess[str]]]:
    """Group package tests that can run from the same Cargo workspace root."""
    for folder, group in test_call_groups(steps):
        if len(group) > 1:
            yield from package_test_results(group, folder, log, batch=batch)
        else:
            step = group[0]
            yield step, run_logged_step(step._replace(folder=folder), log, merge_head=merge_head)


class CommandRun(NamedTuple):
    step: CheckpointTestStep
    result: merge_bisect.CommandResult
    retried: frozenset[str] = frozenset()
    # The red modules that failed again alone in the same run (way B, List 2714).
    confirmed: frozenset[str] = frozenset()


RUST_BUILD_ERROR = re.compile(
    r"^\s*error\[E\d+\]:|^\s*error: could not compile .+ due to \d+ previous errors?"
    + r"|^\s*error: .+\n\s*--> |^\s*\{[^\n]*\"reason\":\s*\"compiler-message\"[^\n]*\"level\":\s*\"error\"",
    re.MULTILINE,
)
PYTHON_BUILD_ERROR = re.compile(
    r"^(?:SyntaxError|IndentationError|TabError):|^ImportError: Failed to import test module:"
    + r"|^ERROR: .*\(unittest\.loader\._FailedTest\.|^\*\*\* Error compiling ", re.MULTILINE,
)
GATE_IMPORT_ERROR = re.compile(r"""^ModuleNotFoundError: No module named ['"]([^'"
]+)['"]""", re.MULTILINE)
GATE_OUTPUT_HEADING = re.compile(
    r"^(--- \S+ (?:(?:passed on rerun alone; first run|first run|rerun alone) )?exit=-?\d+ ---"
    + r"|--- end module failure ---|basedpyright: (?:OK|RED)"
    + r"|\S+: (?:OK|RED) (?:\d+(?:\.\d+)?s|reused|\(did not start\))"
    + r"|Mac Linux guest gate failed|Gate tests:[^\n]*)$", re.MULTILINE,
)
GATE_DID_NOT_START = re.compile(
    r"^--- \S+ (?:rerun alone )?exit=124 ---\r?\ndid not start before the time limit$"
    + r"|^[^:\n]+: RED \(did not start\)$", re.MULTILINE,
)


def restore_test_tree(checkout: Path, tip: str, log: Path, label: str) -> None:
    state = subprocess.run(["git", "status", "--porcelain=v2", "--branch", "--untracked-files=normal"],
                           cwd=checkout, capture_output=True, text=True, check=True)
    lines = state.stdout.splitlines()
    if f"# branch.oid {tip}" not in lines:
        raise ValueError(f"The gate checkout HEAD differs from {tip}")
    changes = [line for line in lines if not line.startswith(("# ", "? "))]
    if changes:
        with log.open("a", encoding="utf-8") as output:
            _ = output.write(f"{label} changed tracked files:\n" + "\n".join(changes) + "\n")
        _ = subprocess.run(["git", "restore", "--source", tip, "--staged", "--worktree", "--", "."],
                           cwd=checkout, capture_output=True, text=True, check=True)
    # A restored ignore file can also expose untracked files.
    if changes or any(line.startswith("? ") for line in lines):
        command = ["git", "clean", "-ffd"]
        log_path = log.resolve()
        if log_path.is_relative_to(checkout):
            pattern = glob_escape(log_path.relative_to(checkout).as_posix().replace("\\", "\\\\"))
            command.extend(("-e", f"/{pattern}"))
        _ = subprocess.run(command, cwd=checkout, capture_output=True, text=True, check=True)


def _missing_checkout_module(name: str, step: CheckpointTestStep, checkout: Path, tip: str) -> bool:
    parts = name.split(".")
    if not tip or not all(part.isidentifier() for part in parts) or parts[0] in sys.stdlib_module_names:
        return False
    folders = {checkout, step.folder}
    program = parse_command_program(gate_command_words(step.command), keep_path=True)
    if not isinstance(program, OtherCommand):
        folders.add((step.folder / program[0]).resolve().parent)
    module = Path(*parts)
    paths = [path.as_posix() for folder in sorted(folders) if folder.is_relative_to(checkout)
             for prefix in (folder.relative_to(checkout) / module,)
             for path in (prefix.with_suffix(".py"), prefix / "__init__.py")]
    # The change can delete the imported file. Search the history of the tested commit.
    try:
        found = subprocess.run(["git", "--literal-pathspecs", "log", "-1", "--format=%H", tip, "--", *paths],
                               cwd=checkout, capture_output=True, text=True, check=False)
    except OSError:
        return False
    return found.returncode == 0 and bool(found.stdout.strip())


def _gate_failure(step: CheckpointTestStep, result: subprocess.CompletedProcess[str],
                  checkout: Path, tip: str, retried: frozenset[str]) -> merge_bisect.Failed | merge_bisect.NoVerdict:
    command = shlex.join(step.command)
    modules: dict[str, str] = {}
    gate_output: list[str] = []
    for stream in (result.stdout, result.stderr):
        preamble, *sections = GATE_OUTPUT_HEADING.split(TERMINAL_COLOR.sub("", stream))
        gate_output.append(preamble)
        for heading, body in zip(sections[::2], sections[1::2], strict=True):
            if match := GATE_RED.fullmatch(heading):
                if match["status"] != "0" and match[1] not in retried:
                    modules[match[1]] = heading + re.sub(r"^  ", "", body, flags=re.MULTILINE)
            elif not heading.startswith("--- ") or heading == "--- end module failure ---":
                if heading.startswith("basedpyright: "):
                    body = re.sub(r"^  ", "", body, flags=re.MULTILINE)
                gate_output.append(heading + body)
    summary = "\n".join(gate_output)
    if GATE_DID_NOT_START.search(summary) or any(GATE_DID_NOT_START.match(output) for output in modules.values()):
        return merge_bisect.NoVerdict(failure_detail(result))
    names: set[str] = set()
    for name, output in (("", summary), *modules.items()):
        missing = [match[1] for match in GATE_IMPORT_ERROR.finditer(output)]
        if any(not _missing_checkout_module(module, step, checkout, tip) for module in missing):
            continue
        if result.returncode in (1, 2, 101) and (missing or PYTHON_BUILD_ERROR.search(output)):
            names.add(f"build:{command}")
        elif name:
            names.add(name)
    if names:
        return merge_bisect.Failed(frozenset(names))
    if not modules and not GATE_IMPORT_ERROR.search(summary) and (
        "types or suites failed" in summary or "basedpyright: RED" in summary
    ):
        return merge_bisect.Failed(frozenset({command}))
    return merge_bisect.NoVerdict(failure_detail(result))


def _only_load_reds(output: str, retried: frozenset[str]) -> bool:
    """Tell if the red modules of a gate all passed again alone, with no other red step (List 2467 Phase 10)."""
    red = {match[1] for match in GATE_RED.finditer(output) if match[2] != "0"}
    return (bool(retried) and red <= retried and "basedpyright: RED" not in output
            and not GATE_IMPORT_ERROR.search(output) and not GATE_DID_NOT_START.search(output))


@contextmanager
def _test_tree(step: CheckpointTestStep, log: Path, merge_head: str, checkout: Path) -> Generator[None]:
    if merge_head:
        restore_test_tree(checkout, merge_head, log, f"Checkout before {step.label}")
    try:
        yield
    finally:
        if merge_head:
            restore_test_tree(checkout, merge_head, log, step.label)


def land_package_runs(packages: Sequence[CheckpointTestStep], folder: Path, log: Path, tip: str, checkout: Path
                      ) -> Generator[CommandRun]:
    log.parent.mkdir(parents=True, exist_ok=True)

    def run(step: CheckpointTestStep) -> subprocess.CompletedProcess[str]:
        with _test_tree(step, log, tip, checkout):
            return run_logged_step(step, log, merge_head=tip, require_result=False)

    for results in package_rounds(packages, folder, run):
        for row in results:
            if row.names:
                yield CommandRun(row.step, merge_bisect.Failed(row.names), row.retried)
            elif test_passed(row.result) and len(results) > 1:
                yield CommandRun(row.step, merge_bisect.PASSED, row.retried)
            else:
                output = TERMINAL_COLOR.sub("", row.result.stdout + "\n" + row.result.stderr)
                single = _full_step_result(row.step, row.result, tip, checkout, output, verify_retry_names(output))
                yield single._replace(retried=single.retried | row.retried)
                if isinstance(single.result, merge_bisect.Failed):
                    return


def _run_full_step(step: CheckpointTestStep, log: Path, merge_head: str, checkout: Path) -> CommandRun:
    retried = frozenset[str]()
    try:
        with _test_tree(step, log, merge_head, checkout):
            result = run_logged_step(step, log, merge_head=merge_head, require_result=False)
            output = TERMINAL_COLOR.sub("", result.stdout + "\n" + result.stderr)
            retried = gate_rerun_red(step.command, output) if is_gate_command(step.command) else verify_retry_names(output)
    except (Stop, OSError, ValueError, subprocess.CalledProcessError) as error:
        return CommandRun(step, merge_bisect.NoVerdict(str(error)), retried)
    return _full_step_result(step, result, merge_head, checkout, output, retried)


def _full_step_result(step: CheckpointTestStep, result: subprocess.CompletedProcess[str], merge_head: str,
                      checkout: Path, output: str, retried: frozenset[str]) -> CommandRun:
    gate = is_gate_command(step.command)
    status = result.returncode
    command = shlex.join(step.command)
    if status == 0:
        return CommandRun(step, merge_bisect.PASSED, retried)
    if (status in (GATE_MACHINE_FAILURE_STATUS, GATE_PRELAUNCH_REFUSED_STATUS, GATE_UNSETTLED_LAUNCH_STATUS)
            or not ordinary_test_failure(status)):
        return CommandRun(step, merge_bisect.NoVerdict(failure_detail(result)), retried)
    if gate and _only_load_reds(output, retried):
        # Each red module passed when it ran again alone. The group merges whole and files each module at once.
        return CommandRun(step, merge_bisect.PASSED, retried)
    if gate:
        failure = _gate_failure(step, result, checkout, merge_head, retried)
        alone = frozenset(match[1] for match in GATE_RED_ALONE.finditer(output) if match["status"] != "0")
        names = failure.names if isinstance(failure, merge_bisect.Failed) else frozenset[str]()
        return CommandRun(step, failure, retried, names & alone)
    names = frozenset(_nextest_failures(output, retried))
    if names:
        return CommandRun(step, merge_bisect.Failed(names), retried)
    words = gate_command_words(step.command)
    rust = (step.label.startswith(("package ", "example "))
            or not isinstance(verify_command(words), OtherCommand)
            or command_program(words) in ("cargo", "cargo-berth")
    )
    if "killed for memory twice:" in output or "verify.sh: stopped by a failed command" in output:
        return CommandRun(step, merge_bisect.NoVerdict(failure_detail(result)), retried)
    if not rust or "error: test run failed" in output or "test result: FAILED." in output:
        return CommandRun(step, merge_bisect.Failed(frozenset({command})), retried)
    if status in (1, 2, 101) and RUST_BUILD_ERROR.search(output):
        return CommandRun(step, merge_bisect.Failed(frozenset({f"build:{command}"})), retried)
    return CommandRun(step, merge_bisect.NoVerdict(failure_detail(result)), retried)


@overload
def run_test_steps(production: ProductionDocument, steps: Sequence[CheckpointTestStep], flakes: frozenset[str],
                   flaky_tests: frozenset[str], log: Path, *, retry_failed_steps: bool = True,
                   merge_head: str = "", run_to_end: Literal[False] = False) -> str: ...


@overload
def run_test_steps(production: ProductionDocument, steps: Sequence[CheckpointTestStep], flakes: frozenset[str],
                   flaky_tests: frozenset[str], log: Path, *, retry_failed_steps: bool = True,
                   merge_head: str = "", run_to_end: Literal[True]) -> tuple[CommandRun, ...]: ...


def run_test_steps(production: ProductionDocument, steps: Sequence[CheckpointTestStep], flakes: frozenset[str],
                   flaky_tests: frozenset[str], log: Path, *, retry_failed_steps: bool = True,
                   merge_head: str = "", run_to_end: bool = False) -> str | tuple[CommandRun, ...]:
    """Run checkpoint tests with the caller's retry policy."""
    log.parent.mkdir(parents=True, exist_ok=True)
    if not steps:
        log.touch(exist_ok=True)
    if run_to_end:
        return tuple(_run_full_step(step, log, merge_head, production.checkout) for step in steps)
    failed: list[tuple[RedStep, frozenset[str]]] = []
    count = 0
    for count, (step, result) in enumerate(initial_test_results(steps, log, merge_head=merge_head, batch=not retry_failed_steps), 1):
        output_text = result.stdout + "\n" + result.stderr
        rerun_red: frozenset[str] = frozenset() if retry_failed_steps else gate_rerun_red(step.command, output_text)
        if not test_passed(result) or rerun_red:
            names = red_names(step.command, output_text)
            if not retry_failed_steps:
                report("test", "ok", f"{count} commands ran; 1 red; log {log}")
                raise unit_red((RedStep(step, names | rerun_red),), log)
            if isinstance(result, JoinedPackageFailure):
                tests = failed_tests(output_text) if result.complete else frozenset[str]()
            else:
                tests = _filter_names(_confirmed_failures(output_text))
            failed.append((RedStep(step, names, mac_gate_red(step, result, names)), tests))
    red_steps: list[RedStep] = []
    for first, tests in failed:
        step = first.step
        name, command, folder = step
        # Run only the known flaky tests when they cause the failure.
        alone = bool(tests) and tests <= flaky_tests
        with log.open("a", encoding="utf-8") as output:
            result = run_test_command(only_tests(command, tests) if alone else command, folder, merge_head=merge_head)
            _ = output.write(result.stdout + result.stderr)
            _ = output.write(f"{name.replace(' ', '_')}_RERUN_EXIT={result.returncode}\n")
        stop_test_without_result(step, result, log, merge_head=merge_head)
        package = name.removeprefix("package ")
        if test_passed(result) and (alone or package in flakes):
            note = (f"known flaky tests {', '.join(sorted(tests))}: red in {name}, green alone" if alone
                    else f"known flake {package}: red in batch, green alone")
            _ = production_log.append_lines(production.log, (f"- {datetime.now(production.zone):%H:%M %Z}: {note}",))
        else:
            # The rerun decides which names stay red; the first run names them when the rerun names none.
            names = red_names(command, result.stdout + result.stderr)
            mac_only = first.mac_only and names <= first.names and mac_gate_red(step, result, names)
            red_steps.append(RedStep(step, names or first.names, mac_only))
    report("test", "ok", f"{count} commands ran; {len(failed)} red; log {log}")
    if red_steps:
        raise unit_red(tuple(red_steps), log)
    report("red", "ok", "all commands green or known flakes green alone")
    return ", ".join(step.label for step in steps) if steps else "no tests"


def unit_red(red: tuple[RedStep, ...], log: Path) -> RedCheckpointTests:
    labels = red_labels(red)
    return RedCheckpointTests(f"{labels} failed; log {log}",
                              f"repair {labels} and send a new checkpoint; test log: {log}", red)


def test_passed(result: subprocess.CompletedProcess[str]) -> bool:
    """Accept only status zero."""
    return result.returncode == 0


# The detail of a gate that ran no tests because placement failed; such an after-merge gate can run once more.
PLACEMENT_FAULT = "could not complete placement"


class BypassMerge(TypedDict):
    item: NotRequired[str]
    commit: str
    producer: str
    commands: str


type Recipient = Literal["unit", "showrunner", "producer"]


class AfterMergeGateRecord(TypedDict):
    """The gate plan and its process or completed result, owned by one merge."""

    tip: str
    checkpoint: str
    destination: NotRequired[str]
    production_doc: str
    owner_id: str
    unit_id: str
    name: str
    merge_branch: str
    checkout: str
    # Older gates store the LOG relative to their recorded checkout.
    production_log: str
    zone: str
    unit: str
    delivered_to: list[Recipient]
    bypass: NotRequired[BypassMerge]
    test_error: NotRequired[str]
    paths: list[str]
    merge_tests: list[list[str]]
    flakes: list[str]
    flaky_tests: list[str]
    started: str
    pid: int
    proc_start: str
    # The transient unit under builds.slice that holds the gate; older records have none.
    scope: NotRequired[str]
    # True after the one run again that a placement fault or a failure before the first test step allows.
    placement_retry: NotRequired[bool]
    # False when the gate ended before its first test step; older records have none (L2915).
    tests_started: NotRequired[bool]
    result: Literal["pending", "green", "red", "blocked"]
    detail: str
    log: str


_held_record_locks: ContextVar[frozenset[Path]] = ContextVar("held_record_locks", default=frozenset())


@contextmanager
def record_lock(path: Path) -> Generator[None]:
    held = _held_record_locks.get()
    if path in held:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        token = _held_record_locks.set(held | {path})
        try:
            yield
        finally:
            _held_record_locks.reset(token)


def read_record(path: Path) -> AfterMergeGateRecord:
    raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    if not isinstance(raw, dict):
        raise ValueError(f"invalid after-merge gate record: {path}")
    return cast(AfterMergeGateRecord, cast(object, raw))


def save_record(path: Path, record: AfterMergeGateRecord) -> None:
    write_text_atomic(path, json.dumps(record, indent=2) + "\n")


def same_gate_runner(first: AfterMergeGateRecord, second: AfterMergeGateRecord) -> bool:
    return (first["tip"], first["pid"], first["proc_start"]) == (second["tip"], second["pid"], second["proc_start"])


def send_result(path: Path, record: AfterMergeGateRecord, lookup: Callable[[str], str] | None = None) -> None:
    """Deliver each pending notice to the current recipient. Save each successful delivery."""
    with record_lock(path):
        current = read_record(path)
        if not same_gate_runner(current, record) or current["result"] == "pending":
            print("after-merge gate delivery superseded; no notice sent", flush=True)
            return
        text = (f"After-merge gate {current['result']}: {current['unit']}; tip {current['tip']}; "
                + f"{current['detail']}; log {current['log']}")
        script = tool("send.py", session_send.default_send_script(), "MERGE_CHECKPOINT_SEND")
        recipients: tuple[Recipient, ...] = (
            ("showrunner",) if current["result"] == "green" else ("unit", "showrunner"))
        bypass = current.get("bypass") if current["result"] != "green" else None
        if bypass:
            recipients = (*recipients, "producer")
            text += "\n" + bypass["commands"]
        delivered = current.get("delivered_to", [])
        current["delivered_to"] = delivered
        for recipient in recipients:
            if recipient in delivered:
                continue
            for attempt in (1, 2):
                try:
                    members = staff.snapshot().rows_by_id
                    owner = members[staff.StaffId(current["owner_id"])]
                    target = members[staff.StaffId(current["unit_id"])] if recipient == "unit" else owner
                    if recipient == "producer" and bypass:
                        if not bypass["producer"] or staff.StaffId(bypass["producer"]) not in members:
                            bypass["producer"] = lookup(bypass.get("item", "")) if lookup else ""
                            if not bypass["producer"] or staff.StaffId(bypass["producer"]) not in members:
                                error_text = f"Cannot find the List producer for {bypass.get('item', '')}."
                                if error_text not in current["detail"]:
                                    current["detail"] += " " + error_text
                                save_record(path, current)
                                raise ValueError(error_text)
                        target = members[staff.StaffId(bypass["producer"])]
                    address = f"staff:{target.id}"
                    result = subprocess.run(
                        session_send.send_argv("--to", address, "--from", owner.name, "--text", text, send_script=Path(script), urgent=bypass is not None),
                        capture_output=True, text=True, check=False, env=session_send.notice_environment(),
                    )
                    if result.returncode:
                        outcome = send_outcome(result.returncode, result.stdout)
                        if isinstance(outcome, ConfirmedSendOutcome) and outcome.header.state is SendState.UNCERTAIN:
                            # cargo-courier keeps the message, so a second try can make a second copy.
                            print(f"after-merge gate send {recipient}: no second try: {' '.join(result.stdout.splitlines())}", flush=True)
                            break
                        raise ValueError(failure_detail(result))
                    delivered.append(recipient)
                    save_record(path, current)
                    break
                except (OSError, ValueError, KeyError, staff.StaffRefused) as error:
                    print(f"after-merge gate send {recipient} attempt {attempt} failed: {error}", flush=True)


def complete_gate(path: Path, record: AfterMergeGateRecord, result: Literal["green", "red", "blocked"], detail: str, *,
                  lookup: Callable[[str], str], tests_started: bool | None = None) -> bool:
    """Save the result and send its notice. Return False when another gate runner superseded this one."""
    with record_lock(path):
        current = read_record(path)
        if not same_gate_runner(current, record):
            print("after-merge gate completion superseded; no result saved or notice sent", flush=True)
            return False
        current["result"] = result
        current["detail"] = " ".join(detail.splitlines())
        if tests_started is not None:
            current["tests_started"] = tests_started
        save_record(path, current)
    send_result(path, current, lookup)
    return True
