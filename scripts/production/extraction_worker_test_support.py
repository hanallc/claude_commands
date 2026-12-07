"""Stand-in spawn worker targets for test_affected_modules.

A spawn child imports the module of its target. These targets live here, not in
the test module, so each child imports only source_facts.
"""
from __future__ import annotations

from multiprocessing.connection import Connection
import os
import signal
from typing import cast
from unittest import mock

from scripts.production import source_facts


def block_extraction_worker(connection: Connection) -> None:
    with connection:
        _ = cast(object, connection.recv())
        connection.send(os.getpid())
        signal.pause()


def kill_extraction_worker_for_new_test(connection: Connection, *, partial_result: bool) -> None:
    with connection:
        sources = cast(list[source_facts.IndexedSource], connection.recv())
        if any(path == "scripts/checks/test_new.py" for _, path, _ in sources):
            if partial_result:
                # Write a frame header and one byte before the worker dies.
                _ = os.write(connection.fileno(), b"\x00\x00\x00\x08\x00")
            os.kill(os.getpid(), signal.SIGKILL)
        connection.send(source_facts.extract_slice_results(sources))


def fail_extraction_worker(connection: Connection) -> None:
    with mock.patch.object(source_facts, "extract_facts", side_effect=ValueError("unsupported operand type")):
        source_facts.extract_slice(connection)
