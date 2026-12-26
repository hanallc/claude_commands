"""Read build activity and prepare rows for the Builds page."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field as dataclass_field
from functools import cached_property
from enum import Enum
import os
import inspect
import logging
import re
import shlex
import json
from pathlib import Path
import subprocess
import time
from typing import cast

from scripts.build_queue.scope_activity import ScopeProcesses, LiveBuildRun, NotServiceSlice
from scripts.build_queue import admission_protocol as wire, cloud_progress, progress_profile, rustc_cpu
from scripts.build_queue.admission_wire import ReservedCloudSlot, WaitingForCloudSlot, cloud_queue_time
from scripts.build_queue.admission_records import (reason_phrase as reason_phrase, behind_place as behind_place,
    eligible_head_position as eligible_head_position)
from scripts.build_queue.queue_evidence import step_labels as step_labels
from scripts.build_queue.queue_lines import Line, Span
from scripts.buildlog.parse import CARGO_BUILD_VERBS, cargo_subcommand
from scripts.lib import cargo_target_config, conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.build_steps import StepNames, command_script, read_step_names
from scripts.mac_test import mac_cpu
from scripts.build_queue import admission_records
from scripts.message.unit_labels import UnitLabels
from scripts.message import unit_labels


@dataclass(frozen=True)
class MacBuilding:
    """No test executable runs in this build's process tree."""


@dataclass(frozen=True)
class MacTesting:
    test_pid: int


@dataclass(frozen=True)
class MacTestingCounter:
    counter: progress_profile.ProgressCounter


@dataclass(frozen=True)
class MacStageUnavailable:
    """No process reading supplies the build stage."""


MacBuildStage = MacBuilding | MacTesting | MacTestingCounter | MacStageUnavailable


@dataclass(frozen=True)
class MacMemoryUnavailable:
    """No resident memory reading exists for this process tree."""


@dataclass(frozen=True)
class MacCpuUnavailable:
    """No exact CPU reading exists: cargo does not use sccache_cpu, or a process could not be read."""


@dataclass(frozen=True)
class MacJobsUnavailable:
    """The command does not specify a positive jobs value."""


class MacBuildOrigin(Enum):
    CI = "ci"
    NON_CI = "non-ci"
    UNKNOWN = "unknown"


class MacGateLabel(Enum):
    USER = "user"
    PLACEMENT = "placement"
    CI = "hana-ci"
    UNPLACED = "unplaced"
    UNAVAILABLE = "unavailable"


def parse_gate_label(wire: str) -> MacGateLabel:
    if wire.startswith("placement "):
        return MacGateLabel.PLACEMENT
    return next((label for label in MacGateLabel if label.value == wire), MacGateLabel.UNAVAILABLE)


@dataclass(frozen=True)
class MacScriptSource:
    program: str


@dataclass(frozen=True)
class MacBuild:
    pid: int
    folder: str
    started_at: float
    command: str = ""
    repository: str = ""
    stage: MacBuildStage = MacStageUnavailable()
    resident_bytes: int | MacMemoryUnavailable = MacMemoryUnavailable()
    jobs: int | MacJobsUnavailable = MacJobsUnavailable()
    counter: progress_profile.ProgressCounter | progress_profile.NoCounter = progress_profile.NoCounter()
    recorded_unit: str = ""
    session: str = ""
    origin: MacBuildOrigin = MacBuildOrigin.UNKNOWN
    ci_runner: str = ""
    ci_job: str = ""
    gate_label: MacGateLabel = MacGateLabel.UNAVAILABLE
    gate_placement: str = ""
    verify_call_id: str = ""
    terminal: bool = False
    script_source: MacScriptSource | None = None
    cpu_seconds: float | MacCpuUnavailable = MacCpuUnavailable()
    github_run: admission_records.CiGitHubRun = admission_records.GITHUB_RUN_NOT_RECORDED

    @property
    def source_name(self) -> str:
        if self.terminal:
            return "terminal"
        if self.script_source is not None:
            return "script · " + Path(self.script_source.program).name
        return ""


@dataclass(frozen=True)
class UnplacedMacRun:
    """One Mac process that compiles with no queue placement."""
    pid: int
    started_at: float
    command: str


def unplaced_run_record(run: UnplacedMacRun) -> dict[str, object]:
    return {"pid": run.pid, "started_at": run.started_at, "command": run.command}


def unplaced_run_from_record(row: dict[str, object]) -> UnplacedMacRun:
    return UnplacedMacRun(int(cast(int, row["pid"])), float(cast(float, row["started_at"])), str(row["command"]))


@dataclass(frozen=True)
class MacBuildReading:
    read_at: float
    builds: tuple[MacBuild, ...]
    error: str = ""
    unplaced_runs: tuple[UnplacedMacRun, ...] = ()
    home: str = ""
    cpu: mac_cpu.MacCpuReading = dataclass_field(default_factory=mac_cpu.MacCpuReading)


def mac_reading_path() -> Path:
    """Use the feed folder for the shared periodic Mac reading."""
    folder = Path(os.path.expandvars(conf.read("memory_feed").text("output_folder"))).expanduser()
    return folder / "mac-builds.json"


def mac_activity_refresh_seconds() -> int:
    return conf.read("memory_feed").whole("mac_activity_refresh_seconds")


