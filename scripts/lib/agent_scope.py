"""Start and update the scopes for agent processes."""

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys

from scripts.lib import conf, process_stop
from scripts.lib.process_failure import failure_detail

_PANE_SCOPE_PROBE_SECONDS = 5.0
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


def apply() -> int:
    """Apply the current memory limits to running agent scopes on Linux."""
    if sys.platform != "linux":
        return 0
    try:
        settings = conf.read("codex_daemon")
        slice_name = agents_slice(settings)
        properties = agent_memory_properties(settings, runtime=True)
        result = subprocess.run(["systemctl", "--user", "show", "--property=ControlGroup", "--value", "--", slice_name],
                                capture_output=True, text=True, check=False)
        if result.returncode:
            raise OSError(f"{slice_name}: {failure_detail(result, lines=1)}")
        control_group = result.stdout.strip()
        if not control_group:
            return 0
        path = Path(control_group)
        if path.anchor != "/" or path.name != slice_name or ".." in path.parts:
            raise OSError(f"{slice_name}: invalid control group {control_group!r}")
        scopes = sorted((process_stop.SYSTEM_CGROUP_ROOT / path.relative_to("/")).iterdir())
    except (OSError, conf.Unusable, UnicodeError) as error:
        _report_refusal(str(error))
        return 1

    status = 0
    for scope in scopes:
        if scope.suffix == ".scope" and isinstance(outcome := _apply_scope(scope, properties), ScopeRefused):
            _report_refusal(outcome.reason, scope.name)
            status = 1
    return status


def main(argv: list[str]) -> int:
    """Start a command in an agent scope or update the running scopes."""
    if argv == ["apply"]:
        return apply()
    if argv == ["apply-current"]:
        apply_current()
        return 0
    if len(argv) < 3 or argv[:2] != ["run", "--"]:
        print("usage: agent_scope.py {apply | apply-current | run -- <command> [args...]}", file=sys.stderr)
        return 2
    prefix, reason = agent_scope_prefix()
    if not prefix:
        print(f"agent_scope: no agent scope: {reason}", file=sys.stderr)
        return 1
    os.execvp(prefix[0], [*prefix, *argv[2:]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
