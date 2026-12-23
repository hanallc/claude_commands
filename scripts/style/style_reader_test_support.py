"""Select the Python reader for fixtures and serve fixed reader replies."""

from collections.abc import Generator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import cast
from unittest.mock import patch

from scripts.style import style_config, style_reader


@contextmanager
def python_reader() -> Generator[None]:
    """Select the Python reader for the test and its child processes.

    Name the ticket writer also. The live setting can select a library that this machine does not have.
    """
    python = style_config.ReaderSource.PYTHON.value
    writer = os.environ.get("STYLE_TEST_TICKET_SOURCE") or python
    with (patch.dict(os.environ, {"STYLE_TEST_READER_SOURCE": python, "STYLE_TEST_TICKET_SOURCE": writer}),
          patch.object(style_config, "refill_reader", return_value=style_config.ReaderSource.PYTHON)):
        yield


def fixed_reader(root: Path, fixture: str, *, version: str = "", calls: Path | None = None) -> Path:
    """Create a reader executable that serves the named reply fixture."""
    binary = root / "cargo-style"
    checkout = Path(__file__).resolve().parents[2]
    replies = Path(__file__).with_name("reader_replies") / f"{fixture}.json"
    record_call = (f"with open({str(calls)!r}, 'a') as log:\n    log.write('call\\n')\n" if calls else "")
    _ = binary.write_text(
        f"#!{sys.executable}\n"
        + "import sys\n"
        + f"sys.path.insert(0, {str(checkout)!r})\n"
        + "from scripts.style.style_reader_test_support import replay_reply\n"
        + record_call
        + f"replay_reply({str(replies)!r}, {version!r})\n"
    )
    binary.chmod(0o755)
    return binary


def replay_reply(fixture: str, version: str) -> None:
    """Print the recorded reply for the request."""
    if version and sys.argv[1:] == ["--version"]:
        print(version)
        return
    request = style_reader.json_object(cast(object, json.load(sys.stdin)))
    repository = style_reader.json_text(request.pop("repository"))
    if "blobs" in request:
        request["blobs"] = sorted(map(style_reader.json_text, style_reader.json_list(request["blobs"])))
    commits = tuple(map(style_reader.json_text, style_reader.json_list(request["commits"]))) if request.get("trees") else ()
    if commits:
        # Match tree requests by content because fixture commit IDs depend on the commit date.
        result = subprocess.run(["git", "-C", repository, "rev-parse", *(f"{commit}^{{tree}}" for commit in commits)],
                                capture_output=True, text=True, check=True)
        request["commits"] = result.stdout.splitlines()
    cases = style_reader.json_list(cast(object, json.loads(Path(fixture).read_text())))
    for case in map(style_reader.json_object, cases):
        if case["request"] == request:
            for index, row in enumerate(map(style_reader.json_object, style_reader.json_list(case["reply"]))):
                if commits:
                    row["commit"] = commits[index]
                print(json.dumps(row))
            return
    raise ValueError(f"No fixed reader reply for {request!r}.")
