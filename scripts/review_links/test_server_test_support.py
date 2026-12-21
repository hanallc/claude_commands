"""Check that test servers finish their requests at shutdown."""
from __future__ import annotations

import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from typing import ClassVar, override

from scripts.review_links.server_test_support import JoiningHTTPServer


class ServerCloseTests(unittest.TestCase):
    def test_close_releases_a_connection_without_a_request(self) -> None:
        accepted = threading.Event()

        class IdleHandler(BaseHTTPRequestHandler):
            timeout: ClassVar[float | None] = 10

            @override
            def handle(self) -> None:
                accepted.set()
                super().handle()

        server = JoiningHTTPServer(("127.0.0.1", 0), IdleHandler)
        with socket.create_connection(("127.0.0.1", server.server_port)) as client:
            server.handle_request()
            self.assertTrue(accepted.wait(5))
            closer = threading.Thread(target=server.server_close)
            closer.start()
            closer.join(8)
            self.assertFalse(closer.is_alive(), "Server close still waits for the first request line")
            self.assertEqual(client.recv(1), b"")

    def test_close_allows_a_response_to_finish(self) -> None:
        started = threading.Event()

        class ReplyHandler(BaseHTTPRequestHandler):
            timeout: ClassVar[float | None] = 10

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "10")
                self.end_headers()
                _ = self.wfile.write(b"first")
                started.set()
                # The server ends the read when it starts to close.
                if self.rfile.read(1) == b"":
                    _ = self.wfile.write(b"final")

        server = JoiningHTTPServer(("127.0.0.1", 0), ReplyHandler)
        with socket.create_connection(("127.0.0.1", server.server_port), timeout=10) as client:
            client.sendall(b"GET / HTTP/1.0\r\n\r\n")
            server.handle_request()
            self.assertTrue(started.wait(5))
            server.server_close()
            with client.makefile("rb") as response:
                self.assertEqual(response.read().split(b"\r\n\r\n", 1)[1], b"firstfinal")
