#!/usr/bin/env python3
"""buildlog: a permanent, queryable record of every build, lint and test step.

  buildlog query [--json] "<SQL>"   bring the index up to date, run SQL read-only
  buildlog schema                   tables, columns, views and example queries
  buildlog report [YYYY-MM-DD]      one day (default today) as markdown: each kind by caller, then a summary
  buildlog moments [YYYY-MM-DD]     before/after build moments, read-only
  buildlog mac-report [--hours N]    Mac test outcomes over the last N hours and three local days
  buildlog reindex                  rebuild the index from the JSON lines
  buildlog tree-key [DIR]           the tree key of DIR's worktree (default the current folder; treekey.py)
  buildlog sync                     exchange records with the Mac (natedev's hourly job)
  buildlog sync pause <why>         pause Mac contact while hourly keeps running
  buildlog sync resume              resume Mac contact
  buildlog vault                    sync the Mac's hanadocs vault
  buildlog ci                       record new GitHub Actions run attempts
  buildlog launches                 collect example build and start times from Claude Code
  buildlog disk                     measure disk usage for the next report
  buildlog sample                   record memory counters, check machine waits and memory stops, save machine facts
  buildlog snapshot                 record slice and zram counters now
  buildlog memory START END         report memory between offset-bearing instants
  buildlog usage-hours [YYYY-MM-DD]  measured memory, CPU, disk and free pool tokens over 24 h
  buildlog hourly                   sample sccache, sync, and run the hourly collectors
  buildlog sccache [START END]       Rust cache hit rate for inclusive local dates, default today
  buildlog backfill-verify [LEDGER] copy verify.sh's old events.jsonl ledger in, once

Records live in ~/.local/state/buildlog (BUILDLOG_DIR moves it); see store.py.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import date
from pathlib import Path
from typing import cast


# Covers shot_report.py's 330 s Mac SSH timeout plus a measured 120-175 s cold local scan and report under load, with room inside the 3,600 s job interval.
SCREENSHOT_HOURLY_TIMEOUT_SECONDS = 900

EXAMPLES: list[tuple[str, str]] = [
    (
        "How long did clippy take per day this week, and how often did it fail?",
        "SELECT day, host, repo, runs, failed, total_s, avg_s FROM step_days"
        + " WHERE step = 'clippy' AND day >= date('now', 'localtime', '-6 days') ORDER BY day",
    ),
    (
        "Which callers spend the most build time? (verify, cargo-port, validate_ci, agent, alias, unknown)",
        "SELECT caller, count(*) AS runs, round(sum(duration_s) / 3600.0, 2) AS hours FROM steps"
        + " GROUP BY caller ORDER BY hours DESC",
    ),
    (
        "What failed today, and where is its log?",
        "SELECT at, repo, worktree_name, step, status, errors, tests_failed, log FROM failures"
        + " WHERE date(at) = date('now', 'localtime') ORDER BY at",
    ),
    ("Which tests are flaky?", "SELECT * FROM flaky_tests ORDER BY flaky DESC, failed DESC"),
    ("Which tests are slowest?", "SELECT repo, binary, test, runs, avg_s, max_s FROM slow_tests ORDER BY avg_s DESC LIMIT 20"),
    (
        "What did one verify.sh call run, step by step?",
        "SELECT c.command, c.outcome, s.step, s.duration_s, s.finished_s, s.status FROM calls c"
        + " JOIN steps s ON s.call_id = c.id WHERE c.id = (SELECT max(id) FROM calls WHERE outcome IN ('ran', 'failed'))",
    ),
    (
        "How much time did verify.sh pass records save per repo this week?",
        "SELECT repo, sum(calls) AS calls, sum(saved_s) AS saved_s FROM call_outcomes"
        + " WHERE tool = 'verify.sh' AND outcome IN ('reused', 'replayed')"
        + " AND day >= date('now', 'localtime', '-6 days') GROUP BY repo",
    ),
    (
        "Which steps used the most memory?",
        "SELECT datetime(started_at, 'localtime') AS at, repo, step, round(peak_mem_bytes / 1073741824.0, 1) AS gib"
        + " FROM steps WHERE peak_mem_bytes IS NOT NULL ORDER BY peak_mem_bytes DESC LIMIT 10",
    ),
    (
        "How long do CI jobs queue and run, per day?",
        "SELECT day, name, jobs, failed, avg_s, avg_queue_s FROM ci_job_days ORDER BY day DESC, avg_s DESC LIMIT 30",
    ),
]

STEP_NAMES = "clippy, mend, doc, fmt, nextest, check (cargo subcommands), sweep (lint sweep)"


def cell(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:g}" if abs(value) < 1e15 else str(value)
    return str(value)


def query(args: list[str]) -> int:
    from scripts.buildlog import index

    as_json = "--json" in args
    words = [word for word in args if word != "--json"]
    if len(words) != 1:
        print('usage: buildlog query [--json] "<SQL>"', file=sys.stderr)
        return 2
    began = time.perf_counter()
    _ = index.refresh()
    updated = time.perf_counter()
    connection = index.read_only()
    try:
        cursor = connection.execute(words[0])
        rows = cast(list[tuple[object, ...]], cursor.fetchall())
        description = cast(list[tuple[str, ...]] | None, cursor.description)
    except sqlite3.Error as error:
        print(f"buildlog query: {error}", file=sys.stderr)
        return 1
    finally:
        connection.close()
    names = [column[0] for column in description] if description else []
    finished = time.perf_counter()
    if as_json:
        print(json.dumps([dict(zip(names, row, strict=True)) for row in rows]))
    else:
        from scripts.lib import terminal_cells

        texts = [[cell(value) for value in row] for row in rows]
        terminal_cells.print_table(names, texts, empty_message="no rows")
    print(
        f"{len(rows)} rows in {(finished - began) * 1000:.0f} ms"
        + f" (index update {(updated - began) * 1000:.0f} ms)",
        file=sys.stderr,
    )
    return 0


def schema() -> int:
    from scripts.buildlog import index
    from scripts.buildlog import store

    print(f"buildlog: records in {store.root()}, index {index.index_path()}")
    print("Times are UTC ISO strings; use date(x, 'localtime') or datetime(x, 'localtime') for local.")
    print(f"Step names: {STEP_NAMES}.")
    print()
    for table, (columns, _, meaning) in index.TABLES.items():
        print(f"TABLE {table} -- {meaning}")
        width = max(len(name) for name, _, _ in columns)
        for name, kind, about in columns:
            print(f"  {name.ljust(width)}  {kind.split()[0]:<7}  {about}")
        print()
    print(f"TABLE gate_read_sets -- {index.READ_SETS_ABOUT}")
    print("  id      INTEGER  gate_modules.folder_scans_set or gate_modules.content_reads_set")
    print("  digest  BLOB     SHA-256 of value")
    print("  value   TEXT     sorted JSON list")
    print()
    print("VIEWS")
    for view, (about, _) in index.VIEWS.items():
        print(f"  {view}: {about}")
    print()
    print("EXAMPLES")
    for question, sql in EXAMPLES:
        print(f"  -- {question}")
        print(f"  buildlog query \"{sql}\"")
    return 0


def day_report(args: list[str]) -> int:
    from scripts.buildlog import index
    from scripts.buildlog import launches
    from scripts.buildlog import report

    day = args[0] if args else date.today().isoformat()
    try:
        _ = date.fromisoformat(day)
    except ValueError:
        print("usage: buildlog report [YYYY-MM-DD]", file=sys.stderr)
        return 2
    counts = launches.collect()
    print(f"buildlog launches: {counts.summary()}", file=sys.stderr)
    _ = index.refresh()
    connection = index.read_only()
    try:
        day_selection = report.ReportDaySelection.EXPLICIT_DATE if args else report.ReportDaySelection.CURRENT_DAY
        print(report.report(connection, day, day_selection=day_selection))
    finally:
        connection.close()
    return 0


def sccache_report(args: list[str]) -> int:
    from scripts.buildlog import index
    from scripts.buildlog import report

    usage = "usage: buildlog sccache [YYYY-MM-DD YYYY-MM-DD]"
    today = date.today().isoformat()
    try:
        first, last = map(date.fromisoformat, args or [today, today])
        if not date(2000, 1, 1) <= first <= last < date.max:
            raise ValueError("Invalid date range.")
    except ValueError:
        print(usage, file=sys.stderr)
        return 2
    _ = index.refresh()
    connection = index.read_only()
    try:
        print(report.sccache_hit_rate(connection, first, last))
    finally:
        connection.close()
    return 0


def moments_report(args: list[str]) -> int:
    from scripts.buildlog import index
    from scripts.buildlog import report

    day = args[0] if args else date.today().isoformat()
    try:
        if len(args) > 1:
            raise ValueError("too many dates")
        _ = date.fromisoformat(day)
    except ValueError:
        print("usage: buildlog moments [YYYY-MM-DD]", file=sys.stderr)
        return 2
    connection = index.read_only()
    try:
        classes = report.RebuildClasses()
        print("\n".join(report.moments_section(connection, day, classes)))
    finally:
        connection.close()
    return 0


def screenshot_hourly() -> int:
    command = Path(__file__).resolve().parents[1] / "shot_report" / "shot_report.py"
    return subprocess.run(
        [str(Path(__file__).resolve().parents[1] / "lib/py"), str(command), "hourly"],
        check=False,
        timeout=SCREENSHOT_HOURLY_TIMEOUT_SECONDS,
    ).returncode


def aws_snapshot() -> int:
    from scripts.aws_target.aws_target import hourly
    from scripts.build_targets.target_config import ssh_target_state_directory
    from scripts.lib import conf

    return hourly(conf.path('aws_target'), ssh_target_state_directory('aws'), allow_aws_unavailable=True)


def aws_page() -> int:
    from scripts.alerts import aws_reads
    from scripts.aws_target import aws_page

    return aws_page.publish_configured(notice_sender=aws_reads.send_notice)


def hourly() -> int:
    from scripts.buildlog import ci
    from scripts.buildlog import index
    from scripts.buildlog import rust_release
    from scripts.buildlog import sample
    from scripts.buildlog import store
    from scripts.buildlog import sync
    from scripts.buildlog import vault_pull

    status = 0
    for name, job in (("sccache", sample.sccache_sample), ("sync", sync.sync), ("vault", vault_pull.vault), ("ci", ci.ci),
                      ("screenshot", screenshot_hourly), ("rust release", rust_release.check_release),
                      ("AWS snapshot", aws_snapshot), ("AWS page", aws_page)):
        try:
            status |= job()
        except Exception as error:  # noqa: BLE001 -- one job's failure must not cost the other its run
            print(f"buildlog {name}: {error}")
            store.note_error(f"hourly {name}")
            status = 1
    try:
        _ = index.update()
    except Exception as error:  # noqa: BLE001
        print(f"buildlog index: {error}")
        status = 1
    return status


def process_zone_file(zone_key: str) -> Path:
    import atexit
    from contextlib import ExitStack
    from importlib.resources import as_file, files
    from zoneinfo import TZPATH

    for directory in TZPATH:
        zone_file = Path(directory) / zone_key
        if zone_file.is_file():
            return zone_file

    try:
        packaged = files("tzdata.zoneinfo").joinpath(*zone_key.split("/"))
        if packaged.is_file():
            with ExitStack() as cleanup:
                zone_file = cleanup.enter_context(as_file(packaged))
                # Keep an extracted zone file while libc can still read it.
                _ = atexit.register(cleanup.pop_all().close)
            return zone_file
    except ModuleNotFoundError:
        pass
    raise ValueError(f"{zone_key!r}: no zone file for the process in zoneinfo.TZPATH or tzdata")


def run_in_user_zone() -> None:
    """Set the process zone for report times and SQLite local dates."""
    from datetime import UTC, datetime, timedelta

    from scripts.lib.user_zone import user_zone

    zone = user_zone()
    os.environ["TZ"] = f":{process_zone_file(zone.key)}"
    time.tzset()
    year = datetime.now(UTC).year
    for month in (1, 7):
        at = datetime(year, month, 15, 12, tzinfo=UTC)
        process_offset = timedelta(seconds=time.localtime(at.timestamp()).tm_gmtoff)
        expected_offset = at.astimezone(zone).utcoffset()
        if process_offset != expected_offset:
            raise ValueError(
                f"{zone.key!r}: process offset {process_offset} differs from zoneinfo offset "
                + f"{expected_offset} at {at.isoformat()}"
            )


def sample_pass() -> None:
    """Take one sample and run the natedev watches. Each pass reads each config file and step record once."""
    from scripts.buildlog import ci
    from scripts.buildlog import machine_watch
    from scripts.buildlog import sample
    from scripts.buildlog import store
    from scripts.direct import step_record
    from scripts.lib import conf

    with conf.one_read_per_file(), step_record.saved_reads(store.root() / "step_reads.json"):
        taken = sample.sample()
        if taken.host == "natedev":
            try:
                machine_watch.watch_once(machine_watch.watch_paths(), taken.at)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"buildlog sample: machine watch failed: {error}", file=sys.stderr)
            from scripts.build_queue import head_stall

            try:
                _ = head_stall.watch_once(head_stall.default_paths(), taken.at)
            except (OSError, ValueError) as error:
                print(f"buildlog sample: head-stall check failed: {error}", file=sys.stderr)
            from scripts.buildlog import machine_facts

            try:
                _ = machine_facts.sample_once(machine_facts.state_path(), taken.at)
            except OSError as error:
                print(f"buildlog sample: machine facts not saved: {error}", file=sys.stderr)
            from scripts.buildlog import memory_stop

            try:
                memory_stop.watch_once(taken.host, taken.at)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"buildlog sample: memory stop check failed: {error}", file=sys.stderr)
            try:
                ci.check_runner_losses()
            except (OSError, ValueError) as error:
                print(f"buildlog sample: CI rerun check failed: {error}", file=sys.stderr)


def main(argv: list[str]) -> int:
    try:
        run_in_user_zone()
    except (OSError, ValueError) as error:
        print(f"buildlog: {error}", file=sys.stderr)
        return 2
    try:
        return run_command(argv)
    except sqlite3.OperationalError as error:
        from scripts.buildlog import index
        from scripts.buildlog import store

        if index.index_path().exists():
            raise
        # An older index can miss a table or a column of a new report.
        older = index.read_path_in(store.root()).exists()
        print(f"buildlog: {error if older else index.IndexNotReady()}", file=sys.stderr)
        return 1


def run_command(argv: list[str]) -> int:
    command, rest = (argv[0], argv[1:]) if argv else ("", [])
    if command == "query":
        return query(rest)
    if command == "schema":
        return schema()
    if command == "report":
        return day_report(rest)
    if command == "sccache":
        return sccache_report(rest)
    if command == "moments":
        return moments_report(rest)
    if command == "usage-hours":
        from scripts.buildlog import index
        from scripts.buildlog import report

        if len(rest) > 1:
            print("usage: buildlog usage-hours [YYYY-MM-DD]", file=sys.stderr)
            return 2
        try:
            if rest:
                _ = date.fromisoformat(rest[0])
        except ValueError:
            print("usage: buildlog usage-hours [YYYY-MM-DD]", file=sys.stderr)
            return 2
        _ = index.refresh()
        connection = index.read_only()
        try:
            print(report.usage_hours(connection, rest[0] if rest else ""))
        finally:
            connection.close()
        return 0
    if command == "mac-report":
        from scripts.buildlog import mac_report

        return mac_report.main(rest)
    if command == "launches":
        from scripts.buildlog import launches

        if rest:
            print("usage: buildlog launches", file=sys.stderr)
            return 2
        print(f"buildlog launches: {launches.collect().summary()}")
        return 0
    if command == "tree-key":
        from scripts.buildlog import treekey

        key = treekey.tree_key(rest[0] if rest else os.getcwd())
        if key is None:
            return 1
        print(key)
        return 0
    if command == "reindex":
        from scripts.buildlog import index

        lines = index.reindex()
        print(f"buildlog reindex: {lines} records indexed in {index.index_path()}")
        return 0
    if command == "sync":
        from scripts.buildlog import sync

        if not rest:
            return sync.sync()
        if rest[0] == "pause" and len(rest) > 1:
            return sync.pause(" ".join(rest[1:]))
        if rest == ["resume"]:
            return sync.resume()
        print("usage: buildlog sync [pause <why> | resume]", file=sys.stderr)
        return 2
    if command == "ci":
        from scripts.buildlog import ci

        return ci.ci()
    if command == "vault":
        from scripts.buildlog import vault_pull

        if rest:
            print("usage: buildlog vault", file=sys.stderr)
            return 2
        return vault_pull.vault()
    if command == "disk":
        from scripts.buildlog import disk

        from scripts.lib import conf
        from scripts.lint import sweep

        try:
            disk.write_snapshot(disk.snapshot())
        except disk.InvalidFloor as error:
            print(f"buildlog disk: {error}", file=sys.stderr)
            return 1
        # The floor alert reads the new measurement for its folder list. The check removes nothing.
        try:
            sweep.check_floor()
        except (conf.Unusable, OSError) as error:
            print(f"buildlog disk: floor check: {error}", file=sys.stderr)
            return 1
        # Low build disk is one more trigger of the one unused-folder sweep (L2828 item c).
        try:
            _ = sweep.start_low_disk_sweep()
        except (conf.Unusable, OSError, ValueError) as error:
            print(f"buildlog disk: low-disk sweep: {error}", file=sys.stderr)
            return 1
        return 0
    if command == "sample":
        if rest:
            print("usage: buildlog sample", file=sys.stderr)
            return 2
        sample_pass()
        return 0
    if command == "snapshot":
        from scripts.buildlog import memory

        if rest:
            print("usage: buildlog snapshot", file=sys.stderr)
            return 2
        print(json.dumps(memory.snapshot(), separators=(",", ":")))
        return 0
    if command == "memory":
        from scripts.buildlog import memory

        return memory.memory_command(rest)
    if command == "hourly":
        return hourly()
    if command == "backfill-verify":
        from scripts.buildlog import record

        return record.main(["backfill-verify", *rest])
    if command and command not in ("-h", "--help", "help"):
        print(f"buildlog: unknown command '{command}'; type buildlog to see the commands", file=sys.stderr)
        return 2
    print(__doc__, file=sys.stderr)
    return 0 if command else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
