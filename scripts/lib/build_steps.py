"""Read the display names, prose names and descriptions of build steps."""
from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath
from types import MappingProxyType

from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, HAND_MADE as HAND_MADE, GateJobNotRecorded, StepJob as StepJob
from scripts.build_queue.snapshot_codec import RAW_ID, public_queue_text
from scripts.buildlog.parse import CARGO_BUILD_VERBS, CI_CARGO_FRONT, cargo_front_call
from scripts.lib import conf, process_lineage
from scripts.lib.proc_text import read_proc_text


@dataclass(frozen=True)
class StepNames:
    settings: Mapping[str, str]

    def _setting(self, section: str, step: str, default: str = "") -> str:
        key = f"{section}.{step}"
        return self.settings.get(key, self.settings.get(key.replace("-", "_"), default))

    def shown(self, step: str) -> str:
        return self._setting("names", step, step)

    def queue_name(self, step: str) -> str:
        """Use the configured gate name or the recognized form of another step."""
        if step == "gate":
            return public_queue_text(self.shown(step)) or step
        display = QUEUE_STEP_DISPLAY.get(step, step.replace("-", " "))
        if step == "run":
            return display
        return display if " ".join(self.shown(step).split()) == display else step

    def prose(self, step: str) -> str:
        return self.settings.get(f"prose.{step}", self.shown(step))

    def about(self, job: StepJob) -> str:
        """Describe the job when a template applies."""
        template = self._setting("about", job.step)
        return template.format(branch=job.branch, modules=job.modules)

    def changes(self, job: StepJob) -> str:
        """Name the branch the job changes, or return empty text when the job only tests."""
        template = self.settings.get(f"changes.{job.step}", "")
        return template.format(branch=job.branch)


@dataclass(frozen=True)
class OtherCommand:
    """A command outside the gate and verify.sh routes."""


OTHER_COMMAND = OtherCommand()


@dataclass(frozen=True)
class CopiesRunCommand:
    """The source and command of a copies.py run."""

    source: str
    arguments: tuple[str, ...]


@dataclass(frozen=True)
class FastTrackGateCommand:
    """The gate command and its inputs on the fast-track placement owner."""

    source: str
    commit: str
    owner: str
    limit_seconds: str
    arguments: tuple[str, ...]


@dataclass(frozen=True)
class CommandUnreadable:
    """The process command is unavailable for this lifetime."""

    error: str


@dataclass(frozen=True)
class VerifyCommand:
    """The arguments that verify.sh reads for this command."""

    arguments: tuple[str, ...]


def verify_command(argv: Sequence[str]) -> VerifyCommand | OtherCommand:
    """Read verify arguments through the same interpreter rules as command_job."""
    program = parse_command_program(argv)
    if isinstance(program, OtherCommand) or program[0] != "verify.sh":
        return OTHER_COMMAND
    return VerifyCommand(tuple(program[1]))


def shell_function(source: str, name: str) -> str:
    """Read one function from shell source."""
    match = re.search(
        rf"(?ms)^{re.escape(name)}\(\) (?:(?P<brace>\{{)|\()\n.*?^(?(brace)\}}|\))",
        source,
    )
    if match is None:
        raise AssertionError(f"missing shell function: {name}")
    return match.group(0)


def shell_functions(path: Path, *names: str) -> str:
    """Return shell functions in the requested dependency order."""
    if not names:
        raise ValueError("At least one shell function name is required")
    source = path.read_text(encoding="utf-8")
    return "".join(shell_function(source, name) + "\n" for name in names)


def command_program(argv: Sequence[str]) -> str:
    """Name the script after interpreter arguments."""
    program = parse_command_program(argv)
    return "" if isinstance(program, OtherCommand) else program[0]



SCRIPT_SUFFIXES = frozenset({".awk", ".bash", ".fish", ".js", ".lua", ".mjs", ".pl", ".ps1", ".py", ".rb",
                             ".sh", ".ts", ".zsh"})
VERIFY_VERBS = frozenset({"check", "test", "lint", "doc", "build", "example", "final", "example-test"})
RECORDED_VERBS = VERIFY_VERBS | CARGO_BUILD_VERBS | {"cargo", "fmt", "sweep", "taplo", "rust-analyzer",
    "gate", "integrate", "test-all", "pre-merge-test", "test-modules",
    "test-affected", "test-nightly", "fast-track", "toolchain-trial", "promote", HAND_MADE.step}
