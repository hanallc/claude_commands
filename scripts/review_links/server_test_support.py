"""Start a Review Links test server with a defined recovery lifetime."""
from __future__ import annotations

import os
import socket
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from functools import cached_property
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.review_links import change_page, serve, start_order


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


class EndReadsAtClose:
    """End idle reads before the HTTP server joins its request threads."""

    @cached_property
    def connections(self) -> OpenConnections:
        return OpenConnections()

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        server = cast(ThreadingHTTPServer, super())
        return self.connections.accept(cast(tuple[socket.socket, tuple[str, int]], server.get_request()))

    def close_request(self, request: socket.socket | tuple[bytes, socket.socket]) -> None:
        self.connections.remove(request)
        cast(ThreadingHTTPServer, super()).close_request(request)

    def server_close(self) -> None:
        self.connections.end_reads()
        cast(ThreadingHTTPServer, super()).server_close()


class JoiningHTTPServer(EndReadsAtClose, ThreadingHTTPServer):
    daemon_threads: bool = False


class ReviewLinksTestServer(EndReadsAtClose, serve.ReviewLinksServer):
    # The test removes the served folder after close. Join all request threads before the test removes it.
    daemon_threads: bool = False

    def __init__(self, address: tuple[str, int], root: Path, *, mode: serve.ServerMode = serve.ServerMode.LIVE,
                 initialize_review: bool = False) -> None:
        self._new_item_deliveries: list[threading.Thread] = []
        super().__init__(address, root, mode=mode, initialize_review=initialize_review)

    @override
    def start_new_item_delivery(self, deliver: Callable[[], object], *,
                                claim: change_page.MessageDelivery | None) -> threading.Thread | None:
        worker = super().start_new_item_delivery(deliver, claim=claim)
        if worker is not None:
            self._new_item_deliveries.append(worker)
        return worker

    def finish_new_item_deliveries(self) -> None:
        while self._new_item_deliveries:
            worker = self._new_item_deliveries[0]
            worker.join(TEST_HANG_GUARD_SECS)
            if worker.is_alive():
                raise AssertionError("A New item delivery did not finish.")
            del self._new_item_deliveries[0]

    @override
    def server_close(self) -> None:
        super().server_close()
        # A send thread is not a request thread. It can write until the send holds stop.
        if not self.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS):
            raise AssertionError("The send holds did not stop.")
        self.finish_new_item_deliveries()

    @override
    def service_actions(self) -> None:
        """Let tests control when server maintenance runs."""


@contextmanager
def started_review_server(address: tuple[str, int], root: Path, *,
                          initialize_review: bool = False) -> Generator[ReviewLinksTestServer]:
    """Finish startup recovery before handing the server to the test."""
    # The Review root is the served root, as in serve.main, so startup recovery reads no live attachment folder.
    # The test reads no item before the start jobs finish, so they need no quiet time.
    with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root)}), patch.object(start_order, "QUIET_SECONDS", 0.0):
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
            if any(worker.is_alive() for worker in startup_workers):
                # Recovery posts stored sends to this server. The caller starts its own listener after the yield.
                listener = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
                listener.start()
                try:
                    for worker in startup_workers:
                        worker.join(TEST_HANG_GUARD_SECS)
                        if worker.is_alive():
                            raise AssertionError("Startup recovery did not finish.")
                finally:
                    server.shutdown()
                    listener.join()
            yield server
