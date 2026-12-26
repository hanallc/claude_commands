"""Run Mac commands over SSH and read the status that the Mac prints."""
from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
from dataclasses import dataclass
from enum import Enum
import math
import os
import shlex
import subprocess
import sys
from typing import BinaryIO, cast

from scripts.lib import conf
from scripts.mac_test import eligibility

# SSH asks no question: a run with no key fails at once.
# The gate passes a local descriptor for the parsed exit status.
MAC_GATE_EXIT_STATUS_FD = "MAC_GATE_EXIT_STATUS_FD"


@dataclass(frozen=True)
class CommandOutput:
    """The local process exit status and output."""

    status: int
    stdout: str
    stderr: str


class MacStatusMarker(Enum):
    RC = "rc="
    PEER_EXIT = "peer_exit="
    APPEND_RC = "append rc"
    # The work of a peer call can print its own rc= line, so the peer call uses a different marker.
    APPEND_PEER_EXIT = "append peer_exit"


class MacReceiptEvidence(Enum):
    MISSING = "missing"
    MALFORMED = "malformed"
    TRANSPORT_FAILED_AFTER_SUCCESS = "transport failed after success"


@dataclass(frozen=True)
class MacCommandExited:
    """The Mac reported the command status."""

    status: int
    stdout: str
    stderr: str
    output: str


@dataclass(frozen=True)
class MacCommandUnconfirmed:
    """The SSH call could not confirm a command status."""

    ssh_status: int
    receipt: MacReceiptEvidence
    stdout: str
    stderr: str


def run_mac_command[CaptureFailure](
    ssh: Sequence[str], work: str,
    capture: Callable[[list[str]], subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes] | CommandOutput | CaptureFailure],
    *, marker: MacStatusMarker = MacStatusMarker.APPEND_RC, final_marker: bool = False,
) -> MacCommandExited | MacCommandUnconfirmed | CaptureFailure:
    """Get the command status from one complete marker in the SSH output."""
    if marker in (MacStatusMarker.APPEND_RC, MacStatusMarker.APPEND_PEER_EXIT):
        marker = MacStatusMarker.RC if marker is MacStatusMarker.APPEND_RC else MacStatusMarker.PEER_EXIT
        work = f"(\n{work}\n)\nprintf '\\n{marker.value}%s\\n' \"$?\""
    reply = capture([*ssh, work])
    if isinstance(reply, subprocess.CompletedProcess):
        completed = cast(subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes], reply)
        ssh_status = completed.returncode
        stdout = completed.stdout.decode(errors="replace") if isinstance(completed.stdout, bytes) else completed.stdout
        stderr = completed.stderr.decode(errors="replace") if isinstance(completed.stderr, bytes) else completed.stderr
    elif isinstance(reply, CommandOutput):
        ssh_status, stdout, stderr = reply.status, reply.stdout, reply.stderr
    else:
        return reply
    return read_mac_status(ssh_status, stdout, stderr, marker=marker, final_marker=final_marker)


def read_mac_status(ssh_status: int, stdout: str, stderr: str, *,
                    marker: MacStatusMarker = MacStatusMarker.RC, final_marker: bool = False
                    ) -> MacCommandExited | MacCommandUnconfirmed:
    """Read a complete receipt on an LF or CRLF boundary."""
    lines = stdout.split("\n")
    markers = [index for index, line in enumerate(lines) if line.startswith(marker.value)]
    receipt = MacReceiptEvidence.MALFORMED if markers else MacReceiptEvidence.MISSING
    if len(markers) == 1:
        index = markers[0]
        status = lines[index].removeprefix(marker.value).removesuffix("\r")
        if (index < len(lines) - 1 and (not final_marker or index == len(lines) - 2 and not lines[-1])
                and 1 <= len(status) <= 3 and status.isascii() and status.isdecimal()
                and int(status) <= 255 and str(int(status)) == status):
            code = int(status)
            if code or ssh_status == 0:
                del lines[index]
                return MacCommandExited(code, stdout, stderr, "\n".join(lines))
            receipt = MacReceiptEvidence.TRANSPORT_FAILED_AFTER_SUCCESS
    return MacCommandUnconfirmed(ssh_status, receipt, stdout, stderr)


