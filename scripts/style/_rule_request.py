"""Read a rule result from the ticket command."""

import json
from pathlib import Path
import subprocess
from typing import cast

from scripts.style import style_reader


def read(operation: str, **inputs: object) -> dict[str, object]:
    result = subprocess.run([str(style_reader.reader_binary()), "ticket-work"],
                            input=json.dumps({"operation": operation, **inputs}),
                            text=True, capture_output=True, check=False)
    if result.returncode:
        raise style_reader.ReaderError(result.stderr.strip() or f"ticket-work exited {result.returncode}")
    reply = style_reader.json_object(cast(object, json.loads(result.stdout)))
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