QUEUE_STEP_DISPLAY = {"run": "cargo run", "test-modules": "test named", "pre-merge-test": "pre-merge test",
                      HAND_MADE.step: "hand made"}
GATE_SCRIPTS = frozenset({"gate.py"})
GATE_STEPS = frozenset({"gate", "test-affected"})
# These steps compile or format and run no program, or they record their test start (nextest).
# A memory chart can name each part of their run.
MEMORY_CHART_STEPS = CARGO_BUILD_VERBS - {"run", "r", "test", "t", "bench", "miri"} | {"fmt"}
# A known AWS fault prevented a verdict. Request placement after settlement.
GATE_MACHINE_FAILURE_STATUS = 75
# The assigned target started no tests. A claim failure can allow the queue to place the gate again.
GATE_PRELAUNCH_REFUSED_STATUS = 79
# The assigned target could have started tests and supplied no verdict.
GATE_RESULT_UNKNOWN_STATUS = 80
GATE_UNSETTLED_LAUNCH_STATUS = GATE_RESULT_UNKNOWN_STATUS
MAC_LINUX_PRELAUNCH_REFUSED_STATUS = GATE_PRELAUNCH_REFUSED_STATUS
CLAIM_FAILURE_SUFFIX = ".claim-failure"
IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def queue_identifier(text: str) -> bool:
    """Accept a package or repository name."""
    return bool(IDENTIFIER.fullmatch(text)) and not RAW_ID.search(text)


def is_recorded_step(text: str) -> bool:
    """Accept a build verb with or without a package name."""
    verb, _, package = text.partition(" ")
    return verb in RECORDED_VERBS and (not package or queue_identifier(package))


def script_file(word: str) -> bool:
    """Recognize a script path in a recorded command."""
    return bool(re.fullmatch(r"[\w./~+-]+", word)) and PurePath(word).suffix in SCRIPT_SUFFIXES


def command_script(argv: Sequence[str]) -> str:
    """Return the script file argument, if the command runs one."""
    program = parse_command_program(argv, keep_path=True)
    return program[0] if not isinstance(program, OtherCommand) and script_file(program[0]) else ""

def _option_values(arguments: Sequence[str], name: str) -> Iterator[str]:
    for index, argument in enumerate(arguments):
        if argument == name and index + 1 < len(arguments):
            yield arguments[index + 1]
        elif argument.startswith(name + "="):
            yield argument.split("=", 1)[1]


def _option(arguments: Sequence[str], name: str) -> str:
    return next(_option_values(arguments, name), "")


def _count(arguments: Sequence[str], name: str) -> int:
    return sum(1 for argument in arguments if argument == name or argument.startswith(name + "="))


def gate_local_only_flag(arguments: Sequence[str]) -> str | None:
    """Return the gate option that requires the local provider."""
    if "--promote-only" in arguments:
        return "--promote-only"
    return None


# A program that runs the script named after its options.
INTERPRETER = re.compile(r"python[0-9.]*|py|bash|sh")
# Interpreter options that take the next argument, or the rest of their cluster, as their value.
VALUE_OPTIONS = frozenset("XW")
LONG_VALUE_OPTIONS = frozenset({"--check-hash-based-pycs", "--init-file", "--rcfile"})


def parse_command_program(argv: Sequence[str], *, keep_path: bool = False) -> tuple[str, Sequence[str]] | OtherCommand:
    """Return the program name and arguments after Python or shell interpreter options.

    Return OtherCommand for inline code, standard input, or a missing program.
    """
    index = 0
    while index < len(argv):
        name = PurePath(argv[index]).name
        if not INTERPRETER.fullmatch(name):
            return (argv[index] if keep_path else name), argv[index + 1:]
        index += 1
        while index < len(argv) and argv[index].startswith("-"):
            option = argv[index]
            index += 1
            if option == "-":
                return OTHER_COMMAND
            if option.startswith("--"):
                index += 1 if option in LONG_VALUE_OPTIONS else 0
                continue
            for position, flag in enumerate(option[1:], start=2):
                rest = option[position:]
                if flag == "c":
                    return OTHER_COMMAND
                if flag == "m":
                    module = rest or (argv[index] if index < len(argv) else "")
                    if not module or keep_path:
                        return OTHER_COMMAND
                    return module.rsplit(".", 1)[-1] + ".py", argv[index + (0 if rest else 1):]
                if flag in VALUE_OPTIONS:
                    index += 0 if rest else 1
                    break
    return OTHER_COMMAND


