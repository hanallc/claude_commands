#!/usr/bin/env python3
"""Keep a terminal available while its Claude child stops and resumes."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import sys
import tempfile
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Never, NotRequired, TypedDict, cast

from scripts.production.development_roles import base_kind
from scripts.production import staff
from scripts.agents import code_mode, pane_record
from scripts.agents.launch_names import LaunchNames
from scripts.lib.agent_program import resolve_program
from scripts.lib.models_registry import agent_environment, claude_arguments
from scripts.lib.relaunch_command import RELAUNCH_SCRIPT, WAIT_OPTION, WAIT_SCRIPT
from scripts.lib.resume_message import NO_WORKERS, ResumeWorkers, WorkersHeld, resume_message, worker_mode
from scripts.whoami.account import NAMED_ACCOUNT_VARIABLES

HOLD_SECONDS = 300
POLL_SECONDS = 0.5
# The waiting shell gives these marks to Python. No child of the terminal gets one.
SHELL_ENDED = "RELAUNCH_ENDED"
SHELL_ENVIRONMENT = "RELAUNCH_SHELL_ENVIRONMENT"
SHELL_STDERR = "RELAUNCH_STDERR"
SHELL_FILES = "RELAUNCH_FILES"
# Bash changes these names of its environment.
SHELL_NAMES = ("SHLVL", "_", "PWD", "OLDPWD", "SHELLOPTS", "BASHOPTS", "IFS")


def restored_launch(argv: list[str], environment: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """Restore only this pane's resumed conversation; explicit prompts remain unchanged."""
    if not argv or Path(argv[0]).name != "claude" or environment.get("HERDR_ENV") != "1":
        return argv, environment
    parsed = pane_record.parse_claude_arguments(argv)
    identity = parsed.value(pane_record.RESUME_FLAGS)
    if not identity:
        return argv, environment
    # herdr and worker cost about half of this file's start; only a restored Claude pane uses them.
    from scripts.herdr import herdr
    place = herdr.HerdrPlace(environment.get("HERDR_SESSION", "default"),
                            environment.get("HERDR_PANE_ID", ""))
    entry = pane_record.matching_launch(place, identity)
    if entry is None:
        return argv, environment
    saved = LaunchNames.read().environment(entry)
    mode = code_mode.live_mode(None, {**saved, **environment})
    restored = code_mode.launch_environment(mode, {**environment, **saved})
    restored.update({key: environment[key] for key in NAMED_ACCOUNT_VARIABLES if key in environment})
    if not parsed.has_prompt and environment.get("RELAUNCH_PROMPT_DELIVERY") != "pane":
        workers: ResumeWorkers | WorkersHeld = NO_WORKERS
        pause: staff.Paused | staff.Active = staff.Active()
        row: staff.StaffRow | None = None
        try:
            record = staff.snapshot()
            row = record.by_current_session(identity)
            if row is not None:
                if base_kind(row.kind) in ("unit", "showrunner") and isinstance(row.paused, staff.Paused):
                    pause = row.paused
                else:
                    workers = worker_mode()
                    if not isinstance(workers, WorkersHeld):
                        from scripts.production import worker
                        workers = worker.resume_workers(row.id, record)
        except (OSError, ValueError) as error:
            print(f"{identity}: workers anomaly: {error}", file=sys.stderr)
        why = ("the terminal is restoring your saved conversation" if isinstance(pause, staff.Paused)
               else "you were stopped and resumed")
        argv = [*argv, resume_message(why, pause=pause, workers=workers, unit=row)]
    return argv, restored


class RelaunchRequest(TypedDict):
    argv: list[str]
    cwd: NotRequired[str]
    environment: dict[str, str]
    unset: list[str]
    written_at: str
    note: str


def state_root() -> Path:
    return Path(os.environ.get("SHUTDOWN_STATE_DIR", str(Path.home() / ".local/state/shutdown")))


def request_path(pid: int) -> Path:
    return state_root() / "relaunch" / f"{pid}.json"


def hold_path(pid: int) -> Path:
    return state_root() / "relaunch" / f"{pid}.hold"


