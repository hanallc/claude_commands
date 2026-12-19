"""Keep the Accounts imports in one process. Fork each page from that process."""
from __future__ import annotations

from collections.abc import Callable
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from typing import final

from scripts.lib.process_group import send_process_group


def serve(render: Callable[[], int]) -> int:
    """The server owns the other end of this socket. Exit on close or exec."""
    with socket.socket(fileno=0) as control:
        while True:
            request, streams = socket.recv_fds(control, 1, 2)[:2]
            if not request:
                return 0
            reader, writer = os.pipe()
            pid = os.fork()
            if pid == 0:
                code = 1
                try:
                    control.close()
                    os.close(reader)
                    for target, stream in enumerate(streams, 1):
                        _ = os.dup2(stream, target)
                        os.close(stream)
                    code = render()
                    _ = sys.stdout.flush()
                    _ = sys.stderr.flush()
                except BaseException:
                    traceback.print_exc()
                    _ = sys.stderr.flush()
                finally:
                    os._exit(code)
            for stream in streams:
                os.close(stream)
            os.close(writer)
            # The render holds the pipe open until it exits. Also detect a lost server.
            try:
                ready, _, _ = select.select([control.fileno(), reader], [], [])
            finally:
                os.close(reader)
            if reader not in ready:
                os.kill(pid, signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
            if reader not in ready:
                return 0
            control.sendall(os.waitstatus_to_exitcode(status).to_bytes(2, signed=True))


@final
class Renderer:
    def __init__(self, command: tuple[str, ...]) -> None:
        self.command = command
        self.lock = threading.Lock()
        self.child: subprocess.Popen[bytes] | None = None
        self.control: socket.socket | None = None

    def start(self) -> None:
        with self.lock:
            _ = self._connect()

    def _connect(self) -> socket.socket:
        if self.control is None:
            control, peer = socket.socketpair()
            try:
                with peer:
                    self.child = subprocess.Popen(self.command, stdin=peer.fileno(), start_new_session=True)
            except BaseException:
                control.close()
                raise
            self.control = control
        return self.control

    def close(self) -> None:
        with self.lock:
            self._stop()

    def _stop(self) -> None:
        if self.child is not None and self.control is not None:
            # Include the current render and its helpers if the deadline expires.
            try:
                send_process_group(self.child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.control.close()
            _ = self.child.wait()
            self.child = self.control = None

    def run(self, seconds: float) -> subprocess.CompletedProcess[bytes]:
        deadline = time.monotonic() + seconds
        with self.lock:
            retry = True
            while True:
                try:
                    return self._request(deadline)
                except TimeoutError as error:
                    self._stop()
                    raise subprocess.TimeoutExpired(self.command, seconds) from error
                except ConnectionError:
                    self._stop()
                    if not retry:
                        raise
                    retry = False
                except OSError:
                    self._stop()
                    raise

    def _request(self, deadline: float) -> subprocess.CompletedProcess[bytes]:
        control = self._connect()
        # Use separate files for each request so large pages and warnings cannot block each other.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            _ = socket.send_fds(control, [b"R"], [output.fileno(), errors.fileno()])
            status = b""
            while len(status) < 2:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                control.settimeout(remaining)
                chunk = control.recv(2 - len(status))
                if not chunk:
                    raise ConnectionError("the Accounts render process stopped")
                status += chunk
            _ = output.seek(0)
            _ = errors.seek(0)
            return subprocess.CompletedProcess(self.command, int.from_bytes(status, signed=True), output.read(), errors.read())
