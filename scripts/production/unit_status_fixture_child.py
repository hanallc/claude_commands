"""Run a unit-status fixture child: the status command with process facts from the private process tree.

The child runs with -S, so sitecustomize does not install the dataclass code cache that lib/py gives a real
process. The finder comes before any other import, and the child imports only what the command needs.
Each fixture patch applies when the command first imports its module, so a command that does not
import a patched module does not load it.
"""
import os
import sys

from scripts.lib.python_startup.sitecustomize import DataclassCodeFinder

if os.environ.get("CLAUDE_DISABLE_DATACLASS_CODE_CACHE") != "1":
    sys.meta_path.insert(0, DataclassCodeFinder())

import json  # noqa: E402
import runpy  # noqa: E402
import shlex  # noqa: E402
from collections.abc import Callable, Sequence  # noqa: E402
from importlib.machinery import ModuleSpec, PathFinder  # noqa: E402
from pathlib import Path  # noqa: E402
from types import ModuleType  # noqa: E402
from typing import TYPE_CHECKING, cast  # noqa: E402
from unittest import mock  # noqa: E402

if TYPE_CHECKING:
    from scripts.herdr.fake_herdr import CommandResponse


class PatchOnImport:
    """Apply the fixture patches of a module right after the module runs."""

    def __init__(self, patches: dict[str, Callable[[ModuleType], None]]) -> None:
        loaded = sorted(name for name in patches if name in sys.modules)
        if loaded:
            raise AssertionError(f"Fixture modules loaded before their patches: {', '.join(loaded)}")
        self.patches: dict[str, Callable[[ModuleType], None]] = patches

    def find_spec(self, name: str, path: Sequence[str] | None, target: ModuleType | None = None, /) -> ModuleSpec | None:
        apply = self.patches.pop(name, None)
        if apply is None:
            return None
        spec = PathFinder.find_spec(name, path, target)
        loader = spec.loader if spec is not None else None
        if spec is None or loader is None:
            raise AssertionError(f"No source for the patched fixture module {name}")
        load = loader.exec_module

        def exec_module(module: ModuleType) -> None:
            load(module)
            apply(module)

        vars(loader)["exec_module"] = exec_module
        return spec


def patched(**values: object) -> Callable[[ModuleType], None]:
    """Replace attributes of a module for the rest of the process."""
    def apply(module: ModuleType) -> None:
        for attribute, value in values.items():
            _ = mock.patch.object(module, attribute, value).start()
    return apply


def run_fixture_python() -> None:
    """Run the status command with process facts from the private process tree."""
    root = Path(os.environ["HERDR_PROC"])
    starts: dict[int, str] = {}
    rows: list[tuple[int, int, str, str]] = []
    for stat in root.glob("[0-9]*/stat"):
        pid = int(stat.parent.name)
        fields = stat.read_text().rsplit(")", 1)[1].split()
        started = fields[19]
        if not started:
            raise AssertionError(f"No start for fixture process {pid}")
        starts[pid] = started
        arguments = (stat.parent / "cmdline").read_text().rstrip("\0").split("\0")
        rows.append((pid, int(fields[1]), arguments[0], shlex.join(arguments)))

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

    def patch_process_table(_module: ModuleType) -> None:
        from scripts.message import process_table

        processes = {row[0]: process_table.Process(*row) for row in rows}
        _ = mock.patch.object(process_table, "snapshot", return_value=processes).start()

    def patch_herdr(_module: ModuleType) -> None:
        from scripts.herdr import pane_reader, herdr

        def socket_reply(client: herdr.Herdr, method: str, **params: object) -> dict[str, object]:
            if method != "pane.process_info":
                raise AssertionError(f"Unexpected fixture socket request: {method}")
            responses = cast("dict[str, CommandResponse]",
                             json.loads(Path(os.environ["FAKE_HERDR_RESPONSES"]).read_text()))
            response = responses[f"--session {client.session} pane process-info --pane {params['pane_id']}"]
            return pane_reader.json_object(pane_reader.decode_object(response["stdout"], "fixture response")["result"],
                                     "fixture result")

        _ = mock.patch.object(pane_reader.HerdrReader, "socket_request", new=socket_reply).start()

    sys.meta_path.insert(0, PatchOnImport({
        "scripts.message.process_identity": patched(process_start=mock.Mock(side_effect=starts.get)),
        "scripts.message.relay_identity": patched(process_start=mock.Mock(side_effect=starts.get)),
        "scripts.message.session_records": patched(process_start=mock.Mock(side_effect=starts.get)),
        "scripts.message.sessions": patched(process_start=mock.Mock(side_effect=fixture_start)),
        "scripts.message.process_table": patch_process_table,
        "scripts.agents.detached_run_process": patched(supervisor_records=mock.Mock(return_value={})),
        "scripts.herdr.herdr": patch_herdr,
    }))
    sys.argv = sys.argv[1:]
    with mock.patch.object(os, "kill", side_effect=check_process):
        if sys.argv[0] == "-":
            exec(compile(sys.stdin.read(), "<stdin>", "exec"), {"__name__": "__main__"})
        else:
            _ = runpy.run_path(sys.argv[0], run_name="__main__")


if __name__ == "__main__":
    run_fixture_python()
