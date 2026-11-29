#!/usr/bin/env python3
"""End and clean each run that this session directs, for end_session.sh.

One process reads the run pointer, scans the held runs and ends them.
The design binding, worker and scratch cleanup programs keep their own processes.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable
import os
from pathlib import Path
import subprocess
import sys
import traceback

from scripts.lib import unit_runs

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PY = os.path.join(SCRIPT_DIR, "../lib/py")


def succeeded(step: Callable[[], object]) -> bool:
    """Run one step as its own process did: an exception or a non-zero exit fails it."""
    from scripts.direct import recorder_state

    try:
        result = step()
    except SystemExit as exit_request:
        code = exit_request.code
        if code is not None and not isinstance(code, int):
            print(code, file=sys.stderr)
        return code is None or code == 0
    except recorder_state.OldRecorderState as error:
        # progress_history.py reports an old state file in one line.
        print(error, file=sys.stderr)
        return False
    except Exception:
        traceback.print_exc()
        return False
    return result is None or result == 0


def read_run_pointer(session_id: str) -> str | None:
    """Read the open run, or None when the read fails."""
    try:
        run = unit_runs.open_run(session_id)
    except Exception:
        traceback.print_exc()
        print("end_session: failed: read run pointer", file=sys.stderr)
        return None
    return str(run) if run is not None else ""


def cleanup(*command: str) -> bool:
    """Run one cleanup program; a failure is reported and the next step still runs."""
    _ = sys.stdout.flush()
    _ = sys.stderr.flush()
    if subprocess.run(command, check=False).returncode == 0:
        return True
    print(f"end_session: failed: {' '.join(command)}", file=sys.stderr, flush=True)
    return False


def prepared_run(session_dir: str) -> str:
    """Name the open run when it has no recorder state yet, else give an empty name."""
    if not session_dir:
        return ""
    state = Path(session_dir) / unit_runs.STATE_FILE
    return "" if state.exists() or state.is_symlink() else session_dir


def end_runs(runs: list[str], prepared: str) -> bool:
    """End each run, the prepared run last; a failed run end stops the rest."""
    from scripts.direct import progress_history

    ended: list[str] = []
    for run in runs:
        if run == prepared:
            continue
        if not succeeded(lambda: progress_history.finish_run(Path(run).expanduser().resolve(), "stopped")):
            print(f"end_session: run end failed for {run}. If work still runs, run end_session.sh again after it stops.",
                  file=sys.stderr)
            return False
        ended.append(run)
    if prepared:
        from scripts.direct import remove_run_scratch, workers

        arguments = ["--tracked", "--owned-workspaces", prepared, *ended]
        if not succeeded(lambda: workers.finish_prepared_session(
                Path(prepared), tuple(map(Path, ended)), lambda: remove_run_scratch.main(arguments))):
            print(f"end_session: failed to end and clean {prepared}. If work still runs, run end_session.sh again after it stops.",
                  file=sys.stderr)
            return False
    return True


def main() -> int:
    session_id = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    status = 0
    # Keep the open run available if the run scan fails.
    pointer = read_run_pointer(session_id)
    if pointer is None:
        status = 1
    session_dir = pointer or ""
    runs = [session_dir] if session_dir else []
    held: list[str] = []
    try:
        held = unit_runs.held(session_id, os.environ.get("UNIT_RUN_ROOT") or None)
    except Exception:
        traceback.print_exc()
        print("end_session: failed: unit_runs.py held", file=sys.stderr)
        status = 1
    runs.extend(run for run in held if run and run != session_dir)

    if runs:
        prepared = prepared_run(session_dir)
        if not end_runs(runs, prepared):
            return 1
        if not prepared:
            selected = [argument for run in runs for argument in ("--session-dir", run)]
            steps = [*(("../astra/design_roles.py", "unbind-run", run) for run in runs),
                     ("remove_workers.py", *selected),
                     ("remove_run_scratch.py", "--tracked", "--owned-workspaces", *runs)]
            for program, *arguments in steps:
                if not cleanup(PY, os.path.join(SCRIPT_DIR, program), *arguments):
                    status = 1
    elif not cleanup(PY, os.path.join(SCRIPT_DIR, "remove_run_scratch.py"), "--owned-workspaces"):
        status = 1

    if session_dir:
        current = read_run_pointer(session_id)
        if current is None:
            status = 1
        elif not current:
            print("Unit run ended; run pointer cleared.")
        else:
            print("Unit run pointer remains.")
    else:
        print("No active unit run pointer for this session.")
    return status


if __name__ == "__main__":
    sys.exit(main())
