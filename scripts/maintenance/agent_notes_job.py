#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Run independent, bounded maintenance parts; never collect recovery snapshots."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
from scripts.lib import process_group
from scripts.maintenance.schedule import ScheduleBusy, locked_history, schedule_directory
from scripts.maintenance.settings import InvalidPartSchedule, Part, Schedule, settings
from scripts.whoami import weekly_windows


class Outcome(str, Enum):
    SUCCESS = "ok"
    FAILED = "failed"
    TIMED_OUT = "timed out"
    NOT_DUE = "not due"


@dataclass(frozen=True)
class PartResult:
    part: Part
    outcome: Outcome
    seconds: float
    exit_code: int
    output: str = ""


def _record_stop(part: Part, cadence: Schedule, deadline: float, started: float, work: str) -> None:
    """Name the limit that bounded the part: its own limit, or the job limit when that ends first."""
    from scripts.lib import limit_stops

    if cadence.timeout_seconds <= deadline - started:
        limit_stops.record(limit_stops.ConfigLimit("agent_notes", f"parts.{part.value}.timeout_seconds"),
                           cadence.timeout_seconds, work)
    else:
        limit_stops.record(limit_stops.ConfigLimit("agent_notes", "job.timeout_seconds"),
                           settings().job.timeout_seconds, work)


