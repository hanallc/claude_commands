#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Tests for fixture parsing and one isolated machine memory sample."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.buildlog import cli
from scripts.buildlog import index
from scripts.buildlog import report
from scripts.buildlog import sample
from scripts.buildlog import store
from scripts.buildlog.cgroup_test_support import CPU, GIB, ZRAM_READING, write_cgroup, write_zram
from scripts.buildlog.mac_natedev_test_support import mac_natedev_environment
from scripts.buildlog.test_index import use_test_log
from scripts.lib import test_hang_guard
from scripts.lib.cargo_output_test_support import fake_cargo_output_roots

use_test_log()

CLI = Path(__file__).with_name("cli.py")
Record = dict[str, object]
SCCACHE_STATS = json.dumps({
    "stats": {"compile_requests": 90, "cache_hits": {"counts": {"Rust": 30, "C/C++": 25}},
              "cache_misses": {"counts": {"Rust": 10, "C/C++": 13}}},
    "cache_size": 8192, "max_cache_size": 16384,
})
SCCACHE_PID = 701
SCCACHE_ACTIVE = f"ActiveState=active\nExecMainStartTimestampMonotonic=123456\nMainPID={SCCACHE_PID}\n"
SCCACHE_REQUEST = "[2026-10-02T12:00:00Z DEBUG sccache::commands] request_stats\n"


