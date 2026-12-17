"""Start and update the scopes for agent processes."""

from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time

from scripts.lib import conf, process_stop
from scripts.lib.process_failure import failure_detail

_PANE_SCOPE_PROBE_SECONDS = 5.0
_PANE_SCOPE_NAME = re.compile(r"run-p[1-9][0-9]*-i[0-9]+\.scope")
_GIB = 1024 ** 3


def agents_slice(settings: conf.ConfigRead | None = None) -> str:
    """Read the current slice for agent processes."""
    return (conf.read("codex_daemon") if settings is None else settings).text("agents_slice")


def agent_memory_properties(settings: conf.ConfigRead | None = None, *, runtime: bool = False) -> list[str]:
    """Read the memory limits for scope creation and runtime updates."""
    settings = conf.read("codex_daemon") if settings is None else settings
    limits = [f"MemoryHigh={_bytes(settings.number('agent_memory.high_gib'))}",
              f"MemoryMax={_bytes(settings.number('agent_memory.max_gib'))}",
              f"MemorySwapMax={_bytes(settings.number('agent_memory.swap_max_gib'))}"]
    if runtime:
        return limits
    return [f"--property={value}" for value in (*limits, "OOMPolicy=continue")]


def _bytes(gib: float) -> int:
    return round(gib * _GIB)


def agent_scope_command() -> list[str]:
    """Return the agent scope command prefix from the live settings, without a probe."""
    systemd_run = os.environ.get("SYSTEMD_RUN", "systemd-run")
    settings = conf.read("codex_daemon")
    return [shutil.which(systemd_run) or systemd_run, "--user", "--scope", "--quiet", "--collect",
            *process_stop.scope_slice_args(agents_slice(settings)), *agent_memory_properties(settings), "--"]


def agent_scope_prefix() -> tuple[list[str], str]:
    """Probe the agent scope and return its command prefix or failure reason."""
    try:
        prefix = agent_scope_command()
        probe = subprocess.run([*prefix, "true"], capture_output=True, text=True,
                               check=False, timeout=_PANE_SCOPE_PROBE_SECONDS)
    except (OSError, subprocess.TimeoutExpired, conf.Unusable) as error:
        return [], str(error)
    if probe.returncode != 0:
        return [], probe.stderr.strip() or f"exit {probe.returncode}"
    return prefix, ""


@dataclass(frozen=True)
class ScopeApplied:
    """The scope has the current limits."""


@dataclass(frozen=True)
class ScopeSkipped:
    """The scope has no high limit."""


@dataclass(frozen=True)
class ScopeRefused:
    reason: str


def _apply_scope(scope: Path, properties: list[str]) -> ScopeApplied | ScopeSkipped | ScopeRefused:
    try:
        if (scope / "memory.high").read_text(encoding="utf-8").strip() == "max":
            return ScopeSkipped()
        result = subprocess.run(["systemctl", "--user", "set-property", "--runtime", scope.name, *properties],
                                capture_output=True, text=True, check=False)
    except (OSError, UnicodeError) as error:
        return ScopeRefused(str(error))
    if result.returncode:
        return ScopeRefused(failure_detail(result, lines=1))
    return ScopeApplied()


def _report_refusal(reason: str, scope: str = "") -> None:
    label = f"agent_scope: {scope}: " if scope else "agent_scope: "
    print(label + " ".join(reason.split()), file=sys.stderr)


def apply_current() -> None:
    """Update the caller's agent scope before starting an agent."""
    if sys.platform != "linux":
        return
    try:
        path = process_stop.cgroup_path(os.getpid())
        if path.anchor != "/" or ".." in path.parts:
            raise OSError(f"invalid control group {path!s}")
        settings = conf.read("codex_daemon")
        slice_name = agents_slice(settings)
        scope = next((parent for parent in (path, *path.parents)
                      if parent.suffix == ".scope" and parent.parent.name == slice_name), None)
        if scope is None:
            return
        outcome = _apply_scope(process_stop.SYSTEM_CGROUP_ROOT / scope.relative_to("/"),
                               agent_memory_properties(settings, runtime=True))
    except (OSError, conf.Unusable, UnicodeError) as error:
        _report_refusal(str(error))
        return
    if isinstance(outcome, ScopeRefused):
        _report_refusal(outcome.reason, scope.name)


_MANAGER = ["busctl", "--user", "--timeout=2s", "--", "call", "org.freedesktop.systemd1",
            "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager"]


def _run(command: list[str], descriptors: tuple[int, ...] = ()) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, pass_fds=descriptors, capture_output=True, text=True, check=False, timeout=2)


def _require(command: list[str], descriptors: tuple[int, ...] = ()) -> None:
    result = _run(command, descriptors)
    if result.returncode:
        raise OSError(failure_detail(result, lines=1))


