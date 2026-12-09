"""Run a bounded SSH command and read its text output."""

import subprocess

DEFAULT_TIMEOUT_SECONDS = 120


def timeout_detail(error: subprocess.TimeoutExpired) -> str:
    """Describe the timeout and include output from both streams."""
    streams = [output.decode(errors="replace")
               for output in (error.stderr, error.stdout) if output]
    return f"timed out after {error.timeout:g} seconds" + "".join(f"; {output.strip()}" for output in streams)


def run(remote: str, *, ssh_program: str, host: str,
        timeout: float = DEFAULT_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str] | str:
    """Run the command or return the reason it could not run."""
    command = [ssh_program, "-o", "BatchMode=yes", host, remote]
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
        return subprocess.CompletedProcess(command, result.returncode, result.stdout.decode(errors="replace"),
                                           result.stderr.decode(errors="replace"))
    except subprocess.TimeoutExpired as error:
        return timeout_detail(error)
    except OSError as error:
        return str(error)
