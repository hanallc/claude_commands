"""Check the cutover commands with a private List and two simulated machines."""

from __future__ import annotations

import io
import json
import signal
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.lib import ssh_command
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission
from scripts.list_stop.admission import StopRecord, StopState
from scripts.production import cutover, list_records, list_settings, queue_order, test_the_list
from scripts.production.list_records import ItemState, ItemType, WorkStep
from scripts.production.list_settings import Model
from scripts.production.staff_rows_test_support import RUNNER
from scripts.production.test_the_list import MORTY
from scripts.review_links import go_check, list_page, page_frame, review_link

REVISION = "1" * 40
MOVED = "2" * 40
STARTED = "2026-12-22T11:00:00+00:00"


@dataclass
class TestPrograms:
    checkout: str = REVISION
    loaded: str = REVISION
    page_failure: bool = False
    restarts: list[Model] = field(default_factory=list)

    def restart(self) -> None:
        self.restarts.append(list_settings.read_model(list_records.folder(MORTY.id)))

    def facts(self) -> tuple[cutover.MachineFacts, ...]:
        return (cutover.MachineFacts("natedev", REVISION, REVISION, STARTED, ("editor 123",)),
                cutover.MachineFacts("mac", self.checkout, self.loaded, STARTED))

    def check_pages(self) -> str:
        if self.page_failure:
            raise OSError("The chart failed.")
        return ""


KILL_BEFORE_SWITCH = """
import os, signal, sys
from unittest.mock import patch
from scripts.list_stop import admission
from scripts.production.test_cutover import cutover, TestPrograms

write = admission.write
def interrupted(record: admission.StopRecord) -> None:
    if record.state is admission.StopState.SWITCHED:
        os.kill(os.getpid(), signal.SIGKILL)
    write(record)

with patch.object(admission, "write", interrupted):
    sys.exit(cutover.main(sys.argv[1:], programs=TestPrograms()))
"""


class CutoverTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()
        self.programs: TestPrograms = TestPrograms()
        self.path: Path = Path()
        self.original: bytes = b""
        self.model: Path = Path()
        self.report: Path = Path()
        self.arguments: list[str] = []

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        root = self.fixture.root
        _ = write_config_fixture(self.fixture.list_config.with_name("list_stop.conf"), (
            f"drain_limit_seconds=1\nwait_poll_seconds=0.02\nbackup_folder={root / 'backup'}\n"
            f"store.list={root / 'state'}\nonly.list=*/list/L*.md */list/.model.json\n"))
        item = self.fixture.add(changes={"state": ItemState.WORKING, "item_type": ItemType.BUG})
        self.fixture.notices.clear()
        self.path = list_records.item_store(MORTY.id).path(item.id)
        self.original = self.path.read_bytes()
        self.model = self.path.parent / list_settings.MODEL_FILE
        self.report = root / "report"
        self.arguments = ["run", "--revision", REVISION, "--report", str(self.report)]

    def command(self, *arguments: str, expected: int = 0) -> str:
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = cutover.main(arguments or self.arguments, programs=self.programs)
        self.assertEqual(result, expected, output.getvalue())
        return output.getvalue()

    def write_server_config(self) -> None:
        _ = write_config_fixture(self.fixture.list_config.with_name("list_copy.conf"), "server_start_seconds=90\n")
        _ = write_config_fixture(self.fixture.list_config.with_name("review_links.conf"), "page_request_timeout_seconds=15\nserver_port=8765\n")

    def check_original(self) -> None:
        self.assertFalse(admission.is_stopped())
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(self.model.exists())
        self.assertEqual(self.fixture.notices, [])

    def test_run_and_release(self) -> None:
        output = self.command()
        self.assertTrue(admission.is_stopped())
        self.assertEqual(list_settings.read_model(self.path.parent), Model.NEW)
        self.assertEqual(list_records.shown_step(list_records.load(MORTY.id, self.path.stem)), WorkStep.WRITING)
        plan = cast(list[dict[str, object]], json.loads((self.report / "plan.json").read_text()))
        change, = plan
        self.assertEqual(change["number"], int(self.path.stem[1:]))
        self.assertEqual(change["title"], "Deliver the page")
        self.assertEqual(change["reasons"], ["FIRST_STEP"])
        log = cast(dict[str, dict[str, list[object]]], change["fields"])["log"]
        self.assertEqual(log["new"][:-1], log["old"])
        self.assertIn(WorkStep.WRITING.value, str(log["new"][-1]).lower())
        report = (self.report / "report.md").read_text()
        self.assertIn(report.strip(), output)
        self.assertIn("## Items that lose Blocked\nNone.\n", report)
        for fact in (REVISION, STARTED, "editor 123", "mac", "natedev"):
            self.assertIn(fact, report)
        self.assertIn("did not end", self.command(expected=1))
        self.assertEqual((self.report / "report.md").read_text(), report)
        _ = self.command("release")
        self.assertFalse(admission.is_stopped())
        self.assertEqual(list_settings.read_model(self.path.parent), Model.NEW)
        self.assertEqual(self.programs.restarts, [Model.NEW])
        self.assertEqual(self.fixture.notices, [])

    def test_report_lists_items_that_lose_blocked(self) -> None:
        first = int(self.path.stem[1:])
        for number, title, after, step in (
            (374, "Publish both changes", (first,), ""),
            (422, "Check memory use", (first, 374), "Read the report.\nCheck the limit."),
        ):
            links = tuple(list_records.ItemDependency(before, list_records.AFTER_CONDITION) for before in after)
            _ = self.fixture.add(title, number=number, changes={
                "state": ItemState.QUEUED, "item_type": ItemType.BUG, "blocked_by": links,
                "marks": frozenset({list_records.ItemMark.BLOCKED}), "next_step": step,
            })
        _ = self.command()
        report = (self.report / "report.md").read_text()
        section = report.split("## Items that lose Blocked\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(section.splitlines(), [
            f"- Item 374 | Publish both changes | After: {first} | Next step: None.",
            f"- Item 422 | Check memory use | After: {first}, 374 | Next step: Read the report. Check the limit.",
        ])
        _ = self.command("release")

    def test_restore_after_switch(self) -> None:
        old = b'{"model":"old","extra":[1,2]}\n'
        _ = self.model.write_bytes(old)
        _ = self.command()
        output = self.command("restore")
        self.assertIn(STARTED, output)
        self.assertEqual(self.programs.restarts, [Model.NEW, Model.OLD])
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.model.read_bytes(), old)
        self.assertFalse(admission.is_stopped())

        _ = self.command()
        with patch.object(self.programs, "restart", side_effect=OSError("Restart failed.")):
            self.assertIn("Restart failed.", self.command("restore", expected=1))
        self.assertFalse(admission.is_stopped())
        retry = self.command("restore")
        self.assertIn("no data to give back", retry)
        self.assertIn(STARTED, retry)
        self.assertEqual(self.programs.restarts, [Model.NEW, Model.OLD, Model.NEW, Model.OLD])
        self.assertEqual(self.model.read_bytes(), old)

    def test_restart_reports_both_machine_failures(self) -> None:
        with (patch.object(cutover, "_command", side_effect=OSError("Service missing")),
              patch.object(cutover, "_mac", side_effect=RuntimeError("No connection")),
              self.assertRaises(RuntimeError) as failed):
            cutover.LivePrograms().restart()
        self.assertIn("Local restart failed. Service missing", str(failed.exception))
        self.assertIn("Mac restart failed. No connection", str(failed.exception))

    def test_a_failed_mac_restart_behind_an_ssh_exit_of_zero_is_a_failure(self) -> None:
        for output, reason in (("\nrc=113\n", "Mac command failed with exit code 113. No such service"),
                               ("", "The Mac gave no exit code. No such service"),
                               ("\nrc=x\n", "The Mac gave no exit code. No such service")):
            reply = subprocess.CompletedProcess(["ssh"], 0, output, "No such service\n")
            with (self.subTest(output=output), patch.object(cutover, "_command", return_value=""),
                  patch.object(ssh_command, "run_command", return_value=reply) as run,
                  self.assertRaises(RuntimeError) as failed):
                cutover.LivePrograms().restart()
            self.assertEqual(str(failed.exception), "Mac restart failed. " + reason)
            run.assert_called_once()
        reply = subprocess.CompletedProcess(["ssh"], 0, "\nrc=0\n", "")
        with (patch.object(cutover, "_command", return_value=""),
              patch.object(ssh_command, "run_command", return_value=reply)):
            cutover.LivePrograms().restart()

    def test_list_page_notice(self) -> None:
        notice = list_page.list_read_notice(["List rows", "A & B"]).encode()
        page = page_frame.STUDIO_PAGE_PATH
        for stays in (False, True):
            reads: list[str] = []

            def read(path: str) -> bytes:
                reads.append(path)
                return notice if path == page and (stays or len(reads) == 1) else b"<html>Ready</html>"

            with (self.subTest(stays=stays), patch.object(cutover, "_page", read),
                  patch.object(cutover, "_start_deadline", return_value=0 if stays else float("inf")),
                  patch.object(self.programs, "check_pages", cutover.LivePrograms().check_pages)):
                output = self.command()
                report = (self.report / "report.md").read_text()
                self.assertIn(report.strip(), output)
                self.assertEqual(reads, [page] * (1 if stays else 2) + [page + "?org-chart=1"])
                if stays:
                    self.assertIn("## List page notice\nUnavailable sources · List rows, A & B.", report)
                else:
                    self.assertNotIn("Unavailable sources", report)
                _ = self.command("restore")

    def test_page_reads_after_restart(self) -> None:
        self.write_server_config()
        studio = page_frame.STUDIO_PAGE_PATH
        chart = studio + "?org-chart=1"
        notice = list_page.list_read_notice(["List rows"]).encode()
        good = Mock(status=200, read=lambda: b"<html>Ready</html>")
        partial = Mock(status=200, read=lambda: notice)
        busy = Mock(status=503, read=lambda: b"Starting")
        failed = Mock(status=500, read=lambda: b"Failed")
        empty = Mock(status=200, read=lambda: b"")
        late = TimeoutError("timed out")
        refused = ConnectionRefusedError("Connection refused")
        now = 0.0
        reads: list[str] = []

        def wait(seconds: float) -> None:
            nonlocal now
            now += seconds

        def request(_method: str, path: str) -> None:
            reads.append(path)
            wait(15)

        # Each request takes 15 s and each pause 0.2 s. Thus the sixth read ends after the total limit of 90 s.
        clock = Mock(wraps=time, monotonic=lambda: now, sleep=wait)
        for name, answers, expected, fault in (
            ("one timeout", [late, good, good], [studio] * 2 + [chart], ""),
            ("one HTTP 503", [busy, good, good], [studio] * 2 + [chart], ""),
            ("no page", [late] * 6, [studio] * 6, f"Cannot read 192.0.2.7{studio}. timed out"),
            ("only HTTP 503", [busy] * 6, [studio] * 6, f"192.0.2.7{studio} returned HTTP 503."),
            ("one chart timeout", [good, late, good], [studio] + [chart] * 2, ""),
            ("one chart HTTP 503", [good, busy, good], [studio] + [chart] * 2, ""),
            ("no chart", [good] + [late] * 5, [studio] + [chart] * 5, f"Cannot read 192.0.2.7{chart}. timed out"),
            ("good chart after the limit", [late] * 5 + [good] * 2, [studio] * 6 + [chart], ""),
            ("no chart after the limit", [late] * 5 + [good, late], [studio] * 6 + [chart],
             f"Cannot read 192.0.2.7{chart}. timed out"),
            ("notice, then no page", [partial] + [late] * 5, [studio] * 6, f"Cannot read 192.0.2.7{studio}. timed out"),
            ("refused", [refused], [studio], f"Cannot read 192.0.2.7{studio}. Connection refused"),
            ("HTTP 500", [failed], [studio], "returned HTTP 500"),
            ("timeout, then HTTP 500", [late, failed], [studio] * 2, "returned HTTP 500"),
            ("empty page", [empty], [studio], "and 0 bytes"),
            ("chart HTTP 500", [good, failed], [studio, chart], "returned HTTP 500"),
            ("refused chart", [good, refused], [studio, chart], f"Cannot read 192.0.2.7{chart}. Connection refused"),
        ):
            self.programs = TestPrograms()
            self.arguments[-1] = str(self.report / name)
            reads.clear()
            connection = Mock(request=request, getresponse=Mock(side_effect=answers))
            with (self.subTest(name=name), patch.object(cutover, "HTTPConnection", return_value=connection),
                  patch.object(go_check, "server_address", return_value=("192.0.2.7", 8765)),
                  patch.object(cutover, "time", clock),
                  patch.object(self.programs, "check_pages", cutover.LivePrograms().check_pages)):
                output = self.command(expected=int(bool(fault)))
                self.assertIn(fault, output)
                self.assertEqual(reads, expected)
                if not fault:
                    _ = self.command("restore")
                self.check_original()
                self.assertEqual(self.programs.restarts, [Model.NEW, Model.OLD])

    def test_server_start_retries_unavailable_after_request_timeout(self) -> None:
        self.write_server_config()
        ready = json.dumps({"revision": REVISION, "started": STARTED}).encode()
        responses = [Mock(status=503, read=lambda: b"Starting"), Mock(status=200, read=lambda: ready)]
        connection = Mock(getresponse=Mock(side_effect=responses))
        clock = Mock(monotonic=Mock(side_effect=[0, 16]))
        with (patch.object(cutover, "_command", return_value=REVISION),
              patch.object(go_check, "server_address", return_value=("natedev", 8765)),
              patch.object(review_link, "tailscale_ip", return_value="192.0.2.7"),
              patch.object(cutover, "HTTPConnection", return_value=connection) as connect,
              patch.object(cutover, "time", clock)):
            facts = cutover.local_facts("Mac")
        self.assertEqual((facts.loaded, facts.started), (REVISION, STARTED))
        self.assertEqual([call.args for call in connect.call_args_list], [("192.0.2.7", 8765)] * 2)

    def test_server_address_failure_retries_until_the_deadline(self) -> None:
        self.write_server_config()
        ready = json.dumps({"revision": REVISION, "started": STARTED}).encode()
        connection = Mock(getresponse=Mock(return_value=Mock(status=200, read=lambda: ready)))
        failure = subprocess.TimeoutExpired("tailscale", 5)
        with (self.subTest(failure="short"),
              patch.object(cutover, "_command", return_value=REVISION),
              patch.object(review_link, "tailscale_ip", side_effect=[failure, "192.0.2.7"]),
              patch.object(cutover, "HTTPConnection", return_value=connection) as connect,
              patch.object(cutover, "time", Mock(monotonic=Mock(side_effect=[0, 16])))):
            facts = cutover.local_facts("Mac")
            self.assertEqual((facts.loaded, facts.started), (REVISION, STARTED))
            self.assertEqual([call.args for call in connect.call_args_list], [("192.0.2.7", 8765)])
        with (self.subTest(failure="lasting"),
              patch.object(cutover, "_command", return_value=REVISION),
              patch.object(review_link, "tailscale_ip", side_effect=failure) as address,
              patch.object(cutover, "HTTPConnection", return_value=connection) as connect,
              patch.object(cutover, "time", Mock(monotonic=Mock(side_effect=[0, 16, 90])))):
            with self.assertRaises(subprocess.TimeoutExpired):
                _ = cutover.local_facts("Mac")
            self.assertEqual(address.call_count, 2)
            connect.assert_not_called()

    def test_failed_transition(self) -> None:
        write = admission.write
        for state in (StopState.STOPPED, StopState.BACKED_UP, StopState.CHANGING, StopState.CHECKING, StopState.SWITCHED):
            def fail(record: StopRecord, target: StopState = state) -> None:
                if record.state is target:
                    raise OSError("Cannot save the transition.")
                write(record)

            with self.subTest(state=state), patch.object(admission, "write", fail):
                self.arguments[-1] = str(self.report / state.name)
                self.assertIn("Cannot save the transition", self.command(expected=1))
                self.check_original()

    def test_lost_write(self) -> None:
        write = admission.write

        def lose_change(record: StopRecord) -> None:
            write(record)
            if record.state is StopState.CHECKING:
                _ = self.path.write_bytes(self.original)

        with patch.object(admission, "write", lose_change):
            self.assertIn(f"{self.path.stem} CHANGE_NOT_MADE", self.command(expected=1))
        self.check_original()
        self.assertEqual(self.programs.restarts, [])

    def test_handover_failure(self) -> None:
        for name, programs, fault in (
            ("checkout", TestPrograms(checkout=MOVED), MOVED),
            ("server", TestPrograms(loaded=MOVED), MOVED),
            ("chart", TestPrograms(page_failure=True), "The chart failed"),
        ):
            with self.subTest(name=name):
                self.programs = programs
                self.arguments[-1] = str(self.report / name)
                self.assertIn(fault, self.command(expected=1))
                self.check_original()
                self.assertEqual(programs.restarts, [Model.NEW, Model.OLD])

    def test_unreadable_queue_order(self) -> None:
        order = queue_order.path(RUNNER.id)
        order.parent.mkdir(parents=True, exist_ok=True)
        _ = order.write_text("{")
        self.assertIn(RUNNER.id, self.command(expected=1))
        self.check_original()
        self.assertEqual(self.programs.restarts, [Model.NEW, Model.OLD])

    def test_unreadable_record(self) -> None:
        broken = self.path.with_name("L999.md")
        _ = broken.write_text("missing header")
        self.assertIn(broken.name, self.command(expected=1))
        self.check_original()

    def test_death_after_model_write(self) -> None:
        child = subprocess.run([sys.executable, "-c", KILL_BEFORE_SWITCH, *self.arguments],
                               capture_output=True, text=True, check=False)
        self.assertEqual(child.returncode, -signal.SIGKILL, child.stdout + child.stderr)
        self.assertEqual(list_settings.read_model(self.path.parent), Model.NEW)
        self.assertTrue(admission.is_stopped())
        _ = self.command("restore")
        self.check_original()