def mac_command_jobs(command: str) -> int | MacJobsUnavailable:
    match = re.search(r"(?:^|\s)(?:-j\s*|--(?:jobs|test-threads)(?:=|\s+))([0-9]+)(?:\s|$)", command)
    return int(match[1]) if match and int(match[1]) > 0 else MacJobsUnavailable()


def cargo_step(words: Sequence[str]) -> str:
    """Name the cargo subcommand or the compiler that the words start, or "" for another program."""
    for index, word in enumerate(words):
        name = Path(word).name
        if name == "cargo":
            return cargo_subcommand(words[index + 1:]) or "cargo"
        if name == "cargo-nextest":
            return "nextest"
        if name == "rustc":
            return "rustc"
    return ""


def compiles(command: str) -> bool:
    """Tell a build from a command such as cargo fmt. A direct rustc call compiles when it names a source file."""
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    step = cargo_step(words)
    if step == "rustc" and not any(Path(word).name == "cargo" for word in words):
        return any(word.endswith(".rs") for word in words)
    return step in CARGO_BUILD_VERBS


def runs_to_report(unplaced: Iterable[UnplacedMacRun], builds: Iterable[MacBuild]) -> tuple[UnplacedMacRun, ...]:
    """Keep each compiling run with no placement, and add each build that a program under launchd started."""
    scripts = (UnplacedMacRun(build.pid, build.started_at, build.command)
               for build in builds if build.script_source is not None)
    runs = {(run.pid, run.started_at): run for run in (*unplaced, *scripts) if compiles(run.command)}
    return tuple(sorted(runs.values(), key=lambda run: (run.started_at, run.pid)))


def mac_command_step(build: MacBuild) -> tuple[str, str]:
    try:
        words = shlex.split(build.command)
    except ValueError:
        words = []
    step = cargo_step(words) or command_script(words)
    if step in ("", "cargo") and isinstance(build.stage, (MacTesting, MacTestingCounter)):
        step = "test"
    package = ""
    for index, word in enumerate(words):
        if word in ("-p", "--package") and index + 1 < len(words):
            package = words[index + 1]
            break
        if word.startswith("--package="):
            package = word.removeprefix("--package=")
            break
        if word.startswith("-p") and len(word) > 2:
            package = word[2:]
            break
    return step, package


def gate_label_text(build: MacBuild) -> str:
    """Serialize the gate identity for records. Keep placement ids out of visible names."""
    if build.gate_label == MacGateLabel.PLACEMENT and build.gate_placement:
        return "placement " + build.gate_placement
    return "" if build.gate_label == MacGateLabel.UNAVAILABLE else build.gate_label.value


def mac_build_record(build: MacBuild) -> dict[str, object]:
    source = build.script_source
    return {"pid": build.pid, "folder": build.folder, "started_at": build.started_at,
            "command": build.command, "repository": build.repository,
            "test_pid": build.stage.test_pid if isinstance(build.stage, MacTesting) else
                0 if isinstance(build.stage, MacBuilding) else -1,
            "resident_bytes": build.resident_bytes if isinstance(build.resident_bytes, int) else -1,
            "cpu_seconds": build.cpu_seconds if isinstance(build.cpu_seconds, float) else -1.0,
            "counter": {"phase": build.counter.phase, "done": build.counter.done, "total": build.counter.total}
                if isinstance(build.counter, progress_profile.ProgressCounter) else {},
            "recorded_unit": build.recorded_unit, "session": build.session, "origin": build.origin.value,
            "ci_runner": build.ci_runner, "ci_job": build.ci_job, "gate_label": gate_label_text(build),
            "github_run": {"repository": build.github_run.repository, "run_id": build.github_run.run_id,
                           "attempt": build.github_run.attempt}
                if isinstance(build.github_run, admission_records.GitHubRun) else {},
            "verify_call_id": build.verify_call_id, "terminal": build.terminal,
            "script_source": {"program": source.program} if source is not None else None}


def mac_build_from_record(row: dict[str, object]) -> MacBuild:
    test_pid = int(cast(int, row["test_pid"]))
    resident = int(cast(int, row["resident_bytes"]))
    cpu = float(cast(float, row.get("cpu_seconds", -1.0)))
    command = str(row["command"])
    session = str(row.get("session") or row.get("launcher_session") or "")
    counter_data = cast(dict[str, object], row["counter"])
    counter = progress_profile.ProgressCounter(str(counter_data["phase"]), int(cast(int, counter_data["done"])),
        int(cast(int, counter_data["total"]))) if counter_data else progress_profile.NoCounter()
    stage = MacTesting(test_pid) if test_pid > 0 else MacBuilding() if test_pid == 0 else MacStageUnavailable()
    if isinstance(counter, progress_profile.ProgressCounter) and counter.phase.startswith("test:"):
        stage = MacTestingCounter(counter)
    source = cast(dict[str, object] | None, row.get("script_source"))
    script_source = MacScriptSource(str(source["program"])) if source else None
    github_run = cast(dict[str, object], row.get("github_run") or {})
    return MacBuild(int(cast(int, row["pid"])), str(row["folder"]), float(cast(float, row["started_at"])),
                    command, str(row["repository"]), stage,
                    resident if resident >= 0 else MacMemoryUnavailable(), mac_command_jobs(command), counter,
                    str(row["recorded_unit"]), session,
                    MacBuildOrigin(str(row.get("origin", MacBuildOrigin.UNKNOWN.value))),
                    str(row.get("ci_runner", "")), str(row.get("ci_job", "")),
                    parse_gate_label(str(row.get("gate_label", ""))),
                    str(row.get("gate_label", "")).removeprefix("placement ")
                    if str(row.get("gate_label", "")).startswith("placement ") else "",
                    str(row.get("verify_call_id", "")), row.get("terminal") is True, script_source,
                    cpu if cpu >= 0 else MacCpuUnavailable(),
                    admission_records.parse_github_run(*(str(github_run.get(name, ""))
                                                         for name in ("repository", "run_id", "attempt"))))


