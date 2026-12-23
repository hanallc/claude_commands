"""Ask the build queue which machine a producer pinned this caller's next run to (List 2602).

verify.sh starts this once for each call. It imports only the wire format: the full admission client
costs about 0.2 CPU s to start, and this module about a fifth of that.
"""
from __future__ import annotations

import os
import socket
import sys
import time
import uuid

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from scripts.build_queue import admission_code, admission_wire as wire
from scripts.lib import conf


def query_timeout_seconds() -> float | None:
    """The configured wait for a query answer, or None when the setting is not usable."""
    with conf.diagnostics(report=False):
        result = conf.read("build_admission").origin("query_timeout_seconds", float)
    return None if isinstance(result, conf.UnavailableValue) else result.value


def machine_pin() -> wire.MachinePin:
    """Ask once which machine a producer pinned this caller's next run to (List 2602).

    A queue that does not answer at once has no permission to give; the queue pins a permitted run's steps anyway.
    """
    timeout = query_timeout_seconds()
    if timeout is None:
        return wire.MachinePin("")
    # The run key lets the queue skip a permission that found this run in line (L3152).
    request = wire.MachinePinRequest(code_version=admission_code.caller_code_version(), request_id=uuid.uuid4().hex,
                                     run=wire.parse_run_identity(os.environ.get("BUILDLOG_RUN", "")))
    deadline = time.monotonic() + timeout
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(str(wire.admission_socket_path()))
            connection.sendall(wire.encode_request(request).encode())
            pending = bytearray()
            while b"\n" not in pending:
                connection.settimeout(max(deadline - time.monotonic(), 0.001))
                chunk = connection.recv(65536)
                if not chunk:
                    return wire.MachinePin("")
                pending.extend(chunk)
        reply = wire.parse_reply(bytes(pending[:pending.index(b"\n")]), request)
    except (OSError, ValueError, wire.AdmissionUnavailable):
        return wire.MachinePin("")
    return reply if isinstance(reply, wire.MachinePin) else wire.MachinePin("")


def main() -> int:
    """Print the machine, the producer and the reason, separated by tabs, or nothing."""
    pin = machine_pin()
    if pin.machine:
        print(f"{pin.machine}\t{pin.producer}\t{pin.words}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
