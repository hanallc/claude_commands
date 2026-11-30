"""Check memory stop notices with a private journal and sender."""

from __future__ import annotations

from contextlib import redirect_stderr
from datetime import UTC, datetime
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import override
import unittest
from unittest import mock

from scripts.build_queue import admission_records as records, admission_service, head_stall, queue_snapshot
from scripts.build_queue.queue_fixture import fixture_reservation
from scripts.build_queue.loan_starts import last_kill
from scripts.buildlog import cli, machine_facts, machine_watch, memory, sample, store
from scripts.buildlog.test_index import use_test_log
from scripts.lint.memory_test_support import admission_policy_fixture, config_environment
from scripts.message.session_send_test_support import forbid_real_sender


def setUpModule() -> None:
    forbid_real_sender()


use_test_log()


START = 1_800_000_000
BOOT = "0123456789abcdef0123456789abcdef"
EARLY = 'sending SIGKILL to process 123 uid 1000 "rustc": memory low'
GLOBAL = "oom-kill:constraint=CONSTRAINT_NONE,global_oom,task_memcg=/builds.slice/run.scope,task=cargo,pid=234,uid=1000"
QUEUE_CGROUP = "/user.slice/user-1000.slice/user@1000.service/builds.slice"


class MemoryStopTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.cursor: Path = Path()
        self.at: int = START
        self.journal: list[dict[str, str]] = []
        self.sent: list[tuple[str, str, str]] = []
        self.attempts: list[tuple[str, str]] = []
        self.accepted: set[str] = set()
        self.refuse: set[str] = set()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cursor = self.root / "memory-stop.cursor"
        self.enterContext(mock.patch.dict(os.environ, {**config_environment(self.root / "config"), "USER_ZONE": "UTC",
                                                       "BUILDLOG_BUILDS_CGROUP": f"/sys/fs/cgroup{QUEUE_CGROUP}"}))
        _ = self.enterContext(mock.patch.object(store, "root", return_value=self.root))
        _ = self.enterContext(mock.patch.object(store, "host_name", return_value="natedev"))
        _ = self.enterContext(mock.patch.object(sample, "sample", side_effect=self.take_sample))
        _ = self.enterContext(mock.patch.object(machine_watch, "watch_once"))
        _ = self.enterContext(mock.patch.object(head_stall, "watch_once"))
        _ = self.enterContext(mock.patch.object(machine_facts, "sample_once"))
        _ = self.enterContext(mock.patch.object(subprocess, "run", side_effect=self.run_command))
        _ = self.enterContext(mock.patch.object(admission_service, "run_admission_sender", side_effect=self.run_sender))
        self.add_journal("old", START - 1, "An earlier journal entry.")

    def run_command(self, command: list[str], *, input: str = "", **_options: object) -> subprocess.CompletedProcess[str]:
        if command[0] == "journalctl":
            until = next(word.removeprefix("--until=@") for word in command if word.startswith("--until=@"))
            rows = [row for row in self.journal if int(row["__REALTIME_TIMESTAMP"]) <= float(until) * 1_000_000]
            if "--lines=1" in command:
                rows = rows[-1:]
            else:
                cursor = next(word.removeprefix("--cursor=") for word in command if word.startswith("--cursor="))
                index = next(index for index, row in enumerate(rows) if row["__CURSOR"] == cursor)
                rows = rows[index:]
            return subprocess.CompletedProcess(command, 0, "".join(json.dumps(row) + "\n" for row in rows), "")
        self.assertEqual(Path(command[1]).name, "send.py")
        self.assertIn("--once-per-key", command)
        recipient = command[command.index("--to") + 1]
        key = command[command.index("--key") + 1]
        self.attempts.append((recipient, key))
        if recipient in self.refuse:
            return subprocess.CompletedProcess(command, 3, "", "Fixture send failed.")
        if key in self.accepted:
            return subprocess.CompletedProcess(command, 0, "SKIPPED: The key was accepted.\n", "")
        self.accepted.add(key)
        self.sent.append((recipient, key, input))
        return subprocess.CompletedProcess(command, 0, "SENT: Fixture delivery.\n", "")

    def run_sender(self, command: list[str], *, message: str, **_options: object) -> subprocess.CompletedProcess[str]:
        return self.run_command(command, input=message)

    def add_journal(self, cursor: str, at: int, message: str, *, early: bool = False, kernel: bool = False) -> None:
        row = {"__CURSOR": cursor, "_BOOT_ID": BOOT, "__REALTIME_TIMESTAMP": str(at * 1_000_000),
               "MESSAGE": message, "_TRANSPORT": "kernel" if kernel else "stdout"}
        if early:
            row["_SYSTEMD_UNIT"] = "earlyoom.service"
        self.journal.append(row)

    def check_sample(self) -> None:
        self.assertEqual(cli.main(["sample"]), 0)

    def take_sample(self) -> sample.SampleTaken:
        store.append_line(store.sample_file("natedev", self.at), {"kind": "sample", "at": store.utc_iso(self.at)})
        return sample.SampleTaken(self.at, "natedev")

    def start(self) -> None:
        _ = self.cursor.write_text("old\n", encoding="utf-8")
        self.at = START + 60

    def assert_notice(self, detail: str, *, cursor: str = "stop") -> None:
        self.assertEqual(sorted(recipient for recipient, _, _ in self.sent), ["bob", "builds"])
        for _, key, message in self.sent:
            self.assertIn(f"natedev:{BOOT}:{cursor}", key)
            self.assertIn(detail, message)

    def queue_end(self, at: int, *, step: str = "nextest") -> None:
        directory = self.root / "admission"
        directory.mkdir(exist_ok=True)
        row = {"kind": "ended", "outcome": "killed", "at": at, "ended_at": at,
               "reservation_id": "reservation-17", "step": step, "folder": "/build/fixture-test", "pid": 77}
        _ = (directory / "queue_times.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    def queue_reading(self, at: int, *, empty: bool = False) -> None:
        directory = self.root / "admission"
        directory.mkdir(exist_ok=True)
        running = records.RunningStep("id", "worker", "check", "/build/fixture-check", 10 * records.GIB,
                                      records.MeasuredMemory(records.GIB, observed_peak=4 * records.GIB), pid=55)
        reservation = fixture_reservation(55, running.promise, step=running.step, folder=running.folder)
        inputs = records.QueueInputs([], () if empty else (running,), () if empty else (reservation,),
                                    records.HostMemory(25 * records.GIB, 60 * records.GIB),
                                    records.NoPressureHold(), records.ReadyToStart(), at)
        queue_snapshot.write_queue_snapshot(directory, inputs, admission_policy_fixture())

    def test_earlyoom_kill_sends_one_notice_to_each_recipient(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, EARLY, early=True)
        self.check_sample()
        self.assert_notice("earlyoom killed rustc (pid 123)")
        self.assertIn("2027-01-15T08:00:10", self.sent[0][2])

    def test_kernel_global_oom_sends_a_notice(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.check_sample()
        self.assert_notice("Kernel global OOM killed cargo (pid 234)")

    def test_a_kill_in_another_cgroup_sends_nothing(self) -> None:
        self.start()
        self.add_journal("stop", START + 10,
                         f"oom-kill:constraint=CONSTRAINT_MEMCG,oom_memcg={QUEUE_CGROUP}/child.scope,task=rustc,pid=123",
                         kernel=True)
        self.check_sample()
        self.assertEqual(self.attempts, [])
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_a_kill_in_another_users_builds_slice_sends_nothing(self) -> None:
        self.start()
        other_cgroup = "/user.slice/user-1001.slice/user@1001.service/builds.slice"
        self.add_journal("stop", START + 10,
                         f"oom-kill:constraint=CONSTRAINT_MEMCG,oom_memcg={other_cgroup},task=rustc,pid=123",
                         kernel=True)
        self.check_sample()
        self.assertEqual(self.attempts, [])
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_a_builds_slice_memory_max_kill_sends_a_notice(self) -> None:
        self.start()
        self.add_journal("stop", START + 10,
                         f"oom-kill:constraint=CONSTRAINT_MEMCG,oom_memcg={QUEUE_CGROUP},task=rustc,pid=123",
                         kernel=True)
        self.check_sample()
        self.assert_notice("builds.slice MemoryMax killed rustc (pid 123)")

    def test_a_queue_status_137_without_a_journal_kill_sends_nothing(self) -> None:
        self.start()
        self.queue_end(START + 10)
        self.add_journal("next", START + 20, "A later journal entry.")
        self.check_sample()
        self.assertEqual(self.attempts, [])
        self.assertEqual(self.cursor.read_text().strip(), "next")

    def test_a_queue_kill_joins_the_journal_notice_in_the_pass_window(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, EARLY, early=True)
        self.queue_end(START + 11)
        self.check_sample()
        self.assert_notice("nextest in fixture-test")
        self.assertIn("Queue steps that ended as killed in this sample window", self.sent[0][2])

    def test_a_queue_kill_in_an_earlier_sample_window_does_not_join(self) -> None:
        self.start()
        self.queue_end(START + 10)
        self.check_sample()
        self.at += 60
        self.add_journal("stop", START + 75, EARLY, early=True)
        self.check_sample()
        self.assert_notice("earlyoom killed rustc")
        self.assertNotIn("fixture-test", self.sent[0][2])

    def test_manual_and_hourly_readings_do_not_split_a_sample_window(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, EARLY, early=True)
        for at, kind in ((START + 11, "memory_snapshot"), (START + 12, "sccache_sample")):
            store.append_line(store.sample_file("natedev", at), {"kind": kind, "at": store.utc_iso(at)})
        self.queue_end(START + 13)
        self.check_sample()
        self.assert_notice("nextest in fixture-test")

    def test_a_late_manual_snapshot_does_not_hide_a_minute_boundary(self) -> None:
        self.start()
        self.queue_end(START + 10)
        self.check_sample()
        store.append_line(store.sample_file("natedev", self.at),
                          {"kind": "memory_snapshot", "at": store.utc_iso(START - 20)})
        self.at += 60
        self.add_journal("stop", START + 75, EARLY, early=True)
        self.check_sample()
        self.assert_notice("earlyoom killed rustc")
        self.assertNotIn("fixture-test", self.sent[0][2])

    def test_unreadable_sample_history_sends_the_notice_without_the_join(self) -> None:
        self.start()
        self.queue_end(START + 11)
        self.queue_reading(START + 9)
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        path = store.sample_file("natedev", self.at)
        path.mkdir(parents=True)
        with mock.patch.object(sample, "sample", return_value=sample.SampleTaken(self.at, "natedev")):
            self.check_sample()
        self.assert_notice("Sample history was not readable.")
        self.assert_notice("Kernel global OOM killed cargo")
        self.assert_notice("check in fixture-check")
        for _, _, message in self.sent:
            self.assertNotIn("fixture-test", message)
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_unreadable_queue_history_sends_the_notice_and_advances_the_cursor(self) -> None:
        self.start()
        self.queue_reading(START + 9)
        (self.root / "admission/queue_times.jsonl").mkdir()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.check_sample()
        self.assert_notice("Queue history was not readable.")
        self.assert_notice("Kernel global OOM killed cargo")
        for _, _, message in self.sent:
            self.assertNotIn("fixture-check", message)
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_the_first_pass_skips_old_events(self) -> None:
        self.add_journal("old-stop", START - 1, EARLY, early=True)
        self.check_sample()
        self.assertEqual(self.attempts, [])
        self.assertEqual(self.cursor.read_text().strip(), "old-stop")
        self.at += 60
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.check_sample()
        self.assert_notice("Kernel global OOM killed cargo")

    def test_a_journal_stop_without_queue_steps_still_sends(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.queue_reading(START + 9, empty=True)
        self.check_sample()
        self.assert_notice("No running queue steps.")

    def test_an_invalid_queue_snapshot_time_does_not_stop_the_notice(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.queue_reading(10**20)
        self.queue_end(START + 11)
        self.check_sample()
        self.assert_notice("Queue reading unavailable.")
        self.assert_notice("nextest in fixture-test")
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_a_journal_record_without_a_boot_id_does_not_hide_a_valid_stop(self) -> None:
        self.start()
        self.add_journal("no-boot", START + 10, EARLY, early=True)
        del self.journal[-1]["_BOOT_ID"]
        self.add_journal("stop", START + 11, GLOBAL, kernel=True)
        self.check_sample()
        self.assert_notice("Kernel global OOM killed cargo")
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_the_step_list_names_a_reading_before_the_stop(self) -> None:
        self.start()
        self.queue_reading(START + 9)
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.check_sample()
        self.assert_notice("last reading before the stop")
        self.assertIn("check in fixture-check (pid 55): promise 10.0 GiB, peak 4.0 GiB", self.sent[0][2])

    def test_the_step_list_names_a_reading_after_the_stop(self) -> None:
        self.start()
        self.queue_reading(START + 11)
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.check_sample()
        self.assert_notice("reading after the stop")

    def test_replaying_the_same_cursor_sends_each_key_once(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.check_sample()
        self.start()
        self.check_sample()
        self.assert_notice("Kernel global OOM killed cargo")
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_journal_timeout_keeps_the_cursor_after_the_other_sample_checks(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        _ = (self.root / "config/waits.conf").write_text("# whole: 1..\nsize.fast.seconds=6\n")
        errors = io.StringIO()

        def timed_journal(command: list[str], *, timeout: float | None = None,
                          **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(command[0], "journalctl")
            self.assertTrue(store.sample_file("natedev", self.at).is_file())
            machine.assert_called_once()
            stall.assert_called_once()
            facts.assert_called_once()
            self.assertEqual(timeout, 6)
            raise subprocess.TimeoutExpired(command, 6)

        with (
            mock.patch.object(machine_watch, "watch_once") as machine,
            mock.patch.object(head_stall, "watch_once") as stall,
            mock.patch.object(machine_facts, "sample_once") as facts,
            mock.patch.object(subprocess, "run", side_effect=timed_journal),
            redirect_stderr(errors),
        ):
            self.check_sample()

        self.assertEqual(self.attempts, [])
        self.assertEqual(self.cursor.read_text().strip(), "old")
        self.assertIn("Waited 6 seconds for the memory journal (waits.conf size.fast.seconds).", errors.getvalue())

    def test_sample_retries_the_same_cursor_after_a_journal_timeout(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        journal_starts: list[str] = []

        def timed_once(command: list[str], *, timeout: float | None = None, input: str = "",
                       **_options: object) -> subprocess.CompletedProcess[str]:
            if command[0] == "journalctl":
                journal_starts.append(command[1])
                if len(journal_starts) == 1 and timeout is not None:
                    raise subprocess.TimeoutExpired(command, timeout)
            return self.run_command(command, input=input)

        with mock.patch.object(subprocess, "run", side_effect=timed_once):
            self.check_sample()
            self.assertEqual(self.attempts, [])
            self.assertEqual(self.cursor.read_text().strip(), "old")
            self.at += 60
            self.check_sample()

        self.assertEqual(journal_starts, ["--cursor=old", "--cursor=old"])
        self.assert_notice("Kernel global OOM killed cargo")
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_unusable_journal_wait_keeps_the_cursor_and_skips_the_command(self) -> None:
        self.start()
        _ = (self.root / "config/waits.conf").write_text("# whole: 1..\nsize.short.seconds=30\n")
        errors = io.StringIO()

        def no_journal(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(command[0], "git")
            return subprocess.CompletedProcess(command, 128, "", "Fixture is outside a repository.")

        with mock.patch.object(subprocess, "run", side_effect=no_journal), redirect_stderr(errors):
            self.check_sample()

        self.assertEqual(self.attempts, [])
        self.assertEqual(self.cursor.read_text().strip(), "old")
        self.assertIn("buildlog sample: memory stop check failed:", errors.getvalue())
        self.assertIn("size.fast.seconds", errors.getvalue())

    def test_reports_keep_the_unavailable_result_for_a_journal_timeout(self) -> None:
        start = datetime.fromtimestamp(START, UTC)
        end = datetime.fromtimestamp(START + 60, UTC)
        errors = io.StringIO()

        with (
            mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("journalctl", 8)),
            redirect_stderr(errors),
        ):
            self.assertIs(memory.earlyoom_kills(start, end), memory.JournalUnavailable.VALUE)
            self.assertIs(memory.kernel_oom_kills(start, end), memory.JournalUnavailable.VALUE)
            with self.assertRaisesRegex(ValueError, "OOM journals unavailable"):
                _ = last_kill()

        self.assertEqual(errors.getvalue(), "")

    def test_a_failed_send_retries_the_same_key_on_the_next_pass(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.refuse.add("builds")
        self.check_sample()
        self.assertEqual(self.cursor.read_text().strip(), "old")
        self.assertEqual([recipient for recipient, _, _ in self.sent], ["bob"])
        attempts = set(self.attempts)
        self.refuse.clear()
        self.at += 60
        self.check_sample()
        self.assert_notice("Kernel global OOM killed cargo")
        self.assertEqual(set(self.attempts), attempts)
        self.assertEqual(sum(recipient == "builds" for recipient, _ in self.attempts), 2)
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_a_retry_labels_a_newer_snapshot_by_its_time(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.queue_reading(START + 11)
        self.refuse.add("builds")
        self.check_sample()
        self.assertEqual([recipient for recipient, _, _ in self.sent], ["bob"])
        self.assertIn(store.utc_iso(START + 11), self.sent[0][2])

        self.queue_reading(START + 70, empty=True)
        self.refuse.clear()
        self.at += 60
        self.check_sample()
        self.assert_notice("reading after the stop")
        self.assertIn(store.utc_iso(START + 70), self.sent[1][2])
        self.assertIn("No running queue steps.", self.sent[1][2])
        self.assertNotIn("first reading after the stop", self.sent[1][2])