def mac_build_reading(text: str) -> MacBuildReading:
    data = cast(dict[str, object], json.loads(text))
    rows = cast(list[dict[str, object]], data["builds"])
    return MacBuildReading(float(cast(float, data["read_at"])), tuple(mac_build_from_record(row) for row in rows),
                           str(data.get("error", "")), tuple(unplaced_run_from_record(row)
                               for row in cast(list[dict[str, object]], data.get("unplaced_runs", []))),
                           str(data.get("home", "")), mac_cpu.reading_from_record(data.get("cpu")))


def read_mac_builds() -> MacBuildReading:
    """Read the cached Mac activity without a network call."""
    try:
        return mac_build_reading(mac_reading_path().read_text())
    except (OSError, ValueError, TypeError, KeyError) as error:
        logging.getLogger(__name__).warning("Mac reading unavailable: %s", error)
        return MacBuildReading(0, (), "Mac reading unavailable")


def mac_reading_status(reading: MacBuildReading, now: float) -> str:
    """Return the status for a missing or old Mac reading."""
    if reading.read_at == 0:
        return "Mac not read yet"
    elapsed = max(0, now - reading.read_at)
    if not reading.error and elapsed <= 2 * mac_activity_refresh_seconds():
        return ""
    return f"Mac reading is old · age {duration_text(elapsed)}"


def rustc_cpu_source() -> str:
    """The parts of rustc_cpu that the Mac reading runs: its records and the cargo config check."""
    constants = f"RECORDS_FOLDER = {rustc_cpu.RECORDS_FOLDER!r}\nWRAPPER = {rustc_cpu.WRAPPER!r}\n"
    return constants + "".join(inspect.getsource(function) for function in (
        rustc_cpu.cargo_record_name, rustc_cpu.records_folder, rustc_cpu.recorded_seconds, rustc_cpu.wrapper_active))