def failure_line(result: MacCommandExited | MacCommandUnconfirmed) -> str:
    """Say in one line why the command did not succeed."""
    error = next((line.strip() for line in reversed(result.stderr.splitlines()) if line.strip()), "")
    if isinstance(result, MacCommandUnconfirmed) and result.ssh_status == 0:
        return f"the exit code is {result.receipt.value}" + (f"; {error}" if error else "")
    return error or f"exit {result.status if isinstance(result, MacCommandExited) else result.ssh_status}"


def recover_smoke_over_ssh(host: str, episode: str) -> int:
    """Recover one smoke run and report the status to mac_run.sh."""
    work = ('exec "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/mac_test/mac_queue_run.py"'
            f" smoke-recover {shlex.quote(episode)}")
    try:
        result = run_mac_command(["ssh", *eligibility.mac_ssh_options(), host], work,
                                 lambda argv: subprocess.run(argv, capture_output=True, check=False))
    except (OSError, UnicodeError, ValueError) as error:
        print(error, file=sys.stderr)
        return 4
    print(result.stderr, end="", file=sys.stderr)
    if isinstance(result, MacCommandUnconfirmed):
        print(result.stdout, end="", flush=True)
        print("mac_run: the Mac did not confirm smoke recovery", file=sys.stderr)
        return 4
    print(result.output.removesuffix("\n"), end="", flush=True)
    return result.status


@dataclass(frozen=True)
class MacPlacement:
    host: str
    episode: str
    attempt: str


def remote_wrapper(work: str, on_close: str, grace_polls: int, *, owned_close: bool = False) -> str:
    """Run the work in the SSH session's process group, and stop the work when the SSH input closes.

    zsh refuses job control without a terminal, so the work shares the session's group. When the
    input closes, the watcher ends every other process of the group, then runs `on_close` (work
    such as a GUI app that started outside the group).
    """
    if owned_close:
        # The gate hook stops the guest. Leave the hook alive until it finishes.
        return ("work=" + shlex.quote(work) + "\non_close=" + shlex.quote(on_close) + r"""
exec 3<&0
{
    read -r _ <&3
    exec /bin/zsh -c "$on_close"
} </dev/null >/dev/null 2>&1 &!
/bin/zsh -c "$work" </dev/null
printf '\nmac_exit=%s\n' $?
""")
    return ("work=" + shlex.quote(work) + "\non_close=" + shlex.quote(on_close)
            + f"\ngrace_polls={grace_polls}" + r"""
exec 3<&0
group=$(ps -o pgid= -p $$)
group=${group//[[:space:]]/}
printf 'mac_group=%s\n' "$group"
{
    read -r _ <&3
    zmodload zsh/system zsh/zselect
    self=$sysparams[pid]
    members() { reply=(${(f)"$(pgrep -g $group)"}); reply=(${reply:#$self}) }
    members; (( ! $#reply )) || kill -TERM $reply
    for _ in {1..$grace_polls}; do members; (( $#reply )) || break; zselect -t 10; done
    members; (( ! $#reply )) || kill -KILL $reply
    [[ -z $on_close ]] || /bin/zsh -c "$on_close"
} </dev/null >/dev/null 2>&1 &
watcher=$!
/bin/zsh -c "$work" </dev/null
code=$?
kill -TERM "$watcher" 2>/dev/null
printf '\nmac_exit=%s\n' $code
""")


def placement_value(placement: MacPlacement) -> str:
    """The value of MAC_PLACEMENT, which the Mac cargo gate checks."""
    return placement.episode + "/" + placement.attempt