class SampleTests(unittest.TestCase):
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        _ = self.enterContext(fake_cargo_output_roots())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "buildlog"
        proc = self.root / "proc"
        proc.mkdir(parents=True, exist_ok=True)
        daemon = proc / str(SCCACHE_PID)
        daemon.mkdir()
        _ = (daemon / "environ").write_bytes(b"SCCACHE_START_SERVER=1\0")
        (daemon / "cwd").mkdir()
        _ = self.enterContext(patch.object(sample, "PROC", proc))
        for name, content in (
            ("cpu_pressure", "some total=12000000\nfull total=3000000\n"),
            ("io_pressure", "some total=4000000\nfull total=1000000\n"),
            ("stat", "cpu  100 20 30 400 50 6 7 8 90 10\ncpu0 1 2 3 4 5 6 7 8\n"),
        ):
            _ = (proc / name).write_text(content)
        for name, filename in (("CPU_PRESSURE", "cpu_pressure"), ("IO_PRESSURE", "io_pressure"), ("STAT", "stat")):
            _ = self.enterContext(patch.object(sample, name, proc / filename))
        _ = self.enterContext(patch.object(sample, "POWER_PROFILE_STATE", self.root / "absent-profile"))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"BUILDLOG_ZRAM": str(self.root / "absent-zram")})))

    def test_sample_records_zram_from_selected_device(self) -> None:
        zram = self.root / "zram0"
        write_zram(zram)
        with patch.dict(os.environ, {"BUILDLOG_ZRAM": str(zram)}):
            row = self.power_profile_sample(self.root / "missing.ini")
        self.assertEqual(row["zram"], ZRAM_READING)

    def test_hourly_sccache_sample_indexes_rust_counts_and_disk_sizes(self) -> None:
        boot = self.root / "proc/boot_id"
        _ = boot.write_text("fixture-boot\n")
        at = 1_792_031_396.125
        with (patch.dict(os.environ, {"BUILDLOG_DIR": str(self.root)}),
              patch.object(store, "host_name", return_value="fixture-host"),
              patch.object(sample, "BOOT_ID", boot),
              patch.object(time, "time", return_value=at),
              patch.object(subprocess, "run", side_effect=[
                  subprocess.CompletedProcess(["systemctl"], 0, SCCACHE_ACTIVE, ""),
                  subprocess.CompletedProcess(["sccache"], 0, SCCACHE_STATS, SCCACHE_REQUEST),
                  subprocess.CompletedProcess(["systemctl"], 0, SCCACHE_ACTIVE, ""),
              ]) as run):
            self.assertEqual(sample.sccache_sample(), 0)
            self.assertEqual([call.args[0][0] for call in run.call_args_list], ["systemctl", "sccache", "systemctl"])
            self.assertEqual(run.call_args_list[1].args[0], ["sccache", "--show-stats", "--stats-format", "json"])
            self.assertEqual(index.update(), 1)
            with closing(index.read_only()) as connection:
                rows = cast(list[tuple[object, ...]], connection.execute(
                    "SELECT host, at, boot_id, server_started_us, rust_compile_requests, rust_hits, rust_misses,"
                    + " rust_hit_rate, cache_size, max_cache_size FROM sccache_samples").fetchall())
                self.assertEqual(rows, [("fixture-host", store.utc_iso(at), "fixture-boot", 123456,
                                         40, 30, 10, 0.75, 8192, 16384)])
                self.assertEqual(connection.execute("SELECT count(*) FROM samples").fetchone(), (0,))

    def test_sccache_sample_uses_the_service_environment_and_working_directory(self) -> None:
        boot = self.root / "proc/boot_id"
        _ = boot.write_text("fixture-boot\n")
        daemon = self.root / "proc" / str(SCCACHE_PID)
        server_socket = daemon / "cwd" / "cache.sock"
        caller_socket = self.root / "cache.sock"
        server_socket.touch()
        caller_socket.touch()
        caller = {"BUILDLOG_DIR": str(self.root), "SCCACHE_SERVER_PORT": "9001",
                  "SCCACHE_SERVER_UDS": "/run/caller.sock", "SCCACHE_DIR": "/tmp/caller",
                  "SCCACHE_LOG": "off", "SCCACHE_OTHER": "caller", "RUST_LOG_STYLE": "always"}
        service = {
            b"SCCACHE_CACHE_SIZE=128G": {"SCCACHE_CACHE_SIZE": "128G"},
            b"SCCACHE_SERVER_UDS=/run/service $cache.sock": {"SCCACHE_SERVER_UDS": "/run/service $cache.sock"},
            b"SCCACHE_SERVER_UDS=cache.sock": {"SCCACHE_SERVER_UDS": "cache.sock"},
        }
        for assignments, settings in service.items():
            with self.subTest(settings=settings):
                environ = daemon / "environ"
                _ = environ.write_bytes(assignments + b"\0SCCACHE_START_SERVER=1\0BUILDLOG_SCCACHE_FIXTURE_SERVICE_ONLY=1\0")
                active = subprocess.CompletedProcess(["systemctl"], 0, SCCACHE_ACTIVE, "")
                stats = subprocess.CompletedProcess(["sccache"], 0, SCCACHE_STATS, SCCACHE_REQUEST)
                with (patch.dict(os.environ, caller), patch.object(sample, "BOOT_ID", boot),
                      patch.object(subprocess, "run", side_effect=[active, stats, active]) as run):
                    self.assertEqual(sample.sccache_sample(), 0)
                for call in (run.call_args_list[0], run.call_args_list[2]):
                    command = cast(list[str], call.args[0])
                    self.assertIn("--property=MainPID", command)
                    self.assertIn("--property=ActiveState", command)
                    self.assertIn("--property=ExecMainStartTimestampMonotonic", command)
                client = run.call_args_list[1]
                environment = cast(dict[str, str], client.kwargs["env"])
                self.assertEqual({key: value for key, value in environment.items() if key.startswith("SCCACHE_")},
                                 {**settings, "SCCACHE_LOG": "sccache::commands=debug"})
                self.assertEqual(environment["RUST_LOG_STYLE"], "never")
                self.assertNotIn("BUILDLOG_SCCACHE_FIXTURE_SERVICE_ONLY", environment)
                cwd = cast(Path, client.kwargs.get("cwd", caller_socket.parent))
                if environment.get("SCCACHE_SERVER_UDS") == "cache.sock":
                    self.assertTrue((cwd / "cache.sock").samefile(server_socket))
                self.assertEqual(cwd, daemon / "cwd")

    def test_sccache_sample_omits_failed_reads_and_restarts(self) -> None:
        boot = self.root / "proc/boot_id"
        _ = boot.write_text("fixture-boot\n")
        active = subprocess.CompletedProcess(["systemctl"], 0, SCCACHE_ACTIVE, "")
        stats = subprocess.CompletedProcess(["sccache"], 0, SCCACHE_STATS, SCCACHE_REQUEST)
        outcomes: dict[str, list[subprocess.CompletedProcess[str] | BaseException]] = {
            "inactive": [subprocess.CompletedProcess(["systemctl"], 0, SCCACHE_ACTIVE.replace("=active", "=inactive"), "")],
            "missing binary": [active, FileNotFoundError("sccache")],
            "unusable cwd": [active, NotADirectoryError("cwd")],
            "failure": [active, subprocess.CalledProcessError(1, "sccache")],
            "timeout": [active, subprocess.TimeoutExpired("sccache", 2)],
            "bad JSON": [active, subprocess.CompletedProcess(["sccache"], 0, "{", SCCACHE_REQUEST)],
            "bad size": [active, subprocess.CompletedProcess(["sccache"], 0,
                                                             SCCACHE_STATS.replace("8192", "-1"), SCCACHE_REQUEST)],
            "restart": [active, stats,
                        subprocess.CompletedProcess(["systemctl"], 0, SCCACHE_ACTIVE.replace("123456", "234567"), "")],
            "changed PID": [active, stats,
                            subprocess.CompletedProcess(["systemctl"], 0, SCCACHE_ACTIVE.replace(
                                f"MainPID={SCCACHE_PID}", f"MainPID={SCCACHE_PID + 1}"), "")],
        }
        for case, replies in outcomes.items():
            with (self.subTest(case=case), patch.dict(os.environ, {"BUILDLOG_DIR": str(self.root)}),
                  patch.object(sample, "BOOT_ID", boot), patch.object(subprocess, "run", side_effect=replies)):
                self.assertEqual(sample.sccache_sample(), 0)
            self.assertEqual(list(self.root.rglob("samples-*.jsonl")), [])

    def test_sccache_sample_requires_a_readable_server_environment(self) -> None:
        boot = self.root / "proc/boot_id"
        _ = boot.write_text("fixture-boot\n")
        active = subprocess.CompletedProcess(["systemctl"], 0, SCCACHE_ACTIVE, "")
        proc = self.root / "proc"
        environ = proc / str(SCCACHE_PID) / "environ"
        environ.unlink()
        environ.mkdir()
        for case, root in (("missing", self.root / "missing-proc"), ("unreadable", proc)):
            with (self.subTest(case=case), patch.dict(os.environ, {"BUILDLOG_DIR": str(self.root)}),
                  patch.object(sample, "BOOT_ID", boot), patch.object(sample, "PROC", root),
                  patch.object(subprocess, "run", return_value=active) as run):
                self.assertEqual(sample.sccache_sample(), 0)
                run.assert_called_once()
            self.assertEqual(list(self.root.rglob("samples-*.jsonl")), [])

    def test_sccache_connection_fallback_does_not_inflate_the_next_delta(self) -> None:
        boot = self.root / "proc/boot_id"
        _ = boot.write_text("fixture-boot\n")
        active = subprocess.CompletedProcess(["systemctl"], 0, SCCACHE_ACTIVE, "")
        environment = {"BUILDLOG_DIR": str(self.root), **mac_natedev_environment(self.root)}
        with (patch.dict(os.environ, environment), patch.object(store, "host_name", return_value="natedev"),
              patch.object(sample, "BOOT_ID", boot)):
            for day, hour, hits, misses, request in ((1, 12, 0, 0, SCCACHE_REQUEST), (2, 12, 100, 50, SCCACHE_REQUEST),
                                                    (2, 13, 0, 0, ""), (2, 14, 110, 80, SCCACHE_REQUEST)):
                at = datetime(2026, 10, day, hour, tzinfo=UTC).timestamp()
                stats = json.dumps({"stats": {"compile_requests": hits + misses,
                                              "cache_hits": {"counts": {"Rust": hits} if hits else {}},
                                              "cache_misses": {"counts": {"Rust": misses} if misses else {}}},
                                    "cache_size": None, "max_cache_size": 16384})
                reply = subprocess.CompletedProcess(["sccache"], 0, stats, request)
                with (patch.object(time, "time", return_value=at),
                      patch.object(subprocess, "run", side_effect=[active, reply, active])):
                    self.assertEqual(sample.sccache_sample(), 0)
            _ = index.update()
            with closing(index.read_only()) as connection:
                day = date(2026, 10, 2)
                self.assertEqual(report.sccache_hit_rate(connection, day, day),
                                 "Rust sccache hit rate (2026-10-02 to 2026-10-02): 25.00% (10 hits, 30 misses)")
                self.assertEqual(connection.execute(
                    "SELECT rust_hits, rust_misses FROM sccache_samples ORDER BY at").fetchall(),
                    [(0, 0), (100, 50), (110, 80)])

    def test_sccache_counts_without_rust_keep_unavailable_size(self) -> None:
        reading = sample.parse_sccache_stats(SCCACHE_STATS.replace('"Rust"', '"Other"').replace("8192", "null"))
        self.assertEqual(reading, {"rust_compile_requests": 0, "rust_hits": 0, "rust_misses": 0,
                                   "rust_hit_rate": None, "cache_size": None, "max_cache_size": 16384})

    def test_sample_keeps_memory_counters_when_zram_directory_is_unreadable(self) -> None:
        blocked = self.root / "blocked"
        zram = blocked / "zram0"
        write_zram(zram)
        blocked.chmod(0o000)
        try:
            with patch.dict(os.environ, {"BUILDLOG_ZRAM": str(zram)}):
                row = self.power_profile_sample(self.root / "missing.ini", via_cli=True)
        finally:
            blocked.chmod(0o700)
        self.assertEqual(row["zram"], {"state": "absent"})
        self.assertEqual(row["mem_used_bytes"], 12 * 1024)

    def test_sample_records_absent_zram_without_losing_memory_counters(self) -> None:
        row = self.power_profile_sample(self.root / "missing.ini")
        self.assertEqual(row["zram"], {"state": "absent"})
        self.assertEqual(row["mem_used_bytes"], 12 * 1024)

    def test_default_filesystem_is_the_build_root_and_runs_no_cargo(self) -> None:
        from scripts.buildlog import filesystem
        from scripts.lib import build_folders

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            with patch.dict(os.environ, {}, clear=True), \
                 patch.object(build_folders, "build_root", return_value=root), \
                 patch.object(subprocess, "run", side_effect=AssertionError("a sample pass runs no cargo")), \
                 patch.object(filesystem, "filesystem_usage", return_value=filesystem.FilesystemUsage(20, 80, 100, "2:1")) as usage:
                result = sample.filesystem_reading()
            self.assertEqual(result["state"], "measured")
            usage.assert_called_once_with(str(root))

    def test_filesystem_reading_does_not_import_disk_or_sweep(self) -> None:
        command = (
            "import sys; from scripts.buildlog import sample; "
            "reading = sample.filesystem_reading(); "
            "assert reading['state'] == 'measured', reading; "
            "assert 'scripts.buildlog.disk' not in sys.modules, 'filesystem reading imported disk'; "
            "assert 'scripts.lint.sweep' not in sys.modules, 'filesystem reading imported sweep'"
        )
        result = subprocess.run(
            [str(CLI.parents[1] / "lib/py"), "-c", command],
            cwd=CLI.parents[2],
            env={**os.environ, "BUILDLOG_DIR": str(self.root), "BUILDLOG_TARGET_FILESYSTEM": str(self.root)},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_an_unreadable_build_root_reports_unavailable(self) -> None:
        from scripts.buildlog import filesystem
        from scripts.lib import build_folders

        with patch.dict(os.environ, {}, clear=True), \
             patch.object(build_folders, "build_root", side_effect=ValueError("roots.build: fixture")), \
             patch.object(filesystem, "filesystem_usage") as usage:
            self.assertEqual(sample.filesystem_reading(), {"state": "unavailable"})
        usage.assert_not_called()

    def test_pool_token_readings_use_read_only_commands_and_short_timeouts(self) -> None:
        with patch.object(subprocess, "run", side_effect=[
            subprocess.CompletedProcess(["stevie"], 0, "31\n", ""),
            subprocess.CompletedProcess(["stevie"], 0, "14\n", ""),
        ]) as run:
            self.assertEqual(sample.free_pool_tokens("/dev/steve"), {"state": "measured", "free_pool_tokens": 31})
            self.assertEqual(sample.free_pool_tokens("/dev/steve-ci"), {"state": "measured", "free_pool_tokens": 14})
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [["stevie", "-t"], ["stevie", "-s", "/dev/steve-ci", "-t"]])
        self.assertTrue(all(0 < call.kwargs["timeout"] <= 1 for call in run.call_args_list))

    def test_pool_failure_timeout_and_bad_output_are_unavailable(self) -> None:
        outcomes = [FileNotFoundError("missing stevie"), subprocess.TimeoutExpired("stevie", 0.5),
                    subprocess.CompletedProcess(["stevie"], 1, "0", "failed"),
                    subprocess.CompletedProcess(["stevie"], 0, "invalid", ""),
                    subprocess.CompletedProcess(["stevie"], 0, "-1", "")]
        for outcome in outcomes:
            with self.subTest(outcome=outcome), patch.object(subprocess, "run") as run:
                if isinstance(outcome, BaseException):
                    run.side_effect = outcome
                else:
                    run.return_value = outcome
                self.assertEqual(sample.free_pool_tokens("/dev/steve"), {"state": "unavailable"})

    def test_sample_shares_slice_capture_and_preserves_ci_when_builds_file_is_unreadable(self) -> None:
        from scripts.buildlog import cgroup_capture

        builds, ci = self.root / "builds.slice", self.root / "ci.slice"
        write_cgroup(builds, with_io=False)
        write_cgroup(ci)
        (builds / "memory.current").unlink()
        (builds / "memory.current").mkdir()
        with patch.object(cgroup_capture, "builds_path", return_value=builds), \
             patch.object(cgroup_capture, "ci_path", return_value=ci):
            row = self.power_profile_sample(self.root / "missing.ini")
        slices = cast(dict[str, Record], row["slices"])
        self.assertEqual(slices["builds"]["current_bytes"], "unavailable")
        self.assertEqual(slices["builds"]["io_stall_some_us"], "unavailable")
        self.assertEqual(slices["builds"]["io_stall_full_us"], "unavailable")
        self.assertEqual(slices["builds"]["cpu"], CPU)
        self.assertEqual(slices["builds"]["io"], {"state": "unavailable"})
        self.assertEqual(slices["ci"]["current_bytes"], 12 * GIB)
        self.assertEqual(row["jobserver"], {"builds": {"state": "measured", "free_pool_tokens": 7},
                                            "ci": {"state": "measured", "free_pool_tokens": 7}})

    def test_cli_sample_reads_each_slice_file_once(self) -> None:
        from scripts.buildlog import cgroup_capture

        builds, ci = self.root / "builds.slice", self.root / "ci.slice"
        write_cgroup(builds)
        write_cgroup(ci)
        reads: dict[Path, int] = {}
        original = Path.read_text

        def read(path: Path, *args: object, **kwargs: object) -> str:
            reads[path] = reads.get(path, 0) + 1
            return original(path, *args, **kwargs)  # pyright: ignore[reportArgumentType]

        with patch.object(cgroup_capture, "builds_path", return_value=builds), \
             patch.object(cgroup_capture, "ci_path", return_value=ci), patch.object(Path, "read_text", read):
            row = self.power_profile_sample(self.root / "missing.ini", via_cli=True)
        self.assertEqual(cast(dict[str, Record], row["slices"])["builds"]["current_bytes"], 12 * GIB)
        for group, scope in (("builds", builds), ("ci", ci)):
            reading = cast(dict[str, Record], row["slices"])[group]
            self.assertEqual(reading["io_stall_some_us"], 750_000)
            self.assertEqual(reading["io_stall_full_us"], 125_000)
            for name in ("memory.current", "memory.stat", "cpu.stat", "io.stat", "io.pressure"):
                self.assertEqual(reads.get(scope / name), 1, str(scope / name))

    def test_cpu_ticks_uses_aggregate_and_excludes_guest_fields(self) -> None:
        for guest_fields in ("", " 900 100"):
            with self.subTest(guest_fields=guest_fields):
                ticks = sample.parse_cpu_ticks("cpu0 9 9 9 9 9 9 9 9\ncpu 100 20 30 400 50 6 7 8" + guest_fields + "\n")
                self.assertEqual((ticks.idle, ticks.iowait, ticks.total), (400, 50, 621))
                self.assertEqual(tuple(ticks), (100, 20, 30, 400, 50, 6, 7, 8))

    def test_cpu_ticks_rejects_missing_short_and_malformed_aggregate(self) -> None:
        for text in ("cpu0 1 2 3 4 5 6 7 8\n", "cpu 1 2 3 4 5 6 7\n", "cpu 1 2 bad 4 5 6 7 8\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                _ = sample.parse_cpu_ticks(text)

    def test_sample_records_cpu_io_and_tick_counters(self) -> None:
        reads: dict[Path, int] = {}
        original_read = Path.read_text

        def read_text(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            reads[path] = reads.get(path, 0) + 1
            return original_read(path, encoding, errors)

        with patch.object(Path, "read_text", read_text):
            record = self.power_profile_sample(self.root / "missing.ini")
        for filename in ("cpu_pressure", "io_pressure", "stat"):
            self.assertEqual(reads[self.root / "proc" / filename], 1)
        self.assertEqual(
            [record[name] for name in ("cpu_stall_some_us", "cpu_stall_full_us", "io_stall_some_us", "io_stall_full_us",
                                       "cpu_idle_ticks", "cpu_iowait_ticks", "cpu_total_ticks")],
            [12_000_000, 3_000_000, 4_000_000, 1_000_000, 400, 50, 621],
        )

    def test_cpu_pressure_without_full_keeps_some_and_other_readings(self) -> None:
        _ = (self.root / "proc/cpu_pressure").write_text("some total=1234567\n")
        record = self.power_profile_sample(self.root / "missing.ini")
        self.assertEqual(record["cpu_stall_some_us"], 1_234_567)
        self.assertIsNone(record["cpu_stall_full_us"])
        self.assertEqual(record["io_stall_full_us"], 1_000_000)
        self.assertEqual(record["cpu_total_ticks"], 621)

    def test_missing_optional_reading_only_nulls_its_own_counters(self) -> None:
        groups = {
            "cpu_pressure": ("cpu_stall_some_us", "cpu_stall_full_us"),
            "io_pressure": ("io_stall_some_us", "io_stall_full_us"),
            "stat": ("cpu_idle_ticks", "cpu_iowait_ticks", "cpu_total_ticks"),
        }
        for filename, fields in groups.items():
            with self.subTest(reading=filename):
                path = self.root / "proc" / filename
                original = path.read_text()
                path.unlink()
                try:
                    record = self.power_profile_sample(self.root / "missing.ini")
                    for field in fields:
                        self.assertIsNone(record[field])
                    for other_file, other_fields in groups.items():
                        if other_file != filename:
                            for field in other_fields:
                                self.assertIsInstance(record[field], int)
                    self.assertEqual(record["stall_some_us"], 100)
                    self.assertEqual(record["mem_used_bytes"], 12 * 1024)
                finally:
                    for log in self.root.glob("*/samples-*.jsonl"):
                        log.unlink()
                    _ = path.write_text(original)

    def test_malformed_optional_readings_still_write_memory_sample(self) -> None:
        _ = (self.root / "proc/stat").write_text("cpu 1 2 bad 4 5 6 7 8\n")
        _ = (self.root / "proc/io_pressure").write_text("some total=bad\nfull total=bad\n")
        record = self.power_profile_sample(self.root / "missing.ini")
        for field in ("cpu_idle_ticks", "cpu_iowait_ticks", "cpu_total_ticks", "io_stall_some_us", "io_stall_full_us"):
            self.assertIsNone(record[field])
        self.assertEqual(record["cpu_stall_some_us"], 12_000_000)
        self.assertEqual(record["stall_full_us"], 20)

    def test_meminfo_fixture_gives_used_memory_and_swap_bytes(self) -> None:
        meminfo = (
            "MemTotal:       16384 kB\n"
            "MemFree:         1024 kB\n"
            "MemAvailable:    4096 kB\n"
            "SwapTotal:       8192 kB\n"
            "SwapFree:        1024 kB\n"
        )
        memory = sample.parse_meminfo(meminfo)
        self.assertIsInstance(memory, sample.MachineMemoryUse)
        self.assertEqual(memory.memory_bytes, 12_288 * 1024)
        self.assertEqual(memory.swap_bytes, 7_168 * 1024)

    def test_pressure_fixture_gives_some_and_full_microsecond_totals(self) -> None:
        pressure = (
            "some avg10=0.00 avg60=0.01 avg300=0.02 total=1234567\n"
            "full avg10=0.00 avg60=0.00 avg300=0.00 total=456789\n"
        )
        stalls = sample.parse_pressure(pressure)
        self.assertIsInstance(stalls, sample.StallTotals)
        self.assertEqual(stalls.some_us, 1_234_567)
        self.assertEqual(stalls.full_us, 456_789)

    def test_pressure_parser_can_leave_missing_scope_counters_unmeasured(self) -> None:
        pressure = "some avg10=0.00 total=1250000\nfull avg10=0.00 total=invalid\n"
        stalls = sample.parse_pressure(pressure, require_both=False)
        self.assertIsInstance(stalls, sample.PartialStallTotals)
        self.assertEqual(stalls.some_us, 1_250_000)
        self.assertIs(stalls.full_us, sample.Unmeasured.VALUE)
        with self.assertRaises(ValueError):
            _ = sample.parse_pressure(pressure)

    def test_boot_id_fixture_trims_newline_and_rejects_empty_text(self) -> None:
        boot_id = "d963a34a-50fa-48a8-8485-8b219c45fe02"
        self.assertEqual(sample.parse_boot_id(f"{boot_id}\n"), boot_id)
        with self.assertRaises(ValueError):
            _ = sample.parse_boot_id(" \n")

    def test_power_profile_state_reads_name_and_mtime_once(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        state = self.root / "state.ini"
        since = 1_792_031_396.125
        for name in ("performance", "balanced", "power-saver"):
            with self.subTest(profile=name):
                _ = state.write_text(f"[Other]\nProfile=ignored\n[State]\nProfile={name}\nCpuDriver=amd_pstate\n")
                os.utime(state, (since, since))
                with state.open() as handle:
                    descriptor = handle.fileno()
                    with patch.object(Path, "open", return_value=handle) as open_file, \
                         patch.object(os, "fstat", wraps=os.fstat) as stat_file, \
                         patch.object(handle, "read", wraps=handle.read) as read_file:
                        profile = sample.read_power_profile(state)
                self.assertEqual(profile, sample.PowerProfile(name, since))
                open_file.assert_called_once()
                stat_file.assert_called_once_with(descriptor)
                read_file.assert_called_once()

    def test_power_profile_path_replacement_keeps_open_file_profile_and_mtime(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        state = self.root / "state.ini"
        replacement = self.root / "replacement.ini"
        _ = state.write_text("[State]\nProfile=balanced\n")
        _ = replacement.write_text("[State]\nProfile=performance\n")
        since = 1_792_031_396.125
        replacement_since = since + 86400
        os.utime(state, (since, since))
        os.utime(replacement, (replacement_since, replacement_since))
        with state.open() as handle:
            descriptor = handle.fileno()
            # Replace the path after opening, before metadata or content is read.
            os.replace(replacement, state)
            with patch.object(Path, "open", return_value=handle) as open_file, \
                 patch.object(os, "fstat", wraps=os.fstat) as stat_file:
                profile = sample.read_power_profile(state)
        open_file.assert_called_once()
        stat_file.assert_called_once_with(descriptor)
        self.assertEqual(profile, sample.PowerProfile("balanced", since))
        self.assertEqual(state.read_text(), "[State]\nProfile=performance\n")
        self.assertEqual(os.stat(state).st_mtime, replacement_since)

    def test_power_profile_missing_file_is_unmeasured(self) -> None:
        self.assertIs(sample.read_power_profile(self.root / "missing.ini"), sample.Unmeasured.VALUE)

    def test_power_profile_without_state_or_value_is_unmeasured(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        state = self.root / "state.ini"
        for text in ("[Other]\nProfile=performance\n", "[State]\nCpuDriver=amd_pstate\n",
                     "[State]\nProfile=\n", "[State]\nProfile=   \n",
                     "[State]\nCpuDriver=amd_pstate\n[Other]\nProfile=performance\n"):
            with self.subTest(text=text):
                _ = state.write_text(text)
                self.assertIs(sample.read_power_profile(state), sample.Unmeasured.VALUE)

    def test_power_profile_unreadable_file_is_unmeasured(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        state = self.root / "state.ini"
        _ = state.write_text("[State]\nProfile=performance\n")
        with patch.object(Path, "open", side_effect=PermissionError("unreadable")):
            self.assertIs(sample.read_power_profile(state), sample.Unmeasured.VALUE)

    def power_profile_sample(self, state: Path, *, via_cli: bool = False) -> Record:
        proc = self.root / "proc"
        proc.mkdir(parents=True, exist_ok=True)
        _ = (proc / "meminfo").write_text("MemTotal: 16 kB\nMemAvailable: 4 kB\nSwapTotal: 8 kB\nSwapFree: 1 kB\n")
        _ = (proc / "pressure").write_text("some total=100\nfull total=20\n")
        (proc / "sys/kernel/random").mkdir(parents=True, exist_ok=True)
        _ = (proc / "sys/kernel/random/boot_id").write_text("test-boot\n")
        with patch.dict(os.environ, {"BUILDLOG_DIR": str(self.root),
                                  "BUILDLOG_BUILDS_CGROUP": str(self.root / "absent-builds"),
                                  "BUILDLOG_CI_CGROUP": str(self.root / "absent-ci")}), \
             patch.object(sample, "MEMINFO", proc / "meminfo"), \
             patch.object(sample, "PRESSURE", proc / "pressure"), \
             patch.object(sample, "BOOT_ID", proc / "sys/kernel/random/boot_id"), \
             patch.object(sample, "POWER_PROFILE_STATE", state), \
             patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(["stevie"], 0, "7\n", "")):
            if via_cli:
                with patch.object(store, "host_name", return_value="fixture-host"):
                    self.assertEqual(cli.main(["sample"]), 0)
            else:
                _ = sample.sample()
        lines = next(self.root.glob("*/samples-*.jsonl")).read_text().splitlines()
        self.assertEqual(len(lines), 1)
        row = cast(Record, json.loads(lines[0]))
        return row

    def test_sample_writes_power_profile_and_utc_state_mtime(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        state = self.root / "state.ini"
        _ = state.write_text("[State]\nProfile=performance\n")
        since = 1_792_031_396.125
        os.utime(state, (since, since))
        record = self.power_profile_sample(state)
        self.assertEqual(record["kind"], "sample")
        self.assertEqual(record["power_profile"], "performance")
        self.assertEqual(record["power_profile_since"], store.utc_iso(since))

    def test_sample_without_power_profile_still_writes_null_fields(self) -> None:
        record = self.power_profile_sample(self.root / "missing.ini")
        self.assertEqual(record["kind"], "sample")
        self.assertIsNone(record["power_profile"])
        self.assertIsNone(record["power_profile_since"])

    def test_slice_anon_reads_fixture_and_marks_missing_slice_unmeasured(self) -> None:
        builds = self.root / "builds.slice"
        builds.mkdir(parents=True)
        _ = (builds / "memory.stat").write_text("file 99\nanon 123456\n")
        self.assertEqual(sample.anon_bytes(builds), 123456)
        self.assertIs(sample.anon_bytes(self.root / "missing.slice"), sample.Unmeasured.VALUE)

    def test_sample_on_a_host_without_proc_prints_one_line_and_exits_nonzero(self) -> None:
        missing = self.root / "no-proc" / "meminfo"
        command = (
            "import sys; from pathlib import Path; "
            "from scripts.buildlog import sample, cli; "
            "sample.MEMINFO = Path(sys.argv[1]); sys.exit(cli.main(['sample']))"
        )
        result = subprocess.run(
            [str(CLI.parents[1] / "lib/py"), "-c", command, str(missing)],
            env={**os.environ, "BUILDLOG_DIR": str(self.root)},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.splitlines(), ["buildlog sample is Linux only (requires /proc)."])
        self.assertEqual(list(self.root.rglob("*.jsonl")), [])

    def test_cli_sample_appends_one_row_with_zram_under_buildlog_dir(self) -> None:
        proc = self.root / "proc"
        proc.mkdir(parents=True, exist_ok=True)
        _ = (proc / "meminfo").write_text("MemTotal: 16384 kB\nMemAvailable: 4096 kB\nSwapTotal: 8192 kB\nSwapFree: 1024 kB\n")
        _ = (proc / "pressure").write_text("some total=100\nfull total=20\n")
        (proc / "sys/kernel/random").mkdir(parents=True, exist_ok=True)
        _ = (proc / "sys/kernel/random/boot_id").write_text("d963a34a-50fa-48a8-8485-8b219c45fe02\n")
        builds = self.root / "builds.slice"
        ci = self.root / "ci.slice"
        builds.mkdir(parents=True)
        ci.mkdir()
        _ = (builds / "memory.stat").write_text("anon 123456\n")
        _ = (ci / "memory.stat").write_text("anon 654321\n")
        for cgroup in (builds, ci):
            for name, value in (
                ("memory.events", "high 0\nmax 0\noom_kill 0\n"),
                ("memory.peak", "123456\n"),
                ("memory.swap.peak", "0\n"),
                ("memory.high", "max\n"),
                ("memory.max", "max\n"),
                ("memory.swap.max", "max\n"),
                ("memory.pressure", "some total=2500000\nfull total=100000\n"),
            ):
                _ = (cgroup / name).write_text(value)
        zram = self.root / "zram0"
        write_zram(zram)
        environment = {**os.environ, "BUILDLOG_DIR": str(self.root), "BUILDLOG_BUILDS_CGROUP": str(builds),
                       "BUILDLOG_CI_CGROUP": str(ci), "BUILDLOG_ZRAM": str(zram)}
        command = (
            "import sys; from pathlib import Path; "
            "from scripts.buildlog import sample, cli; proc = Path(sys.argv[1]); "
            "sample.MEMINFO = proc / 'meminfo'; sample.PRESSURE = proc / 'pressure'; "
            "sample.BOOT_ID = proc / 'sys/kernel/random/boot_id'; "
            "from unittest.mock import patch; from contextlib import ExitStack; "
            "stack = ExitStack(); "
            "from scripts.lib.cargo_output_test_support import fake_cargo_output_roots; "
            "stack.enter_context(fake_cargo_output_roots()); "
            "stack.enter_context(patch.object(sample, 'CPU_PRESSURE', proc / 'cpu_pressure')); "
            "stack.enter_context(patch.object(sample, 'IO_PRESSURE', proc / 'io_pressure')); "
            "stack.enter_context(patch.object(sample, 'STAT', proc / 'stat')); "
            "stack.enter_context(patch.object(sample, 'POWER_PROFILE_STATE', proc / 'absent-profile')); "
            "from scripts.buildlog import ci, machine_facts; "
            "stack.enter_context(patch.object(ci, 'check_runner_losses')); "
            "stack.enter_context(patch.object(machine_facts, 'sample_once')); "
            "sys.exit(cli.main(['sample']))"
        )
        result = subprocess.run(
            [str(CLI.parents[1] / "lib/py"), "-c", command, str(proc)],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        files = list(self.root.glob("*/*.jsonl"))
        host = socket.gethostname().split(".")[0]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].parent.name, host)
        self.assertRegex(files[0].name, r"^samples-\d{4}-\d{2}\.jsonl$")
        lines = files[0].read_text().splitlines()
        self.assertEqual(len(lines), 1)
        record = cast(Record, json.loads(lines[0]))
        self.assertEqual(record["kind"], "sample")
        self.assertEqual(record["host"], host)
        self.assertRegex(str(record["at"]), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
        self.assertEqual(files[0].name, "samples-" + str(record["at"])[:7] + ".jsonl")
        self.assertTrue(datetime.fromisoformat(str(record["at"])))
        self.assertTrue(re.fullmatch(r"[0-9a-f-]{36}", str(record["boot_id"])))
        self.assertEqual(record["builds_anon_bytes"], 123456)
        self.assertEqual(record["ci_anon_bytes"], 654321)
        for field in ("mem_used_bytes", "swap_used_bytes", "stall_some_us", "stall_full_us"):
            self.assertIsInstance(record[field], int)
            self.assertGreaterEqual(cast(int, record[field]), 0)
        self.assertFalse(index.index_path_in(self.root).exists())
        self.assertEqual(record["zram"], ZRAM_READING)
        self.assertEqual(set(record), {
            "kind", "host", "at", "boot_id", "slices", "filesystem", "jobserver", "zram",
            "mem_used_bytes", "swap_used_bytes", "builds_anon_bytes", "sccache_in_service", "ci_anon_bytes",
            "stall_some_us", "stall_full_us", "cpu_stall_some_us", "cpu_stall_full_us",
            "io_stall_some_us", "io_stall_full_us", "cpu_idle_ticks", "cpu_iowait_ticks", "cpu_total_ticks",
            "power_profile", "power_profile_since",
        })
        slices = cast(dict[str, Record], record["slices"])
        self.assertEqual(slices["ci"]["stall_some_us"], 2_500_000)

if __name__ == "__main__":
    _ = unittest.main()
