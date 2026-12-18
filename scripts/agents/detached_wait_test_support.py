"""Run fixture commands and invoke finish with the fixture's Python mocks."""

from argparse import Namespace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from unittest.mock import patch

from scripts.agents import detached_runs
from scripts.lib import conf, process_start
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_supervisor import launch


_REAL_SLEEP = time.sleep


# Two fixtures invoke the original two-argument waiter protocol directly.
_LEGACY_FIXTURE_START = """if [ -z "${DETACHED_WAIT_REPORT:-}" ]; then
    record=$1
    delay=$2
    python=${0%/*}/../lib/py
    script=${0%/*}/detached_runs.py
    run() {
        "$python" "$script" launch-command "$record" "$@" &
        child=$!
        wait "$child"
        code=$?
        status=${record%.json}.exit
        printf '%s\\n' "$code" > "$status.tmp" && mv -f "$status.tmp" "$status"
    }
    run || exit 1
    first=--first-attempt
    while :; do
        "$python" "$script" finish "$record" --save-only $first
        code=$?
        if [ "$code" -eq 0 ]; then
            "$python" "$script" deliver-finished "$record" --automatic
            code=$?
        fi
        first=
        case "$code" in
            0|78) exit "$code" ;;
            79) run --unscoped || exit 1 ;;
            80) exit 1 ;;
            81) : ;;
            *) sleep "$delay" ;;
        esac
    done
fi
"""


def private_run_roots(root: Path) -> dict[str, str]:
    """Give a test and its children private run roots."""
    return {"DEVTOOLS_TEST_RUN_FOLDER": str(root), "HOME": str(root), "XDG_STATE_HOME": str(root / "state"),
            "SESSION_TEMP_ROOT": str(root / "session"), "UNIT_RUN_DIR": str(root / "run"),
            "SHUTDOWN_STATE_DIR": str(root / "shutdown"), "CONF_DIR": str(root / "conf"),
            "DETACHED_FINISH_SOURCE_ROOT": ""}


def run_command(command: list[str], environment: dict[str, str], log: Path) -> int:
    """Run a private fixture command in a separate session."""
    with patch.object(time, "sleep", _REAL_SLEEP), log.open("ab") as output:
        try:
            process = launch(command, env=environment, stdin=subprocess.DEVNULL,
                             stdout=output, stderr=subprocess.STDOUT)
        except OSError as error:
            _ = output.write(f"detached_runs: command did not start: {error}\n".encode())
            return 127
        with process:
            path = Path(environment["UNIT_DETACHED_RECORD"])
            if isinstance(start := process_start.process_start(process.pid), process_start.Started):
                with detached_runs.record_lock(path):
                    record = detached_runs._read_record(path)  # pyright: ignore[reportPrivateUsage]
                    record.update(command_pid=process.pid, command_group=process.pid, command_started=start.start)
                    write_text_atomic(path, json.dumps(record))
            status = process.wait(timeout=60)
            return status if status >= 0 else 128 - status


def finish(path: Path, status: int, *, first: bool = False) -> int:
    """Save the exit and run one delivery attempt with the fixture mocks."""
    write_text_atomic(path.with_suffix(".exit"), f"{status}\n")
    return finish_or_deliver(path, first=first)


