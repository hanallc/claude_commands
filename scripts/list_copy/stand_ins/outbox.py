"""Write one line to the outbox of a sealed copy. The box is the only place that runs this file."""
from __future__ import annotations

import fcntl
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path

OUTBOX = Path("/sealed/work/outbox.jsonl")


def write(program: str, arguments: list[str], text: str, answer: str) -> None:
    """Add what the program would have sent, and the answer that its caller got."""
    line: Mapping[str, object] = {"time": time.time(), "program": program, "arguments": arguments,
                                  "text": text, "answer": answer}
    with OUTBOX.open("a", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        _ = stream.write(json.dumps(line, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
