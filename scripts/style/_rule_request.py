"""Read a rule result from the ticket command."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import json
from pathlib import Path
import subprocess
from typing import cast

from scripts.style import style_reader


_setup: ContextVar[subprocess.Popen[str] | None] = ContextVar("repository_setup", default=None)


@contextmanager
def repository_setup() -> Iterator[None]:
    """Share one reader across the main checkout and the new worktree."""
    with subprocess.Popen([str(style_reader.reader_binary()), "ticket-work"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as process:
        assert process.stdin is not None
        print('{"operation":"repository_setup"}', file=process.stdin, flush=True)
        token = _setup.set(process)
        try:
            yield
        finally:
            _setup.reset(token)
            process.stdin.close()
    if process.returncode:
        raise OSError(f"ticket-work exited {process.returncode}")


def in_setup() -> bool:
    return _setup.get() is not None


def read(operation: str, **inputs: object) -> dict[str, object]:
    request = json.dumps({"operation": operation, **inputs})
    process = _setup.get()
    if process is None:
        result = subprocess.run([str(style_reader.reader_binary()), "ticket-work"], input=request,
                                text=True, capture_output=True, check=False)
        if result.returncode:
            raise style_reader.ReaderError(result.stderr.strip() or f"ticket-work exited {result.returncode}")
        output = result.stdout
    else:
        assert process.stdin is not None and process.stdout is not None
        print(request, file=process.stdin, flush=True)
        output = process.stdout.readline()
        if not output:
            raise OSError("ticket-work closed the setup stream")
    reply = style_reader.json_object(cast(object, json.loads(output)))
    if "error" in reply:
        raise OSError(style_reader.json_text(reply["error"]))
    return reply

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
