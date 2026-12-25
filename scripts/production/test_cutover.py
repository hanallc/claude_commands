"""Check the cutover commands with a private List and a simulated page server."""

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
from itertools import chain, repeat
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.lib.git_test_support import commit_repository
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission
from scripts.list_stop.admission import StopRecord, StopState
from scripts.production import cutover, list_records, list_settings, queue_order, test_the_list
from scripts.production.list_records import ItemState, ItemType, WorkStep
from scripts.production.list_settings import Model
from scripts.production.staff_rows_test_support import RUNNER
from scripts.production.test_the_list import MORTY
from scripts.review_links import for_you, go_check, list_page, page_frame, review_link

REVISION = "1" * 40
MOVED = "2" * 40
STARTED = "2026-12-22T11:00:00+00:00"


@dataclass
class TestPrograms:
    checkout: str = REVISION
    loaded: str = REVISION
    page_failure: bool = False
    restarts: list[Model] = field(default_factory=list)
    deadlines: list[float] = field(default_factory=list)

    def restart(self) -> None:
        self.restarts.append(list_settings.read_model(list_records.folder(MORTY.id)))

    def facts(self, deadline: float) -> tuple[cutover.MachineFacts, ...]:
        self.deadlines.append(deadline)
        return (cutover.MachineFacts("natedev", self.checkout, self.loaded, STARTED, ("editor 123",)),)

    def check_pages(self, deadline: float) -> str:
        self.deadlines.append(deadline)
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
        _ = write_config_fixture(self.fixture.list_config.with_name("list_copy.conf"), "cutover_start_seconds=300\n")
        _ = write_config_fixture(self.fixture.list_config.with_name("review_links.conf"),
                                 "page_request_timeout_seconds=15\nserver_port=8765\n")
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
        for fact in (REVISION, STARTED, "editor 123", "natedev"):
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

    def test_restart_and_facts_use_only_natedev(self) -> None:
        local = cutover.MachineFacts("natedev", REVISION, REVISION, STARTED)
        done = subprocess.CompletedProcess(["systemctl"], 0, "", "")
        with (patch.object(subprocess, "run", return_value=done) as run,
              patch.object(cutover, "_open_files", return_value=("editor 123",)),
              patch.object(cutover, "local_facts", return_value=local) as read):
            cutover.LivePrograms().restart()
            facts = cutover.LivePrograms().facts(350)
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [("systemctl", "--user", "restart", "review-links")])
        self.assertEqual([call.args[1:] for call in read.call_args_list], [(350,)])
        self.assertEqual(facts, (cutover.MachineFacts("natedev", REVISION, REVISION, STARTED, ("editor 123",)),))

    def test_each_restart_starts_one_limit(self) -> None:
        with patch.object(cutover, "_start_deadline", lambda: 100.0 * len(self.programs.restarts)):
            _ = self.command()
            _ = self.command("restore")
        # The facts and the pages share the first limit. The facts after the restore get the second one.
        self.assertEqual(self.programs.deadlines, [100, 100, 200])

    def test_list_page_notice(self) -> None:
        notice = list_page.list_read_notice(["List rows", "A & B"]).encode()
        page = page_frame.STUDIO_PAGE_PATH
        for stays in (False, True):
            reads: list[str] = []

            def read(path: str, _remaining: float) -> bytes:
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
        studio = page_frame.STUDIO_PAGE_PATH
        chart = studio + "?org-chart=1"
        good = Mock(status=200, read=lambda: b"<html>Ready</html>")
        notice = list_page.list_read_notice(["List rows"]).encode()
        partial = Mock(status=200, read=lambda: notice)
        busy = Mock(status=503, read=lambda: b"Starting")
        failed = Mock(status=500, read=lambda: b"Failed")
        empty = Mock(status=200, read=lambda: b"")
        stuck = Mock(status=200, read=Mock(side_effect=TimeoutError("timed out")))
        no_connection = TimeoutError("timed out")
        refused = ConnectionRefusedError("Connection refused")
        no_address = subprocess.TimeoutExpired("tailscale", 2)
        address = for_you.ConsoleAddress("192.0.2.7", 8765)
        now = 0.0
        replies: list[tuple[float, Mock | OSError]] = []
        reads: list[tuple[str, float]] = []

        def wait(seconds: float) -> None:
            nonlocal now
            now += seconds

        def connect(_host: str, _port: int, timeout: float) -> Mock:
            def request(_method: str, path: str) -> None:
                reads.append((path, round(timeout, 1)))
                if replies[0][1] is no_connection:
                    wait(replies.pop(0)[0])
                    raise no_connection

            def answer() -> Mock:
                seconds, reply = replies.pop(0)
                wait(min(seconds, timeout))
                if seconds > timeout:
                    raise TimeoutError("timed out")
                if isinstance(reply, OSError):
                    raise reply
                return reply

            return Mock(request=request, getresponse=answer)

        # Each answer has its time in seconds. Each read has its request limit. The total limit is 300 s.
        cases: tuple[tuple[str, int, list[tuple[float, Mock | OSError]], list[tuple[str, float]], str], ...] = (
            ("slow pages", 0, [(133, good), (60, good)], [(studio, 300), (chart, 167)], ""),
            ("one HTTP 503", 0, [(15, busy), (1, good), (1, good)],
             [(studio, 300), (studio, 284.8), (chart, 283.8)], ""),
            ("one timeout in the connection", 0, [(15, no_connection), (1, good), (1, good)],
             [(studio, 300), (studio, 284.8), (chart, 283.8)], ""),
            ("one timeout in the body", 0, [(15, stuck), (1, good), (1, good)],
             [(studio, 300), (studio, 284.8), (chart, 283.8)], ""),
            ("one chart HTTP 503", 0, [(1, good), (15, busy), (1, good)],
             [(studio, 300), (chart, 299), (chart, 283.8)], ""),
            ("one address timeout", 1, [(1, good), (1, good)], [(studio, 299.8), (chart, 298.8)], ""),
            ("no address", 2000, [], [], f"Cannot read {studio}. cannot find the console server address"),
            ("no page", 0, [(301, good)], [(studio, 300)], f"Cannot read 192.0.2.7{studio}. timed out"),
            ("notice, then no page", 0, [(1, partial), (300, good)], [(studio, 300), (studio, 298.8)],
             f"Cannot read 192.0.2.7{studio}. timed out"),
            ("only HTTP 503", 0, [(299.9, busy), (1, busy)], [(studio, 300), (studio, 15)],
             f"192.0.2.7{studio} returned HTTP 503."),
            ("no chart", 0, [(133, good), (168, good)], [(studio, 300), (chart, 167)],
             f"Cannot read 192.0.2.7{chart}. timed out"),
            ("good chart after the limit", 0, [(299.9, busy), (1, good), (15, good)],
             [(studio, 300), (studio, 15), (chart, 15)], ""),
            ("no chart after the limit", 0, [(299.9, busy), (1, good), (16, good)],
             [(studio, 300), (studio, 15), (chart, 15)], f"Cannot read 192.0.2.7{chart}. timed out"),
            ("refused", 0, [(0, refused)], [(studio, 300)], f"Cannot read 192.0.2.7{studio}. Connection refused"),
            ("HTTP 500", 0, [(0, failed)], [(studio, 300)], "returned HTTP 500"),
            ("empty page", 0, [(0, empty)], [(studio, 300)], "and 0 bytes"),
            ("refused chart", 0, [(0, good), (0, refused)], [(studio, 300), (chart, 300)],
             f"Cannot read 192.0.2.7{chart}. Connection refused"),
        )
        clock = Mock(wraps=time, monotonic=lambda: now, sleep=wait)
        for name, address_faults, answers, expected, fault in cases:
            self.programs = TestPrograms()
            self.arguments[-1] = str(self.report / name)
            now = 0.0
            replies[:] = answers
            reads.clear()
            addresses = chain(repeat(no_address, address_faults), repeat(address))
            with (self.subTest(name=name), patch.object(cutover, "HTTPConnection", connect),
                  patch.object(for_you, "console_address", side_effect=addresses),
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
        ready = json.dumps({"revision": REVISION, "started": STARTED}).encode()
        responses = [Mock(status=503, read=lambda: b"Starting"), Mock(status=200, read=lambda: ready)]
        connection = Mock(getresponse=Mock(side_effect=responses))
        clock = Mock(monotonic=Mock(return_value=16))
        with (patch.object(cutover, "_command", return_value=REVISION),
              patch.object(go_check, "server_address", return_value=("natedev", 8765)),
              patch.object(review_link, "tailscale_ip", return_value="192.0.2.7"),
              patch.object(cutover, "HTTPConnection", return_value=connection) as connect,
              patch.object(cutover, "time", clock)):
            facts = cutover.local_facts("natedev", 300)
        self.assertEqual((facts.loaded, facts.started), (REVISION, STARTED))
        self.assertEqual([call.args for call in connect.call_args_list], [("192.0.2.7", 8765)] * 2)

    def test_server_start_fault_retries_until_the_deadline(self) -> None:
        ready = json.dumps({"revision": REVISION, "started": STARTED}).encode()
        connection = Mock(getresponse=Mock(return_value=Mock(status=200, read=lambda: ready)))
        failure = subprocess.TimeoutExpired("tailscale", 5)
        with (self.subTest(failure="short"),
              patch.object(cutover, "_command", return_value=REVISION),
              patch.object(review_link, "tailscale_ip", side_effect=[failure, "192.0.2.7"]),
              patch.object(cutover, "HTTPConnection", return_value=connection) as connect,
              patch.object(cutover, "time", Mock(monotonic=Mock(return_value=16)))):
            facts = cutover.local_facts("natedev", 300)
            self.assertEqual((facts.loaded, facts.started), (REVISION, STARTED))
            self.assertEqual([call.args for call in connect.call_args_list], [("192.0.2.7", 8765)])
        refused = Mock(request=Mock(side_effect=ConnectionRefusedError("Connection refused")))
        for name, address, error, connections in (
            ("lasting", Mock(side_effect=failure), subprocess.TimeoutExpired, 0),
            ("refused connection", Mock(return_value="192.0.2.7"), ConnectionError, 2),
        ):
            with (self.subTest(failure=name),
                  patch.object(cutover, "_command", return_value=REVISION),
                  patch.object(review_link, "tailscale_ip", address),
                  patch.object(cutover, "HTTPConnection", return_value=refused) as connect,
                  patch.object(cutover, "time", Mock(monotonic=Mock(side_effect=[16, 300])))):
                with self.assertRaises(error):
                    _ = cutover.local_facts("natedev", 300)
                self.assertEqual(address.call_count, 2)
                self.assertEqual(connect.call_count, connections)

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

    def test_commit_during_the_run(self) -> None:
        repository = self.fixture.root / "programs"
        for folder in ("config", "scripts"):
            (repository / folder).mkdir(parents=True)
        _ = subprocess.run(["git", "init", "-q", str(repository)], check=True)

        def commit(name: str, text: str) -> str:
            _ = (repository / name).write_text(text)
            return commit_repository(repository, name)

        _ = commit("config/gate.conf", "push=on\n")
        start = commit("scripts/page.py", "pass\n")
        setting = commit("config/gate.conf", "push=off\n")
        program = commit("scripts/page.py", "print()\n")
        self.arguments[2] = start
        for name, checkout, loaded, accepted in (
            ("same revision", start, start, True),
            ("setting before the restart", setting, setting, True),
            ("setting after the restart", setting, start, True),
            ("program in the checkout", program, start, False),
            ("program in the server", start, program, False),
            ("unknown revision", start, MOVED, False),
            ("reason in place of a revision", start, "Cannot read the revision.", False),
            ("option in place of a revision", start, "--stat", False),
        ):
            with self.subTest(name=name), patch.object(cutover, "_checkout", return_value=str(repository)):
                self.programs = TestPrograms(checkout, loaded)
                self.arguments[-1] = str(self.report / name)
                output = self.command(expected=int(not accepted))
                self.assertIn(f"- natedev runs {loaded} since {STARTED}. The checkout is {checkout}.", output)
                self.assertEqual("natedev has a different revision." in output, not accepted)
                if accepted:
                    _ = self.command("restore")
                self.check_original()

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
