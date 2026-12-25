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

from scripts.build_queue import admission_alerts
from scripts.build_queue import head_stall
from scripts.build_queue.loan_starts import last_kill
from scripts.buildlog import ci, cli, machine_facts, machine_watch, memory, memory_stop, sample, store
from scripts.herdr import herdr
from scripts.lib import journal_files
from scripts.lib.agent_scope import agents_slice
from scripts.lib.python_startup import runtime_test_proof
from scripts.production import duty_alert, staff
from scripts.buildlog.test_index import use_test_log
from scripts.lint.memory_test_support import config_environment
from scripts.message.session_send_test_support import forbid_real_sender
from scripts.production.staff_test_support import duty_holder_fixture

HOLDER = duty_holder_fixture(staff.Duty.MACHINE_OUTAGE_ALERTS)
ADDRESS = f"staff:{HOLDER.id}"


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
        self.archived: set[str] = set()
        self.user_entries: set[str] = set()
        self.journal_reads: list[list[str]] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cursor = self.root / "memory-stop.cursor"
        self.enterContext(mock.patch.dict(os.environ, {**config_environment(self.root / "config"), "USER_ZONE": "UTC",
                                                       "BUILDLOG_BUILDS_CGROUP": f"/sys/fs/cgroup{QUEUE_CGROUP}"}))
        _ = self.enterContext(mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((HOLDER,))))
        _ = self.enterContext(mock.patch.object(store, "root", return_value=self.root))
        _ = self.enterContext(mock.patch.object(store, "host_name", return_value="natedev"))
        _ = self.enterContext(mock.patch.object(sample, "sample", side_effect=self.take_sample))
        _ = self.enterContext(mock.patch.object(machine_watch, "watch_once"))
        _ = self.enterContext(mock.patch.object(head_stall, "watch_once"))
        _ = self.enterContext(mock.patch.object(machine_facts, "sample_once"))
        _ = self.enterContext(mock.patch.object(ci, "check_runner_losses"))
        _ = self.enterContext(mock.patch.object(subprocess, "run", side_effect=self.run_command))
        _ = self.enterContext(mock.patch.object(admission_alerts, "run_admission_sender", side_effect=self.run_sender))
        _ = self.enterContext(mock.patch.object(journal_files, "MACHINE_ID", self.root / "machine-id"))
        _ = self.enterContext(mock.patch.object(journal_files, "JOURNAL_ROOTS", (self.root / "journal",)))
        self.add_journal("old", START - 1, "An earlier journal entry.")

    def run_command(self, command: list[str], *, input: str = "", **_options: object) -> subprocess.CompletedProcess[str]:
        if command[0] == "journalctl":
            until = next(word.removeprefix("--until=@") for word in command if word.startswith("--until=@"))
            self.journal_reads.append(command)
            rows = [row for row in self.journal if int(row["__REALTIME_TIMESTAMP"]) <= float(until) * 1_000_000]
            if any(word.startswith("--file=") for word in command):
                rows = [row for row in rows if row["__CURSOR"] not in self.archived]
            if any(word.startswith("--file=") for word in command) or "--system" in command:
                rows = [row for row in rows if row["__CURSOR"] not in self.user_entries]
            if "--lines=1" in command:
                rows = rows[-1:]
            else:
                cursor = next(word.removeprefix("--cursor=") for word in command if word.startswith("--cursor="))
                index = next((index for index, row in enumerate(rows) if row["__CURSOR"] == cursor), 0)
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

    def open_journal(self) -> Path:
        _ = (self.root / "machine-id").write_text("fixture-machine\n", encoding="utf-8")
        path = self.root / "journal/fixture-machine/system.journal"
        path.parent.mkdir(parents=True)
        path.touch()
        (path.parent / "system@1.journal").touch()
        return path

    def check_sample(self) -> None:
        self.assertEqual(cli.main(["sample"]), 0)

    def take_sample(self) -> sample.SampleTaken:
        store.append_line(store.sample_file("natedev", self.at), {"kind": "sample", "at": store.utc_iso(self.at)})
        return sample.SampleTaken(self.at, "natedev")

    def start(self) -> None:
        _ = self.cursor.write_text("old\n", encoding="utf-8")
        self.at = START + 60

    def assert_notice(self, detail: str, *, cursor: str = "stop") -> None:
        self.assertEqual(sorted(recipient for recipient, _, _ in self.sent), [ADDRESS])
        for _, key, message in self.sent:
            self.assertIn(f"natedev:{BOOT}:{cursor}", key)
            self.assertIn(detail, message)

    def queue_row(self, row: dict[str, object]) -> None:
        directory = self.root / "admission"
        directory.mkdir(exist_ok=True)
        with (directory / "queue_times.jsonl").open("a", encoding="utf-8") as handle:
            _ = handle.write(json.dumps(row) + "\n")

    def queue_end(self, at: int, *, step: str = "nextest", outcome: str = "killed",
                  reservation: str = "reservation-17", peak: int | None = None) -> None:
        row: dict[str, object] = {"kind": "ended", "outcome": outcome, "at": at, "ended_at": at,
                                  "reservation_id": reservation, "step": step, "folder": "/build/fixture-test", "pid": 77}
        if peak is not None:
            row["peak"] = {"kind": "PeakSampled", "bytes": peak}
        self.queue_row(row)

    def queue_admit(self, at: int) -> None:
        self.queue_row({"kind": "admitted", "at": at, "admitted_at": at, "reservation_id": "reservation-55",
                        "step": "check", "folder": "/build/fixture-check", "pid": 55, "need": 10 * memory.GIB})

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

    def pane_kill(self) -> Path:
        scope = f"/user.slice/user-1000.slice/user@1000.service/app.slice/{agents_slice()}/run-p77.scope"
        self.add_journal("stop", START + 10,
                         f"oom-kill:constraint=CONSTRAINT_MEMCG,oom_memcg={scope},task_memcg={scope},task=rustc,pid=123",
                         kernel=True)
        return Path(f"/sys/fs/cgroup{scope}")

    def test_a_pane_limit_kill_tells_the_pane_owner(self) -> None:
        self.start()
        scope = self.pane_kill()
        owner = self.enterContext(mock.patch.object(memory_stop, "pane_owner", return_value="session:fixture-session"))
        self.check_sample()
        owner.assert_called_once_with(scope)
        self.assertEqual([recipient for recipient, _, _ in self.sent], ["session:fixture-session"])
        message = self.sent[0][2]
        self.assertIn("The agent pane limit", message)
        self.assertIn("stopped rustc (pid 123) in run-p77.scope", message)
        self.assertIn("Reason: the processes in this pane used more memory than the limit.", message)

    def test_a_pane_limit_kill_with_no_session_goes_to_the_unrouted_duty(self) -> None:
        self.start()
        _ = self.pane_kill()
        _ = self.enterContext(mock.patch.object(memory_stop, "pane_owner", return_value=""))
        duty = self.enterContext(mock.patch.object(duty_alert, "recipient",
                                                   return_value=duty_alert.Recipient(staff.StaffId("fixture-holder"))))
        self.check_sample()
        duty.assert_called_once_with(staff.Duty.UNROUTED_ALERTS)
        self.assertEqual([recipient for recipient, _, _ in self.sent], [duty_alert.Recipient(staff.StaffId("fixture-holder")).address])
        self.assertIn("No agent session is left in the pane.", self.sent[0][2])

    def direct_test_kill(self, agent: str, *, cursor: str = "stop", victim: str = ",task=python3,pid=12345") -> None:
        unit = runtime_test_proof.direct_test_scope("0" * 32, agent)
        scope = f"/user.slice/user-1000.slice/user@1000.service/app.slice/{agents_slice()}/{unit}"
        self.add_journal(cursor, START + 10,
                         f"oom-kill:constraint=CONSTRAINT_MEMCG,oom_memcg={scope},task_memcg={scope}{victim}", kernel=True)

    def test_a_direct_test_stop_sends_its_agent_one_message(self) -> None:
        _ = (self.root / "config/test_times.conf").write_text("# whole: 1..\ndirect_test.memory_limit_mib=2048\n")
        self.start()
        self.direct_test_kill(f"session:{HOLDER.current_session}")
        self.direct_test_kill(f"session:{HOLDER.current_session}", cursor="second", victim=",task=chrome,pid=12346")
        with mock.patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (1,))):
            self.check_sample()
        self.assertEqual([(recipient, message) for recipient, _, message in self.sent], [
            (f"session:{HOLDER.current_session}",
             f"Memory stop on natedev at {store.utc_iso(START + 10)}.\n"
             + f"The system stopped a direct test of {HOLDER.name}. The test used more memory than its limit of 2 GiB.\n"
             + "Stopped program: python3 (pid 12345).\n"
             + "Run this test through the build queue. It gets more memory there.")])
        self.assertEqual(self.cursor.read_text().strip(), "second")

    def test_a_direct_test_stop_without_a_running_agent_goes_to_the_unrouted_duty(self) -> None:
        for agent, name in (("", "an unknown agent"), (f"session:{HOLDER.current_session}", HOLDER.name)):
            with (self.subTest(agent=agent),
                  mock.patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                  mock.patch.object(duty_alert, "recipient", return_value=duty_alert.Recipient(HOLDER.id)) as duty):
                self.sent.clear()
                self.journal[1:] = []
                self.start()
                self.direct_test_kill(agent, victim="")
                self.check_sample()
                duty.assert_called_once_with(staff.Duty.UNROUTED_ALERTS)
                self.assertEqual([recipient for recipient, _, _ in self.sent], [ADDRESS])
                self.assertIn(f"a direct test of {name}.", self.sent[0][2])
                self.assertIn("Stopped program: not known.", self.sent[0][2])

    def write_pane_limits(self, maximum: str, swap: str) -> Path:
        scope = self.root / "run-p77.scope"
        scope.mkdir()
        _ = (scope / "memory.max").write_text(f"{maximum}\n")
        _ = (scope / "memory.swap.max").write_text(f"{swap}\n")
        return scope

    def assert_pane_limit_notice(self, scope: Path, expected: str) -> None:
        entry = memory.JournalEntry(datetime.fromtimestamp(START + 10, UTC), None, BOOT, "stop", "", "kernel")
        stop = memory_stop.MemoryStop(entry, "Agent pane limit", "rustc", 123, scope)
        with mock.patch.object(duty_alert, "recipient",
                               return_value=duty_alert.Recipient(HOLDER.id)):
            self.assertTrue(memory_stop.send_pane_stop("natedev", stop, scope))
        self.assert_notice(f"The agent pane limit ({expected}) stopped rustc (pid 123) in run-p77.scope.")

    def test_pane_alert_reads_the_scope_memory_and_zero_swap_limits(self) -> None:
        scope = self.write_pane_limits(str(64 * 2**20), "0")
        self.assert_pane_limit_notice(scope, "64 MiB plus 0 MiB swap")

    def test_pane_alert_formats_fractional_gib_and_mib_swap(self) -> None:
        scope = self.write_pane_limits(str(3 * memory.GIB // 2), str(256 * 2**20))
        self.assert_pane_limit_notice(scope, "1.5 GiB plus 256 MiB swap")

    def test_pane_alert_names_unlimited_memory_and_swap(self) -> None:
        scope = self.write_pane_limits("max", "max")
        self.assert_pane_limit_notice(scope, "no limit plus no swap limit")

    def test_pane_alert_sends_when_the_scope_is_gone(self) -> None:
        self.assert_pane_limit_notice(self.root / "run-p77.scope", "not known")

    def test_the_pane_owner_is_the_session_of_a_process_left_in_the_scope(self) -> None:
        scope, proc = self.root / "scope", self.root / "proc"
        scope.mkdir()
        _ = (scope / "cgroup.procs").write_text("5\n6\n7\n")
        for pid, environment in (("6", b"HOME=/h\0"), ("7", b"CLAUDE_CODE_SESSION_ID=abc\0HOME=/h\0")):
            (proc / pid).mkdir(parents=True)
            _ = (proc / pid / "environ").write_bytes(environment)
        self.assertEqual(memory_stop.pane_owner(scope, proc), "session:abc")
        _ = (proc / "6" / "environ").write_bytes(b"CODEX_THREAD_ID=t1\0")
        self.assertEqual(memory_stop.pane_owner(scope, proc), "codex:t1")
        self.assertEqual(memory_stop.pane_owner(self.root / "gone", proc), "")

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
        self.queue_admit(START + 9)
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
        (self.root / "admission/queue_times.jsonl").mkdir(parents=True)
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.check_sample()
        self.assert_notice("Queue history was not readable.")
        self.assert_notice("Kernel global OOM killed cargo")
        for _, _, message in self.sent:
            self.assertNotIn("fixture-check", message)
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_the_minute_read_opens_only_the_system_journal(self) -> None:
        path = self.open_journal()
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.check_sample()
        self.assertEqual([[word for word in read if word.startswith("--file=")] for read in self.journal_reads],
                         [[f"--file={path}"]])
        self.assert_notice("Kernel global OOM killed cargo")
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_an_unreadable_system_journal_is_not_named(self) -> None:
        # Group 9 s15, Dec 12: the gate box user cannot read the system journal, and journalctl --file fails on it.
        path = self.open_journal()
        path.chmod(0)
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.check_sample()
        self.assertEqual([any(word.startswith("--file=") for word in read) for read in self.journal_reads], [False])
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_a_cursor_in_an_archived_file_reads_all_files_once(self) -> None:
        _ = self.open_journal()
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.add_journal("later", START + 20, "A later journal entry.")
        self.archived = {"old", "stop"}
        self.check_sample()
        self.assertEqual([any(word.startswith("--file=") for word in read) for read in self.journal_reads], [True, False])
        self.assert_notice("Kernel global OOM killed cargo")
        self.assertEqual(self.cursor.read_text().strip(), "later")
        self.journal_reads = []
        self.at += 60
        self.check_sample()
        self.assertEqual([any(word.startswith("--file=") for word in read) for read in self.journal_reads], [True])

    def test_a_user_journal_entry_never_becomes_the_cursor(self) -> None:
        # List 2734, Dec 13: the read of all files saved a user journal cursor, so each pass read all files.
        _ = self.open_journal()
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.add_journal("user", START + 20, "A user service entry.")
        self.archived = {"old"}
        self.user_entries = {"user"}
        self.check_sample()
        self.assert_notice("Kernel global OOM killed cargo")
        self.assertEqual(self.cursor.read_text().strip(), "stop")
        self.journal_reads = []
        self.at += 60
        self.check_sample()
        self.assertEqual([any(word.startswith("--file=") for word in read) for read in self.journal_reads], [True])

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
        self.queue_admit(START + 5)
        self.queue_end(START + 8, outcome="succeeded", reservation="reservation-55")
        self.check_sample()
        self.assert_notice("No running queue steps.")

    def test_a_step_admitted_after_the_stop_is_not_named(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.queue_admit(START + 11)
        self.check_sample()
        self.assert_notice("No running queue steps.")

    def test_a_journal_record_without_a_boot_id_does_not_hide_a_valid_stop(self) -> None:
        self.start()
        self.add_journal("no-boot", START + 10, EARLY, early=True)
        del self.journal[-1]["_BOOT_ID"]
        self.add_journal("stop", START + 11, GLOBAL, kernel=True)
        self.check_sample()
        self.assert_notice("Kernel global OOM killed cargo")
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_the_step_list_names_a_step_running_at_the_stop(self) -> None:
        self.start()
        self.queue_admit(START + 9)
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.check_sample()
        self.assert_notice(f"Queue steps that ran at the stop ({store.utc_iso(START + 10)}).")
        self.assert_notice("- check in fixture-check (pid 55): need 10.0 GiB, peak not recorded")

    def test_a_step_that_ended_before_the_sample_is_named_with_its_end_peak(self) -> None:
        self.start()
        self.queue_admit(START + 5)
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.queue_end(START + 12, outcome="failed", reservation="reservation-55", peak=4 * memory.GIB)
        self.check_sample()
        self.assert_notice("- check in fixture-check (pid 55): need 10.0 GiB, peak 4.0 GiB")
        self.assertNotIn("ended as killed", self.sent[0][2])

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
        self.refuse.add(ADDRESS)
        self.check_sample()
        self.assertEqual(self.cursor.read_text().strip(), "old")
        self.assertEqual(self.sent, [])
        attempts = set(self.attempts)
        self.refuse.clear()
        self.at += 60
        self.check_sample()
        self.assert_notice("Kernel global OOM killed cargo")
        self.assertEqual(set(self.attempts), attempts)
        self.assertEqual(sum(recipient == ADDRESS for recipient, _ in self.attempts), 2)
        self.assertEqual(self.cursor.read_text().strip(), "stop")

    def test_a_retry_names_the_steps_that_ran_at_the_stop(self) -> None:
        self.start()
        self.add_journal("stop", START + 10, GLOBAL, kernel=True)
        self.queue_admit(START + 9)
        self.refuse.add(ADDRESS)
        self.check_sample()
        self.assertEqual(self.sent, [])

        self.queue_end(START + 30, outcome="failed", reservation="reservation-55", peak=4 * memory.GIB)
        self.refuse.clear()
        self.at += 60
        self.check_sample()
        self.assert_notice("- check in fixture-check (pid 55)")
        self.assertIn("peak 4.0 GiB", self.sent[0][2])
