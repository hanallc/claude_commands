"""Hold the AWS gate controller code once and fork one controller for each run unit.

systemd starts this server from the socket unit that gate_fork_waiter creates. Each run unit runs
the waiter, which sends its standard streams, environment, folder and cgroup. The server forks a
child, moves it into the run unit's cgroup and runs the same controller code there. The children
share the imported code with the server, so each run adds only its own data.

The server lives only while a run lives. It exits when its last child has ended and no request
waits. The socket unit stays and starts a new server at the next request.
"""
from __future__ import annotations

from collections.abc import Mapping
import gc
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import traceback
from typing import TypedDict, cast

from scripts.aws_target import cloud_gate, gate_fork_waiter, gate_wait
from scripts.lib import conf, file_lock
from scripts.message import send_budget, session_send

CONTROLLER_MODULE = 'scripts.aws_target.cloud_gate'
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
    # Each run keeps the code that this server imports. Only this alert needs the staff code.
    from scripts.production import duty_alert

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
    _ = os.write(status, gate_fork_waiter.STARTED)
    return run_controller(gate_wait.Handoff(status, tuple(request['arguments'])))


def run_controller(handoff: gate_wait.Handoff) -> int:
    """Run the controller, report its exit status to the waiter and return it."""
    sys.argv = [cloud_gate.__file__ or CONTROLLER_MODULE, *handoff.arguments]
    try:
        code = cloud_gate.main(handoff)
    except SystemExit as stop:
        code = stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)
        if not isinstance(stop.code, int | None):
            print(stop.code, file=sys.stderr)
    except BaseException:
        traceback.print_exc()
        code = 1
    _ = sys.stdout.flush()
    _ = sys.stderr.flush()
    _ = os.write(handoff.status, bytes([code & 0xff]))
    return code


def resume(status: int, arguments: list[str]) -> int:
    """Continue a controller in the process that waited for its box as the small wait program."""
    # The controller had the default action for each stop signal before its wait.
    _ = signal.signal(signal.SIGINT, signal.SIG_DFL)
    os.set_inheritable(status, False)
    file_lock.take_inherited_fds()
    return run_controller(gate_wait.Handoff(status, tuple(arguments), resumed=True))


def end_run(runs: dict[int, int], run: int) -> None:
    """Collect the ended child of one pidfd and close the pidfd."""
    _ = os.waitpid(runs.pop(run), 0)
    os.close(run)


def serve(listener: socket.socket, identity: CodeIdentity) -> None:
    """Fork one controller for each request. Return when no run lives and no request waits."""
    # A pidfd becomes readable when its child ends. The key is the pidfd and the value is the child.
    runs: dict[int, int] = {}
    while True:
        ready = select.select([listener.fileno(), *runs], [], [], None if runs else 0)[0]
        if not ready:
            return
        for run in runs.keys() & set(ready):
            end_run(runs, run)
        if listener.fileno() not in ready:
            continue
        connection = listener.accept()[0]
        try:
            request, descriptors = read_request(connection)
        except (OSError, ValueError):
            connection.close()
            continue
        if (len(descriptors) != 4 or request.get('module') != CONTROLLER_MODULE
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
            for run in runs:
                os.close(run)
            try:
                code = run_child(request, descriptors)
            except BaseException:
                traceback.print_exc()
                code = 1
            os._exit(code)
        runs[os.pidfd_open(child)] = child
        for descriptor in descriptors:
            os.close(descriptor)
        try:
            connection.sendall(b'1')
        except OSError:
            pass
        connection.close()


def main(environment: Mapping[str, str] = os.environ) -> int:
    if sys.argv[1:2] == [gate_wait.RESUME]:
        return resume(int(sys.argv[2]), sys.argv[3:])
    if environment.get('LISTEN_FDS') != '1' or environment.get('LISTEN_PID') != str(os.getpid()):
        print('fork server: start it through its socket unit', file=sys.stderr)
        return 2
    marker = running_marker()
    alert_unclean_end(marker)
    _ = marker.write_text(f'{os.getpid()}\n')
    # Each child reports its status to its waiter. The server collects each ended child in serve().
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