def write_hold(pid: int) -> None:
    path = hold_path(pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(datetime.now(timezone.utc).isoformat(timespec="seconds") + "\n")


def write_request(pid: int, request: RelaunchRequest) -> None:
    path = request_path(pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{pid}-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(request, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _request(value: object) -> RelaunchRequest:
    if not isinstance(value, dict):
        raise ValueError("relaunch request must be an object")
    values = cast(dict[str, object], value)
    for key in ("argv", "unset"):
        entries = values.get(key)
        if not isinstance(entries, list) or not all(isinstance(item, str) for item in cast(list[object], entries)):
            raise ValueError(f"relaunch request {key} must be strings")
    if not values["argv"]:
        raise ValueError("relaunch request argv is empty")
    environment = values.get("environment")
    if not isinstance(environment, dict) or not all(
        isinstance(key, str) and isinstance(item, str)
        for key, item in cast(dict[object, object], environment).items()
    ):
        raise ValueError("relaunch request environment must contain strings")
    for key in ("written_at", "note"):
        if not isinstance(values.get(key), str):
            raise ValueError(f"relaunch request {key} must be a string")
    if "cwd" in values and not isinstance(values["cwd"], str):
        raise ValueError("relaunch request cwd must be a string")
    return cast(RelaunchRequest, cast(object, values))


def _execute_request(path: Path) -> None:
    request = _request(cast(object, json.loads(path.read_text(encoding="utf-8"))))
    path.unlink()
    hold_path(os.getpid()).unlink(missing_ok=True)
    environment = dict(os.environ)
    for key in request["unset"]:
        _ = environment.pop(key, None)
    environment.update(request["environment"])
    if "cwd" in request:
        from scripts.worktree.worktree_records import resolve_saved_path

        os.chdir(resolve_saved_path(Path(request["cwd"])))
    print(" ".join(request["note"].splitlines()), flush=True)
    script = str(Path(__file__).resolve())
    os.execvpe(sys.executable, [sys.executable, script, "run", "--", *request["argv"]], environment)


def child_launch(argv: list[str], environment: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """Build the exact child arguments and environment for a supervisor launch."""
    program = ""
    if argv and argv[0] in ("claude", "codex"):
        program = resolve_program("claude" if argv[0] == "claude" else "codex")
    argv, environment = restored_launch(argv, environment)
    if program:
        argv = [program, *argv[1:]]
    if argv and Path(argv[0]).name == "claude":
        argv = [argv[0], *claude_arguments(argv[1:], environment)]
    return argv, environment


def _restore_environment() -> None:
    """Give this process the environment from before the waiting shell."""
    _ = os.environ.pop(SHELL_FILES, None)
    saved = os.environ.pop(SHELL_ENVIRONMENT, "")
    if not saved:
        return
    for name in SHELL_NAMES:
        _ = os.environ.pop(name, None)
    os.environ.update(cast(dict[str, str], json.loads(saved)))


def _wait_in_shell(argv: list[str]) -> Never:
    """Replace this process with a small shell that starts the child and waits for it."""
    errors = os.dup(2)
    os.set_inheritable(errors, True)
    saved = {name: os.environ[name] for name in SHELL_NAMES if name in os.environ}
    os.execvpe("bash", ["bash", WAIT_OPTION, str(WAIT_SCRIPT), sys.executable, str(RELAUNCH_SCRIPT), "run", "--", *argv],
               {**os.environ, SHELL_ENVIRONMENT: json.dumps(saved), SHELL_STDERR: str(errors),
                SHELL_FILES: str(request_path(os.getpid()).with_suffix(""))})


def start(argv: list[str]) -> Never:
    """Replace this process with the child of the waiting shell."""
    _restore_environment()
    _ = os.environ.pop(SHELL_STDERR, None)
    family = os.environ.get("RELAUNCH_AGENT_TOOL", Path(argv[0]).name if argv else "")
    argv, environment = child_launch(argv, dict(os.environ))
    environment = agent_environment({**environment, "RELAUNCH_SUPERVISED": "1"})
    _ = environment.pop("RELAUNCH_AGENT_TOOL", None)
    if family in ("claude", "codex"):
        gate = Path(__file__).resolve().parents[1] / "accounts/accounts.py"
        argv = [sys.executable, str(gate), "exec-prepared", family, *argv]
    for descriptor in map(int, os.listdir("/dev/fd")):
        if descriptor > 2:
            with suppress(OSError):  # The list names its own descriptor, which is closed now.
                os.set_inheritable(descriptor, False)
    os.execvpe(argv[0], argv, environment)


def run(argv: list[str]) -> int:
    """Run a child on this terminal, then consume a restart or wait under a hold."""
    pid, _, status = os.environ.pop(SHELL_ENDED, "").partition(":")
    if pid != str(os.getpid()):
        _wait_in_shell(argv)
    _restore_environment()
    os.close(int(os.environ.pop(SHELL_STDERR)))
    return _after_child(int(status))


def _after_child(code: int) -> int:
    """Consume a restart request, wait under a hold, or give the exit code of the child."""
    request = request_path(os.getpid())
    hold = hold_path(os.getpid())
    announced = False
    duration = float(os.environ.get("SHUTDOWN_RELAUNCH_HOLD_SECONDS", str(HOLD_SECONDS)))
    while True:
        if request.exists():
            try:
                _execute_request(request)
            except (OSError, ValueError) as error:
                request.unlink(missing_ok=True)
                hold.unlink(missing_ok=True)
                print(f"could not restart here: {error}", file=sys.stderr, flush=True)
                return code
        try:
            remaining = duration - (time.time() - hold.stat().st_mtime)
        except FileNotFoundError:
            return code
        if remaining <= 0:
            hold.unlink(missing_ok=True)
            print("no restart came; this window is free", flush=True)
            return code
        if not announced:
            print("claude stopped for a restart; waiting for it here", flush=True)
            announced = True
        time.sleep(min(POLL_SECONDS, remaining))


def main(arguments: list[str]) -> int:
    # Only the waiting shell uses "start".
    if len(arguments) < 3 or arguments[0] not in ("run", "start") or arguments[1] != "--":
        print("usage: relaunch.py run -- <argv...>", file=sys.stderr)
        return 2
    try:
        if arguments[0] == "start":
            start(arguments[2:])
        return run(arguments[2:])
    except OSError as error:
        print(f"could not start child: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