def mac_build_script(previous_ticks: mac_cpu.HostCpuTicks | mac_cpu.HostCpuNotReported =
                     mac_cpu.HOST_CPU_NOT_REPORTED) -> str:
    """Read cargo tile registrations and process trees in one SSH call."""
    return ("python3 - <<'MAC_READING'\n" + inspect.getsource(cargo_target_config) + rustc_cpu_source()) + r'''
import ctypes
from functools import cache
import json
import re
import struct
import sys
import os
from pathlib import Path
import shlex
import subprocess
import time
import tomllib

CAPTURE_ROOT = Path("/tmp/cargo-tile")


class RusageInfo(ctypes.Structure):
    # rusage_info_v2 from <sys/resource.h>. The times are in mach absolute time units.
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(name, ctypes.c_uint64) for name in (
        "user", "system", "pkg_idle_wakeups", "interrupt_wakeups", "pageins", "wired_size", "resident_size",
        "phys_footprint", "start", "exit", "child_user", "child_system", "child_pkg_idle_wakeups",
        "child_interrupt_wakeups", "child_pageins", "child_elapsed", "disk_read", "disk_written")]


@cache
def rusage_reader():
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    library.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    library.proc_pid_rusage.restype = ctypes.c_int
    timebase = (ctypes.c_uint32 * 2)()
    ctypes.CDLL("/usr/lib/libSystem.dylib").mach_timebase_info(timebase)
    return library, timebase[0] / timebase[1] / 1e9


def process_cpu_seconds(pid):
    """Own CPU time plus the time of reaped children. None when the process cannot be read."""
    library, scale = rusage_reader()
    info = RusageInfo()
    if library.proc_pid_rusage(pid, 2, ctypes.byref(info)):
        # A process that ended after ps adds its time to its parent when the parent reaps it.
        return 0.0 if ctypes.get_errno() == errno.ESRCH else None
    return (info.user + info.system + info.child_user + info.child_system) * scale


def build_cpu_seconds(members, cpu_records):
    """The CPU seconds of the build's processes and of the compiles sccache ran for them; -1 when not exact."""
    total = 0.0
    for member in members:
        seconds = process_cpu_seconds(member)
        if seconds is None:
            return -1.0
        total += seconds + recorded_seconds(cpu_records, cargo_record_name(member))
    return total


def drop_ended_records(cpu_records, processes):
    """A record of a cargo that ended must not count for a later cargo with the same pid."""
    for record in cpu_records.glob("cargo-*.cpu"):
        pid = record.stem.removeprefix("cargo-")
        if pid.isdecimal() and int(pid) not in processes:
            try:
                record.unlink()
            except OSError:
                pass

def output(arguments):
    return subprocess.check_output(arguments, text=True, stderr=subprocess.DEVNULL,
                                   env=dict(os.environ, LC_ALL="C"), timeout=4)


def read_processes():
    rows = {}
    for line in output(["ps", "-axww", "-o", "pid=,ppid=,uid=,rss=,etime=,lstart=,comm="]).splitlines():
        fields = line.split(None, 10)
        if len(fields) != 11:
            continue
        pid, parent, uid, rss = map(int, fields[:4])
        try:
            born = int(time.mktime(time.strptime(" ".join(fields[5:10]), "%a %b %d %H:%M:%S %Y")))
        except ValueError:
            continue
        rows[pid] = dict(pid=pid, parent=parent, uid=uid, resident_bytes=rss * 1024,
                         started_at=born, executable=fields[10], command="")
    for line in output(["ps", "-axww", "-o", "pid=,args="]).splitlines():
        fields = line.split(None, 1)
        if len(fields) == 2 and int(fields[0]) in rows:
            rows[int(fields[0])]["command"] = fields[1]
    return rows


def read_captures(processes):
    try:
        boot = output(["sysctl", "-n", "kern.bootsessionuuid"]).strip()
    except (OSError, subprocess.SubprocessError):
        return {}
    captures = {}
    for account in CAPTURE_ROOT.glob("[0-9]*"):
        if not account.name.isdecimal() or account.is_symlink():
            continue
        for record in (account / "state/pids").glob("*"):
            try:
                pid_text, generation = record.name.split(".", 1)
                pid = int(pid_text)
                process = processes.get(pid)
                if not process or process["uid"] != int(account.name):
                    continue
                if record.is_symlink() or record.stat().st_size > 65536:
                    continue
                raw = record.read_bytes()
                if not raw.endswith(b"\0"):
                    continue
                fields = raw[:-1].split(b"\0")
                if len(fields) < 8 or fields[0] != b"cargo-tile-v3":
                    continue
                if fields[1].decode() != generation or fields[2].decode() != boot:
                    continue
                if int(fields[3]) != process["started_at"]:
                    continue
                log_name = fields[4].decode()
                if Path(log_name).name != log_name:
                    continue
                folder = fields[5].decode()
                if not Path(folder).is_absolute():
                    continue
                count_at = 7 if not fields[6] or fields[6].startswith(b"/") else 6
                arguments = [word.decode() for word in fields[count_at + 1:]]
                if int(fields[count_at]) != len(arguments):
                    continue
                log = account / log_name
                tail = ""
                if not log.is_symlink():
                    try:
                        with log.open("rb") as stream:
                            stream.seek(max(0, log.stat().st_size - 65536))
                            tail = stream.read(65536).decode(errors="replace")
                    except OSError:
                        pass
                captures[pid] = dict(folder=folder, command=shlex.join(["cargo", *arguments]), progress_tail=tail)
            except (OSError, ValueError, UnicodeError, IndexError):
                continue
    return captures


def project_record(folder):
    try:
        tree = Path(folder).resolve()
        for parent in (tree, *tree.parents):
            for name in (".copy-record.json", ".scratch.json", ".gate.json", ".gate-copy.json"):
                record = parent / name
                try:
                    if record.is_symlink() or record.stat().st_size > 65536:
                        continue
                    values = json.loads(record.read_text())
                    owner = values.get("owner_unit", values.get("owner", ""))
                    session = values.get("session", values.get("holder_session", ""))
                    repo = values.get("repo", "")
                    if name == ".gate-copy.json" and not tree.is_relative_to(parent):
                        continue
                    return dict(recorded_unit=owner if isinstance(owner, str) else "",
                                session=session if isinstance(session, str) else "",
                                repository=repo if isinstance(repo, str) else "")
                except (FileNotFoundError, ValueError, TypeError):
                    continue
            if (parent / ".git").exists():
                break
    except OSError:
        pass
    return dict(recorded_unit="", session="", repository="")


def repository_name(folder):
    try:
        remote = output(["git", "-C", folder, "config", "--get", "remote.origin.url"]).strip()
        for _ in range(8):
            if not remote.startswith("/"):
                break
            remote = output(["git", "-C", remote, "config", "--get", "remote.origin.url"]).strip()
        if "://" in remote or remote.startswith("git@"):
            return remote.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        manifest = tomllib.loads((Path(folder) / "Cargo.toml").read_text())
        package = manifest.get("workspace", {}).get("package", {}) or manifest.get("package", {})
        repository = package.get("repository", "")
        if isinstance(repository, str) and ("://" in repository or repository.startswith("git@")):
            return repository.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    except (OSError, ValueError, TypeError):
        pass
    return ""


def process_environment(pid):
    """Read the selected Cargo, CI, placement, and source fields."""
    if sys.platform != "darwin":
        return {}
    try:
        kernel = ctypes.CDLL(None, use_errno=True)
        kernel.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                                  ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
        kernel.sysctl.restype = ctypes.c_int
        # sysinfo uses CTL_KERN and KERN_PROCARGS2 for the same process observation.
        mib = (ctypes.c_int * 3)(1, 49, pid)
        size = ctypes.c_size_t()
        if kernel.sysctl(mib, 3, None, ctypes.byref(size), None, 0) or not 4 <= size.value <= 2097152:
            return {}
        data = ctypes.create_string_buffer(size.value)
        if kernel.sysctl(mib, 3, data, ctypes.byref(size), None, 0):
            return {}
        return cargo_environment(data.raw[:size.value])
    except (OSError, ValueError, AttributeError):
        return {}


def cargo_environment(data):
    """Keep only the selected environment fields."""
    if len(data) < 4:
        return {}
    argc = struct.unpack_from("i", data)[0]
    if argc < 1:
        return {}
    start = data.find(b"\0", 4)
    if start < 0:
        return {}
    start += 1
    while start < len(data) and data[start] == 0:
        start += 1
    fields = data[start:].split(b"\0")
    selected = {}
    for field in fields[argc:]:
        if not field:
            break
        key, separator, value = field.partition(b"=")
        if separator and key in (b"CARGO_TARGET_DIR", b"CARGO_BUILD_TARGET_DIR", b"CARGO_HOME", b"HOME",
                                 b"RUNNER_NAME", b"GITHUB_JOB", b"GITHUB_REPOSITORY", b"GITHUB_RUN_ID",
                                 b"GITHUB_RUN_ATTEMPT", b"MAC_PLACEMENT", b"BUILDLOG_CALL_ID",
                                 b"CODEX_THREAD_ID", b"CLAUDE_CODE_SESSION_ID", b"HERDR_ENV"):
            selected[os.fsdecode(key)] = os.fsdecode(value)
    return selected


@cache
def observed_environment(pid):
    """Read each process environment once per Mac reading."""
    return process_environment(pid)


def test_output_directories(folder, command, environment, members, processes):
    """Resolve target settings and observed compiler output directories."""
    try:
        arguments = shlex.split(command)
        settings = cargo_folder_settings(arguments, folder, environment)
        if "target-dir" in settings:
            setting = settings["target-dir"]
            target = setting.base / setting.value
        else:
            try:
                target = cargo_workspace_manifest(arguments, folder).parent / "target"
            except (OSError, ValueError, TypeError):
                target = Path(folder) / "target"
        targets = {target.resolve()}
    except (OSError, ValueError, TypeError):
        targets = set()
    outputs = set()
    for member in members:
        try:
            words = shlex.split(processes[member]["command"])
            directory = cargo_path_argument(words, "--out-dir") if "--crate-name" in words else ""
            if directory:
                outputs.add((Path(folder) / directory).resolve())
        except (OSError, ValueError):
            continue
    return targets, outputs


def running_test_pid(pid, folder, command, environment, members, processes):
    targets, outputs = test_output_directories(folder, command, environment, members, processes)
    for member in members:
        try:
            executable = Path(processes[member]["executable"]).resolve()
        except (OSError, RuntimeError):
            continue
        if (executable.parent.name == "deps" and
                not executable.name.startswith(("build-script", "build_script_")) and
                (executable.parent in outputs or any(executable.is_relative_to(target) for target in targets))):
            return member
    return 0


def runner_process(process):
    """Match a GitHub Actions runner by its program name."""
    try:
        words = shlex.split(process["command"])
    except ValueError:
        words = []
    return any(re.sub(r"-[0-9][0-9.-]*$", "", name) in ("Runner.Worker", "Runner.Listener")
               for name in (Path(words[0]).name if words else "", Path(process["executable"]).name))


def build_origin(pid, processes):
    """Identify a build with a GitHub Actions runner ancestor."""
    cursor = pid
    seen = set()
    while cursor in processes and cursor not in seen:
        seen.add(cursor)
        if runner_process(processes[cursor]):
            return "ci"
        cursor = processes[cursor]["parent"]
    return "non-ci"


def direct_build_source(pid, processes):
    """Find the app ancestor or the program that launchd started."""
    cursor = pid
    seen = set()
    while cursor in processes and cursor not in seen and cursor != 1:
        seen.add(cursor)
        process = processes[cursor]
        executable = process["executable"]
        if cursor != pid and ".app/Contents/MacOS/" in executable:
            return dict(terminal=True)
        if process["parent"] == 1 and executable:
            return dict(script_source=dict(program=executable))
        cursor = process["parent"]
    return {}


def read_gate_records():
    records = {}
    for path in (Path.home() / ".local/state/mac-gate/records").glob("[0-9]*"):
        try:
            pid, stamp, label = path.read_text().rstrip("\n").split("\t")
            born = int(time.mktime(time.strptime(stamp, "%a %b %d %H:%M:%S %Y")))
            records[int(pid)] = (born, label)
        except (OSError, ValueError):
            continue
    return records


PLACEMENT_FORM = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")


def gate_label(pid, processes, records, ci_uid):
    """Use the nearest gate record whose start time matches, or the nearest MAC_PLACEMENT."""
    if processes[pid].get("uid") == ci_uid:
        return "hana-ci"
    seen = set()
    while pid in processes and pid not in seen:
        seen.add(pid)
        process = processes[pid]
        record = records.get(pid)
        if record and record[0] == process["started_at"]:
            return record[1]
        # offload.py and mac_queue_run.py set MAC_PLACEMENT; sccache passes it on to the compiler.
        placement = observed_environment(pid).get("MAC_PLACEMENT", "")
        if PLACEMENT_FORM.fullmatch(placement):
            return "placement " + placement
        pid = process["parent"]
    return "unplaced"


def ci_user_id():
    import pwd
    try:
        return pwd.getpwnam("hana-ci").pw_uid
    except KeyError:
        return -1


def unplaced_runs(processes, records, captures):
    """Name each cargo, rustc or cargo tile root with no placement; a compiler under sccache or a build is not a root."""
    roots = {pid for pid, process in processes.items()
             if Path(process["executable"]).name in ("cargo", "rustc", "cargo-nextest")} | set(captures)
    runs = []
    ci_uid = ci_user_id()
    for pid in roots:
        cursor, seen = processes[pid]["parent"], {pid}
        while (cursor in processes and cursor not in seen and cursor not in roots
               and Path(processes[cursor]["executable"]).name != "sccache"):
            seen.add(cursor)
            cursor = processes[cursor]["parent"]
        if cursor in processes and cursor not in seen:
            continue
        if gate_label(pid, processes, records, ci_uid) == "unplaced":
            runs.append(dict(pid=pid, started_at=processes[pid]["started_at"],
                             command=captures.get(pid, processes[pid])["command"]))
    return sorted(runs, key=lambda run: (run["started_at"], run["pid"]))


def read_builds(processes=None, records=None, captures=None, cpu_records=None):
    processes = read_processes() if processes is None else processes
    captures = read_captures(processes) if captures is None else captures
    records = read_gate_records() if records is None else records
    ci_uid = ci_user_id()
    candidates = set(captures)
    for pid, process in processes.items():
        if Path(process["executable"]).name in ("cargo", "cargo-nextest"):
            candidates.add(pid)
    roots = []
    for pid in candidates:
        cursor = processes[pid]["parent"]
        seen = {pid}
        while cursor in processes and cursor not in seen and cursor not in candidates:
            seen.add(cursor)
            cursor = processes[cursor]["parent"]
        if cursor not in candidates:
            roots.append(pid)
    cwd = {}
    if roots:
        try:
            current = 0
            for line in output(["lsof", "-a", "-p", ",".join(map(str, roots)), "-d", "cwd", "-Fpn"]).splitlines():
                if line.startswith("p"):
                    current = int(line[1:])
                elif line.startswith("n"):
                    cwd[current] = line[1:]
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    builds = []
    for pid in roots:
        members = []
        for child in processes:
            cursor = child
            seen = set()
            while cursor in processes and cursor not in seen and cursor != pid:
                seen.add(cursor)
                cursor = processes[cursor]["parent"]
            if cursor == pid:
                members.append(child)
        capture_ids = [member for member in members if member in captures and captures[member]["progress_tail"]]
        capture = captures.get(pid, {})
        folder = capture.get("folder", cwd.get(pid, ""))
        if not folder:
            continue
        try:
            record = project_record(folder)
        except Exception:
            record = dict(recorded_unit="", session="", repository="")
        command = capture.get("command", processes[pid]["command"])
        environment = observed_environment(pid)
        try:
            test_pid = running_test_pid(pid, folder, command, environment, members, processes)
        except Exception:
            test_pid = -1
        try:
            repository = record["repository"] or repository_name(folder)
        except Exception:
            repository = ""
        try:
            origin = build_origin(pid, processes)
        except Exception:
            origin = "unknown"
        ci_environment = environment if origin == "ci" else {}
        agent = environment.get("CODEX_THREAD_ID") or environment.get("CLAUDE_CODE_SESSION_ID", "")
        session = agent or record["session"]
        gate = gate_label(pid, processes, records, ci_uid)
        source = {}
        if origin == "non-ci" and gate != "hana-ci" and not gate.startswith("placement "):
            if not agent and environment.get("HERDR_ENV"):
                session = ""
                source = dict(terminal=True)
            elif not session:
                source = direct_build_source(pid, processes)
        try:
            folder = str(Path(folder).resolve())
        except OSError:
            pass
        try:
            cpu_seconds = build_cpu_seconds(members, cpu_records) if cpu_records is not None else -1.0
        except Exception:
            cpu_seconds = -1.0
        tail = capture.get("progress_tail", "")
        if not tail and capture_ids:
            tail = captures[min(capture_ids, key=lambda value: processes[value]["started_at"])]["progress_tail"]
        builds.append(dict(pid=pid, folder=folder, started_at=processes[pid]["started_at"],
                           command=command, test_pid=test_pid,
                           resident_bytes=sum(processes[member]["resident_bytes"] for member in members),
                           cpu_seconds=cpu_seconds,
                           progress_tail=tail, repository=repository,
                           recorded_unit=record["recorded_unit"], session=session,
                           origin=origin, ci_runner=ci_environment.get("RUNNER_NAME", ""),
                           ci_job=ci_environment.get("GITHUB_JOB", ""),
                           github_run=dict(repository=ci_environment.get("GITHUB_REPOSITORY", ""),
                                           run_id=ci_environment.get("GITHUB_RUN_ID", ""),
                                           attempt=ci_environment.get("GITHUB_RUN_ATTEMPT", "")),
                           gate_label=gate, verify_call_id=environment.get("BUILDLOG_CALL_ID", ""), **source))
    return sorted(builds, key=lambda build: (build["started_at"], build["pid"]))


def read_reading():
    processes = read_processes()
    records = read_gate_records()
    captures = read_captures(processes)
    cpu_records = None
    if wrapper_active(Path.home()):
        cpu_records = records_folder(Path.home())
        try:
            drop_ended_records(cpu_records, processes)
        except OSError:
            pass
    return dict(home=str(Path.home()), builds=read_builds(processes, records, captures, cpu_records),
                unplaced_runs=unplaced_runs(processes, records, captures))


print(json.dumps(read_reading()))
print("rc=0")
''' + mac_cpu.host_sample_source(previous_ticks) + "MAC_READING\n"


