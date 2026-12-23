"""Run a bounded SSH command and read its text output."""

import subprocess
import sys

DEFAULT_TIMEOUT_SECONDS = 120


class NatedevSilent(OSError):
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
