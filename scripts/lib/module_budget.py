"""Read the modules that a script command loads, and the memory of a running command.

A command states its modules in MODULES beside its entry point: the dotted name of each repo module
and the top-level name of each other module that it may load. Packages and private modules are not stated.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[2]
# The child runs the command as __main__ and writes the names of the modules it loaded at exit.
_RECORDER = """
import atexit, json, runpy, sys
output, script, *arguments = sys.argv[1:]
startup = set(sys.modules)
def record():
    names = set()
    for name in set(sys.modules) - startup:
        if hasattr(sys.modules.get(name), "__path__"):
            continue
        if name.startswith("scripts."):
            names.add(name)
        elif not name.split(".")[0].startswith("_"):
            names.add(name.split(".")[0])
    with open(output, "w") as file:
        json.dump(sorted(names), file)
atexit.register(record)
sys.argv = [script, *arguments]
sys.path.insert(0, script.rsplit("/", 1)[0])
runpy.run_path(script, run_name="__main__")
"""


def loaded_modules(script: Path, arguments: Sequence[str], environment: Mapping[str, str]) -> frozenset[str]:
    """Run a command to its end and give the modules it loaded after interpreter startup."""
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "modules.json"
        _ = subprocess.run([sys.executable, "-I", "-c", _RECORDER, str(output), str(script), *arguments],
                           env=dict(environment), cwd=REPO_ROOT, check=True, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, timeout=60)
        names = json.loads(output.read_text())  # pyright: ignore[reportAny]
    if not isinstance(names, list):
        raise ValueError(f"{script}: the module record is not a list")
    return frozenset(str(name) for name in names)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


def extra_modules(loaded: frozenset[str], stated: frozenset[str]) -> list[str]:
    """Give the loaded modules that the command does not state, in order."""
    return sorted(loaded - stated)


@dataclass(frozen=True)
class Memory:
    rss_kb: int
    swap_kb: int
    pss_kb: int


def process_memory(pid: int) -> Memory:
    """Read the resident, swapped and proportional memory of a live Linux process."""
    status = _kb_fields(Path(f"/proc/{pid}/status").read_text())
    rollup = _kb_fields(Path(f"/proc/{pid}/smaps_rollup").read_text())
    return Memory(status["VmRSS"], status.get("VmSwap", 0), rollup["Pss"])


def _kb_fields(text: str) -> dict[str, int]:
    fields: dict[str, int] = {}
    for line in text.splitlines():
        name, _, value = line.partition(":")
        words = value.split()
        if len(words) == 2 and words[1] == "kB":
            fields[name] = int(words[0])
    return fields

