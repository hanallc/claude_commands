"""Start a Review Links test server with a defined recovery lifetime."""
from __future__ import annotations

import os
import socket
import threading
from collections.abc import Generator
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.review_links import serve


class OpenConnections:
    """Track the sockets until the server closes their requests."""

    def __init__(self) -> None:
        self._sockets: set[socket.socket] = set()
        self._lock: threading.Lock = threading.Lock()

    def accept(self, connection: tuple[socket.socket, tuple[str, int]]) -> tuple[socket.socket, tuple[str, int]]:
        with self._lock:
            self._sockets.add(connection[0])
        return connection

    def remove(self, request: socket.socket | tuple[bytes, socket.socket]) -> None:
        if isinstance(request, socket.socket):
            with self._lock:
                self._sockets.discard(request)

    def end_reads(self) -> None:
        # Chrome can connect without sending a request. Let active handlers finish their replies.
        with self._lock:
            for request in self._sockets:
                with suppress(OSError):
                    request.shutdown(socket.SHUT_RD)


class JoiningHTTPServer(ThreadingHTTPServer):
    daemon_threads: bool = False

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]) -> None:
        self.connections: OpenConnections = OpenConnections()
        super().__init__(address, handler)

    @override
    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        return self.connections.accept(cast(tuple[socket.socket, tuple[str, int]], super().get_request()))

    @override
    def close_request(self, request: socket.socket | tuple[bytes, socket.socket]) -> None:
        self.connections.remove(request)
        super().close_request(request)

    @override
    def server_close(self) -> None:
        self.connections.end_reads()
        super().server_close()


class ReviewLinksTestServer(serve.ReviewLinksServer):
    daemon_threads: bool = False

    def __init__(self, address: tuple[str, int], root: Path, *, initialize_review: bool = False) -> None:
        self.connections: OpenConnections = OpenConnections()
        super().__init__(address, root, initialize_review=initialize_review)

    @override
    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        return self.connections.accept(cast(tuple[socket.socket, tuple[str, int]], super().get_request()))

    @override
    def close_request(self, request: socket.socket | tuple[bytes, socket.socket]) -> None:
        self.connections.remove(request)
        super().close_request(request)

    @override
    def server_close(self) -> None:
        self.connections.end_reads()
        super().server_close()

    @override
    def service_actions(self) -> None:
        """Let tests control when server maintenance runs."""


@contextmanager
def started_review_server(address: tuple[str, int], root: Path, *,
                          initialize_review: bool = False) -> Generator[serve.ReviewLinksServer]:
    """Finish startup recovery before handing the server to the test."""
    # The Review root is the served root, as in serve.main, so startup recovery reads no live attachment folder.
    with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root)}):
        constructor_thread = threading.current_thread()
        startup_workers: list[threading.Thread] = []

        class StartupRecoveryThread(threading.Thread):
            @override
            def start(self) -> None:
                super().start()
                if threading.current_thread() is constructor_thread:
                    startup_workers.append(self)

        # The Review cache creates and closes its own worker.
        with patch.object(serve, "threading", wraps=threading, Thread=StartupRecoveryThread):
            server = ReviewLinksTestServer(address, root, initialize_review=initialize_review)
        with server:
            for worker in startup_workers:
                worker.join(TEST_HANG_GUARD_SECS)
                if worker.is_alive():
                    raise AssertionError("Startup recovery did not finish.")
            yield server
