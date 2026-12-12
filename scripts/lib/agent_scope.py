"""Probe the shared scope for agent processes."""

import os
import shutil
import subprocess
import sys

from scripts.lib import conf, process_stop

_PANE_SCOPE_PROBE_SECONDS = 5.0
_GIB = 1024 ** 3


def agents_slice() -> str:
    """Read the current slice for agent processes."""
    return conf.read("codex_daemon").text("agents_slice")


def agent_memory_properties(settings: conf.ConfigRead | None = None) -> list[str]:
    """Limit the memory of one agent scope (List 890).

    Above high the kernel slows the scope. Above max plus swap it stops the largest process in the scope.
    OOMPolicy=continue keeps the rest of the scope running after that stop.
    """
    settings = conf.read("codex_daemon") if settings is None else settings
    return [f"--property=MemoryHigh={_bytes(settings.number('agent_memory.high_gib'))}",
            f"--property=MemoryMax={_bytes(settings.number('agent_memory.max_gib'))}",
            f"--property=MemorySwapMax={_bytes(settings.number('agent_memory.swap_max_gib'))}",
            "--property=OOMPolicy=continue"]


def _bytes(gib: float) -> int:
    return round(gib * _GIB)


def agent_scope_command() -> list[str]:
    """Return the agent scope command prefix from the live settings, without a probe."""
    systemd_run = os.environ.get("SYSTEMD_RUN", "systemd-run")
    settings = conf.read("codex_daemon")
    return [shutil.which(systemd_run) or systemd_run, "--user", "--scope", "--quiet", "--collect",
            *process_stop.scope_slice_args(settings.text("agents_slice")), *agent_memory_properties(settings), "--"]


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


def main(argv: list[str]) -> int:
    """Run one command in its own agent scope with the agent memory limit (List 890).

    Use it for a second Hana or another large program in a pane:
    scripts/lib/py scripts/lib/agent_scope.py run -- <command> [args...]
    The command does not count against the pane limit. It has its own limit of the same size.
    """
    if len(argv) < 3 or argv[:2] != ["run", "--"]:
        print("usage: agent_scope.py run -- <command> [args...]", file=sys.stderr)
        return 2
    prefix, reason = agent_scope_prefix()
    if not prefix:
        print(f"agent_scope: no agent scope: {reason}", file=sys.stderr)
        return 1
    os.execvp(prefix[0], [*prefix, *argv[2:]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
