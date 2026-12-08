"""Supply explicit staff rows to a private command interpreter."""
from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from scripts.production import staff

LAUNCHER = Path(__file__).resolve().parents[1] / "lib/py"
STAFF_SETUP = """import json, runpy, sys
from scripts.production import staff
values = json.loads(sys.argv.pop(1))
rows = tuple(staff.StaffRow(staff.StaffId(row['id']), row['kind'], row['name'],
    staff.ReportsTo(staff.StaffId(row['parent'])) if row['parent'] else staff.StaffRoot(),
    current_session=staff.StaffId(row['current_session']),
    unit_type=staff.UnitDetails(row['unit_type']) if 'unit_type' in row else staff.NotUnit()) for row in values)
staff.snapshot = lambda: staff.StaffSnapshot(rows)
staff.initial_snapshot = staff.snapshot
staff.local_snapshot = staff.snapshot
"""
# Each call runs the script as __main__ in a fork of one interpreter that has already imported its modules.
BATCH_RUNNER = STAFF_SETUP + """import importlib, io, os
from pathlib import Path
from scripts.lib.fork_test_support import forked_main
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
script = sys.argv[1]
runpy.run_path(script, run_name='staff_child_batch')
for name in json.loads(sys.argv[2]):
    importlib.import_module(name)


def run_script():
    runpy.run_path(script, run_name='__main__')


def empty_input():
    sys.stdin = io.StringIO()


results = []
for arguments in json.load(sys.stdin):
    result = forked_main(run_script, [script, *arguments], dict(os.environ), Path.cwd(),
                         timeout=TEST_HANG_GUARD_SECS, prepare=empty_input)
    results.append([result.returncode, result.stdout, result.stderr])
print(json.dumps(results))
"""


def staff_child_command(script: Path, rows: list[staff.StaffRow], *arguments: str) -> list[str]:
    """Keep fake runtime identities separate from the live staff record."""
    source = STAFF_SETUP + "sys.argv = sys.argv[1:]\nrunpy.run_path(sys.argv[0], run_name='__main__')\n"
    return ["/bin/bash", str(LAUNCHER), "-c", source, json.dumps([row.to_json() for row in rows]), str(script),
            *arguments]


def run_staff_children(script: Path, rows: list[staff.StaffRow], calls: Sequence[Sequence[str]],
                       env: Mapping[str, str], preload: Sequence[str] = ()) -> list[subprocess.CompletedProcess[str]]:
    """Run the script once for each argument list, as staff_child_command does, from one interpreter start.

    The batch imports the preload modules once, under the same environment, before the first call.
    """
    result = subprocess.run(["/bin/bash", str(LAUNCHER), "-c", BATCH_RUNNER,
                             json.dumps([row.to_json() for row in rows]), str(script), json.dumps(list(preload))],
                            input=json.dumps([list(arguments) for arguments in calls]), env=dict(env),
                            capture_output=True, text=True, check=False)
    if (result.returncode, result.stderr) != (0, ""):
        raise AssertionError(f"staff child batch failed with {result.returncode}: {result.stderr}")
    outcomes = cast(list[tuple[int, str, str]], json.loads(result.stdout))
    return [subprocess.CompletedProcess([str(script), *arguments], code, stdout, stderr)
            for arguments, (code, stdout, stderr) in zip(calls, outcomes, strict=True)]