def _scopes(slice_name: str) -> list[Path]:
    result = _run(["systemctl", "--user", "show", "--property=ControlGroup", "--value", "--", slice_name])
    if result.returncode:
        raise OSError(f"{slice_name}: {failure_detail(result, lines=1)}")
    control_group = result.stdout.strip()
    if not control_group:
        return []
    path = Path(control_group)
    if path.anchor != "/" or path.name != slice_name or ".." in path.parts:
        raise OSError(f"{slice_name}: invalid control group {control_group!r}")
    directory = process_stop.SYSTEM_CGROUP_ROOT / path.relative_to("/")
    return sorted(path for path in directory.iterdir() if path.suffix == ".scope" and not path.is_symlink())


def _members(scope: Path) -> set[int]:
    try:
        return {int(pid) for pid in (scope / "cgroup.procs").read_text().split() if int(pid) > 0}
    except FileNotFoundError:
        if scope.exists():
            raise
        return set()


def _main_command(pids: set[int]) -> str:
    # Use the oldest process. A scope has no MainPID.
    commands: list[tuple[int, int, str]] = []
    for pid in pids:
        try:
            stat = (process_stop.PROC / str(pid) / "stat").read_text(errors="replace")
            command, _, fields = stat.rpartition(")")
            commands.append((int(fields.split()[19]), pid, command.partition("(")[2]))
        except (OSError, IndexError, ValueError):
            continue
    return " ".join(min(commands)[2].split()) if commands else "unknown"


def _start_replacement(unit: str, slice_name: str, descriptors: tuple[int, ...], limits: list[str]) -> None:
    # systemd requires delegation for AttachProcessesToUnit after a partial move.
    properties = [["Slice", "s", slice_name], ["OOMPolicy", "s", "continue"],
                  ["CollectMode", "s", "inactive-or-failed"],
                  ["Delegate", "b", "true"],
                  ["PIDFDs", "ah", str(len(descriptors)), *map(str, descriptors)]]
    for limit in limits:
        name, value = limit.split("=", 1)
        properties.append([name, "t", value])
    _require([*_MANAGER, "StartTransientUnit", "ssa(sv)a(sa(sv))", unit,
              "fail", str(len(properties)), *(field for prop in properties for field in prop), "0"], descriptors)
    # Join the start job before we check the old scope.
    _require(["systemctl", "--user", "start", "--job-mode=fail", "--", unit])


def _timer(scope: Path) -> str:
    return f"agent-oom-thaw-{scope.stem}.timer"


def _frozen(scope: Path) -> bool:
    try:
        return "frozen 1" in (scope / "cgroup.events").read_text().splitlines()
    except FileNotFoundError:
        if scope.exists():
            raise
        return False


def _thaw(scope: Path) -> None:
    try:
        result = _run(["systemctl", "--user", "thaw", "--", scope.name])
        if result.returncode and scope.exists():
            raise OSError(failure_detail(result, lines=1))
        if _frozen(scope):
            raise OSError("scope still frozen")
    except (OSError, subprocess.TimeoutExpired):
        # Keep the timer if the manager fails. Also ask the kernel to thaw now.
        if scope.exists():
            _ = (scope / "cgroup.freeze").write_text("0")
        raise
    _require(["systemctl", "--user", "stop", "--", _timer(scope)])