def finish_or_deliver(path: Path, *, first: bool = False) -> int:
    if path.with_suffix(".exit").is_file():
        with patch.object(detached_runs, "_queue_delivery"):
            status = detached_runs.command_finish(Namespace(record=str(path), first_attempt=first,
                                                            signaled=False, save_only=True))
        if status:
            return status
    owned = detached_runs._SUPERVISED_RECORD  # pyright: ignore[reportPrivateUsage]
    token = owned.set(path)
    try:
        record = detached_runs._read_record_if_present(path)  # pyright: ignore[reportPrivateUsage]
        if record is None:
            return 0
        status = detached_runs._attempt_finished_delivery(path, record)  # pyright: ignore[reportPrivateUsage]
    except conf.Unusable:
        raise
    except (OSError, ValueError, SystemExit) as error:
        print(f"detached_runs: {path.stem}: result delivery failed: {error}", file=sys.stderr)
        return detached_runs.FINISH_RETRY
    finally:
        owned.reset(token)
    if status not in (detached_runs.FINISH_RETRY, detached_runs.FINISH_RETRY_NOW, os.EX_CONFIG):
        detached_runs._remove_waiter_pin(os.environ)  # pyright: ignore[reportPrivateUsage]
    saved = detached_runs._read_record_if_present(path)  # pyright: ignore[reportPrivateUsage]
    if status == 0 and saved is not None:
        return int(bool(saved.get("scope_error") or detached_runs._result_push_failed(  # pyright: ignore[reportPrivateUsage]
            saved.get("delivery", ""))))
    return 1 if status == detached_runs.FINISH_FAILED else status


def run_and_finish(path: Path, *, retry: bool = True) -> int:
    """Use the fixture's command, then run finish until it saves a final result."""
    if detached_runs.PIN_READY_FD in os.environ:
        _ = detached_runs.command_accept_pin(Namespace())
    (path.parent / ".start.lock").touch()
    record = detached_runs._read_record_if_present(path)  # pyright: ignore[reportPrivateUsage]
    if record is None:
        return detached_runs.command_finish(Namespace(record=str(path), first_attempt=False, signaled=False))
    log = Path(record["log"])
    environment = dict(os.environ)
    kind = detached_runs.DetachedRunKind(record.get("kind", detached_runs.DetachedRunKind.DETECT))
    prefix = detached_runs.scope_prefix(log, environment, kind=kind)
    with detached_runs.record_lock(path):
        record.update(completion_after_slice_cleanup=True)
        if record["pid"] == 0:
            record["pid"] = os.getpid()
        if isinstance(start := process_start.process_start(record["pid"]), process_start.Started):
            record["supervisor_started"] = start.start
        if prefix:
            record["scope_attempted"] = True
        write_text_atomic(path, json.dumps(record))
    command = detached_runs.command_to_exec(record, path, environment, prefix)
    status = finish(path, run_command(command, environment, log), first=True)
    if status == detached_runs.FINISH_WITHOUT_SCOPE:
        command = detached_runs.command_to_exec(record, path, environment, [])
        status = finish(path, run_command(command, environment, log))
    if not retry:
        return status
    for _ in range(32):
        if status == detached_runs.FINISH_RETRY:
            time.sleep(conf.read("detached_runs").number("result_push_retry_seconds"))
        elif status != detached_runs.FINISH_RETRY_NOW:
            return status
        status = finish_or_deliver(path)
    raise AssertionError(f"{path}: finish did not settle")


def private_waiter(folder: Path, source: str) -> Path:
    """Copy the waiter and give its Python commands a private entry point."""
    agents = folder / "agents"
    library = folder / "lib"
    agents.mkdir(parents=True, exist_ok=True)
    library.mkdir(parents=True, exist_ok=True)
    launcher = library / "py"
    if not launcher.exists():
        launcher.symlink_to(Path(sys.executable))
    waiter = agents / "detached_wait.sh"
    original = Path(__file__).with_name(waiter.name)
    _ = shutil.copy2(original, waiter)
    shebang, body = original.read_text().split("\n", 1)
    _ = waiter.write_text(f"{shebang}\n{_LEGACY_FIXTURE_START}{body}")
    root = Path(__file__).resolve().parents[2]
    bootstrap = f"""import sys, types
sys.path.insert(0, {str(root)!r})
checkout = sys.modules.setdefault('_devtools_checkout', types.ModuleType('_devtools_checkout'))
checkout.__path__ = [{str(root)!r}]
"""
    write_text_atomic(agents / "detached_runs.py", bootstrap + source)
    return waiter
