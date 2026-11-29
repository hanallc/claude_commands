"""Read AWS availability in a child process of the admission service.

One availability reading costs most of a second of Python CPU time. On a thread of the service, that time holds the
Python lock, and the loop thread then answers status reads late. The child process has its own Python lock.
"""
from __future__ import annotations

import json
from importlib import import_module
from pathlib import Path
import subprocess
import sys
import threading
from typing import IO, Protocol, TypedDict, cast

from scripts.build_queue import placement
from scripts.production.gate_routes import SuiteMode

PROVIDER_MODULE = "scripts.aws_target.cloud_gate"
UNAVAILABLE_PROVIDER = "AWS availability is unavailable"
_PYTHON = Path(__file__).resolve().parents[1] / "lib" / "py"


class _Provider(Protocol):
    def availability(self, *, mode: SuiteMode) -> placement.Available | placement.Unavailable: ...


class _Answer(TypedDict):
    available: bool
    reason: str
    # A provider fault gives an error in place of an answer.
    error: str


class ScalerReadingFailed(Exception):
    """The child process gave no availability answer."""


class ScalerChild:
    """Keep one child process that reads AWS availability for each request of the evidence workers."""

    def __init__(self, provider_module: str = PROVIDER_MODULE) -> None:
        self.provider_module: str = provider_module
        self.lock: threading.Lock = threading.Lock()
        self.process: subprocess.Popen[str] | None = None
        self.closed: threading.Event = threading.Event()

    def read(self, mode: SuiteMode) -> placement.AllowedHost | placement.TemporaryExclusion:
        """Send one mode to the child and wait for its answer without the Python lock of the service."""
        with self.lock:
            if self.closed.is_set():
                raise ScalerReadingFailed("the admission service is closing")
            if self.process is None or self.process.poll() is not None:
                if self.process is not None:
                    _end(self.process)
                # close_fds keeps the listening socket of the service out of the child.
                self.process = subprocess.Popen([str(_PYTHON), "-m", __name__, self.provider_module],
                                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, close_fds=True)
                if self.closed.is_set():
                    # close() ran while this read started the child.
                    _end(self.process)
            process = self.process
            try:
                _ = cast(IO[str], process.stdin).write(mode.value + "\n")
                cast(IO[str], process.stdin).flush()
                line = cast(IO[str], process.stdout).readline()
            except (OSError, ValueError) as error:
                line = ""
                ended = str(error)
            else:
                ended = "the AWS availability process ended"
            if not line:
                _end(process)
                raise ScalerReadingFailed(ended)
        answer = cast(_Answer, json.loads(line))
        if answer["error"]:
            raise ScalerReadingFailed(answer["error"])
        return placement.AllowedHost() if answer["available"] else placement.TemporaryExclusion(answer["reason"])

    def close(self) -> None:
        """End the child at once; a read that waits on it then fails."""
        self.closed.set()
        process = self.process
        if process is not None:
            _end(process)


def _end(process: subprocess.Popen[str]) -> None:
    # The kill comes first, so a read that waits on the pipe returns before the pipe closes.
    _ = process.kill()
    for stream in (process.stdin, process.stdout):
        if stream is not None:
            stream.close()
    _ = process.wait()


def _answer(provider: _Provider, mode: SuiteMode) -> _Answer:
    try:
        result = provider.availability(mode=mode)
    except AttributeError:
        return _Answer(available=False, reason=UNAVAILABLE_PROVIDER, error="")
    except Exception as error:
        return _Answer(available=False, reason="", error=str(error) or type(error).__name__)
    if isinstance(result, placement.Available):
        return _Answer(available=True, reason="", error="")
    return _Answer(available=False, reason=result.reason, error="")


def main() -> int:
    provider = cast(_Provider, cast(object, import_module(sys.argv[1])))
    # The loop ends when the service closes the pipe, also when it stops or reloads.
    for line in sys.stdin:
        print(json.dumps(_answer(provider, SuiteMode(line.strip()))), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
