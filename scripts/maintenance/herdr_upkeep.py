#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Restore producers, save the shared layout, and refresh detection rules."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import os
import signal
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[2]
from scripts.lib import conf, operation_deadline, process_group
from scripts.maintenance.settings import Schedule, schedule


if TYPE_CHECKING:
    from scripts.agents import pane_record
    from scripts.herdr import detection_rules
    from scripts.production import staff


def _cadence() -> Schedule:
    return schedule(conf.read("herdr_upkeep"), "job")


def upkeep() -> None:
    try:
        _upkeep_herdr()
    finally:
        from scripts.production import gate
        from scripts.production.gate_modules import GateRefused

        try:
            _ = gate.check_nightly_assignments()
        except (GateRefused, OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"herdr-upkeep: nightly result check: {error}", file=sys.stderr)


def _copy_panes(host: str) -> tuple[dict[str, pane_record.PaneLaunch], dict[str, str | None]]:
    """Share the pane records and reports across the copy checks."""
    from scripts.agents import pane_record
    from scripts.herdr import herdr, herdr_types
    from scripts.hooks import staff_session_identity
    from scripts.production import staff
    from scripts.production.development_roles import base_kind

    try:
        entries = pane_record.read_strict(host)
    except (OSError, ValueError):
        return {}, {}
    if not entries:
        return {}, {}
    try:
        reports = {pane["pane_id"]: pane["session_id"] for pane in herdr.Herdr(host).panes()}
        record = staff.local_snapshot()
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        print(f"herdr-upkeep: cannot check copied panes: {error}", file=sys.stderr)
        return entries, {}
    latest: dict[str, pane_record.PaneLaunch] = {}
    for entry in entries.values():
        member = entry.get("staff_id")
        if member and (member not in latest or latest[member]["written_at"] < entry["written_at"]):
            latest[member] = entry
    for row in record.rows:
        entry = latest.get(row.id)
        if base_kind(row.kind) not in ("unit", "showrunner") or entry is None or entry.get("ended"):
            continue
        reported = reports.get(entry["pane_id"])
        if reported and reported != row.current_session:
            try:
                _ = staff_session_identity.rebind_copy(row, entries={entry["pane_id"]: entry}, reports=reports)
            except (OSError, ValueError, herdr_types.HerdrFailure, staff.StaffRefused, subprocess.SubprocessError) as error:
                print(f"herdr-upkeep: {row.name}: {error}", file=sys.stderr)
    return entries, reports


def _already_running(row: staff.StaffRow, *, entries: dict[str, pane_record.PaneLaunch] | None = None,
                     reports: dict[str, str | None] | None = None) -> bool:
    """Skip resume only when the current process needs no repair."""
    from scripts.agents import code_mode, producer_creation, shutdown_record, stop_resume
    from scripts.herdr import herdr
    from scripts.hooks import staff_session_identity
    from scripts.lib import models_registry
    from scripts.production import staff
    from scripts.whoami import account

    kind = models_registry.producer_launch_settings(name=row.name, staff_id=row.id, kind=row.kind).kind
    if kind == "claude" and staff_session_identity.rebind_copy(
            row, entries=entries, reports=reports).current_session != row.current_session:
        return True
    if (not isinstance(row.home, staff.SessionHome) or isinstance(row.resume_pending, staff.ResumePending)
            or row.id in shutdown_record.read() or stop_resume.producer_admission_record(row.name).exists()
            or isinstance(stop_resume.pending_director_opening(row), code_mode.PendingDirectorOpening)):
        return False
    saved = producer_creation.read_record(producer_creation.record_path(row.name))
    if saved and not isinstance(saved.get("opening_confirmed"), str):
        return False
    live = herdr.read_conversation(row.current_session, kind)
    if not isinstance(live, herdr.LiveConversation) or live.kind != kind or len(live.pids) != 1:
        return False
    if kind == "codex":
        home = account.process_codex_home(live.pids[0])
        return isinstance(home, account.ProcessCodexHome) and home.home == row.home.path
    folder = account.process_config_dir(live.pids[0])
    return isinstance(folder, account.ConfiguredClaudeFolder) and folder.path == row.home.path


