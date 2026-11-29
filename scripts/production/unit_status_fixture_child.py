"""Run a unit-status fixture child: the status command with process facts from the private process tree.

The child runs with -S, so sitecustomize does not install the dataclass code cache that lib/py gives a real
process. The finder comes before any other import, and the child imports only what the command needs.
"""
import os
import sys

from scripts.lib.python_startup.sitecustomize import DataclassCodeFinder

if os.environ.get("CLAUDE_DISABLE_DATACLASS_CODE_CACHE") != "1":
    sys.meta_path.insert(0, DataclassCodeFinder())

import json  # noqa: E402
import runpy  # noqa: E402
import shlex  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import TYPE_CHECKING, cast  # noqa: E402
from unittest import mock  # noqa: E402

if TYPE_CHECKING:
    from scripts.herdr.fake_herdr import CommandResponse


def run_fixture_python() -> None:
    """Run the status command with process facts from the private process tree."""
    from scripts.agents import detached_run_process
    from scripts.herdr import herdr
    from scripts.message import process_identity, process_table, relay_identity, session_records, sessions

    root = Path(os.environ["HERDR_PROC"])
    starts: dict[int, str] = {}
    processes: dict[int, process_table.Process] = {}
    for stat in root.glob("[0-9]*/stat"):
        pid = int(stat.parent.name)
        fields = stat.read_text().rsplit(")", 1)[1].split()
        started = fields[19]
        if not started:
            raise AssertionError(f"No start for fixture process {pid}")
        starts[pid] = started
        arguments = (stat.parent / "cmdline").read_text().rstrip("\0").split("\0")
        processes[pid] = process_table.Process(pid, int(fields[1]), arguments[0], shlex.join(arguments))

    def fixture_start(pid: int) -> str:
        try:
            return starts[pid]
        except KeyError as error:
            raise AssertionError(f"No start for fixture process {pid}") from error

    def check_process(pid: int, signal: int) -> None:
        if signal != 0:
            raise AssertionError("The status fixture only checks whether a process exists.")
        if pid not in starts:
            raise ProcessLookupError(pid)

    def socket_reply(client: herdr.Herdr, method: str, **params: object) -> dict[str, object]:
        if method != "pane.process_info":
            raise AssertionError(f"Unexpected fixture socket request: {method}")
        responses = cast("dict[str, CommandResponse]", json.loads(Path(os.environ["FAKE_HERDR_RESPONSES"]).read_text()))
        response = responses[f"--session {client.session} pane process-info --pane {params['pane_id']}"]
        return herdr.json_object(herdr.decode_object(response["stdout"], "fixture response")["result"], "fixture result")

    sys.argv = sys.argv[1:]
    with (mock.patch.object(process_identity, "process_start", side_effect=starts.get),
          mock.patch.object(relay_identity, "process_start", side_effect=starts.get),
          mock.patch.object(session_records, "process_start", side_effect=starts.get),
          mock.patch.object(sessions, "process_start", side_effect=fixture_start),
          mock.patch.object(process_table, "snapshot", return_value=processes),
          mock.patch.object(detached_run_process, "supervisor_records", return_value={}),
          mock.patch.object(herdr.Herdr, "socket_request", new=socket_reply),
          mock.patch.object(os, "kill", side_effect=check_process)):
        if sys.argv[0] == "-":
            exec(compile(sys.stdin.read(), "<stdin>", "exec"), {"__name__": "__main__"})
        else:
            _ = runpy.run_path(sys.argv[0], run_name="__main__")


if __name__ == "__main__":
    run_fixture_python()