def _verify_step(arguments: Sequence[str]) -> StepJob | OtherCommand:
    """verify.sh takes --session-dir <dir> before its command."""
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        index += 1 if "=" in arguments[index] else 2
    return StepJob(arguments[index]) if index < len(arguments) else OTHER_COMMAND


# `copies.py basedpyright` type checks this branch when it names none.
TYPE_CHECK_BRANCH = "main"


def type_check_command(branch: str, production: str) -> tuple[str, ...]:
    """Build the gate command for the scheduled type check."""
    return ("./scripts/lib/py", "scripts/production/gate.py", "--types-only", "--nightly-report",
            "--merge-branch", branch, "--production", production, "--repo", "{tree}")


def copies_run_command(argv: Sequence[str]) -> CopiesRunCommand | OtherCommand:
    """Read the command that the copies.py process supervises."""
    program = parse_command_program(argv)
    if isinstance(program, OtherCommand) or program[0] != "copies.py" or not program[1]:
        return OTHER_COMMAND
    arguments = program[1]
    if arguments[0] == "basedpyright":
        source, production = _option(arguments, "--repo"), _option(arguments, "--production")
        command = type_check_command(_option(arguments, "--branch") or TYPE_CHECK_BRANCH, production)
        return CopiesRunCommand(source, command) if source and production else OTHER_COMMAND
    if arguments[0] not in ("run", "gate-step"):
        return OTHER_COMMAND
    if "--" not in arguments:
        return OTHER_COMMAND
    separator = arguments.index("--")
    source = _option(arguments[:separator], "--repo")
    return CopiesRunCommand(source, tuple(arguments[separator + 1:])) if source else OTHER_COMMAND


def fast_track_gate_command(argv: Sequence[str]) -> FastTrackGateCommand | OtherCommand:
    """Read the gate command from the fast-track placement owner."""
    program = parse_command_program(argv)
    if isinstance(program, OtherCommand) or program[0] != "fast_track.py" or len(program[1]) < 9:
        return OTHER_COMMAND
    action, source, commit, owner, limit_seconds, separator, *arguments = program[1]
    if action != "check-gate" or separator != "--" or arguments[:3] != [
            "./scripts/lib/py", "scripts/production/gate.py", "--tests-only"]:
        return OTHER_COMMAND
    return FastTrackGateCommand(source, commit, owner, limit_seconds, tuple(arguments))


def build_call_arguments(argv: Sequence[str]) -> Sequence[str]:
    """Read the Cargo or gate command from recorded arguments."""
    program = parse_command_program(argv)
    if isinstance(program, OtherCommand):
        return ()
    name, arguments = program
    if name == "queue_place.py" and arguments and arguments[0] == "admit":
        separator = next((index for index, word in enumerate(arguments) if word == "--"), None)
        return build_call_arguments(arguments[separator + 1:]) if separator is not None else ()
    if name == CI_CARGO_FRONT:
        return ("cargo", *cargo_front_call(arguments).arguments)
    if name == "cargo-tile-real":
        return ("cargo", *arguments)
    if name in ("cargo", "cargo-nextest") or name in GATE_SCRIPTS:
        return (name, *arguments)
    return ()


def process_arguments(process: Path) -> list[str]:
    """Read the arguments of a process from procfs."""
    return [word for word in read_proc_text(process / "cmdline").split("\0") if word]


def live_process_arguments(process: Path, start_time: str) -> list[str] | CommandUnreadable:
    """Read arguments from the recorded process lifetime."""
    try:
        argv = process_arguments(process)
        fields = read_proc_text(process / "stat").rsplit(") ", 1)[1].split()
        if fields[19] == start_time and fields[0] not in ("Z", "X"):
            return argv
    except (OSError, ValueError, IndexError) as error:
        return CommandUnreadable(str(error))
    return CommandUnreadable("the process lifetime ended")


def _gate_command(argv: Sequence[str]) -> Sequence[str]:
    copied = copies_run_command(argv)
    supervisor = fast_track_gate_command(argv) if isinstance(copied, OtherCommand) else copied
    return supervisor.arguments if not isinstance(supervisor, OtherCommand) else argv


