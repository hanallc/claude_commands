"""Read a rule result from the ticket command."""

import json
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