def remote_command(placement: MacPlacement, cwd: str, argv: list[str], on_close: str,
                   *, owned_close: bool = False) -> list[str]:
    work = ("cd " + shlex.quote(cwd) + " && " if cwd else "")
    work += "MAC_PLACEMENT=" + shlex.quote(placement_value(placement)) + " " + shlex.join(argv)
    return wrapped_command(placement.host, work, on_close, owned_close=owned_close)


def wrapped_command(host: str, work: str, on_close: str, *, owned_close: bool = False) -> list[str]:
    """The SSH command that runs the shell text work in the remote wrapper."""
    # Ten polls a second while the group ends.
    grace_polls = max(1, math.ceil(conf.read("mac_gate").number("terminate_grace_seconds") * 10))
    wrapper = remote_wrapper(work, on_close, grace_polls, owned_close=owned_close)
    return ["ssh", *eligibility.mac_ssh_options(), host, "/bin/zsh -c " + shlex.quote(wrapper)]


class RemoteState(Enum):
    NOT_STARTED = "not started"
    LIVE = "live"
    EXITED = "exited"


@dataclass
class RemoteRun:
    state: RemoteState = RemoteState.NOT_STARTED
    group: int = 0


def stop_remote(placement: MacPlacement, remote: RemoteRun) -> bool:
    if remote.group == 0:
        return False
    grace = conf.read("mac_gate").number("terminate_grace_seconds")
    # The installed helper checks the group id before it sends; the ps check below proves the stop.
    script = f"""group={remote.group}
signal_group() {{ "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/lib/process_group.py" "$group" "$1" 2>/dev/null }}
signal_group TERM
sleep {grace}
signal_group KILL
groups=$(ps -axo pgid=) || exit 1
if printf '%s\\n' "$groups" | grep -Eq "^[[:space:]]*$group[[:space:]]*$"; then exit 1; fi
printf 'mac_stopped=%s\\n' "$group"
"""
    settings = eligibility.probe_settings(conf.read("mac_test"))
    try:
        result = subprocess.run(["ssh", *eligibility.ssh_options(settings), placement.host,
                                 "/bin/zsh -c " + shlex.quote(script)], capture_output=True,
                                timeout=grace + settings.probe_timeout_s)
    except subprocess.TimeoutExpired:
        return False
    receipt = f"mac_stopped={remote.group}".encode("ascii")
    return result.returncode == 0 and result.stdout in (receipt + b"\n", receipt + b"\r\n")


def stop_command(process: subprocess.Popen[str] | subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            _ = process.wait(timeout=conf.read("mac_gate").number("terminate_grace_seconds"))
        except subprocess.TimeoutExpired:
            process.kill()
            _ = process.wait()


def print_line(line: str) -> None:
    print(line, end="", flush=True)


def stream_remote(command: list[str], remote: RemoteRun, ssh: contextlib.ExitStack,
                  *, write: Callable[[str], None] = print_line) -> int:
    """Pass each output line of the Mac work to write, and return the Mac exit status.

    remote.state is EXITED only when the Mac reported the exit status of the work.
    """
    process = ssh.enter_context(subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE))
    _ = ssh.callback(stop_command, process)
    remote.state = RemoteState.LIVE
    assert process.stdout is not None
    last = ""
    for raw in cast(BinaryIO, process.stdout):
        line = raw.decode(errors="replace").replace("\r\n", "\n")
        group = line.removeprefix("mac_group=").removesuffix("\n")
        if line.startswith("mac_group=") and line.endswith("\n") and group.isdigit():
            remote.group = int(group)
            continue
        write(line)
        last = line
    ssh_status = process.wait()
    code = last.removeprefix("mac_exit=").removesuffix("\n")
    if last.startswith("mac_exit=") and last.endswith("\n") and code.isdigit():
        status = int(code)
        remote.state = RemoteState.EXITED
        if descriptor := os.environ.get(MAC_GATE_EXIT_STATUS_FD):
            _ = os.write(int(descriptor), f"{status}\n".encode("ascii"))
        return status
    print("mac queue: the Mac returned no exit status", file=sys.stderr)
    return ssh_status or 255
