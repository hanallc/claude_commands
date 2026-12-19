"""Start a detached refusal check when Claude reports a rate limit."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import cast


def main() -> None:
    if sys.platform == "darwin":
        return
    match cast(object, json.load(sys.stdin)):
        case {"hook_event_name": "StopFailure", "error": "rate_limit"}:
            scripts = Path(__file__).resolve().parents[1]
            _ = subprocess.Popen([str(scripts / "lib/py"), str(scripts / "maintenance/agent_notes_job.py"),
                                  "--refusals-if-idle"], start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        case _:
            return


if __name__ == "__main__":
    main()