def run_part(part: Part, cadence: Schedule, deadline: float) -> PartResult:
    started = time.monotonic()
    remaining = min(cadence.timeout_seconds, deadline - started)
    if remaining <= 0:
        _record_stop(part, cadence, deadline, started, f"agent-notes part {part.value} not started")
        return PartResult(part, Outcome.TIMED_OUT, 0, 124)
    command = [str(ROOT / "scripts/lib/py"), str(Path(__file__).resolve()), "--part", part.value]
    try:
        with subprocess.Popen(command, cwd=ROOT, start_new_session=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True) as child:
            try:
                output, _ = child.communicate(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    process_group.send_process_group(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                output, _ = child.communicate()
                _record_stop(part, cadence, deadline, started, f"agent-notes part {part.value} ended")
                return PartResult(part, Outcome.TIMED_OUT, time.monotonic() - started, 124, output)
            return PartResult(part, Outcome.SUCCESS if child.returncode == 0 else Outcome.FAILED,
                              time.monotonic() - started, child.returncode, output)
    except OSError as error:
        return PartResult(part, Outcome.FAILED, time.monotonic() - started, 1, str(error))


def run_job() -> list[PartResult]:
    config = settings()
    with locked_history(schedule_directory("job")) as history:
        if isinstance(history, ScheduleBusy):
            return [PartResult(part, Outcome.NOT_DUE, 0, 0, "another pass is running") for part in Part]
        deadline = time.monotonic() + config.job.timeout_seconds
        now = time.time()
        windows = weekly_windows.saved_weekly_windows()

        def reset_due(part: Part, after: float, until: float) -> bool:
            return part in (Part.NOTES, Part.QUOTA) and any(
                weekly_windows.weekly_reset_passed(window, after, until) for window in windows)

        due: dict[Part, Schedule] = {}
        results: dict[Part, PartResult] = {}
        for part, cadence in config.parts.items():
            if isinstance(cadence, InvalidPartSchedule):
                results[part] = PartResult(part, Outcome.FAILED, 0, 1, cadence.reason)
            elif history.is_due(part.value, cadence.interval_seconds, now) or reset_due(
                    part, history.times[part.value], now):
                due[part] = cadence

        def record(result: PartResult) -> None:
            results[result.part] = result
            if result.outcome is Outcome.SUCCESS:
                finished = time.time()
                # Keep a reset during this pass due for the next check.
                history.record(result.part.value, now if reset_due(result.part, now, finished) else finished)

        # The quota check reads the completed notes. The vault parts follow the writers.
        vault_parts = (Part.VAULT, Part.VAULT_SAVE)
        with ThreadPoolExecutor(max_workers=len(Part)) as pool:
            tasks = {part: pool.submit(run_part, part, cadence, deadline)
                     for part, cadence in due.items() if part not in (Part.QUOTA, *vault_parts)}
            def after_notes() -> PartResult:
                if Part.NOTES in tasks:
                    _ = tasks[Part.NOTES].result()
                return run_part(Part.QUOTA, due[Part.QUOTA], deadline)
            if Part.QUOTA in due:
                tasks[Part.QUOTA] = pool.submit(after_notes)
            for task in as_completed(tasks.values()):
                record(task.result())
        for part in vault_parts:
            if part in due:
                record(run_part(part, due[part], deadline))
        return [results.get(part, PartResult(part, Outcome.NOT_DUE, 0, 0)) for part in Part]


def run_now(part: Part, *, wait: bool = True) -> PartResult:
    """Run one part outside its schedule. Skip a busy job when wait is false."""
    config = settings()
    with locked_history(schedule_directory("job"), wait=wait) as history:
        if isinstance(history, ScheduleBusy):
            return PartResult(part, Outcome.NOT_DUE, 0, 0, "another pass is running")
        cadence = config.parts[part]
        if isinstance(cadence, InvalidPartSchedule):
            return PartResult(part, Outcome.FAILED, 0, 1, cadence.reason)
        result = run_part(part, cadence, time.monotonic() + config.job.timeout_seconds)
        if result.outcome is Outcome.SUCCESS:
            history.record(part.value, time.time())
        return result


def perform(part: Part) -> int:
    from scripts.herdr import herdr
    from scripts.accounts import refusal_watch
    with refusal_watch.session_observation(), herdr.process_snapshot():
        return _perform(part)


def _perform(part: Part) -> int:
    if part in (Part.NOTES, Part.QUOTA):
        from scripts.whoami import agent_notes, note_file
        if part is Part.NOTES:
            for line in agent_notes.update(include_warnings=False):
                print(line)
            from scripts.accounts import account_faults, accounts, role_activity
            # The notes are written. Any other error fails this part with its traceback, so a defect shows.
            now = datetime.now(timezone.utc)
            try:
                reading = accounts.read_status(source=accounts.StoredUsageOnly())
                role_activity.sample(reading, now)
            except (OSError, ValueError) as error:
                print(f"role activity: {' '.join(str(error).split())}")
            else:
                from scripts.agents import remote
                # Only natedev sends Accounts fault alerts.
                if remote.this_machine() == "natedev":
                    try:
                        for line in account_faults.run(reading.notes, reading.hand_steps, now, reading.zone):
                            print(line)
                    except (OSError, ValueError) as error:
                        print(f"account faults: {' '.join(str(error).split())}")
        else:
            from scripts.accounts import accounts
            from scripts.lib import live_settings, mac_wake
            from scripts.whoami import quota_alert
            from scripts.whoami import agent_accounts, usage_store
            # Quota uses the notes' saved usage, never a second live account probe.
            workers = agent_accounts.observe_workers_home()
            now = datetime.now(timezone.utc)
            selection = accounts.claude_account_selection()
            signature = agent_notes.timer_usage_signature(selection, workers, agent_accounts.numbered_codex_homes())
            saved = usage_store.recent_timer_usage(signature, now, usage_store.usage_stale_after())
            reports = saved.reports if isinstance(saved, usage_store.RecentTimerUsage) else []
            observed = saved.observed_at if isinstance(saved, usage_store.RecentTimerUsage) else now
            readings = quota_alert.codex_alert_pass(workers, reports, observed)
            from scripts.agents import stop_resume
            # An automatic move from this part runs in its own systemd unit, so the part time limit never ends it.
            manual = bool(quota_alert.quota_test_role())
            with nullcontext() if manual else stop_resume.detached_moves():
                lines = [*agent_notes.watch_usage(reports, selection, workers, readings),
                         *quota_alert.alert(list(note_file.read_notes()), selection=selection, codex_readings=readings)]
                if not manual:
                    lines.extend(live_settings.publish_waiting())
                    lines.extend(mac_wake.start())
            for line in lines:
                print(line)
    elif part is Part.REFUSALS:
        from scripts.whoami import quota_alert

        if not quota_alert.quota_test_role():
            from scripts.accounts import accounts, refusal_watch
            from scripts.agents import stop_resume
            from scripts.whoami import agent_accounts, agent_notes, note_file

            def refresh_refusal_usage() -> None:
                refreshed = agent_notes.refresh_usage(accounts.claude_account_selection(),
                    agent_accounts.codex_homes(agent_accounts.observe_workers_home()),
                    agent_notes.claude_note_logins(note_file.read_notes()))
                for line in refreshed.messages:
                    print(line)

            with stop_resume.detached_moves():
                for line in refusal_watch.run(recover_units=False, refresh_usage=refresh_refusal_usage):
                    print(line)
        from scripts.herdr import turn_end

        for line in turn_end.report_quota_refusals():
            print(line)
        for line in turn_end.report_ended_turns():
            print(line)
    elif part is Part.WATCHDOG:
        from scripts.accounts import unit_watchdog
        for line in unit_watchdog.run(datetime.now(timezone.utc), dry_run=False):
            print(line)
    elif part is Part.LOGINS:
        from scripts.accounts import login_sittings
        for line in login_sittings.run(datetime.now(timezone.utc)):
            print(line)
    elif part is Part.PRUNE:
        from scripts.production.prune_phase_notes import main
        return main()
    elif part is Part.FOLDER_SIZE:
        from scripts.maintenance import folder_size
        folder_size.run()
    elif part is Part.VAULT_SAVE:
        from scripts.maintenance.vault_save import main

        return main([])
    else:
        from scripts.maintenance import vault_commit
        vault = Path.home() / "rust/hanadocs"
        notes = vault / "agents"
        tracked = vault_commit.git(str(vault), "ls-files", "-z", "--", ":(glob)agents/*.md")
        paths = {str(path) for path in notes.glob("*.md")}
        paths.update(str(vault / path) for path in tracked.stdout.split("\0") if path)
        if not paths:
            return 0
        timestamps = (r"^date_modified:", r"^weekly_usage_checked_at:", r"^weekly_remaining_usage:",
                      r"^credit_balance:", r"^resets:", r"^limit_reset:", r"^Snapshot taken ")
        # Phase notes join an existing content commit without causing another commit.
        patterns = [re.compile(pattern) for pattern in timestamps]
        relative = [str(Path(path).relative_to(vault)) for path in paths]
        if vault_commit.changed(str(vault), relative, patterns):
            from scripts.direct import phase_table
            from scripts.production import staff

            phase_notes = vault / "showrunners"
            tracked_phases = vault_commit.git(str(vault), "ls-files", "-z", "--", "showrunners")
            candidates = set(phase_notes.glob("*/*.md"))
            candidates.update(
                vault / path for path in tracked_phases.stdout.split("\0")
                if Path(path).suffix == ".md" and Path(path).parent.parent == Path("showrunners")
            )
            record = staff.snapshot()
            for path in candidates:
                content = vault_commit.read(str(path))
                if isinstance(content, vault_commit.NoteAbsent):
                    shown = vault_commit.git(str(vault), "show", f"HEAD:{path.relative_to(vault)}")
                    if shown.returncode != 0:
                        continue
                    content = vault_commit.NoteContent(shown.stdout)
                if isinstance(phase_table.phase_note_ownership(content.text, record), phase_table.NoteOwnership):
                    paths.add(str(path))
        return vault_commit.main(["--job", "agent-notes", *[arg for pattern in timestamps for arg in ("--timestamp", pattern)], "--", *sorted(paths)])
    return 0


class Arguments(argparse.Namespace):
    part: str = ""
    now: str = ""
    refusals_if_idle: bool = False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    choices = [part.value for part in Part]
    options = parser.add_mutually_exclusive_group()
    _ = options.add_argument("--part", choices=choices, help="run one part in this process, with no lock")
    _ = options.add_argument("--now", choices=choices, help="run one part now, after a running pass")
    _ = options.add_argument("--refusals-if-idle", action="store_true", help="check refusals unless a job is active")
    args = parser.parse_args(namespace=Arguments())
    try:
        if args.part:
            return perform(Part(args.part))
        if args.refusals_if_idle:
            if sys.platform == "darwin":
                from scripts.lib import main_publish

                return main_publish.forward("maintenance/agent_notes_job.py", ["--refusals-if-idle"],
                                            label="agent-notes", ssh_program=os.environ.get("ZONE_SSH") or "ssh")
            results = [run_now(Part.REFUSALS, wait=False)]
        else:
            results = [run_now(Part(args.now))] if args.now else run_job()
        for result in results:
            print(f"{result.part.value}: {result.outcome.value}; {result.seconds:.3f} s; exit {result.exit_code}")
            if result.output.strip():
                print(result.output.rstrip())
        return int(any(result.outcome in (Outcome.FAILED, Outcome.TIMED_OUT) for result in results))
    except (OSError, ValueError) as error:
        print(f"agent-notes: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
