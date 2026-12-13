"""Wait for a copy command after the owner replaces Python with Bash."""
from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryFile
from typing import BinaryIO, NoReturn, TextIO, cast


RESUME_FD = "COPIES_WAIT_STATE_FD"
LAUNCH_FD = "COPIES_WAIT_LAUNCH_FD"
SUPERVISOR_ENTRY = "COPIES_WAIT_SUPERVISOR_ENTRY"
PREPARED_GATE_FD = "BUILDLOG_PREPARED_GATE_FD"


def shell_entry(command: str, loader: int) -> str:
    return f"exec {loader}<&-; unset BASH_ENV; {command}; exit $?\n"


def write_entry(stream: BinaryIO, text: str) -> None:
    _ = stream.write(os.fsencode(text))
    stream.flush()
    _ = stream.seek(0)


def read_status(path: Path) -> int:
    status = int(path.read_text(encoding="ascii"))
    if not 0 <= status <= 255:
        raise ValueError("invalid copy command status")
    return status


@contextmanager
def resume_command(state: str, pin: Path, original_args: Sequence[str]) -> Generator[tuple[str, int]]:
    with TemporaryFile() as state_file:
        write_entry(state_file, state)
        descriptor = state_file.fileno()
        resume = [f"{RESUME_FD}={descriptor}"]
        if "BASH_ENV" in os.environ:
            resume.append(f"BASH_ENV={os.environ['BASH_ENV']}")
        yield shlex.join(("env", *resume, sys.executable, "-IB", str(pin / "copies/copies.py"), *original_args)), descriptor


def exec_wait(command: str, original: Path, original_args: Sequence[str], retained: Sequence[int]) -> NoReturn:
    with TemporaryFile() as loader:
        fd = loader.fileno()
        write_entry(loader, shell_entry(command, fd))
        for descriptor in (*retained, fd):
            os.set_inheritable(descriptor, True)
        owner_env = {**os.environ, "BASH_ENV": f"/dev/fd/{fd}"}
        _ = owner_env.pop("SHELLOPTS", None)
        try:
            os.execvpe("bash", ("bash", "-s", "--", str(original), *original_args), owner_env)
        finally:
            for descriptor in retained:
                os.set_inheritable(descriptor, False)


def place(command: Sequence[str], *, original: Path, original_args: Sequence[str], retained: Sequence[int]) -> NoReturn:
    # Retain the copies.py command line while Bash runs the queue's wait script.
    exec_wait("source " + shlex.join(command[1:]), original, original_args, retained)


def launch_command() -> NoReturn:
    """Start the command after the Bash owner installs its stop traps."""
    with os.fdopen(int(os.environ.pop(LAUNCH_FD)), "rb") as state:
        reader, gate_reader, gate_writer, error_path, bash_env, *arguments = cast(list[str | None], json.load(state))
    assert reader is not None and error_path is not None
    command = [word for word in arguments if word is not None]
    with os.fdopen(int(reader), "rb", buffering=0) as pipe:
        if pipe.read(1) != b"\n":
            raise SystemExit(143)
    if gate_reader and gate_writer:
        os.environ[PREPARED_GATE_FD] = gate_reader
        with os.fdopen(int(gate_writer), "wb", buffering=0) as token:
            _ = token.write(f"{os.getpid()}\n".encode("ascii"))
    if bash_env is not None:
        os.environ["BASH_ENV"] = bash_env
    try:
        os.execvpe(command[0], command, os.environ)
    except OSError as error:
        error.filename = command[0]
        _ = Path(error_path).write_text(str(error))
        raise SystemExit(2) from None


def run(arguments: Sequence[str], *, cwd: Path, environment: dict[str, str], child_fds: tuple[int, ...],
        retained_fds: tuple[int, ...], state: str, pin: Path, original: Path,
        original_args: Sequence[str], status: Path, prepared_gate: bool) -> NoReturn:
    """Use the shared supervisor and retain the original copies command line."""
    from scripts.lib import process_start

    born = process_start.process_start(os.getpid())
    if not isinstance(born, process_start.Started):
        raise OSError("the copy owner has no live process identity")
    with ExitStack() as files:
        def keep(descriptor: int) -> int:
            _ = files.callback(os.close, descriptor)
            return descriptor

        start_reader, start_writer = os.pipe()
        _ = keep(start_reader)
        start_pipe = files.enter_context(os.fdopen(start_writer, "wb", buffering=0))
        gate_fds = tuple(map(keep, os.pipe())) if prepared_gate else ()
        gate_read, gate_write = map(str, gate_fds) if gate_fds else ("", "")
        out, err = keep(os.dup(1)), keep(os.dup(2))
        child_loader = files.enter_context(TemporaryFile())
        launch_file = files.enter_context(TemporaryFile())
        supervisor = original.parent.parent / "direct/verify_wait_child.sh"
        flags = ("--watch-owner", str(os.getpid()), born.start, str(status), "0", str(out), str(err))
        source = pin / "direct/verify_wait_child.sh"
        loader = child_loader.fileno()
        launch = (sys.executable, "-IB", str(pin / "copies/copy_wait.py"))
        launch_fd = launch_file.fileno()
        close_fds = " ".join(map(str, (start_reader, *gate_fds, launch_fd)))
        supervise = (f"copies_wait_close_fds=({close_fds}); {SUPERVISOR_ENTRY}=1; source "
                     + shlex.join((str(source), *flags, *launch)))
        write_entry(child_loader, shell_entry(supervise, loader))
        launch_state = (str(start_reader), gate_read, gate_write, str(status.with_suffix(".error")),
                        environment.get("BASH_ENV"), *arguments)
        write_entry(launch_file, json.dumps(launch_state))
        child_env = {**environment, "BASH_ENV": f"/dev/fd/{loader}", LAUNCH_FD: str(launch_fd)}
        child = subprocess.Popen(("bash", "-s", "--", str(supervisor), *flags, *arguments), cwd=cwd,
                                 env=child_env, stdout=subprocess.PIPE, text=True,
                                 pass_fds=(*child_fds, start_reader, *gate_fds, out, err, loader, launch_fd))
        ready = cast(TextIO, child.stdout)
        try:
            with ready:
                reply = ready.readline().strip()
            if not reply.isdecimal() or int(reply) <= 0:
                raise OSError("the copy supervisor did not report a command PID")
            pid = int(reply)
            # An interrupted command can close the start pipe.
            start = (f'if [[ -z ${{copy_started:-}} ]]; then {{ printf "\\n" >&{start_writer}; }} 2>/dev/null; '
                     f'exec {start_writer}>&-; copy_started=1; fi')
            stop = (f'exec {start_writer}>&-; copy_started=1; stop_signal="${{WAIT_END#stopped }}"; '
                    f'[[ "$stop_signal" != INT ]] || stop_signal=KILL; kill -s "$stop_signal" {pid} 2>/dev/null || true')
            finish, state_fd = files.enter_context(resume_command(state, pin, original_args))
            wait_args = ("--pid", str(child.pid), "--step", start, "--on-stop", stop, "--finish", finish)
            wait = (f"source {shlex.quote(str(source))}; source {shlex.quote(str(pin / 'lib/wait.sh'))}"
                    f' --interval "$verify_wait_interval" {shlex.join(wait_args)}')
            exec_wait(wait, original, original_args, (*retained_fds, start_writer, state_fd))
        finally:
            # An error before exec closes the start pipe before cleanup resumes.
            start_pipe.close()
            _ = child.wait()


if __name__ == "__main__":
    launch_command()
