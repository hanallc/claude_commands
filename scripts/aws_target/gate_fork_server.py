"""Share the installed AWS gate code between run units.

systemd starts this server from the socket unit that gate_fork_waiter creates.
The server forks a child and moves it into the caller's cgroup to run one phase.
"""
from __future__ import annotations

from collections.abc import Mapping
import gc
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import traceback
from typing import NotRequired, TypedDict, cast

from scripts.aws_target import cloud_gate, gate_fork_waiter
from scripts.lib import conf
from scripts.message import send_budget, session_send
from scripts.production import duty_alert

CONTROLLER_MODULE = gate_fork_waiter.CONTROLLER_MODULE
RESTART_ALERT_KEY = 'fork_server_restart_to'
LISTEN_FD = 3
REQUEST_LIMIT_BYTES = 1 << 20


class ForkRequest(TypedDict):
    module: str
    arguments: list[str]
    environment: dict[str, str]
    folder: str
    cgroup: str
    python: str
    umask: int
    parent_pid: NotRequired[int]


type CodeIdentity = tuple[tuple[str, int, int], ...]


def code_identity() -> CodeIdentity:
    """Name each loaded scripts file with its change time and size."""
    rows: list[tuple[str, int, int]] = []
    for module in tuple(sys.modules.values()):
        path = getattr(module, '__file__', None)
        if isinstance(path, str) and '/scripts/' in path:
            try:
                status = os.stat(path)
            except OSError:
                rows.append((path, -1, -1))
            else:
                rows.append((path, status.st_mtime_ns, status.st_size))
    return tuple(sorted(rows))


def running_marker() -> Path:
    return gate_fork_waiter.socket_path().with_suffix('.running')


def alert_unclean_end(marker: Path) -> None:
    """Tell the duty holder when the last server ended with no clean exit."""
    try:
        previous = int(marker.read_text().strip())
    except (OSError, ValueError):
        return
    if previous == os.getpid() or Path(f'/proc/{previous}').exists():
        return
    try:
        recipient = duty_alert.configured(conf.read('cloud_gate'), RESTART_ALERT_KEY)
        text = recipient.message(f'The AWS gate fork server (pid {previous}) ended with no clean exit and started again. '
                                 + 'Live runs continue in their own units.')
        command = session_send.send_argv('--to', recipient.address, '--from', 'gate-fork-server', '--text', text,
                                         python_interpreter=Path.cwd() / 'scripts/lib/py', urgent=True)
        # Send from a separate unit, so the sender's memory and file cache do not count against the server cap.
        _ = subprocess.run(['systemd-run', '--user', '--collect', '--quiet', '--wait', '--pipe',
                            '--working-directory=' + str(Path.cwd()), '--', *command],
                           input='', text=True, capture_output=True, check=False, timeout=send_budget.seconds())
    except (OSError, subprocess.TimeoutExpired, conf.Unusable) as error:
        print(f'fork server: restart alert failed: {error}', file=sys.stderr, flush=True)


def read_request(connection: socket.socket) -> tuple[ForkRequest, list[int]]:
    received = socket.recv_fds(connection, REQUEST_LIMIT_BYTES, 4)
    descriptors: list[int] = received[1]
    chunks: list[bytes] = [received[0]]
    while not chunks[-1].endswith(b'\n') and (chunk := connection.recv(REQUEST_LIMIT_BYTES)):
        chunks.append(chunk)
    for descriptor in descriptors:
        os.set_inheritable(descriptor, False)
    request = cast(ForkRequest, json.loads(b''.join(chunks)))
    return request, descriptors


def cgroup_path(text: str) -> Path:
    for line in text.splitlines():
        if line.startswith('0::/'):
            return Path('/sys/fs/cgroup') / line.removeprefix('0::/')
    raise ValueError('The run has no cgroup v2 path')


def run_child(request: ForkRequest, descriptors: list[int]) -> int:
    """Run the controller in the forked child and return its exit status."""
    status = descriptors[3]
    for number in (signal.SIGCHLD, signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        _ = signal.signal(number, signal.SIG_DFL)
    procs = cgroup_path(request['cgroup']) / 'cgroup.procs'
    _ = procs.write_text(f'{os.getpid()}\n')
    for target, descriptor in enumerate(descriptors[:3]):
        _ = os.dup2(descriptor, target)
        os.close(descriptor)
    os.chdir(request['folder'])
    # The run unit sets the file mode mask, for example UMask=0077. The child takes it from the waiter.
    _ = os.umask(request['umask'])
    os.environ.clear()
    os.environ.update(request['environment'])
    sys.argv = [cloud_gate.__file__ or CONTROLLER_MODULE, *request['arguments']]
    _ = os.write(status, gate_fork_waiter.STARTED)
    try:
        code = cloud_gate.main(launch_owner_pid=request.get('parent_pid'))
    except SystemExit as stop:
        code = stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)
        if not isinstance(stop.code, int | None):
            print(stop.code, file=sys.stderr)
    except BaseException:
        traceback.print_exc()
        code = 1
    _ = sys.stdout.flush()
    _ = sys.stderr.flush()
    _ = os.write(status, bytes([code & 0xff]))
    return code


def serve(listener: socket.socket, identity: CodeIdentity) -> None:
    while True:
        connection = listener.accept()[0]
        try:
            request, descriptors = read_request(connection)
        except (OSError, ValueError):
            connection.close()
            continue
        arguments = request.get('arguments')
        parent_pid = cast(object, request.get('parent_pid'))
        if (len(descriptors) != 4 or request.get('module') != CONTROLLER_MODULE
                or not arguments or arguments[0] not in gate_fork_waiter.FORK_COMMANDS
                or (arguments[0] == '--launch' and not isinstance(parent_pid, int))
                or request.get('python') != sys.executable or code_identity() != identity):
            for descriptor in descriptors:
                os.close(descriptor)
            connection.close()
            if code_identity() != identity or request.get('python') != sys.executable:
                # Old code: exit, so the next connection starts a server with the current code.
                return
            continue
        _ = sys.stdout.flush()
        _ = sys.stderr.flush()
        child = os.fork()
        if child == 0:
            listener.close()
            connection.close()
            try:
                code = run_child(request, descriptors)
            except BaseException:
                traceback.print_exc()
                code = 1
            os._exit(code)
        for descriptor in descriptors:
            os.close(descriptor)
        try:
            connection.sendall(b'1')
        except OSError:
            pass
        connection.close()


def main(environment: Mapping[str, str] = os.environ) -> int:
    if environment.get('LISTEN_FDS') != '1' or environment.get('LISTEN_PID') != str(os.getpid()):
        print('fork server: start it through its socket unit', file=sys.stderr)
        return 2
    marker = running_marker()
    alert_unclean_end(marker)
    _ = marker.write_text(f'{os.getpid()}\n')
    # The kernel reaps the children; each child reports its status to its waiter.
    _ = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    # A stop of the unit is a clean exit: it removes the marker, so the next server sends no alert.
    _ = signal.signal(signal.SIGTERM, lambda _number, _frame: sys.exit(0))
    listener = socket.socket(fileno=LISTEN_FD)
    identity = code_identity()
    _ = gc.collect()
    gc.freeze()
    try:
        serve(listener, identity)
    finally:
        marker.unlink(missing_ok=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
