"""Ask the build queue which machine a producer pinned this caller's run to (List 2602).

verify.sh starts this once for each call. It imports only the wire format: the full admission client
costs about 0.2 CPU s to start, and this module about a fifth of that.
"""
from __future__ import annotations

from dataclasses import dataclass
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
from scripts.lib import conf, waits

# verify.sh reads this exit status as: the queue gave no answer, and the output is the reason.
NO_ANSWER_STATUS = 75


@dataclass(frozen=True)
class NoAnswer:
    """The queue did not say which machine the run has. This is not the same as a run with no permission."""

    reason: str


def machine_pin() -> wire.MachinePin | NoAnswer:
    """Ask which machine a producer pinned this caller's run to (List 2602).

    A busy service can answer late, and a service that loads new code can close the connection. So wait for the
    answer, and ask again after a lost connection, until the wait limit of a fast read ends (List 6487).
    """
    try:
        with conf.diagnostics(report=False):
            limit = waits.read(waits.WaitSize.FAST)
            pause = conf.read("build_admission").number("query_timeout_seconds")
    except conf.Unusable as error:
        return NoAnswer(f"no answer from the build queue: {error}")
    deadline = time.monotonic() + limit.seconds
    while True:
        try:
            return _ask(deadline)
        except FileNotFoundError:
            return NoAnswer("no answer from the build queue: it has no socket")
        except TimeoutError:
            pass
        except (ValueError, wire.AdmissionUnavailable) as error:
            return NoAnswer(f"the build queue gave an answer that this run cannot read: {error}")
        except OSError:
            time.sleep(max(min(pause, deadline - time.monotonic()), 0))
        if time.monotonic() >= deadline:
            return NoAnswer(f"no answer from the build queue in {limit.seconds:g} s")


def _ask(deadline: float) -> wire.MachinePin | NoAnswer:
    """Ask one time. Raise TimeoutError at the deadline, and another OSError when the connection is lost."""
    # The run key lets the queue skip a permission that found this run in line (L3152).
    request = wire.MachinePinRequest(code_version=admission_code.caller_code_version(), request_id=uuid.uuid4().hex,
                                     run=wire.parse_run_identity(os.environ.get("BUILDLOG_RUN", "")))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(_remaining(deadline))
        connection.connect(str(wire.admission_socket_path()))
        connection.sendall(wire.encode_request(request).encode())
        pending = bytearray()
        while b"\n" not in pending:
            connection.settimeout(_remaining(deadline))
            chunk = connection.recv(65536)
            if not chunk:
                raise ConnectionResetError("the build queue closed the connection")
            pending.extend(chunk)
    reply = wire.parse_reply(bytes(pending[:pending.index(b"\n")]), request)
    if isinstance(reply, wire.MachinePin):
        return reply
    if isinstance(reply, wire.Refused):
        return NoAnswer(f"the build queue refused the question: {reply.reason}")
    raise ValueError(f"it is a {type(reply).__name__}")


def _remaining(deadline: float) -> float:
    return max(deadline - time.monotonic(), 0.001)


def main() -> int:
    """Print the machine, the producer and the reason, separated by tabs, or nothing.

    With no answer, print why and return NO_ANSWER_STATUS.
    """
    pin = machine_pin()
    if isinstance(pin, NoAnswer):
        print(pin.reason)
        return NO_ANSWER_STATUS
    if pin.machine:
        print(f"{pin.machine}\t{pin.producer}\t{pin.words}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