def _terminate(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def _move_frozen(scope: Path, limits: list[str], deadline: float) -> None:
    unit = f"agent-pane-{secrets.token_hex(12)}.scope"
    destination = scope.with_name(unit)
    pids = _members(scope)
    while pids:
        with ExitStack() as opened:
            handles: list[int] = []
            for pid in sorted(pids):
                try:
                    descriptor = os.pidfd_open(pid)
                except ProcessLookupError:
                    continue
                _ = opened.callback(os.close, descriptor)
                handles.append(descriptor)
            current = _members(scope)
            if time.monotonic() >= deadline:
                raise TimeoutError("move exceeded the freeze window")
            if not current:
                break
            if not _frozen(scope):
                raise OSError("the kernel did not freeze the scope")
            if current != pids:
                pids = current
                continue
            if len(handles) != len(current):
                raise OSError("could not identify every process in the frozen scope")
            try:
                if destination.exists():
                    # AttachProcessesToUnit takes numeric PIDs. Check the frozen source again.
                    if _members(scope) != current:
                        pids = _members(scope)
                        continue
                    _require([*_MANAGER, "AttachProcessesToUnit", "ssau", unit, "", str(len(current)),
                              *map(str, sorted(current))])
                else:
                    _start_replacement(unit, scope.parent.name, tuple(handles), limits)
            except OSError:
                pids = _members(scope)
                if pids == current:
                    raise
                continue
        pids = _members(scope)
        if pids == current:
            raise OSError(f"{len(pids)} processes remain after the move to {unit}")
    if destination.exists():
        print(f"{scope.name} -> {unit}")


def _protected_move(scope: Path, limits: list[str]) -> None:
    timer = _timer(scope)
    with ExitStack() as cleanup:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            previous = signal.signal(sig, _terminate)
            _ = cleanup.callback(signal.signal, sig, previous)
        # Reserve five seconds for the last two manager calls before the timer fires.
        deadline = time.monotonic() + 7
        _require(["systemd-run", "--user", "--quiet", "--collect", f"--unit={timer}",
                  "--on-active=12s", "--timer-property=AccuracySec=100ms", "--property=RuntimeMaxSec=3s",
                  "--", "systemctl", "--user", "thaw", "--", scope.name])
        try:
            _require(["systemctl", "--user", "freeze", "--", scope.name])
            _move_frozen(scope, limits, deadline)
        except OSError:
            if _members(scope):
                raise
        finally:
            # Defer further signals until the manager or the kernel accepts the thaw.
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT, signal.SIGHUP})
            try:
                _thaw(scope)
            finally:
                _ = signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def _move_scope(scope: Path, limits: list[str], dry_run: bool, caller: Path) -> None:
    members = _members(scope)
    if caller.is_relative_to(scope) or os.getpid() in members:
        print(f"agent_scope: {scope.name}: skipped the caller's scope", file=sys.stderr)
        return
    if not members:
        return
    result = _run(["systemctl", "--user", "show",
                   "--property=SubState,Slice,ControlGroup,OOMPolicy,ActiveEnterTimestamp",
                   "--", scope.name])
    if result.returncode:
        if _members(scope):
            raise OSError(failure_detail(result, lines=1))
        return
    info = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    expected = "/" + str(scope.relative_to(process_stop.SYSTEM_CGROUP_ROOT))
    if (info.get("SubState") != "running" or info.get("OOMPolicy") != "stop"
            or info.get("Slice") != scope.parent.name or info.get("ControlGroup") != expected):
        return
    pids = _members(scope)
    if not pids:
        return
    if os.getpid() in pids:
        print(f"agent_scope: {scope.name}: skipped the caller's scope", file=sys.stderr)
        return
    if dry_run:
        print(f"{scope.name}  {info.get('ActiveEnterTimestamp', 'unknown')}  {len(pids)}  {_main_command(pids)}")
        return
    _protected_move(scope, limits)


def migrate_oom(*, dry_run: bool) -> int:
    """Move each running pane with OOMPolicy=stop to a new scope that survives an OOM kill."""
    if sys.platform != "linux":
        return 0
    try:
        settings = conf.read("codex_daemon")
        scopes = _scopes(agents_slice(settings))
        caller = process_stop.SYSTEM_CGROUP_ROOT / process_stop.cgroup_path(os.getpid()).relative_to("/")
        limits = agent_memory_properties(settings, runtime=True)
    except (OSError, conf.Unusable, UnicodeError, subprocess.TimeoutExpired) as error:
        _report_refusal(str(error))
        return 1
    status = 0
    candidates: list[Path] = []
    for scope in scopes:
        try:
            frozen = _frozen(scope)
            if not _PANE_SCOPE_NAME.fullmatch(scope.name):
                if dry_run or frozen:
                    reason = "skipped non-pane scope" + (" (frozen 1)" if frozen else "")
                    _report_refusal(reason, scope.name)
                continue
            if frozen:
                _report_refusal("frozen 1", scope.name)
                if dry_run or caller.is_relative_to(scope) or not (members := _members(scope)) or os.getpid() in members:
                    continue
                if _run(["systemctl", "--user", "is-active", "--quiet", "--", _timer(scope)]).returncode:
                    continue
                _thaw(scope)
            candidates.append(scope)
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            _report_refusal(str(error), scope.name)
            status = 1
    for scope in candidates:
        try:
            _move_scope(scope, limits, dry_run, caller)
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            _report_refusal(str(error), scope.name)
            status = 1
    return status


def apply() -> int:
    """Apply the current memory limits to running agent scopes on Linux."""
    if sys.platform != "linux":
        return 0
    try:
        settings = conf.read("codex_daemon")
        properties = agent_memory_properties(settings, runtime=True)
        scopes = _scopes(agents_slice(settings))
    except (OSError, conf.Unusable, UnicodeError, subprocess.TimeoutExpired) as error:
        _report_refusal(str(error))
        return 1

    status = 0
    for scope in scopes:
        if isinstance(outcome := _apply_scope(scope, properties), ScopeRefused):
            _report_refusal(outcome.reason, scope.name)
            status = 1
    return status


def main(argv: list[str]) -> int:
    """Start a command in an agent scope or update the running scopes."""
    if argv in (["migrate-oom"], ["migrate-oom", "--dry-run"]):
        return migrate_oom(dry_run="--dry-run" in argv)
    if argv == ["apply"]:
        return apply()
    if argv == ["apply-current"]:
        apply_current()
        return 0
    if len(argv) < 3 or argv[:2] != ["run", "--"]:
        print("usage: agent_scope.py {apply | apply-current | migrate-oom [--dry-run] | run -- <command> [args...]}", file=sys.stderr)
        return 2
    prefix, reason = agent_scope_prefix()
    if not prefix:
        print(f"agent_scope: no agent scope: {reason}", file=sys.stderr)
        return 1
    os.execvp(prefix[0], [*prefix, *argv[2:]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