def refresh_mac_builds() -> None:
    """Refresh the shared reading from the feed loop at its configured interval."""

    now = time.time()
    previous = read_mac_builds()
    try:
        settings = conf.read("mac_test")
        result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o",
            f"ConnectTimeout={settings.number('connect_timeout_s'):g}", settings.text("host"),
            mac_build_script(previous.cpu.ticks)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=10)
        sample, diagnostics = mac_cpu.split_host_sample(result.stderr)
        if result.returncode or diagnostics or not result.stdout.endswith("rc=0\n"):
            raise ValueError(" ".join(diagnostics.split()) or "Mac activity check failed")
        data = cast(dict[str, object], json.loads(result.stdout.removesuffix("rc=0\n")))
        records = cast(list[dict[str, object]], data["builds"])
        unplaced = tuple(unplaced_run_from_record(row) for row in
            cast(list[dict[str, object]], data.get("unplaced_runs", [])))
        builds: list[MacBuild] = []
        for row in records:
            counter = progress_profile.parse_progress(str(row.pop("progress_tail")))
            row["counter"] = ({"phase": counter.phase, "done": counter.done, "total": counter.total}
                              if isinstance(counter, progress_profile.ProgressCounter) else {})
            builds.append(mac_build_from_record(row))
        cpu = previous.cpu.update(sample, ((build.pid, build.started_at) for build in previous.builds),
                                  ((build.pid, build.started_at) for build in builds))
        reading = MacBuildReading(now, tuple(sorted(builds, key=lambda build: build.started_at)),
                                  unplaced_runs=runs_to_report(unplaced, builds), home=str(data.get("home", "")), cpu=cpu)
    except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired) as error:
        logging.getLogger(__name__).warning("Mac reading unavailable: %s", error)
        reading = MacBuildReading(previous.read_at, previous.builds, "Mac reading unavailable",
                                  previous.unplaced_runs, previous.home, previous.cpu)
    write_text_atomic(mac_reading_path(), json.dumps({"read_at": reading.read_at, "error": reading.error,
        "builds": [mac_build_record(build) for build in reading.builds],
        "unplaced_runs": [unplaced_run_record(run) for run in reading.unplaced_runs],
        "home": reading.home, "cpu": mac_cpu.reading_record(reading.cpu)}), new_file_mode=0o644)