def gate_job_from_process(step: str, process: Path, *, start_time: str = "",
                          include_landing: bool = False) -> StepJob | OtherCommand | CommandUnreadable:
    """Read the gate job from the gate process or its supervisor."""
    if step not in GATE_STEPS:
        return OTHER_COMMAND
    try:
        argv = live_process_arguments(process, start_time) if start_time else process_arguments(process)
    except OSError as error:
        return CommandUnreadable(str(error))
    if isinstance(argv, CommandUnreadable):
        return argv
    command = _gate_command(argv)
    if command_program(command) not in GATE_SCRIPTS:
        return OTHER_COMMAND
    return process_command_job(command, process, start_time=start_time) if include_landing else command_job(command)


def process_command_job(argv: Sequence[str], process: Path, *, start_time: str = "") -> StepJob | OtherCommand:
    """Name a gate test as a pre-merge test if a verified ancestor runs the land."""
    job = command_job(argv)
    if (not isinstance(job, StepJob) or job.step not in ("test-all", "test-modules")
            or command_program(argv) != "gate.py"):
        return job

    if not process.name.isdecimal():
        return job
    pid = int(process.name)
    proc = process.parent
    lineage = process_lineage.read_caller_lineage(proc, pid, start_time or process_lineage.process_start_time(pid, proc))
    if not isinstance(lineage, process_lineage.ConfirmedCallerLineage):
        return job
    from scripts.production import land_runs

    if not isinstance(land_runs.merge_land(proc, lineage.processes), land_runs.NoMergeLand):
        return StepJob("pre-merge-test")
    return job


def current_command_job(argv: Sequence[str]) -> StepJob | OtherCommand:
    """Name the job that this process will start."""
    proc = Path(os.environ.get("VERIFY_PROC_ROOT", "/proc"))
    return process_command_job(argv, proc / str(os.getpid()))


def _test_job(arguments: Sequence[str], *, affected: bool) -> StepJob:
    """A gate test runs all modules by default. Targeted tests select affected modules unless --full is set."""
    modules = _count(arguments, "--module")
    if modules:
        return StepJob("test-modules", modules=modules)
    return StepJob("test-affected" if affected and "--full" not in arguments else "test-all")


def gate_trace_arguments(job: StepJob, argv: Sequence[str]) -> tuple[str, ...]:
    """Group module traces by selection. Use the recorded count if the command lacks names."""
    if job.step != "test-modules":
        return ()
    program = parse_command_program(_gate_command(argv))
    if not isinstance(program, OtherCommand) and program[0] in GATE_SCRIPTS:
        names = tuple(sorted(_option_values(program[1], "--module")))
        if names and len(names) == job.modules:
            return names
    return (f"--module-count={job.modules}",)


def command_job(argv: Sequence[str]) -> StepJob | OtherCommand:
    """Name the job of a gate or verify.sh command."""
    program = parse_command_program(argv)
    if isinstance(program, OtherCommand):
        return program
    name, arguments = program
    if name == "verify.sh":
        return _verify_step(arguments)
    if name not in GATE_SCRIPTS:
        return OTHER_COMMAND
    if "--affected" in arguments:
        return _test_job(arguments, affected=True)
    branch = _option(arguments, "--merge-branch")
    if "--types-only" in arguments:
        return StepJob("test-nightly", branch=branch)
    if "--promote-only" in arguments:
        return StepJob("promote", branch=branch)
    if "--tests-only" in arguments:
        return _test_job(arguments, affected=False)
    return StepJob("integrate", unit=_option(arguments, "--unit"), branch=branch)


def runs_tests(command: Sequence[str]) -> bool:
    """Identify test steps in a direct command or a copy."""
    copied = copies_run_command(command)
    inner = copied.arguments if isinstance(copied, CopiesRunCommand) else command
    job = command_job(inner)
    return isinstance(job, StepJob) and any(
        part in ("test", "test-all", "test-modules", "test-affected", "final", "example-test")
        for part in job.step.split(","))


def gate_job_for_command(argv: Sequence[str]) -> StepJob | GateJobNotRecorded:
    job = command_job(argv)
    return job if isinstance(job, StepJob) else GATE_JOB_NOT_RECORDED


# Show each step as the queue records it, for a caller that reads no configuration.
RECORDED_STEP_NAMES = StepNames(MappingProxyType({}))


def read_step_names() -> StepNames:
    return StepNames(MappingProxyType(conf.read_or_repository("build_steps").values()))
