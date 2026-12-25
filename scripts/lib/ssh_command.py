"""Run a bounded SSH command and read its text output."""

import os
import shlex
import subprocess
import sys

from scripts.agents.staff_record import OWNER_MACHINE
from scripts.lib import conf, peer_reach

DEFAULT_TIMEOUT_SECONDS = 120


class OwnerSilent(OSError):
    """natedev gave no answer to a read of the Mac."""


def show(done: subprocess.CompletedProcess[str]) -> int:
    """Print the output of a remote command and return its exit code."""
    print(done.stdout, end="")
    print(done.stderr, end="", file=sys.stderr)
    return done.returncode


def timeout_detail(error: subprocess.TimeoutExpired) -> str:
    """Describe the timeout and include output from both streams."""
    streams = [output.decode(errors="replace")
               for output in (error.stderr, error.stdout) if output]
    return f"timed out after {error.timeout:g} seconds" + "".join(f"; {output.strip()}" for output in streams)


def run(remote: str, *, ssh_program: str, host: str,
        timeout: float = DEFAULT_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str] | str:
    """Run the command or return the reason it could not run."""
    return run_command([ssh_program, "-o", "BatchMode=yes", host, remote], timeout)


def run_command(command: list[str], timeout: float) -> subprocess.CompletedProcess[str] | str:
    """Run a full SSH command or return the reason it could not run."""
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
        return subprocess.CompletedProcess(command, result.returncode, result.stdout.decode(errors="replace"),
                                           result.stderr.decode(errors="replace"))
    except subprocess.TimeoutExpired as error:
        return timeout_detail(error)
    except OSError as error:
        return str(error)


def _owner_seconds() -> int:
    return conf.read_or_repository("live_settings").whole(f"{OWNER_MACHINE}_forward_seconds")


def run_owner(remote: str, *, ssh_program: str) -> subprocess.CompletedProcess[str] | str:
    """Run the command on natedev or return the reason it could not run.

    A failed connection ends after the short limit of peer_reach, and its record answers the next calls at once.
    """
    timeout = _owner_seconds()

    def call(command: list[str]) -> peer_reach.Reply:
        done = run_command([ssh_program, *command[1:]], timeout)
        return (None, "", done) if isinstance(done, str) else (done.returncode, done.stdout, done.stderr)

    code, output, errors = peer_reach.run(OWNER_MACHINE, [remote], call)
    return errors if code is None else subprocess.CompletedProcess(remote, code, output, errors)


def no_answer(done: subprocess.CompletedProcess[str] | str, unknown: str) -> str | None:
    """Say why natedev gave no answer, or return None after an answer. Without a connection nothing was sent."""
    if isinstance(done, str):
        reason, result = done, unknown
    elif done.returncode != peer_reach.SSH_NOT_CONNECTED:
        return None
    else:
        reason = " ".join(done.stderr.split())
        result = "Nothing was sent." if not done.stdout and peer_reach.NOT_CONNECTED.search(done.stderr) else unknown
    return f"{reason}. {result}" if result else reason


def caller_prefix() -> str:
    """Name the caller session for the remote command. Each value stays in its own variable, which tells the family."""
    return "".join(f"{name}={shlex.quote(os.environ.get(name, ''))} "
                   for name in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"))


def _owner_command(script: str, arguments: list[str], *, record: bool) -> str:
    command = f'"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/{script}" '
    if record:
        # A relative path must not find a file of the natedev home folder.
        command = "cd / && " + caller_prefix() + command
    return command + shlex.join(arguments)


def read(script: str, arguments: list[str], *, ssh_program: str) -> subprocess.CompletedProcess[str]:
    """Return the answer of natedev to a read that carries its caller. Raise OwnerSilent without an answer."""
    done = run_owner(_owner_command(script, arguments, record=True), ssh_program=ssh_program)
    if isinstance(done, str) or done.returncode == peer_reach.SSH_NOT_CONNECTED:
        errors = done if isinstance(done, str) else done.stderr
        raise OwnerSilent(f"{OWNER_MACHINE} does not answer ({' '.join(errors.split())})")
    return done


def forward(script: str, arguments: list[str], *, label: str, ssh_program: str, record: bool = False, returned: str = "") -> int:
    """Run a command on natedev and return its output and exit code. A record command carries its caller.

    The returned words follow the reason when natedev gives no answer.
    """
    done = run_owner(_owner_command(script, arguments, record=record), ssh_program=ssh_program)
    unknown = "The result is not known. Read the record before you repeat the command." if record else ""
    if (failure := no_answer(done, unknown)) is not None:
        print(f"{label}: {OWNER_MACHINE}: {failure}" + (f" {returned}" if returned else ""), file=sys.stderr)
        if isinstance(done, str):
            return 1
        print(done.stdout, end="")
        return done.returncode
    assert not isinstance(done, str)
    _ = show(done)
    if record and done.returncode and any(os.path.isfile(part) for arg in arguments for part in (arg, arg.partition("=")[2])):
        print(f"{OWNER_MACHINE} cannot read a file of the Mac. Copy the file to {OWNER_MACHINE} and use its path there.",
              file=sys.stderr)
    return done.returncode