def step_counter(step: admission_records.RunningStep) -> progress_profile.ProgressCounter | progress_profile.NoCounter:
    """Read the counter from the local memory reading."""
    if isinstance(step.measured, admission_records.ProgressAdjustedMemory):
        return step.measured.counter
    return progress_profile.NoCounter("the step has no readable counter")


@dataclass(frozen=True)
class UnknownCpuCount:
    pass


@dataclass(frozen=True)
class QueueModel:
    reading: admission_records.QueueRead
    labels: Mapping[str, UnitLabels]
    names: StepNames = dataclass_field(default_factory=read_step_names)

    @cached_property
    def cloud_labels(self) -> Mapping[str, UnitLabels]:
        missing = {row.identity.session_id for row in cloud_rows(self)
                   if row.identity.session_id and row.identity.session_id not in self.labels}
        return {**unit_labels.unit_labels_for(missing, os.environ), **self.labels} if missing else self.labels


@dataclass(frozen=True)
class CloudPushInterval:
    seconds: float


@dataclass(frozen=True)
class CloudPushIntervalUnavailable:
    reason: str


def cloud_push_interval() -> CloudPushInterval | CloudPushIntervalUnavailable:
    try:
        return CloudPushInterval(conf.read("cloud_gate").number("log_push_s"))
    except conf.Unusable as error:
        return CloudPushIntervalUnavailable(str(error))


