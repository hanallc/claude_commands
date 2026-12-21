"""Send sequential shell commands to a fixture that forks one child per request."""

from collections.abc import Callable
import os
from pathlib import Path
import socket
import subprocess

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


def serve_commands(server: socket.socket, run: Callable[
    [list[str], Path, dict[str, str], float], subprocess.CompletedProcess[str],
]) -> None:
    """An empty field ends each request. The arg prefix preserves empty arguments."""
    packet = bytearray()
    while block := server.recv(65536):
        packet.extend(block)
        if not packet.endswith(b"\0\0"):
            continue
        folder, mask, count, *fields = os.fsdecode(bytes(packet[:-2])).split("\0")
        packet.clear()
        argv = [value.removeprefix("arg:") for value in fields[:int(count)]]
        environment = dict(entry.split("=", 1) for entry in fields[int(count):])
        _ = os.umask(int(mask, 8))
        result = run(argv, Path(folder), environment, TEST_HANG_GUARD_SECS)
        server.sendall(f"{result.stdout}\0{result.stderr}\0{result.returncode}\0".encode())


def shell_request(fd: int) -> str:
    """Return Bash code that sends one command and returns its text streams and status."""
    return rf"""{{
    printf '%s\0%s\0%s\0' "$PWD" "$(umask)" "$#"
    printf 'arg:%s\0' "$@"
    env -0
    printf '\0'
}} >&{fd}
IFS= read -r -d '' out <&{fd}
IFS= read -r -d '' err <&{fd}
IFS= read -r -d '' status <&{fd}
printf '%s' "$out"
printf '%s' "$err" >&2
exit "$status"
"""
