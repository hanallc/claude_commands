"""A fake Mac route for the real Mac child of the gate suite tests.

The child imports this module by name. It keeps the imports small, because
each child start pays for them.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import select
import sys
import threading
from typing import TYPE_CHECKING, cast

from scripts.aws_target import gate_box, ledger
from scripts.direct.wait_for_test_state import wait_for_file
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

if TYPE_CHECKING:
    from scripts.production import gate
    from scripts.production.gate_routes import MacGateCancellation, SuiteMode, TreeSelection


def route(repo: Path, *, mode: SuiteMode, full: bool, module_time_limit_s: float,
          selected: TreeSelection, cancellation: MacGateCancellation) -> gate.GateRun | str:
    """Run a fake Mac route in the real child."""
    state = Path(os.environ["GATE_TEST_STATE"])
    # The same reads and writes as cloud_gate.read and cloud_gate.save, without that import.
    plan = ledger.mapping(cast(object, json.loads((state / "mac-plan.json").read_text())))
    write_text_atomic(state / "mac-call.json", json.dumps({
        "arguments": {"repo": str(repo), "mode": mode.value, "full": full, "limit": module_time_limit_s,
                      "paths": list(selected.paths), "tree": selected.tree},
        "pid": os.getpid(), "sid": os.getsid(0),
    }, sort_keys=True) + "\n")
    match plan["action"]:
        case "return":
            pass
        case "await-result":
            wait_for_file(state / "read-mac-result")
            readable, _, _ = select.select([cancellation.caller_fd], [], [], 0)
            assert not readable
        case "check-recovery":
            from scripts.production import gate

            wait_for_file(state / "linux-registered")
            assert isinstance(gate.ACTIVE_GATE_RECOVERY.get(), gate.NoGateRecovery)
            _ = gate.checked_git(repo, "rev-parse", "HEAD")
        case "cancel" | "hold":
            assert os.read(cancellation.caller_fd, 1) == b""
            (state / "cancelled").touch()
            if plan["action"] == "hold":
                _ = threading.Event().wait(TEST_HANG_GUARD_SECS)
        case "crash":
            os._exit(17)
        case "empty":
            os._exit(0)
        case "invalid":
            # The route command passes the result writer as its third argument.
            _ = os.write(int(sys.argv[3]), b"invalid JSON")
            os._exit(0)
        case _:
            raise ValueError("unknown Mac fixture action")
    return gate_box.decode_run(plan["gate"]) if "gate" in plan else ledger.text(plan, "miss")