def cloud_rows(model: QueueModel) -> tuple[wire.CloudRow, ...]:
    return model.reading.cloud if isinstance(model.reading, wire.CloudQueueRead) else ()


@dataclass(frozen=True)
class CloudUpdateCurrent:
    pass


@dataclass(frozen=True)
class CloudUpdateLate:
    seconds: float


@dataclass(frozen=True)
class CloudWork:
    state: str
    modules: str
    vcpus: int | UnknownCpuCount
    failed_modules: int
    update: CloudUpdateCurrent | CloudUpdateLate


def cloud_work(row: wire.CloudRow, now: float, stale_pushes: int,
               interval: CloudPushInterval | CloudPushIntervalUnavailable) -> CloudWork:
    progress = row.progress
    state = (row.wait.text if isinstance(row.wait, wire.CloudSlotWait) else progress.state
             if isinstance(progress, cloud_progress.CloudProgress) else "progress " + progress.reason)
    modules = (f"{row.counter.done} of {row.counter.total} modules"
               if isinstance(row.counter, progress_profile.ProgressCounter) else "modules unknown")
    update: CloudUpdateCurrent | CloudUpdateLate = CloudUpdateCurrent()
    if (isinstance(progress, cloud_progress.CloudProgress) and isinstance(interval, CloudPushInterval)
            and now - progress.updated_at >= stale_pushes * interval.seconds):
        update = CloudUpdateLate(now - progress.updated_at)
    return CloudWork(state, modules,
                     progress.size_vcpus if isinstance(progress, cloud_progress.CloudProgress) else UnknownCpuCount(),
                     progress.failed_modules if isinstance(progress, cloud_progress.CloudProgress) else 0, update)


