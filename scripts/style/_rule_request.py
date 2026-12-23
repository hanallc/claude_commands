"""Read a rule result from the ticket command."""

from collections.abc import Generator
import atexit
from contextlib import ExitStack, contextmanager, nullcontext
import threading
from contextvars import ContextVar
import json
from pathlib import Path
import subprocess
from typing import cast

from scripts.style import style_reader


_setup: ContextVar[subprocess.Popen[str] | None] = ContextVar("repository_setup", default=None)


@contextmanager
def _stream(*, shared: Path | None = None, requirements: dict[str, object] | None = None) -> Generator[subprocess.Popen[str]]:
    reader = style_reader.TicketWriter.command_reader() if shared is None else nullcontext(shared)
    with reader as binary, subprocess.Popen([str(binary), "ticket-work"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as process:
        assert process.stdin is not None
        try:
            if requirements is None:
                print('{"operation":"repository_setup"}', file=process.stdin, flush=True)
            else:
                message = json.dumps({"operation": "checked_setup", "requirements": requirements})
                print(message, file=process.stdin, flush=True)
                assert process.stdout is not None
                if process.stdout.readline() != "ready\n":
                    raise style_reader.ReaderError(
                        f"{binary} refused checked setup. Check the reader version, protocol and extension build.")
            yield process
        finally:
            process.stdin.close()
    if process.returncode and shared is None:
        raise OSError(f"ticket-work exited {process.returncode}")


@contextmanager
def session(checked: tuple[Path, dict[str, object]] | None = None) -> Generator[None]:
    """Share one ticket reader across the operations of one command."""
    if _setup.get() is not None:
        if checked is not None:
            _check_reader(*checked)
        yield
        return
    if checked is not None:
        with _ticket_session(*checked):
            yield
        return
    with _stream() as process:
        token = _setup.set(process)
        try:
            yield
        finally:
            _setup.reset(token)


repository_setup = session

_history_lock = threading.Lock()
_history_lifetime = ExitStack()
_ = atexit.register(_history_lifetime.close)
_history_reader: subprocess.Popen[str] | None = None


_history_binary: tuple[Path, int, int, int] | None = None
_history_requirements = ""


def _check_reader(binary: Path, requirements: dict[str, object]) -> None:
    try:
        reply = read("check_reader", requirements=requirements)
    except OSError as error:
        raise style_reader.ReaderError(str(error)) from error
    if reply.get("ready") is not True:
        raise style_reader.ReaderError(
            f"{binary} refused checked setup. Check the reader version, protocol and extension build.")


@contextmanager
def _ticket_session(binary: Path, requirements: dict[str, object] | None = None) -> Generator[subprocess.Popen[str]]:
    """Keep the process across calls. Check each new set of requirements before use."""
    global _history_reader, _history_binary, _history_requirements
    with _history_lock:
        state = binary.stat()
        identity = (binary, state.st_dev, state.st_ino, state.st_mtime_ns)
        key = json.dumps(requirements, sort_keys=True) if requirements is not None else ""
        if _history_reader is None or _history_reader.poll() is not None or _history_binary != identity:
            _history_lifetime.close()
            _history_reader = _history_lifetime.enter_context(_stream(shared=binary, requirements=requirements))
            _history_binary = identity
            _history_requirements = key
        token = _setup.set(_history_reader)
        try:
            if requirements is not None and key != _history_requirements:
                _check_reader(binary, requirements)
                _history_requirements = key
            yield _history_reader
        finally:
            _setup.reset(token)


def in_setup() -> bool:
    return _setup.get() is not None


def read(operation: str, **inputs: object) -> dict[str, object]:
    request = json.dumps({"operation": operation, **inputs})
    process = _setup.get()
    if process is None and (operation == "ticket_snapshot"
                            or (operation == "rule_catalog" and "names" in inputs)
                            or (operation == "rule_evaluation" and inputs.get("evaluation") == "pins")):
        with _ticket_session(style_reader.reader_binary(use="ticket")) as reader:
            output = _exchange(reader, request)
    elif process is None:
        result = subprocess.run([str(style_reader.reader_binary(use="ticket")), "ticket-work"], input=request,
                                text=True, capture_output=True, check=False)
        if result.returncode:
            raise style_reader.ReaderError(result.stderr.strip() or f"ticket-work exited {result.returncode}")
        output = result.stdout
    else:
        output = _exchange(process, request)
    reply = style_reader.json_object(cast(object, json.loads(output)))
    if "error" in reply:
        raise OSError(style_reader.json_text(reply["error"]))
    return reply


def _exchange(process: subprocess.Popen[str], request: str) -> str:
    assert process.stdin is not None and process.stdout is not None
    try:
        print(request, file=process.stdin, flush=True)
        output = cast(str, process.stdout.readline())
    except OSError as error:
        raise style_reader.ReaderError(str(error)) from error
    if not output:
        raise style_reader.ReaderError("ticket-work closed the rule stream")
    return output


# Keep only the latest snapshot per path. Check the exact Git blob before reuse.
_metadata: dict[Path, tuple[str, dict[str, object]]] = {}


def remember(path: Path, pin: str, metadata: dict[str, object]) -> None:
    _metadata[path] = (pin, metadata)


def metadata(path: Path, pin: str, text: str) -> dict[str, object]:
    previous = _metadata.get(path)
    if previous and previous[0] == pin:
        return previous[1]
    reply = read("rule_evaluation", evaluation="metadata", path=str(path), text=text)
    remember(path, pin, reply)
    return reply