def _report_rules_change(change: detection_rules.KeptOverride) -> None:
    from scripts.lib.process_failure import failure_detail
    from scripts.message import send_budget, send_result, session_send
    from scripts.production import duty_alert, staff

    try:
        operation_deadline.check()
        recipient = duty_alert.recipient(staff.Duty.UNIT_ANOMALIES)
        effect = ("Herdr still uses the old rules, so a permission dialog still shows as blocked."
                  if change.has_override else
                  "Herdr has no rules of ours. A permission dialog may not show as blocked.")
        message = (
            f"The new herdr rules for Claude do not fit our two edits (download {change.download_hash[:12]}).\n"
            + f"{change.reason.rstrip('.')}.\n"
            + f"{effect}\n"
            + "Repair scripts/herdr/detection_rules.py."
        )
        command = session_send.send_argv("--to", recipient.address, "--from", "herdr-upkeep",
                                         "--text", recipient.message(message),
                                         "--key", f"herdr-claude-rules:{change.download_hash}",
                                         "--once-per-key", urgent=False)
        timeout = operation_deadline.remaining(send_budget.seconds())
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=timeout)
        outcome = send_result.send_outcome(result.returncode, result.stdout)
        if (isinstance(outcome, send_result.ConfirmedSendOutcome)
                and outcome.header.outcome in ("sent", "kept", "queued", "skipped", "replaced")):
            return
        detail = failure_detail(result)
    except subprocess.TimeoutExpired:
        detail = "the sender exceeded its time limit"
    except StopIteration:
        detail = "the machine configuration has no other platform"
    except (OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
        detail = str(error)
    print("herdr-upkeep: cannot send the rules notice: " + " ".join(detail.splitlines()), file=sys.stderr)


def _upkeep_herdr() -> None:
    from scripts.accounts import accounts
    from scripts.agents import shutdown_record, stop_resume
    from scripts.herdr import herdr_types, pane_end, pane_reader, detection_rules, herdr
    from scripts.production import staff, the_list

    if shutdown_record.active():
        return
    cadence = _cadence()
    deadline = min(time.monotonic() + cadence.timeout_seconds,
                   float(os.environ.get("HERDR_UPKEEP_DEADLINE", "inf")))
    with operation_deadline.within(deadline), accounts.settings_report_scope():
        _ = herdr.restore_server(herdr.shared_session(),
            int(operation_deadline.remaining(pane_reader.PROGRAM_TIMEOUT_SECONDS) * 1000),
            session_kind=herdr.security_session())
        if unavailable := herdr.refresh_pane_shell():
            print(f"herdr-upkeep: pane shell wrapper: {unavailable}", file=sys.stderr)
        running = {session["name"] for session in herdr.live_sessions()}
        herdr.save_shared_layout(running)
        refresh = detection_rules.refresh(running, herdr.reload_agent_rules)
        try:
            for line in pane_end.sweep(herdr.shared_session()):
                print(f"herdr-upkeep: {line}")
        except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError,
                staff.StaffRefused, staff.StaffUnreadable) as error:
            print(f"herdr-upkeep: pane sweep: {error}", file=sys.stderr)
        try:
            the_list.start_scheduled_job(timedelta(seconds=cadence.interval_seconds))
        except (OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
            print(f"herdr-upkeep: scheduled List items: {error}", file=sys.stderr)
        host = herdr.shared_session()
        entries, reports = _copy_panes(host) if host in running else ({}, {})
        producers = accounts.producer_upkeep_members()
        if producers:
            offset = int(time.time() // cadence.interval_seconds) % len(producers)
            producers = producers[offset:] + producers[:offset]
        start_seconds = conf.read("shutdown").number("start_seconds")
        for row in producers:
            if shutdown_record.active():
                break
            if time.monotonic() >= deadline:
                print("herdr-upkeep: producer budget ended; retry remaining producers next run", file=sys.stderr)
                break
            try:
                with operation_deadline.within(min(deadline, time.monotonic() + start_seconds)):
                    if isinstance(row.exited, staff.Exited):
                        result = stop_resume.StoppedOnPurpose(row.name)
                    elif _already_running(row, entries=entries, reports=reports):
                        continue
                    else:
                        result = stop_resume.resume_for_upkeep(row.id)
                if result is None:
                    break
                if isinstance(result, stop_resume.StoppedOnPurpose):
                    print(f"herdr-upkeep: {result.name}: stopped on purpose; agents resume brings it back",
                          file=sys.stderr)
                elif isinstance(result, stop_resume.WaitingForQuota):
                    print(f"herdr-upkeep: {result.name}: waits: {result.reason}", file=sys.stderr)
                elif isinstance(result, stop_resume.ResumeFailed):
                    print(f"herdr-upkeep: {row.name}: {result.reason}", file=sys.stderr)
                elif isinstance(result, stop_resume.SessionNotFound):
                    print(f"herdr-upkeep: {row.name}: session not found", file=sys.stderr)
            except Exception as error:
                print(f"herdr-upkeep: {row.name}: {error}", file=sys.stderr)
        if isinstance(refresh, detection_rules.KeptOverride):
            _report_rules_change(refresh)


@contextmanager
def upkeep_lock(*, blocking: bool) -> Generator[Path | None]:
    """Use the timer's job lock to hold upkeep work."""
    directory = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "herdr-upkeep"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield directory


def run_job() -> int:
    cadence = _cadence()
    with upkeep_lock(blocking=False) as directory:
        if directory is None:
            print("herdr-upkeep: already running; exit 0")
            return 0
        completed = directory / "completed"
        try:
            last = float(completed.read_text())
        except FileNotFoundError:
            last = float("-inf")
        if time.time() - last < cadence.interval_seconds:
            print("herdr-upkeep: not due; exit 0")
            return 0
        started = time.monotonic()
        with subprocess.Popen([str(ROOT / "scripts/lib/py"), str(Path(__file__).resolve()), "--work"],
                              cwd=ROOT, start_new_session=True,
                              env={**os.environ, "HERDR_UPKEEP_DEADLINE": str(started + cadence.timeout_seconds)}) as child:
            try:
                code = child.wait(timeout=cadence.timeout_seconds)
            except subprocess.TimeoutExpired:
                try:
                    process_group.send_process_group(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                _ = child.wait()
                code = 124
        if code == 0:
            temporary = completed.with_suffix(".tmp")
            _ = temporary.write_text(str(time.time()) + "\n")
            os.replace(temporary, completed)
        print(f"herdr-upkeep: {time.monotonic() - started:.3f} s; exit {code}")
        return code


class Arguments(argparse.Namespace):
    work: bool = False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--work", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(namespace=Arguments())
    try:
        if args.work:
            upkeep()
            return 0
        return run_job()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"herdr-upkeep: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