def cloud_location(progress: cloud_progress.CloudProgress) -> str:
    zone = progress.zone.removeprefix(progress.region) if progress.region else progress.zone
    return ", ".join(filter(None, (progress.region, f"zone {zone}" if zone else "")))


def cloud_detail(row: wire.CloudRow) -> str:
    progress = row.progress
    if not isinstance(progress, cloud_progress.CloudProgress):
        return ""
    return " · ".join(filter(None, (progress.stage, cloud_location(progress))))


def cloud_status(row: wire.CloudRow, work: CloudWork) -> Line:
    if isinstance(row.wait, wire.CloudSlotWait):
        return (Span(" · ".join(filter(None, (work.state, cloud_detail(row))))),)
    text = " · ".join(filter(None, (work.state, cloud_detail(row), work.modules, cloud_failed_modules(work))))
    return (Span(text),)


def cloud_failed_modules(work: CloudWork) -> str:
    if work.failed_modules <= 0:
        return ""
    noun = "module" if work.failed_modules == 1 else "modules"
    return f"{work.failed_modules} failed {noun}"


def cloud_page_status(row: wire.CloudRow, work: CloudWork) -> Line:
    if isinstance(row.wait, wire.CloudSlotWait):
        return cloud_status(row, work)
    return (Span(cloud_failed_modules(work)),)


@dataclass(frozen=True)
class WaitingBuild:
    position: int
    step: admission_records.WaitingStep


def waiting_builds(model: QueueModel) -> list[WaitingBuild | wire.CloudRow]:
    """Show waits in service order. A reserved cloud slot is already past admission."""
    local = [WaitingBuild(index, step) for index, step in enumerate(model.reading.view.waiting, 1)]
    cloud_waits = [row for row in cloud_rows(model) if isinstance(row.wait, wire.CloudSlotWait)]
    cloud: dict[tuple[wire.Owner, float], wire.CloudRow] = {}
    rows: list[WaitingBuild | wire.CloudRow] = []
    for row in cloud_waits:
        assert isinstance(row.wait, wire.CloudSlotWait)
        if isinstance(row.wait.state, ReservedCloudSlot):
            rows.append(row)
        else:
            cloud[row.owner, row.since] = row
    ordered = model.reading.explanation.ordered
    if not cloud or not any((wire.Owner(row["pid"], row["start_time"]), row["since"]) in cloud for row in ordered):
        return _legacy_wait_order(local, cloud_waits)
    local_by_step = {(row.step.pid, row.step.since): row for row in local}
    for row in ordered:
        key = row["pid"], row["since"]
        cloud_key = wire.Owner(row["pid"], row["start_time"]), row["since"]
        if cloud_key in cloud:
            rows.append(cloud.pop(cloud_key))
        elif key in local_by_step:
            rows.append(local_by_step.pop(key))
    rows.extend(local_by_step.values())
    rows.extend(cloud.values())
    return rows


def _legacy_wait_order(local: list[WaitingBuild], cloud: list[wire.CloudRow]) -> list[WaitingBuild | wire.CloudRow]:
    """Interleave rows when the service supplies separate orders."""
    rows: list[WaitingBuild | wire.CloudRow] = list(local)

    def time_key(row: wire.CloudRow) -> tuple[float, int, str]:
        return cloud_queue_time(row.place, row.since)

    for wait in sorted(cloud, key=time_key):
        order_time = time_key(wait)[0]
        position = next((index for index, row in enumerate(rows)
                         if (row.step.since if isinstance(row, WaitingBuild) else time_key(row)[0]) > order_time),
                        len(rows))
        rows.insert(position, wait)

    cloud_order = (row for row in cloud if isinstance(row.wait, wire.CloudSlotWait)
                   and isinstance(row.wait.state, WaitingForCloudSlot))
    for index, row in enumerate(rows):
        if (isinstance(row, wire.CloudRow) and isinstance(row.wait, wire.CloudSlotWait)
                and isinstance(row.wait.state, WaitingForCloudSlot)):
            rows[index] = next(cloud_order)
    return rows


def duration_text(seconds: float) -> str:
    """Write a duration as 30s, 16m, 1h 10m or 2d 3h (the user, 11-30, List 882); memory_live.html matches."""
    whole = int(max(0.0, seconds) + 0.5)
    if whole < 60:
        return f"{whole}s"
    minutes = int(whole / 60 + 0.5)
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    whole_unit, part = (f"{hours}h", f"{minutes % 60}m" if minutes % 60 else "") if hours < 24 else (
        f"{hours // 24}d", f"{hours % 24}h" if hours % 24 else "")
    return f"{whole_unit} {part}" if part else whole_unit


def leftover_processes(steps: Sequence[admission_records.RunningStep]) -> list[tuple[admission_records.RunningStep, admission_records.UnownedSliceMemory, ScopeProcesses]]:
    """Return the process scopes whose builds have ended."""
    ended: list[tuple[admission_records.RunningStep, admission_records.UnownedSliceMemory, ScopeProcesses]] = []
    for step in steps:
        if not isinstance(step.measured, admission_records.UnownedSliceMemory):
            continue
        activity = step.measured.activity
        if not isinstance(step.measured.job_state, NotServiceSlice):
            continue
        if isinstance(activity, ScopeProcesses) and not isinstance(activity.run, LiveBuildRun):
            ended.append((step, step.measured, activity))
    return ended
