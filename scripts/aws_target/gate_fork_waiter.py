"""Run one installed AWS gate phase through the fork server.

The waiter sends its standard streams, environment, folder, and cgroup.
The server moves the child into the caller's cgroup so it receives stop signals.
If the server cannot start the phase, the waiter runs it in the caller's unit.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from typing import cast

SERVER_MODULE = 'scripts.aws_target.gate_fork_server'
CONTROLLER_MODULE = 'scripts.aws_target.cloud_gate'
SHORT_COMMANDS = ('--launch', '--step', '--finish', '--cleanup')
FORK_COMMANDS = (*SHORT_COMMANDS, '--worker')
INSTALLED_ROOT = Path(__file__).resolve().parents[2]
STARTED = b'S'


def server_unit() -> str:
    """Name one server for each code checkout, so a server runs only the code of its callers."""
    return 'cloud-gate-fork-' + sha256(str(Path.cwd().resolve()).encode()).hexdigest()[:12]


def socket_path() -> Path:
    return Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}') / (server_unit() + '.sock')


def start_server(path: Path, memory_max_mib: int, home: Path) -> None:
    """Create the socket unit. A unit that exists already is not an error."""
    _ = subprocess.run(['systemd-run', '--user', '--collect', '--quiet', '--unit=' + server_unit(),
                        '--socket-property=ListenStream=' + str(path), '--socket-property=SocketMode=0600',
                        f'--property=MemoryMax={memory_max_mib}M', '--property=KillMode=process',
                        '--working-directory=' + str(home), str(home / 'scripts/lib/py'), '-I', '-m', SERVER_MODULE],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def connect(path: Path) -> socket.socket | None:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(str(path))
    except OSError:
        client.close()
        return None
    return client


def hand_over(client: socket.socket, module: str, arguments: list[str], status: int) -> bool:
    """Send the request and the descriptors. Return True when the server accepted the request."""
    mask = os.umask(0o077)
    _ = os.umask(mask)
    request = {'module': module, 'arguments': arguments, 'environment': dict(os.environ), 'folder': os.getcwd(),
               'cgroup': Path('/proc/self/cgroup').read_text(), 'python': sys.executable, 'umask': mask,
               'parent_pid': os.getppid()}
    try:
        _ = socket.send_fds(client, [json.dumps(request).encode() + b'\n'], [0, 1, 2, status])
        client.shutdown(socket.SHUT_WR)
        return client.recv(1) == b'1'
    except OSError:
        return False
    finally:
        client.close()


def wait_for_controller(reader: int) -> int | None:
    """Return the exit status, or None when the controller ended before it started."""
    data = b''
    while chunk := os.read(reader, 64):
        data += chunk
    if not data.startswith(STARTED):
        return None
    code = data[len(STARTED):]
    return code[0] if code else 1


def run_here(module: str, arguments: list[str]) -> None:
    print('Cloud gate fork server did not start the controller. '
          + f'The unit runs {module} itself.', file=sys.stderr, flush=True)
    python = str(INSTALLED_ROOT / 'scripts/lib/py')
    os.execv(python, [python, '-I', '-m', module, *arguments])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument('--memory-max-mib', type=int, required=True)
    _ = parser.add_argument('module')
    _ = parser.add_argument('arguments', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    module = cast(str, args.module)
    arguments = cast(list[str], args.arguments)
    if module != CONTROLLER_MODULE or not arguments or arguments[0] not in FORK_COMMANDS:
        parser.error('The waiter requires an AWS gate command')
    memory_max_mib = cast(int, args.memory_max_mib)
    path = socket_path()
    for attempt in range(2):
        client = connect(path)
        if client is None and attempt == 0:
            start_server(path, memory_max_mib, INSTALLED_ROOT)
            client = connect(path)
        if client is None:
            break
        reader, writer = os.pipe()
        accepted = hand_over(client, module, arguments, writer)
        os.close(writer)
        if accepted:
            # The cgroup gives a stop signal to the controller. Wait for its status.
            _ = signal.signal(signal.SIGTERM, signal.SIG_IGN)
            _ = signal.signal(signal.SIGINT, signal.SIG_IGN)
            status = wait_for_controller(reader)
            os.close(reader)
            if status is not None:
                return status
            break
        os.close(reader)
        # A server with old code exits without an answer. The next connection starts a new server.
    run_here(module, arguments)
    return 1


if __name__ == '__main__':
    sys.exit(main())
