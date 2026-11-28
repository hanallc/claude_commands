"""HTTP behavior on localhost and retention in disposable snapshot folders."""
from __future__ import annotations

from scripts.console_text.test_support import accepting_console_text
from scripts.lint.memory_test_support import copy_config_fixture, write_config_fixture

import contextlib
import errno
import fcntl
import base64
import hashlib
import html
import importlib.util
import io
import ipaddress
import json
import gzip
import os
import re
import secrets
import select
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import zlib
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from http.client import HTTPConnection, RemoteDisconnected, parse_headers
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import ANY, Mock, ThreadingMock, call, patch


from typing import IO, Literal, TextIO, TypedDict, cast, override
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo
from xml.etree import ElementTree


from scripts.aws_target import aws_page, machines_page
from scripts.agents import remote
from scripts.agents.remote import local_machine
from scripts.build_queue import admission_wire, kill_action, memory_feed, memory_files
from scripts.for_you.action import ActionStore
from scripts.message import send_result, session_send
from scripts.review_links.test_for_you import comparison_cache_details, manifest_record_path, write_comparison_fixture
from scripts.review_links.test_page_question import question_outcome
from scripts.review_links.server_test_support import started_review_server
from scripts.production import (
    list_exchange,
    change_review, change_routing, delivery_state, investigation, next_item, proposal_issue,
    record_store, staff, the_list, tidy_wrapped, unrouted_alert, update_registration,
)
from scripts.production.issues import Issue
from scripts.production.production_doc import read_new_production
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import test_change_page
from scripts.review_links import (
    console_tune, go_check, go_ledger, new_item_dialog, page_frame, page_question, question_record, record_table,
    reply_proofs, reply_tokens, review_link, review_submissions,
)
from scripts.review_links import (
    accounts_page, answer_sources, change_browser, change_page, console, for_you, image_store, images, investigations_page, list_page, new_item,
    placement_disk, review_actions, review_events, review_later, review_page, review_items, send_hold, serve, studio_page, test_review_page,
)
from scripts.lib import atomic_file, conf, file_lock, process_start, scratch, session_folder, urgency
from scripts.lib.process_group import run_process_group
from scripts.feature_log import feature_log
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.statusline import assignment, rebuild_row
from scripts.whoami import usage_store


ROLE_COLOR_CONFIG = (
    "role.showrunner=#a379fd\n"
    "role.unit-director=#ffaf02\n"
    "role.producer=#90fe42\n"
    "role.worker=#ff0404\n"
)


def png_chunk(kind: bytes, data: bytes) -> bytes:
    chunk = kind + data
    return struct.pack(">I", len(data)) + chunk + struct.pack(">I", zlib.crc32(chunk))


@dataclass(frozen=True)
class HttpReply:
    status: int
    content_type: str
    body: bytes
    headers: dict[str, str] = field(default_factory=dict[str, str], compare=False)


def fake_firefox(tool: str) -> str | None:
    """Allow the capture tests to run without Firefox."""
    return "/test/firefox" if tool == "firefox" else find_executable(tool)


find_executable = shutil.which
FIXTURE_CAPTURE = new_item_dialog.PageCaptureRequest("/console/review.html", 876, 640, True)
FIXTURE_DOCUMENT = "<!doctype html><title>Review</title><p>A loaded Review item.</p>"


def live_capture(request: new_item_dialog.PageCaptureRequest = FIXTURE_CAPTURE,
                 document: str = FIXTURE_DOCUMENT) -> new_item_dialog.LivePageCapture:
    return new_item_dialog.LivePageCapture(request, document)


def capture_fields(request: new_item_dialog.PageCaptureRequest = FIXTURE_CAPTURE,
                   document: str = FIXTURE_DOCUMENT) -> dict[str, object]:
    compressed = gzip.compress(document.encode("utf-8"))
    return {**asdict(request), "document_gzip": base64.b64encode(compressed).decode("ascii")}


def write_server_config(configuration: Path) -> dict[str, str]:
    """Write the configuration fixtures that the server tests read; return the environment that selects them."""
    _ = write_config_fixture(configuration / "change_review.conf")
    _ = write_config_fixture(configuration / "review_links.conf",
        "code_check_seconds=5\ntailscale_check_seconds=60\nsnapshot_sweep_seconds=3600\n"
        + f"studio_avatar_root={configuration / 'studio-avatars'}\n")
    _ = write_config_fixture(configuration / "console.conf",
        "page.review.title=Review\npage.review.url=python:scripts.review_links.review_page:page_url\n"
        + "page.review.items=python:scripts.review_links.review_page:waiting_items\n"
        + "page.studio.items=python:scripts.review_links.list_page:waiting_updates\n"
        + "rebuilds.url=python:scripts.review_links.change_page:rebuilds_url\n")
    _ = write_config_fixture(configuration / "scratch.conf", "record_lock_attempts=3\n")
    _ = write_config_fixture(configuration / "staff.conf",
                             f"producer_folder_root={configuration.parent / 'vault'}\n")
    _ = (configuration / "statusline.conf").write_text(ROLE_COLOR_CONFIG, encoding="utf-8")
    return {"CONF_DIR": str(configuration), "USER_ZONE": "America/New_York"}


def setUpModule() -> None:
    unittest.enterModuleContext(accepting_console_text())
    configuration = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    _ = cast(object, unittest.enterModuleContext(patch.dict(os.environ, write_server_config(configuration))))


class ServerConfigFolderTests(unittest.TestCase):
    def test_a_subclass_without_conf_dir_writes_the_go_fixture_into_its_own_folder(self) -> None:
        written: list[Path] = []

        class Elsewhere(ReviewLinksServerTests):
            def runTest(self) -> None:
                _ = self.go_fixture()
                path = conf.path("review_links").resolve()
                self.assertTrue(path.is_file())
                self.assertTrue(path.is_relative_to(self.root.parent.resolve()), path)
                written.append(path)
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-server-home-")))
        result = unittest.TestResult()
        # A home folder of the test's own keeps "~/.claude/config" away from the live folder.
        with patch.dict(os.environ, {"HOME": str(home)}):
            _ = os.environ.pop("CONF_DIR", None)
            _ = Elsewhere().run(result)
        self.assertEqual((result.errors, result.failures), ([], []))
        self.assertEqual(len(written), 1)
        self.assertFalse((home / ".claude").exists())


@contextmanager
def capture_sender(name: str) -> Generator[ThreadingMock]:
    """Capture the recipient, sender, and message of a keyed send."""
    send = ThreadingMock()

    def capture(recipient: str, sender: str, message: str, **_options: str) -> None:
        _ = cast(object, send(recipient, sender, message))

    with patch.object(change_page, name, new=capture):
        yield send


class NewItemNotice(TypedDict):
    address: str
    words: str
    rows: list[str]


_SEND_REVIEW_MESSAGE = change_page.send_message


@contextmanager
def new_item_notice_log(folder: Path, keeper: staff.StaffId, *, recorded: threading.Event | None = None
                        ) -> Generator[Path]:
    """Run a local sender that records the notice and the List rows it can see."""
    log = folder / "new-item-notices.jsonl"
    sender = folder / "record-new-item-notice.py"
    _ = log.write_text("")
    _ = sender.write_text(f"""
import json
import sys
from pathlib import Path

options = sys.argv[1:]
rows = sorted(path.stem for path in Path({str(the_list.folder(keeper))!r}).glob("L*.md"))
notice = dict(address=options[options.index("--to") + 1], words=options[options.index("--text") + 1], rows=rows)
with Path({str(log)!r}).open("a") as stream:
    print(json.dumps(notice), file=stream)
print("SENT: recorded by the fixture")
""")

    def send_notice(recipient: str, sender: str, message: str, *, key: str = "",
                    recipient_key: str = "") -> Literal["skipped", "pending"] | None:
        try:
            return _SEND_REVIEW_MESSAGE(recipient, sender, message, key=key, recipient_key=recipient_key)
        finally:
            if recorded is not None:
                recorded.set()

    with (patch.object(session_send, "SEND_SCRIPT", sender),
          patch.object(change_page, "send_message", send_notice)):
        yield log


def read_new_item_notices(log: Path) -> list[NewItemNotice]:
    return [cast(NewItemNotice, json.loads(line)) for line in log.read_text().splitlines()]


class HandlerCalls:
    """Count the handler calls in progress, so a test can wait until each one ends."""

    def __init__(self) -> None:
        self._running: int = 0
        self._changed: threading.Condition = threading.Condition()

    @contextmanager
    def running(self) -> Generator[None]:
        with self._changed:
            self._running += 1
        try:
            yield
        finally:
            with self._changed:
                self._running -= 1
                self._changed.notify_all()

    def wait_until_none_run(self) -> bool:
        """A late end of an earlier call cannot release this wait, as an Event set could."""
        with self._changed:
            return self._changed.wait_for(lambda: self._running == 0, TEST_HANG_GUARD_SECS)


class ReviewLinksServerTests(unittest.TestCase):
    root: Path = Path()
    outside: Path = Path()
    port: int = 0
    _server: serve.ReviewLinksServer | None = None

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.review_posts: HandlerCalls = HandlerCalls()
        self.new_item_posts: HandlerCalls = HandlerCalls()
        self.new_item_deliveries: list[threading.Thread] = []

    @property
    def server(self) -> serve.ReviewLinksServer:
        assert self._server is not None
        return self._server

    @override
    def setUp(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-server-test-")))
        self.root = temporary / "root"
        self.root.mkdir()
        _ = self.enterContext(patch.object(record_store, "configured_review_vaults",
                                           return_value=(temporary / "vault",)))
        _ = self.enterContext(patch.object(reply_tokens, "platform", "linux"))
        _ = self.enterContext(patch.object(usage_store, "store_file", return_value=temporary / "usage.json"))
        staff_file = temporary / "staff.json"
        _ = staff_file.write_text('{"schema":2,"rows":[]}', encoding="utf-8")
        # The class owns its configuration folder, so a subclass in another module writes no live configuration.
        configuration = temporary / "config"
        configuration.mkdir()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            **write_server_config(configuration),
            "SHOWRUNNER_STATE_DIR": str(temporary / "investigations-state"),
            "CHANGE_REVIEW_DIR": str(temporary / "change-reviews"),
            "NEXT_STATE_DIR": str(temporary / "next"),
            "FOR_YOU_ACTIONS_DIR": str(temporary / "for-you-actions"),
            "REBUILD_NEEDS_DIR": str(temporary / "rebuild-needs"),
            "XDG_STATE_HOME": str(temporary / "key-state"),
            "STAFF_FILE": str(staff_file)})))
        self.outside = temporary / "outside.txt"
        _ = self.outside.write_text("outside the served root", encoding="utf-8")
        # The startup tests exercise code scans and recovery separately.
        with (patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"),
              patch.object(list_page, "recover_pending")):
            server = self.enterContext(started_review_server(("127.0.0.1", 0), self.root))
        server.review_cache.synchronize()
        self._server = server
        review_posts = self.review_posts
        new_item_posts = self.new_item_posts
        self.new_item_deliveries.clear()
        start_delivery = server.start_new_item_delivery

        def track_delivery(deliver: Callable[[], object], *,
                           claim: change_page.MessageDelivery | None) -> threading.Thread | None:
            thread = start_delivery(deliver, claim=claim)
            if thread is not None:
                self.new_item_deliveries.append(thread)
            return thread

        _ = self.enterContext(patch.object(server, "start_new_item_delivery", track_delivery))

        class ReviewFixtureHandler(serve.ReviewLinksHandler):
            @override
            def review_post(self) -> None:
                with review_posts.running():
                    super().review_post()

            @override
            def review_delivery_retry_post(self, query: str) -> None:
                with review_posts.running():
                    super().review_delivery_retry_post(query)

            @override
            def new_item_post(self) -> None:
                with new_item_posts.running():
                    super().new_item_post()

        server.RequestHandlerClass = ReviewFixtureHandler
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

    def review_fixture(self, *, changes: int = 0, feature_project: bool = False,
                       list_keeper: bool = True) -> test_review_page.ReviewPageTests:
        case = test_review_page.ReviewPageTests('runTest')
        case.fixture = test_change_page.ChangePageTests("runTest")
        self.addCleanup(case.doCleanups)
        case.addCleanup(case.fixture.doCleanups)
        # The fixture list is outside a Git checkout.
        _ = case.enterContext(patch("scripts.production.change_review._commit"))
        project = 'claude' if feature_project else None
        _ = case.enterContext(patch.object(feature_log, "project_of", return_value=project))
        case.fixture.set_up_review(changes=changes, list_keeper=list_keeper)
        case.configure_review()
        return case

    def configure_list_keeper(self) -> staff.StaffRow:
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        return keeper

    def list_keeper_item(self, title: str) -> tuple[staff.StaffRow, the_list.ListItem]:
        """Add an item through a morty row that only a patched staff snapshot names."""
        morty = staff.StaffRow(staff.StaffId("fixture-morty"), "producer", "morty", staff.StaffRoot(),
                               current_session=staff.StaffId("fixture-morty-session"))
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((morty,))):
            item = the_list.add(morty.id, title, owner=the_list.UnassignedOwner.NATE, source="nate", changes={})
        return morty, item

    def propose_feature(self, key: str) -> None:
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            result = feature_log.main(['propose', '--review', key, '--project', 'claude',
                '--title', 'Numbered moves', '--kind', 'feature', '--summary', 'Numbered moves',
                '--behavior', 'Each group starts at 1', '--see', 'Numbers start at 1',
                '--link', '1'*40, '--evidence', 'The page test passes', '--completed', '2026-11-01'])
        self.assertEqual((result, errors.getvalue()), (0, ''))

    @staticmethod
    def submission_draft_folder(draft_id: str) -> Path:
        return review_submissions._request_folder(draft_id)  # pyright: ignore[reportPrivateUsage]

    def new_item_http(self, body: bytes | None = None, *, query: str = '',
                      headers: dict[str, str] | None = None, finished: bool = False) -> HttpReply:
        connection = HTTPConnection('127.0.0.1', self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            connection.request('GET' if body is None else 'POST', review_page.NEW_ITEM_PATH + query,
                               body, {'Content-Type': 'application/json', **(headers or {})})
            response = connection.getresponse()
            self.assertEqual(response.getheader('Cache-Control'), 'no-store')
            return HttpReply(response.status, response.getheader('Content-Type', ''), response.read())
        finally:
            connection.close()
            if finished:
                self.finish_new_item_posts()

    def finish_new_item_posts(self) -> None:
        self.assertTrue(self.new_item_posts.wait_until_none_run())
        for thread in self.new_item_deliveries:
            thread.join(TEST_HANG_GUARD_SECS)
            self.assertFalse(thread.is_alive())
        self.new_item_deliveries.clear()

    def new_item_body(self, request: new_item_dialog.NewItemRequest) -> bytes:
        fields = {**asdict(request), "token": self.server.new_item_token,
                  "assignee_id": new_item_dialog.assignment_id(request.assignment)}
        _ = fields.pop("assignment")
        return json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()

    def test_remote_staff_reads_reuse_the_snapshot_until_it_expires(self) -> None:
        case = self.review_fixture(changes=1)
        change = next(item for item in review_items.read(case.root) if item.type == review_items.ReviewType.CHANGE)
        keeper = fixture_member("producer", name="morty").id
        item = the_list.add(keeper, "Read the published review", owner=the_list.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = the_list.link(keeper, item.id, (change.key,), source="nate")
        seconds = conf.read("review_links").number("staff_snapshot_seconds")
        for mode, expected in (
            ("owner", ((200, 1), (200, 2), (200, 3))),
            ("remote", ((200, 1), (200, 1), (200, 2))),
            ("remote failure", ((503, 2), (503, 3), (200, 4))),
        ):
            self.server.clear_staff_snapshot()
            now = 100.0
            delay = seconds / 2 if mode == "remote failure" else 0
            finished = now + delay
            reads = 0

            def read() -> staff.StaffSnapshot:
                nonlocal now, reads
                reads += 1
                if mode == "remote failure" and now < finished + seconds:
                    if reads == 1:
                        now += delay
                    raise staff.StaffUnreadable("The staff authority is unavailable.")
                return staff.local_snapshot()

            with (self.subTest(mode=mode),
                  patch.object(staff, "is_owner", lambda: mode == "owner"),
                  patch.object(staff, "authority_snapshot", read),
                  patch.object(self.server, "verified_tailscale_address", self.server.bound_address),
                  patch.object(time, "monotonic", lambda: now)):
                for at, (status, count) in zip((now, finished + seconds * 0.75, finished + seconds + 1), expected):
                    now = at
                    self.assertEqual(self.new_item_http().status, status)
                    self.assertEqual(reads, count)
                    if mode == "remote" and now == finished:
                        for query in (list_page.COUNTS_QUERY, list_page.COUNTS_AND_LINKS_QUERY):
                            with self.subTest(query=query), patch.object(self.server, "root", case.root):
                                response = self.request(f"{studio_page.PAGE_PATH}?{query}")
                                self.assertEqual(response.status, 200)
                                if query == list_page.COUNTS_AND_LINKS_QUERY:
                                    self.assertIn(f">{change.id}</a>".encode(), response.body)
                                self.assertEqual(reads, count)

    def test_post_discards_the_cached_staff_snapshot(self) -> None:
        configuration = self.root.parent / "cache-config"
        _ = shutil.copytree(conf.path("review_links").parent, configuration)
        _ = write_config_fixture(configuration / "disks.conf", f"output_folder={self.root / 'disks'}\n")
        _ = write_config_fixture(configuration / "memory_feed.conf", f"output_folder={self.root / 'builds'}\n")
        complete = threading.Event()
        reads: list[staff.StaffSnapshot] = []
        during_post: list[tuple[int, int]] = []
        get_recipients = self.new_item_http

        class StaffCacheFixtureHandler(serve.ReviewLinksHandler):
            @override
            def do_POST(self) -> None:
                try:
                    super().do_POST()
                finally:
                    complete.set()

            @override
            def new_item_post(self) -> None:
                during_post.append((get_recipients().status, len(reads)))
                super().new_item_post()

        def read() -> staff.StaffSnapshot:
            members = staff.local_snapshot()
            reads.append(members)
            return members

        def post_action(path: str, body: str) -> int:
            complete.clear()
            status = self.post(path, body)[0]
            self.assertTrue(complete.wait(TEST_HANG_GUARD_SECS))
            return status

        def new_item() -> int:
            self.server.clear_staff_snapshot()
            before = len(reads)
            complete.clear()
            status = self.new_item_http(b"{").status
            self.assertTrue(complete.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(during_post, [(200, before + 1)])
            return status

        with (patch.dict(os.environ, {"CONF_DIR": str(configuration),
                                      "REVIEW_LINKS_ROOT": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1",
                                      "XDG_STATE_HOME": str(self.root.parent / "state")}),
              patch.object(accounts_page, "TUNE", (sys.executable, "-c", "pass")),
              patch.object(self.server, "RequestHandlerClass", StaffCacheFixtureHandler),
              patch.object(self.server, "verified_tailscale_address", self.server.bound_address)):
            cache = self.server.review_cache
            cache.invalidate()
            cache.synchronize()
            previous = cache.get()
            with (patch.object(staff, "is_owner", lambda: False),
                  patch.object(staff, "authority_snapshot", read),
                  patch.object(time, "monotonic", lambda: 100.0)):
                self.assertEqual(reads, [])
                self.assertEqual(self.new_item_http().status, 200)
                self.assertEqual(len(reads), 1)
                for action, submit, status, additional_reads in (
                    ("console", lambda: self.request("/console/").status, 200, 0),
                    ("news", partial(post_action, "/console/news", "open=review"), 200, 0),
                    ("Accounts color", partial(post_action, accounts_page.PAGE_PATH, "key=role.worker&value=%23010203"), 200, 0),
                    ("new item", new_item, 400, 2),
                ):
                    with self.subTest(action=action):
                        before = len(reads)
                        self.assertEqual(submit(), status)
                        self.assertEqual(self.new_item_http().status, 200)
                        count = before + additional_reads
                        self.assertEqual(len(reads), count)
                        for _ in range(2):
                            cache.invalidate()
                            cache.synchronize()
                            current = cache.get()
                            self.assertIsNot(current, previous)
                            self.assertEqual(len(reads), count)
                            self.assertIs(current.members, reads[-1])
                            previous = current
                        self.assertEqual(self.new_item_http().status, 200)
                        self.assertEqual(len(reads), count)

    def test_new_item_options_and_refusals(self) -> None:
        case = self.review_fixture(list_keeper=False)
        owner = case.ready_submission_recipient()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        options = self.new_item_http()
        self.assertEqual(options.status, 200)
        fields = cast(dict[str, object], json.loads(options.body))
        self.assertEqual(fields['recipients'], [{'id': owner.id, 'name': owner.name, 'proposal': True}])
        token = fields['token']
        request = case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id)
        payload = {**asdict(request), 'token': token}

        def encoded(fields: dict[str, object]) -> bytes:
            return json.dumps(fields).encode()

        with patch.object(self.server, 'review_cache', cache), patch.object(self.server, 'delivery_status', case.status):
            expired = self.new_item_http(encoded({**payload, 'token': 'different'}))
            self.assertEqual(expired.status, 403)
            self.assertEqual(json.loads(expired.body), {
                'code': 'stale_token', 'error': 'The New item token expired. Try Send again.'})
            cases: tuple[tuple[bytes, str, dict[str, str], int], ...] = (
                (encoded(payload), '?extra=1', {}, 400),
                (encoded(payload), '', {'Content-Type': 'text/plain'}, 400),
                (encoded(payload), '', {'Origin': 'https://elsewhere.invalid'}, 403),
                (b'\xff', '', {}, 400),
                (b'{', '', {}, 400),
                (encoded({**payload, 'images': 'invalid'}), '', {}, 400),
                (encoded(payload), '', {'Content-Length': str(serve.MAX_NEW_ITEM_BODY+1)}, 400),
                (encoded({"token": token, "kind": "scheduled", "page": [], "page_recipient": "selected"}), '', {}, 400),
                (encoded({"token": token, "kind": "scheduled", "page": "list", "page_recipient": "selected",
                          "recipient_id": owner.id, "request_id": "s1-" + uuid4().hex,
                          "words": "Check the queue. Start 2099-11-30T09:00Z.", "capture_key": "x"}), '', {}, 400),
            )
            for body, query, headers, status in cases:
                with self.subTest(code=status, query=query, headers=headers):
                    response = self.new_item_http(body, query=query, headers=headers)
                    self.assertEqual(response.status, status, response.body)
                    self.assertEqual(set(cast(dict[str, object], json.loads(response.body))), {'error'})
            with patch.object(self.server, 'verified_tailscale_address', '127.0.0.2'):
                self.assertEqual(self.new_item_http(encoded(payload)).status, 403)
            original = case.fixture.production.read_text()
            _ = case.fixture.production.write_text(original.replace('running.**', 'stopped.**'))
            self.assertEqual(cast(dict[str, object], json.loads(self.new_item_http().body))['recipients'], [])
            self.assertEqual(self.new_item_http(encoded(payload)).status, 409)
            _ = case.fixture.production.write_text(original)
            with patch.object(review_submissions, 'submit', side_effect=OSError('The native store is unavailable.')):
                self.assertEqual(self.new_item_http(encoded(payload)).status, 503)
            self.assertEqual(cache.get().records, {})

    def test_new_item_route_lists_producers_and_uses_the_pages_assignee(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        unit = case.fixture.unit
        morty = fixture_member("producer", name="morty")
        dwight = fixture_member("producer", name="dwight")
        retired = fixture_member("producer", name="retired")
        _ = staff.set_producer_retirement(retired.id, staff.RetiredProducer("test-profile"))
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n"
                                 + f"page.builds.owner={unit.id}\npage.list.owner={morty.id}\nowner.default={owner.id}\n")
        _ = conf.path("producer_map").write_text(f"{owner.id} = {dwight.id}\n", encoding="utf-8")
        for page, producer, assignee in (("review", dwight.id, owner.id), ("builds", dwight.id, unit.id),
                                        ("images", "", ""), ("list", "", "")):
            with self.subTest(page=page):
                reply = self.new_item_http(query=f"?page={page}", headers={"X-New-Item-Route": "producer"})
                self.assertEqual(reply.status, 200, reply.body)
                fields = cast(dict[str, object], json.loads(reply.body))
                self.assertEqual(fields["recipients"], [
                    {"id": dwight.id, "name": "dwight", "proposal": True},
                    {"id": morty.id, "name": "morty", "proposal": True},
                ])
                self.assertEqual((fields["page_owner"], fields["page_assignee"]), (producer, assignee))
                self.assertEqual(fields["page_owner_reason"],
                                 f"dwight is the producer of {owner.name if page == 'review' else unit.name}, "
                                 + "the owner of this page." if assignee else "")
                self.assertEqual({entry["id"] for entry in cast(list[dict[str, str]], fields["assignees"])},
                                 {owner.id, unit.id})

    def test_new_item_route_files_for_the_producer_and_tracks_its_assignee(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        unit = case.fixture.unit
        producer = fixture_member("producer", name="dwight")
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\npage.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            request = new_item_dialog.NewItemRequest(
                "r6-" + uuid4().hex, new_item_dialog.SubmissionKind.INVESTIGATION, producer.id,
                "Check the item route.", new_item_dialog.NoEvidence(), page="review",
                page_recipient=new_item_dialog.PageRecipient.PRODUCER, assignment=new_item_dialog.ChosenAssignee(unit.id))
            for rejected, status, reason in (
                    (replace(request, recipient_id=owner.id), 400, "Pick a producer."),
                    (replace(request, assignment=new_item_dialog.ChosenAssignee(staff.StaffId("missing"))), 409,
                     "The assignee is unavailable. Choose another assignee.")):
                reply = self.new_item_http(self.new_item_body(rejected), finished=True)
                self.assertEqual((reply.status, json.loads(reply.body)), (status, {"error": reason}))
            self.assertEqual(the_list.records(morty.id), [])
            self.assertEqual(investigation.records(producer.id), [])
            send.assert_not_called()
            for page, assignee in (("review", unit), ("list", None)):
                with self.subTest(page=page):
                    send.reset_mock()
                    assignment = (new_item_dialog.ChosenAssignee(assignee.id) if assignee is not None
                                  else new_item_dialog.ProducerAssigns())
                    request = replace(request, request_id="r6-" + uuid4().hex, page=page, assignment=assignment)
                    body = self.new_item_body(request)
                    reply = self.new_item_http(body, finished=True)
                    self.assertEqual(reply.status, 200, reply.body)
                    saved = cast(dict[str, str], json.loads(reply.body))
                    item = cache.get().records[saved["key"]]
                    details = review_items.submission_origin(item)
                    assert isinstance(details, new_item_dialog.ReviewSubmission)
                    self.assertEqual((item.owner, details.assignment), (producer.id, assignment))
                    row = the_list.load(morty.id, f"L{saved['list_number']}")
                    self.assertEqual((row.owner, row.producer, row.unit, row.reviews),
                                     (assignee.id if assignee else producer.id, producer.id,
                                      assignee.name if assignee else "", ()))
                    self.assertIsInstance(row.report, the_list.ListReport)
                    assert isinstance(row.report, the_list.ListReport)
                    self.assertEqual(row.report.evidence_key, saved["key"])
                    self.assertEqual((saved["list_owner"], saved["list_producer"]),
                                     (assignee.name if assignee else producer.name, producer.name))
                    retry = self.new_item_http(body, finished=True)
                    self.assertEqual(retry.status, 200, retry.body)
                    repeated = cast(dict[str, str], json.loads(retry.body))
                    self.assertEqual(repeated["version"], cache.get().version)
                    self.assertEqual(repeated, saved | {"version": repeated["version"]})
                    if assignee is None:
                        send.assert_called_once_with(f"session:{producer.current_session}", change_page.SENDER, ANY)
                        primary = send.call_args
                    else:
                        primary, copy = send.call_args_list
                        self.assertEqual(primary.args[0], f"session:{producer.current_session}")
                        self.assertIn(f"{assignee.name} is the assignee.", cast(str, primary.args[2]))
                        self.assertEqual(copy.args[0], f"session:{assignee.current_session}")
                        message = cast(str, copy.args[2])
                        self.assertTrue(message.endswith("\n\nNate's words:\n" + request.words))
                        self.assertNotIn("Answer with", message)
                    self.assertIn(the_list.summary_title_request(row.id), cast(str, primary.args[2]))

    def test_builds_question_receipt_reads_the_saved_list_owner_and_producer(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        unit = case.fixture.unit
        producer = fixture_member("producer", name="dwight")
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\npage.builds.owner={unit.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = new_item_dialog.NewItemRequest(
            "r6-" + uuid4().hex, new_item_dialog.SubmissionKind.QUESTION, producer.id,
            "Which check should Builds run?", new_item_dialog.NoEvidence(), page="builds",
            page_recipient=new_item_dialog.PageRecipient.PRODUCER, assignment=new_item_dialog.ChosenAssignee(unit.id))
        body = self.new_item_body(request)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message")):
            reply = self.new_item_http(body, finished=True)
            self.assertEqual(reply.status, 200, reply.body)
            saved = cast(dict[str, object], json.loads(reply.body))
            row, = the_list.records(keeper.id)
            self.assertEqual((row.owner, row.producer, row.reviews), (unit.id, producer.id, (saved["key"],)))
            self.assertEqual((saved["list_number"], saved.get("list_owner"), saved.get("list_producer")),
                             (row.number, unit.name, producer.name))

            _ = the_list.update(keeper.id, row.id, {"owner": owner.id, "producer": keeper.id}, source="morty")
            retry = self.new_item_http(body, finished=True)
            self.assertEqual(retry.status, 200, retry.body)
            saved = cast(dict[str, object], json.loads(retry.body))
            self.assertEqual((saved["list_number"], saved.get("list_owner"), saved.get("list_producer")),
                             (row.number, owner.name, keeper.name))

    def test_builds_question_has_no_receipt_without_an_active_list_keeper(self) -> None:
        case = self.review_fixture(list_keeper=False)
        unit = case.fixture.unit
        producer = fixture_member("producer", name="dwight")
        _ = write_config_fixture(conf.path("console"), f"page.builds.owner={unit.id}\npage.list.owner=missing\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = new_item_dialog.NewItemRequest(
            "r6-" + uuid4().hex, new_item_dialog.SubmissionKind.QUESTION, producer.id,
            "Which check should Builds run?", new_item_dialog.NoEvidence(), page="builds",
            page_recipient=new_item_dialog.PageRecipient.PRODUCER, assignment=new_item_dialog.ChosenAssignee(unit.id))
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message")):
            response = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(response.status, 200, response.body)
        saved = cast(dict[str, str], json.loads(response.body))
        self.assertEqual(set(saved), {"id", "key", "version", "reply_owner"})
        self.assertEqual(saved["reply_owner"], producer.id)
        self.assertEqual(cache.get().records[saved["key"]].owner, producer.id)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_builds_bug_with_none_goes_to_morty_to_assign(self) -> None:
        case = self.review_fixture()
        builds_doc = self.root.parent / "builds.md"
        _ = builds_doc.write_text("# Builds\n> **Status: PRODUCTION — running.**\n")
        builds = fixture_member("showrunner", name="builds", doc=staff.LiveDoc(local_machine(), builds_doc))
        bob = fixture_member("producer", name="bob")
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.builds.owner={builds.id}\npage.list.owner={morty.id}\n")
        _ = conf.path("producer_map").write_text(f"{builds.id} = {bob.id}\n")
        _ = write_config_fixture(conf.path("machines"), f"aliases=fixture\nfixture.platform=linux\nfixture.hosts={local_machine()}\n")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        folder = self.root / "memory_feed"
        folder.mkdir()
        _ = write_config_fixture(conf.path("memory_feed"), f"output_folder={folder}\n")
        probe = r'''<img src="/probe-complete" alt="" hidden><script>
addEventListener('DOMContentLoaded', async () => {
 const failures = [], nativeFetch = window.fetch;
 window.fetch = (path, options) => {
  if (String(path).startsWith('/console/review/new-item') && options?.body) {
   const payload = JSON.parse(options.body);
   if (payload.page_capture) return Promise.resolve(Response.json({}, {status:503}));
   if (payload.discard_capture) return Promise.resolve(Response.json({}));
   if (payload.assignee_id !== null) failures.push('Send must send a null assignee ID.');
  }
  return nativeFetch(path, options);
 };
 const dialog = document.querySelector('#review-new-item');
 const route = dialog.querySelector('[data-route]');
 try {
  const optionsReady = new Promise(resolve => {
   const observer = new MutationObserver(() => {
    if (!route.hidden) { observer.disconnect(); resolve(); }
   });
   observer.observe(route, {attributes:true});
  });
  document.querySelector('[data-owner-new]').click();
  await optionsReady;
  dialog.querySelector('[name="kind"][value="bug"]').click();
  dialog.querySelector('[name="recipient_id"][value=__MORTY__]').click();
  route.querySelector('[data-route-change]').click();
  const menu = route.querySelector('[data-assignees]');
  if (menu.hidden) throw new Error('Change did not open the assignee menu.');
  menu.querySelector('[name="assignee_id"][value=""]').click();
  const include = dialog.querySelector('[name="include_page"]');
  if (include.checked) include.click();
  const words = dialog.querySelector('textarea');
  words.value = 'Check the Builds queue.';
  words.dispatchEvent(new InputEvent('input', {bubbles:true}));
  const filed = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
  const send = dialog.querySelector('[type="submit"]');
  if (send.disabled) throw new Error('Send is unavailable.');
  send.click();
  await filed;
 } catch (error) {
  failures.push(String(error));
 }
 await nativeFetch('/probe-result', {method:'POST', body:JSON.stringify(failures)});
});
</script>'''.replace("__MORTY__", json.dumps(morty.id))
        _ = (folder / memory_files.PAGE_NAME).write_text(memory_feed.page_document(60).replace("</body>", probe + "</body>"))
        complete = threading.Event()
        failures: list[str] = []

        class BuildsSendHandler(serve.ReviewLinksHandler):
            @override
            def do_GET(self) -> None:
                if self.path == "/probe-complete":
                    _ = complete.wait(10)
                    self.json_response(200, {})
                else:
                    super().do_GET()

            @override
            def do_POST(self) -> None:
                if self.path == "/probe-result":
                    failures.extend(cast(list[str], json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                    self.json_response(200, {})
                    complete.set()
                else:
                    super().do_POST()

        server = self.server
        server.RequestHandlerClass = BuildsSendHandler
        server.verified_tailscale_address = server.bound_address
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        self.addCleanup(server.send_holds.stop_if_idle)
        profile = self.root.parent / "profile"
        profile.mkdir()
        with (patch.object(server, "review_cache", cache), patch.object(server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            result = run_process_group(
                ["firefox", "--headless", "--no-remote", "--profile", str(profile), "--screenshot",
                 str(self.root.parent / "builds.png"), f"http://127.0.0.1:{self.port}/memory_feed/{memory_files.PAGE_NAME}"],
                timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(complete.is_set(), "Firefox did not report the Send result.")
        self.assertEqual(failures, [])
        send.assert_called_once_with(f"session:{morty.current_session}", change_page.SENDER, ANY)
        self.assertIn("\nYou assign it.\n", cast(str, send.call_args.args[2]))
        bug, = investigation.records(morty.id)
        item = next(item for item in cache.get().records.values() if item.title == bug.title and item.owner == morty.id)
        details = review_items.submission_origin(item)
        assert isinstance(details, new_item_dialog.ReviewSubmission)
        self.assertEqual((details.page, details.assignment), ("builds", new_item_dialog.ProducerAssigns()))
        row, = the_list.records(morty.id)
        self.assertEqual((row.owner, row.producer, row.unit), (morty.id, morty.id, ""))
        self.assertEqual(investigation.records(bob.id), [])
        self.assertEqual(investigation.records(builds.id), [])

    def test_new_item_refuses_fresh_legacy_sends_to_a_showrunner(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            for page, choice in (
                ("", new_item_dialog.PageRecipient.PAGE_OWNER),
                ("review", new_item_dialog.PageRecipient.PAGE_OWNER),
                ("review", new_item_dialog.PageRecipient.SELECTED),
                ("list", new_item_dialog.PageRecipient.SELECTED),
            ):
                with self.subTest(page=page, choice=choice):
                    request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                                      request_id="r6-" + uuid4().hex, page=page, page_recipient=choice)
                    response = self.new_item_http(self.new_item_body(request), finished=True)
                    self.assertEqual((response.status, json.loads(response.body)), (400, {"error": "Pick a producer."}))
            job = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          kind="job", request_id="r6-" + uuid4().hex)
            response = self.new_item_http(self.new_item_body(job), finished=True)
            self.assertEqual((response.status, json.loads(response.body)), (400, {"error": "Pick a producer."}))
            with self.assertRaisesRegex(record_store.SubmissionError, r"^Pick a producer\.$"):
                _ = review_submissions.submit(job)
            send.assert_not_called()
            self.assertEqual(investigation.records(owner.id), [])

    def test_directory_producer_receives_an_unassigned_proposal(self) -> None:
        case = self.review_fixture()
        directory = self.root.parent / "brain"
        directory.mkdir()
        producer = fixture_member("producer", name="brain", doc=staff.LiveDoc(local_machine(), directory))
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        options = self.new_item_http(query="?page=list", headers={"X-New-Item-Route": "producer"})
        self.assertEqual(options.status, 200, options.body)
        fields = cast(dict[str, object], json.loads(options.body))
        self.assertIn({"id": producer.id, "name": "brain", "proposal": True}, cast(list[object], fields["recipients"]))
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.PROPOSAL, producer.id),
                          request_id="r6-" + uuid4().hex, page="list",
                          page_recipient=new_item_dialog.PageRecipient.PRODUCER)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            response = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(response.status, 200, response.body)
            saved = cast(dict[str, str], json.loads(response.body))
            items = {item.key: item for item in review_items.read(case.root)}
            item = items[saved["key"]]
            self.assertEqual((item.owner, item.type), (producer.id, review_items.ReviewType.PROPOSAL))
            assert isinstance(item.source, review_items.ProposalSource)
            self.assertEqual(item.source.record.path.parent, record_store.state_root() / producer.id / "proposals")
            self.assertEqual(the_list.load(keeper.id, f"L{saved['list_number']}").producer, producer.id)
            send.assert_called_once_with(f"session:{producer.current_session}", change_page.SENDER, ANY)

    def test_new_item_options_refuse_an_unpublished_host(self) -> None:
        host = f"other.invalid:{self.port}"
        with (patch.object(self.server, "verified_tailscale_address", self.server.bound_address),
              patch.object(staff, "is_owner", return_value=True),
              patch.dict(os.environ, {"REVIEW_LINKS_HOST": ""})):
            reply = self.new_item_http(headers={"Host": host, "Origin": f"http://{host}"})
        self.assertEqual((reply.status, json.loads(reply.body)),
                         (403, {"error": "Open the dialog from a console page owner."}))

    def test_new_item_options_accept_the_bound_and_published_hosts_on_the_serving_port(self) -> None:
        with (patch.object(self.server, "verified_tailscale_address", self.server.bound_address),
              patch.object(staff, "is_owner", return_value=True),
              patch.dict(os.environ, {"REVIEW_LINKS_HOST": "console.invalid."})):
            for host in (self.server.bound_address, "console.invalid"):
                with self.subTest(host=host):
                    authority = f"{host}:{self.port}"
                    reply = self.new_item_http(headers={"Host": authority, "Origin": f"http://{authority}"})
                    self.assertEqual(reply.status, 200)
                    self.assertEqual(cast(dict[str, object], json.loads(reply.body))["token"], self.server.new_item_token)
                    wrong_port = f"{host}:0"
                    self.assertEqual(self.new_item_http(headers={"Host": wrong_port}).status, 403)
                    self.assertEqual(self.new_item_http(headers={"Host": host}).status, 403)

    def test_new_item_options_accept_bare_hosts_on_port_80(self) -> None:
        with (patch.object(self.server, "server_port", 80),
              patch.object(self.server, "verified_tailscale_address", self.server.bound_address),
              patch.object(staff, "is_owner", return_value=True),
              patch.dict(os.environ, {"REVIEW_LINKS_HOST": "console.invalid."})):
            for host in (self.server.bound_address, "console.invalid"):
                with self.subTest(host=host):
                    reply = self.new_item_http(headers={"Host": host, "Origin": f"http://{host}"})
                    self.assertEqual(reply.status, 200)
                    self.assertEqual(cast(dict[str, object], json.loads(reply.body))["token"], self.server.new_item_token)

    def test_new_item_options_require_a_host(self) -> None:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        self.addCleanup(connection.close)
        with (patch.object(self.server, "verified_tailscale_address", self.server.bound_address),
              patch.object(staff, "is_owner", return_value=True)):
            connection.putrequest("GET", review_page.NEW_ITEM_PATH, skip_host=True)
            connection.endheaders()
            response = connection.getresponse()
            self.assertEqual((response.status, json.loads(response.read())),
                             (403, {"error": "Open the dialog from a console page owner."}))

    def test_review_owner_button_mounts_one_dialog_with_the_full_recipient_set(self) -> None:
        case = self.review_fixture(list_keeper=False)
        owner = case.ready_submission_recipient()
        other = fixture_member("producer", name="another-recipient")
        builds_doc = self.root / "builds.md"
        _ = builds_doc.write_text("# Builds\n> **Status: PRODUCTION — running.**\n")
        builds = fixture_member("showrunner", name="builds", doc=staff.LiveDoc(local_machine(), builds_doc))
        aws = fixture_member("unit", name="aws", parent=builds.id)
        config = conf.path("console")
        _ = write_config_fixture(config, f"page.review.owner={owner.id}\npage.aws_machines.owner={aws.id}\n"
                                 + f"page.list.owner={other.id}\npage.review.label=Review\n"
                                 + "page.aws_machines.label=AWS Machines\npage.studio.label=Studio\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        with patch.object(self.server, "review_cache", cache):
            review = self.request(review_page.PAGE_PATH)
            connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
            self.addCleanup(connection.close)
            with patch.object(gzip, "compress", wraps=gzip.compress) as compress:
                for _ in range(2):
                    connection.request("GET", review_page.PAGE_PATH, headers={"Accept-Encoding": "gzip"})
                    response = connection.getresponse()
                    self.assertEqual((response.status, response.getheader("Content-Encoding")), (200, "gzip"))
                    self.assertEqual(gzip.decompress(response.read()), review.body)
                compress.assert_called_once()
        expected = [{"id": owner.id, "name": owner.name, "proposal": True},
                    {"id": builds.id, "name": builds.name, "proposal": False},
                    {"id": other.id, "name": other.name, "proposal": True}]
        for page, default, reason in (
                ("review", owner, f"(why {owner.name}? because {owner.name} owns the Review page!)"),
                ("aws_machines", builds,
                 "(why builds? because aws owns the AWS Machines page and builds is its showrunner!)"),
                ("list", other, f"(why {other.name}? because {other.name} owns the Studio page!)")):
            with self.subTest(page=page):
                options = self.new_item_http(query=f"?page={page}")
                fields = cast(dict[str, object], json.loads(options.body))
                self.assertEqual(options.status, 200)
                self.assertEqual((fields["page_owner"], fields["page_owner_reason"]), (default.id, reason))
                self.assertCountEqual(cast(list[dict[str, object]], fields["recipients"]), expected)
        self.assertEqual(self.new_item_http(query="?page=other").status, 400)
        self.assertEqual(review.status, 200)
        self.assertIn(b'data-page-owner="review"', review.body)
        self.assertNotIn(b'data-review-new', review.body)
        self.assertEqual(review.body.count(b'data-owner-new aria-label='), 1)
        self.assertEqual(review.body.count(b'<dialog id="review-new-item"'), 1)

    def test_review_has_a_launcher_without_a_default_recipient(self) -> None:
        case = self.review_fixture(list_keeper=False)
        other = fixture_member("producer", name="another-recipient")
        _ = write_config_fixture(conf.path("console"),
                                 "page.review.owner=missing-owner\nowner.default=missing-default\n")
        producer = fixture_member("producer", name="morty")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        with patch.object(self.server, "review_cache", cache):
            review = self.request(review_page.PAGE_PATH)
            options = self.new_item_http(query="?page=review")
            routing = self.new_item_http(query="?page=review", headers={"X-New-Item-Route": "producer"})
        self.assertEqual(review.status, 200)
        self.assertEqual(review.body.count(b'data-owner-new aria-label="New item"'), 1)
        self.assertEqual(review.body.count(b'<dialog id="review-new-item"'), 1)
        self.assertEqual(options.status, 200)
        fields = cast(dict[str, object], json.loads(options.body))
        self.assertEqual((fields["page_owner"], fields["page_owner_reason"]), ("", ""))
        self.assertCountEqual(cast(list[dict[str, object]], fields["recipients"]),
                              [{"id": row.id, "name": row.name, "proposal": True} for row in (other, producer)])
        self.assertEqual(routing.status, 200)
        defaults = cast(dict[str, object], json.loads(routing.body))
        self.assertEqual((defaults["page_owner"], defaults["page_assignee"]), ("", ""))
        self.assertCountEqual(cast(list[dict[str, object]], defaults["recipients"]),
                              [{"id": row.id, "name": row.name, "proposal": True} for row in (other, producer)])

    def test_page_proposal_refuses_a_showrunner_with_a_native_folder(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.PROPOSAL, owner.id), page="review")
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            response = self.new_item_http(self.new_item_body(request), finished=True)
            send.assert_not_called()
        self.assertEqual(response.status, 400, response.body)
        self.assertEqual(json.loads(response.body), {"error": "Pick a producer."})
        self.assertFalse(any(item.type == review_items.ReviewType.PROPOSAL for item in cache.get().records.values()))

    def map_list_recipient(self, *owners: staff.StaffId) -> staff.StaffRow:
        keeper = fixture_member("producer", name="morty")
        _ = conf.path("producer_map").write_text(
            "".join(f"{owner} = {keeper.id}\n" for owner in owners), encoding="utf-8")
        return keeper

    def test_list_replays_a_draft_after_the_selected_recipient_disappears(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        keeper = self.map_list_recipient(owner.id)
        other = fixture_member("producer", name="another-recipient")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, other.id),
                          page="list", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message"), self.lose_list_send_response() as replies):
            with self.assertRaises(RemoteDisconnected):
                _ = self.new_item_http(self.new_item_body(request), finished=True)
            saved, = replies
            members = staff.local_snapshot()
            _ = staff.record_path().write_text(replace(members, pending_retire=(other.id,)).encode())
            options = cast(dict[str, object], json.loads(self.new_item_http(query="?page=list").body))
            self.assertEqual(options["page_owner"], keeper.id)
            recipients = cast(list[dict[str, object]], options["recipients"])
            self.assertNotIn(other.id, [row["id"] for row in recipients])
            response = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(response.status, 200, response.body)
            replay = cast(dict[str, object], json.loads(response.body))
            self.assertEqual(replay, {**saved, "version": replay["version"]})

        self.assertEqual(cache.get().records[cast(str, saved["key"])].owner, other.id)
        self.assertEqual(len(investigation.records(other.id)), 1)
        self.assertEqual(the_list.records(other.id), [])
        self.assertEqual(investigation.records(owner.id), [])
        self.assertEqual(the_list.records(owner.id), [])
        row, = the_list.records(keeper.id)
        self.assertEqual(row.owner, other.id)
        assert isinstance(row.report, the_list.ListReport)
        self.assertEqual(row.report.evidence_key, saved["key"])

    @contextmanager
    def lose_list_send_response(self) -> Generator[list[Mapping[str, object]]]:
        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        respond = handler.json_response
        saved: list[Mapping[str, object]] = []

        def lose_first(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object]) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200 and not saved:
                saved.append(fields)
                active.close_connection = True
            else:
                respond(active, status, fields)

        with patch.object(handler, "json_response", lose_first):
            yield saved

    def test_list_draft_with_edited_words_returns_the_item_from_the_lost_reply(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        keeper = self.map_list_recipient(owner.id)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          page="list", request_id="r6-" + uuid4().hex)
        edited = replace(request, words="The edited draft words.")
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message"), self.lose_list_send_response() as replies):
            with self.assertRaises(RemoteDisconnected):
                _ = self.new_item_http(self.new_item_body(request), finished=True)
            saved, = replies
            edited_reply = self.new_item_http(self.new_item_body(edited), finished=True)
            self.assertEqual(edited_reply.status, 409, edited_reply.body)
            self.assertEqual(json.loads(edited_reply.body)["code"], "already_filed")
            invalid = {**asdict(edited), "recipient_id": "", "kind": "invalid", "images": [None] * 5,
                       "capture_key": "invalid", "token": self.server.new_item_token}
            invalid_reply = self.new_item_http(json.dumps(invalid).encode(), finished=True)
            self.assertEqual(invalid_reply.status, 409, invalid_reply.body)
            for reply in (edited_reply, invalid_reply):
                result = cast(dict[str, str], json.loads(reply.body))
                self.assertEqual((result["id"], result["key"]), (saved["id"], saved["key"]))
        original, = investigation.records(owner.id)
        self.assertEqual(original.question, request.words)
        self.assertEqual(the_list.records(owner.id), [])
        row, = the_list.records(keeper.id)
        self.assertEqual(row.owner, owner.id)
        assert isinstance(row.report, the_list.ListReport)
        self.assertEqual(row.report.evidence_key, saved["key"])

    def test_concurrent_list_sends_of_one_draft_file_one_item(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        keeper = self.map_list_recipient(owner.id)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          page="list", request_id="r6-" + uuid4().hex)
        arrived = threading.Barrier(2, timeout=TEST_HANG_GUARD_SECS)
        completed = threading.Barrier(3, timeout=TEST_HANG_GUARD_SECS)
        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        post = handler.new_item_post

        def finish(active: serve.ReviewLinksHandler) -> None:
            try:
                post(active)
            finally:
                _ = completed.wait()

        def send(words: str) -> HttpReply:
            body = self.new_item_body(replace(request, words=words))
            _ = arrived.wait()
            return self.new_item_http(body)

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_message"),
              patch.object(handler, "new_item_post", finish),
              ThreadPoolExecutor(max_workers=2) as workers):
            first, second = tuple(workers.map(send, ("First words.", "Second words.")))
            _ = completed.wait()
        self.assertEqual(sorted((first.status, second.status)), [200, 409])
        first_fields, second_fields = (cast(dict[str, str], json.loads(reply.body)) for reply in (first, second))
        for field in ("id", "key"):
            self.assertEqual(first_fields[field], second_fields[field])
        conflict = first_fields if first.status == 409 else second_fields
        self.assertEqual(conflict["code"], "already_filed")
        original, = investigation.records(owner.id)
        self.assertEqual(original.id, first_fields["id"])
        self.assertEqual(the_list.records(owner.id), [])
        row, = the_list.records(keeper.id)
        self.assertEqual(row.owner, owner.id)
        assert isinstance(row.report, the_list.ListReport)
        self.assertEqual(row.report.evidence_key, first_fields["key"])

    def test_list_retry_recovers_delivery_after_the_capture_expires(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        morty = self.map_list_recipient(owner.id)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          page="list", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        server = self.server
        key = server.page_captures.start(live_capture(replace(FIXTURE_CAPTURE, place=list_page.PAGE_PATH)))
        image = new_item_dialog.PageScreenshot(base64.b64decode(PNG), new_item_dialog.PageViewport(876, 640, True))
        _ = server.page_captures.complete(key, image)
        body = json.dumps({**asdict(request), "token": server.new_item_token, "capture_key": key}).encode()

        with (patch.object(server, "review_cache", cache),
              patch.object(server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff") as deliver):
            with patch.object(review_actions, "prepare_submission_deliveries", side_effect=OSError("Delivery setup stopped.")):
                failed = self.new_item_http(body, finished=True)
            self.assertEqual(failed.status, 503, failed.body)
            original, = investigation.records(owner.id)
            self.assertEqual(the_list.records(owner.id), [])
            deliver.assert_not_called()
            with patch.object(server, "page_captures", serve.PageCaptures(self.root / ".review-link-empty-captures")):
                retry = self.new_item_http(body, finished=True)
                self.assertEqual(retry.status, 200, retry.body)
                saved = cast(dict[str, str], json.loads(retry.body))
                self.assertEqual(self.new_item_http(body, finished=True).status, 200)
                replacement = server.page_captures.start(live_capture(replace(FIXTURE_CAPTURE, place=list_page.PAGE_PATH)))
                _ = server.page_captures.complete(replacement, image)
                changed = json.dumps({**asdict(request), "token": server.new_item_token,
                                      "capture_key": replacement}).encode()
                conflict = self.new_item_http(changed, finished=True)
                self.assertEqual(conflict.status, 409, conflict.body)
                fields = cast(dict[str, object], json.loads(conflict.body))
                self.assertEqual((fields["code"], fields["key"]), ("already_filed", saved["key"]))
            deliver.assert_called_once()

        self.assertEqual(saved["id"], original.id)
        row, = the_list.records(morty.id)
        assert isinstance(row.report, the_list.ListReport)
        self.assertEqual((row.number, row.report.evidence_key), (saved["list_number"], saved["key"]))
        self.assertEqual(the_list.records(owner.id), [])
        self.assertEqual(investigation.records(owner.id), [original])
        self.assertEqual(self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
            {"key": saved["key"], "id": review_submissions.PAGE_SCREENSHOT.id})),
            HttpReply(200, "image/png", image.png))

        without_preview = replace(request, request_id="r6-" + uuid4().hex, words="Check the other record.")
        with (patch.object(server, "review_cache", cache),
              patch.object(server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            first = self.new_item_http(self.new_item_body(without_preview), finished=True)
            self.assertEqual(first.status, 200, first.body)
            expired = json.dumps({**asdict(without_preview), "token": server.new_item_token,
                                  "capture_key": without_preview.request_id + uuid4().hex}).encode()
            retry = self.new_item_http(expired, finished=True)
            self.assertEqual(retry.status, 409, retry.body)
            fields = cast(dict[str, object], json.loads(retry.body))
            self.assertEqual((fields["code"], fields["key"]), ("already_filed", json.loads(first.body)["key"]))
            send.assert_called_once()
        self.assertEqual(len(investigation.records(owner.id)), 2)
        self.assertEqual(len(the_list.records(morty.id)), 2)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_shared_dialog_opens_from_all_eleven_served_console_pages(self) -> None:
        from scripts.disks import disks_page
        from scripts.review_links.test_new_item_dialog import DialogFixture, capture_dialogs

        owner = fixture_member("producer", name="console-owner")
        poc = self.root.parent / placement_disk.PAGE_NAME
        _ = poc.write_bytes(change_page.document("<h1>placement_disk</h1>"))
        _ = write_config_fixture(conf.path("console"), "".join(
            f"page.{page}.owner={owner.id}\n" for page in sorted(page_frame.OWNER_PAGES)) + f"placement_disk.file={poc}\n")
        for name, leaf in (("aws_page", aws_page.PAGE_NAME), ("disks", disks_page.PAGE_NAME),
                           ("memory_feed", memory_files.PAGE_NAME)):
            folder = self.root / name
            folder.mkdir()
            _ = write_config_fixture(conf.path(name), f"output_folder={folder}\n")
            _ = (folder / leaf).write_bytes(change_page.document(f"<h1>{name}</h1>"))
        _ = (self.root / "aws_page" / machines_page.PAGE_NAME).write_bytes(change_page.document("<h1>aws_machines</h1>"))
        _ = change_page.console_folder(self.root)
        document = change_page.document("<h1>Console page</h1>")
        pages = {
            "accounts": accounts_page.PAGE_PATH,
            "aws": f"/aws_page/{aws_page.PAGE_NAME}",
            "aws_machines": f"/aws_page/{machines_page.PAGE_NAME}",
            "builds": f"/memory_feed/{memory_files.PAGE_NAME}",
            "disks": f"/disks/{disks_page.PAGE_NAME}",
            "images": images.PAGE_PATH,
            "list": list_page.PAGE_PATH,
            "placement_disk": placement_disk.PAGE_PATH,
            "rebuilds": f"/console/{change_page.REBUILDS_NAME}",
            "review": review_page.PAGE_PATH,
            "studio": studio_page.PAGE_PATH,
        }
        probe = b"""<script>
(async ()=>{
 const failures=[];
 try {
  const buttons=document.querySelectorAll('[data-owner-new]');
  const dialogs=document.querySelectorAll('#review-new-item');
  if(buttons.length!==1 || dialogs.length!==1) throw new Error('Expected one button and one dialog.');
  buttons[0].click();
  if(!dialogs[0].matches(':modal')) throw new Error('The owner button did not open the dialog.');
  const checked=dialogs[0].querySelector('[name="kind"]:checked');
  if(checked?.value!=='bug') throw new Error('The dialog did not select Bug.');
  dialogs[0].querySelector('[data-cancel]').click();
  if(dialogs[0].open) throw new Error('Cancel did not close the dialog.');
 } catch(error) { failures.push(String(error)); }
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
 parent.postMessage('finished',location.origin);
})();
</script>"""
        self.assertEqual(pages.keys(), page_frame.OWNER_PAGES)
        fixtures: dict[int, DialogFixture] = {}
        documents: dict[int, bytes] = {}
        with (patch.object(accounts_page, "render_with_facts", return_value=accounts_page.AccountsRender(document, 0, 0)),
              patch.object(change_browser, "render_rebuilds", return_value=document)):
            for index, (page, path) in enumerate(pages.items(), start=800):
                with self.subTest(page=page):
                    response = self.request(path)
                    if page == "list":
                        self.assertEqual(response.status, 303)
                        self.assertEqual(response.headers["location"], studio_page.PAGE_PATH)
                        response = self.request(response.headers["location"])
                    self.assertEqual(response.status, 200, response.body)
                    # The Studio document keeps the List New item flow.
                    owner_page = serve.CONSOLE_DOCUMENTS.get(path, page)
                    self.assertIn(f'data-page-owner="{owner_page}"'.encode(), response.body)
                    label = "New item" if owner_page == "list" else f"New item for {owner.name}"
                    self.assertIn(f'aria-label="{label}"'.encode(), response.body)
                    documents[index] = response.body.replace(b"</body>", probe + b"</body>")
                    fixtures[index] = DialogFixture(self.root)
        self.assertEqual(len(documents), len(pages))
        capture_dialogs(self.root.parent / "owner-dialogs.png", fixtures, pages=documents)
        for page, fixture in zip(pages, fixtures.values(), strict=True):
            with self.subTest(page=page):
                self.assertEqual(fixture.results, [])

    def test_placement_disk_page_reads_its_file_on_each_request(self) -> None:
        owner = fixture_member("producer", name="console-owner")
        poc = self.root.parent / placement_disk.PAGE_NAME
        _ = write_config_fixture(conf.path("console"), f"page.placement_disk.owner={owner.id}\nplacement_disk.file={poc}\n")
        missing = self.request(placement_disk.PAGE_PATH)
        self.assertEqual(missing.status, 503, missing.body)
        self.assertIn(b"The Placement disk POC page is not available.", missing.body)
        # The real page has an empty scene main and its heading in the panel after it.
        for heading in (b"First draft", b"Second draft"):
            with self.subTest(heading=heading):
                _ = poc.write_bytes(b'<!doctype html><html><head><title>POC</title></head><body><main id="stage"></main>'
                                    + b'<aside id="panel"><h1>' + heading + b'</h1></aside></body></html>')
                response = self.request(placement_disk.PAGE_PATH)
                self.assertEqual(response.status, 200, response.body)
                self.assertNotIn("content-security-policy", response.headers)
                self.assertIn(b'<main id="stage"></main>', response.body)
                self.assertIn(b'<aside id="panel"><div class="page-top">'
                              + b'<div class="page-heading-actions" data-page-actions>', response.body)
                self.assertIn(b'</div></div><div class="page-heading"><h1>' + heading + b'</h1></div></div>'
                              + page_frame.HEADING_MEASURE.encode() + b'</aside>', response.body)
                self.assertIn(b'data-page-owner="placement_disk"', response.body)

    def test_placement_disk_file_expands_the_home_folder(self) -> None:
        home = self.root.parent / "home"
        _ = write_config_fixture(conf.path("console"), "placement_disk.file=~/poc/page.html\n")
        with patch.dict(os.environ, {"HOME": str(home)}):
            self.assertEqual(placement_disk.source(), home / "poc" / "page.html")
        _ = write_config_fixture(conf.path("console"), "placement_disk.file=~no-such-user-fixture/page.html\n")
        with self.assertRaises(ValueError):
            _ = placement_disk.source()

    def test_page_owner_dialog_files_a_proposal_with_its_chosen_assignee(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        producer = fixture_member("producer", name="producer")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.PROPOSAL, producer.id),
                          page="review", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.PRODUCER,
                          assignment=new_item_dialog.ChosenAssignee(owner.id))

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message")):
            response = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(response.status, 200, response.body)
        saved = cast(dict[str, str], json.loads(response.body))
        item = cache.get().records[saved["key"]]
        self.assertEqual((item.owner, item.type), (producer.id, review_items.ReviewType.PROPOSAL))
        details = review_items.submission_origin(item)
        assert isinstance(details, new_item_dialog.ReviewSubmission)
        self.assertEqual(details.page, "review")
        self.assertEqual(details.assignment, request.assignment)

    def test_page_owner_dialog_files_for_the_selected_recipient(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        other = fixture_member("producer", name="another-recipient")
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, other.id),
                          page="review", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            response = self.new_item_http(self.new_item_body(request), finished=True)
            send.assert_called_once_with(f"session:{other.current_session}", change_page.SENDER, ANY)
        self.assertEqual(response.status, 200, response.body)
        saved = cast(dict[str, str], json.loads(response.body))
        item = cache.get().records[saved["key"]]
        self.assertEqual((item.owner, item.type), (other.id, review_items.ReviewType.INVESTIGATION))
        filed, = investigation.records(other.id)
        self.assertEqual(filed.question, request.words)
        row, = the_list.records(keeper.id)
        self.assertEqual((row.number, row.owner), (saved["list_number"], other.id))
        assert isinstance(row.report, the_list.ListReport)
        self.assertEqual(row.report.evidence_key, saved["key"])
        self.assertEqual(investigation.records(owner.id), [])

    def held_http(self, method: str, path: str, body: bytes | None = None, *,
                  headers: dict[str, str] | None = None) -> tuple[int, str, dict[str, object]]:
        """Send one request from the console origin and return its status, hold header, and JSON fields."""
        host = f"127.0.0.1:{self.port}"
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            connection.request(method, path, body, {"Host": host, "Origin": f"http://{host}",
                                                    "Content-Type": "application/json", **(headers or {})})
            response = connection.getresponse()
            body = response.read()
            json_answer = (response.getheader("Content-Type") or "").startswith("application/json")
            return (response.status, response.getheader("X-Send-Hold", ""),
                    cast(dict[str, object], json.loads(body)) if json_answer and body else {})
        finally:
            connection.close()
            self.finish_new_item_posts()

    def hold_states(self) -> list[str]:
        """Return the state of each saved hold file."""
        return [cast(send_hold.HoldFile, json.loads(path.read_text(encoding="utf-8")))["state"]
                for path in sorted((self.root / send_hold.HOLD_FOLDER).glob("*.json"))]

    def held_new_item(self) -> tuple[test_review_page.ReviewPageTests, staff.StaffRow, bytes]:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        other = fixture_member("producer", name="another-recipient")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, other.id),
                          page="review", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        return case, other, self.new_item_body(request)

    def test_a_held_new_item_waits_for_undo_time_then_files_once(self) -> None:
        case, other, body = self.held_new_item()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(send_hold, "RELEASE_GRACE_SECONDS", 0.0),
              capture_sender("send_message") as send):
            status, hold, fields = self.held_http("POST", review_page.NEW_ITEM_PATH, body,
                                                  headers={send_hold.HOLD_HEADER: "1"})
            self.assertEqual((status, hold, fields["seconds"]), (202, "held", 1), fields)
            hold_id = cast(str, fields["hold"])
            self.assertEqual(investigation.records(other.id), [])
            send.assert_not_called()
            status, hold, fields = self.held_http("GET", f"{send_hold.HOLD_PATH}/{hold_id}")
            self.assertEqual((status, hold), (200, ""), fields)
            send.assert_called_once_with(f"session:{other.current_session}", change_page.SENDER, ANY)
        self.assertIn(cast(str, fields["key"]), cache.get().records)
        self.assertEqual(len(investigation.records(other.id)), 1)
        # A browser that lost the answer reads the same result again; an Undo is now too late.
        self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{hold_id}")[::2], (200, fields))
        self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{hold_id}/undo")[::2],
                         (409, {"outcome": "already sent"}))
        self.assertEqual(self.held_http("HEAD", f"{send_hold.HOLD_PATH}/{hold_id}")[0], 405)

    def test_a_closed_page_sends_a_held_new_item_at_once(self) -> None:
        case, other, body = self.held_new_item()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            status, _, fields = self.held_http("POST", review_page.NEW_ITEM_PATH, body,
                                               headers={send_hold.HOLD_HEADER: "1"})
            self.assertEqual(status, 202, fields)
            hold = f"{send_hold.HOLD_PATH}/{fields['hold']}"
            self.assertEqual(self.held_http("POST", hold + "/send")[0], 200)
            status, _, fields = self.held_http("GET", hold)
            self.assertEqual(status, 200, fields)
            self.assertEqual(self.held_http("POST", hold + "/send")[0], 409)
            send.assert_called_once_with(f"session:{other.current_session}", change_page.SENDER, ANY)
        self.assertEqual(len(investigation.records(other.id)), 1)

    def test_a_retried_post_reuses_the_hold(self) -> None:
        case, other, body = self.held_new_item()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request_id = send_hold.new_hold_id()
        result = f"{send_hold.HOLD_PATH}/{request_id}"
        headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: request_id}
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            first = self.held_http("POST", review_page.NEW_ITEM_PATH, body, headers=headers)
            self.assertEqual(first, (202, "held", {"hold": request_id, "seconds": 60}))
            repeated = self.held_http("POST", review_page.NEW_ITEM_PATH, body, headers=headers)
            self.assertEqual((repeated[0], repeated[1], repeated[2]["hold"]), (202, "held", request_id))
            self.assertEqual(self.hold_states(), ["pending"])
            self.assertEqual(self.held_http("POST", result + "/send")[0], 200)
            self.assertEqual(self.held_http("GET", result)[0], 200)
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
            repeated = self.held_http("POST", review_page.NEW_ITEM_PATH, body, headers=headers)
            self.assertEqual((repeated[0], repeated[1], repeated[2]["hold"]), (202, "held", request_id))
            self.assertEqual(self.hold_states(), ["released"])
            send.assert_called_once()
        self.assertEqual(len(investigation.records(other.id)), 1)

    def test_a_retried_hold_reports_the_remaining_undo_time(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        request_id = send_hold.new_hold_id()
        headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: request_id}
        body = b"outcome=works"
        started = now = time.time()
        with patch.object(send_hold, "time", Mock(wraps=time, time=lambda: now)):
            first = self.held_http("POST", review_page.PAGE_PATH, body, headers=headers)
            self.assertEqual(first, (202, "held", {"hold": request_id, "seconds": 60}))
            now = started + 42.5
            repeated = self.held_http("POST", review_page.PAGE_PATH, body, headers=headers)
            self.assertEqual(repeated, (202, "held", {"hold": request_id, "seconds": 17.5}))
            now = started + 60
            repeated = self.held_http("POST", review_page.PAGE_PATH, body, headers=headers)
            self.assertEqual(repeated, (202, "held", {"hold": request_id, "seconds": 0}))
            undo = f"{send_hold.HOLD_PATH}/{request_id}/undo"
            self.assertEqual(self.held_http("POST", undo)[0], 200)

    def test_an_undone_new_item_is_never_filed_or_sent(self) -> None:
        case, other, body = self.held_new_item()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            status, _, fields = self.held_http("POST", review_page.NEW_ITEM_PATH, body,
                                               headers={send_hold.HOLD_HEADER: "1"})
            self.assertEqual(status, 202, fields)
            hold_id = cast(str, fields["hold"])
            undo = f"{send_hold.HOLD_PATH}/{hold_id}/undo"
            refused = self.held_http("POST", undo, headers={"Origin": "https://elsewhere.invalid"})
            self.assertEqual(refused[0], 403)
            with patch.object(send_hold, "write_text_atomic", side_effect=OSError("disk full")), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.held_http("POST", undo)[::2],
                                 (503, {"reason": "The undo failed. The send can still leave."}))
            self.assertEqual(self.hold_states(), ["pending"])
            self.assertEqual(self.held_http("POST", undo)[::2], (200, {"outcome": "undone"}))
            # A repeated Undo, after a lost answer, still says undone.
            self.assertEqual(self.held_http("POST", undo)[::2], (200, {"outcome": "undone"}))
            result = f"{send_hold.HOLD_PATH}/{hold_id}"
            self.assertEqual(self.held_http("GET", result, headers={"Origin": "https://elsewhere.invalid"})[0], 403)
            self.assertEqual(self.held_http("GET", result)[::2],
                             (404, {"reason": "This send was undone.", "hold_state": "undone"}))
            self.assertEqual(self.request(result).headers.get("x-send-hold-outcome"), "undone")
            missing = self.request(f"{send_hold.HOLD_PATH}/{send_hold.new_hold_id()}")
            self.assertEqual((missing.status, missing.headers.get("x-send-hold-outcome")), (404, "missing"))
            send.assert_not_called()
        self.assertEqual(investigation.records(other.id), [])
        self.assertEqual(self.hold_states(), ["undone"])
        self.assertEqual(self.request(f"/{send_hold.HOLD_FOLDER}/{hold_id}.json").status, 404)

    def test_held_list_new_item_files_before_its_notice_and_reuses_the_result(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        _ = conf.path("producer_map").write_text(f"{owner.id} = {morty.id}\n", encoding="utf-8")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          page="list", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        body = self.new_item_body(request)
        marked = {send_hold.HOLD_HEADER: "1"}
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              new_item_notice_log(self.root, morty.id) as notices):
            status, _, fields = self.held_http("POST", review_page.NEW_ITEM_PATH, body, headers=marked)
            self.assertEqual(status, 202, fields)
            self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{fields['hold']}/undo")[0], 200)
            self.assertEqual(the_list.records(morty.id), [])
            self.assertEqual(investigation.records(owner.id), [])
            self.assertEqual(read_new_item_notices(notices), [])

            status, _, fields = self.held_http("POST", review_page.NEW_ITEM_PATH, body, headers=marked)
            self.assertEqual(status, 202, fields)
            hold = f"{send_hold.HOLD_PATH}/{fields['hold']}"
            self.assertEqual(self.held_http("POST", hold + "/send")[0], 200)
            status, _, saved = self.held_http("GET", hold)
            self.assertEqual(status, 200, saved)
            row, = the_list.records(morty.id)
            assert isinstance(row.report, the_list.ListReport)
            self.assertEqual((saved["list_number"], saved["key"]), (row.number, row.report.evidence_key))
            notice, = read_new_item_notices(notices)
            self.assertEqual(notice["rows"], [row.id])
            self.assertIn(the_list.summary_title_request(row.id), notice["words"])

            status, _, retry = self.held_http("POST", review_page.NEW_ITEM_PATH, body)
            self.assertEqual(status, 200, retry)
            self.assertEqual(retry, saved | {"version": retry["version"]})
            self.assertEqual(the_list.records(morty.id), [row])
            self.assertEqual(len(investigation.records(owner.id)), 1)
            self.assertEqual(read_new_item_notices(notices), [notice])

    def test_each_console_send_path_holds_a_marked_send_and_no_other_path_does(self) -> None:
        marked = {send_hold.HOLD_HEADER: "1"}
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        _ = self.enterContext(patch.object(change_browser, "browser_manifest", return_value=("token", "")))
        browser = f"/{change_page.CONSOLE_FOLDER}/changes.html"
        for path in (review_page.PAGE_PATH, list_page.PAGE_PATH, images.PAGE_PATH, review_page.NEW_ITEM_PATH, browser):
            with self.subTest(path=path), patch.object(serve.ReviewLinksHandler, "_write_post") as write:
                status, hold, fields = self.held_http("POST", path, b"outcome=works", headers=marked)
                self.assertEqual((status, hold), (202, "held"), fields)
                write.assert_not_called()
                undo = f"{send_hold.HOLD_PATH}/{fields['hold']}/undo"
                self.assertEqual(self.held_http("POST", undo)[::2], (200, {"outcome": "undone"}))
        status, hold, _ = self.held_http("POST", serve.QUEUE_MOVE_PATH, b"{}", headers=marked)
        self.assertNotEqual((status, hold), (202, "held"))
        status, hold, _ = self.held_http("POST", "/z12345/notes.html", b"{}", headers=marked)
        self.assertNotEqual((status, hold), (202, "held"))
        self.assertEqual(self.held_http("POST", review_page.PAGE_PATH + "?x=1", b"words", headers=marked)[0], 403)
        self.assertEqual(self.held_http("POST", review_page.PAGE_PATH, b"", headers=marked)[0], 400)
        self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/not-an-id/undo")[0], 404)
        self.assertEqual(set(self.hold_states()), {"undone"})

    def test_studio_holds_a_signed_tell_until_undo(self) -> None:
        morty, item = self.list_keeper_item("A Studio item")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))))
        request, token = list_page.signed_item_request(list_page.ListRecord(morty.id, item), list_page.form_secret(self.root))
        body = urlencode({"keeper": morty.id, "id": item.id, "request": request, "token": token,
                          "action": "tell", "words": "Check the Studio item.", "until": ""}).encode()
        with patch.object(list_page, "deliver") as deliver:
            status, hold, fields = self.held_http("POST", studio_page.PAGE_PATH, body, headers={
                send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual((status, hold), (202, "held"), fields)
            self.assertEqual(the_list.load(morty.id, item.id), item)
            undo = f"{send_hold.HOLD_PATH}/{fields['hold']}/undo"
            self.assertEqual(self.held_http("POST", undo)[::2], (200, {"outcome": "undone"}))
        deliver.assert_not_called()
        self.assertEqual(the_list.load(morty.id, item.id), item)

    def raw_held_post(self, headers: list[str], body: bytes) -> bytes:
        """Send one marked Review POST with these extra header lines, end the send side, and return the answer."""
        host = f"127.0.0.1:{self.port}"
        lines = [f"POST {review_page.PAGE_PATH} HTTP/1.1", f"Host: {host}", f"Origin: http://{host}",
                 f"{send_hold.HOLD_HEADER}: 1", "Content-Type: application/x-www-form-urlencoded", *headers]
        answer = b""
        with socket.create_connection(("127.0.0.1", self.port), timeout=TEST_HANG_GUARD_SECS) as connection:
            connection.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
            connection.shutdown(socket.SHUT_WR)
            while chunk := connection.recv(65536):
                answer += chunk
        return answer

    def test_a_marked_send_without_one_exact_size_is_refused_and_not_held(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        # The first three are refused before the body is read, so they send no body.
        for case, headers, body, reason in (
            ("two sizes", ["Content-Length: 5", "Content-Length: 5"], b"", b"The send has no valid size."),
            ("chunked", ["Content-Length: 5", "Transfer-Encoding: chunked"], b"", b"The send has no valid size."),
            ("too large", [f"Content-Length: {serve.HELD_SEND_LIMIT + 1}"], b"", b"The send is empty or too large."),
            ("short body", ["Content-Length: 100"], b"words", b"The send is incomplete."),
        ):
            with self.subTest(case=case):
                answer = self.raw_held_post(headers, body)
                self.assertEqual(answer.split(b" ", 2)[1], b"400", answer[:300])
                self.assertIn(reason, answer)
        self.assertEqual(list((self.root / send_hold.HOLD_FOLDER).glob("*.json")), [])

    def test_a_held_review_answer_leaves_after_the_undo_time_with_its_normal_answer(self) -> None:
        case = self.review_fixture(changes=1)
        key = "page-owner/C1"
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        form = case.card_body(cache.get(), key, "works", "The held answer.")
        marked = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(send_hold, "RELEASE_GRACE_SECONDS", 0.0),
              patch.object(cache, "save", wraps=cache.save) as save):
            status, hold, fields = self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=marked)
            self.assertEqual((status, hold, fields["seconds"]), (202, "held", 1), fields)
            save.assert_not_called()
            self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)
            status, hold, answer = self.held_http("GET", f"{send_hold.HOLD_PATH}/{fields['hold']}")
            self.assertEqual((status, hold), (200, ""), answer)
            self.assertTrue({"answer", "version", "delivery_pending"} <= answer.keys(), answer)
            self.assertIs(answer["words_saved"], True)
            self.assertTrue(self.review_posts.wait_until_none_run())
            save.assert_called_once()
        rows = {row["#"]: row for row in change_review.review_rows(case.fixture.review_list)}
        self.assertEqual(rows["C1"]["Verdict"], "works: The held answer.")

    def test_a_held_review_answer_reports_a_delivery_failure_after_saving(self) -> None:
        case = self.review_fixture(changes=1)
        keeper = fixture_member('producer', name='morty')
        key = "page-owner/C1"
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        form = case.card_body(cache.get(), key, "not works", "The proof failed.")
        marked = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(send_hold, "RELEASE_GRACE_SECONDS", 0.0),
              patch.object(change_page, "send_to_staff", side_effect=OSError("The owner is offline."))):
            status, hold, fields = self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=marked)
            self.assertEqual((status, hold), (202, "held"))
            status, hold, answer = self.held_http("GET", f"{send_hold.HOLD_PATH}/{fields['hold']}")
            self.assertEqual((status, hold, answer.get("answer")), (200, "", "not works: The proof failed."))
            self.assertEqual(answer.get("send_failure"), "Delivery failed: The owner is offline.")
            self.assertFalse(answer["delivery_pending"])
            self.assertIs(answer["words_saved"], True)
        rows = {row["#"]: row for row in change_review.review_rows(case.fixture.review_list)}
        self.assertEqual(rows["C1"]["Verdict"], "not works: The proof failed.")
        item, = the_list.records(keeper.id)
        assert isinstance(item.report, the_list.ListReport)
        self.assertEqual((item.report.kind, item.report.words), (the_list.ReportKind.CHANGE, 'The proof failed.'))

    def test_list_owner_control_and_sends_use_the_configured_producer(self) -> None:
        case = self.review_fixture()
        default = case.ready_submission_recipient()
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\npage.studio.owner={morty.id}\nowner.default={default.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        listing = self.request(studio_page.PAGE_PATH)
        self.assertEqual(listing.status, 200)
        self.assertIn(b'data-page-owner="studio"', listing.body)
        self.assertNotIn(b'data-list-new', listing.body)
        self.assertEqual(listing.body.count(b'data-owner-new aria-label='), 1)
        owner_control = listing.body.partition(b'data-page-owner="studio">')[2].partition(b"</div>")[0]
        self.assertRegex(owner_control, rb'data-color-text="role.producer"[^>]*>morty</span>')
        self.assertIn(b'aria-label="New item"', owner_control)
        self.assertEqual(listing.body.count(b'<dialog id="review-new-item"'), 1)
        options = self.new_item_http(query="?page=studio")
        self.assertEqual(options.status, 200)
        fields = cast(dict[str, object], json.loads(options.body))
        expected = [{"id": morty.id, "name": "morty", "proposal": True},
                    {"id": default.id, "name": default.name, "proposal": True}]
        self.assertEqual(fields["page_owner"], morty.id)
        self.assertCountEqual(cast(list[dict[str, object]], fields["recipients"]), expected)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\npage.studio.owner={default.id}\nowner.default={default.id}\n")
        current_options = cast(dict[str, object], json.loads(self.new_item_http(query="?page=studio").body))
        self.assertEqual(current_options["page_owner"], default.id)
        self.assertCountEqual(cast(list[dict[str, object]], current_options["recipients"]), expected)
        legacy_options = cast(dict[str, object], json.loads(self.new_item_http(query="?page=list").body))
        self.assertEqual(legacy_options["page_owner"], morty.id)

        producer = fixture_member("producer", name="list-producer")
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            legacy = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, default.id),
                             page="list", request_id="r6-" + uuid4().hex)
            reply = self.new_item_http(self.new_item_body(legacy), finished=True)
            self.assertEqual((reply.status, json.loads(reply.body)), (400, {"error": "Pick a producer."}))
            self.assertEqual(the_list.records(morty.id), [])
            send.assert_not_called()

            _ = write_config_fixture(conf.path("console"), f"page.list.owner={producer.id}\n")
            cases = (
                (new_item_dialog.SubmissionKind.QUESTION, review_items.ReviewType.QUESTION, morty),
                (new_item_dialog.SubmissionKind.INVESTIGATION, review_items.ReviewType.INVESTIGATION, morty),
                (new_item_dialog.SubmissionKind.BUG, review_items.ReviewType.BUG, morty),
                (new_item_dialog.SubmissionKind.BUG, review_items.ReviewType.BUG, producer),
            )
            for kind, review_type, recipient in cases:
                with self.subTest(kind=kind, recipient=recipient.name):
                    send.reset_mock()
                    request = replace(case.submission_request(kind, recipient.id), page="list")
                    if kind != new_item_dialog.SubmissionKind.BUG:
                        request = replace(request, request_id="r2-" + uuid4().hex)
                    body = self.new_item_body(request)
                    response = self.new_item_http(body, finished=True)
                    self.assertEqual(response.status, 200, response.body)
                    saved = cast(dict[str, str], json.loads(response.body))
                    item = cache.get().records[saved["key"]]
                    self.assertEqual((item.owner, item.type), (recipient.id, review_type))
                    retry = self.new_item_http(body, finished=True)
                    self.assertEqual(retry.status, 200, retry.body)
                    repeated = cast(dict[str, str], json.loads(retry.body))
                    self.assertEqual(repeated, saved | {"version": repeated["version"]})
                    number = saved["list_number"]
                    row = the_list.load(producer.id, f"L{number}")
                    self.assertEqual((row.owner, row.producer), (recipient.id, recipient.id))
                    if kind == new_item_dialog.SubmissionKind.QUESTION:
                        self.assertEqual(row.reviews, (saved["key"],))
                    else:
                        assert isinstance(row.report, the_list.ListReport)
                        self.assertEqual(row.report.evidence_key, saved["key"])
                    send.assert_called_once_with(f"session:{recipient.current_session}", change_page.SENDER, ANY)
        self.assertEqual(the_list.records(morty.id), [])

    def test_new_item_command_files_through_the_handler_and_makes_its_list_item(self) -> None:
        _ = self.check_new_item_command()

    def test_new_item_command_files_a_proposal_for_its_producer(self) -> None:
        _ = self.check_new_item_command(kind=new_item.ItemType.PROPOSAL, review_type=review_items.ReviewType.PROPOSAL,
                                        words="frame time graph", filed_words="frame time graph")

    def test_feedback_command_notifies_the_recipient_and_files_an_investigation(self) -> None:
        words = "The queue chart is easy to read."
        _ = self.check_new_item_command(kind=new_item.ItemType.FEEDBACK, review_type=review_items.ReviewType.INVESTIGATION,
                                        words=words, filed_words=words)

    def test_new_item_command_reuses_the_draft_after_a_lost_reply(self) -> None:
        for change_mapping in (False, True):
            with self.subTest(change_mapping=change_mapping), self.lose_list_send_response() as responses:
                item = self.check_new_item_command(fail_retry=True, change_mapping=change_mapping)
                first, = responses
                self.assertEqual(first["list_number"], item.number)
                assert isinstance(item.report, the_list.ListReport)
                self.assertEqual(first["key"], item.report.evidence_key)

    def test_prefixed_commands_file_the_list_title_at_the_word_limit(self) -> None:
        first_line = "Show the next check in the row."
        words = first_line + "\n" + "x" * (new_item_dialog.MAX_WORDS_LENGTH - len(first_line) - 1)
        for kind in (new_item.ItemType.ENHANCEMENT, new_item.ItemType.FEATURE, new_item.ItemType.JOB):
            with self.subTest(kind=kind):
                _ = self.check_new_item_command(kind=kind, review_type=review_items.ReviewType.INVESTIGATION,
                                                words=words, filed_words=f"{kind.capitalize()}: {words}")

    def test_job_command_refuses_a_saved_recipient_who_is_a_showrunner(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        address = for_you.ConsoleAddress("127.0.0.1", self.port)
        words = "Check the chart."
        session = "another-session"
        path = new_item.draft_path(address, session, owner.id, new_item.ItemType.JOB, words)
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(f"r6-{uuid4().hex}\n{owner.id}\n")
        with (patch.object(self.server, "review_cache", cache),
              patch.object(for_you, "console_address", return_value=address),
              patch("platform.system", return_value="Linux"),
              capture_sender("send_message") as send, redirect_stdout(StringIO()) as output,
              redirect_stderr(StringIO()) as errors):
            code = new_item.main(["job", owner.name, words, "--session", session])
            self.finish_new_item_posts()
        self.assertEqual((code, output.getvalue()), (new_item.Outcome.FAILED, ""))
        self.assertIn("new_item: Pick a producer.", errors.getvalue().splitlines())
        self.assertFalse(path.exists())
        self.assertEqual(investigation.records(owner.id), [])
        self.assertEqual(the_list.records(morty.id), [])
        send.assert_not_called()

    def test_prefixed_commands_reuse_the_draft_after_a_lost_reply(self) -> None:
        words = "Show the next check in the row."
        for kind in (new_item.ItemType.ENHANCEMENT, new_item.ItemType.FEATURE, new_item.ItemType.JOB):
            with self.subTest(kind=kind), self.lose_list_send_response() as responses:
                item = self.check_new_item_command(
                    fail_retry=True, kind=kind, review_type=review_items.ReviewType.INVESTIGATION,
                    words=words, filed_words=f"{kind.capitalize()}: {words}")
                first, = responses
                evidence_key = item.report.evidence_key if isinstance(item.report, the_list.ListReport) else item.reviews[0]
                self.assertEqual((first["list_number"], first["key"]), (item.number, evidence_key))

    def test_new_item_command_reuses_a_draft_filed_without_a_notice(self) -> None:
        with self.lose_list_send_response() as responses:
            item = self.check_new_item_command(fail_retry=True, legacy_notice=True)
        first, = responses
        assert isinstance(item.report, the_list.ListReport)
        self.assertEqual((first["list_number"], first["key"]), (item.number, item.report.evidence_key))

    def test_new_item_command_saves_the_link_with_the_row(self) -> None:
        with patch.object(the_list, "link", side_effect=OSError("No space left on device")) as link:
            item = self.check_new_item_command()
        link.assert_not_called()
        assert isinstance(item.report, the_list.ListReport)
        evidence = investigation.list_evidence_record(item.report.evidence_key)
        destination = evidence.list_destination
        assert isinstance(destination, investigation.ListDestination)
        self.assertEqual(the_list.load(destination.keeper, f"L{destination.number}"), item)

    def check_new_item_command(
        self, *, fail_retry: bool = False, change_mapping: bool = False, kind: new_item.ItemType = new_item.ItemType.BUG,
        review_type: review_items.ReviewType = review_items.ReviewType.BUG,
        words: str = "The frame time graph has a gap.", filed_words: str = "The frame time graph has a gap.",
        legacy_notice: bool = False,
    ) -> the_list.ListItem:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        unit = case.fixture.unit
        morty = fixture_member("producer", name="morty")
        producer = fixture_member("producer", name="bob")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        _ = conf.path("producer_map").write_text(f"{owner.id} = {producer.id}\n", encoding="utf-8")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        output, errors = StringIO(), StringIO()
        exchange = new_item.exchange
        posts: list[object] = []
        authority_snapshot = staff.authority_snapshot
        locked = case.status.locked
        list_locked = record_store.NumberedRecords.locked
        locks = threading.local()
        in_lock_reads: list[tuple[bool, bool]] = []

        @contextmanager
        def track_delivery_lock() -> Generator[None]:
            with locked():
                locks.delivery = True
                try:
                    yield
                finally:
                    locks.delivery = False

        @contextmanager
        def track_list_lock(store: record_store.NumberedRecords, *,
                            check: Callable[[], object] | None = None) -> Generator[None]:
            with list_locked(store, check=check):
                if store.collection != "list":
                    yield
                    return
                locks.list = True
                try:
                    yield
                finally:
                    locks.list = False

        def read_staff() -> staff.StaffSnapshot:
            list_held = bool(getattr(locks, "list", False))
            delivery_held = bool(getattr(locks, "delivery", False))
            if list_held or delivery_held:
                in_lock_reads.append((list_held, delivery_held))
            return authority_snapshot()

        def post(address: for_you.ConsoleAddress, method: Literal["GET", "POST"], target: str,
                 body: bytes = b"") -> new_item.ServerReply:
            if method == "POST":
                fields = cast(dict[str, object], json.loads(body))
                posts.append(fields["request_id"])
                if fail_retry and len(posts) == 2:
                    raise new_item.ServerUnavailable("The automatic retry could not connect.")
                if not fail_retry and len(posts) == 1:
                    fields["recipient_id"] = owner.id
                    body = json.dumps(fields).encode()
                if legacy_notice and len(posts) == 1:
                    _ = fields.pop("notice")
                    body = json.dumps(fields).encode()
                    session = "another-session"
                    scope = new_item.draft_scope(address, session, kind, words)
                    path, = scope.glob("*.draft")
                    legacy = new_item.draft_path(address, session, unit.id, kind, words, legacy=True)
                    _ = legacy.write_text("\n".join(path.read_text().splitlines()[:3]) + "\n", encoding="utf-8")
                    path.unlink()
            return exchange(address, method, target, body)

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(for_you, "console_address", return_value=for_you.ConsoleAddress("127.0.0.1", self.port)),
              patch("platform.system", return_value="Linux"),
              patch.object(new_item, "exchange", post),
              patch.object(case.status, "locked", track_delivery_lock),
              patch.object(record_store.NumberedRecords, "locked", track_list_lock),
              patch.object(staff, "authority_snapshot", read_staff),
              new_item_notice_log(self.root, morty.id) as log, redirect_stdout(output), redirect_stderr(errors)):
            arguments = [kind, unit.name, words, "--session", "another-session"]
            code = new_item.main(arguments)
            self.finish_new_item_posts()
            if fail_retry:
                self.assertEqual(code, new_item.Outcome.FAILED)
                self.assertEqual(output.getvalue(), "")
                self.assertIn("The automatic retry could not connect.", errors.getvalue())
                self.assertEqual(len(the_list.records(morty.id)), 1)
                self.assertEqual(len(read_new_item_notices(log)), 2)
                if change_mapping:
                    _ = conf.path("producer_map").write_text("", encoding="utf-8")
                code = new_item.main(arguments)
                self.finish_new_item_posts()
                self.assertEqual(posts, [posts[0]] * 3)
            else:
                self.assertEqual(code, new_item.Outcome.FAILED)
                self.assertEqual(output.getvalue(), "")
                self.assertIn("Pick a producer.", errors.getvalue())
                self.assertEqual(investigation.records(owner.id), [])
                self.assertEqual(investigation.records(producer.id), [])
                self.assertEqual(the_list.records(morty.id), [])
                self.assertEqual(read_new_item_notices(log), [])
                code = new_item.main(arguments)
                self.finish_new_item_posts()
                refused, retried = posts
                self.assertNotEqual(refused, retried)
        self.assertEqual(code, new_item.Outcome.FILED, errors.getvalue())
        key, = [key for key, record in cache.get().records.items() if record.type == review_type]
        title = filed_words.splitlines()[0]
        self.assertEqual((cache.get().records[key].title, cache.get().records[key].owner), (title, producer.id))
        item, = the_list.records(morty.id, include_closed=True)
        notice, copy = read_new_item_notices(log)
        self.assertEqual(copy["rows"], [item.id])
        self.assertEqual(copy["address"], f"session:{unit.current_session}")
        self.assertIn(words, copy["words"])
        self.assertNotIn("answer-question --item", copy["words"])
        self.assertEqual(notice["rows"], [item.id])
        self.assertEqual(notice["address"], f"session:{producer.current_session}")
        self.assertIn(title, notice["words"])
        self.assertIn(f"{unit.name} is the assignee.", notice["words"])
        self.assertIn(the_list.summary_title_request(item.id), notice["words"])
        item_id = cache.get().records[key].id.rsplit("/", 1)[-1]
        label = kind.value
        if kind == new_item.ItemType.FEEDBACK or new_item_dialog.is_prefixed_item_kind(label):
            label = label.capitalize()
        expected = f"New {kind.value} {item_id} from Review." if legacy_notice else f"New {label} {item_id}."
        self.assertEqual(notice["words"].splitlines()[0], expected)
        self.assertEqual(in_lock_reads, [(True, False)])
        producer_line = "" if fail_retry else f" Producer: bob (from {owner.name})."
        self.assertEqual(output.getvalue(),
                         f"{kind.capitalize()} → {unit.name}, a unit of {owner.name}.{producer_line} "
                         + f"List item {item.number}.\n")
        self.assertEqual((item.title, item.owner, item.producer, item.unit), (title, unit.id, producer.id, unit.name))
        if kind in (new_item.ItemType.PROPOSAL, new_item.ItemType.FEATURE, new_item.ItemType.JOB):
            self.assertIs(item.report, the_list.NoListReport.ABSENT)
            self.assertEqual((item.reviews, item.latest_status), ((key,), filed_words))
        else:
            assert isinstance(item.report, the_list.ListReport)
            self.assertEqual((item.report.evidence_key, item.report.words), (key, words))
        return item

    def test_restart_recovers_a_list_notice_after_the_row_exists(self) -> None:
        self.check_list_notice_recovery(stop_before_row=False)

    def test_restart_recovers_a_list_row_after_its_number_is_reserved(self) -> None:
        for scenario in ("active", "retired", "authority unavailable", "staff unavailable with answered marker"):
            with self.subTest(scenario=scenario):
                self.check_list_notice_recovery(stop_before_row=True, retire_producer=scenario == "retired",
                                                authority_unavailable=scenario == "authority unavailable",
                                                answered_marker=scenario == "staff unavailable with answered marker")

    def test_restart_files_a_studio_question_before_claiming_its_notice(self) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        body = self.new_item_body(request)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO())):
            with patch.object(the_list, "_save", side_effect=OSError("The List write stopped.")):
                self.assertEqual(self.new_item_http(body, finished=True).status, 503)
            self.assertEqual(the_list.records(keeper.id), [])
            self.assertEqual(read_new_item_notices(log), [])
            pending, = review_submissions.pending_initial_deliveries(case.root)
            restarted = change_page.DeliveryStatus(case.root)
            with patch.object(restarted, "write_slots", side_effect=OSError("The notice claim stopped.")):
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            item, = the_list.records(keeper.id)
            source = the_list.NativeQuestionItem(the_list.QuestionItemKind.FROM_NATE,
                                                 f"submission/question/{pending.address.request_id}")
            self.assertEqual(item.native_question, source)
            self.assertIs(item.state, the_list.ItemState.WORKING)
            self.assertIs(the_list.question_item_exchanges(item)[0].answer, list_exchange.QuestionWithoutAnswer.OPEN)
            self.assertEqual(read_new_item_notices(log), [])
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            with patch.object(self.server, "delivery_status", restarted):
                self.assertEqual(self.new_item_http(body, finished=True).status, 200)
        self.assertEqual(the_list.records(keeper.id), [item])
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [item.id])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_restart_defers_the_studio_notice_until_the_saved_question_returns(self) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        backup = self.root / "question-backup.md"
        save_row = the_list._save  # pyright: ignore[reportPrivateUsage]

        def remove_question_after_save(store: record_store.NumberedRecords, item: the_list.ListItem) -> None:
            save_row(store, item)
            _ = saved.path.rename(backup)

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO())):
            with patch.object(the_list, "_save", side_effect=remove_question_after_save):
                response = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(response.status, 503, response.body)
            item, = the_list.records(keeper.id)
            self.assertIs(item.native_question, the_list.NoQuestionItem.ORDINARY)
            self.assertFalse(saved.path.exists())
            pending, = review_submissions.pending_initial_deliveries(case.root)
            restarted = change_page.DeliveryStatus(case.root)
            with patch.object(restarted, "write_slots", wraps=restarted.write_slots) as claim:
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                claim.assert_not_called()
            self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
            self.assertEqual(read_new_item_notices(log), [])
            _ = backup.rename(saved.path)
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        typed, = the_list.records(keeper.id)
        self.assertEqual(typed.id, item.id)
        self.assertEqual(typed.native_question, the_list.NativeQuestionItem(
            the_list.QuestionItemKind.FROM_NATE, f"submission/question/{pending.address.request_id}"))
        self.assertEqual(len(read_new_item_notices(log)), 1)
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_move_review_wait_defers_a_staged_studio_question_before_reservation(self) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        reservation = review_submissions.list_filing_reservation(saved)
        self.assertIsInstance(review_submissions.list_filing_route(saved), dict)
        self.assertFalse(reservation.exists())
        before = saved.path.read_bytes()
        members = staff.snapshot()
        card = review_items.submission_item(saved, members)
        self.assertTrue(review_items.can_move_wait(card))
        self.assertEqual(the_list.move_review_waits(case.root, members), [])
        self.assertEqual(the_list.records(keeper.id, include_closed=True), [])
        self.assertEqual(saved.path.read_bytes(), before)
        self.assertFalse(reservation.exists())

        native = the_list.NativeQuestionItem(the_list.QuestionItemKind.FROM_NATE,
                                             f"submission/question/{saved.request_id}")
        load = the_list.load
        confirmed: set[int] = set()

        def read_row(keeper_id: staff.StaffId, identity: str, *, sources: list[Path] | None = None) -> the_list.ListItem:
            row = load(keeper_id, identity, sources=sources)
            if row.native_question == native and not read_new_item_notices(log):
                confirmed.add(row.number)
            return row

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              new_item_notice_log(self.root, keeper.id) as log,
              patch.object(the_list, "load", side_effect=read_row)):
            response = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(response.status, 200, response.body)
        receipt = cast(dict[str, object], json.loads(response.body))
        row, = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(confirmed, {row.number})
        self.assertEqual(receipt["list_number"], row.number)
        self.assertEqual(the_list.review_reservation(reservation), investigation.ListDestination(keeper.id, row.number))
        self.assertEqual(row.native_question, native)
        self.assertIs(row.state, the_list.ItemState.WORKING)
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [row.id])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_studio_question_notice_stays_pending_if_a_legacy_move_saved_an_ordinary_report(self) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        backup = route.rename(route.with_suffix(".bak"))
        destination, = the_list.move_review_waits(case.root, staff.snapshot())
        _ = backup.rename(route)
        pending, = review_submissions.pending_initial_deliveries(case.root)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO()) as errors,
              patch.object(case.status, "write_slots", wraps=case.status.write_slots) as claim):
            response = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(response.status, 503, response.body)
            review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
            claim.assert_not_called()
        self.assertIn(f"Cannot confirm the question source for L{destination.number}.", errors.getvalue())
        self.assertEqual(read_new_item_notices(log), [])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
        self.assertFalse(reservation.exists())
        row, = the_list.records(destination.keeper, include_closed=True)
        self.assertEqual(row.number, destination.number)
        self.assertIsInstance(row.report, the_list.ListReport)
        self.assertIs(row.native_question, the_list.NoQuestionItem.ORDINARY)

    def test_studio_valid_route_requires_a_native_row_when_the_keeper_is_lost(self) -> None:
        self.check_studio_question_fallback_with_an_ordinary_report("valid")

    def test_studio_unavailable_route_requires_a_native_row_before_fallback(self) -> None:
        self.check_studio_question_fallback_with_an_ordinary_report("unavailable")

    def test_studio_skipped_route_requires_a_native_row_before_the_first_claim(self) -> None:
        self.check_studio_question_fallback_with_an_ordinary_report("skipped")

    def check_studio_question_fallback_with_an_ordinary_report(
            self, route_state: Literal["valid", "unavailable", "skipped"]) -> None:
        case = self.review_fixture()
        keeper = fixture_member("producer", name="recovering-keeper")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        owner = fixture_member("producer", name="layout-owner")
        retired = staff.RetiredProducer("claude:sonnet:high")
        if route_state != "valid":
            _ = staff.set_producer_retirement(keeper.id, retired)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        if route_state == "skipped":
            with (redirect_stderr(StringIO()),
                  patch.object(case.status, "write_slots", side_effect=OSError("The notice claim stopped.")) as claim):
                review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
                claim.assert_called_once()
        match route_state:
            case "valid":
                self.assertIsInstance(review_submissions.list_filing_route(saved), dict)
            case "unavailable":
                self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.ListFilingUnavailable)
            case "skipped":
                self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.NoListFiling)

        # Hide the route to reproduce a move from before the Studio filing guard.
        _ = staff.set_producer_retirement(keeper.id, staff.Active())
        backup = route.rename(route.with_suffix(".bak"))
        destination, = the_list.move_review_waits(case.root, staff.snapshot())
        _ = backup.rename(route)
        row, = the_list.records(destination.keeper, include_closed=True)
        self.assertEqual(row.number, destination.number)
        self.assertIsInstance(row.report, the_list.ListReport)
        self.assertIs(row.native_question, the_list.NoQuestionItem.ORDINARY)

        _ = staff.set_producer_retirement(keeper.id, retired)
        self.assertIsNone(record_store.list_keeper(conf.read_or_repository("console"), staff.snapshot()))
        before = route.read_bytes()
        pending, = review_submissions.pending_initial_deliveries(case.root)
        restarted = change_page.DeliveryStatus(case.root)
        with (new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO()) as errors,
              patch.object(restarted, "write_slots", wraps=restarted.write_slots) as claim):
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            claim.assert_not_called()
        self.assertIn(f"Cannot confirm the question source for L{destination.number}.", errors.getvalue())
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
        self.assertEqual(route.read_bytes(), before)
        self.assertEqual(the_list.records(destination.keeper, include_closed=True), [row])
        self.assertEqual(read_new_item_notices(log), [])
        self.assertFalse(reservation.exists())

    def test_studio_defers_fallback_until_the_only_linked_question_row_reads(self) -> None:
        case = self.review_fixture()
        keeper = fixture_member("producer", name="recovering-keeper")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        review_key = review_items.submission_review_key(saved)
        number = the_list.add_review_item(keeper.id, "Choose a layout", owner=owner.id, producer=owner.id, unit="",
            words=saved.words, evidence=review_page.PAGE_PATH + "#" + urlencode({"jump": review_key}),
            review_key=review_key, source="nate via New item", reservation=self.root / "legacy-number")
        destination = investigation.ListDestination(keeper.id, number)
        key = f"submission/question/{saved.request_id}"
        native = the_list.NativeQuestionItem(the_list.QuestionItemKind.FROM_NATE, key)
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "initial",
            list_exchange.Direction.ANSWER_TO_NATE, saved.words, the_list.now(), list_exchange.Nate.USER,
            owner.id, list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(key) as source:
            self.assertEqual(the_list.file_exchanges(source, (exchange,), "Choose a layout", linked=destination,
                owner=owner.id, members=staff.snapshot(), submission_question=native), destination)
            # Keep the destination proof only in the List row.
            source.reservation.unlink()
            source.reservation.with_suffix(".saved").unlink()
        self.assertFalse(reservation.exists())
        self.assertIs(the_list.exchange_reservation(key), the_list.NextNumber.AVAILABLE)
        row, = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(the_list.original_question_link(row), review_key)
        self.assertEqual(row.native_question, native)

        _ = staff.set_producer_retirement(keeper.id, staff.RetiredProducer("claude:sonnet:high"))
        before = route.read_bytes()
        pending, = review_submissions.pending_initial_deliveries(case.root)
        restarted = change_page.DeliveryStatus(case.root)
        with (new_item_notice_log(self.root, keeper.id) as log,
              patch.object(restarted, "write_slots", wraps=restarted.write_slots) as claim):
            with (patch.object(the_list, "load", side_effect=the_list.ListError("The row read failed.")) as load,
                  redirect_stderr(StringIO()) as errors):
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                load.assert_called_once_with(keeper.id, row.id)
            claim.assert_not_called()
            self.assertEqual(errors.getvalue().splitlines(), [
                f"Review first message {saved.request_id}: Incomplete List destination check for {key}: "
                + f"{keeper.id}/{row.id}: The row read failed."])
            self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
            self.assertEqual(route.read_bytes(), before)
            self.assertEqual(read_new_item_notices(log), [])
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [row.id])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])
        self.assertEqual(route.read_bytes(), before)
        self.assertEqual(the_list.records(keeper.id, include_closed=True), [row])

    def test_studio_rechecks_an_unavailable_question_route_after_the_keeper_returns(self) -> None:
        self.check_studio_question_route_recovery(save_fallback=False)

    def test_studio_active_keeper_reuses_the_legacy_row_after_repair(self) -> None:
        self.check_studio_legacy_row_read_failure("invalid row")

    def test_studio_active_keeper_defers_after_a_filesystem_read_error(self) -> None:
        self.check_studio_legacy_row_read_failure("read error")

    def check_studio_legacy_row_read_failure(self, failure: Literal["invalid row", "read error"]) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        review_key = review_items.submission_review_key(saved)
        number = the_list.add_review_item(keeper.id, "Choose a layout", owner=owner.id, producer=owner.id, unit="",
            words=saved.words, evidence=review_page.PAGE_PATH + "#" + urlencode({"jump": review_key}),
            review_key=review_key, source="nate via New item", reservation=self.root / "legacy-number")
        identity = f"L{number}"
        folder = the_list.folder(keeper.id)
        row = folder / f"{identity}.md"
        before = row.read_bytes()
        counter = (folder / ".next-number").read_bytes()
        original_route = route.read_bytes()
        original_question = saved.path.read_bytes()
        pending, = review_submissions.pending_initial_deliveries(case.root)
        restarted = change_page.DeliveryStatus(case.root)
        if failure == "invalid row":
            _ = row.write_bytes(b"Invalid List row.\n")
        failing_read = (patch.object(the_list, "load", side_effect=PermissionError("The row read failed."))
                        if failure == "read error" else nullcontext())
        with (new_item_notice_log(self.root, keeper.id) as log,
              patch.object(restarted, "write_slots", wraps=restarted.write_slots) as claim):
            with failing_read, redirect_stderr(StringIO()) as errors:
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            claim.assert_not_called()
            self.assertEqual(len(errors.getvalue().splitlines()), 1)
            self.assertIn("Incomplete List destination check", errors.getvalue())
            self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
            self.assertEqual(route.read_bytes(), original_route)
            self.assertEqual(saved.path.read_bytes(), original_question)
            self.assertEqual((folder / ".next-number").read_bytes(), counter)
            self.assertEqual(list(folder.glob("L*.md")), [row])
            self.assertFalse(reservation.exists())
            self.assertEqual(read_new_item_notices(log), [])
            self.assertEqual(row.read_bytes(), b"Invalid List row.\n" if failure == "invalid row" else before)
            _ = row.write_bytes(before)
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        item, = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(item.id, identity)
        self.assertEqual(item.native_question, the_list.NativeQuestionItem(
            the_list.QuestionItemKind.FROM_NATE, f"submission/question/{saved.request_id}"))
        self.assertEqual((folder / ".next-number").read_bytes(), counter)
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [identity])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_studio_defers_fallback_for_a_broken_list_folder_symlink(self) -> None:
        case = self.review_fixture()
        keeper = fixture_member("producer", name="recovering-keeper")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        before = route.read_bytes()
        original = saved.path.read_bytes()
        pending, = review_submissions.pending_initial_deliveries(case.root)
        folder = the_list.folder(keeper.id)
        folder.parent.mkdir(parents=True, exist_ok=True)
        target = self.root / "missing-list-folder"
        folder.symlink_to(target, target_is_directory=True)
        _ = staff.set_producer_retirement(keeper.id, staff.RetiredProducer("claude:sonnet:high"))
        restarted = change_page.DeliveryStatus(case.root)
        with (new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO()) as errors,
              patch.object(restarted, "write_slots", wraps=restarted.write_slots) as claim):
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            claim.assert_not_called()
            self.assertEqual(len(errors.getvalue().splitlines()), 1)
            self.assertIn("Incomplete List destination check", errors.getvalue())
            self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
            self.assertEqual(route.read_bytes(), before)
            self.assertEqual(saved.path.read_bytes(), original)
            self.assertFalse(reservation.exists())
            self.assertEqual(folder.readlink(), target)
            self.assertFalse(target.exists())
            self.assertEqual(read_new_item_notices(log), [])
            target.mkdir()
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.NoListFiling)
        self.assertEqual(list(target.iterdir()), [])
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_numeric_studio_reservation_defers_a_conflicting_current_link(self) -> None:
        case = self.review_fixture()
        former = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        original_route = route.read_bytes()
        original_question = saved.path.read_bytes()
        _ = reservation.write_text("1\n")

        distinct = fixture_member("producer", name="other-keeper")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={distinct.id}\n")
        row = the_list.add(distinct.id, "Other item", owner=owner.id, source="nate", changes={})
        key = review_items.submission_review_key(saved)
        row = the_list.link(distinct.id, row.id, (key,), source="nate")
        self.assertEqual(row.number, 1)
        restarted = change_page.DeliveryStatus(case.root)
        pending, = review_submissions.pending_initial_deliveries(case.root)
        with (new_item_notice_log(self.root, former.id) as log,
              patch.object(restarted, "write_slots", wraps=restarted.write_slots) as claim):
            with redirect_stderr(StringIO()) as errors:
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            claim.assert_not_called()
            self.assertEqual(len(errors.getvalue().splitlines()), 1)
            self.assertIn("the List reservation conflicts with another destination", errors.getvalue())
            self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
            self.assertEqual(reservation.read_text(), "1\n")
            self.assertEqual(route.read_bytes(), original_route)
            self.assertEqual(saved.path.read_bytes(), original_question)
            self.assertEqual(the_list.records(former.id, include_closed=True), [])
            self.assertEqual(the_list.records(distinct.id, include_closed=True), [row])
            self.assertEqual(read_new_item_notices(log), [])

            _ = the_list.unlink(distinct.id, row.id, (key,), source="nate")
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        self.assertEqual(the_list.review_reservation(reservation), investigation.ListDestination(former.id, 1))
        self.assertEqual(len(read_new_item_notices(log)), 1)

    def test_numeric_studio_reservation_keeps_its_item_after_another_item_links(self) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        review_actions.ensure_submission_list_item(saved.address)
        original, = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(original.number, 1)
        reservation = review_submissions.list_filing_reservation(saved)
        _ = reservation.write_text("1\n")
        other = the_list.add(keeper.id, "Other item", owner=owner.id, source="nate", changes={})
        other = the_list.link(keeper.id, other.id, (review_items.submission_review_key(saved),), source="nate")
        self.assertEqual(other.number, 2)
        destination = investigation.ListDestination(keeper.id, original.number)
        linked = investigation.ListDestination(keeper.id, other.number)
        self.assertEqual(the_list.review_reservation(reservation, source_destinations=(destination,),
                                                     current_links=(destination, linked)), destination)

        restarted = change_page.DeliveryStatus(case.root)
        with new_item_notice_log(self.root, keeper.id) as log:
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [original.id, other.id])
        self.assertEqual(the_list.records(keeper.id, include_closed=True), [original, other])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_studio_publishes_the_reserved_row_after_another_item_links(self) -> None:
        for reservation_format in ("numeric", "typed"):
            with self.subTest(reservation_format=reservation_format):
                case = self.review_fixture()
                keeper = self.configure_list_keeper()
                owner = fixture_member("producer", name="layout-owner")
                request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                                  page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
                saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
                reservation = review_submissions.list_filing_reservation(saved)
                destination = investigation.ListDestination(keeper.id, 1)
                pending, = review_submissions.pending_initial_deliveries(case.root)
                restarted = change_page.DeliveryStatus(case.root)
                with new_item_notice_log(self.root, keeper.id) as log:
                    with (patch.object(the_list, "_save", side_effect=OSError("The row write stopped.")),
                          redirect_stderr(StringIO()) as errors):
                        review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                    self.assertIn("The row write stopped.", errors.getvalue())
                    self.assertEqual(reservation.read_text(), destination.encode() + "\n")
                    self.assertEqual(the_list.records(keeper.id, include_closed=True), [])
                    self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
                    self.assertEqual(read_new_item_notices(log), [])
                    if reservation_format == "numeric":
                        _ = reservation.write_text("1\n")
                    other = the_list.add(keeper.id, "Other item", owner=owner.id, source="nate", changes={})
                    other = the_list.link(keeper.id, other.id, (review_items.submission_review_key(saved),), source="nate")
                    self.assertEqual(other.number, 2)

                    review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                    review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                item, linked = the_list.records(keeper.id, include_closed=True)
                self.assertEqual(the_list.review_reservation(reservation), destination)
                self.assertEqual(item.number, destination.number)
                self.assertEqual(item.native_question, the_list.NativeQuestionItem(
                    the_list.QuestionItemKind.FROM_NATE, f"submission/question/{saved.request_id}"))
                self.assertEqual(linked, other)
                notice, = read_new_item_notices(log)
                self.assertEqual(notice["rows"], [item.id, other.id])
                self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_studio_claim_accepts_exchange_readback_through_an_alias(self) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        review_actions.ensure_submission_list_item(saved.address)
        row, = the_list.records(keeper.id, include_closed=True)
        reservation = review_submissions.list_filing_reservation(saved)
        destination = investigation.ListDestination(keeper.id, row.number)
        before = reservation.read_bytes()
        alias = staff.StaffId("000-list-alias")
        alias_folder = the_list.folder(alias)
        alias_folder.parent.mkdir(parents=True)
        alias_folder.symlink_to(the_list.folder(keeper.id), target_is_directory=True)
        entry, = list_page.records(include_closed=True)
        self.assertEqual(entry.keeper, alias)
        file_source = answer_sources.file_source

        def readback(plan: answer_sources.FilingPlan, members: staff.StaffSnapshot,
                     reload: answer_sources.ReloadExchanges) -> investigation.ListDestination | answer_sources.NoExchangeFiling:
            filed = file_source(plan, members, reload)
            self.assertIsInstance(filed, investigation.ListDestination)
            return entry.destination

        restarted = change_page.DeliveryStatus(case.root)
        with (new_item_notice_log(self.root, keeper.id) as log,
              patch.object(answer_sources, "file_source", side_effect=readback) as file):
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        file.assert_called_once()
        self.assertEqual(the_list.review_reservation(reservation), destination)
        self.assertEqual(reservation.read_bytes(), before)
        self.assertEqual(the_list.records(keeper.id, include_closed=True), [row])
        self.assertEqual(len(read_new_item_notices(log)), 1)
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_studio_preserves_a_broken_reserved_row_symlink(self) -> None:
        self.check_studio_reserved_row_recovery("broken symlink")

    def test_studio_resumes_a_valid_reservation_with_no_row(self) -> None:
        self.check_studio_reserved_row_recovery("absent row")

    def check_studio_reserved_row_recovery(self, failure: Literal["broken symlink", "absent row"]) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        before = route.read_bytes()
        original = saved.path.read_bytes()
        pending, = review_submissions.pending_initial_deliveries(case.root)
        restarted = change_page.DeliveryStatus(case.root)
        with (new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO()) as errors,
              patch.object(restarted, "write_slots", wraps=restarted.write_slots) as claim):
            with patch.object(the_list, "_save", side_effect=OSError("The row write stopped.")):
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            claim.assert_not_called()
            destination = the_list.review_reservation(reservation)
            assert isinstance(destination, investigation.ListDestination)
            number = destination.number
            folder = the_list.folder(keeper.id)
            counter = (folder / ".next-number").read_bytes()
            row = folder / f"L{number}.md"
            self.assertEqual(list(folder.glob("L*.md")), [])
            if failure == "broken symlink":
                target = self.root / "missing-list-row.md"
                row.symlink_to(target)
                _ = errors.truncate(0)
                _ = errors.seek(0)
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                claim.assert_not_called()
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertIn("Incomplete List destination check", errors.getvalue())
                self.assertEqual(row.readlink(), target)
                self.assertFalse(target.exists())
                row.unlink()
            self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
            self.assertEqual(route.read_bytes(), before)
            self.assertEqual(saved.path.read_bytes(), original)
            self.assertEqual((folder / ".next-number").read_bytes(), counter)
            self.assertEqual(the_list.review_reservation(reservation), destination)
            self.assertEqual(read_new_item_notices(log), [])
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        item, = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(item.number, number)
        self.assertEqual(item.native_question, the_list.NativeQuestionItem(
            the_list.QuestionItemKind.FROM_NATE, f"submission/question/{saved.request_id}"))
        self.assertEqual((folder / ".next-number").read_bytes(), counter)
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [item.id])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_studio_rechecks_a_skipped_question_route_before_the_first_claim(self) -> None:
        self.check_studio_question_route_recovery(save_fallback=True)

    def check_studio_question_route_recovery(self, *, save_fallback: bool) -> None:
        case = self.review_fixture()
        keeper = fixture_member("producer", name="recovering-keeper")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        owner = fixture_member("producer", name="layout-owner")
        _ = staff.set_producer_retirement(keeper.id, staff.RetiredProducer("claude:sonnet:high"))
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        reservation = review_submissions.list_filing_reservation(saved)
        self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.ListFilingUnavailable)
        pending, = review_submissions.pending_initial_deliveries(case.root)
        before = saved.path.read_bytes()
        restarted = change_page.DeliveryStatus(case.root)
        with (new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO()),
              patch.object(restarted, "write_slots", side_effect=OSError("The notice claim stopped.")) as claim):
            if save_fallback:
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                claim.assert_called_once()
                self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.NoListFiling)
                self.assertEqual(the_list.records(keeper.id, include_closed=True), [])
                self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
                claim.reset_mock()
            _ = staff.set_producer_retirement(keeper.id, staff.Active())
            members = staff.snapshot()
            self.assertTrue(review_items.can_move_wait(review_items.submission_item(saved, members)))
            self.assertEqual(the_list.move_review_waits(case.root, members), [])
            self.assertEqual(the_list.records(keeper.id, include_closed=True), [])
            self.assertEqual(saved.path.read_bytes(), before)
            self.assertFalse(reservation.exists())
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            claim.assert_called_once()
            self.assertEqual(read_new_item_notices(log), [])
            self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])

        row, = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(the_list.review_reservation(reservation), investigation.ListDestination(keeper.id, row.number))
        self.assertEqual(row.native_question, the_list.NativeQuestionItem(
            the_list.QuestionItemKind.FROM_NATE, f"submission/question/{saved.request_id}"))
        self.assertIs(row.state, the_list.ItemState.WORKING)
        self.assertEqual(saved.path.read_bytes(), before)
        with new_item_notice_log(self.root, keeper.id) as log:
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [row.id])
        self.assertEqual(the_list.records(keeper.id, include_closed=True), [row])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_studio_keeps_a_claimed_review_only_question_after_the_keeper_returns(self) -> None:
        case = self.review_fixture()
        keeper = fixture_member("producer", name="recovering-keeper")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        owner = fixture_member("producer", name="layout-owner")
        _ = staff.set_producer_retirement(keeper.id, staff.RetiredProducer("claude:sonnet:high"))
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        reservation = review_submissions.list_filing_reservation(saved)
        marker = reservation.with_name("first-message.json")
        pending = marker.read_bytes()
        with new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO()):
            review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
            self.assertFalse(marker.exists())
            self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.NoListFiling)
            _ = staff.set_producer_retirement(keeper.id, staff.Active())
            # A retry can restore the marker after the first claim.
            _ = marker.write_bytes(pending)
            review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
        notice, = read_new_item_notices(log)
        self.assertEqual(notice["rows"], [])
        self.assertEqual(the_list.records(keeper.id, include_closed=True), [])
        self.assertFalse(reservation.exists())
        self.assertFalse(marker.exists())

    def test_new_item_recovers_the_assignee_copy_after_the_first_claim(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        assignee = case.fixture.unit
        producer = fixture_member("producer", name="dwight")
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\npage.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = new_item_dialog.NewItemRequest(
            "r6-" + uuid4().hex, new_item_dialog.SubmissionKind.INVESTIGATION, producer.id,
            "Check the assignee copy.", new_item_dialog.NoEvidence(), page="review",
            page_recipient=new_item_dialog.PageRecipient.PRODUCER, assignment=new_item_dialog.ChosenAssignee(assignee.id))
        body = self.new_item_body(request)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            with patch.object(review_actions, "claim_saved_assignee_copy", side_effect=OSError("Server stopped.")):
                filed = self.new_item_http(body, finished=True)
            self.assertEqual(filed.status, 200, filed.body)
            self.assertEqual(tuple(review_submissions.pending_initial_deliveries(case.root)), ())
            send.assert_called_once_with(f"session:{producer.current_session}", change_page.SENDER, ANY)
            send.reset_mock()
            restarted = change_page.DeliveryStatus(case.root)
            change_page.recover_pending(restarted)
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            send.assert_called_once_with(f"session:{assignee.current_session}", change_page.SENDER, ANY)
            self.assertTrue(cast(str, send.call_args.args[2]).endswith("Nate's words:\n" + request.words))
            send.reset_mock()
            change_page.recover_pending(change_page.DeliveryStatus(case.root))
            send.assert_not_called()

    def check_list_notice_recovery(self, *, stop_before_row: bool, retire_producer: bool = False,
                                   authority_unavailable: bool = False, answered_marker: bool = False) -> None:
        case = self.review_fixture()
        morty = fixture_member("producer", name="morty")
        owner = fixture_member("producer", name="list-producer") if retire_producer else morty
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          page="list", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        body = self.new_item_body(request)
        stop = (patch.object(the_list, "_save", side_effect=OSError("The List write stopped.")) if stop_before_row
                else patch.object(case.status, "write_slots", side_effect=OSError("The notice claim stopped.")))
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              new_item_notice_log(self.root, morty.id) as log, redirect_stderr(StringIO()) as errors):
            if retire_producer:
                # Keep coverage for a filing staged before investigations moved to List reports.
                _ = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
            with stop:
                failed = self.new_item_http(body, finished=True)
            self.assertEqual(failed.status, 503, failed.body)
            before = the_list.records(morty.id, include_closed=True)
            self.assertEqual(len(before), 0 if stop_before_row else 1)
            self.assertEqual(read_new_item_notices(log), [])
            original, = investigation.records(owner.id)
            expected_records = [original]
            assert isinstance(original.submission, new_item_dialog.ReviewSubmission)
            pending_request_id = original.submission.request_id
            if retire_producer:
                _ = staff.set_producer_retirement(owner.id, staff.RetiredProducer("claude:sonnet:high"))

            restarted = change_page.DeliveryStatus(case.root)
            change_page.recover_pending(restarted)
            answered_rows: list[the_list.ListItem] = []
            if answered_marker:
                waiting = case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id)
                answered = review_submissions.submit(waiting, initial_delivery=review_submissions.InitialDelivery())
                self.assertTrue(review_submissions.answer(answered.key, "The check passed.",
                                                          answered.details.reply_token))
                answered_rows = the_list.records(morty.id, include_closed=True)
                answered_row, = answered_rows
                self.assertEqual(answered_row.number, 2)
                exchange, = answered_row.filed_exchanges
                assert isinstance(exchange.answer, list_exchange.ExchangeAnswer)
                self.assertEqual(exchange.answer.text, "The check passed.")
                expected_records = investigation.records(owner.id)
                self.assertEqual(len(expected_records), 2)
                pending = {item.address.request_id for item in review_submissions.pending_initial_deliveries(case.root)}
                self.assertEqual(pending, {answered.request_id, pending_request_id})
            if authority_unavailable or answered_marker:
                failure = staff.StaffUnreadable("The staff authority is unavailable.")
                snapshot = staff.supplied_snapshot(staff.snapshot()) if authority_unavailable else nullcontext()
                with (snapshot, patch.object(staff, "authority_snapshot", side_effect=failure) as read_staff,
                      patch.object(restarted, "locked", wraps=restarted.locked) as delivery_lock):
                    review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
                read_staff.assert_called_once_with()
                self.assertEqual(delivery_lock.call_count, int(answered_marker))
                self.assertIn(str(failure), errors.getvalue())
                self.assertEqual([item.address.request_id for item in
                                  review_submissions.pending_initial_deliveries(case.root)], [pending_request_id])
                self.assertEqual(the_list.records(morty.id, include_closed=True), answered_rows)
                self.assertEqual(read_new_item_notices(log), [])
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            rows = the_list.records(morty.id, include_closed=True)
            report_rows = rows
            if answered_marker:
                self.assertEqual(rows[1:], answered_rows)
                report_rows = rows[:1]
            notice, = read_new_item_notices(log)
            self.assertEqual(notice["rows"], [row.id for row in rows])
            self.assertIn(request.words, notice["words"])

            if retire_producer:
                _ = staff.set_producer_retirement(owner.id, staff.Active())
            retry = self.new_item_http(body, finished=True)
            self.assertEqual(retry.status, 200, retry.body)
        self.assertEqual(the_list.records(morty.id, include_closed=True), rows)
        self.assertEqual(read_new_item_notices(log), [notice])
        receipt = cast(dict[str, object], json.loads(retry.body))
        if retire_producer:
            self.assertEqual(rows, [])
            self.assertEqual(investigation.records(owner.id), expected_records)
            self.assertEqual(receipt["id"], original.id)
            self.assertNotIn("list_number", receipt)
            self.assertEqual(errors.getvalue().count(f"{owner.name}: retired producer."), 1)
            return
        row, = report_rows
        if before:
            self.assertEqual(row, before[0])
        else:
            self.assertEqual(row.number, 1)
        destination = investigation.ListDestination(morty.id, row.number)
        self.assertEqual(investigation.records(owner.id), [
            replace(record, list_destination=destination) if record.id == original.id else record
            for record in expected_records
        ])
        assert isinstance(row.report, the_list.ListReport)
        self.assertEqual((receipt["list_number"], receipt["key"]), (row.number, row.report.evidence_key))

    def test_list_draft_retries_after_failed_delivery_setup(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        image = base64.b64decode(PNG)

        def sent_message(delivery: change_page.MessageDelivery, status: change_page.DeliveryStatus) -> str:
            assert isinstance(delivery.page, change_page.ReviewMessagePage)
            reply = delivery.page.saved.get("scoped_reply")
            assert reply is not None
            prefix, separator, command = delivery.message.rpartition("\n")
            self.assertEqual(command, change_page.reply_command(reply["key"]))
            proof = review_submissions.current_reply_proof(reply["key"])
            token = reply_tokens.derive(proof)
            self.assertNotIn(token, delivery.message)
            record = status.path(delivery.page, delivery.row).read_text(encoding="utf-8")
            self.assertNotIn(token, record)
            return prefix + separator + change_page.reply_command(reply["key"], token)

        def capture_body(request: new_item_dialog.NewItemRequest, *, stage_legacy: bool = False) -> tuple[str, bytes]:
            capture_key = self.server.page_captures.start(live_capture())
            self.assertTrue(capture_key)
            screenshot = new_item_dialog.PageScreenshot(image, new_item_dialog.PageViewport(1280, 800, True))
            self.assertIsNone(self.server.page_captures.complete(capture_key, screenshot))
            if stage_legacy:
                with (patch.object(record_store, "create_record_text", side_effect=OSError("The legacy write stopped.")),
                      self.assertRaisesRegex(OSError, "The legacy write stopped.")):
                    _ = review_submissions.submit(request)
            return capture_key, json.dumps({**asdict(request), "token": self.server.new_item_token,
                                            "capture_key": capture_key}).encode()

        def prepare_transfer(sources: tuple[staff.StaffRow, ...], successor: staff.StaffRow) -> Callable[[], None]:
            children: dict[staff.StaffId, staff.StaffRow] = {}
            for child in sources:
                assert isinstance(child.doc, staff.LiveDoc)
                children[child.id] = replace(child, parent=staff.ReportsTo(successor.id),
                                             doc=staff.WrappedDoc(child.doc.machine, child.doc.path))
            members = staff.local_snapshot()
            wrapped = replace(members, rows=tuple(children.get(row.id, row) for row in members.rows))
            _ = staff.record_path().write_text(wrapped.encode())
            def transfer() -> None:
                with (patch.object(tidy_wrapped, "STATE_DIR", record_store.state_root()),
                      patch("scripts.copies.copies.remove_trees")):
                    for child in children.values():
                        assert isinstance(child.doc, staff.WrappedDoc)
                        _ = tidy_wrapped.tidy(child.name, child.doc.path,
                                              identities=update_registration.QuestionStaff.for_record(wrapped))

            return transfer

        cases = ("same-owner", "native-recovery", "transfer-open", "transfer-reopen", "config-reopen",
                 "transfer-two-reopen", "other-damaged-reopen", "transfer-during-retry-reopen")
        for scenario in cases:
            with self.subTest(scenario=scenario):
                case = self.review_fixture()
                owner = case.ready_submission_recipient()
                original_images = (new_item_dialog.PastedImage("image/png", PNG),) if scenario == "native-recovery" else ()
                later_owner = None
                if scenario in ("transfer-two-reopen", "other-damaged-reopen"):
                    other_doc = case.fixture.temporary / "other.md"
                    _ = other_doc.write_text(case.fixture.production.read_text())
                    other = fixture_member("showrunner", name="other", doc=staff.LiveDoc(local_machine(), other_doc))
                    # Make the older item's marker sort first.
                    owner, later_owner = sorted((owner, other), key=lambda row: row.id)
                _ = self.map_list_recipient(owner.id, *((later_owner.id,) if later_owner else ()))
                _ = write_config_fixture(conf.path("console"), f"page.list.owner={owner.id}\n")
                cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
                request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                                  page="list", request_id="r2-" + uuid4().hex, images=original_images)
                capture_key, body = capture_body(request, stage_legacy=True)
                deliveries: list[change_page.MessageDelivery] = []
                deliver = change_page.deliver_with_outcome

                def record_delivery(delivery: change_page.MessageDelivery | change_page.NoMessageDelivery,
                                    status: change_page.DeliveryStatus) -> change_page.DeliveryOutcome:
                    if isinstance(delivery, change_page.MessageDelivery):
                        deliveries.append(delivery)
                    return deliver(delivery, status)

                with (patch.object(self.server, "review_cache", cache),
                      patch.object(self.server, "delivery_status", case.status),
                      patch.object(change_page, "deliver_with_outcome", record_delivery),
                      patch.object(change_page, "send_message") as send,
                      patch.object(image_store, "register_file", wraps=image_store.register_file) as register):
                    with patch.object(review_actions, "prepare_submission_deliveries",
                                      side_effect=OSError("Delivery setup stopped.")):
                        self.assertEqual(self.new_item_http(body, finished=True).status, 503)
                    original, = update_registration.question_records_for_owner(owner.id, strict=True)
                    send.assert_not_called()
                    self.assertEqual(register.call_count, 1 + len(original_images))

                    delivered_id = ""
                    sources = (owner,)
                    if later_owner is not None:
                        _ = write_config_fixture(conf.path("console"), f"page.list.owner={later_owner.id}\n")
                        self.server.page_captures.discard(capture_key)
                        capture_key, later_body = capture_body(replace(request, recipient_id=later_owner.id), stage_legacy=True)
                        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
                        respond = handler.json_response

                        def lose_response(active: serve.ReviewLinksHandler, status: int,
                                          fields: Mapping[str, object]) -> None:
                            nonlocal delivered_id
                            if active.path == review_page.NEW_ITEM_PATH and status == 200:
                                delivered_id = str(fields["id"])
                                active.close_connection = True
                            else:
                                respond(active, status, fields)

                        with (patch.object(handler, "json_response", lose_response),
                              self.assertRaises(RemoteDisconnected)):
                            _ = self.new_item_http(later_body, finished=True)
                        self.assertTrue(delivered_id)
                        delivery, = deliveries
                        send.assert_called_once_with(
                            f"session:{later_owner.current_session}", change_page.SENDER,
                            sent_message(delivery, case.status),
                            key=change_page.review_delivery_key(delivery.page.review_list, delivery.row, delivery.attempt),
                            recipient_key=later_owner.id)
                        self.assertEqual(register.call_count, 2)
                        if scenario == "transfer-two-reopen":
                            sources += (later_owner,)

                    target = owner
                    transfer_at_lock = None
                    if scenario.startswith("transfer"):
                        parent_doc = case.fixture.temporary / "successor.md"
                        _ = parent_doc.write_text(case.fixture.production.read_text())
                        target = fixture_member("showrunner", name="successor",
                                                doc=staff.LiveDoc(local_machine(), parent_doc))
                        transfer = prepare_transfer(sources, target)
                        if scenario == "transfer-during-retry-reopen":
                            transfer_at_lock = transfer
                        else:
                            transfer()
                    elif scenario == "config-reopen":
                        target = fixture_member("producer", name="new-list-owner")
                        _ = write_config_fixture(conf.path("console"), f"page.list.owner={target.id}\n")
                    elif scenario == "other-damaged-reopen":
                        _ = write_config_fixture(conf.path("console"), f"page.list.owner={owner.id}\n")

                    if scenario.endswith("reopen"):
                        options = cast(dict[str, object], json.loads(self.new_item_http(query="?page=list").body))
                        self.assertEqual(options["page_owner"], target.id)
                        self.assertIn(target.id, [row["id"] for row in cast(
                            list[dict[str, object]], options["recipients"])])
                        self.server.page_captures.discard(capture_key)
                        _, body = capture_body(replace(request, recipient_id=target.id))

                    locks = investigation.recipient_locks

                    @contextmanager
                    def finish_transfer_at_lock(*owners: staff.StaffId) -> Generator[None]:
                        nonlocal transfer_at_lock
                        if transfer_at_lock is not None and target.id in owners:
                            transfer, transfer_at_lock = transfer_at_lock, None
                            transfer()
                        with locks(*owners):
                            yield

                    with ExitStack() as race:
                        if transfer_at_lock is not None:
                            _ = race.enter_context(patch.object(investigation, "recipient_locks", finish_transfer_at_lock))
                        response = self.new_item_http(body, finished=True)
                    self.assertIsNone(transfer_at_lock)
                    self.assertEqual(response.status, 200, response.body)
                    saved = cast(dict[str, str], json.loads(response.body))
                    retry = self.new_item_http(body, finished=True)
                    self.assertEqual(retry.status, 200, retry.body)
                    repeated = cast(dict[str, str], json.loads(retry.body))
                    self.assertEqual(repeated, saved | {"version": repeated["version"]})

                    if scenario in ("same-owner", "native-recovery"):
                        fields = cast(dict[str, object], json.loads(body))
                        fields["request_id"] = "r6-" + request.request_id[3:]
                        for lookup in ("base draft", "base draft key") if original_images else ("base draft",):
                            with self.subTest(lookup=lookup):
                                earlier = review_submissions.native_origin(original)
                                assert isinstance(earlier, new_item_dialog.ReviewSubmission)
                                if lookup == "base draft key":
                                    draft = self.submission_draft_folder(str(fields["request_id"]))
                                    shutil.rmtree(draft.parent / ".draft-index" / draft.name)
                                    (draft / "pending.json").unlink(missing_ok=True)
                                    key = new_item_dialog.submission_key(new_item_dialog.SubmissionKind(request.kind),
                                                                         request.recipient_id,
                                                                         saved["id"], earlier.request_id)
                                    _ = (draft / "list-receipt-key").write_text(key + "\n")
                                for pasted in earlier.images[:-1]:
                                    (review_submissions.image_folder(earlier) / pasted.id / pasted.file).unlink()
                                compatible = self.new_item_http(json.dumps(fields).encode(), finished=True)
                                self.assertEqual(compatible.status, 409, compatible.body)
                                self.assertEqual(json.loads(compatible.body)["key"], saved["key"])
                                for pasted in earlier.images[:-1]:
                                    self.assertEqual((review_submissions.image_folder(earlier) / pasted.id / pasted.file)
                                                     .read_bytes(), image)
                        fields["words"] = "An edit after the old List item was filed."
                        replay = self.new_item_http(json.dumps(fields).encode(), finished=True)
                        self.assertEqual(replay.status, 409, replay.body)
                        self.assertEqual(json.loads(replay.body)["key"], saved["key"])

                    item = cache.get().records[saved["key"]]
                    self.assertEqual(item.owner, target.id)
                    records = update_registration.question_records_for_owner(target.id, strict=True)
                    self.assertEqual(len(records), len(sources))
                    native, = [record for record in records if record.item.get("review_id") == saved["id"]]
                    self.assertEqual(native.item["text"], original.item["text"])
                    origin = review_items.submission_origin(item)
                    assert isinstance(origin, new_item_dialog.ReviewSubmission)
                    original_origin = review_submissions.native_origin(original)
                    assert isinstance(original_origin, new_item_dialog.ReviewSubmission)
                    if scenario == "transfer-two-reopen":
                        assert later_owner is not None
                        self.assertEqual(saved["id"], delivered_id)
                        self.assertNotEqual(origin.request_id, original_origin.request_id)
                        self.assertEqual(update_registration.question_records_for_owner(later_owner.id, strict=True), [])
                    elif scenario == "config-reopen":
                        self.assertNotEqual(origin.request_id, original_origin.request_id)
                        self.assertEqual(update_registration.question_records_for_owner(owner.id, strict=True), [original])
                    else:
                        self.assertEqual(origin.request_id, original_origin.request_id)
                        self.assertEqual(native.item.get("review_id"), original.item.get("review_id"))
                        if target != owner:
                            self.assertEqual(
                                update_registration.question_records_for_owner(owner.id, strict=True), [])
                            self.assertEqual(the_list.records(owner.id), [])

                    if scenario == "config-reopen":
                        filed, = the_list.records(target.id)
                        self.assertEqual((filed.owner, filed.producer, filed.reviews),
                                         (target.id, target.id, (saved["key"],)))
                    else:
                        self.assertEqual(the_list.records(target.id), [])
                    expected_images = original_origin.images if original_images else (review_submissions.PAGE_SCREENSHOT,)
                    self.assertEqual(origin.images, expected_images)
                    attachment = urlencode({"key": saved["key"], "id": review_submissions.PAGE_SCREENSHOT.id})
                    self.assertEqual(self.request(review_page.ATTACHMENT_PATH + "?" + attachment).body, image)
                    if scenario == "other-damaged-reopen":
                        assert later_owner is not None
                        other_record, = update_registration.question_records_for_owner(later_owner.id, strict=True)
                        other_origin = review_submissions.native_origin(other_record)
                        assert isinstance(other_origin, new_item_dialog.ReviewSubmission)
                        index = review_submissions.image_folder(other_origin).parent.with_name(
                            f"r4-{other_origin.request_digest}")
                        marker = index / f"page-list-{later_owner.id}"
                        other_body = self.new_item_body(replace(request, recipient_id=later_owner.id))

                        def check_retry() -> None:
                            refused = self.new_item_http(other_body, finished=True)
                            self.assertEqual(refused.status, 503, refused.body)
                            replay = self.new_item_http(body, finished=True)
                            self.assertEqual(replay.status, 200, replay.body)
                            fields = cast(dict[str, str], json.loads(replay.body))
                            self.assertEqual(fields, saved | {"version": fields["version"]})
                            self.assertEqual(send.call_count, 2)
                            self.assertEqual(register.call_count, 2)

                        with self.subTest(damage="marker"):
                            original_marker = marker.read_bytes()
                            try:
                                _ = marker.write_bytes(b"\xff")
                                check_retry()
                            finally:
                                _ = marker.write_bytes(original_marker)
                        with self.subTest(damage="native record"):
                            hidden = other_record.path.rename(other_record.path.with_suffix(".hidden"))
                            try:
                                check_retry()
                            finally:
                                _ = hidden.rename(other_record.path)
                        continue
                    sent_to = later_owner if later_owner is not None else target
                    delivery, = deliveries
                    send.assert_called_once_with(
                        f"session:{sent_to.current_session}", change_page.SENDER, sent_message(delivery, case.status),
                        key=change_page.review_delivery_key(delivery.page.review_list, delivery.row, delivery.attempt),
                        recipient_key=sent_to.id)
                    captures = 2 if later_owner is not None or scenario == "config-reopen" else 1
                    self.assertEqual(register.call_count, captures + len(original_images))

    def test_migrated_list_feedback_retry_recovers_the_filing_without_a_notice(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        keeper = self.map_list_recipient(owner.id)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          page="list", request_id="r2-" + uuid4().hex)
        migrated = replace(request, request_id="r6-" + request.request_id[3:],
                           page_recipient=new_item_dialog.PageRecipient.SELECTED,
                           notice=new_item_dialog.SubmissionNotice("feedback"))

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            _ = review_submissions.submit(request)
            first = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(first.status, 200, first.body)
            saved = cast(dict[str, str], json.loads(first.body))
            for attempt in (migrated, replace(migrated, words="An edit after the old Feedback was filed.")):
                retry = self.new_item_http(self.new_item_body(attempt), finished=True)
                self.assertEqual(retry.status, 409, retry.body)
                fields = cast(dict[str, str], json.loads(retry.body))
                self.assertEqual((fields["code"], fields["key"]), ("already_filed", saved["key"]))

        send.assert_called_once()
        record, = investigation.records(owner.id)
        self.assertEqual((record.id, record.question), (saved["id"], request.words))
        assert isinstance(record.submission, new_item_dialog.ReviewSubmission)
        self.assertEqual(record.submission.notice, new_item_dialog.DefaultSubmissionNotice.FILED_KIND_FROM_REVIEW)

    def test_restored_list_draft_on_producer_route_recovers_the_legacy_filing(self) -> None:
        case = self.review_fixture()
        producer = fixture_member("producer", name="item-producer")
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, producer.id),
                          page="list", request_id="r2-" + uuid4().hex)
        restored = replace(request, request_id="r6-" + request.request_id[3:],
                           page_recipient=new_item_dialog.PageRecipient.PRODUCER)

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            first = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(first.status, 200, first.body)
            saved = cast(dict[str, object], json.loads(first.body))
            for attempt in (restored, replace(restored, words="An edit after the old item was filed.")):
                retry = self.new_item_http(self.new_item_body(attempt), finished=True)
                self.assertEqual(retry.status, 409, retry.body)
                fields = cast(dict[str, object], json.loads(retry.body))
                self.assertEqual(fields["code"], "already_filed")
                self.assertEqual({key: fields[key] for key in ("id", "key", "list_number")},
                                 {key: saved[key] for key in ("id", "key", "list_number")})

        send.assert_called_once()
        self.assertEqual([record.id for record in investigation.records(producer.id)], [saved["id"]])
        row, = the_list.records(keeper.id)
        self.assertEqual(row.reviews, ())
        assert isinstance(row.report, the_list.ListReport)
        self.assertEqual(row.report.evidence_key, saved["key"])

    def test_f014_standard_new_replays_the_item_filed_for_the_new_producer(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        parent_doc = case.fixture.temporary / "parent.md"
        _ = parent_doc.write_text(case.fixture.production.read_text())
        parent = fixture_member("showrunner", name="parent", doc=staff.LiveDoc(local_machine(), parent_doc))
        producer = fixture_member("producer", name="item-producer")
        members = staff.local_snapshot()
        child = replace(owner, parent=staff.ReportsTo(parent.id))
        members = replace(members, rows=tuple(child if row.id == child.id else row for row in members.rows))
        _ = staff.record_path().write_text(members.encode())
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={child.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.BUG, child.id),
                          page="review", request_id="r2-" + uuid4().hex)
        body = json.dumps({**asdict(request), "token": self.server.new_item_token}).encode()
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "deliver_with_outcome", return_value=change_page.DeliveryConfirmed())):
            recipients = cast(dict[str, object], json.loads(self.new_item_http(query="?page=review").body))
            self.assertEqual(recipients["page_owner"], child.id)
            self.assertIn({"id": child.id, "name": child.name, "proposal": True},
                          cast(list[dict[str, object]], recipients["recipients"]))
            self.assertEqual(self.new_item_http(body).status, 400)
            self.assertEqual(investigation.records(child.id), [])
            _ = staff.record_path().write_text(replace(members, pending_retire=(child.id,)).encode())
            recipients = cast(dict[str, object], json.loads(self.new_item_http(query="?page=review").body))
            self.assertEqual(recipients["page_owner"], parent.id)
            self.assertNotIn(child.id, [row["id"] for row in cast(
                list[dict[str, object]], recipients["recipients"])])
            page = self.request(review_page.PAGE_PATH)
            self.assertIn(b'aria-label="New item" title="New item"', page.body)
            _ = write_config_fixture(conf.path("console"), f"page.review.owner={producer.id}\n")
            response = self.new_item_http(body)
            self.assertEqual(response.status, 200, response.body)
            saved = cast(dict[str, str], json.loads(response.body))
            self.assertEqual(cache.get().records[saved["key"]].owner, producer.id)
            self.assertEqual(investigation.records(child.id), [])
            standard = replace(request, page="", recipient_id=producer.id)
            replay = self.new_item_http(json.dumps({**asdict(standard), "token": self.server.new_item_token}).encode())
            self.assertEqual(replay.status, 200, replay.body)
            self.assertEqual(cast(dict[str, str], json.loads(replay.body))["key"], saved["key"])
            self.assertEqual([item.id for item in investigation.records(producer.id)], [saved["id"]])

    def test_f016_page_owner_retry_reuses_item_after_child_retires(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        _ = fixture_member("producer", name="morty")
        parent_doc = case.fixture.temporary / "parent.md"
        _ = parent_doc.write_text(case.fixture.production.read_text())
        parent = fixture_member("showrunner", name="parent", doc=staff.LiveDoc(local_machine(), parent_doc))
        members = staff.local_snapshot()
        child = replace(owner, parent=staff.ReportsTo(parent.id))
        members = replace(members, rows=tuple(child if row.id == child.id else row for row in members.rows))
        _ = staff.record_path().write_text(members.encode())
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={child.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.BUG, child.id),
                          page="review", request_id="r2-" + uuid4().hex)

        def send(payload: new_item_dialog.NewItemRequest) -> dict[str, str]:
            response = self.new_item_http(json.dumps({**asdict(payload), "token": self.server.new_item_token}).encode())
            self.assertEqual(response.status, 200, response.body)
            return cast(dict[str, str], json.loads(response.body))

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "deliver_with_outcome", return_value=change_page.DeliveryConfirmed())):
            _ = cache.create_submission(request)
            saved = send(request)
            self.assertEqual(cache.get().records[saved["key"]].owner, child.id)
            _ = staff.record_path().write_text(replace(members, pending_retire=(child.id,)).encode())
            options = cast(dict[str, object], json.loads(self.new_item_http(query="?page=review").body))
            self.assertEqual(options["page_owner"], parent.id)
            self.assertNotIn(child.id, [row["id"] for row in cast(
                list[dict[str, object]], options["recipients"])])
            retry = replace(request, recipient_id=parent.id)
            self.assertEqual(send(retry)["key"], saved["key"])
            self.assertEqual(investigation.records(parent.id), [])

            alternate = self.new_item_http(self.new_item_body(replace(retry, page="")), finished=True)
            self.assertEqual((alternate.status, json.loads(alternate.body)), (400, {"error": "Pick a producer."}))
            self.assertEqual(send(retry)["key"], saved["key"])
            self.assertEqual([item.id for item in investigation.records(child.id)], [saved["id"]])
            self.assertEqual(investigation.records(parent.id), [])

    def test_f018_page_owner_send_files_after_lost_standard_response(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        other = fixture_member("producer", name="another-recipient")
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\npage.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        standard = replace(case.submission_request(new_item_dialog.SubmissionKind.BUG, other.id),
                           request_id="r2-" + uuid4().hex)
        page = replace(standard, recipient_id=owner.id, page="review")

        def send(payload: new_item_dialog.NewItemRequest) -> dict[str, str]:
            response = self.new_item_http(json.dumps({**asdict(payload), "token": self.server.new_item_token}).encode())
            self.assertEqual(response.status, 200, response.body)
            return cast(dict[str, str], json.loads(response.body))

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "deliver_with_outcome", return_value=change_page.DeliveryConfirmed())):
            chosen = send(standard)
            owner_item = send(page)
            self.assertNotEqual(owner_item["key"], chosen["key"])
            self.assertEqual(send(page)["key"], owner_item["key"])
            self.assertEqual(send(replace(page, page=""))["key"], owner_item["key"])

            other_page = replace(page, page="list")
            other_item = send(other_page)
            self.assertEqual(other_item["key"], owner_item["key"])
            self.assertEqual(send(other_page)["key"], owner_item["key"])
            self.assertEqual(send(standard)["key"], chosen["key"])

        chosen_record, = investigation.records(other.id)
        self.assertEqual(chosen_record.id, chosen["id"])
        assert isinstance(chosen_record.submission, new_item_dialog.ReviewSubmission)
        self.assertEqual(chosen_record.submission.page, "")
        owner_record, = investigation.records(owner.id)
        self.assertEqual(owner_record.id, owner_item["id"])
        assert isinstance(owner_record.submission, new_item_dialog.ReviewSubmission)
        self.assertEqual(owner_record.submission.page, "review")

    def test_f019_page_owner_send_reuses_standard_item_for_same_recipient(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        _ = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        standard = replace(case.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id),
                           request_id="r2-" + uuid4().hex)
        # The page request has no capture key or page evidence.
        page = replace(standard, page="review")

        def send(payload: new_item_dialog.NewItemRequest) -> dict[str, str]:
            response = self.new_item_http(json.dumps({**asdict(payload), "token": self.server.new_item_token}).encode())
            self.assertEqual(response.status, 200, response.body)
            return cast(dict[str, str], json.loads(response.body))

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "deliver_with_outcome", return_value=change_page.DeliveryConfirmed())):
            saved = send(standard)
            retry = send(page)
            self.assertEqual(retry["key"], saved["key"])

        item, = investigation.records(owner.id)
        self.assertEqual(item.id, saved["id"])
        assert isinstance(item.submission, new_item_dialog.ReviewSubmission)
        self.assertEqual(item.submission.page, "")

    def test_f023_remote_owner_replies_to_question_in_sender_store(self) -> None:
        self.check_reply_from_another_machine(new_item_dialog.SubmissionKind.QUESTION)

    def test_f026_remote_owner_replies_to_bug_in_sender_store(self) -> None:
        self.check_reply_from_another_machine(new_item_dialog.SubmissionKind.BUG)

    def test_f026_remote_owner_replies_to_feedback_in_sender_store(self) -> None:
        self.check_reply_from_another_machine(new_item_dialog.SubmissionKind.INVESTIGATION)

    def check_reply_from_another_machine(self, kind: new_item_dialog.SubmissionKind) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        mac = "Nates-MacBook-Pro-2023"
        natedev = case.fixture.temporary / "natedev"
        remote_path = natedev / "production.md"
        remote_owner = replace(owner, doc=staff.LiveDoc("natedev", remote_path))
        members = staff.local_snapshot()
        _ = staff.record_path().write_text(replace(members, rows=(remote_owner,)).encode())
        keeper = self.map_list_recipient(owner.id)
        config = conf.path("console")
        _ = write_config_fixture(conf.path("machines"))
        _ = write_config_fixture(config, f"page.review.owner={owner.id}\npage.list.owner={keeper.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(kind, owner.id), page="review", request_id="r2-" + uuid4().hex)
        body = json.dumps({**asdict(request), "token": self.server.new_item_token}).encode()
        delivered = threading.Event()

        def note_delivery(_recipient: staff.StaffId, _sender: str, _words: str, **_options: str) -> None:
            delivered.set()

        self.assertFalse(remote_path.exists())
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(review_submissions, "local_machine", return_value=mac),
              patch.object(record_store, "local_machine", return_value=mac),
              patch.object(remote, "local_machine", return_value=mac),
              patch.object(change_page, "send_to_staff", side_effect=note_delivery) as deliver):
            options = self.new_item_http(query="?page=review")
            self.assertEqual(options.status, 200, options.body)
            self.assertEqual(json.loads(options.body)["recipients"],
                             [{"id": owner.id, "name": owner.name, "proposal": False},
                              {"id": keeper.id, "name": keeper.name, "proposal": True}])
            _ = cache.create_submission(request)
            response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            saved = cast(dict[str, str], json.loads(response.body))
            item = cache.get().records[saved["key"]]
            self.assertEqual((item.owner, item.state), (owner.id, review_items.ReviewState.WAITING))
            if kind != new_item_dialog.SubmissionKind.QUESTION:
                self.assertNotIn(saved["key"], {entry["key"] for entry in cache.get().entries})
            path = review_items.source_path(item)
            self.assertTrue(path.is_relative_to(record_store.state_root()))
            self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
            deliver.assert_called_once()
            message = cast(str, deliver.call_args.args[2])
        command = next(line for line in message.splitlines() if " answer-question " in line)
        arguments = shlex.split(command)[2:]
        self.assertEqual(arguments[arguments.index("--machine") + 1], mac)
        words = "The owner's reply includes 'quotes'.\nThe second line reached Review."
        arguments[-1] = words
        sender_environment = {key: os.environ[key] for key in ("REVIEW_LINKS_ROOT", "SHOWRUNNER_STATE_DIR")}

        def on_mac(ssh: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(ssh[:4], ["ssh", "-o", "BatchMode=yes", "mac"])
            forwarded = shlex.split(ssh[4])[2:]
            self.assertEqual(forwarded[0], "answer-question")
            self.assertNotIn("--machine", forwarded)
            output = StringIO()
            with (patch.dict(os.environ, sender_environment), patch.object(remote, "local_machine", return_value=mac),
                  patch.object(reply_tokens, "path", return_value=case.root / "absent-reply-token.key"),
                  patch.object(record_store, "local_machine", return_value=mac), redirect_stdout(output)):
                status = change_page.main(forwarded)
            return subprocess.CompletedProcess(ssh, status, output.getvalue(), "")

        with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(natedev / "review"),
                                    "SHOWRUNNER_STATE_DIR": str(natedev / "state")}),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(remote, "this_machine", return_value="natedev"),
              patch.object(subprocess, "run", side_effect=on_mac) as transport, redirect_stdout(StringIO())):
            self.assertEqual(change_page.main(arguments), 0)
            transport.assert_called_once()
            self.assertEqual(update_registration.question_records_for_owner(owner.id, strict=True), [])
            self.assertEqual(investigation.records(owner.id), [])

        with (patch.object(record_store, "local_machine", return_value=mac),
              patch.object(self.server, "review_cache", cache)):
            rebuilt = review_page.build_snapshot(case.root)
            answered = rebuilt.records[saved["key"]]
            self.assertEqual(review_items.source_path(answered), path)
            self.assertEqual(answered.state, review_items.ReviewState.OPEN)
            if kind != new_item_dialog.SubmissionKind.QUESTION:
                self.assertNotIn(saved["key"], {entry["key"] for entry in rebuilt.entries})
            self.assertIn("Answer: " + words, [event.words for event in answered.log])
            with patch.object(cache, "get", return_value=rebuilt):
                card = self.request(review_page.PAGE_PATH + "?" + urlencode({"body": saved["key"]}))
            if kind == new_item_dialog.SubmissionKind.INVESTIGATION:
                self.assertNotIn(answered.key, {entry["key"] for entry in rebuilt.entries})
                handoff = answered.exchange_handoff
                assert isinstance(handoff, review_items.FiledReviewExchange)
                self.assertEqual((card.status, card.headers.get("location")),
                                 (303, review_page.report_url(handoff.destination)))
                row = the_list.load(handoff.destination.keeper, f"L{handoff.destination.number}")
                self.assertEqual([exchange.answer.text for exchange in row.filed_exchanges
                                  if isinstance(exchange.answer, list_exchange.ExchangeAnswer)], [words])
            elif destination := rebuilt.filed_item_url(case.root, saved["key"]):
                self.assertEqual((card.status, card.headers.get("location")), (303, destination))
            else:
                self.assertEqual(card.status, 200)
                self.assertIn(b"The second line reached Review.", card.body)

    def test_f024_question_retry_after_lost_response_reuses_one_sender_record(self) -> None:
        case = self.review_fixture()
        _ = self.enterContext(patch.object(change_page, "send_to_staff"))
        tries = 3
        _ = write_config_fixture(conf.path("review_links"), f"delivery_tries={tries}\ndelivery_pause_seconds=0\n")
        owner = fixture_member("producer", name="item-producer")
        remote_owner = replace(owner, doc=staff.LiveDoc("natedev", case.fixture.temporary / "remote.md"))
        members = replace(staff.local_snapshot(), rows=(remote_owner,))
        _ = staff.record_path().write_text(members.encode())
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="review", request_id="r2-" + uuid4().hex)
        body = json.dumps({**asdict(request), "token": self.server.new_item_token}).encode()
        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        respond = handler.json_response
        lost: list[str] = []
        order: list[str] = []
        real_delivery = change_page.deliver_with_outcome
        actual_deliveries: list[change_page.MessageDelivery] = []
        deliver_result: Callable[[change_page.MessageDelivery, change_page.DeliveryStatus],
                                 change_page.DeliveryOutcome] = lambda _delivery, _status: change_page.DeliveryConfirmed()

        def record_delivery(delivery: change_page.MessageDelivery | change_page.NoMessageDelivery,
                            status: change_page.DeliveryStatus) -> change_page.DeliveryOutcome:
            if isinstance(delivery, change_page.NoMessageDelivery):
                return real_delivery(delivery, status)
            actual_deliveries.append(delivery)
            return deliver_result(delivery, status)

        def lose_response(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object]) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200 and not lost:
                lost.append(str(fields["key"]))
                active.close_connection = True
                return
            respond(active, status, fields)
            if active.path == review_page.NEW_ITEM_PATH and status == 200:
                order.append("receipt")

        with (patch.object(self.server, "review_cache", cache), patch.object(self.server, "delivery_status", case.status),
              patch.object(review_submissions, "local_machine", return_value="mac"),
              patch.object(record_store, "local_machine", return_value="mac"),
              patch.object(handler, "json_response", lose_response),
              patch.object(change_page, "deliver_with_outcome", side_effect=record_delivery)):
            state = self.root / "state"
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}):
                overlap = self.new_item_http(body, finished=True)
                self.assertEqual((overlap.status, json.loads(overlap.body)),
                                 (503, {"error": "The reply key must be outside the served Review Links root. Try Send again."}))
                self.assertFalse(state.exists())
            with self.assertRaises(RemoteDisconnected):
                _ = self.new_item_http(body, finished=True)
            self.assertEqual(len(actual_deliveries), 1)
            first = actual_deliveries[-1]
            original_record, = update_registration.question_records_for_owner(owner.id, strict=True)

            def check_receipt(reply: HttpReply) -> None:
                self.assertEqual(reply.status, 200, reply.body)
                fields = cast(dict[str, str], json.loads(reply.body))
                self.assertEqual((fields["id"], fields["key"]), (original_record.item.get("review_id"), lost[0]))
                self.assertEqual(update_registration.question_records_for_owner(owner.id, strict=True), [original_record])

            actual_deliveries.clear()
            _ = staff.record_path().write_text(replace(members, pending_retire=(owner.id,)).encode())
            key_file = reply_tokens.path()
            self.assertEqual(key_file, Path(os.environ["XDG_STATE_HOME"]) / "review-links" / "reply-token.key")
            self.assertFalse(key_file.is_relative_to(self.root))
            self.assertFalse(key_file.is_relative_to(case.root))
            self.assertEqual(key_file.parent.stat().st_mode & 0o777, 0o700)
            _ = (self.root / key_file.name).write_bytes(b"fixture key")
            self.assertEqual(self.request("/" + key_file.name).status, 404)
            original = key_file.read_bytes()
            outbound = change_page.outbound_review_message(first)
            token = outbound.token
            key_file.unlink()
            failure = {"error": "The local reply key is missing. Try Send again."}
            unavailable = self.new_item_http(body, finished=True)
            self.assertEqual((unavailable.status, json.loads(unavailable.body)), (503, failure))
            for invalid, reason in ((b"short", "The local reply key must contain 32 bytes."),
                                    (bytes(byte ^ 1 for byte in original), "The local reply key does not match the saved proof.")):
                _ = key_file.write_bytes(invalid)
                key_file.chmod(0o600)
                unavailable = self.new_item_http(body, finished=True)
                self.assertEqual((unavailable.status, json.loads(unavailable.body)),
                                 (503, {"error": f"{reason} Try Send again."}))
                self.assertEqual(key_file.read_bytes(), invalid)
            self.assertEqual(actual_deliveries, [])
            _ = key_file.write_bytes(original)

            deliver_result = real_delivery
            transport_error = "Transport refused."
            with (patch.object(change_page, "send_to_staff",
                               side_effect=change_page.FinalSendFailure(transport_error)) as send,
                  patch.object(case.status, "record_result_locked", side_effect=OSError("Cannot save delivery result."))):
                check_receipt(self.new_item_http(body, finished=True))
                self.assertEqual(send.call_count, tries)
            self.assertIsInstance(case.status.failed_delivery(first.page, first.row), change_page.NoFailedDelivery)

            def refuse_notice(recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
                order.append(recipient)
                if recipient == owner.id:
                    raise change_page.FinalSendFailure(transport_error)

            order.clear()
            showrunner = case.fixture.showrunner_id
            with (patch.object(change_page, "review_alert_showrunners", return_value=(showrunner,)),
                  patch.object(change_page, "send_to_staff", side_effect=refuse_notice) as send):
                check_receipt(self.new_item_http(body, finished=True))
            self.assertEqual(order, ["receipt"] + [owner.id] * tries + [showrunner])
            key = change_page.review_delivery_key(first.page.review_list, first.row, first.attempt)
            self.assertEqual(send.call_args_list[:-1], [call(owner.id, change_page.SENDER, outbound.text, key=key)] * tries)
            alert = cast(str, send.call_args.args[2])
            self.assertIn(f"Recipient: {owner.id}", alert)
            self.assertIn(f"Tries: {tries}", alert)
            self.assertIn(f"Last error: {transport_error}", alert)

            def lose_key_before_delivery(pending: change_page.MessageDelivery,
                                         status: change_page.DeliveryStatus) -> change_page.DeliveryOutcome:
                key_file.unlink()
                return real_delivery(pending, status)

            deliver_result = lose_key_before_delivery
            with patch.object(change_page, "send_to_staff") as send:
                check_receipt(self.new_item_http(body, finished=True))
                send.assert_not_called()
                recorded = case.status.failed_delivery(first.page, first.row)
                assert isinstance(recorded, change_page.FailedDelivery)
                self.assertEqual((recorded.attempt, recorded.last_error),
                                 (first.attempt, "The local reply key is missing."))
                _ = key_file.write_bytes(original)
                key_file.chmod(0o600)
                actual_deliveries.clear()
                deliver_result = real_delivery
                response = self.new_item_http(body, finished=True)
                send.assert_called_once()
            self.assertIsInstance(case.status.failed_delivery(first.page, first.row), change_page.NoFailedDelivery)
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(len(actual_deliveries), 1)
            retry = actual_deliveries[-1]
            self.assertEqual(retry.attempt, first.attempt)
            saved = cast(dict[str, str], json.loads(response.body))
            self.assertEqual(lost, [saved["key"]])
            record, = update_registration.question_records_for_owner(owner.id, strict=True)
            self.assertEqual(record.item.get("review_id"), saved["id"])
            key_file.unlink()
            assert isinstance(first.page, change_page.ReviewMessagePage)
            command = first.page.saved.get("scoped_reply")
            assert command is not None
            self.assertTrue(review_submissions.answer(command["key"], "The owner replied.", token))

            prepare = review_actions.prepare_submission_deliveries
            plans: list[review_actions.SubmissionDeliveries] = []

            def prepare_after_reply(saved: review_submissions.SavedSubmission, words: str,
                                    status: change_page.DeliveryStatus, *, evidence_page: str,
                                    members: staff.StaffSnapshot | staff.ReadStaffAuthority,
                                    claims: ExitStack) -> review_actions.SubmissionDeliveries:
                plan = prepare(saved, words, status, evidence_page=evidence_page, members=members, claims=claims)
                plans.append(plan)
                return plan

            actual_deliveries.clear()
            with patch.object(review_actions, "prepare_submission_deliveries", prepare_after_reply):
                after_reply = self.new_item_http(body, finished=True)
            self.assertEqual(after_reply.status, 200, after_reply.body)
            self.assertEqual(json.loads(after_reply.body)["key"], saved["key"])
            plan, = plans
            self.assertEqual(plan, review_actions.SubmissionDeliveries())
            self.assertEqual(actual_deliveries, [])
            self.assertFalse(key_file.exists())

    def test_f027_mac_question_send_uses_authoritative_retirement(self) -> None:
        case = self.review_fixture()
        parent_doc = staff.LiveDoc("natedev", case.fixture.temporary / "parent.md")
        child_doc = staff.LiveDoc("natedev", case.fixture.temporary / "child.md")
        parent = fixture_member("producer", name="parent", doc=parent_doc)
        child = fixture_member("producer", name="child", doc=child_doc)
        mac_copy = replace(staff.local_snapshot(), rows=(parent, child))
        mac_staff = case.fixture.temporary / "mac-staff.json"
        _ = mac_staff.write_text(mac_copy.encode())
        authority = replace(mac_copy, pending_retire=(child.id,))
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={child.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, child.id),
                          page="review", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.PRODUCER)

        with (patch.dict(os.environ), patch.object(staff, "_default_file", return_value=mac_staff),
              patch.object(staff, "_remote", return_value=json.loads(authority.encode())) as staff_call,
              patch.object(remote, "other_machine", return_value="natedev"),
              patch.object(review_submissions, "local_machine", return_value="mac"),
              patch.object(record_store, "local_machine", return_value="mac"),
              patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), patch.object(change_page, "send_to_staff")):
            del os.environ["STAFF_FILE"]
            self.assertFalse(staff.is_owner())
            self.assertEqual(staff.local_snapshot().pending_retire, ())
            refused = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(refused.status, 409, refused.body)
            response = self.new_item_http(self.new_item_body(replace(request, recipient_id=parent.id)), finished=True)
            self.assertEqual(response.status, 200, response.body)
            saved = cast(dict[str, str], json.loads(response.body))
            self.assertEqual(cache.get().records[saved["key"]].owner, parent.id)
            self.assertEqual(staff_call.call_args_list, [call(["show", "--snapshot"])] * 2)
            self.assertEqual(update_registration.question_records_for_owner(child.id, strict=True), [])
            record, = update_registration.question_records_for_owner(parent.id, strict=True)
            self.assertEqual(record.item.get("review_id"), saved["id"])

    def test_f028_waiting_remote_question_accepts_a_new_question(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        remote_owner = replace(owner, doc=staff.LiveDoc("natedev", case.fixture.temporary / "remote.md"))
        members = replace(staff.local_snapshot(), rows=(remote_owner,))
        _ = staff.record_path().write_text(members.encode())
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="review", request_id="r2-" + uuid4().hex)
        with (patch.object(review_submissions, "local_machine", return_value="mac"),
              patch.object(record_store, "local_machine", return_value="mac"),
              patch.object(remote, "local_machine", return_value="mac"),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff"),
              patch.object(change_page, "deliver", wraps=change_page.deliver) as deliver):
            response = self.new_item_http(json.dumps({**asdict(request), "token": self.server.new_item_token}).encode(), finished=True)
            self.assertEqual(response.status, 200, response.body)
            saved = cast(dict[str, str], json.loads(response.body))
            snapshot = cache.get()
            item = snapshot.records[saved["key"]]
            self.assertEqual(item.state, review_items.ReviewState.WAITING)
            original = review_items.submission_origin(item)
            assert isinstance(original, new_item_dialog.ReviewSubmission)
            assert isinstance(original.reply_proof, reply_tokens.ReplyTokenProof)
            original_token = reply_tokens.derive(original.reply_proof)
            self.assertTrue(original_token)
            words = "Can you check the second case?"
            status, body = self.post(review_page.PAGE_PATH, case.card_body(snapshot, item.key, "question", words))
            self.assertEqual(status, 200, body)
            updated = cache.get().records[item.key]
            self.assertEqual(updated.state, review_items.ReviewState.WAITING)
            self.assertEqual(review_items.source_path(updated), review_items.source_path(item))
            self.assertIn("Superseded followup: " + request.words, [event.words for event in updated.log])
            self.assertIn("question: " + words, [event.words for event in updated.log])
            details = review_items.submission_origin(updated)
            assert isinstance(details, new_item_dialog.ReviewSubmission)
            assert isinstance(details.reply_proof, reply_tokens.ReplyTokenProof)
            token = reply_tokens.derive(details.reply_proof)
            self.assertTrue(token)
            self.assertNotEqual(original_token, token)
            self.assertNotEqual(original.reply_token_nonce, details.reply_token_nonce)
            delivery = cast(change_page.MessageDelivery, deliver.call_args.args[0])
            self.assertNotIn(token, delivery.message)
            self.assertIn("--question " + token + " --machine mac", change_page.outbound_review_message(delivery).text)

    def test_page_capture_rejects_non_page_addresses_before_launch(self) -> None:
        self.server.verified_tailscale_address = "127.0.0.1"
        token = self.server.new_item_token
        with patch.object(serve, "page_screenshot", autospec=True) as capture:
            for place in ("//example.invalid/", "/console/review/new-item", "/console/review.html?index", "/%2fconsole/review.html"):
                with self.subTest(place=place):
                    body = json.dumps({"token": token,
                                       "page_capture": capture_fields(replace(FIXTURE_CAPTURE, place=place))}).encode()
                    self.assertEqual(self.new_item_http(body).status, 400)
            with patch.object(shutil, "which", return_value=None):
                body = json.dumps({"token": token, "page_capture": capture_fields()}).encode()
                self.assertEqual(self.new_item_http(body).status, 503)
        capture.assert_not_called()

    def test_bug_send_writes_one_page_state_record_per_draft(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        _ = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        place = "/console/review.html?show=all#owner=builds"
        url = f"http://127.0.0.1:{self.port}{place}"
        image = base64.b64decode(PNG)
        report_folder = case.root / "page-states"
        with (patch.object(self.server, "root", case.root), patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), patch.object(change_page, "send_to_staff"),
              patch.object(review_submissions, "this_machine", return_value="natedev"),
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=image) as capture):
            for checked in (False, True):
                with self.subTest(checked=checked):
                    viewport = new_item_dialog.PageViewport(1280, 800, True)
                    state = new_item_dialog.BugPageState(
                        url, None, 2.4, ("Could not load brain.",),
                        (new_item_dialog.PageScriptError("Error", url, 9, 3, "2026-11-18T16:05:00Z"),),
                        "Show Open · Owner builds", False, "Review")
                    data = new_item_dialog.PageDataEvidence("Review", (("Item", "State"), ("Console", "Open")))
                    request = replace(case.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id),
                                      page="review", request_id="r2-" + uuid4().hex, evidence=data, page_state=state)
                    fields = {**asdict(request), "token": self.server.new_item_token}
                    if checked:
                        key = self.start_page_capture(place, 1280, 800)
                        fields["capture_key"] = key
                        self.assertEqual(self.page_capture_preview(key), HttpReply(200, "image/png", image))
                    response = self.new_item_http(json.dumps(fields).encode(), finished=True)
                    self.assertEqual(response.status, 200, response.body)
                    saved = cast(dict[str, str], json.loads(response.body))
                    item = cache.get().records[saved["key"]]
                    origin = review_items.submission_origin(item)
                    assert isinstance(origin, new_item_dialog.ReviewSubmission)
                    self.assertEqual(origin.evidence, data)
                    path = report_folder / (origin.request_id + ".json")
                    record = cast(dict[str, object], json.loads(path.read_text()))
                    self.assertIsNotNone(datetime.fromisoformat(str(record["filed_at"])).utcoffset())
                    self.assertEqual(record, {
                        "request_id": origin.request_id, "item_key": item.key, "filed_at": record["filed_at"],
                        "machine": "natedev", "page": "review", "url": url,
                        **({"viewport": asdict(viewport)} if checked else {}),
                        "render_seconds": 2.4, "notices": ["Could not load brain."],
                        "script_errors": [asdict(error) for error in state.script_errors],
                        "page_data": {"title": "Review", "rows": [["Item", "State"], ["Console", "Open"]]},
                        "screenshot": review_submissions.PAGE_SCREENSHOT.id if checked else None, "words": request.words,
                    })
                    before = path.stat()
                    retry = {**fields, "page_state": asdict(replace(state, render_seconds=3.5))}
                    again = self.new_item_http(json.dumps(retry).encode(), finished=True)
                    self.assertEqual(again.status, 200, again.body)
                    self.assertEqual(json.loads(again.body)["key"], saved["key"])
                    self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))
                    self.assertEqual(json.loads(path.read_text()), record)
                    self.assertEqual(self.request("/page-states/" + path.name).status, 404)
                    self.assertEqual(capture.call_count, int(checked))
            capture.assert_called_once_with(
                "/test/firefox", f"http://127.0.0.1:{self.port}{urlsplit(place).path}",
                live_capture(new_item_dialog.PageCaptureRequest(place, 1280, 800, True)))
        self.assertEqual(len(list(report_folder.glob("*.json"))), 2)
        self.assertEqual(len(investigation.records(owner.id)), 2)

    def page_bug_fixture(self, *, screenshot: bool = False, legacy_owner: bool = False
                         ) -> tuple[Path, review_page.ReviewSnapshotCache, new_item_dialog.NewItemRequest]:
        case = self.review_fixture()
        owner = case.ready_submission_recipient() if legacy_owner else fixture_member("producer", name="capture-producer")
        _ = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        _ = self.enterContext(patch.object(self.server, "review_cache", cache))
        _ = self.enterContext(patch.object(self.server, "delivery_status", case.status))
        _ = self.enterContext(patch.object(review_submissions, "this_machine", return_value="natedev"))
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id),
                          page="review", request_id="r2-" + uuid4().hex,
                          evidence=new_item_dialog.PageDataEvidence("Review", (("Item", "State"),)),
                          page_state=new_item_dialog.BugPageState(
                              f"http://127.0.0.1:{self.port}/console/review.html#owner=builds",
                              new_item_dialog.PageViewport(1280, 800, True), 1.5, (), (), "Owner builds", screenshot))
        return case.root / "page-states", cache, request

    def test_published_builds_page_versions_each_write_in_one_second(self) -> None:
        from scripts.build_queue import memory_files

        output = self.root / "builds"
        output.mkdir()
        _ = conf.path("memory_feed").write_text(f"output_folder={output}\n", encoding="utf-8")
        page = output / memory_files.PAGE_NAME
        route = f"/builds/{memory_files.PAGE_NAME}"
        source = memory_files.PAGE_SOURCE.read_bytes()
        versions: list[str] = []
        for offset in (100_000_000, 200_000_000):
            with self.subTest(offset=offset):
                _ = page.write_bytes(source)
                mark = 1_700_000_000_000_000_000 + offset
                os.utime(page, ns=(mark, mark))
                reply = self.request(route, headers={"Accept-Encoding": "gzip"})
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.headers.get("content-encoding"), "gzip")
                version = reply.headers.get("x-builds-page-version", "")
                self.assertTrue(version)
                self.assertIn(f'<meta name="builds-page-version" content="{version}">'.encode(),
                              gzip.decompress(reply.body))
                versions.append(version)
                with (socket.create_connection(("127.0.0.1", self.port), TEST_HANG_GUARD_SECS) as client,
                      client.makefile("rb") as head_reply):
                    client.sendall((f"HEAD {route} HTTP/1.0\r\n"
                                    + "Host: 127.0.0.1\r\nAccept-Encoding: gzip\r\nConnection: close\r\n\r\n").encode())
                    raw = head_reply.read()
                head, delimiter, body = raw.partition(b"\r\n\r\n")
                self.assertTrue(delimiter)
                status_line, _, raw_headers = head.partition(b"\r\n")
                self.assertEqual(status_line.split()[1:2], [b"200"])
                received = parse_headers(BytesIO(raw_headers))
                for name in ("X-Builds-Page-Version", "Content-Encoding", "Content-Length", "Vary"):
                    self.assertEqual(received[name], reply.headers[name.lower()])
                self.assertEqual(len(body), 0, "HEAD sent a response body")
        self.assertEqual(len(set(versions)), 2)

    def test_only_the_published_aws_machines_path_matches_the_console_page(self) -> None:
        output = self.root / "AWS reports"
        output.mkdir()
        leaf = machines_page.PAGE_NAME
        _ = (output / leaf).write_text("<h1>AWS Machines</h1>", encoding="utf-8")
        _ = write_config_fixture(conf.path("aws_page"), f"output_folder={output}\n")
        self.assertEqual(serve.published_console_page(self.root, f"/AWS reports/{leaf}"), "aws_machines")
        self.assertEqual(serve.capture_page_key(self.root, f"/AWS%20reports/{leaf}"), "aws_machines")
        self.assertEqual(self.request(f"/AWS%20reports/{leaf}").body, b"<h1>AWS Machines</h1>")
        for path in (f"/{leaf}", f"/elsewhere/{leaf}", "/AWS reports/other.html"):
            with self.subTest(path=path):
                self.assertEqual(serve.published_console_page(self.root, path), "")

    def test_bug_captures_the_encoded_aws_page_path(self) -> None:
        from scripts.review_links.review_link import snapshot_url
        from scripts.review_links.test_review_submissions import PNG

        folder, cache, request = self.page_bug_fixture(screenshot=True)
        state = request.page_state
        assert state is not None
        _ = write_config_fixture(conf.path("console"), f"page.aws.owner={request.recipient_id}\n")
        output = self.root / "AWS reports"
        output.mkdir()
        _ = write_config_fixture(conf.path("aws_page"), f"output_folder={output}\n")
        page = output / aws_page.PAGE_NAME
        _ = page.write_text("<!doctype html><html><head><title>AWS</title></head><body>AWS reports</body></html>")
        url = snapshot_url(self.root, page, host="127.0.0.1", port=self.port)
        place = urlsplit(url).path
        self.assertIn("AWS%20reports", place)
        data = new_item_dialog.PageDataEvidence("AWS", (("AWS reports",),))
        request = replace(request, page="aws", evidence=data, page_state=replace(state, url=url))
        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=base64.b64decode(PNG)) as capture,
              patch.object(change_page, "send_to_staff") as deliver):
            self.assertEqual(self.request(place).status, 200)
            capture_key = self.start_page_capture(place, 1280, 800)
            self.assertEqual(self.page_capture_preview(capture_key).body, base64.b64decode(PNG))
            fields = {**asdict(request), "token": self.server.new_item_token,
                      "capture_key": capture_key}
            response = self.new_item_http(json.dumps(fields).encode(), finished=True)
        self.assertEqual(response.status, 200, response.body)
        deliver.assert_called_once()
        capture.assert_called_once_with(
            "/test/firefox", f"http://127.0.0.1:{self.port}{urlsplit(place).path}",
            live_capture(new_item_dialog.PageCaptureRequest(place, 1280, 800, True)))
        key = cast(dict[str, str], json.loads(response.body))["key"]
        self.assertIn(b"Screenshot of AWS", cache.get().body(key))
        path, = folder.glob("*.json")
        record = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(record["url"], url)
        self.assertEqual(record["screenshot"], review_submissions.PAGE_SCREENSHOT.id)

    def test_bug_send_trims_a_long_url_with_or_without_a_screenshot(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        folder, cache, request = self.page_bug_fixture()
        state = request.page_state
        assert state is not None
        prefix = f"http://127.0.0.1:{self.port}{review_page.PAGE_PATH}#q="
        url = prefix + "x" * (9_075 - len(prefix))
        limit = new_item_dialog.MAX_PAGE_URL_LENGTH
        self.assertGreater(len(url), limit)
        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=base64.b64decode(PNG)) as capture,
              patch.object(change_page, "send_to_staff") as deliver):
            for checked in (False, True):
                with self.subTest(checked=checked):
                    attempt = replace(request, request_id="r2-" + uuid4().hex,
                                      page_state=replace(state, url=url, include_screenshot=checked))
                    fields = {**asdict(attempt), "token": self.server.new_item_token}
                    viewport = state.viewport
                    if checked:
                        capture_key = self.start_page_capture()
                        self.assertEqual(self.page_capture_preview(capture_key).status, 200)
                        fields["capture_key"] = capture_key
                        viewport = new_item_dialog.PageViewport(876, 640, True)
                    response = self.new_item_http(json.dumps(fields).encode(), finished=True)
                    self.assertEqual(response.status, 200, response.body)
                    key = cast(dict[str, str], json.loads(response.body))["key"]
                    origin = review_items.submission_origin(cache.get().records[key])
                    assert isinstance(origin, new_item_dialog.ReviewSubmission)
                    self.assertEqual(origin.page_state, replace(
                        state, url=url[:limit], viewport=viewport, include_screenshot=checked))
                    path = folder / (origin.request_id + ".json")
                    record = cast(dict[str, object], json.loads(path.read_text()))
                    self.assertEqual(record["url"], url[:limit])
                    self.assertEqual(record["screenshot"], review_submissions.PAGE_SCREENSHOT.id if checked else None)
        self.assertEqual(deliver.call_count, 2)
        capture.assert_called_once()

    def test_r2_bug_without_a_capture_key_keeps_the_page_data(self) -> None:
        folder, cache, request = self.page_bug_fixture(screenshot=True)
        with (patch.object(change_page, "send_to_staff") as deliver,
              patch.object(serve, "page_screenshot") as capture):
            reply = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(reply.status, 200, reply.body)
        capture.assert_not_called()
        deliver.assert_called_once()
        path, = folder.glob("*.json")
        record = cast(dict[str, object], json.loads(path.read_text()))
        self.assertIsNone(record["screenshot"])
        result = cast(dict[str, str], json.loads(reply.body))
        self.assertIn(b"Page data", cache.get().body(result["key"]))

    def test_r2_bug_without_a_screenshot_keeps_the_reported_viewport(self) -> None:
        folder, cache, request = self.page_bug_fixture()
        state = request.page_state
        assert state is not None and state.viewport is not None
        with (patch.object(change_page, "send_to_staff"),
              patch.object(serve, "page_screenshot") as capture):
            reply = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(reply.status, 200, reply.body)
        capture.assert_not_called()
        result = cast(dict[str, str], json.loads(reply.body))
        origin = review_items.submission_origin(cache.get().records[result["key"]])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        self.assertEqual(origin.page_state, state)
        path, = folder.glob("*.json")
        record = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(record["viewport"], asdict(state.viewport))
        self.assertIsNone(record["screenshot"])

    def test_r2_review_send_attaches_the_pending_capture_to_the_saved_item(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        server = self.server
        started, release, completed = (threading.Event() for _ in range(3))
        image = base64.b64decode(PNG)
        capture_page = server.capture_page

        def screenshot(_firefox: str, _url: str, _capture: new_item_dialog.LivePageCapture) -> bytes:
            started.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise OSError("The fixture did not release Firefox.")
            return image

        def capture(key: str, firefox: str, url: str, request: new_item_dialog.LivePageCapture) -> None:
            try:
                capture_page(key, firefox, url, request)
            finally:
                completed.set()

        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="review", request_id="r2-" + uuid4().hex,
                          evidence=new_item_dialog.PageDataEvidence("Review", (("Item", "State"),)))
        with (patch.object(server, "review_cache", cache),
              patch.object(server, "delivery_status", case.status),
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", side_effect=screenshot),
              patch.object(server, "capture_page", side_effect=capture),
              patch.object(change_page, "send_to_staff") as deliver):
            capture_key = self.start_page_capture()
            try:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                fields = {**asdict(request), "token": server.new_item_token, "capture_key": capture_key}
                body = json.dumps(fields).encode()
                first = self.new_item_http(body, finished=True)
                self.assertEqual(first.status, 200, first.body)
                saved = cast(dict[str, str], json.loads(first.body))
                item = cache.get().records[saved["key"]]
                self.assertEqual(item.owner, owner.id)
                origin = review_items.submission_origin(item)
                assert isinstance(origin, new_item_dialog.ReviewSubmission)
                self.assertEqual(origin.images, ())
                retry = self.new_item_http(body, finished=True)
                self.assertEqual(retry.status, 200, retry.body)
                self.assertEqual(json.loads(retry.body)["key"], saved["key"])
                other = {**fields, "request_id": "r2-" + uuid4().hex}
                rejected = self.new_item_http(json.dumps(other).encode(), finished=True)
                self.assertEqual(rejected.status, 409, rejected.body)
                deliver.assert_called_once()
            finally:
                release.set()
                self.assertTrue(completed.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(list(cache.get().records), [saved["key"]])
            attachment = self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
                {"key": saved["key"], "id": review_submissions.PAGE_SCREENSHOT.id}))
            self.assertEqual(attachment, HttpReply(200, "image/png", image))

    def test_r2_bug_with_an_expired_or_failed_capture_keeps_page_details(self) -> None:
        folder, cache, request = self.page_bug_fixture(screenshot=True)
        state = request.page_state
        assert state is not None and state.viewport is not None
        server = self.server
        failed = server.page_captures.start(live_capture())
        self.assertTrue(failed)
        self.assertIsNone(server.page_captures.complete(failed, new_item_dialog.NO_PAGE_SCREENSHOT))
        with patch.object(serve, "PAGE_CAPTURE_TTL_SECONDS", 0):
            expired = server.page_captures.start(live_capture())
        self.assertTrue(expired)

        with (patch.object(change_page, "send_to_staff") as deliver,
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", side_effect=OSError("The screenshot is unavailable."))):
            for capture_key in (expired, failed):
                with self.subTest(capture_key=capture_key):
                    attempt = replace(request, request_id="r2-" + uuid4().hex)
                    fields = {**asdict(attempt), "token": server.new_item_token, "capture_key": capture_key}
                    body = json.dumps(fields).encode()
                    reply = self.new_item_http(body, finished=True)
                    self.assertEqual(reply.status, 200, reply.body)
                    saved = cast(dict[str, str], json.loads(reply.body))
                    item = cache.get().records[saved["key"]]
                    self.assertEqual(item.owner, request.recipient_id)
                    origin = review_items.submission_origin(item)
                    assert isinstance(origin, new_item_dialog.ReviewSubmission)
                    self.assertEqual((origin.page_state, origin.evidence, origin.images), (state, request.evidence, ()))
                    record = cast(dict[str, object], json.loads((folder / (origin.request_id + ".json")).read_text()))
                    self.assertEqual(record["viewport"], asdict(state.viewport))
                    self.assertIsNone(record["screenshot"])
                    retry = self.new_item_http(body, finished=True)
                    self.assertEqual(retry.status, 200, retry.body)
                    self.assertEqual(json.loads(retry.body)["key"], saved["key"])
        self.assertEqual(deliver.call_count, 2)
        self.assertEqual(len(cache.get().records), 2)

    def test_capture_key_from_before_a_restart_expires_without_filing(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture()
        server = self.server
        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=base64.b64decode(PNG)),
              patch.object(change_page, "send_to_staff") as deliver):
            capture_key = self.start_page_capture()
            self.assertEqual(self.page_capture_preview(capture_key).status, 200)
            old_token = server.new_item_token
            with (patch.object(server, "new_item_token", "new-token"),
                  patch.object(server, "page_captures", serve.PageCaptures(self.root / ".review-link-empty-captures"))):
                for kind in (new_item_dialog.SubmissionKind.QUESTION, new_item_dialog.SubmissionKind.INVESTIGATION):
                    with self.subTest(kind=kind):
                        attempt = replace(request, kind=kind, page_state=None, request_id="r6-" + uuid4().hex)
                        fields = {**asdict(attempt), "token": old_token, "capture_key": capture_key}
                        stale = self.new_item_http(json.dumps(fields).encode(), finished=True)
                        self.assertEqual(stale.status, 403, stale.body)
                        self.assertEqual(json.loads(stale.body)["code"], "stale_token")
                        fields["token"] = server.new_item_token
                        reply = self.new_item_http(json.dumps(fields).encode(), finished=True)
                        self.assertEqual(reply.status, 409, reply.body)
                        self.assertEqual(json.loads(reply.body), {
                            "code": "screenshot_expired", "error": "The screenshot expired."})
            self.assertEqual(cache.get().records, {})
            deliver.assert_not_called()

        builds = self.root / "builds"
        builds.mkdir(exist_ok=True)
        _ = write_config_fixture(conf.path("memory_feed"), f"output_folder={builds}\n")
        _ = write_config_fixture(conf.path("console"), f"page.builds.owner={request.recipient_id}\n")
        place = f"/builds/{memory_files.PAGE_NAME}?show=all"
        capture = replace(FIXTURE_CAPTURE, place=place)
        state = request.page_state
        assert state is not None
        with (patch.object(change_page, "send_to_staff") as deliver,
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(server, "launch_page_capture") as launch):
            for choice in ("renew", "omit"):
                with self.subTest(screenshot=choice):
                    attempt = replace(request, page="builds", request_id="r6-" + uuid4().hex,
                                      evidence=new_item_dialog.PageDataEvidence("Builds", (("Step", "State"),)),
                                      page_state=replace(state, url=f"http://127.0.0.1:{self.port}{place}",
                                                         title="Builds", include_screenshot=False, viewport=None))
                    fields = {**asdict(attempt), "token": server.new_item_token}
                    key = attempt.request_id + uuid4().hex
                    expired = self.new_item_http(json.dumps({**fields, "capture_key": key}).encode(), finished=True)
                    self.assertEqual((expired.status, json.loads(expired.body)["code"]), (409, "screenshot_expired"))
                    if choice == "renew":
                        key = attempt.request_id + uuid4().hex
                        fields.update(capture_key=key, defer_capture=capture_fields(capture))
                    reply = self.new_item_http(json.dumps(fields).encode(), finished=True)
                    self.assertEqual(reply.status, 200, reply.body)
                    result = cast(dict[str, str], json.loads(reply.body))
                    details = review_items.submission_origin(cache.get().records[result["key"]])
                    assert isinstance(details, new_item_dialog.ReviewSubmission)
                    self.assertEqual((details.page, details.page_state, details.evidence, details.images),
                                     ("builds", attempt.page_state, attempt.evidence, ()))
                    if choice == "renew":
                        self.assertEqual(details.capture_intent, new_item_dialog.DeferredCaptureIntent(
                            key, attempt.request_id, capture))
                        launch.assert_called_once_with(key, "/test/firefox", live_capture(capture), queued=True)
                    else:
                        self.assertIs(details.capture_intent, new_item_dialog.NoDeferredCapture.ABSENT)
                        self.assertEqual(launch.call_count, 1)
                    retry = self.new_item_http(json.dumps(fields).encode(), finished=True)
                    self.assertEqual((retry.status, json.loads(retry.body)["id"]), (200, result["id"]))
            self.assertEqual(deliver.call_count, 2)
            self.assertEqual(len(investigation.records(request.recipient_id)), 2)

    def test_capture_keys_keep_ready_images_and_resume_pending_previews_after_restart(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture()
        server = self.server
        image = base64.b64decode(PNG)
        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=image) as screenshot,
              patch.object(change_page, "send_to_staff") as deliver):
            ready = self.start_page_capture()
            self.assertEqual(self.page_capture_preview(ready).body, image)
            pending = server.page_captures.start(live_capture())
            self.assertTrue(pending)
            old_token = server.new_item_token
            with (patch.object(server, "new_item_token", secrets.token_urlsafe()),
                  patch.object(server, "page_captures", serve.PageCaptures(self.root / serve.PAGE_CAPTURE_FOLDER))):
                self.assertEqual(self.page_capture_preview(pending, token=old_token).status, 403)
                self.assertEqual(screenshot.call_count, 1)
                self.assertEqual(self.page_capture_preview(ready).body, image)
                self.assertEqual(screenshot.call_count, 1)
                with server.capture_slot, patch.object(serve, "PAGE_CAPTURE_PREVIEW_SECONDS", 0):
                    for _ in range(2):
                        self.assertEqual(self.page_capture_preview(pending).status, 202)
                    self.assertEqual(screenshot.call_count, 1)
                self.assertEqual(self.page_capture_preview(pending), HttpReply(200, "image/png", image))
                self.assertEqual(screenshot.call_count, 2)
                screenshot.assert_called_with(
                    "/test/firefox", f"http://127.0.0.1:{self.port}{FIXTURE_CAPTURE.place}", live_capture())
                attempt = replace(request, request_id="r6-" + uuid4().hex)
                body = json.dumps({**asdict(attempt), "token": server.new_item_token, "capture_key": pending}).encode()
                filed = self.new_item_http(body, finished=True)
                self.assertEqual(filed.status, 200, filed.body)
                retry = self.new_item_http(body, finished=True)
                self.assertEqual(retry.status, 200, retry.body)
                self.assertEqual(json.loads(retry.body)["key"], json.loads(filed.body)["key"])
                self.assertEqual(self.page_capture_preview(pending).status, 404)
                key = cast(dict[str, str], json.loads(filed.body))["key"]
                attachment = self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
                    {"key": key, "id": review_submissions.PAGE_SCREENSHOT.id}))
                self.assertEqual(attachment, HttpReply(200, "image/png", image))
            self.assertEqual(len(cache.get().records), 1)
            deliver.assert_called_once()

    def test_send_binds_the_capture_before_the_browser_leaves(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        folder, cache, request = self.page_bug_fixture()
        server = self.server
        image = base64.b64decode(PNG)
        attempt = replace(request, request_id="r6-" + uuid4().hex)
        pending = attempt.request_id + uuid4().hex
        fields = {**asdict(attempt), "token": server.new_item_token, "capture_key": pending,
                  "defer_capture": capture_fields()}
        body = json.dumps(fields).encode()
        url = f"http://127.0.0.1:{self.port}{FIXTURE_CAPTURE.place}"
        with (patch.object(change_page, "send_to_staff") as deliver,
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(server, "launch_page_capture") as launch,
              patch.object(serve, "page_screenshot", return_value=image)):
            foreign = json.dumps({**fields, "request_id": "r6-" + uuid4().hex}).encode()
            self.assertEqual(self.new_item_http(foreign, finished=True).status, 400)
            malformed = json.dumps({**fields, "capture_key": pending[:-1] + "x"}).encode()
            self.assertEqual(self.new_item_http(malformed, finished=True).status, 400)
            self.assertEqual(cache.get().records, {})
            launch.assert_not_called()

            first = self.new_item_http(body, finished=True)
            self.assertEqual(first.status, 200, first.body)
            saved = cast(dict[str, str], json.loads(first.body))
            self.assertEqual(len(cache.get().records), 1)
            viewport = new_item_dialog.PageViewport(876, 640, True)
            start = json.dumps({"token": server.new_item_token, "capture_key": pending,
                                "page_capture": capture_fields()}).encode()
            self.assertEqual(self.new_item_http(start).status, 202)
            launch.assert_called_once_with(pending, "/test/firefox", live_capture(), queued=True)
            server.page_captures.discard(pending)
            stored = serve.PageCaptures(self.root / serve.PAGE_CAPTURE_FOLDER)
            saved_key = next(iter(stored.bound_work()))[2]
            self.assertEqual(saved_key.item_id, saved["id"])
            with self.assertRaises(record_store.SubmissionConflict):
                _ = stored.bind(pending, attempt.request_id, replace(saved_key, item_id="I999"))

            server.capture_queued_page(pending, "/test/firefox", url, live_capture())
            unbound = server.page_captures.start(live_capture())
            self.assertIsNone(server.page_captures.complete(unbound, new_item_dialog.PageScreenshot(image, viewport)))
            self.assertEqual(self.page_capture_preview(unbound), HttpReply(200, "image/png", image))
            restored = serve.PageCaptures(self.root / serve.PAGE_CAPTURE_FOLDER)
            with patch.object(server, "page_captures", restored):
                filed_retry = self.new_item_http(body, finished=True)
                self.assertEqual(filed_retry.status, 200, filed_retry.body)
                self.assertEqual(json.loads(filed_retry.body)["key"], saved["key"])
            attachment = self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
                {"key": saved["key"], "id": review_submissions.PAGE_SCREENSHOT.id}))
            self.assertEqual(attachment, HttpReply(200, "image/png", image))
            self.assertEqual(len(cache.get().records), 1)
            self.assertEqual(len(investigation.records(request.recipient_id)), 1)
            case, = folder.glob("*.json")
            fields = cast(dict[str, object], json.loads(case.read_text()))
            self.assertEqual(fields["screenshot"], review_submissions.PAGE_SCREENSHOT.id)
            self.assertEqual(fields["viewport"], asdict(viewport))
            deliver.assert_called_once()

    def test_list_retry_keeps_the_capture_after_a_lost_send_response(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture()
        keeper = self.map_list_recipient(request.recipient_id)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        server = self.server
        page_capture = replace(FIXTURE_CAPTURE, place=studio_page.PAGE_PATH)
        url = f"http://127.0.0.1:{self.port}{page_capture.place}"
        attempt = replace(request, page="list", kind=new_item_dialog.SubmissionKind.INVESTIGATION,
                          request_id="r6-" + uuid4().hex, page_state=None,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        key = attempt.request_id + uuid4().hex
        token = server.new_item_token
        fields = {**asdict(attempt), "token": token, "capture_key": key, "defer_capture": capture_fields(page_capture)}
        body = json.dumps(fields).encode()
        studio_retry = json.dumps({**fields, "page": "studio"}).encode()
        handler = cast(type[serve.ReviewLinksHandler], server.RequestHandlerClass)
        respond = handler.json_response
        lost: dict[str, object] = {}
        image = base64.b64decode(PNG)

        def lose_first_reply(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object]) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200 and "key" in fields and not lost:
                lost.update(fields)
                active.close_connection = True
                return
            respond(active, status, fields)

        with (patch.object(change_page, "send_to_staff") as deliver,
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(server, "launch_page_capture") as launch,
              patch.object(serve, "page_screenshot", return_value=image),
              patch.object(handler, "json_response", lose_first_reply)):
            start = json.dumps({"token": token, "capture_key": key, "page_capture": capture_fields(page_capture)}).encode()
            self.assertEqual(self.new_item_http(start).status, 202)
            with self.assertRaises(RemoteDisconnected):
                _ = self.new_item_http(body, finished=True)
            retry = self.new_item_http(studio_retry, finished=True)
            self.assertEqual(retry.status, 200, retry.body)
            confirmed = cast(dict[str, str], json.loads(retry.body))
            self.assertEqual(confirmed["key"], lost["key"])
            changed = json.dumps({**asdict(attempt), "token": token, "capture_key": key,
                                  "defer_capture": capture_fields(page_capture), "words": "Changed after Send."}).encode()
            replay = self.new_item_http(changed, finished=True)
            self.assertEqual(replay.status, 409, replay.body)
            self.assertEqual(json.loads(replay.body)["key"], confirmed["key"])
            launch.assert_called_once_with(key, "/test/firefox", live_capture(page_capture), queued=False)
            server.capture_page(key, "/test/firefox", url, live_capture(page_capture))
            attachment = self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
                {"key": confirmed["key"], "id": review_submissions.PAGE_SCREENSHOT.id}))
            self.assertEqual(attachment, HttpReply(200, "image/png", image))
            self.assertEqual(len(cache.get().records), 1)
            self.assertEqual(len(investigation.records(request.recipient_id)), 1)
            self.assertEqual(the_list.records(request.recipient_id), [])
            row, = the_list.records(keeper.id)
            self.assertEqual(row.owner, request.recipient_id)
            assert isinstance(row.report, the_list.ListReport)
            self.assertEqual(row.report.evidence_key, confirmed["key"])
            deliver.assert_called_once()

    def test_deferred_capture_failure_keeps_the_item_and_page_data(self) -> None:
        _, cache, request = self.page_bug_fixture()
        keeper = self.map_list_recipient(request.recipient_id)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        keys: set[str] = set()
        with (patch.object(change_page, "send_to_staff") as deliver,
              patch.object(self.server, "launch_page_capture") as launch):
            for page, prefix, kind, path in (
                    ("review", "r6-", new_item_dialog.SubmissionKind.BUG, review_page.PAGE_PATH),
                    ("list", "r2-", new_item_dialog.SubmissionKind.INVESTIGATION, list_page.PAGE_PATH)):
                other_page = list_page.PAGE_PATH if page == "review" else review_page.PAGE_PATH
                for failure, capture in (
                        ("viewport", capture_fields(replace(FIXTURE_CAPTURE, place=path, width=239))),
                        ("long address", capture_fields(replace(FIXTURE_CAPTURE, place=path + "?q=" + "a" * 2048))),
                        ("invalid address", capture_fields(replace(FIXTURE_CAPTURE, place="//example.invalid"))),
                        ("different page", capture_fields(replace(FIXTURE_CAPTURE, place=other_page))),
                        ("invalid capture object", "invalid"),
                        ("snapshot limit", capture_fields(replace(FIXTURE_CAPTURE, place=path),
                                                          "x" * (new_item_dialog.MAX_LIVE_CAPTURE_DOCUMENT_BYTES + 1)))):
                    with self.subTest(page=page, failure=failure):
                        attempt = replace(request, page=page, kind=kind, request_id=prefix + uuid4().hex,
                                          words=f"Report the {failure}.",
                                          page_state=request.page_state if page == "review" else None)
                        key = attempt.request_id + uuid4().hex
                        body = json.dumps({**asdict(attempt), "token": self.server.new_item_token, "capture_key": key,
                                           "defer_capture": capture}).encode()
                        response = self.new_item_http(body, finished=True)
                        self.assertEqual(response.status, 200, response.body)
                        saved = cast(dict[str, str], json.loads(response.body))
                        keys.add(saved["key"])
                        details = review_items.submission_origin(cache.get().records[saved["key"]])
                        assert isinstance(details, new_item_dialog.ReviewSubmission)
                        self.assertEqual((details.evidence, details.images), (attempt.evidence, ()))
                        self.assertEqual(details.capture_intent, new_item_dialog.DeferredCaptureIntent(
                            key, attempt.request_id, new_item_dialog.UnavailableCapture.UNAVAILABLE))
                        self.assertEqual(self.page_capture_preview(key).status, 404)
                        retry = self.new_item_http(body, finished=True)
                        self.assertEqual(retry.status, 200, retry.body)
                        confirmed = cast(dict[str, str], json.loads(retry.body))
                        self.assertEqual((confirmed["id"], confirmed["key"]), (saved["id"], saved["key"]))
            launch.assert_not_called()
            self.assertEqual(deliver.call_count, 12)
            self.assertEqual(the_list.records(request.recipient_id), [])
            rows = the_list.records(keeper.id)
            self.assertEqual(len(rows), 12)
            self.assertEqual({row.owner for row in rows}, {request.recipient_id})
            self.assertEqual({row.report.evidence_key for row in rows
                              if isinstance(row.report, the_list.ListReport)}, keys)

    def test_restart_recovers_a_staged_snapshot_before_the_receipt_exists(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        folder, cache, request = self.page_bug_fixture()
        server = self.server
        attempt = replace(request, request_id="r6-" + uuid4().hex)
        key = attempt.request_id + uuid4().hex
        body = json.dumps({**asdict(attempt), "token": server.new_item_token, "capture_key": key,
                           "defer_capture": capture_fields()}).encode()
        image = base64.b64decode(PNG)
        with (patch.object(change_page, "send_to_staff") as deliver,
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(server, "launch_page_capture") as launch,
              patch.object(serve, "page_screenshot", return_value=image)):
            with patch.object(server, "process_committed_capture"):
                response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            saved_key = cast(dict[str, str], json.loads(response.body))["key"]
            details = review_items.submission_origin(cache.get().records[saved_key])
            assert isinstance(details, new_item_dialog.ReviewSubmission)
            receipt = review_submissions.image_folder(details).parent / "receipt.json"
            _ = receipt.rename(receipt.with_name("pending.json"))
            store = self.root / serve.PAGE_CAPTURE_FOLDER
            self.assertEqual(details.capture_intent, new_item_dialog.DeferredCaptureIntent(key, attempt.request_id, FIXTURE_CAPTURE))
            self.assertEqual((store / key).read_bytes().partition(b"\n")[2], FIXTURE_DOCUMENT.encode())
            with patch.object(server, "page_captures", serve.PageCaptures(store)):
                server.recover_page_captures()
                launch.assert_called_once_with(key, "/test/firefox", live_capture(), queued=True)
                with patch.object(review_submissions, "record_deferred_bug_screenshot", side_effect=OSError("Case write")):
                    server.capture_queued_page(key, "/test/firefox",
                                               f"http://127.0.0.1:{self.port}{FIXTURE_CAPTURE.place}", live_capture())
                ready, = server.page_captures.bound_work()
                self.assertIsInstance(ready[1], new_item_dialog.PageScreenshot)
                proof = store / key
                header, _, png = proof.read_bytes().partition(b"\n")
                values = cast(dict[str, object], json.loads(header))
                _ = proof.write_bytes(json.dumps({**values, "expires": 0}).encode() + b"\n" + png)
                restored = serve.PageCaptures(store)
                ready_key, ready_image, target = restored.bound_work()[0]
                assert isinstance(ready_image, new_item_dialog.PageScreenshot)
                with patch.object(server, "page_captures", restored):
                    server.finish_bound_capture(ready_key, target, ready_image)
                    self.assertEqual(restored.bound_work(), ())
                attachment = self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
                    {"key": saved_key, "id": review_submissions.PAGE_SCREENSHOT.id}))
                self.assertEqual(attachment, HttpReply(200, "image/png", image))
            report, = folder.glob("*.json")
            self.assertEqual(json.loads(report.read_text())["screenshot"], review_submissions.PAGE_SCREENSHOT.id)
            self.assertEqual(len(investigation.records(request.recipient_id)), 1)
            deliver.assert_called_once()

    def test_bug_evidence_write_failure_keeps_the_success_and_delivery(self) -> None:
        folder, cache, request = self.page_bug_fixture()
        events: list[str] = []
        create_text = atomic_file.create_text_atomic

        def fail_case_write(path: Path, text: str) -> bool:
            if path.parent == folder:
                events.append("evidence")
                raise OSError("The case write failed.\nFixture detail.")
            return create_text(path, text)

        def delivered(_owner: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            events.append("delivery")

        errors = StringIO()
        with (patch.object(atomic_file, "create_text_atomic", side_effect=fail_case_write),
              patch.object(change_page, "send_to_staff", side_effect=delivered),
              redirect_stderr(errors)):
            response = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(events, ["evidence", "delivery"])
        key = cast(dict[str, str], json.loads(response.body))["key"]
        self.assertIn(key, cache.get().records)
        self.assertEqual(len(investigation.records(request.recipient_id)), 1)
        self.assertEqual(list(folder.glob("*.json")), [])
        lines = [line for line in errors.getvalue().splitlines() if line.startswith("review-links Bug evidence")]
        self.assertEqual(lines, ["review-links Bug evidence for I1: The case write failed. Fixture detail."])

    def test_bug_sends_the_png_from_its_authorized_preview(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        folder, cache, request = self.page_bug_fixture(screenshot=True)
        started, release = threading.Event(), threading.Event()

        def capture(_firefox: str, _url: str, _capture: new_item_dialog.LivePageCapture) -> bytes:
            started.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise OSError("The fixture did not release Firefox.")
            return base64.b64decode(PNG)

        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", side_effect=capture) as launch,
              patch.object(change_page, "send_to_staff") as deliver,
              ThreadPoolExecutor(max_workers=1) as worker):
            capture_key = self.start_page_capture()
            try:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                denied = self.new_item_http(query="?" + urlencode({"capture_key": capture_key}))
                self.assertEqual(denied.status, 403)
                self.assertEqual(self.page_capture_preview(capture_key, token="wrong").status, 403)
                client = worker.submit(self.page_capture_preview, capture_key)
                self.assertFalse(client.done())
                deliver.assert_not_called()
                self.assertEqual(list(folder.glob("*.json")), [])
            finally:
                release.set()
            preview = client.result(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(preview, HttpReply(200, "image/png", base64.b64decode(PNG)))
            fields = {**asdict(request), "token": self.server.new_item_token,
                      "capture_key": capture_key}
            response = self.new_item_http(json.dumps(fields).encode(), finished=True)
            self.assertEqual(response.status, 200, response.body)
            key = cast(dict[str, str], json.loads(response.body))["key"]
            self.assertEqual(self.page_capture_preview(capture_key).status, 404)
            expired = {**fields, "request_id": "r2-" + uuid4().hex}
            refusal = self.new_item_http(json.dumps(expired).encode())
            self.assertEqual((refusal.status, json.loads(refusal.body)["code"]), (409, "screenshot_expired"))
            reply = self.request(review_page.ATTACHMENT_PATH + "?" +
                                 urlencode({"key": key, "id": review_submissions.PAGE_SCREENSHOT.id}))
            self.assertEqual(reply, preview)
            launch.assert_called_once()
            deliver.assert_called_once()
        path, = folder.glob("*.json")
        self.assertEqual(json.loads(path.read_text())["screenshot"], review_submissions.PAGE_SCREENSHOT.id)
        self.assertIn(b"Screenshot of Review", cache.get().body(key))

    def test_new_item_attaches_a_png_with_an_iccp_warning(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture()
        original = base64.b64decode(PNG)
        profile = bytearray(132)
        struct.pack_into(">I", profile, 0, len(profile))
        profile[8:12] = b"\x02\x10\0\0"
        profile[12:24] = b"mntrRGB XYZ "
        profile[36:40] = b"acsp"
        struct.pack_into(">III", profile, 68, 0xF6D6, 0x10000, 0xD32D)
        # Extra bytes after the zlib stream cause the libpng warning.
        iccp = png_chunk(b"iCCP", b"profile\0\0" + zlib.compress(profile) + b"x" * 40)
        image = original[:33] + iccp + original[33:]
        request = replace(request, images=(new_item_dialog.PastedImage("image/png", base64.b64encode(image).decode()),))

        with patch.object(change_page, "send_to_staff"):
            response = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(response.status, 200, response.body)
        key = cast(dict[str, str], json.loads(response.body))["key"]
        origin = review_items.submission_origin(cache.get().records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        attachment, = origin.images
        reply = self.request(review_page.ATTACHMENT_PATH + "?" + urlencode({"key": key, "id": attachment.id}))
        self.assertEqual(reply, HttpReply(200, "image/png", image))

    def test_new_item_refuses_a_libpng_read_error_with_an_iccp_warning(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture()
        request = replace(request, images=(new_item_dialog.PastedImage("image/png", PNG),))
        identified = subprocess.CompletedProcess(
            ["identify"], 1, stdout=b"PNG\n",
            stderr=(b"identify: iCCP: extra compressed data @ warning/png.c/MagickPNGWarningHandler/1534.\n"
                    + b"libpng: Read Error\n"
                    + b"identify: corrupt image @ error/png.c/ReadPNGImage/4200.\n"))

        with (patch.object(review_submissions, "_identify_image", return_value=identified),
              patch.object(change_page, "send_to_staff") as send):
            reply = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual((reply.status, json.loads(reply.body)),
                         (400, {"error": "The pasted image could not be read: Read Error."}))
        self.assertEqual(cache.get().records, {})
        send.assert_not_called()

    def test_new_item_removes_quoted_temporary_paths_from_the_decoder_error(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture()
        request = replace(request, images=(new_item_dialog.PastedImage("image/png", PNG),))
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-image's-")))

        def identify(extension: str, path: Path) -> subprocess.CompletedProcess[bytes]:
            self.assertEqual(path.parent, directory)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.read_bytes(), base64.b64decode(PNG))
            stderr = f"identify: unable to write blob '{path}': No space left on device `{path}'"
            return subprocess.CompletedProcess(
                ["identify", f"{extension}:{path}"], 1, stdout=b"",
                stderr=stderr.encode() + b" @ error/blob.c/WriteBlob/1400.\n")

        create_source = partial(tempfile.NamedTemporaryFile, dir=directory)
        with (patch.object(tempfile, "NamedTemporaryFile", side_effect=create_source),
              patch.object(review_submissions, "_identify_image", side_effect=identify),
              patch.object(change_page, "send_to_staff") as send):
            reply = self.new_item_http(self.new_item_body(request), finished=True)
        error = "The pasted image could not be read: unable to write blob: No space left on device."
        self.assertEqual((reply.status, json.loads(reply.body)), (400, {"error": error}))
        self.assertEqual(list(directory.iterdir()), [])
        self.assertEqual(cache.get().records, {})
        send.assert_not_called()

    def test_new_item_reports_the_warning_for_a_truncated_jpeg(self) -> None:
        _, cache, request = self.page_bug_fixture()
        jpeg = subprocess.check_output(["magick", "-size", "64x64", "gradient:", "jpeg:-"], timeout=4)
        image = base64.b64encode(jpeg[:-40]).decode()
        request = replace(request, images=(new_item_dialog.PastedImage("image/jpeg", image),))

        with patch.object(change_page, "send_to_staff") as send:
            reply = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual((reply.status, json.loads(reply.body)),
                         (400, {"error": "The pasted image could not be read: Premature end of JPEG file."}))
        self.assertEqual(cache.get().records, {})
        send.assert_not_called()

    def test_new_item_reports_the_image_error_for_an_oversized_png(self) -> None:
        _, cache, request = self.page_bug_fixture()
        width = 9000
        image = (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, 1, 1, 0, 0, 0, 0))
                 + png_chunk(b"IDAT", zlib.compress(bytes(1 + (width + 7) // 8))) + png_chunk(b"IEND", b""))
        request = replace(request, images=(new_item_dialog.PastedImage("image/png", base64.b64encode(image).decode()),))

        with patch.object(change_page, "send_to_staff") as send:
            reply = self.new_item_http(self.new_item_body(request), finished=True)
        error = "The pasted image could not be read: Image width exceeds user limit in IHDR."
        self.assertEqual((reply.status, json.loads(reply.body)), (400, {"error": error}))
        self.assertEqual(cache.get().records, {})
        send.assert_not_called()

    def test_new_item_names_both_image_types_when_the_decoder_reports_a_mismatch(self) -> None:
        from scripts.review_links.test_review_submissions import PNG, identify_fixture_image

        _, cache, request = self.page_bug_fixture()
        request = replace(request, images=(new_item_dialog.PastedImage("image/jpeg", PNG),))
        with (patch.object(review_submissions, "_identify_image", side_effect=identify_fixture_image),
              patch.object(change_page, "send_to_staff") as send):
            reply = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual((reply.status, json.loads(reply.body)),
                         (400, {"error": "The pasted image is a PNG, not a JPEG."}))
        self.assertEqual(cache.get().records, {})
        send.assert_not_called()

    def test_bug_page_data_preserves_the_full_pasted_image_budget(self) -> None:
        folder, _, request = self.page_bug_fixture()
        state = request.page_state
        assert state is not None
        errors = (new_item_dialog.PageScriptError('"' * 512, '\\' * 2048, 9, 3, "2026-11-18T16:05:00Z"),) * 20
        state = replace(state, script_errors=errors, notices=('"' * 512,) * 48)
        data = new_item_dialog.PageDataEvidence("Review", (("😀" * 240,) * 16,) * 4)
        mb = 1024 * 1024
        images = tuple(new_item_dialog.PastedImage("image/png", base64.b64encode(byte * (size * mb)).decode())
                       for byte, size in ((b"A", 5), (b"B", 5), (b"C", 2)))
        request = replace(request, images=images, evidence=data, page_state=state, words="😀" * 20_000)
        payload = self.new_item_body(request)
        former_limit = 4 * ((new_item_dialog.MAX_TOTAL_IMAGE_BYTES + 2) // 3) + 256 * 1024
        self.assertGreater(len(payload), former_limit)
        identified = subprocess.CompletedProcess(["identify"], 0, stdout=b"PNG\n")
        with (patch.object(review_submissions, "_identify_image", return_value=identified) as identify,
              patch.object(change_page, "send_to_staff"), patch.object(serve, "page_screenshot") as screenshot):
            response = self.new_item_http(payload, finished=True)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(identify.call_count, len(images))
        screenshot.assert_not_called()
        path, = folder.glob("*.json")
        self.assertEqual(json.loads(path.read_text())["page_data"]["rows"], [list(row) for row in data.rows])

    def test_bug_owner_retry_adds_page_state_to_a_standard_bug_once(self) -> None:
        from scripts.review_links.test_review_submissions import EVIDENCE

        folder, cache, request = self.page_bug_fixture()
        morty = fixture_member("producer", name="morty")
        _ = conf.path("producer_map").write_text(f"{request.recipient_id} = {morty.id}\n", encoding="utf-8")
        standard = replace(request, page="", page_state=None, evidence=EVIDENCE)
        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        respond = handler.json_response
        lost: list[str] = []

        def lose_standard_reply(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object]) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200 and not lost:
                lost.append(str(fields["key"]))
                active.close_connection = True
                return
            respond(active, status, fields)

        with (patch.object(handler, "json_response", lose_standard_reply),
              patch.object(change_page, "send_to_staff") as deliver):
            with self.assertRaises(RemoteDisconnected):
                _ = self.new_item_http(self.new_item_body(standard), finished=True)
            self.assertEqual(list(folder.glob("*.json")), [])
            response = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(response.status, 200, response.body)
            key = cast(dict[str, str], json.loads(response.body))["key"]
            self.assertEqual(lost, [key])
            records = list(folder.glob("*.json"))
            self.assertEqual(len(records), 1, "The retry did not save the case for the Standard Bug.")
            path, = records
            before = path.stat()
            retry = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(retry.status, 200, retry.body)
            self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))
            deliver.assert_called_once()
        item = cache.get().records[key]
        origin = review_items.submission_origin(item)
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        self.assertEqual(origin.evidence, EVIDENCE)
        self.assertEqual(origin.bug_page_data, request.evidence)
        self.assertIn(b"<summary>Page details</summary>", cache.get().body(key))
        self.assertEqual(json.loads(path.read_text())["request_id"], origin.request_id)
        self.assertEqual(len(investigation.records(request.recipient_id)), 1)

    def test_list_bug_retry_adds_the_preview_to_the_saved_standard_bug(self) -> None:
        from scripts.review_links.test_review_submissions import EVIDENCE, PNG

        folder, cache, request = self.page_bug_fixture()
        morty = fixture_member("producer", name="morty")
        _ = conf.path("producer_map").write_text(f"{request.recipient_id} = {morty.id}\n", encoding="utf-8")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={request.recipient_id}\n")
        state = request.page_state
        assert state is not None
        place = list_page.PAGE_PATH
        request = replace(request, page="list", page_state=replace(state, url=f"http://127.0.0.1:{self.port}{place}"),
                          evidence=new_item_dialog.PageDataEvidence("List", (("Item", "State"),)))
        standard = replace(request, page="", page_state=None, evidence=EVIDENCE)
        image = base64.b64decode(PNG)
        with (patch.object(change_page, "send_to_staff") as deliver,
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=image) as capture):
            first = self.new_item_http(self.new_item_body(standard), finished=True)
            self.assertEqual(first.status, 200, first.body)
            key = cast(dict[str, str], json.loads(first.body))["key"]
            self.assertEqual(list(folder.glob("*.json")), [])
            capture_key = self.start_page_capture(place)
            preview = self.page_capture_preview(capture_key)
            self.assertEqual(preview, HttpReply(200, "image/png", image))
            fields = {**asdict(request), "token": self.server.new_item_token, "capture_key": capture_key}
            retry = self.new_item_http(json.dumps(fields).encode(), finished=True)
            self.assertEqual(retry.status, 200, retry.body)
            self.assertEqual(json.loads(retry.body)["key"], key)
            capture.assert_called_once()
            deliver.assert_called_once()
        item = cache.get().records[key]
        origin = review_items.submission_origin(item)
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        self.assertEqual(origin.evidence, EVIDENCE)
        self.assertEqual(origin.bug_page_data, request.evidence)
        body = cache.get().body(key)
        self.assertIn(b"<summary>Page details</summary>", body)
        self.assertIn(b"Screenshot of List", body)
        path, = folder.glob("*.json")
        self.assertEqual(json.loads(path.read_text())["screenshot"], review_submissions.PAGE_SCREENSHOT.id)
        self.assertEqual(self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
            {"key": key, "id": review_submissions.PAGE_SCREENSHOT.id})), preview)
        self.assertEqual(len(investigation.records(request.recipient_id)), 1)

    def test_list_investigation_retry_attaches_the_ready_preview(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        keeper = self.map_list_recipient(owner.id)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        server = self.server
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          page="list", request_id="r2-" + uuid4().hex,
                          evidence=new_item_dialog.PageDataEvidence("List", (("Item", "State"),)))
        handler = cast(type[serve.ReviewLinksHandler], server.RequestHandlerClass)
        respond = handler.json_response
        lost: dict[str, object] = {}

        def lose_first_reply(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object]) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200 and not lost:
                lost.update(fields)
                active.close_connection = True
                return
            respond(active, status, fields)

        image = base64.b64decode(PNG)
        with (patch.object(server, "review_cache", cache),
              patch.object(server, "delivery_status", case.status),
              patch.object(handler, "json_response", lose_first_reply),
              patch.object(change_page, "send_to_staff") as deliver):
            with self.assertRaises(RemoteDisconnected):
                _ = self.new_item_http(self.new_item_body(request), finished=True)
            key = str(lost["key"])
            origin = review_items.submission_origin(cache.get().records[key])
            assert isinstance(origin, new_item_dialog.ReviewSubmission)
            self.assertEqual(origin.images, ())
            capture_key = server.page_captures.start(live_capture())
            viewport = new_item_dialog.PageViewport(876, 640, True)
            _ = server.page_captures.complete(capture_key, new_item_dialog.PageScreenshot(image, viewport))
            preview = self.page_capture_preview(capture_key)
            self.assertEqual(preview, HttpReply(200, "image/png", image))
            fields = {**asdict(request), "token": server.new_item_token, "capture_key": capture_key}
            retry = self.new_item_http(json.dumps(fields).encode(), finished=True)
            self.assertEqual(retry.status, 200, retry.body)
            saved = cast(dict[str, str], json.loads(retry.body))
            for name in ("id", "key"):
                self.assertEqual(saved[name], lost[name])
            self.assertEqual(self.page_capture_preview(capture_key).status, 404)
            with server.page_captures.for_filing(capture_key) as capture:
                self.assertEqual(capture, new_item_dialog.FiledPageScreenshot(
                    new_item_dialog.PageScreenshot(image, viewport).digest))
            deliver.assert_called_once()
        self.assertEqual(len(investigation.records(owner.id)), 1)
        self.assertEqual(the_list.records(owner.id), [])
        row, = the_list.records(keeper.id)
        self.assertEqual(row.number, lost['list_number'])
        assert isinstance(row.report, the_list.ListReport)
        self.assertEqual((row.report.kind, row.report.evidence_key), (the_list.ReportKind.INVESTIGATION, key))
        self.assertEqual(self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
            {"key": key, "id": review_submissions.PAGE_SCREENSHOT.id})), preview)

    def test_interrupted_list_send_replaces_its_unfiled_preview(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        keeper = self.map_list_recipient(owner.id)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          page="list", request_id="r2-" + uuid4().hex)
        server = self.server
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        first_image = base64.b64decode(PNG)
        second_image = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a4WQAAAAASUVORK5CYII=")

        def send(image: bytes) -> HttpReply:
            key = server.page_captures.start(live_capture())
            viewport = new_item_dialog.PageViewport(876, 640, True)
            _ = server.page_captures.complete(key, new_item_dialog.PageScreenshot(image, viewport))
            fields = {**asdict(request), "token": server.new_item_token, "capture_key": key}
            return self.new_item_http(json.dumps(fields).encode(), finished=True)

        with (patch.object(server, "review_cache", cache),
              patch.object(server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff") as deliver):
            with patch.object(investigation, "file", side_effect=OSError("The native write stopped.")):
                first = send(first_image)
                self.assertEqual(first.status, 503, first.body)
            self.assertEqual(investigation.records(owner.id), [])
            self.assertEqual(the_list.records(owner.id), [])
            deliver.assert_not_called()
            with (patch.object(server, "new_item_token", "new-token"),
                  patch.object(server, "page_captures", serve.PageCaptures(self.root / ".review-link-empty-captures"))):
                saved = send(second_image)
                self.assertEqual(saved.status, 200, saved.body)
                fields = cast(dict[str, str], json.loads(saved.body))
                retry = send(first_image)
                self.assertEqual(retry.status, 200, retry.body)
                self.assertEqual(json.loads(retry.body)["key"], fields["key"])
            deliver.assert_called_once()
        self.assertEqual(len(investigation.records(owner.id)), 1)
        self.assertEqual(the_list.records(owner.id), [])
        row, = the_list.records(keeper.id)
        self.assertEqual(row.owner, owner.id)
        assert isinstance(row.report, the_list.ListReport)
        self.assertEqual(row.report.evidence_key, fields["key"])
        attachment = self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
            {"key": fields["key"], "id": review_submissions.PAGE_SCREENSHOT.id}))
        self.assertEqual(attachment, HttpReply(200, "image/png", second_image))

    def test_bug_owner_retry_keeps_the_evidence_of_the_file_already_saved(self) -> None:
        from scripts.review_links.test_review_submissions import EVIDENCE

        folder, cache, request = self.page_bug_fixture()
        morty = fixture_member("producer", name="morty")
        _ = conf.path("producer_map").write_text(f"{request.recipient_id} = {morty.id}\n", encoding="utf-8")
        request = replace(request, request_id="r6-" + uuid4().hex)
        standard = replace(request, page="", page_state=None, evidence=EVIDENCE)
        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        respond = handler.json_response
        lost: list[str] = []

        def lose_standard_reply(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object]) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200 and not lost:
                lost.append(str(fields["key"]))
                active.close_connection = True
                return
            respond(active, status, fields)

        with (patch.object(handler, "json_response", lose_standard_reply),
              patch.object(change_page, "send_to_staff") as deliver):
            with self.assertRaises(RemoteDisconnected):
                _ = self.new_item_http(self.new_item_body(standard), finished=True)
            self.assertEqual(list(folder.glob("*.json")), [])
            repeated = self.new_item_http(self.new_item_body(standard), finished=True)
            self.assertEqual(repeated.status, 200, repeated.body)
            key = cast(dict[str, str], json.loads(repeated.body))["key"]
            response = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(response.status, 409, response.body)
            conflict = cast(dict[str, str], json.loads(response.body))
            self.assertEqual(conflict["code"], "already_filed")
            self.assertEqual(conflict["key"], key)
            self.assertEqual(conflict["id"], cache.get().records[key].id.rsplit("/", 1)[-1])
            self.assertEqual(lost, [key])
            self.assertEqual(list(folder.glob("*.json")), [])
            deliver.assert_called_once()
        item = cache.get().records[key]
        origin = review_items.submission_origin(item)
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        self.assertEqual(origin.evidence, EVIDENCE)
        self.assertIsNone(origin.bug_page_data)
        self.assertNotIn(b"<summary>Page details</summary>", cache.get().body(key))
        self.assertEqual(len(investigation.records(request.recipient_id)), 1)

    def test_edited_send_resumes_publication_of_the_first_bug(self) -> None:
        folder, cache, request = self.page_bug_fixture()
        request = replace(request, request_id="r6-" + uuid4().hex)
        with patch.object(change_page, "send_to_staff") as send:
            with patch.object(cache, "publish_item", side_effect=OSError("Publication interrupted.")):
                failed = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(failed.status, 503)
            first, = investigation.records(request.recipient_id)
            send.assert_not_called()
            edited = replace(request, kind=new_item_dialog.SubmissionKind.INVESTIGATION,
                             words="These are the edited words.", page_state=None)
            second = self.new_item_http(self.new_item_body(edited), finished=True)
            self.assertEqual(second.status, 409)
            self.assertEqual(json.loads(second.body)["id"], first.id)
            self.assertEqual(json.loads(second.body)["code"], "already_filed")
            recipient, _, message = cast(tuple[staff.StaffId, str, str], send.call_args.args)
            self.assertEqual(recipient, request.recipient_id)
            self.assertIn(request.words, message)
            self.assertNotIn(edited.words, message)
            self.assertEqual(investigation.records(request.recipient_id), [first])
            report, = folder.glob("*.json")
            self.assertEqual(json.loads(report.read_text())["words"], request.words)
            resent = replace(edited, request_id="r6-" + uuid4().hex)
            confirmed = self.new_item_http(self.new_item_body(resent), finished=True)
            self.assertEqual(confirmed.status, 200)
        self.assertEqual(send.call_count, 2)

    def test_native_new_item_retries_the_saved_notice_after_delivery_failure(self) -> None:
        _folder, _cache, request = self.page_bug_fixture()
        _ = write_config_fixture(conf.path("review_links"), "delivery_pause_seconds=0\n")
        request = replace(request, request_id="r6-" + uuid4().hex)
        with patch.object(change_page, "send_to_staff", side_effect=OSError("Delivery interrupted.")) as send:
            failed = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(failed.status, 200, failed.body)
        first, = investigation.records(request.recipient_id)
        self.assertEqual(json.loads(failed.body)["id"], first.id)
        with patch.object(change_page, "send_to_staff") as retry:
            confirmed = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(confirmed.status, 200)
        self.assertEqual(json.loads(confirmed.body)["id"], first.id)
        self.assertEqual(investigation.records(request.recipient_id), [first])
        retry.assert_called_once_with(*send.call_args.args, **send.call_args.kwargs)

    def test_new_item_releases_the_claim_when_screenshot_save_fails(self) -> None:
        _, _, request = self.page_bug_fixture(screenshot=True)
        server = self.server
        status = server.delivery_status
        key = server.page_captures.start(live_capture())
        body = json.dumps({**asdict(request), "token": server.new_item_token, "capture_key": key}).encode()

        def fail_save(*_args: object, **_kwargs: object) -> None:
            self.assertEqual(len(status.request_attempts), 1)
            raise OSError("The screenshot save failed.")

        with (patch.object(server, "resume_page_capture"), patch.object(server, "finish_bug_evidence"),
              patch.object(change_page, "send_to_staff") as send):
            with patch.object(server.page_captures, "file", side_effect=fail_save) as save:
                failed = self.new_item_http(body, finished=True)
            self.assertEqual(failed.status, 503, failed.body)
            save.assert_called_once()
            self.assertEqual(status.request_attempts, {})
            send.assert_not_called()
            retry = self.new_item_http(body, finished=True)
            self.assertEqual(retry.status, 200, retry.body)
            send.assert_called_once()
        self.assertEqual(len(investigation.records(request.recipient_id)), 1)

    def test_new_item_releases_the_claim_when_the_claim_lock_exits_with_an_error(self) -> None:
        _, _, request = self.page_bug_fixture()
        request = replace(request, request_id="r6-" + uuid4().hex)
        status = self.server.delivery_status
        locked = status.locked
        body = self.new_item_body(request)

        @contextmanager
        def fail_claim_unlock() -> Generator[None]:
            with locked():
                had_claim = bool(status.request_attempts)
                yield
                claimed = not had_claim and bool(status.request_attempts)
            if claimed:
                raise OSError("The claim lock failed to unlock.")

        with patch.object(change_page, "send_to_staff") as send:
            with patch.object(status, "locked", side_effect=fail_claim_unlock):
                failed = self.new_item_http(body, finished=True)
            self.assertEqual(failed.status, 503, failed.body)
            self.assertEqual(status.request_attempts, {})
            send.assert_not_called()
            first, = investigation.records(request.recipient_id)
            retry = self.new_item_http(body, finished=True)
            self.assertEqual(retry.status, 200, retry.body)
            self.assertEqual(json.loads(retry.body)["id"], first.id)
            send.assert_called_once()

    def test_new_item_releases_the_claim_when_the_handover_lock_fails(self) -> None:
        _, _, request = self.page_bug_fixture()
        request = replace(request, request_id="r6-" + uuid4().hex)
        server = self.server
        status = server.delivery_status
        locked = status.locked
        body = self.new_item_body(request)

        @contextmanager
        def without_handover_lock() -> Generator[None]:
            if status.request_attempts:
                raise OSError("The handover lock failed.")
            with locked():
                yield

        with patch.object(change_page, "send_to_staff") as send:
            with patch.object(status, "locked", side_effect=without_handover_lock):
                saved = self.new_item_http(body, finished=True)
            self.assertEqual(saved.status, 200, saved.body)
            self.assertEqual(status.request_attempts, {})
            send.assert_not_called()
            retry = self.new_item_http(body, finished=True)
            self.assertEqual(retry.status, 200, retry.body)
            self.assertEqual(json.loads(retry.body)["id"], json.loads(saved.body)["id"])
            send.assert_called_once()

    def test_new_item_retry_recovers_a_confirmed_delivery_without_sending_again(self) -> None:
        _folder, _cache, request = self.page_bug_fixture()
        request = replace(request, request_id="r6-" + uuid4().hex)
        body = self.new_item_body(request)
        with patch.object(change_page, "send_to_staff", return_value=None) as send:
            with patch.object(self.server.delivery_status, "finish_intent_locked",
                              side_effect=OSError("Delivery cleanup interrupted.")):
                interrupted = self.new_item_http(body, finished=True)
            self.assertEqual(interrupted.status, 200, interrupted.body)
            first, = investigation.records(request.recipient_id)
            confirmed = self.new_item_http(body, finished=True)
        self.assertEqual(confirmed.status, 200, confirmed.body)
        self.assertEqual(json.loads(confirmed.body)["id"], first.id)
        self.assertEqual(investigation.records(request.recipient_id), [first])
        send.assert_called_once()

        from scripts.review_links.test_review_submissions import PNG

        png = base64.b64decode(PNG)
        maker = self.server.page_captures
        for damage in ("file", "corrupt image", "directory", "receipt interruption", "unreadable claimed record",
                       "different retry bytes", "screenshot", "screenshot and pasted image"):
            with self.subTest(damage=damage):
                missing_screenshot = damage in ("screenshot", "screenshot and pasted image")
                images = ((new_item_dialog.PastedImage("image/png", PNG),) if damage != "screenshot" else ())
                attempt = replace(request, request_id="r6-" + uuid4().hex, images=images)
                fields: dict[str, object] = {**asdict(attempt), "token": self.server.new_item_token}
                if missing_screenshot:
                    key = maker.start(live_capture())
                    _ = maker.complete(key, new_item_dialog.PageScreenshot(
                        png, new_item_dialog.PageViewport(876, 640, True)))
                    fields["capture_key"] = key
                with patch.object(change_page, "send_to_staff", return_value=None) as deliver:
                    with (patch.object(review_submissions, "_publish_receipt", side_effect=OSError("Receipt interrupted."))
                          if damage in ("receipt interruption", "unreadable claimed record") else nullcontext()):
                        first = self.new_item_http(json.dumps(fields).encode(), finished=True)
                    self.assertEqual(first.status, 200, first.body)
                    saved = cast(dict[str, str], json.loads(first.body))
                    attachments = list((self.submission_draft_folder(attempt.request_id) / "images").glob("*/image.png"))
                    if damage == "screenshot and pasted image":
                        screenshot, = [path for path in attachments if path.parent.name == review_submissions.PAGE_SCREENSHOT.id]
                        screenshot.unlink()
                        attachments.remove(screenshot)
                    attachment, = attachments
                    if damage in ("directory", "receipt interruption", "different retry bytes"):
                        shutil.rmtree(self.submission_draft_folder(attempt.request_id))
                    elif damage == "corrupt image":
                        _ = attachment.write_bytes(b"Damaged image")
                    else:
                        attachment.unlink()
                    if damage == "unreadable claimed record":
                        latest = investigation.folder(attempt.recipient_id) / f"{saved['id']}.md"
                        original = latest.read_text()
                        bad_body = original.replace('question_length:', 'damaged_question_length:', 1)
                        _ = latest.write_text(bad_body)
                        before = set(latest.parent.glob("I*.md"))
                        try:
                            retry = self.new_item_http(json.dumps(fields).encode(), finished=True)
                            self.assertEqual(retry.status, 503, retry.body)
                            self.assertEqual(set(latest.parent.glob("I*.md")), before)
                        finally:
                            _ = latest.write_text(original)
                    if damage in ("different retry bytes", "screenshot and pasted image"):
                        changed = new_item_dialog.PastedImage("image/png", base64.b64encode(png + b"changed").decode())
                        bad = self.new_item_http(json.dumps({**fields, "images": [asdict(changed)]}).encode(), finished=True)
                        result = cast(dict[str, str], json.loads(bad.body))
                        self.assertEqual((bad.status, result["id"]), (200, saved["id"]))
                        self.assertIn("saved pasted image", result["attachment_warning"])
                        self.assertIn("first Send", result["attachment_warning"])
                        if missing_screenshot:
                            self.assertIn("saved screenshot", result["attachment_warning"])
                    retry = self.new_item_http(json.dumps(fields).encode(), finished=True)
                    result = cast(dict[str, str], json.loads(retry.body))
                    self.assertEqual(result["id"], saved["id"])
                    self.assertEqual(retry.status, 200, retry.body)
                    if missing_screenshot:
                        self.assertIn("saved screenshot", result["attachment_warning"])
                        self.assertNotIn("pasted image", result["attachment_warning"])
                    if images:
                        reference = attachment.parent.name
                        attachment_reply = self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
                            {"key": saved["key"], "id": reference}))
                        self.assertEqual(attachment_reply, HttpReply(200, "image/png", png))
                    deliver.assert_called_once()

    def start_page_capture(self, place: str = review_page.PAGE_PATH, width: int = 876, height: int = 640,
                           *, document: str = FIXTURE_DOCUMENT) -> str:
        request = new_item_dialog.PageCaptureRequest(place, width, height, True)
        body = json.dumps({"token": self.server.new_item_token, "page_capture": capture_fields(request, document)}).encode()
        reply = self.new_item_http(body)
        self.assertEqual(reply.status, 202, reply.body)
        return new_item_dialog.read_capture_key(cast(dict[str, object], json.loads(reply.body))["capture_key"])

    def page_capture_preview(self, key: str, *, token: str | None = None) -> HttpReply:
        headers = {"X-Review-Token": self.server.new_item_token if token is None else token}
        return self.new_item_http(query="?" + urlencode({"capture_key": key}), headers=headers)

    @unittest.skipUnless(shutil.which("firefox") and shutil.which("magick"), "Firefox and ImageMagick are required.")
    def test_page_capture_renders_the_snapshot_at_the_browser_size(self) -> None:
        document = """<!doctype html><html data-capture-scroll="0 400">
        <meta http-equiv="refresh" content="0; url=/console/review.html">
        <style>body{margin:0;background:red}dialog::backdrop{background:transparent}</style>
        <body onload="document.body.style.background='red'">
        <script>document.documentElement.removeAttribute('data-capture-scroll')</script>
        <div style="height:400px"></div><div style="height:1000px;background:blue"></div>
        <dialog open data-capture-modal="0" style="width:80px;height:60px;background:lime">Loaded window</dialog>
        </body></html>"""
        document += "<!--" + ("x" * new_item_dialog.MAX_LIVE_CAPTURE_BYTES) + "-->"
        self.server.verified_tailscale_address = "127.0.0.1"
        key = self.start_page_capture(document=document)
        image = self.page_capture_preview(key)
        self.assertEqual((image.status, image.content_type), (200, "image/png"))
        self.assertEqual((int.from_bytes(image.body[16:20]), int.from_bytes(image.body[20:24])), (876, 640))
        pixels = subprocess.run(
            ["magick", "-", "-format", "%[hex:p{10,10}] %[hex:p{407,310}]", "info:"],
            input=image.body, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(pixels.stdout.split(), [b"0000FFFF", b"00FF00FF"])

    def test_page_capture_refuses_a_document_over_the_decompressed_limit(self) -> None:
        self.server.verified_tailscale_address = "127.0.0.1"
        document = "x" * (new_item_dialog.MAX_LIVE_CAPTURE_DOCUMENT_BYTES + 1)
        fields = {"token": self.server.new_item_token, "page_capture": capture_fields(document=document)}
        reply = self.new_item_http(json.dumps(fields).encode())
        self.assertEqual(reply.status, 400)
        self.assertIn(b"The live page exceeds the screenshot limit.", reply.body)

    @unittest.skipUnless(shutil.which("google-chrome") and shutil.which("magick"), "Chrome and ImageMagick are required.")
    def test_page_capture_restores_the_focus_ring(self) -> None:
        document = """<!doctype html><style>
        body{margin:0;background:white}button{border:0;background:white}
        #focused{position:fixed;left:100px;top:100px;width:30px;height:30px}
        #focused:focus-visible{outline:4px solid lime}
        </style><button autofocus>First</button>
        <button id="focused" data-capture-focus="visible">Second</button>"""

        def capture_in_active_browser(command: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
            # Chrome keeps the page active in screenshot mode. Firefox does not.
            profile = command[command.index("--profile") + 1]
            size = command[command.index("--window-size") + 1]
            output = command[command.index("--screenshot") + 1]
            return run_process_group(
                ["google-chrome", "--headless", "--no-sandbox", "--disable-gpu", "--no-first-run",
                 f"--user-data-dir={profile}", f"--window-size={size}", f"--screenshot={output}", command[-1]],
                timeout=timeout,
            )

        self.server.verified_tailscale_address = "127.0.0.1"
        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "run_process_group", side_effect=capture_in_active_browser)):
            key = self.start_page_capture(document=document)
            image = self.page_capture_preview(key)
        self.assertEqual((image.status, image.content_type), (200, "image/png"))
        pixel = subprocess.run(
            ["magick", "-", "-alpha", "on", "-format", "%[hex:p{98,110}]", "info:"],
            input=image.body, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(pixel.stdout, b"00FF00FF")

    def test_expired_preview_saves_nothing_and_the_next_preview_is_filed(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        image = base64.b64decode(PNG)
        server = self.server
        with (patch.object(server, "review_cache", cache), patch.object(server, "delivery_status", case.status),
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=image) as launch,
              patch.object(change_page, "send_to_staff") as send):
            for kind in (new_item_dialog.SubmissionKind.QUESTION, new_item_dialog.SubmissionKind.BUG):
                with self.subTest(kind=kind):
                    before = cache.get().records.copy()
                    sent = send.call_count
                    first = self.start_page_capture()
                    self.assertEqual(self.page_capture_preview(first).body, image)
                    server.page_captures.discard(first)
                    data = new_item_dialog.PageDataEvidence("Review", (("Visible row",),))
                    request = replace(case.submission_request(kind, owner.id), page="review", evidence=data)
                    fields = {**asdict(request), "token": server.new_item_token, "capture_key": first}
                    refusal = self.new_item_http(json.dumps(fields).encode(), finished=True)
                    self.assertEqual((refusal.status, json.loads(refusal.body)["code"]), (409, "screenshot_expired"))
                    self.assertEqual(cache.get().records, before)
                    self.assertEqual(send.call_count, sent)
                    second = self.start_page_capture()
                    self.assertEqual(self.page_capture_preview(second).body, image)
                    self.assertNotEqual(first, second)
                    response = self.new_item_http(json.dumps({**fields, "capture_key": second}).encode(), finished=True)
                    self.assertEqual(response.status, 200, response.body)
                    key = cast(dict[str, str], json.loads(response.body))["key"]
                    origin = review_items.submission_origin(cache.get().records[key])
                    assert isinstance(origin, new_item_dialog.ReviewSubmission)
                    self.assertEqual(origin.images, (review_submissions.PAGE_SCREENSHOT,))
                    self.assertEqual(origin.evidence, data if kind == new_item_dialog.SubmissionKind.BUG
                                     else new_item_dialog.NoEvidence())
                    reply = self.request(review_page.ATTACHMENT_PATH + "?" +
                                         urlencode({"key": key, "id": origin.images[0].id}))
                    self.assertEqual((reply.status, reply.body), (200, image))
            self.assertEqual(len(cache.get().records), 2)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(launch.call_count, 4)

    def test_lost_send_response_reuses_the_item_after_recapture_of_the_same_png(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture(screenshot=True)
        request = replace(request, request_id="r6-" + uuid4().hex)
        image = base64.b64decode(PNG)
        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        respond = handler.json_response
        lost: list[Mapping[str, object]] = []

        def lose_first_reply(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object]) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200 and not lost:
                lost.append(fields)
                active.close_connection = True
                return
            respond(active, status, fields)

        def send(key: str) -> HttpReply:
            fields = {**asdict(request), "token": self.server.new_item_token, "capture_key": key}
            return self.new_item_http(json.dumps(fields).encode(), finished=True)

        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=image),
              patch.object(handler, "json_response", lose_first_reply),
              patch.object(change_page, "send_to_staff") as deliver):
            first = self.start_page_capture()
            self.assertEqual(self.page_capture_preview(first).body, image)
            with self.assertRaises(RemoteDisconnected):
                _ = send(first)
            self.assertEqual(self.page_capture_preview(first).status, 404)
            same_key = send(first)
            self.assertEqual(same_key.status, 200, same_key.body)
            second = self.start_page_capture()
            self.assertNotEqual(first, second)
            self.assertEqual(self.page_capture_preview(second).body, image)
            reply = send(second)
            self.assertEqual(reply.status, 200, reply.body)
            saved = cast(dict[str, str], json.loads(reply.body))
            self.assertEqual(saved["id"], lost[0]["id"])
            self.assertEqual(saved["key"], lost[0]["key"])
            self.assertEqual(json.loads(same_key.body)["id"], saved["id"])
            self.assertEqual(list(cache.get().records), [saved["key"]])
            self.assertEqual(len(investigation.records(request.recipient_id)), 1)
            deliver.assert_called_once()

    def test_lost_screenshot_reply_reports_the_filed_id_after_restart(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture(screenshot=True)
        server = self.server
        handler = cast(type[serve.ReviewLinksHandler], server.RequestHandlerClass)
        respond = handler.json_response
        lost: list[Mapping[str, object]] = []

        def lose_first_reply(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object]) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200 and not lost:
                lost.append(fields)
                active.close_connection = True
                return
            respond(active, status, fields)

        image = base64.b64decode(PNG)
        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=image),
              patch.object(handler, "json_response", lose_first_reply),
              patch.object(change_page, "send_to_staff") as deliver):
            attempt = replace(request, request_id="r6-" + uuid4().hex)
            key = self.start_page_capture()
            self.assertEqual(self.page_capture_preview(key).status, 200)
            fields = {**asdict(attempt), "token": server.new_item_token, "capture_key": key}
            with self.assertRaises(RemoteDisconnected):
                _ = self.new_item_http(json.dumps(fields).encode(), finished=True)

            reopened = self.start_page_capture()
            self.assertNotEqual(reopened, key)
            self.assertEqual(self.page_capture_preview(reopened).status, 200)
            restarted_cache = review_page.ReviewSnapshotCache(cache.root, start_worker=False)
            with (patch.object(server, "new_item_token", "new-token"),
                  patch.object(server, "page_captures", serve.PageCaptures(self.root / ".review-link-empty-captures")),
                  patch.object(server, "review_cache", restarted_cache)):
                without_key = {**asdict(attempt), "token": server.new_item_token}
                malformed_key = {**fields, "kind": "invalid", "capture_key": "invalid"}
                self.assertEqual(self.new_item_http(json.dumps(malformed_key).encode(), finished=True).status, 400)
                for retry in (fields, {**fields, "capture_key": reopened},
                              {**fields, "kind": "invalid"}, without_key):
                    reply = self.new_item_http(json.dumps(retry).encode(), finished=True)
                    self.assertEqual(reply.status, 409, reply.body)
                    saved = cast(dict[str, str], json.loads(reply.body))
                    self.assertEqual(saved["code"], "already_filed")
                    self.assertEqual((saved["id"], saved["key"]), (lost[0]["id"], lost[0]["key"]))
            self.assertEqual(list(restarted_cache.get().records), [lost[0]["key"]])

        self.assertEqual(len(investigation.records(request.recipient_id)), 1)
        deliver.assert_called_once()

    def test_restart_recovery_requires_a_recorded_browser_draft_token(self) -> None:
        _, cache, request = self.page_bug_fixture()
        request = replace(request, request_id="r6-" + uuid4().hex)
        with patch.object(change_page, "send_to_staff") as deliver:
            first = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(first.status, 200, first.body)
            deliver.assert_called_once()
        key = cast(dict[str, str], json.loads(first.body))["key"]
        origin = review_items.submission_origin(cache.get().records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        receipt = review_submissions.image_folder(origin).parent / "receipt.json"
        before = receipt.read_bytes()
        fields = {**asdict(request), "token": secrets.token_urlsafe(), "capture_key": uuid4().hex}
        with (patch.object(cache, "create_submission", wraps=cache.create_submission) as submit,
              patch.object(review_submissions, "locate_native_submission") as locate,
              patch.object(change_page, "send_to_staff") as deliver):
            reply = self.new_item_http(json.dumps(fields).encode(), finished=True)
            self.assertEqual(reply.status, 403, reply.body)
            self.assertEqual(json.loads(reply.body)["code"], "stale_token")
            submit.assert_called_once()
            locate.assert_not_called()
            deliver.assert_not_called()
        self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(list(cache.get().records), [key])
        self.assertEqual(len(investigation.records(request.recipient_id)), 1)

    def test_restart_uses_the_original_browser_token_after_a_wrapped_move(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture(screenshot=True, legacy_owner=True)
        request = replace(request, request_id="r6-" + uuid4().hex)
        server = self.server
        original_token = server.new_item_token
        digest = hashlib.sha256(original_token.encode("ascii")).hexdigest()
        screenshot = new_item_dialog.PageScreenshot(base64.b64decode(PNG), new_item_dialog.PageViewport(876, 640, True))
        with review_submissions.browser_draft_token(review_submissions.CurrentBrowserDraftToken(digest)):
            filed = cache.create_submission(request, screenshot=screenshot)
        fields = {**asdict(request), "token": original_token, "capture_key": server.page_captures.start(live_capture())}

        child = staff.local_snapshot().by_id(request.recipient_id)
        assert child is not None and isinstance(child.doc, staff.LiveDoc)
        child_doc = child.doc.path
        parent_doc = child_doc.with_name("parent-production.md")
        _ = parent_doc.write_text(child_doc.read_text())
        parent = fixture_member("showrunner", name="parent", doc=staff.LiveDoc(local_machine(), parent_doc))
        _ = child_doc.write_text(child_doc.read_text().replace("— running.**", "— wrapped.**"))
        wrapped_child = replace(child, parent=staff.ReportsTo(parent.id), doc=staff.WrappedDoc(child.doc.machine, child_doc))
        members = staff.local_snapshot()
        wrapped = replace(members, rows=tuple(wrapped_child if row.id == child.id else row for row in members.rows))
        _ = staff.record_path().write_text(wrapped.encode())
        with (patch.object(tidy_wrapped, "STATE_DIR", record_store.state_root()),
              patch("scripts.copies.copies.remove_trees")):
            _ = tidy_wrapped.tidy(child.name, child_doc, identities=update_registration.QuestionStaff.for_record(wrapped))
        self.assertFalse(filed.saved.path.exists())

        moved_key = f"investigation/{parent.id}/{filed.saved.id}"
        restarted_cache = review_page.ReviewSnapshotCache(cache.root, start_worker=False)
        with (patch.object(server, "new_item_token", secrets.token_urlsafe()),
              patch.object(server, "page_captures", serve.PageCaptures(self.root / ".review-link-empty-captures")),
              patch.object(server, "review_cache", restarted_cache),
              patch.object(change_page, "send_to_staff") as deliver):
            unrelated = self.new_item_http(json.dumps({**fields, "token": secrets.token_urlsafe()}).encode(), finished=True)
            self.assertEqual(unrelated.status, 403, unrelated.body)
            self.assertEqual(json.loads(unrelated.body)["code"], "stale_token")
            deliver.assert_not_called()
            retry = self.new_item_http(json.dumps(fields).encode(), finished=True)
            self.assertEqual(retry.status, 409, retry.body)
            result = cast(dict[str, str], json.loads(retry.body))
            self.assertEqual((result["code"], result["id"], result["key"]), ("already_filed", filed.saved.id, moved_key))
            deliver.assert_called_once()
        receipt = review_submissions.image_folder(filed.saved).parent / "receipt.json"
        receipt_fields = cast(dict[str, object], json.loads(receipt.read_bytes()))
        self.assertEqual(receipt_fields["browser_token_digest"], digest)
        self.assertEqual(restarted_cache.get().records[moved_key].owner, parent.id)
        self.assertEqual([item.id for item in investigation.records(parent.id)], [filed.saved.id])

    def test_legacy_browser_receipt_resumes_delivery_at_once(self) -> None:
        self.check_legacy_browser_delivery_resume()

    def test_legacy_browser_receipt_resumes_when_local_staff_is_unreadable(self) -> None:
        self.check_legacy_browser_delivery_resume(local_staff_unreadable=True)

    def test_legacy_browser_pending_file_resumes_delivery_at_once(self) -> None:
        self.check_legacy_browser_delivery_resume(pending=True)

    def check_legacy_browser_delivery_resume(self, *, local_staff_unreadable: bool = False,
                                             pending: bool = False) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture(screenshot=True, legacy_owner=True)
        request = replace(request, request_id="r6-" + uuid4().hex)
        screenshot = new_item_dialog.PageScreenshot(base64.b64decode(PNG), new_item_dialog.PageViewport(876, 640, True))
        filed = cache.create_submission(request, screenshot=screenshot)
        receipt = review_submissions.image_folder(filed.saved).parent / "receipt.json"
        receipt_fields = cast(dict[str, object], json.loads(receipt.read_bytes()))
        self.assertNotIn("browser_token_digest", receipt_fields)
        pending_file = receipt.with_name("pending.json")
        if pending:
            _ = receipt.rename(pending_file)
        server = self.server
        fields = {**asdict(request), "token": server.new_item_token, "capture_key": server.page_captures.start(live_capture())}
        restarted_cache = review_page.ReviewSnapshotCache(cache.root, start_worker=False)
        members = staff.snapshot()
        with (patch.object(server, "new_item_token", secrets.token_urlsafe()),
              patch.object(server, "page_captures", serve.PageCaptures(self.root / ".review-link-empty-captures")),
              patch.object(server, "review_cache", restarted_cache),
              patch.object(change_page, "send_to_staff") as deliver, ExitStack() as faults):
            if local_staff_unreadable:
                _ = faults.enter_context(patch.object(staff, "local_snapshot", side_effect=staff.StaffUnreadable(
                    "The local staff record is unreadable.")))
                _ = faults.enter_context(patch.object(staff, "authority_snapshot", return_value=members))
            reply = self.new_item_http(json.dumps(fields).encode(), finished=True)
            self.assertEqual(reply.status, 409, reply.body)
            saved = cast(dict[str, str], json.loads(reply.body))
            self.assertEqual((saved["code"], saved["id"], saved["key"]), ("already_filed", filed.saved.id, filed.key))
            deliver.assert_called_once()
        self.assertEqual(json.loads(receipt.read_bytes()), receipt_fields)
        self.assertFalse(pending_file.exists())
        self.assertEqual(list(restarted_cache.get().records), [filed.key])
        self.assertEqual(len(investigation.records(request.recipient_id)), 1)

    def test_restart_uses_the_original_token_after_native_cleanup_fails(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture(screenshot=True)
        request = replace(request, request_id="r6-" + uuid4().hex)
        server = self.server
        capture_key = server.page_captures.start(live_capture())
        screenshot = new_item_dialog.PageScreenshot(base64.b64decode(PNG), new_item_dialog.PageViewport(876, 640, True))
        _ = server.page_captures.complete(capture_key, screenshot)
        fields = {**asdict(request), "token": server.new_item_token, "capture_key": capture_key}
        unlink = Path.unlink
        failed_cleanup = False

        def unlink_native_temporary(path: Path, missing_ok: bool = False) -> None:
            nonlocal failed_cleanup
            target = atomic_file.temporary_target(path.name)
            if (not failed_cleanup and path.parent.name == "investigations" and target is not None
                    and (path.parent / target).is_file()):
                failed_cleanup = True
                raise OSError("The native temporary file cleanup failed.")
            unlink(path, missing_ok=missing_ok)

        with patch.object(change_page, "send_to_staff") as deliver:
            with patch.object(Path, "unlink", autospec=True, side_effect=unlink_native_temporary):
                first = self.new_item_http(json.dumps(fields).encode(), finished=True)
            self.assertTrue(failed_cleanup)
            self.assertEqual(first.status, 200, first.body)
            saved = cast(dict[str, str], json.loads(first.body))
            restarted_cache = review_page.ReviewSnapshotCache(cache.root, start_worker=False)
            with (patch.object(server, "new_item_token", secrets.token_urlsafe()),
                  patch.object(server, "page_captures", serve.PageCaptures(self.root / ".review-link-empty-captures")),
                  patch.object(server, "review_cache", restarted_cache)):
                retry = self.new_item_http(json.dumps(fields).encode(), finished=True)
                self.assertEqual(retry.status, 409, retry.body)
                recovered = cast(dict[str, str], json.loads(retry.body))
                self.assertEqual((recovered["code"], recovered["id"], recovered["key"]),
                                 ("already_filed", saved["id"], saved["key"]))
            deliver.assert_called_once()
        self.assertEqual(list(restarted_cache.get().records), [saved["key"]])
        self.assertEqual(len(investigation.records(request.recipient_id)), 1)

    def test_failed_native_write_keeps_the_same_screenshot_for_retry(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        folder, cache, request = self.page_bug_fixture(screenshot=True)
        image = base64.b64decode(PNG)
        create = record_store.create_record_text
        fail_write = True

        def create_bug(path: Path, text: str) -> None:
            nonlocal fail_write
            if fail_write and path.parent.name == "investigations":
                fail_write = False
                raise OSError("Fixture native write failed.")
            create(path, text)

        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=image) as capture,
              patch.object(record_store, "create_record_text", side_effect=create_bug),
              patch.object(change_page, "send_to_staff") as deliver):
            capture_key = self.start_page_capture()
            preview = self.page_capture_preview(capture_key)
            self.assertEqual(preview, HttpReply(200, "image/png", image))
            fields = {**asdict(request), "token": self.server.new_item_token, "capture_key": capture_key}
            body = json.dumps(fields).encode()
            failed = self.new_item_http(body, finished=True)
            self.assertEqual(failed.status, 503, failed.body)
            self.assertEqual(investigation.records(request.recipient_id), [])
            self.assertEqual(list(folder.glob("*.json")), [])
            deliver.assert_not_called()
            self.assertEqual(self.page_capture_preview(capture_key), preview)
            response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            key = cast(dict[str, str], json.loads(response.body))["key"]
            origin = review_items.submission_origin(cache.get().records[key])
            assert isinstance(origin, new_item_dialog.ReviewSubmission)
            self.assertEqual(origin.images, (review_submissions.PAGE_SCREENSHOT,))
            attachment = self.request(review_page.ATTACHMENT_PATH + "?" +
                                      urlencode({"key": key, "id": origin.images[0].id}))
            self.assertEqual(attachment, preview)
            self.assertEqual(len(investigation.records(request.recipient_id)), 1)
            self.assertEqual(self.page_capture_preview(capture_key).status, 404)
            capture.assert_called_once()
            deliver.assert_called_once()

    def test_failed_send_discards_the_staged_evidence(self) -> None:
        from scripts.review_links.test_review_submissions import PNG, identify_fixture_image

        report_folder, cache, request = self.page_bug_fixture(screenshot=True)
        request = replace(request, request_id="r6-" + uuid4().hex,
                          images=(new_item_dialog.PastedImage("image/png", PNG),))
        image = base64.b64decode(PNG)
        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=image),
              patch.object(review_submissions, "_identify_image", side_effect=identify_fixture_image),
              patch.object(change_page, "send_to_staff") as deliver):
            capture = self.start_page_capture()
            self.assertEqual(self.page_capture_preview(capture).body, image)
            fields = {**asdict(request), "token": self.server.new_item_token, "capture_key": capture}
            with patch.object(record_store, "create_record_text", side_effect=OSError("Native write failed.")):
                failed = self.new_item_http(json.dumps(fields).encode(), finished=True)
            self.assertEqual(failed.status, 503, failed.body)
            self.assertEqual(self.page_capture_preview(capture).body, image)
            self.assertEqual(investigation.records(request.recipient_id), [])
            self.assertEqual(list(report_folder.glob("*.json")), [])
            folder = cache.root.parent / "review-attachments" / request.request_id
            self.assertEqual({path.name for path in folder.iterdir()}, {".lock"})
            deliver.assert_not_called()

            edited = replace(request, kind=new_item_dialog.SubmissionKind.INVESTIGATION, images=(),
                             page_state=None, evidence=new_item_dialog.NoEvidence())
            reply = self.new_item_http(self.new_item_body(edited), finished=True)
            self.assertEqual(reply.status, 200, reply.body)
            key = cast(dict[str, str], json.loads(reply.body))["key"]
            origin = review_items.submission_origin(cache.get().records[key])
            assert isinstance(origin, new_item_dialog.ReviewSubmission)
            self.assertEqual(origin.images, ())
            self.assertEqual(origin.evidence, new_item_dialog.NoEvidence())
            self.assertEqual(len(investigation.records(request.recipient_id)), 1)
            deliver.assert_called_once()

    def test_discard_during_a_failed_filing_releases_the_capture(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        folder, cache, request = self.page_bug_fixture(screenshot=True)
        started, release = threading.Event(), threading.Event()
        image = base64.b64decode(PNG)

        def fail_write(_path: Path, _text: str) -> None:
            started.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise OSError("The fixture did not release the native write.")
            raise OSError("The fixture native write failed.")

        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=image),
              patch.object(record_store, "create_record_text", side_effect=fail_write),
              patch.object(change_page, "send_to_staff") as deliver,
              ThreadPoolExecutor(max_workers=1) as worker):
            key = self.start_page_capture()
            self.assertEqual(self.page_capture_preview(key).body, image)
            token = self.server.new_item_token
            fields = {**asdict(request), "token": token, "capture_key": key}
            send = worker.submit(self.new_item_http, json.dumps(fields).encode())
            try:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                discarded = self.new_item_http(json.dumps({"token": token, "discard_capture": key}).encode())
                self.assertEqual(discarded.status, 200, discarded.body)
                self.assertEqual(self.page_capture_preview(key).body, image)
            finally:
                release.set()
            reply = send.result(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(reply.status, 503, reply.body)
            self.assertEqual(self.page_capture_preview(key).status, 404)
            self.assertEqual(cache.get().records, {})
            self.assertEqual(list(folder.glob("*.json")), [])
            deliver.assert_not_called()

    def test_closing_without_send_discards_the_page_capture(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        server = self.server
        release, captured = threading.Event(), threading.Event()
        complete = server.page_captures.complete

        def screenshot(_firefox: str, _url: str, _capture: new_item_dialog.LivePageCapture) -> bytes:
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise OSError("Test did not release the screenshot.")
            return base64.b64decode(PNG)

        def capture_done(key: str, image: new_item_dialog.PageScreenshot | new_item_dialog.NoPageScreenshot) -> None:
            _ = complete(key, image)
            captured.set()

        request = case.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id)
        with (patch.object(server, "review_cache", cache),
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", side_effect=screenshot),
              patch.object(server.page_captures, "complete", side_effect=capture_done)):
            key = self.start_page_capture()
            try:
                reply = self.new_item_http(json.dumps({"token": server.new_item_token, "discard_capture": key}).encode())
                self.assertEqual(reply.status, 200, reply.body)
            finally:
                release.set()
            self.assertTrue(captured.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(cache.get().records, {})
            origin = new_item_dialog.ReviewSubmission(request.request_id, "", request.evidence, (), "")
            self.assertFalse(review_submissions.image_folder(origin).parent.parent.exists())
            self.assertEqual(self.page_capture_preview(key).status, 404)

    def test_new_item_offers_a_producer_with_a_directory_document(self) -> None:
        _ = self.review_fixture(list_keeper=False)
        directory = self.root.parent / 'brain'
        directory.mkdir()
        producer = fixture_member('producer', name='brain', doc=staff.LiveDoc(local_machine(), directory))
        response = self.new_item_http()
        self.assertEqual(response.status, 200)
        fields = cast(dict[str, object], json.loads(response.body))
        self.assertEqual(fields['recipients'], [{'id': producer.id, 'name': producer.name, 'proposal': True}])

    def test_new_item_offers_the_list_producer_and_sends_to_its_current_session(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        morty = fixture_member("producer", name="morty")
        morty = staff.update_current_session(morty.current_session, staff.native_id(str(uuid4())))
        self.assertNotEqual(morty.id, morty.current_session)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\nowner.default={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        option: dict[str, object] = {"id": morty.id, "name": "morty", "proposal": True}
        for page in ("", *page_frame.OWNER_PAGES):
            with self.subTest(page=page):
                options = self.new_item_http(query=f"?page={page}" if page else "")
                self.assertEqual(options.status, 200)
                fields = cast(dict[str, object], json.loads(options.body))
                recipients = cast(list[dict[str, object]], fields["recipients"])
                self.assertEqual(recipients.count(option), 1)
                if page:
                    self.assertEqual(fields["page_owner"], morty.id if page == "list" else owner.id)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            for page, kind in (("", new_item_dialog.SubmissionKind.QUESTION),
                               ("review", new_item_dialog.SubmissionKind.INVESTIGATION),
                               ("images", new_item_dialog.SubmissionKind.BUG)):
                with self.subTest(page=page, kind=kind):
                    send.reset_mock()
                    choice = (new_item_dialog.PageRecipient.LIST_OWNER if page
                              else new_item_dialog.PageRecipient.PAGE_OWNER)
                    request = replace(case.submission_request(kind, morty.id), page=page, page_recipient=choice,
                                      request_id="r2-" + uuid4().hex)
                    response = self.new_item_http(self.new_item_body(request), finished=True)
                    self.assertEqual(response.status, 200, response.body)
                    saved = cast(dict[str, str], json.loads(response.body))
                    item = cache.get().records[saved["key"]]
                    self.assertEqual(item.owner, morty.id)
                    details = review_items.submission_origin(item)
                    assert isinstance(details, new_item_dialog.ReviewSubmission)
                    self.assertEqual(details.page, page)
                    send.assert_called_once_with(f"session:{morty.current_session}", change_page.SENDER, ANY)

    def test_scheduled_new_item_keeps_the_selected_producer_and_assignee(self) -> None:
        case = self.review_fixture()
        producer = fixture_member("producer", name="dwight")
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n")
        request = {"token": self.server.new_item_token, "kind": "scheduled", "page": "list",
                   "page_recipient": "producer", "request_id": "s1-" + uuid4().hex,
                   "recipient_id": producer.id, "assignee_id": case.fixture.unit.id,
                   "words": "Check the Scheduled item. Start 2099-11-30T09:00Z."}
        body = json.dumps(request).encode()
        sent = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))
        with (patch.object(unrouted_alert, "message_outcome", return_value=(sent, "")) as notify,
              capture_sender("send_message") as send):
            response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            saved = cast(dict[str, str], json.loads(response.body))
            item = the_list.load(morty.id, saved["id"])
            self.assertEqual((item.producer, item.owner, item.unit), (producer.id, case.fixture.unit.id, case.fixture.unit.name))
            repeated = cast(dict[str, str], json.loads(self.new_item_http(body, finished=True).body))
            self.assertEqual(repeated["id"], saved["id"])
            changed = json.dumps({**request, "assignee_id": None}).encode()
            self.assertEqual(self.new_item_http(changed, finished=True).status, 409)
            self.assertEqual(notify.call_count, 2)
            titled = [call.args for call in notify.call_args_list
                      if the_list.summary_title_request(item.id) in cast(str, call.args[2])]
            self.assertEqual(len(titled), 1)
            self.assertIn(f"You are the producer of item {item.number}:", cast(str, titled[0][2]))
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], f"session:{case.fixture.unit.current_session}")
            self.assertTrue(cast(str, send.call_args.args[2]).endswith("\n\nNate's words:\n" + request["words"]))
        self.assertEqual(the_list.records(morty.id), [item])

    def scheduled_notice_fixture(self) -> tuple[bytes, staff.StaffId, staff.StaffId, Path]:
        case = self.review_fixture()
        producer = fixture_member("producer", name="dwight")
        _ = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n")
        _ = write_config_fixture(conf.path("review_links"),
                                 "delivery_tries=3\ndelivery_pause_seconds=0\nunrouted_alert_recipient=page-owner\n")
        draft = "s1-" + uuid4().hex
        body = json.dumps({"token": self.server.new_item_token, "kind": "scheduled", "page": "list",
                           "page_recipient": "producer", "request_id": draft, "recipient_id": producer.id,
                           "assignee_id": case.fixture.unit.id,
                           "words": "Check the Scheduled item. Start 2099-11-30T09:00Z."}).encode()
        return body, producer.id, case.fixture.showrunner_id, self.submission_draft_folder(draft) / "receipt.json"

    def test_new_item_receipt_precedes_slow_notices(self) -> None:
        body, _, _, receipt = self.scheduled_notice_fixture()
        started = threading.Event()
        release = threading.Event()
        sent = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))

        def deliver(*_args: str) -> tuple[send_result.ConfirmedSendOutcome, str]:
            started.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return sent, ""

        with patch.object(unrouted_alert, "message_outcome", side_effect=deliver):
            try:
                reply = self.new_item_http(body)
                self.assertEqual(reply.status, 200, reply.body)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                saved = cast(dict[str, object], json.loads(receipt.read_text()))
                self.assertEqual(saved["confirmed"], [])
                concurrent = self.new_item_http(body)
                self.assertEqual(concurrent.body, reply.body)
            finally:
                release.set()
                self.finish_new_item_posts()

    def test_scheduled_notice_retries_and_alerts_after_the_receipt(self) -> None:
        body, producer, showrunner, receipt = self.scheduled_notice_fixture()
        sent = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))
        attempts: list[tuple[str, str]] = []

        def deliver(recipient: str, _sender: str, _message: str, *options: str
                    ) -> tuple[send_result.ConfirmedSendOutcome | send_result.UnconfirmedSendOutcome, str]:
            attempts.append((recipient, options[options.index("--key") + 1]))
            if recipient == producer:
                return send_result.UnconfirmedSendOutcome(), "The notice failed."
            return sent, ""

        with (patch.object(unrouted_alert, "message_outcome", side_effect=deliver),
              patch.object(unrouted_alert, "send_message") as alert):
            reply = self.new_item_http(body, finished=True)
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual([recipient for recipient, _ in attempts], [producer, showrunner, producer, producer])
        self.assertEqual(len({key for recipient, key in attempts if recipient == producer}), 1)
        saved = cast(dict[str, object], json.loads(receipt.read_text()))
        self.assertEqual(saved["confirmed"], [showrunner])
        alert.assert_called_once()
        self.assertIn(producer, cast(str, alert.call_args.args[2]))

    def test_scheduled_retry_and_restart_send_only_unconfirmed_notices(self) -> None:
        body, producer, showrunner, receipt = self.scheduled_notice_fixture()
        sent = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))
        for recover in ("Retry", "restart"):
            with self.subTest(recover=recover):
                if recover == "restart":
                    draft = "s1-" + uuid4().hex
                    fields = cast(dict[str, object], json.loads(body))
                    body = json.dumps({**fields, "request_id": draft}).encode()
                    receipt = self.submission_draft_folder(draft) / "receipt.json"
                rejected = (send_result.UnconfirmedSendOutcome(), "The notice failed.")
                with (patch.object(unrouted_alert, "message_outcome", side_effect=[rejected, (sent, ""), rejected, rejected])
                      as first, patch.object(unrouted_alert, "send_message")):
                    saved = self.new_item_http(body, finished=True)
                self.assertEqual(saved.status, 200, saved.body)
                self.assertEqual(cast(dict[str, object], json.loads(receipt.read_text()))["confirmed"], [showrunner])
                with patch.object(unrouted_alert, "message_outcome", return_value=(sent, "")) as retry:
                    if recover == "Retry":
                        repeated = self.new_item_http(body, finished=True)
                        self.assertEqual(repeated.body, saved.body)
                    else:
                        with (patch.object(list_page, "recover_pending",
                                           side_effect=OSError("The List feedback store failed.")) as recover_list,
                              started_review_server(("127.0.0.1", 0), review_link.review_root()) as restarted):
                            recover_list.assert_called_once_with(restarted.store_folder, send_notice=restarted.deliver_list_notice)
                    retry.assert_called_once_with(*first.call_args.args)
                    self.assertEqual(retry.call_args.args[0], producer)
                self.assertEqual(cast(dict[str, object], json.loads(receipt.read_text()))["confirmed"],
                                 [showrunner, producer])

    def test_scheduled_new_item_with_none_tells_the_producer_to_assign_it(self) -> None:
        producer = fixture_member("producer", name="bob")
        keeper = self.configure_list_keeper()
        self.server.verified_tailscale_address = self.server.bound_address
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n")
        body = json.dumps({"token": self.server.new_item_token, "kind": "scheduled", "page": "builds",
                           "page_recipient": "producer", "request_id": "s1-" + uuid4().hex,
                           "recipient_id": producer.id, "assignee_id": None,
                           "words": "Check the queue. Start 2099-11-30T09:00Z."}).encode()
        sent = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))
        with (patch.object(unrouted_alert, "message_outcome", return_value=(sent, "")) as notify,
              capture_sender("send_message") as send):
            response = self.new_item_http(body, finished=True)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(json.loads(response.body)["notice_warning"], "")
        item, = the_list.records(keeper.id)
        self.assertEqual((item.producer, item.owner, item.unit), (producer.id, producer.id, ""))
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0], producer.id)
        self.assertIn("You assign it.", cast(str, notify.call_args.args[2]))
        send.assert_not_called()

    def test_scheduled_new_item_recovers_assignee_copy_after_assignment_failure(self) -> None:
        case = self.review_fixture()
        producer = fixture_member("producer", name="dwight")
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n")
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\n")
        draft = "s1-" + uuid4().hex
        words = "Check the Scheduled item. Start 2099-11-30T09:00Z."
        body = json.dumps({"token": self.server.new_item_token, "kind": "scheduled", "page": "list",
                           "page_recipient": "producer", "request_id": draft,
                           "recipient_id": producer.id, "assignee_id": case.fixture.unit.id,
                           "words": words}).encode()
        sent = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))
        pending = send_result.UnconfirmedSendOutcome()
        copy_saved_before_send: list[bool] = []

        def fail_producer(recipient: staff.StaffId, _sender: str, _message: str, *_options: str
                          ) -> tuple[send_result.ConfirmedSendOutcome | send_result.UnconfirmedSendOutcome, str]:
            if recipient == producer.id:
                item, = the_list.records(morty.id)
                saved = the_list.feedback_requests(item).get(draft)
                copy_saved_before_send.append(saved is not None and saved.state == "pending")
                return pending, "The producer is offline."
            return sent, ""

        with capture_sender("send_message") as send:
            with (patch.object(unrouted_alert, "message_outcome", side_effect=fail_producer),
                  patch.object(change_page, "send_to_staff", return_value="pending")):
                response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(copy_saved_before_send, [True])
            send.assert_not_called()
            list_page.recover_pending(self.root)
            send.assert_called_once_with(f"session:{case.fixture.unit.current_session}", change_page.SENDER, ANY)
            self.assertTrue(cast(str, send.call_args.args[2]).endswith("\n\nNate's words:\n" + words))
            with patch.object(unrouted_alert, "message_outcome", return_value=(sent, "")):
                retry = self.new_item_http(body, finished=True)
                self.assertEqual(retry.status, 200, retry.body)
            list_page.recover_pending(self.root)
            send.assert_called_once()

    def test_scheduled_new_item_sends_the_assignee_copy_when_the_producer_is_unavailable(self) -> None:
        case = self.review_fixture()
        producer = fixture_member("producer", name="dwight")
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n")
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\n")
        draft = "s1-" + uuid4().hex
        words = "Check the Scheduled item. Start 2099-11-30T09:00Z."
        assignee = case.fixture.unit.id
        body = json.dumps({"token": self.server.new_item_token, "kind": "scheduled", "page": "list",
                           "page_recipient": "producer", "request_id": draft, "recipient_id": producer.id,
                           "assignee_id": assignee, "words": words}).encode()
        sent = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))
        pending = send_result.UnconfirmedSendOutcome()

        def fail_producer(recipient: staff.StaffId, _sender: str, _message: str, *_options: str
                          ) -> tuple[send_result.ConfirmedSendOutcome | send_result.UnconfirmedSendOutcome, str]:
            return (pending, "The producer is offline.") if recipient == producer.id else (sent, "")

        with (patch.object(unrouted_alert, "message_outcome", side_effect=fail_producer),
              patch.object(change_page, "send_to_staff", return_value="pending") as send):
            response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            send.assert_called_once()
            first = send.call_args
            self.assertEqual(first.args[0], assignee)
            self.assertTrue(cast(str, first.args[2]).endswith("\n\nNate's words:\n" + words))

            send.return_value = None
            response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(send.call_args_list, [first, first])
            item, = the_list.records(morty.id)
            self.assertEqual(the_list.feedback_requests(item)[draft].state, "sent")

            response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(send.call_count, 2)

    def test_new_item_sends_each_type_to_each_producer_in_the_to_row(self) -> None:
        case = self.review_fixture()
        showrunner = case.ready_submission_recipient()
        document = self.root.parent / "producer.md"
        _ = document.write_text(f"# Producer\n- **Proposals:** {self.root.parent / 'producer-proposals'}\n")
        producer = fixture_member("producer", name="producer", doc=staff.LiveDoc(local_machine(), document))
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\npage.review.owner={showrunner.id}\nowner.default={showrunner.id}\n")
        _ = write_config_fixture(conf.path("producer_map"), f"{showrunner.id}={producer.id}\n")
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n")
        _ = write_config_fixture(conf.path("review_links"), "delivery_pause_seconds=0\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        notices: list[staff.StaffId] = []
        attempts: list[tuple[staff.StaffId, str]] = []
        delivered: set[tuple[staff.StaffId, str]] = set()
        fail_notice_for = staff.StaffId("")

        def send_notice(recipient: staff.StaffId, sender: str, message: str, *options: str
                        ) -> tuple[send_result.ConfirmedSendOutcome | send_result.UnconfirmedSendOutcome, str]:
            self.assertIn("Check the Scheduled item.", message)
            self.assertNotIn("Check the Scheduled item..", message)
            self.assertEqual(sender, "morty")
            self.assertEqual(options[options.index("--recipient-key") + 1], recipient)
            attempt = recipient, options[options.index("--key") + 1]
            attempts.append(attempt)
            if recipient == fail_notice_for:
                return send_result.UnconfirmedSendOutcome(), "The result is uncertain."
            if attempt in delivered:
                return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("skipped", "", "")), ""
            notices.append(recipient)
            delivered.add(attempt)
            return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", "")), ""

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(unrouted_alert, "message_outcome", side_effect=send_notice),
              capture_sender("send_message")):
            for page in sorted(page_frame.OWNER_PAGES):
                options = self.new_item_http(query=f"?page={page}", headers={"X-New-Item-Route": "producer"})
                self.assertEqual(options.status, 200, options.body)
                recipients = cast(list[dict[str, object]], cast(dict[str, object], json.loads(options.body))["recipients"])
                self.assertCountEqual([row["id"] for row in recipients], [producer.id, morty.id])
                self.assertTrue(all(row["proposal"] for row in recipients))
                if page not in ("list", "review"):
                    continue
                for chip, _, _ in new_item_dialog.KINDS:
                    kind = new_item_dialog.SubmissionKind.INVESTIGATION if chip == "feedback" else chip
                    for row in recipients:
                        with self.subTest(page=page, kind=chip, name=row["name"]):
                            owner = staff.StaffId(str(row["id"]))
                            if kind == new_item_dialog.SCHEDULED_KIND:
                                notices.clear()
                                scheduled = {"token": self.server.new_item_token, "kind": kind, "page": page,
                                             "page_recipient": "selected", "request_id": "s1-" + uuid4().hex,
                                             "recipient_id": owner,
                                             "words": "Check the Scheduled item. Start 2099-11-30T09:00Z. Repeat Daily."}
                                encoded = json.dumps(scheduled).encode()
                                response = self.new_item_http(encoded, finished=True)
                                self.assertEqual(response.status, 200, response.body)
                                result = cast(dict[str, object], json.loads(response.body))
                                item = the_list.load(morty.id, str(result["id"]))
                                self.assertEqual((item.owner, item.producer, item.state, item.log[0].source),
                                                 (owner, morty.id if owner == morty.id else producer.id,
                                                  the_list.ItemState.SCHEDULED, "nate via /new_item"))
                                origin = item.new_item_draft_id
                                assert isinstance(origin, review_submissions.NewItemDraft)
                                self.assertEqual((origin.id.value, item.evidence), (scheduled["request_id"], ""))
                                series = item.schedule
                                assert isinstance(series, the_list.ScheduledSeries)
                                self.assertEqual((series.first.words, series.rule.rrule),
                                                 ("Check the Scheduled item.", "FREQ=DAILY"))
                                self.assertEqual(result["readback"], [
                                    "Starts: Mon Nov 30 2099 09:00 UTC (04:00 EST)", "Repeats: Daily"])
                                self.assertIn(f"List item {item.number}.", str(result["receipt"]))
                                if owner == showrunner.id:
                                    self.assertIn("Producer: producer (set for", str(result["receipt"]))
                                count = len(the_list.records(morty.id))
                                repeat = self.new_item_http(encoded, finished=True)
                                self.assertEqual(repeat.status, 200)
                                self.assertEqual(json.loads(repeat.body), result)
                                changed = self.new_item_http(json.dumps({**scheduled, "words": "Changed words"}).encode(),
                                                             finished=True)
                                recovered = cast(dict[str, object], json.loads(changed.body))
                                self.assertEqual((changed.status, recovered["id"], recovered["code"]),
                                                 (409, item.id, "already_filed"))
                                self.assertEqual(len(the_list.records(morty.id)), count)
                                expected = ([producer.id, showrunner.id] if owner == showrunner.id
                                            else [producer.id] if owner == producer.id else [])
                                self.assertEqual(notices, expected)
                                continue
                            request = new_item_dialog.NewItemRequest(
                                "r6-" + uuid4().hex, kind, owner,
                                f"Check the {kind} record.", new_item_dialog.NoEvidence(), page=page,
                                page_recipient=new_item_dialog.PageRecipient.PRODUCER)
                            response = self.new_item_http(self.new_item_body(request), finished=True)
                            self.assertEqual(response.status, 200, response.body)
            scheduled = {"token": self.server.new_item_token, "kind": "scheduled", "page": "builds",
                         "page_recipient": "selected", "recipient_id": showrunner.id,
                         "words": "Check the Scheduled item. Start 2099-11-30T09:00Z."}

            def assert_wrong_scheduled_draft(draft_id: str) -> None:
                denied = self.new_item_http(json.dumps({**scheduled, "request_id": draft_id}).encode(), finished=True)
                conflict = cast(dict[str, object], json.loads(denied.body))
                self.assertEqual((denied.status, conflict["code"]), (409, "wrong_draft_kind"))
                self.assertIn("Start a new Scheduled draft.", str(conflict["error"]))

            draft = "r6-" + uuid4().hex
            legacy_bug = replace(case.submission_request(new_item_dialog.SubmissionKind.BUG, showrunner.id),
                                 page="builds", page_recipient=new_item_dialog.PageRecipient.SELECTED, request_id=draft)
            bug = replace(legacy_bug, recipient_id=producer.id, page_recipient=new_item_dialog.PageRecipient.PRODUCER,
                          assignment=new_item_dialog.ChosenAssignee(showrunner.id))
            for prefix in ("r2-", "r6-"):
                with self.subTest(unfiled_native_namespace=prefix):
                    before = the_list.records(morty.id)
                    assert_wrong_scheduled_draft(prefix + uuid4().hex)
                    self.assertEqual(the_list.records(morty.id), before)
            for kind in (new_item_dialog.SubmissionKind.BUG, new_item_dialog.SubmissionKind.QUESTION,
                         new_item_dialog.SubmissionKind.PROPOSAL):
                for lose_directory in (False, True):
                    with self.subTest(native_kind=kind, lose_directory=lose_directory):
                        draft = "r6-" + uuid4().hex
                        request = replace(bug, kind=kind, request_id=draft)
                        first = self.new_item_http(self.new_item_body(request), finished=True)
                        self.assertEqual(first.status, 200, first.body)
                        if lose_directory:
                            shutil.rmtree(self.submission_draft_folder(draft))
                        before = {item.id for item in the_list.records(morty.id)}
                        assert_wrong_scheduled_draft(draft)
                        retry = self.new_item_http(self.new_item_body(request), finished=True)
                        self.assertEqual((retry.status, json.loads(retry.body)["id"]),
                                         (200, json.loads(first.body)["id"]))
                        self.assertEqual({item.id for item in the_list.records(morty.id)}, before)
            from scripts.review_links.test_review_submissions import PNG

            index_folder = review_submissions._draft_index  # pyright: ignore[reportPrivateUsage]
            sync = atomic_file.sync_folder
            write_text = atomic_file.write_text_atomic
            write_bytes = atomic_file.write_bytes_atomic
            for recovery, failure in (
                ("base draft content", ""),
                ("base draft key", ""),
                ("base draft content", "attachment write"),
                ("base draft content", "native directory sync"),
                ("base draft content", "index receipt publication"),
                ("base draft content", "index claim write"),
                ("base draft content", "local claim write"),
                ("base draft content", "index claim write and local claim loss"),
                ("base draft content", "index parent sync"),
                ("base draft key", "native directory sync"),
                ("base draft key", "local claim write"),
            ):
                with self.subTest(native_recovery=recovery, failure=failure):
                    suffix = uuid4().hex
                    images = ((new_item_dialog.PastedImage("image/png", PNG),)
                              if failure in ("attachment write", "local claim write") else ())
                    earlier = replace(legacy_bug, page="list", request_id="r2-" + suffix, images=images)
                    saved = cache.create_submission(earlier).saved
                    if failure == "local claim write":
                        assert isinstance(saved.record, investigation.Investigation)
                        investigation.write_review_submission(saved.path, saved.record, replace(saved.details, image_digests=()))
                    draft = "r6-" + suffix
                    updated = replace(earlier, request_id=draft)
                    native_body = self.new_item_body(updated)
                    folder = self.submission_draft_folder(draft)
                    list_before = {item.id for item in the_list.records(morty.id)}
                    native_before = [item.id for item in investigation.records(showrunner.id)]
                    if recovery == "base draft key":
                        folder.mkdir()
                        _ = (folder / "list-receipt-key").write_text(saved.key + "\n")
                        if failure == "local claim write":
                            pasted, = review_submissions.image_folder(saved).glob("*/image.png")
                            pasted.unlink()
                    with ExitStack() as faults:
                        if failure == "attachment write":
                            attachment, = review_submissions.image_folder(saved).glob("*/image.png")
                            attachment.unlink()

                            def fail_attachment(path: Path, data: bytes, *, mode: int | None = None) -> None:
                                if path == attachment:
                                    raise OSError("The attachment write failed.")
                                write_bytes(path, data, mode=mode)

                            _ = faults.enter_context(patch.object(atomic_file, "write_bytes_atomic", fail_attachment))
                        elif failure in ("native directory sync", "index parent sync"):
                            directory = (saved.path.parent if failure == "native directory sync"
                                         else index_folder(folder).parent)

                            def fail_recovery_sync(path: Path) -> None:
                                if path == directory:
                                    raise OSError(f"Recovery stopped during {failure}.")
                                sync(path)

                            _ = faults.enter_context(patch.object(atomic_file, "sync_folder", fail_recovery_sync))
                        elif failure in ("index receipt publication", "index claim write", "local claim write",
                                         "index claim write and local claim loss"):
                            claim_folder = folder if failure == "local claim write" else index_folder(folder)
                            target = claim_folder / ("receipt.json" if failure == "index receipt publication"
                                                     else "pending.json")

                            def fail_claim_write(path: Path, words: str, *, new_file_mode: int | None = None) -> None:
                                if path == target and json.loads(words)["destination"] == "native":
                                    raise OSError(f"Recovery stopped during {failure}.")
                                write_text(path, words, new_file_mode=new_file_mode)

                            _ = faults.enter_context(patch.object(atomic_file, "write_text_atomic", fail_claim_write))
                        if failure:
                            interrupted = self.new_item_http(native_body, finished=True)
                            self.assertEqual(interrupted.status, 503, interrupted.body)
                            if failure == "index claim write and local claim loss":
                                (folder / "pending.json").unlink()
                            assert_wrong_scheduled_draft(draft)
                    if recovery == "base draft key" and not failure:
                        assert_wrong_scheduled_draft(draft)
                    recovered = self.new_item_http(native_body, finished=True)
                    self.assertEqual((recovered.status, json.loads(recovered.body)["id"]), (409, saved.id))
                    if failure == "attachment write" or recovery == "base draft key" and failure == "local claim write":
                        restored, = review_submissions.image_folder(saved).glob("*/image.png")
                        self.assertEqual(restored.read_bytes(), base64.b64decode(PNG))
                    shutil.rmtree(folder)
                    assert_wrong_scheduled_draft(draft)
                    recovered = self.new_item_http(native_body, finished=True)
                    self.assertEqual((recovered.status, json.loads(recovered.body)["id"]), (409, saved.id))
                    self.assertEqual({item.id for item in the_list.records(morty.id)}, list_before)
                    self.assertEqual([item.id for item in investigation.records(showrunner.id)], native_before)

            for kind in ("scheduled", "bug"):
                with self.subTest(repair_missing_index=kind):
                    draft = ("s1-" if kind == "scheduled" else "r6-") + uuid4().hex
                    native_body = self.new_item_body(replace(bug, request_id=draft))
                    scheduled_body = json.dumps({**scheduled, "request_id": draft}).encode()
                    body = scheduled_body if kind == "scheduled" else native_body
                    first = self.new_item_http(body, finished=True)
                    self.assertEqual(first.status, 200, first.body)
                    filed_id = cast(dict[str, str], json.loads(first.body))["id"]
                    shutil.rmtree(index_folder(self.submission_draft_folder(draft)))
                    recovered = self.new_item_http(body, finished=True)
                    self.assertEqual((recovered.status, json.loads(recovered.body)["id"]), (200, filed_id))
                    shutil.rmtree(self.submission_draft_folder(draft))
                    if kind == "scheduled":
                        conflict = self.new_item_http(native_body, finished=True)
                        self.assertEqual((conflict.status, json.loads(conflict.body)["id"]), (409, filed_id))
                    else:
                        assert_wrong_scheduled_draft(draft)
                        retry = self.new_item_http(native_body, finished=True)
                        self.assertEqual((retry.status, json.loads(retry.body)["id"]), (200, filed_id))

            unrelated = next(investigation.folder(showrunner.id).glob("I*.md"))
            legacy = cache.create_submission(replace(legacy_bug, page="list", request_id="r2-" + uuid4().hex)).saved.path
            unrelated_list = next(the_list.folder(morty.id).glob("L*.md"))
            read_text = Path.read_text
            read_bytes = Path.read_bytes

            def deny_native_read(path: Path, *args: object, **kwargs: object) -> str:
                if path == unreadable_native:
                    raise PermissionError("An unrelated native record cannot be read.")
                return cast(Callable[..., str], read_text)(path, *args, **kwargs)

            def deny_list_read(path: Path) -> bytes:
                if path == unrelated_list:
                    raise PermissionError("An unrelated List item cannot be read.")
                return read_bytes(path)

            for kind, unreadable_native in (("scheduled", unrelated), ("scheduled", legacy),
                                            ("question", unrelated), ("proposal", unrelated)):
                with (self.subTest(kind=kind, unreadable_native=unreadable_native),
                      patch.object(Path, "read_text", deny_native_read), patch.object(Path, "read_bytes", deny_list_read)):
                    draft = ("s1-" if kind == "scheduled" else "r6-") + uuid4().hex
                    if kind == "scheduled":
                        body = json.dumps({**scheduled, "request_id": draft}).encode()
                    else:
                        body = self.new_item_body(replace(bug, request_id=draft, kind=new_item_dialog.SubmissionKind(kind)))
                    response = self.new_item_http(body, finished=True)
                    self.assertEqual(response.status, 200, response.body)

            add = the_list.add
            intervening: list[str] = []

            def add_after_intervening_item(keeper: staff.StaffId, title: str, *, owner: the_list.ItemOwner,
                                          source: str, changes: the_list.ItemChanges,
                                          new_item_draft_id: review_submissions.ListDraftOrigin,
                                          assignee_copy: the_list.ScheduledAssigneeCopy | the_list.NoScheduledAssigneeCopy,
                                          before_save: Callable[[int], None] | None) -> the_list.ListItem:
                if not intervening:
                    other = add(keeper, "Intervening item", owner=owner, source=source, changes={})
                    intervening.append(other.id)
                return add(keeper, title, owner=owner, source=source, changes=changes,
                           new_item_draft_id=new_item_draft_id, assignee_copy=assignee_copy, before_save=before_save)

            with self.subTest(allocation="intervening item"):
                draft = "s1-" + uuid4().hex
                body = json.dumps({**scheduled, "request_id": draft}).encode()
                with patch.object(the_list, "add", add_after_intervening_item):
                    response = self.new_item_http(body, finished=True)
                self.assertEqual(response.status, 200, response.body)
                saved_id = cast(dict[str, str], json.loads(response.body))["id"]
                self.assertNotEqual(intervening, [saved_id])
                shutil.rmtree(self.submission_draft_folder(draft))
                retry = self.new_item_http(body, finished=True)
                self.assertEqual((retry.status, json.loads(retry.body)["id"]), (200, saved_id))

            publish = review_submissions._publish_receipt  # pyright: ignore[reportPrivateUsage]

            def fail_receipt(folder: Path, saved: review_submissions.FilingDestination) -> None:
                if isinstance(saved, review_submissions.ListItemDestination):
                    raise OSError("The receipt write failed.")
                publish(folder, saved)

            for failure in ("List write", "receipt write"):
                with self.subTest(failure=failure):
                    draft = "s1-" + uuid4().hex
                    body = json.dumps({**scheduled, "request_id": draft}).encode()
                    before = {item.id for item in the_list.records(morty.id)}
                    notices.clear()
                    with (patch.object(record_store.NumberedRecords, "write", side_effect=OSError("The List write failed."))
                          if failure == "List write" else patch.object(review_submissions, "_publish_receipt", fail_receipt)):
                        reply = self.new_item_http(body, finished=True)
                    self.assertEqual(reply.status, 503, reply.body)
                    self.assertEqual(notices, [])
                    saved_before_retry = {item.id for item in the_list.records(morty.id)} - before
                    self.assertEqual(len(saved_before_retry), int(failure == "receipt write"))
                    native = replace(case.submission_request(new_item_dialog.SubmissionKind.BUG, showrunner.id),
                                     page="builds", page_recipient=new_item_dialog.PageRecipient.SELECTED,
                                     request_id=draft)
                    denied = self.new_item_http(self.new_item_body(native), finished=True)
                    conflict = cast(dict[str, object], json.loads(denied.body))
                    if failure == "List write":
                        self.assertEqual((denied.status, conflict["code"]), (409, "draft_pending"))
                    else:
                        self.assertEqual((denied.status, conflict["code"], conflict["id"]),
                                         (409, "already_filed", next(iter(saved_before_retry))))
                    reply = self.new_item_http(body, finished=True)
                    self.assertEqual(reply.status, 200, reply.body)
                    receipt = cast(dict[str, object], json.loads(reply.body))
                    self.assertEqual({item.id for item in the_list.records(morty.id)} - before, {receipt["id"]})
                    self.assertTrue(saved_before_retry <= {receipt["id"]})
                    self.assertEqual(notices, [producer.id, showrunner.id])
                    denied = self.new_item_http(self.new_item_body(native), finished=True)
                    self.assertEqual((denied.status, json.loads(denied.body)["id"]), (409, receipt["id"]))

            diagnostics = StringIO()
            with redirect_stderr(diagnostics):
                self.assertEqual(tuple(review_submissions.committed_page_captures()), ())
            self.assertEqual(diagnostics.getvalue(), "")

            for retry_kind, lose_index_receipt in (("original", False), ("edited", False), ("native", False),
                                                   ("original", True), ("record without draft field", True),
                                                   ("damaged body", True)):
                with self.subTest(retry_kind=retry_kind, lose_index_receipt=lose_index_receipt):
                    draft = "s1-" + uuid4().hex
                    submitted = {**scheduled, "request_id": draft}
                    before = {item.id for item in the_list.records(morty.id)}
                    with patch.object(review_submissions, "_publish_receipt", fail_receipt):
                        failed = self.new_item_http(json.dumps(submitted).encode(), finished=True)
                    self.assertEqual(failed.status, 503, failed.body)
                    existing, = {item.id for item in the_list.records(morty.id)} - before
                    draft_folder = self.submission_draft_folder(draft)
                    shutil.rmtree(draft_folder)
                    evidence = "Keep the source report."
                    if lose_index_receipt:
                        (index_folder(draft_folder) / "receipt.json").unlink()
                        _ = the_list.update(morty.id, existing, {"evidence": evidence}, source="morty")
                    damaged = the_list.folder(morty.id) / "L9999.md"
                    _ = damaged.write_bytes(b"\xff")
                    attempts_before_retry = attempts.copy()
                    with ExitStack() as restore:
                        _ = restore.callback(damaged.unlink)
                        if retry_kind in ("record without draft field", "damaged body"):
                            store = record_store.NumberedRecords(morty.id, "list", "L", "list item", the_list.ListError)
                            header, record_body = store.read(existing)
                            if retry_kind == "record without draft field":
                                del header["new_item_draft_id"]
                                store.write(existing, header, record_body)
                            else:
                                _ = restore.callback(store.write, existing, header, record_body)
                                store.write(existing, header, "Damaged List body.\n")
                        if retry_kind == "native":
                            retry_body = self.new_item_body(replace(bug, request_id=draft, page="list"))
                        else:
                            words = "Try different words." if retry_kind == "edited" else scheduled["words"]
                            retry_body = json.dumps({**submitted, "words": words}).encode()
                        retry = self.new_item_http(retry_body, finished=True)
                    if retry_kind in ("record without draft field", "damaged body"):
                        self.assertEqual(retry.status, 503, retry.body)
                        self.assertEqual(attempts, attempts_before_retry)
                        self.assertEqual({item.id for item in the_list.records(morty.id)}, before | {existing})
                        self.assertEqual(the_list.load(morty.id, existing).evidence, evidence)
                        continue
                    response = cast(dict[str, object], json.loads(retry.body))
                    self.assertEqual(response["id"], existing)
                    if retry_kind == "original":
                        self.assertEqual(retry.status, 200, retry.body)
                        self.assertIn("Starts:", str(response["readback"]))
                        self.assertIn("Producer: producer", str(response["receipt"]))
                    else:
                        self.assertEqual((retry.status, response["code"]), (409, "already_filed"))
                    self.assertEqual({item.id for item in the_list.records(morty.id)}, before | {existing})
                    if lose_index_receipt:
                        recovered_item = the_list.load(morty.id, existing)
                        recovered_origin = recovered_item.new_item_draft_id
                        assert isinstance(recovered_origin, review_submissions.NewItemDraft)
                        self.assertEqual(response["readback"], list(recovered_origin.claim.readback))
                        self.assertEqual(recovered_item.evidence, evidence)

            for level in ("root", "draft", "index"):
                with self.subTest(failure=f"{level} parent sync"):
                    draft = "s1-" + uuid4().hex
                    body = json.dumps({**scheduled, "request_id": draft}).encode()
                    before = {item.id for item in the_list.records(morty.id)}
                    draft_parent = self.submission_draft_folder(draft).parent
                    if level == "root":
                        draft_parent = draft_parent.parent
                    elif level == "index":
                        draft_parent = index_folder(self.submission_draft_folder(draft)).parent
                    sync = atomic_file.sync_folder

                    def fail_parent(directory: Path) -> None:
                        if directory == draft_parent:
                            raise OSError("The draft parent sync failed.")
                        sync(directory)

                    with patch.object(atomic_file, "sync_folder", fail_parent):
                        for _attempt in range(2):
                            failed = self.new_item_http(body, finished=True)
                            self.assertEqual(failed.status, 503, failed.body)
                            self.assertEqual({item.id for item in the_list.records(morty.id)}, before)
                    retry = self.new_item_http(body, finished=True)
                    self.assertEqual(retry.status, 200, retry.body)
                    receipt = cast(dict[str, object], json.loads(retry.body))
                    self.assertEqual({item.id for item in the_list.records(morty.id)} - before, {receipt["id"]})

            write_location = review_submissions._write_location  # pyright: ignore[reportPrivateUsage]

            def fail_notice_progress(path: Path, destination: review_submissions.FilingDestination) -> None:
                if (path.name == "receipt.json" and isinstance(destination, review_submissions.ListItemDestination)
                        and destination.confirmed):
                    raise OSError("The notice progress write failed.")
                write_location(path, destination)

            for failure in ("producer", "showrunner", "receipt progress"):
                with self.subTest(notice_failure=failure):
                    draft = "s1-" + uuid4().hex
                    body = json.dumps({**scheduled, "request_id": draft}).encode()
                    recipient = producer.id if failure == "producer" else showrunner.id
                    fail_notice_for = recipient if failure != "receipt progress" else staff.StaffId("")
                    notices.clear()
                    attempts.clear()
                    with (patch.object(review_submissions, "_write_location", fail_notice_progress)
                          if failure == "receipt progress" else nullcontext()):
                        failed = self.new_item_http(body, finished=True)
                    self.assertEqual(failed.status, 200, failed.body)
                    expected = [identity for identity in (producer.id, showrunner.id) if identity != recipient]
                    self.assertEqual(notices, expected)
                    first_keys = dict(attempts)
                    fail_notice_for = staff.StaffId("")
                    attempts.clear()
                    retry = self.new_item_http(body, finished=True)
                    self.assertEqual(retry.status, 200, retry.body)
                    if failure == "receipt progress":
                        self.assertEqual([identity for identity, _key in attempts], [producer.id, showrunner.id])
                        self.assertEqual(dict(attempts)[producer.id], first_keys[producer.id])
                    else:
                        self.assertEqual(attempts, [(recipient, first_keys[recipient])])
                    self.assertCountEqual(notices, [producer.id, showrunner.id])
                    confirmed_keys = first_keys | dict(attempts)
                    shutil.rmtree(self.submission_draft_folder(draft))
                    attempts.clear()
                    recovered = self.new_item_http(body, finished=True)
                    self.assertEqual(recovered.status, 200)
                    self.assertEqual(json.loads(recovered.body)["id"], json.loads(retry.body)["id"])
                    self.assertCountEqual(attempts, list(confirmed_keys.items()))
                    self.assertCountEqual(notices, [producer.id, showrunner.id])

            members = staff.snapshot()
            before = {item.id for item in the_list.records(morty.id)}
            for row in (showrunner, producer):
                exited = replace(row, exited=staff.Exited("2026-11-20", "nate", "Test exit"))
                for unavailable in (replace(members, pending_retire=(row.id,)), replace(members, rows=tuple(
                        exited if member.id == row.id else member for member in members.rows))):
                    with self.subTest(recipient=row.name, pending=bool(unavailable.pending_retire)), patch.object(
                            staff, "snapshot", return_value=unavailable):
                        body = json.dumps({**scheduled, "request_id": "s1-" + uuid4().hex}).encode()
                        denied = self.new_item_http(body, finished=True)
                        self.assertEqual(denied.status, 409, denied.body)
                        refusal = cast(dict[str, object], json.loads(denied.body))
                        self.assertIn(f"{row.name} is unavailable.", str(refusal["error"]))
            self.assertEqual({item.id for item in the_list.records(morty.id)}, before)

    def test_standard_new_item_refuses_the_list_producer_with_an_unreadable_document(self) -> None:
        case = self.review_fixture()
        document = self.root.parent / "unreadable.md"
        _ = document.write_text("# Morty\n")
        producer = fixture_member("producer", name="morty", doc=staff.LiveDoc(local_machine(), document))
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={producer.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        read_text = Path.read_text

        def read(path: Path, encoding: str | None = None, errors: str | None = None,
                 newline: str | None = None) -> str:
            if path == document:
                raise PermissionError("The staff document is unreadable.")
            return read_text(path, encoding, errors, newline)

        with (patch.object(Path, "read_text", read),
              patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "send_message") as send):
            options = self.new_item_http()
            self.assertEqual(options.status, 200, options.body)
            fields = cast(dict[str, object], json.loads(options.body))
            recipients = cast(list[dict[str, object]], fields["recipients"])
            self.assertIn({"id": producer.id, "name": producer.name, "proposal": False}, recipients)

            question = case.submission_request(new_item_dialog.SubmissionKind.QUESTION, producer.id)
            for request in (question, replace(question, request_id="r2-" + uuid4().hex)):
                with self.subTest(request_id=request.request_id):
                    reply = self.new_item_http(self.new_item_body(request), finished=True)
                    self.assertEqual(reply.status, 400, reply.body)
                    self.assertEqual(json.loads(reply.body), {"error": f"The morty production document {document} cannot be read. You must fix the morty staff row."})
            self.assertEqual(update_registration.question_records_for_owner(producer.id), [])
            send.assert_not_called()

    def test_new_item_excludes_the_retired_list_producer(self) -> None:
        case = self.review_fixture(list_keeper=False)
        owner = case.ready_submission_recipient()
        directory = self.root.parent / "former-producer"
        directory.mkdir()
        producer = fixture_member("producer", name="former-list-owner", doc=staff.LiveDoc(local_machine(), directory))
        _ = staff.set_producer_retirement(producer.id, staff.RetiredProducer("test-profile"))
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={producer.id}\nowner.default={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        for page in ("", "list", "review"):
            with self.subTest(page=page):
                reply = self.new_item_http(query=f"?page={page}" if page else "")
                self.assertEqual(reply.status, 200, reply.body)
                options = cast(dict[str, object], json.loads(reply.body))
                recipients = cast(list[dict[str, object]], options["recipients"])
                self.assertEqual([choice["id"] for choice in recipients], [owner.id])
                if page:
                    self.assertEqual(options["page_owner"], owner.id)

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "send_message") as send):
            standard = case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, producer.id)
            scoped = replace(standard, page="review", page_recipient=new_item_dialog.PageRecipient.LIST_OWNER,
                             request_id="r2-" + uuid4().hex)
            for request in (standard, scoped):
                with self.subTest(page=request.page):
                    reply = self.new_item_http(self.new_item_body(request), finished=True)
                    self.assertEqual(reply.status, 409, reply.body)
            self.assertEqual(investigation.records(producer.id), [])
            send.assert_not_called()

    def test_new_item_publishes_native_records_before_notices(self) -> None:
        from scripts.review_links.test_review_submissions import EVIDENCE, PNG, identify_fixture_image

        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        _ = cache.get()
        address = self.enterContext(patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'))
        token = cast(dict[str, object], json.loads(self.new_item_http().body))['token']
        self.assertEqual(self.new_item_http().status, 200)
        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        respond = handler.json_response
        delivered = threading.Event()
        replies_seen: set[str] = set()

        def see_published(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object]) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200:
                key = str(fields['key'])
                snapshot = cache.get()
                self.assertIn(key, snapshot.records)
                self.assertEqual(snapshot.version, fields['version'])
                self.assertEqual(snapshot.records[key].state, review_items.ReviewState.WAITING)
                if key not in replies_seen:
                    self.assertFalse(delivered.is_set())
                    replies_seen.add(key)
            respond(active, status, fields)

        def message_sent(_recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            delivered.set()

        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(handler, 'json_response', see_published),
              patch.object(review_items, 'read', side_effect=AssertionError('Send scanned Review.')),
              patch.object(review_submissions, '_identify_image', autospec=True, side_effect=identify_fixture_image),
              patch.object(change_page, 'send_to_staff', side_effect=message_sent) as send):
            for kind in new_item_dialog.SubmissionKind:
                with self.subTest(kind=kind):
                    delivered.clear()
                    request = case.submission_request(kind, owner.id)
                    evidence = EVIDENCE if kind == new_item_dialog.SubmissionKind.BUG else replace(
                        EVIDENCE, memory=replace(EVIDENCE.memory, free_for_next_gib=None, queue_cap_gib=None))
                    request = replace(request, evidence=evidence)
                    if kind == new_item_dialog.SubmissionKind.BUG:
                        request = replace(request, images=(new_item_dialog.PastedImage('image/png', PNG),))
                    body = json.dumps({**asdict(request), 'token': token}).encode()
                    if kind == new_item_dialog.SubmissionKind.BUG:
                        with ThreadPoolExecutor(max_workers=2) as workers:
                            first = workers.submit(self.new_item_http, body)
                            second = workers.submit(self.new_item_http, body)
                            replies = [first.result(TEST_HANG_GUARD_SECS), second.result(TEST_HANG_GUARD_SECS)]
                    else:
                        replies = [self.new_item_http(body), self.new_item_http(body)]
                    for reply in replies:
                        self.assertEqual(reply.status, 200, reply.body)
                    self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
                    self.finish_new_item_posts()
                    saved = cast(dict[str, str | int], json.loads(replies[0].body))
                    repeated = cast(dict[str, str | int], json.loads(replies[1].body))
                    self.assertEqual(repeated, saved | {"version": repeated["version"]})
                    self.assertEqual(saved['reply_owner'], owner.id)
                    fields = {'id', 'key', 'version', 'reply_owner'}
                    if kind in (new_item_dialog.SubmissionKind.BUG, new_item_dialog.SubmissionKind.INVESTIGATION):
                        fields.update(('list_number', 'list_owner', 'list_producer'))
                        self.assertEqual((saved['list_owner'], saved['list_producer']), (owner.name, owner.name))
                        keeper = fixture_member('producer', name='morty')
                        row = the_list.load(keeper.id, f"L{saved['list_number']}")
                        assert isinstance(row.report, the_list.ListReport)
                        self.assertEqual(row.report.evidence_key, saved['key'])
                        self.assertEqual((row.number, row.owner, row.producer),
                                         (saved['list_number'], owner.id, owner.id))
                    self.assertEqual(set(saved), fields)
                    self.assertRegex(str(saved['id']), '^'+new_item_dialog.NATIVE_ID_PREFIX[kind]+r'[1-9][0-9]*$')
                    snapshot = cache.get()
                    origin = review_items.submission_origin(snapshot.records[str(saved['key'])])
                    assert isinstance(origin, new_item_dialog.ReviewSubmission)
                    self.assertEqual(origin.evidence, evidence)
                    self.assertNotIn(origin.reply_token.encode(), replies[0].body + snapshot.index_response() + snapshot.page)
                    if kind == new_item_dialog.SubmissionKind.BUG:
                        self.assertNotIn(EVIDENCE.title.encode(), snapshot.index_response())
                        card = self.request(review_page.PAGE_PATH+'?'+urlencode({'body': saved['key']}))
                        self.assertIn(EVIDENCE.title.encode(), card.body)
                        image, = origin.images
                        attachment = self.request(review_page.ATTACHMENT_PATH+'?'+urlencode({
                            'key': saved['key'], 'id': image.id}))
                        self.assertEqual((attachment.status, attachment.content_type, attachment.body),
                                         (200, 'image/png', base64.b64decode(PNG)))
                        for fields in ({'key': 'missing', 'id': image.id},
                                       {'key': saved['key'], 'id': '../receipt.json'}):
                            self.assertEqual(self.request(review_page.ATTACHMENT_PATH+'?'+urlencode(fields)).status, 404)
            self.assertEqual(len(cache.get().records), 4)
            self.assertEqual(send.call_count, 4)
        address.assert_called_once_with()

    def test_report_receipt_read_failure_keeps_the_saved_number_and_delivery(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        keeper = fixture_member("producer", name="morty")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = case.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(review_actions, "submission_report_row", side_effect=OSError("List row unavailable.")) as read,
              patch.object(change_page, "send_to_staff") as send):
            response = self.new_item_http(self.new_item_body(request), finished=True)
        read.assert_called_once()
        self.assertEqual(response.status, 200, response.body)
        saved = cast(dict[str, object], json.loads(response.body))
        row, = the_list.records(keeper.id)
        self.assertEqual(set(saved), {"id", "key", "version", "list_number", "reply_owner"})
        self.assertEqual(saved["reply_owner"], owner.id)
        self.assertEqual(saved["list_number"], row.number)
        assert isinstance(row.report, the_list.ListReport)
        self.assertEqual(row.report.evidence_key, saved["key"])
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], owner.id)

    def test_report_receipt_reservation_failure_after_claim_keeps_delivery(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        keeper = fixture_member("producer", name="morty")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = case.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id)
        prepare = review_actions.prepare_submission_deliveries
        failed_lookup = Mock(side_effect=OSError("List reservation unavailable."))
        with (ExitStack() as patches,
              patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff") as send):
            def claim_then_fail_reservation(
                saved: review_submissions.SavedSubmission, words: str, status: change_page.DeliveryStatus, *,
                evidence_page: str, members: staff.StaffSnapshot, claims: ExitStack,
            ) -> review_actions.SubmissionDeliveries:
                deliveries = prepare(saved, words, status, evidence_page=evidence_page, members=members, claims=claims)
                self.assertIsInstance(deliveries.primary, change_page.MessageDelivery)
                _ = patches.enter_context(patch.object(review_submissions, "list_filing_reservation", failed_lookup))
                return deliveries

            _ = patches.enter_context(patch.object(
                review_actions, "prepare_submission_deliveries", new=claim_then_fail_reservation))
            response = self.new_item_http(self.new_item_body(request), finished=True)
        failed_lookup.assert_called_once()
        self.assertEqual(response.status, 200, response.body)
        saved = cast(dict[str, str], json.loads(response.body))
        self.assertEqual(set(saved), {"id", "key", "version"})
        row, = the_list.records(keeper.id)
        assert isinstance(row.report, the_list.ListReport)
        self.assertEqual(row.report.evidence_key, saved["key"])
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], owner.id)

    def test_restart_recovers_a_new_item_when_the_first_claim_write_fails(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = case.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff") as send):
            with patch.object(case.status, "write_slots", side_effect=OSError("The claim write failed.")):
                reply = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(reply.status, 503, reply.body)
            self.assertEqual(len(cache.get().records), 1)
            send.assert_not_called()
            for _ in range(2):
                restarted = change_page.DeliveryStatus(case.root)
                change_page.recover_pending(restarted)
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], owner.id)
            self.assertIn(request.words, cast(str, send.call_args.args[2]))
            self.assertEqual(len(investigation.records(owner.id, include_read=True)), 1)

    def test_sent_proposal_key_survives_a_rebuild_with_a_symlinked_folder(self) -> None:
        case = self.review_fixture()
        folder = case.fixture.production.parent
        native = folder / 'real-proposals'
        native.mkdir()
        alias = folder / 'native-proposals'
        alias.symlink_to(native, target_is_directory=True)
        document = folder / 'producer.md'
        _ = document.write_text(f"# Producer\n- **Proposals:** {alias}\n")
        owner = fixture_member("producer", name="item-producer", doc=staff.LiveDoc(local_machine(), document))
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        token = cast(dict[str, object], json.loads(self.new_item_http().body))['token']
        request = case.submission_request(new_item_dialog.SubmissionKind.PROPOSAL, owner.id)
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_page, 'send_to_staff')):
            response = self.new_item_http(json.dumps({**asdict(request), 'token': token}).encode(), finished=True)
            self.assertEqual(response.status, 200, response.body)
            key = cast(dict[str, str], json.loads(response.body))['key']
            self.assertIn(key, cache.get().records)
            rebuilt = review_page.build_snapshot(case.root)
            self.assertIn(key, rebuilt.records)
            self.assertEqual(review_items.source_path(rebuilt.records[key]).parent, native.resolve())
            with patch.object(cache, 'get', return_value=rebuilt):
                card = self.request(review_page.PAGE_PATH+'?'+urlencode({'body': key}))
            self.assertEqual(card.status, 200)

    def request(self, path: str, *, method: str = "GET", headers: Mapping[str, str] | None = None) -> HttpReply:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            connection.putrequest(method, path, skip_accept_encoding=True)
            for name, value in (headers or {}).items():
                connection.putheader(name, value)
            connection.endheaders()
            response = connection.getresponse()
            received = {name.lower(): value for name, value in response.getheaders()}
            return HttpReply(response.status, received.get("content-type", ""), response.read(), received)
        finally:
            connection.close()

    def test_console_page_gzip_matches_identity(self) -> None:
        page = b"<main><h1>The List</h1></main>"
        with patch.object(list_page, "render", return_value=page):
            identity = self.request(studio_page.PAGE_PATH)
            for encoding in ("gzip, br", "gzip;q=0.5"):
                with self.subTest(encoding=encoding):
                    reply = self.request(studio_page.PAGE_PATH, headers={"Accept-Encoding": encoding})
                    self.assertEqual(reply.status, 200)
                    self.assertEqual(reply.headers.get("content-encoding"), "gzip")
                    self.assertEqual(reply.headers.get("vary"), "Accept-Encoding")
                    self.assertEqual(reply.headers.get("content-length"), str(len(reply.body)))
                    self.assertEqual(gzip.decompress(reply.body), identity.body)

    def test_console_page_stays_identity_without_gzip(self) -> None:
        page = b"<main><h1>The List</h1></main>"
        with patch.object(list_page, "render", return_value=page):
            for headers in (None, {"Accept-Encoding": "br, gzip;q=0"}):
                with self.subTest(headers=headers):
                    reply = self.request(studio_page.PAGE_PATH, headers=headers)
                    self.assertEqual(reply.status, 200)
                    self.assertEqual(reply.body, page)
                    self.assertNotIn("content-encoding", reply.headers)
                    self.assertEqual(reply.headers.get("content-length"), str(len(page)))
                    self.assertEqual(reply.headers.get("vary"), "Accept-Encoding")

    def test_static_css_has_separate_gzip_and_identity_etags(self) -> None:
        path = "/fixture.css"
        content = b".row { padding: 0; }\n"
        _ = (self.root / path[1:]).write_bytes(content)
        identity = self.request(path)
        gzip_headers = {"Accept-Encoding": "*;q=0.5"}
        reply = self.request(path, headers={**gzip_headers, "If-None-Match": identity.headers["etag"]})
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.headers.get("content-encoding"), "gzip")
        self.assertEqual(reply.headers.get("content-length"), str(len(reply.body)))
        self.assertEqual(reply.headers["etag"], identity.headers["etag"].removesuffix('"') + '-gzip"')
        self.assertEqual(gzip.decompress(reply.body), content)
        cached = self.request(path, headers={**gzip_headers, "If-None-Match": reply.headers["etag"]})
        self.assertEqual((cached.status, cached.body), (304, b""))
        self.assertEqual(cached.headers.get("vary"), "Accept-Encoding")
        self.assertEqual(cached.headers.get("etag"), reply.headers["etag"])

    def test_console_html_accepts_wildcard_unless_gzip_is_excluded(self) -> None:
        page = b"<main><h1>The List</h1></main>"
        with patch.object(list_page, "render", return_value=page):
            reply = self.request(studio_page.PAGE_PATH, headers={"Accept-Encoding": "identity;q=0, *;q=1"})
            refused = self.request(studio_page.PAGE_PATH, headers={"Accept-Encoding": "*;q=1, gzip;q=0"})
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.headers.get("content-encoding"), "gzip")
        self.assertEqual(reply.headers.get("vary"), "Accept-Encoding")
        self.assertEqual(gzip.decompress(reply.body), page)
        self.assertNotIn("content-encoding", refused.headers)
        self.assertEqual(refused.body, page)

    def test_review_attachment_errors_use_gzip(self) -> None:
        path = review_page.ATTACHMENT_PATH
        missing = path + "?key=missing&id=missing"
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            for route, status, headers in (
                (path, 404, {}),
                (missing, 404, {}),
                (missing, 403, {"Origin": "http://other.test"}),
            ):
                with self.subTest(route=route, status=status):
                    identity = self.request(route, headers=headers)
                    reply = self.request(route, headers={**headers, "Accept-Encoding": "gzip"})
                    self.assertEqual((identity.status, reply.status), (status, status))
                    self.assertEqual(reply.headers.get("content-encoding"), "gzip")
                    self.assertEqual(reply.headers.get("vary"), "Accept-Encoding")
                    self.assertEqual(reply.content_type, "text/html; charset=utf-8")
                    self.assertEqual(gzip.decompress(reply.body), identity.body)

    def test_review_attachment_post_returns_gzip_405(self) -> None:
        path = review_page.ATTACHMENT_PATH
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            identity = self.request(path, method="POST")
            reply = self.request(path, method="POST", headers={"Accept-Encoding": "gzip"})
        self.assertEqual((identity.status, reply.status), (405, 405))
        self.assertEqual(reply.headers.get("content-encoding"), "gzip")
        self.assertEqual(reply.headers.get("vary"), "Accept-Encoding")
        self.assertEqual(reply.content_type, "text/html; charset=utf-8")
        self.assertEqual(gzip.decompress(reply.body), identity.body)

    def test_review_version_response_uses_gzip(self) -> None:
        snapshot = review_page.build_snapshot(self.review_fixture().root)
        path = review_page.PAGE_PATH + "?version=1"
        with (patch.object(self.server.review_cache, "get", return_value=snapshot),
              patch.object(review_page.ReviewSnapshot, "facts", return_value=snapshot.facts())):
            identity = self.request(path)
            reply = self.request(path, headers={"Accept-Encoding": "gzip"})
        self.assertEqual((identity.status, reply.status), (200, 200))
        self.assertEqual(reply.content_type, "application/json; charset=utf-8")
        self.assertEqual(reply.headers.get("content-encoding"), "gzip")
        self.assertEqual(reply.headers.get("vary"), "Accept-Encoding")
        self.assertEqual(reply.headers.get("content-length"), str(len(reply.body)))
        self.assertEqual(gzip.decompress(reply.body), identity.body)
        self.assertEqual(json.loads(identity.body)["version"], snapshot.version)

    def test_files_are_served_with_the_required_utf8_content_types(self) -> None:
        text = "review café — ready\n"
        feed = json.dumps({"reading": text}, ensure_ascii=False)
        for filename, content_type, payload in (
            ("notes.md", "text/plain; charset=utf-8", text),
            ("notes.txt", "text/plain; charset=utf-8", text),
            ("notes.html", "text/html; charset=utf-8", text),
            ("memory.json", "text/plain; charset=utf-8", feed),
        ):
            with self.subTest(filename=filename):
                _ = (self.root / filename).write_text(payload, encoding="utf-8")
                reply = self.request("/" + filename)
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.content_type, content_type)
                self.assertEqual(reply.body.decode("utf-8"), payload)

        path = "/memory.json"
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        self.addCleanup(connection.close)
        gzip_headers = {"Accept-Encoding": "gzip"}
        connection.request("GET", path, headers=gzip_headers)
        response = connection.getresponse()
        wire = response.read()
        etag = response.getheader("ETag", "")
        modified = response.getheader("Last-Modified", "")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Encoding"), "gzip")
        self.assertEqual(response.getheader("Content-Length"), str(len(wire)))
        self.assertEqual(response.getheader("Vary"), "Accept-Encoding")
        self.assertEqual(gzip.decompress(wire).decode("utf-8"), feed)

        for method, validators, status in (
            ("HEAD", {}, 200),
            ("GET", {"If-None-Match": etag}, 304),
            ("GET", {"If-Modified-Since": modified}, 200),
        ):
            with self.subTest(method=method, validators=validators):
                headers = {"Host": "127.0.0.1", "Connection": "close", **gzip_headers, **validators}
                fields = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
                with (socket.create_connection(("127.0.0.1", self.port), TEST_HANG_GUARD_SECS) as client,
                      client.makefile("rb") as reply):
                    client.sendall(f"{method} {path} HTTP/1.0\r\n{fields}\r\n".encode())
                    raw = reply.read()
                head, delimiter, body = raw.partition(b"\r\n\r\n")
                self.assertTrue(delimiter)
                status_line, _, raw_headers = head.partition(b"\r\n")
                self.assertEqual(status_line.split()[1:2], [str(status).encode()])
                received = parse_headers(BytesIO(raw_headers))
                self.assertEqual(received["ETag"], etag)
                self.assertEqual(received["Last-Modified"], modified)
                self.assertEqual(received["Vary"], "Accept-Encoding")
                if status == 200:
                    self.assertEqual(received["Content-Encoding"], "gzip")
                    self.assertEqual(received["Content-Length"], str(len(wire)))
                if method == "HEAD" or status == 304:
                    self.assertEqual(body, b"")
                else:
                    self.assertEqual(gzip.decompress(body).decode("utf-8"), feed)

        file = self.root / "memory.json"
        stamp = file.stat()
        updated = feed.replace("ready", "saved").encode()
        atomic_file.write_bytes_atomic(file, updated)
        os.utime(file, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        connection.request("GET", path, headers={**gzip_headers, "If-None-Match": etag, "If-Modified-Since": modified})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertNotEqual(response.getheader("ETag"), etag)
        self.assertEqual(response.getheader("Last-Modified"), modified)
        self.assertEqual(gzip.decompress(response.read()), updated)

    def test_review_request_passes_the_selected_show_view(self) -> None:
        snapshot = review_page.build_snapshot(self.review_fixture().root)
        for query, show in (('', 'open'), ('?show=Done', 'Done'), ('?show=all', 'all'),
                            ('?show=For+you', 'For you'), ('?show=Waiting', 'Waiting'),
                            ('?state=Waiting', 'Waiting'), ('?state=Waiting&show=all', 'all'),
                            ('?state=Waiting&show=', 'open'), ('?show=&show=Waiting', 'open')):
            with self.subTest(query=query), patch.object(review_page.ReviewSnapshotCache,'get',return_value=snapshot), patch.object(
                    review_page.ReviewSnapshot,'render',return_value=b'Review') as render:
                reply = self.request('/console/review.html'+query)
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.body, b'Review')
                render.assert_called_once_with(show=show)

    def test_review_initial_html_falls_back_to_open_for_unavailable_show(self) -> None:
        snapshot = review_page.build_snapshot(self.review_fixture().root)
        with patch.object(review_page.ReviewSnapshotCache, 'get', return_value=snapshot):
            for kind, show in (('', 'Closed'), ('', 'Waiting'), ('change', 'Validating'),
                               ('investigations', 'Waiting'), ('response', 'Validating'), ('for-you', 'Validating')):
                with self.subTest(kind=kind, show=show):
                    query = urlencode({'state': show, 'type': kind})
                    reply = self.request(review_page.PAGE_PATH+'?'+query)
                    self.assertEqual(reply.status, 200)
                    self.assertIn(b'data-show="open"', reply.body)
                    self.assertIn(b'data-filter-value="open" aria-pressed="true"', reply.body)
                    self.assertNotIn(f'data-filter-value="{show}" aria-pressed="true"'.encode(), reply.body)

    def test_review_snapshot_endpoints_do_not_read_stores_and_use_gzip(self) -> None:
        case = self.review_fixture()
        key=case.question()
        action = ActionStore().add(title='Restore GitHub access', command='github-warmup', machine='natedev',
                                   cwd='/fixture', requested_by=case.fixture.unit.id, reason='The login needs your browser.',
                                   waits='The release check', concerns='admin-console', dedupe_key='github-access')
        snapshot=review_page.build_snapshot(case.root)
        with patch.object(review_page.ReviewSnapshotCache,'get',return_value=snapshot), patch.object(
                review_items,'read',side_effect=AssertionError('A GET read a store.')), patch.object(
                staff,'snapshot',side_effect=AssertionError('A GET read staff.')):
            waiting = self.request(review_page.PAGE_PATH+'?state=Waiting')
            self.assertEqual(waiting.status, 200)
            self.assertIn(b'data-show="open"', waiting.body)
            self.assertIn(b'data-filter-value="open" aria-pressed="true"', waiting.body)
            version=self.request(review_page.PAGE_PATH+'?version=1')
            self.assertEqual(version.status,200)
            self.assertEqual(json.loads(version.body)['version'],snapshot.version)
            index=self.request(review_page.PAGE_PATH+'?index=1')
            self.assertEqual(index.status,200)
            self.assertEqual(json.loads(index.body)['version'],snapshot.version)
            legacy_rows = test_review_page.unpack_index(json.dumps(json.loads(index.body)['index']))
            self.assertIn(key, {entry['key'] for entry in legacy_rows})
            self.assertTrue(all(entry['type'] != review_items.ReviewType.FOR_YOU for entry in legacy_rows))
            current = self.request(review_page.PAGE_PATH+'?index=1&for-you=1')
            self.assertEqual(current.status, 200)
            current_rows = test_review_page.unpack_index(json.dumps(json.loads(current.body)['index']))
            self.assertIn(action.key, {entry['key'] for entry in current_rows if entry['type'] == review_items.ReviewType.FOR_YOU})
            self.assertEqual(legacy_rows, [entry for entry in current_rows if entry['type'] != review_items.ReviewType.FOR_YOU])
            card=self.request(review_page.PAGE_PATH+'?'+urlencode({'body':key}))
            self.assertEqual(card.status,200)
            self.assertIn(b'data-review-form',card.body)
            self.assertEqual(self.request(review_page.PAGE_PATH+'?body=missing').status,404)
            connection=HTTPConnection('127.0.0.1',self.port,timeout=TEST_HANG_GUARD_SECS)
            try:
                connection.request('GET',review_page.PAGE_PATH+'?index=1',headers={'Accept-Encoding':'gzip'})
                response=connection.getresponse()
                wire=response.read()
                self.assertEqual(response.status,200)
                self.assertEqual(response.getheader('Content-Encoding'),'gzip')
                self.assertEqual(response.getheader('Vary'),'Accept-Encoding')
                self.assertEqual(gzip.decompress(wire), index.body)
                self.assertLess(len(wire), len(index.body))
            finally:
                connection.close()

    def test_server_recovers_legacy_transfer_before_moving_its_proof(self) -> None:
        from scripts.review_links.test_review_submissions import request

        source_owner = fixture_member("producer", name="proof-source")
        owner = fixture_member("producer", name="proof-destination")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)})))
        saved = review_submissions.submit(request(review_submissions.SubmissionKind.INVESTIGATION,
                                                  recipient=source_owner.id))
        proof = review_submissions.current_reply_proof(saved.key)
        token = saved.reply_token
        identity = saved.details.proof_identity(saved.id)
        reply_proofs.path_for(identity).unlink()
        clean = saved.path.read_bytes()
        marker = json.dumps('"images": []')[1:-1].encode()

        def legacy_note(content: bytes, field: str, value: str) -> bytes:
            addition = json.dumps(", " + json.dumps({field: value})[1:-1])[1:-1].encode()
            return content.replace(marker, marker + addition, 1)

        target = investigation.folder(owner.id) / saved.path.name
        target.parent.mkdir(parents=True)
        clean_target = clean.replace(f'owner: "{source_owner.id}"\n'.encode(), f'owner: "{owner.id}"\n'.encode(), 1)
        source_bytes = legacy_note(clean, "reply_token", token)
        target_bytes = legacy_note(clean_target, "reply_token_sha256", proof.sha256)
        _ = saved.path.write_bytes(source_bytes)
        _ = target.write_bytes(target_bytes)
        journal = review_submissions.image_folder(saved).parent / "move.json"
        move = review_submissions.SubmissionMove(
            saved.id, saved.kind, saved.recipient_id, saved.request_id, saved.payload_hash,
            target, saved.path, owner.id, saved.path, source_owner.id,
            review_submissions.MoveContentDigests(hashlib.sha256(source_bytes).hexdigest(),
                                                  hashlib.sha256(target_bytes).hexdigest()))
        review_submissions._write_location(journal, move)  # pyright: ignore[reportPrivateUsage]

        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            self.assertEqual(review_submissions.main(["move-reply-proofs", "--dry-run"]), 1)
        self.assertIn("The Review transfer must finish before its reply proof can move.", errors.getvalue())
        self.assertTrue(saved.path.read_bytes() == source_bytes)
        self.assertTrue(target.read_bytes() == target_bytes)
        self.assertTrue(journal.exists())

        with (patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending")):
            _ = self.enterContext(started_review_server(("127.0.0.1", 0), self.root, initialize_review=True))
        self.assertFalse(journal.exists())
        self.assertTrue(journal.with_name("moved.json").exists())
        self.assertFalse(saved.path.exists())
        self.assertTrue(target.read_bytes() == clean_target)
        self.assertTrue(review_submissions.answer(saved.key, "Recovered reply", token))

    def test_server_binds_with_an_unavailable_staff_authority(self) -> None:
        bind = serve.ReviewLinksServer.server_bind

        def check_bind(server: serve.ReviewLinksServer) -> None:
            authority.assert_not_called()
            bind(server)

        with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}),
              patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "authority_snapshot", side_effect=staff.StaffUnreadable("Authority unavailable")) as authority,
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              patch.object(serve.ReviewLinksServer, "server_bind", autospec=True, side_effect=check_bind) as observed,
              patch.object(serve.ReviewLinksServer, "serve_forever") as serve_requests,
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            self.assertEqual(serve.main(["--port", "0"]), 0)
        observed.assert_called_once()
        serve_requests.assert_called_once()

    def test_server_moves_proofs_in_a_restored_vault_without_staff(self) -> None:
        from scripts.review_links.test_review_submissions import request

        vault = self.root.parent / "vault"
        issues = vault / "restored" / "notes"
        issues.mkdir(parents=True)
        doc = vault / "restored" / "production.md"
        _ = doc.write_text("# Restored\n> **Status: PRODUCTION — running.**\n\n"
                           + f"- **Merge branch:** main\n- **Showrunner checkout:** `{vault}`\n"
                           + f"- **Log:** log.md\n- **Proposals:** `{issues}`\n")
        owner = fixture_member("showrunner", name="restored-vault", doc=staff.LiveDoc(local_machine(), doc))
        producer = fixture_member("producer", name="restored-state")
        members = staff.StaffSnapshot((owner, producer))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)})))
        fixtures: list[tuple[review_submissions.SavedSubmission, str, bytes, reply_tokens.ReplyTokenProof]] = []
        for kind, recipient in ((new_item_dialog.SubmissionKind.QUESTION, owner.id),
                                (new_item_dialog.SubmissionKind.QUESTION, producer.id),
                                (new_item_dialog.SubmissionKind.INVESTIGATION, producer.id),
                                (new_item_dialog.SubmissionKind.PROPOSAL, producer.id)):
            with staff.supplied_snapshot(members):
                for archive_inside in (True, False):
                    saved = review_submissions.submit(request(kind, f"archive-{archive_inside}", recipient=recipient))
                    self.assertEqual(saved.path.parent, issues if recipient == owner.id else
                                     record_store.state_root() / recipient / (kind.value + "s"))
                    proof, token, clean = self.put_legacy_reply_proof_in_note(saved)
                    archive = (saved.path.parent if archive_inside else saved.path.parent.parent) / "archive"
                    archive.mkdir(exist_ok=True)
                    path = saved.path.rename(archive / saved.path.name)
                    fixtures.append((replace(saved, path=path), token, clean, proof))
        shutil.rmtree(record_store.state_root() / "review-folders")
        bind = serve.ReviewLinksServer.server_bind

        def check_bind(server: serve.ReviewLinksServer) -> None:
            authority.assert_not_called()
            for saved, _, clean, proof in fixtures:
                self.assertTrue(saved.path.read_bytes() == clean)
                self.assertTrue(reply_proofs.read(saved.details.proof_identity(saved.id)).reply == proof)
            bind(server)

        with (patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(staff, "authority_snapshot", side_effect=staff.StaffUnreadable("Authority unavailable")) as authority,
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              patch.object(serve.ReviewLinksServer, "server_bind", autospec=True, side_effect=check_bind)):
            _ = self.enterContext(started_review_server(("127.0.0.1", 0), self.root, initialize_review=True))
        for saved, token, _, _ in fixtures:
            self.assertTrue(review_submissions.answer(saved.key, "Restored reply", token, members=members))

    def put_legacy_reply_proof_in_note(self, saved: review_submissions.SavedSubmission
                                      ) -> tuple[reply_tokens.ReplyTokenProof, str, bytes]:
        proof = review_submissions.current_reply_proof(saved.key)
        token = saved.reply_token
        reply_proofs.path_for(saved.details.proof_identity(saved.id)).unlink()
        clean = saved.path.read_bytes()
        marker = '"images": []'
        legacy = ', ' + json.dumps({"reply_token_sha256": proof.sha256, "reply_token_nonce": proof.nonce})[1:-1]
        if saved.kind in (new_item_dialog.SubmissionKind.INVESTIGATION, new_item_dialog.SubmissionKind.BUG):
            marker = json.dumps(marker)[1:-1]
            legacy = json.dumps(legacy)[1:-1]
        self.assertTrue(marker.encode() in clean)
        _ = saved.path.write_bytes(clean.replace(marker.encode(), (marker + legacy).encode(), 1))
        return proof, token, clean

    def test_server_ignores_fenced_store_examples_in_the_vault(self) -> None:
        vault = self.root.parent / "vault"
        vault.mkdir()
        guide = vault / "guide.md"
        _ = guide.write_text(f"# Example\n\n```markdown\n- **Proposals:** `{self.outside}`\n```\n")

        with (patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              started_review_server(("127.0.0.1", 0), self.root, initialize_review=True) as server):
            self.assertGreater(server.server_port, 0)

    def test_server_resolves_the_owner_of_a_legacy_question_before_bind(self) -> None:
        from scripts.review_links.test_review_submissions import request

        vault = self.root.parent / "vault"
        vault.mkdir()
        folder = vault / "notes"
        document = vault / "production.md"
        _ = document.write_text("# Restored\n> **Status: PRODUCTION — running.**\n\n"
                                + f"- **Merge branch:** main\n- **Showrunner checkout:** `{vault}`\n"
                                + f"- **Log:** log.md\n- **Proposals:** `{folder}`\n")
        owner = fixture_member("showrunner", name="ownerless-question", doc=staff.LiveDoc(local_machine(), document))
        members = staff.StaffSnapshot((owner,))
        self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}))
        with staff.supplied_snapshot(members):
            saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.QUESTION, recipient=owner.id))
        proof, token, clean = self.put_legacy_reply_proof_in_note(saved)
        owner_line = f"production_id: {owner.id}\n".encode()
        self.assertTrue(owner_line in clean)
        legacy = saved.path.read_bytes().replace(owner_line, b"", 1)
        _ = saved.path.write_bytes(legacy)
        shutil.rmtree(record_store.state_root() / "review-folders")

        with (patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot(())) as authority,
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending")):
            with (patch.object(serve.ReviewLinksServer, "server_bind") as bind,
                  self.assertRaisesRegex(OSError, "reply proof move failed")):
                with started_review_server(("127.0.0.1", 0), self.root, initialize_review=True):
                    self.fail("The server started without a Question owner.")
            bind.assert_not_called()
            authority.assert_called_once()
            self.assertTrue(saved.path.read_bytes() == legacy)
            authority.reset_mock()
            authority.return_value = members
            with started_review_server(("127.0.0.1", 0), self.root, initialize_review=True) as server:
                self.assertGreater(server.server_port, 0)
            authority.assert_called()
        self.assertTrue(saved.path.read_bytes() == clean.replace(owner_line, b"", 1))
        self.assertTrue(reply_proofs.read(saved.details.proof_identity(saved.id)).reply == proof)
        self.assertTrue(review_submissions.answer(saved.key, "Restored reply", token, members=members))

    def test_server_moves_proofs_before_a_waiting_wrap(self) -> None:
        from scripts.review_links.test_review_submissions import request

        parent_doc, child_doc = (self.root.parent / f"{role}.md" for role in ("parent", "child"))
        text = ("# Showrunner\n> **Status: PRODUCTION — running.**\n\n"
                + f"- **Merge branch:** main\n- **Showrunner checkout:** `{self.root.parent}`\n- **Log:** log.md\n")
        _ = parent_doc.write_text(text)
        _ = child_doc.write_text(text)
        parent = fixture_member("showrunner", name="wrap-parent", doc=staff.LiveDoc(local_machine(), parent_doc))
        child = fixture_member("showrunner", name="wrap-child", parent=parent.id, doc=staff.LiveDoc(local_machine(), child_doc))
        members = staff.StaffSnapshot((parent, child))
        self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}))
        with staff.supplied_snapshot(members):
            saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.QUESTION, recipient=child.id))
        proof, token, clean = self.put_legacy_reply_proof_in_note(saved)
        old_owner = f"production_id: {child.id}\n".encode()
        new_owner = f"production_id: {parent.id}\n".encode()
        expected = clean.replace(old_owner, new_owner, 1)
        folder = update_registration.QuestionFolder(record_store.default_question_folder(parent.id), parent.id)
        target = update_registration.review_question_path(folder, saved.request_id)
        _ = child_doc.write_text(text.replace("— running.**", "— wrapped.**"))

        wrap_waiting = threading.Event()
        start_wrap = threading.Event()
        starting_server = threading.current_thread()
        locked = review_later.locked
        scan = record_store.local_review_paths

        @contextmanager
        def observe_lock() -> Generator[Path]:
            if threading.current_thread() is starting_server:
                with locked() as later:
                    yield later
                return
            lock_path = review_later.path().with_suffix(".lock")
            availability = file_lock.probe_existing_exclusive(lock_path)
            wrap_waiting.set()
            self.assertEqual(availability, file_lock.LockAvailability.HELD)
            with locked() as later:
                self.assertTrue(saved.path.read_bytes() == clean)
                yield later

        def scan_with_wrap(extra_roots: tuple[Path, ...] = ()) -> Generator[Path]:
            start_wrap.set()
            self.assertTrue(wrap_waiting.wait(TEST_HANG_GUARD_SECS))
            yield from scan(extra_roots)
            self.assertTrue(saved.path.read_bytes() == clean)
            self.assertFalse(target.exists())

        def wrap_during_scan() -> None:
            self.assertTrue(start_wrap.wait(TEST_HANG_GUARD_SECS))
            with staff.supplied_snapshot(members):
                tidy_wrapped.keep_open_review_items(
                    child, (), child_doc, update_registration.QuestionStaff.for_record(members))

        with (patch.object(record_store, "local_review_paths", side_effect=scan_with_wrap),
              patch.object(review_later, "locked", side_effect=observe_lock),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              ThreadPoolExecutor(max_workers=1) as worker):
            future = worker.submit(wrap_during_scan)
            with started_review_server(("127.0.0.1", 0), self.root, initialize_review=True) as server:
                self.assertGreater(server.server_port, 0)
                future.result(timeout=TEST_HANG_GUARD_SECS)
                self.assertFalse(saved.path.exists())
                self.assertTrue(target.read_bytes() == expected)
                self.assertTrue(reply_proofs.read(saved.details.proof_identity(saved.id)).reply == proof)
                self.assertTrue(review_submissions.answer(saved.key, "Reply after wrap", token, members=members))

    def test_server_skips_notes_that_vanish_during_the_reply_proof_scan(self) -> None:
        from scripts.review_links.test_review_submissions import request

        owner = fixture_member("producer", name="vanished-note")
        members = staff.StaffSnapshot((owner,))
        self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}))
        for stage in ("enumeration", "header", "locked reread"):
            with self.subTest(stage=stage), staff.supplied_snapshot(members):
                saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.QUESTION, stage, recipient=owner.id))
                _ = self.put_legacy_reply_proof_in_note(saved)
                self.check_vanished_proof_source(saved.path, stage)
                self.assertFalse(saved.path.exists())
                self.assertFalse(reply_proofs.path_for(saved.details.proof_identity(saved.id)).exists())

    def check_vanished_proof_source(self, source: Path, stage: str) -> None:
        scanned = record_store._review_scan_entries  # pyright: ignore[reportPrivateUsage]
        header = review_submissions._proof_move_header  # pyright: ignore[reportPrivateUsage]
        read_note = record_store.read_note_for_proof_move

        def scan(folder: Path) -> tuple[os.DirEntry[str], ...]:
            entries = scanned(folder)
            if stage == "enumeration" and folder == source.parent:
                self.assertTrue(any(entry.name == source.name for entry in entries))
                source.unlink()
                vanished = Mock(is_file=Mock(side_effect=FileNotFoundError()))
                vanished.name = source.name
                return tuple(cast(os.DirEntry[str], vanished) if entry.name == source.name else entry for entry in entries)
            return entries

        def read_header(path: Path) -> Issue:
            if stage == "header" and path == source:
                source.unlink()
            return header(path)

        def read_under_lock(path: Path) -> str | record_store.VanishedReviewNote:
            if stage == "locked reread" and path == source:
                source.unlink()
            return read_note(path)

        with (patch.object(record_store, "_review_scan_entries", side_effect=scan),
              patch.object(review_submissions, "_proof_move_header", side_effect=read_header),
              patch.object(record_store, "read_note_for_proof_move", side_effect=read_under_lock),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              started_review_server(("127.0.0.1", 0), self.root, initialize_review=True) as server):
            self.assertGreater(server.server_port, 0)

    def test_server_refuses_proof_move_read_and_write_failures_before_bind(self) -> None:
        from scripts.review_links.test_review_submissions import request

        owner = fixture_member("producer", name="move-failure")
        members = staff.StaffSnapshot((owner,))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)})))
        saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.INVESTIGATION, recipient=owner.id))
        _ = self.put_legacy_reply_proof_in_note(saved)
        proof_path = reply_proofs.path_for(saved.details.proof_identity(saved.id))
        old = saved.path.read_bytes()
        header = review_submissions._proof_move_header  # pyright: ignore[reportPrivateUsage]
        write_locked = atomic_file.write_locked_atomic

        def unreadable(path: Path) -> Issue:
            if path == saved.path:
                raise PermissionError("Cannot read the note.")
            return header(path)

        def failed_write(path: Path, content: str | bytes, *, mode: int | None = None) -> None:
            if path == proof_path:
                raise FileNotFoundError("Cannot write the proof.")
            write_locked(path, content, mode=mode)

        failures = (patch.object(review_submissions, "_proof_move_header", side_effect=unreadable),
                    patch.object(atomic_file, "write_locked_atomic", side_effect=failed_write))
        for failure in failures:
            with (failure, patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
                  patch.object(serve.ReviewLinksServer, "server_bind") as bind,
                  redirect_stderr(StringIO()) as errors):
                self.assertEqual(serve.main(["--port", "0"]), 1)
            self.assertIn("Cannot start Review links because the reply proof move failed.", errors.getvalue())
            bind.assert_not_called()
            self.assertTrue(saved.path.read_bytes() == old)
            self.assertFalse(proof_path.exists())

    def test_server_keeps_the_report_when_startup_stops_after_a_note_rewrite(self) -> None:
        from scripts.review_links.test_review_submissions import request

        owner = fixture_member("producer", name="report-restart")
        members = staff.StaffSnapshot((owner,))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}))
        notes = [review_submissions.submit(request(new_item_dialog.SubmissionKind.INVESTIGATION, seed, recipient=owner.id))
                 for seed in ("first", "second")]
        clean: dict[Path, bytes] = {}
        tokens: list[str] = []
        for saved in notes:
            _, token, content = self.put_legacy_reply_proof_in_note(saved)
            clean[saved.path] = content
            tokens.append(token)

        journal = reply_proofs.move_journal_path()
        rewritten: list[Path] = []
        write_locked = atomic_file.write_locked_atomic
        write = os.write
        read_bytes = Path.read_bytes

        def observe_write(path: Path, content: str | bytes, *, mode: int | None = None) -> None:
            write_locked(path, content, mode=mode)
            if path in clean:
                rewritten.append(path)

        def stop_late_append(descriptor: int, content: bytes) -> int:
            if rewritten and journal.exists() and os.path.samestat(os.fstat(descriptor), journal.stat()):
                raise OSError("The process stopped before a late journal append.")
            return write(descriptor, content)

        def stop_after_rewrite(path: Path) -> bytes:
            if path in rewritten:
                raise OSError("The process stopped after the note rewrite.")
            return read_bytes(path)

        with (patch.object(atomic_file, "write_locked_atomic", side_effect=observe_write),
              patch.object(os, "write", side_effect=stop_late_append),
              patch.object(Path, "read_bytes", autospec=True, side_effect=stop_after_rewrite),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve.ReviewLinksServer, "server_bind") as bind,
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(serve.main(["--port", "0"]), 1)
        bind.assert_not_called()
        self.assertIn("Cannot start Review links because the reply proof move failed.", errors.getvalue())
        first, = rewritten
        self.assertTrue(first.read_bytes() == clean[first])
        names = ("reply_token_sha256", "reply_token_nonce")
        self.assertEqual(reply_proofs.read_move_report(), {first: names})
        prefix = journal.read_bytes()

        with (patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              started_review_server(("127.0.0.1", 0), self.root, initialize_review=True) as server):
            self.assertGreater(server.server_port, 0)
        self.assertTrue(journal.read_bytes().startswith(prefix))
        self.assertEqual(len(journal.read_bytes().splitlines()), 2)
        self.assertEqual(reply_proofs.read_move_report(), dict.fromkeys(clean, names))
        for saved, token in zip(notes, tokens, strict=True):
            self.assertTrue(saved.path.read_bytes() == clean[saved.path])
            self.assertTrue(review_submissions.answer(saved.key, "Reply after restart", token))

    def test_server_reuses_a_synced_journal_line_when_startup_stops_before_rewrite(self) -> None:
        from scripts.review_links.test_review_submissions import request

        owner = fixture_member("producer", name="journal-restart")
        members = staff.StaffSnapshot((owner,))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}))
        saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.INVESTIGATION, recipient=owner.id))
        _, token, clean = self.put_legacy_reply_proof_in_note(saved)
        original = saved.path.read_bytes()
        journal = reply_proofs.move_journal_path()
        names = ("reply_token_sha256", "reply_token_nonce")
        write_locked = atomic_file.write_locked_atomic

        def stop_before_rewrite(path: Path, content: str | bytes, *, mode: int | None = None) -> None:
            if path == saved.path:
                self.assertEqual(reply_proofs.read_move_report(), {path: names})
                raise OSError("The process stopped before the note rewrite.")
            write_locked(path, content, mode=mode)

        with (patch.object(atomic_file, "write_locked_atomic", side_effect=stop_before_rewrite),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve.ReviewLinksServer, "server_bind") as bind,
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(serve.main(["--port", "0"]), 1)
        bind.assert_not_called()
        self.assertIn("Cannot start Review links because the reply proof move failed.", errors.getvalue())
        self.assertTrue(saved.path.read_bytes() == original)
        line = journal.read_bytes()
        inode = journal.stat().st_ino
        self.assertEqual(len(line.splitlines()), 1)

        with (patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              started_review_server(("127.0.0.1", 0), self.root, initialize_review=True) as server):
            self.assertGreater(server.server_port, 0)
        self.assertTrue(saved.path.read_bytes() == clean)
        self.assertEqual(journal.read_bytes(), line)
        self.assertEqual(journal.stat().st_ino, inode)
        self.assertEqual(reply_proofs.read_move_report(), {saved.path: names})
        self.assertTrue(review_submissions.answer(saved.key, "Reply after restart", token))

    def test_server_moves_reply_proofs_before_serving(self) -> None:
        from scripts.review_links.test_review_submissions import request

        owner = fixture_member("producer", name="proof-owner")
        members = staff.StaffSnapshot((owner,))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)})))
        saved = review_submissions.submit(request(review_submissions.SubmissionKind.INVESTIGATION, recipient=owner.id))
        proof = review_submissions.current_reply_proof(saved.key)
        identity = saved.details.proof_identity(saved.id)
        reply_proofs.path_for(identity).unlink()
        clean = saved.path.read_text(newline="")
        marker = json.dumps('"images": []')[1:-1]

        def legacy_note(digest: str) -> str:
            fields = {"reply_token_sha256": digest, "reply_token_nonce": proof.nonce}
            addition = json.dumps(", " + json.dumps(fields)[1:-1])[1:-1]
            return clean.replace(marker, marker + addition, 1)

        rejected = legacy_note("invalid")
        self.assertTrue(rejected != clean)
        _ = saved.path.write_text(rejected)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve.ReviewLinksServer, "server_bind") as bind,
              patch.object(serve.ReviewLinksServer, "serve_forever") as serve_requests,
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(serve.main(["--port", "0"]), 1)
        self.assertIn("Cannot start Review links because the reply proof move failed.", errors.getvalue())
        self.assertIn(str(saved.path), errors.getvalue())
        bind.assert_not_called()
        serve_requests.assert_not_called()
        self.assertTrue(saved.path.read_text(newline="") == rejected)

        _ = saved.path.write_text(legacy_note(proof.sha256))
        with (patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending")):
            server = self.enterContext(started_review_server(("127.0.0.1", 0), self.root, initialize_review=True))
        self.assertTrue(saved.path.read_text(newline="") == clean)
        self.assertTrue(reply_proofs.read(identity).reply == proof)
        self.assertTrue(review_submissions.current_reply_proof(saved.key) == proof)
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, TEST_HANG_GUARD_SECS)
        self.addCleanup(server.shutdown)
        self.assertEqual(self.request(review_page.PAGE_PATH).status, 200)

    def test_preview_and_start_skip_unrelated_submission_fields(self) -> None:
        vault = self.root.parent / "vault"
        vault.mkdir()
        notes = {
            vault / "ordinary.md": '---\nreview_submission: complete\n---\n',
            vault / "ordinary-with-id.md": '---\nid: "I1"\nreview_submission: complete\n---\n',
            vault / "different-kind.md": ('---\nid: "I2"\nkind: "other"\n'
                                          'review_submission: "{\\"reply_token_sha256\\":\\"example\\"}"\n---\n'),
            vault / "proposal.md": '---\nrecord_type: proposal\nreview_submission: complete\n---\n',
        }
        for path, content in notes.items():
            _ = path.write_text(content, encoding="utf-8")
        with (patch.object(record_store, "configured_review_vaults", return_value=(vault,)),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
            self.assertEqual(review_submissions.main(["move-reply-proofs", "--dry-run"]), 0)
            self.assertEqual(output.getvalue(), "0 notes, 0 fields\n0 notes not in git\n0 open items\n")
            self.assertEqual(errors.getvalue(), "")
            with started_review_server(("127.0.0.1", 0), self.root, initialize_review=True) as server:
                self.assertGreater(server.server_port, 0)
        for path, content in notes.items():
            self.assertEqual(path.read_text(encoding="utf-8"), content)

    def test_server_initializes_review_on_a_fresh_root(self) -> None:
        with (patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending")):
            server = self.enterContext(started_review_server(("127.0.0.1", 0), self.root, initialize_review=True))
        server.review_cache.synchronize()
        self.assertTrue((self.root / change_page.CONSOLE_FOLDER / change_page.BROWSER_MANIFEST).exists())
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, TEST_HANG_GUARD_SECS)
        self.addCleanup(server.shutdown)
        reply = self.request(review_page.PAGE_PATH)
        self.assertEqual(reply.status, 200)
        self.assertIn(b'data-review-index', reply.body)

    def test_review_index_omits_an_unknown_handoff_time(self) -> None:
        case = self.review_fixture(changes=2)
        saved = '2026-11-16T12:49:08-05:00'
        validator = staff.snapshot().by_doc(local_machine(), case.fixture.production)
        assert validator is not None
        for row, time_fields in (('C1', {}), ('C2', {'handed_at': saved})):
            path = change_routing.delivery_path(case.root, case.fixture.review_list, row)
            validation = {'attempt': row, 'state': 'sent', 'recipients': [validator.id]}
            _ = path.write_text(json.dumps({'validation': validation, **time_fields}))
            os.utime(path, (1795123200, 1795123200))
        snapshot = review_page.build_snapshot(case.root)
        with patch.object(review_page.ReviewSnapshotCache, 'get', return_value=snapshot):
            reply = self.request(review_page.PAGE_PATH + '?index=1')
        self.assertEqual(reply.status, 200)
        entries = {entry['key']: entry for entry in
                   test_review_page.unpack_index(json.dumps(json.loads(reply.body)['index']))}
        unknown = entries['page-owner/C1']
        self.assertEqual(unknown['state'], review_items.ReviewState.VALIDATING)
        self.assertNotIn('handoff', unknown)
        self.assertEqual(entries['page-owner/C2'].get('handoff'), (saved, 'Nov 16 12:49 EST'))

    def test_review_get_initializes_a_fresh_root(self) -> None:
        _ = self.review_fixture()
        self.assertFalse((self.root / change_page.CONSOLE_FOLDER / change_page.BROWSER_MANIFEST).exists())
        reply = self.request(review_page.PAGE_PATH)
        self.assertEqual(reply.status, 200)
        self.assertIn(b'data-review-index', reply.body)

    def test_review_body_reports_its_version_and_gzip_uses_quality(self) -> None:
        case = self.review_fixture()
        key = case.question()
        snapshot = review_page.build_snapshot(case.root)
        with patch.object(review_page.ReviewSnapshotCache, 'get', return_value=snapshot):
            path = review_page.PAGE_PATH+'?'+urlencode({'body':key, 'version':'earlier'})
            status, headers, body = self.head(path)
            self.assertEqual(status, 200)
            with self.subTest('body version'):
                self.assertEqual(headers.get('x-review-version'), snapshot.version)
            self.assertEqual(body, snapshot.body(key))
            for value, compressed in (('gzip;q=0.5', True), ('GZip', True), ('gzip;q=0', False), ('notgzip', False)):
                with self.subTest(value=value):
                    connection = HTTPConnection('127.0.0.1', self.port, timeout=TEST_HANG_GUARD_SECS)
                    try:
                        connection.request('GET', review_page.PAGE_PATH+'?index=1', headers={'Accept-Encoding':value})
                        response = connection.getresponse()
                        wire = response.read()
                        self.assertEqual(response.getheader('Content-Encoding') == 'gzip', compressed)
                        self.assertEqual(gzip.decompress(wire) if compressed else wire, snapshot.legacy_index.body)
                    finally:
                        connection.close()

    def test_review_later_decision_and_news_use_retained_records(self) -> None:
        self.server.review_cache.close()
        case = self.review_fixture()
        proposal, _ = case.decisions()
        key = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        snapshot = cache.get()
        page = console.ConsolePage('review', 'Review', 'inbox', 'Review',
                                  console.AvailablePage(review_page.PAGE_PATH), review_page.waiting_items)
        with patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(
                self.server, 'review_cache', cache), patch.object(
                change_browser, 'browser_manifest', return_value=(snapshot.browser.token, snapshot.browser.initial)), patch.object(
                console, 'read_pages', return_value=(page,)), patch.object(
                review_items, 'read', return_value=[]) as read, patch.object(
                review_items, 'read_open', return_value=[]) as read_open, patch.object(
                review_actions, 'later', return_value='later'), patch.object(
                review_actions, 'decision_action', return_value=(change_page.NoMessageDelivery(), 'approved')):
            for row, outcome, extra in ((key, 'later', '&later=2030-12-02T18%3A30'), (proposal, 'approve', '')):
                with self.subTest(outcome=outcome):
                    self.assertEqual(self.post(review_page.PAGE_PATH, case.card_body(cache.get(), row, outcome)+extra)[0], 200)
            self.assertEqual(self.post('/console/news', 'open=review')[0], 200)
            seen = (self.root / change_page.CONSOLE_FOLDER / console.SEEN_NAME).read_text()
            with self.subTest('Review news identifies the retained question'):
                self.assertIn(key, seen)
            with self.subTest('Later and decisions do not scan the stores'):
                read.assert_not_called()
            with self.subTest('Review news does not scan the stores'):
                read_open.assert_not_called()

    def test_review_save_invalidates_before_reply_even_when_delivery_fails(self) -> None:
        case = self.review_fixture()
        key = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        events: list[str] = []
        complete = threading.Event()
        respond = serve.ReviewLinksHandler.json_response

        def response(handler: serve.ReviewLinksHandler, status: int, fields: dict[str, object]) -> None:
            events.append('respond')
            respond(handler, status, fields)

        def deliver(_delivery: change_page.NoMessageDelivery, _status: change_page.DeliveryStatus) -> None:
            events.append('deliver')
            complete.set()
            raise OSError('The fixture delivery failed.')

        with patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(
                self.server, 'review_cache', cache), patch.object(
                cache, 'invalidate', side_effect=lambda: events.append('invalidate')), patch.object(
                serve.ReviewLinksHandler, 'json_response', response), patch.object(
                change_page, 'deliver', side_effect=deliver):
            self.assertEqual(self.post(review_page.PAGE_PATH, case.card_body(cache.get(), key, 'later')+'&later=2030-12-02T18%3A30')[0], 200)
            self.assertTrue(complete.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(events, ['invalidate', 'respond', 'deliver'])

    def test_review_words_http_reports_a_retry_and_its_confirmed_replay(self) -> None:
        case = self.review_fixture()
        row = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        owner = snapshot.records[row].owner
        body = case.card_body(snapshot, row, 'later', 'Keep the notes.') + '&later=2099-12-02T18%3A30'
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\ndelivery_pause_seconds=0\n")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(self.server, "review_cache", cache),
              patch.object(change_page, "send_to_staff", side_effect=OSError("offline")) as failed):
            code, payload = self.post(review_page.PAGE_PATH, body)
        self.assertEqual(code, 200, payload)
        self.assertEqual(json.loads(payload)["words_delivery"], "failed")
        first, = [attempt for attempt in failed.call_args_list if attempt.args[0] == owner]
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(self.server, "review_cache", cache),
              patch.object(review_actions, "later", side_effect=AssertionError("Later repeated")),
              patch.object(change_page, "send_to_staff") as send):
            for _ in range(2):
                code, payload = self.post(review_page.PAGE_PATH, body + '&feedback_retry=1')
                self.assertEqual(code, 200, payload)
                self.assertEqual(json.loads(payload)["words_delivery"], "delivered")
        self.assertEqual(send.call_args_list, [first])

    def test_review_words_retry_reports_saved_after_the_row_is_removed(self) -> None:
        case = self.review_fixture()
        record = case.investigation(False)
        record = investigation.answer(record.owner, record.id, 'The first result passed.')
        key = review_items.investigation_record_key(record)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        body = case.card_body(cache.get(), key, 'read', 'Keep the notes.')
        _ = write_config_fixture(conf.path('review_links'), 'delivery_tries=1\ndelivery_pause_seconds=0\n')

        with (patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'),
              patch.object(self.server, 'review_cache', cache)):
            with patch.object(change_page, 'send_to_staff', side_effect=OSError('The owner is offline.')):
                status, payload = self.post(review_page.PAGE_PATH, body)
            self.assertEqual(status, 200)
            first = cast(dict[str, object], json.loads(payload))
            self.assertEqual(first['words_delivery'], 'failed')
            self.assertNotIn(key, cache.get().records)

            with patch.object(change_page, 'send_to_staff') as send:
                status, payload = self.post(review_page.PAGE_PATH, body + '&feedback_retry=1')
            self.assertEqual(status, 200)
            saved = cast(dict[str, object], json.loads(payload))
            self.assertEqual(saved['answer'], first['answer'])
            self.assertEqual(saved['words_delivery'], 'delivered')
            self.assertIs(saved['words_saved'], True)
            self.assertIs(saved['detail_closed'], True)
            self.assertNotIn('detail_unavailable', saved)
            send.assert_called_once()

    def test_review_save_publishes_the_current_record_before_reply(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        before = cache.get()
        with patch.object(self.server, 'review_cache', cache), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(change_page, 'deliver'):
            status, reply = self.post(review_page.PAGE_PATH, case.card_body(before, proposal, 'approve'))
            self.assertEqual(status, 200)
            payload = cast(dict[str, str], json.loads(reply))
            version = cast(dict[str, str], json.loads(self.request(review_page.PAGE_PATH+'?version=1').body))
            shell = self.request(review_page.PAGE_PATH+'?show=all').body.decode()
            entries = test_review_page.unpack_index(shell.split('data-review-index>',1)[1].split('</script>',1)[0])
            with self.subTest(finding='F022'):
                self.assertNotEqual(version['version'], before.version)
                self.assertEqual(payload['version'], version['version'])
                self.assertEqual(payload['state'], 'Done')
                self.assertNotIn(proposal, {entry['key'] for entry in entries})
                self.assertEqual(self.request(review_page.PAGE_PATH+'?'+urlencode({'body': proposal})).status, 404)
            with self.subTest(finding='F015'):
                before_decline = next(item for item in review_items.read(case.root) if item.key == proposal)
                with patch.object(cache, 'get', return_value=before):
                    status, reply = self.post(review_page.PAGE_PATH, case.card_body(before, proposal, 'decline'))
                self.assertEqual(status, 409, reply)
                self.assertEqual(next(item for item in review_items.read(case.root) if item.key == proposal), before_decline)

    def test_review_saves_unchanged_questions_with_a_prerequisite(self) -> None:
        case = self.review_fixture()
        _ = case.question('Which layout comes first?')
        answer = case.question('Which layout comes second?')
        later = case.question('Which layout comes third?')
        for key in (answer, later):
            path = case.question_path(key)
            _ = path.write_text(path.read_text().replace('registration: {',
                'registration: {"follows": "Which layout comes first?", '))
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        with patch.object(self.server, 'review_cache', cache), patch.object(self.server, 'delivery_status', case.status), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(change_page, 'deliver'):
            for key, outcome, words, extra in (
                    (answer, 'answer', 'Use the compact layout.', ''),
                    (later, 'later', '', '&later=2030-12-02T18%3A30')):
                with self.subTest(outcome=outcome):
                    status, body = self.post(review_page.PAGE_PATH,
                                             case.card_body(cache.get(), key, outcome, words) + extra,
                                             headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(status, 200, body)
                    result = cast(dict[str, object], json.loads(body))
                    self.assertIs(result['words_saved'], bool(words))
        self.assertNotIn(answer, {entry['key'] for entry in cache.get().entries})
        self.assertTrue(review_items.on_list(cache.get().records[answer]))
        self.assertIsInstance(cache.get().records[later].times.later, datetime)

    def test_review_verdict_uses_the_current_production_after_a_transfer(self) -> None:
        case = self.review_fixture(changes=1)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        key = 'page-owner/C1'
        form = case.card_body(cache.get(), key, 'works', 'The fixture passes.')
        doc = case.fixture.temporary / 'destination.md'
        _ = doc.write_text(case.fixture.production.read_text())
        new_owner = fixture_member('showrunner', name='destination', doc=staff.LiveDoc(local_machine(), doc))
        _ = staff.move(case.fixture.unit.id, staff.ReportsTo(new_owner.id))
        complete = threading.Event()
        deliveries: list[change_page.MessageDelivery] = []

        def deliver(delivery: change_page.MessageDelivery, _status: change_page.DeliveryStatus) -> None:
            deliveries.append(delivery)
            complete.set()

        with patch.object(self.server, 'review_cache', cache), patch.object(self.server, 'delivery_status', case.status), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(change_page, 'deliver', side_effect=deliver):
            status, body = self.post(review_page.PAGE_PATH, form)
            self.assertEqual(status, 200, body)
            self.assertTrue(complete.wait(TEST_HANG_GUARD_SECS))
        delivery, = deliveries
        self.assertEqual(delivery.recipients, (case.fixture.unit.id, new_owner.id))
        self.assertEqual(delivery.page.production, doc)
        self.assertIn('Production: destination', delivery.message)

    def test_review_proposal_conflicts_after_transfer_and_uses_the_current_recipient(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        form = case.card_body(cache.get(), proposal, 'approve')
        doc = case.fixture.temporary/'destination.md'
        _ = doc.write_text(case.fixture.production.read_text())
        runner = fixture_member('showrunner', name='destination', doc=staff.LiveDoc(local_machine(), doc))
        _ = staff.move(case.fixture.unit.id, staff.ReportsTo(runner.id))
        deliveries: list[change_page.MessageDelivery] = []
        complete = threading.Event()

        def deliver(message: change_page.MessageDelivery, _status: change_page.DeliveryStatus) -> None:
            deliveries.append(message)
            complete.set()

        with patch.object(self.server, 'review_cache', cache), patch.object(self.server, 'delivery_status', case.status), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(change_page, 'deliver', side_effect=deliver):
            status, body = self.post(review_page.PAGE_PATH, form)
            self.assertEqual(status, 409, body)
            self.assertEqual(deliveries, [])
            fresh = cache.get()
            self.assertEqual(fresh.records[proposal].owner, runner.id)
            status, body = self.post(review_page.PAGE_PATH, case.card_body(fresh, proposal, 'approve'))
            self.assertEqual(status, 200, body)
            self.assertTrue(complete.wait(TEST_HANG_GUARD_SECS))
        delivery, = deliveries
        self.assertEqual(delivery.recipients, (runner.id,))

    def test_review_approves_a_proposal_when_another_document_is_unavailable(self) -> None:
        for condition in ('unreadable', 'missing', 'prerequisite'):
            with self.subTest(source=condition):
                case = self.review_fixture()
                try:
                    self.approve_proposal_with_source_failure(case, condition)
                finally:
                    case.doCleanups()

    def approve_proposal_with_source_failure(self, case: test_review_page.ReviewPageTests, condition: str) -> None:
        proposal, _ = case.decisions()
        path = case.fixture.temporary/'unrelated.md'
        if condition == 'prerequisite':
            selected = Path(proposal.removeprefix('proposal/'))
            path = selected.with_name('P2.md')
            original = selected.read_text()
            _ = path.write_text(original.replace('proposal_id: P1', 'proposal_id: P2'))
            _ = selected.write_text(original.replace('proposal_id: P1', 'proposal_id: P1\ndepends_on: [P2]'))
        else:
            _ = fixture_member('showrunner', name='unrelated', doc=staff.LiveDoc(local_machine(), path))
            if condition == 'unreadable':
                _ = path.write_text('# Unrelated production')
        open_text = cast(Callable[..., TextIO], Path.open)

        def read(source: Path, *args: str, **kwargs: str) -> TextIO:
            if source == path and condition != 'missing':
                raise PermissionError('The fixture source is unreadable.')
            return open_text(source, *args, **kwargs)

        with patch.object(Path, 'open', read):
            cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
            with patch.object(self.server, 'review_cache', cache), patch.object(
                    self.server, 'delivery_status', case.status), patch.object(change_page, 'deliver'):
                status, body = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), proposal, 'approve'))
                self.assertEqual(status, 200, body)
                self.assertNotIn(proposal, cache.get().records)

    def test_review_finishes_verdict_scratch_cleanup_after_reply_and_before_delivery(self) -> None:
        case = self.review_fixture(changes=1)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        key = 'page-owner/C1'
        events: list[str] = []
        complete = threading.Event()
        deliveries: list[change_page.MessageDelivery] = []
        respond = serve.ReviewLinksHandler.json_response

        def response(handler: serve.ReviewLinksHandler, status: int, fields: dict[str, object]) -> None:
            self.assertNotIn(key, cache.get().records)
            events.append('respond')
            respond(handler, status, fields)

        def cleanup(_path: Path, _row: str) -> list[str]:
            events.append('cleanup')
            raise OSError('The fixture cleanup failed.')

        def deliver(delivery: change_page.MessageDelivery, _status: change_page.DeliveryStatus) -> None:
            events.append('deliver')
            deliveries.append(delivery)
            complete.set()

        with patch.object(self.server, 'review_cache', cache), patch.object(self.server, 'delivery_status', case.status), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(
                serve.ReviewLinksHandler, 'json_response', response), patch.object(
                change_review, 'end_row_scratch', side_effect=cleanup), patch.object(change_page, 'deliver', side_effect=deliver):
            status, body = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), key, 'works'))
            self.assertEqual(status, 200, body)
            self.assertTrue(complete.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(events, ['respond', 'cleanup', 'deliver'])
        self.assertIn('The fixture cleanup failed.', deliveries[0].message)

    def test_review_does_not_close_the_feature_log_when_verdict_preparation_fails(self) -> None:
        case = self.review_fixture(changes=1, feature_project=True)
        key = 'page-owner/C1'
        self.propose_feature(key)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        before = case.fixture.review_list.read_bytes()
        proposal = case.fixture.proposal(key)
        claim = change_routing.delivery_path(case.root, case.fixture.review_list, 'C1')
        with patch.object(self.server, 'review_cache', cache), patch.object(
                self.server, 'delivery_status', case.status):
            for operation in ('intent', 'claim', 'list'):
                with self.subTest(operation=operation):
                    targets = {'intent': (change_review.PendingVerdictCleanup, 'save'),
                               'claim': (case.status, 'begin'),
                               'list': (change_review, 'prepared_replacement')}
                    target, method = targets[operation]
                    with patch.object(target, method, side_effect=PermissionError('The fixture write failed.')):
                        status, body = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), key, 'works'))
                    self.assertEqual(case.fixture.proposal(key), proposal)
                    self.assertFalse((feature_log.vault_dir() / 'feature-log/claude/numbered moves.md').exists())
                    self.assertFalse(claim.exists())
                    self.assertEqual(case.status.request_attempts, {})
                    self.assertEqual(list(case.root.glob('.review-link-scratch-*')), [])
                    self.assertEqual(case.fixture.review_list.read_bytes(), before)
                    self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)
                    self.assertIn(status, (400, 503), body)
                    self.assertIn(b'could not be saved', body)

    def test_review_can_return_a_change_after_its_verdict_replace_fails(self) -> None:
        case = self.review_fixture(changes=1, feature_project=True)
        _ = fixture_member('producer', name='morty')
        key = 'page-owner/C1'
        self.propose_feature(key)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        listing = case.fixture.review_list
        original = case.fixture.proposal(key)
        replace_file = os.replace

        def refuse(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
            if target == listing:
                raise PermissionError('The fixture verdict replace failed.')
            replace_file(source, target)

        with patch.object(self.server, 'review_cache', cache), patch.object(self.server, 'delivery_status', case.status):
            with patch.object(os, 'replace', refuse):
                status, body = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), key, 'works'))
            self.assertIn(status, (400, 503), body)
            self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)
            self.assertEqual(case.fixture.proposal(key), original)
            status, body = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), key, 'not works'))
            self.assertEqual(status, 200, body)
            self.assertTrue(case.fixture.delivery_done.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(case.fixture.proposal(key)['status'], 'dropped')

    def test_standalone_change_links_file_the_same_list_reports(self) -> None:
        case = self.review_fixture(changes=3)
        keeper = fixture_member('producer', name='morty')
        url = change_page.publish(case.fixture.production, case.fixture.review_list, ['C1', 'C2', 'C3'])
        path = urlsplit(url).path
        page = change_page.page_at(case.root, path)
        with (patch.object(self.server, 'root', case.root),
              patch.object(self.server, 'delivery_status', case.status)):
            for row, outcome, kind in (('C1', 'not works', the_list.ReportKind.CHANGE),
                                       ('C2', 'feedback', the_list.ReportKind.CHANGE),
                                       ('C3', 'validate', the_list.ReportKind.VALIDATION)):
                with self.subTest(outcome=outcome):
                    words = f'Check the result of {row}.'
                    form = urlencode({'row': row, 'token': page.token, 'outcome': outcome, 'feedback': words})
                    case.fixture.delivery_done.clear()
                    status, body = self.post(path, form)
                    self.assertEqual(status, 303, body)
                    self.assertTrue(case.fixture.delivery_done.wait(TEST_HANG_GUARD_SECS))
                    key = f'page-owner/{row}'
                    report = next(entry.report for entry in the_list.records(keeper.id) if key in entry.reviews)
                    validation_log = (review_items.ValidationLogStart(1) if outcome == 'validate'
                                      else review_items.LegacyValidationLog.MOVE_MARKER)
                    self.assertEqual(report, the_list.ListReport(kind, key, words, validation_log=validation_log))
            self.assertNotIn(b'name="outcome" value="feedback"', self.request(path).body)
        moved = review_items.read(case.root, kinds=(review_items.ReviewType.CHANGE,))
        self.assertEqual(len(moved), 3)
        self.assertTrue(all(review_items.on_list(item) for item in moved))

    def test_review_recovery_retries_feature_closeout_after_the_verdict(self) -> None:
        case = self.review_fixture(changes=1, feature_project=True)
        key = 'page-owner/C1'
        self.propose_feature(key)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)

        land = feature_log.land_review

        def fail_closeout(review: str, if_proposed: bool = False, *, check_only: bool = False) -> list[str]:
            if check_only:
                return land(review, if_proposed, check_only=True)
            self.assertNotIn(key, cache.get().records)
            raise PermissionError('The fixture closeout failed.')

        with patch.object(feature_log, 'land_review', side_effect=fail_closeout) as closeout:
            saved = cache.save(case.card_body(cache.get(), key, 'works'), case.status)
            assert isinstance(saved.delivery, (change_page.MessageDelivery, change_page.NoMessageDelivery))
            _ = change_page.finish_verdict_cleanup(saved.delivery, case.status)
            self.assertEqual(closeout.call_count, 2)
        self.assertNotIn(key, cache.get().records)
        self.assertEqual(case.fixture.proposal(key)['status'], 'open')
        with patch.object(change_page, 'send_to_staff'):
            change_page.recover_pending(change_page.DeliveryStatus(case.root))
        self.assertEqual(case.fixture.proposal(key)['status'], 'landed')

    def test_review_recovery_preserves_the_original_reply_id_after_interruption(self) -> None:
        case = self.review_fixture(changes=1)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        key = 'page-owner/C1'
        with patch.object(change_review, 'prepared_replacement', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                _ = cache.save(case.card_body(cache.get(), key, 'works'), case.status)
        page = change_page.ReviewPage(case.fixture.review_list, case.fixture.production, ('C1',), '')
        intent = change_review.PendingVerdictCleanup.for_row(case.root, page.review_list, 'C1')
        self.assertTrue(intent.intent.exists())
        # Recreate a legacy record with an interrupted verdict and an open question.
        asked = case.status.ask(page, 'C1', 'What changed?')
        assert isinstance(asked, change_page.QuestionDelivery)
        self.assertIsInstance(case.status.slots(page, 'C1').verdict, change_page.DeliveryIntent)
        recovered = change_page.DeliveryStatus(case.root)
        with patch.object(change_page, 'send_to_staff'):
            change_page.recover_pending(recovered)
        self.assertFalse(intent.intent.exists())
        slots = recovered.slots(page, 'C1')
        self.assertIsInstance(slots.verdict, change_page.NoDelivery)
        question = slots.question
        self.assertIsInstance(question, change_page.OpenQuestion)
        assert isinstance(question, change_page.OpenQuestion)
        self.assertEqual(question.question_id, asked.question_id)
        self.assertTrue(change_page.answer_item(key, 'The layout changed.', asked.question_id, recovered))

    def test_review_reports_whether_each_action_saved_words(self) -> None:
        case = self.review_fixture(changes=2)
        report = case.investigation()
        investigation_key = f'investigation/{report.owner}/{report.id}'
        question = case.question()
        change = 'page-owner/C2'
        delivery, _ = review_page.submit(case.root, case.body(change, 'question', 'Did the check pass?'), case.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        pending = case.status.slots(delivery.page, delivery.row).question
        assert isinstance(pending, change_page.OpenQuestion)
        self.assertTrue(change_page.answer_item(change, 'The check passed.', pending.question_id, case.status))
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_page, 'deliver')):
            for key, action, words, expected in (
                (investigation_key, 'read', 'I checked the repair.', True),
                (question, 'answer', 'marked read', True),
                (change, 'read', 'These words are still a draft.', False),
            ):
                with self.subTest(key=key, action=action):
                    form = case.card_body(cache.get(), key, action, words)
                    status, body = self.post(review_page.PAGE_PATH, form)
                    self.assertEqual(status, 200, body)
                    result = cast(dict[str, object], json.loads(body))
                    self.assertEqual(result['answer'], 'marked read')
                    self.assertIs(result.get('words_saved'), expected)
            form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'The saved verdict.')
            with patch.object(cache, 'publish_record', side_effect=OSError('Publication failed.')):
                status, body = self.post(review_page.PAGE_PATH, form)
            self.assertEqual(status, 200, body)
            result = cast(dict[str, object], json.loads(body))
            self.assertIs(result['detail_unavailable'], True)
            self.assertIs(result.get('words_saved'), True)
        saved = investigation.load(report.owner, report.id)
        self.assertEqual(saved.log[-1].words, 'Marked read: I checked the repair.')
        item = cache.get().records[change]
        self.assertFalse(item.unread_answer)
        self.assertNotIn('These words are still a draft.', [event.words for event in item.log])

    def review_save_bug_fixture(self) -> tuple[staff.StaffRow, test_review_page.ReviewPageTests, review_page.ReviewSnapshotCache]:
        case = self.review_fixture(changes=2)
        morty = fixture_member('producer', name='morty')
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        _ = self.enterContext(patch.object(self.server, 'review_cache', cache))
        _ = self.enterContext(patch.object(self.server, 'delivery_status', case.status))
        return morty, case, cache

    def review_save_report(self, form: str, attempt: str, reason: str) -> tuple[int, dict[str, object]]:
        fields = review_page.review_fields(form)
        report = urlencode({**{field: fields[field][0] for field in ('row', 'token', 'feedback')},
                            'reason': reason, 'failure_attempt': attempt})
        status, body = self.post(review_page.SAVE_FAILURE_PATH, report, origin=f'http://127.0.0.1:{self.port}')
        return status, cast(dict[str, object], json.loads(body))

    @staticmethod
    def review_bug_link(bug: investigation.Investigation) -> serve.FiledReviewSaveBug:
        key = review_items.investigation_record_key(bug)
        item, = (row for row in the_list.records(bug.owner) if key in row.reviews)
        return {'label': f'Bug {item.number}',
                'href': studio_page.PAGE_PATH + list_page.item_link(bug.owner, item.number, only_item=True)}

    def test_review_refusal_arrives_while_the_bug_store_is_locked(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        key, words = 'page-owner/C1', 'Keep the stale verdict words.'
        form = case.card_body(cache.get(), key, 'works', words)
        form = re.sub(r'revision=[^&]+', 'revision=stale', form)
        attempt = secrets.token_hex(16)
        with contextlib.closing(HTTPConnection('127.0.0.1', self.port, timeout=3)) as connection:
            try:
                with investigation.recipient_locks(morty.id):
                    connection.request('POST', review_page.PAGE_PATH, form, {
                        'Content-Type': 'application/x-www-form-urlencoded', review_page.SAVE_ATTEMPT_HEADER: attempt})
                    reply = connection.getresponse()
                    self.assertEqual((reply.status, json.loads(reply.read())),
                                     (409, {'reason': review_page.REVIEW_REVISION_CHANGED, 'failure_attempt': attempt}))
                    self.assertEqual(investigation.records(morty.id), [])
            finally:
                self.assertTrue(self.review_posts.wait_until_none_run())
        bug, = investigation.records(morty.id)
        status, report = self.review_save_report(form, attempt, review_page.REVIEW_REVISION_CHANGED)
        self.assertEqual((status, report['bug']), (200, self.review_bug_link(bug)))
        self.assertEqual(investigation.records(morty.id), [bug])

    def test_a_refused_review_save_files_a_bug_for_morty(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = the_list.add(morty.id, 'An unrelated item', owner=morty.id, source='nate', changes={}, number=555)
        key = 'page-owner/C1'
        words = 'Keep the title.\nMove the button.'
        form = case.card_body(cache.get(), key, 'works', words)
        attempt, reason = secrets.token_hex(16), review_page.REVIEW_REVISION_CHANGED
        status, body = self.post(review_page.PAGE_PATH, re.sub(r'revision=[^&]+', 'revision=stale', form),
                                 headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
        self.assertEqual((status, json.loads(body)), (409, {'reason': reason, 'failure_attempt': attempt}))
        bug, = investigation.records(morty.id)
        status, result = self.review_save_report(form, attempt, reason)
        self.assertEqual(status, 200)
        self.assertEqual((bug.kind, bug.owner, bug.state),
                         (investigation.InvestigationKind.BUG, morty.id, investigation.InvestigationState.OPEN))
        link = cast(serve.FiledReviewSaveBug, result['bug'])
        target = urlsplit(link['href'])
        self.assertEqual((link['label'], target.path), ('Bug 556', studio_page.PAGE_PATH))
        list_key = f'{morty.id}/L556'
        self.assertEqual(parse_qs(target.fragment), {'item': [list_key], 'key': [list_key]})
        self.assertNotEqual(bug.id, 'I556')
        item = the_list.load(morty.id, 'L556')
        self.assertEqual((item.title, item.owner, item.producer, item.reviews),
                         (bug.title, morty.id, morty.id, (review_items.investigation_record_key(bug),)))
        self.assertEqual(item.latest_status, bug.question)
        listing = self.request(target.path)
        self.assertEqual(listing.status, 200)
        self.assertIn(b'aria-label="Show item 556"', listing.body)
        self.assertIn(f'Page: {review_page.PAGE_PATH}\n', bug.question)
        self.assertIn(f'Card: {key} · Numbered moves\n', bug.question)
        self.assertIn(f'Refusal: "{result["reason"]}"\n', bug.question)
        self.assertTrue(bug.question.endswith(words))

    def test_review_save_report_completes_the_list_row_after_a_failed_write(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep these words.')
        attempt, reason = secrets.token_hex(16), 'The connection dropped.'
        with patch.object(the_list, 'add_review_item', side_effect=OSError('The List is unavailable.')):
            self.assertEqual(self.review_save_report(form, attempt, reason),
                             (200, {'outcome': 'missing', 'reason': reason}))
        bug, = investigation.records(morty.id)
        self.assertEqual(the_list.records(morty.id), [])
        status, report = self.review_save_report(form, attempt, reason)
        self.assertEqual((status, report['bug']), (200, self.review_bug_link(bug)))
        self.assertEqual(self.review_save_report(form, attempt, reason), (status, report))
        self.assertEqual(investigation.records(morty.id), [bug])

    def test_repeated_review_save_refusals_append_one_line_per_attempt(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        first = case.card_body(cache.get(), 'page-owner/C1', 'works', 'First words.')
        second = case.card_body(cache.get(), 'page-owner/C2', 'works', 'Second words.\nKeep this line.')
        first_attempt, attempt = secrets.token_hex(16), secrets.token_hex(16)
        with patch.object(cache, 'save', side_effect=review_items.ReviewRecordChanged('The card changed.')):
            first_status, first_reply = self.post(review_page.PAGE_PATH, first,
                                                 headers={review_page.SAVE_ATTEMPT_HEADER: first_attempt})
            replies = [self.post(review_page.PAGE_PATH, second, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
                       for _ in range(2)]
        bug, = investigation.records(morty.id)
        for (status, reply), failed_attempt in zip([(first_status, first_reply), *replies],
                                                   (first_attempt, attempt, attempt), strict=True):
            self.assertEqual((status, json.loads(reply)),
                             (409, {'reason': 'The card changed.', 'failure_attempt': failed_attempt}))
        status, report = self.review_save_report(second, attempt, 'The card changed.')
        self.assertEqual((status, report['bug']), (200, self.review_bug_link(bug)))
        self.assertEqual(investigation.records(morty.id), [bug])
        self.assertEqual(len(bug.log), 2)
        self.assertIn('page-owner/C2', bug.log[-1].words)
        self.assertIn(r'Second words.\nKeep this line.', bug.log[-1].words)
        self.assertNotIn('\n', bug.log[-1].words)

    def test_repeated_review_save_refusal_replaces_a_closed_list_bug(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        first = case.card_body(cache.get(), 'page-owner/C1', 'works', 'First words.')
        second = case.card_body(cache.get(), 'page-owner/C2', 'works', 'Second words.')
        third = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Third words.')
        first_attempt, second_attempt, third_attempt = (secrets.token_hex(16) for _ in range(3))
        reason = 'The card changed.'

        def refuse(form: str, attempt: str) -> tuple[int, dict[str, object]]:
            with patch.object(cache, 'save', side_effect=review_items.ReviewRecordChanged(reason)):
                status, body = self.post(review_page.PAGE_PATH, form,
                                         headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
            self.assertEqual((status, json.loads(body)), (409, {'reason': reason, 'failure_attempt': attempt}))
            return self.review_save_report(form, attempt, reason)

        status, first_report = refuse(first, first_attempt)
        original, = investigation.records(morty.id)
        item, = the_list.records(morty.id)
        self.assertEqual((status, first_report['bug']), (200, self.review_bug_link(original)))
        _ = the_list.close(morty.id, item.id, 'Removed by nate on the List page.', source=the_list.PAGE_SOURCE)
        self.assertEqual(investigation.load(morty.id, original.id).state, investigation.InvestigationState.OPEN)

        status, second_report = refuse(second, second_attempt)
        self.assertNotEqual(second_report['bug'], first_report['bug'])
        old, replacement = investigation.records(morty.id)
        self.assertEqual(old, original)
        self.assertTrue(replacement.question.endswith('Second words.'))
        new_row, = the_list.records(morty.id)
        self.assertGreater(new_row.number, item.number)
        self.assertEqual((status, second_report['bug']), (200, self.review_bug_link(replacement)))
        self.assertEqual(self.review_save_report(second, second_attempt, reason), (status, second_report))
        self.assertEqual(self.review_save_report(first, first_attempt, reason),
                         (200, {'outcome': 'refused', 'reason': reason}))

        status, third_report = refuse(third, third_attempt)
        old, repeated = investigation.records(morty.id)
        self.assertEqual(old, original)
        self.assertEqual((status, third_report), (200, second_report))
        self.assertEqual(repeated.id, replacement.id)
        self.assertIn(f'Save {third_attempt}:', repeated.log[-1].words)

    def test_a_different_review_save_refusal_files_a_separate_bug(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Check the answer.')
        attempts = (secrets.token_hex(16), secrets.token_hex(16))
        with patch.object(cache, 'save', side_effect=(ValueError('First refusal.'), ValueError('Second refusal.'))):
            replies = [self.post(review_page.PAGE_PATH, form, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
                       for attempt in attempts]
        bugs = investigation.records(morty.id)
        self.assertEqual(len(bugs), 2)
        for (status, reply), bug, reason, attempt in zip(replies, bugs, ('First refusal.', 'Second refusal.'),
                                                        attempts, strict=True):
            self.assertEqual((status, json.loads(reply)), (400, {'reason': reason, 'failure_attempt': attempt}))
            self.assertIn(f'Refusal: "{reason}"', bug.question)

    def test_review_save_refusal_survives_a_failed_bug_write(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep these words.')
        attempt, reason = secrets.token_hex(16), 'Review refused the save.'
        with (patch.object(cache, 'save', side_effect=ValueError(reason)),
              patch.object(review_submissions, 'submit', side_effect=OSError('The Bug store is unavailable.'))):
            status, reply = self.post(review_page.PAGE_PATH, form, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
            self.assertEqual((status, json.loads(reply)), (400, {'reason': reason, 'failure_attempt': attempt}))
            self.assertEqual(self.review_save_report(form, attempt, reason), (200, {'outcome': 'refused', 'reason': reason}))
        self.assertEqual(investigation.records(morty.id), [])

    def test_review_save_report_recovers_the_bug_after_a_lost_refusal_reply(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        key = 'page-owner/C1'
        form = case.card_body(cache.get(), key, 'works', 'Keep my words.')
        attempt = secrets.token_hex(16)
        with patch.object(cache, 'save', side_effect=OSError('The disk could not write.')):
            status, reply = self.post(review_page.PAGE_PATH, form, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
        self.assertEqual((status, json.loads(reply)),
                         (503, {'reason': 'The answer could not be saved.', 'failure_attempt': attempt}))
        bug, = investigation.records(morty.id)
        status, report = self.review_save_report(form, attempt, 'The connection dropped.')
        self.assertEqual((status, report['bug']), (200, self.review_bug_link(bug)))
        self.assertEqual(investigation.records(morty.id), [bug])
        status, report = self.review_save_report(form, secrets.token_hex(16), 'The connection dropped.')
        self.assertEqual(status, 200)
        original, lost = investigation.records(morty.id)
        self.assertEqual(original.id, bug.id)
        self.assertEqual(report['bug'], self.review_bug_link(lost))
        self.assertIn('The connection dropped.', lost.question)

    def test_held_review_save_refusal_recovers_the_bug_after_a_lost_result(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=1\n')
        key, words = 'page-owner/C1', 'Keep my held words.'
        form = case.card_body(cache.get(), key, 'works', words)
        form = re.sub(r'revision=[^&]+', 'revision=stale', form)
        attempt = secrets.token_hex(16)
        marked = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                  review_page.SAVE_ATTEMPT_HEADER: attempt}
        with patch.object(send_hold, 'RELEASE_GRACE_SECONDS', 0.0):
            status, hold, fields = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=marked)
            self.assertEqual((status, hold), (202, 'held'))
            self.assertEqual(investigation.records(morty.id), [])
            status, hold, reply = self.held_http('GET', f"{send_hold.HOLD_PATH}/{fields['hold']}")
        self.assertEqual((status, hold), (409, ''))
        self.assertEqual(reply, {'reason': review_page.REVIEW_REVISION_CHANGED, 'failure_attempt': attempt})
        self.assertTrue(self.review_posts.wait_until_none_run())
        bug, = investigation.records(morty.id)
        with patch.object(self.server.send_holds, 'result', return_value=send_hold.HoldState.MISSING):
            status, hold, expired = self.held_http('GET', f"{send_hold.HOLD_PATH}/{fields['hold']}")
        self.assertEqual((status, hold, expired), (404, '', {
            'reason': 'This send was undone or its result expired.', 'hold_state': 'missing'}))
        status, report = self.review_save_report(form, attempt, cast(str, expired['reason']))
        self.assertEqual((status, report['bug']), (200, self.review_bug_link(bug)))
        self.assertEqual(investigation.records(morty.id), [bug])

    def test_lost_review_replies_wait_for_their_own_outcomes(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        first = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep the first words.')
        second = case.card_body(cache.get(), 'page-owner/C2', 'works', 'Keep the second words.')
        first_attempt, second_attempt = secrets.token_hex(16), secrets.token_hex(16)
        lost = 'The connection dropped.'
        entered = {first: threading.Event(), second: threading.Event()}
        release = {first: threading.Event(), second: threading.Event()}

        def refuse(body: str, _status: change_page.DeliveryStatus) -> review_page.ReviewSave:
            entered[body].set()
            self.assertTrue(release[body].wait(TEST_HANG_GUARD_SECS))
            raise review_items.ReviewRecordChanged(
                'The first card changed.' if body == first else 'The second card changed.')

        with patch.object(cache, 'save', side_effect=refuse), ThreadPoolExecutor(max_workers=2) as worker:
            requests = [worker.submit(self.post, review_page.PAGE_PATH, form,
                                      headers={review_page.SAVE_ATTEMPT_HEADER: attempt}, wait_for_delivery=False)
                        for form, attempt in ((first, first_attempt), (second, second_attempt))]
            try:
                for form, attempt in ((first, first_attempt), (second, second_attempt)):
                    self.assertTrue(entered[form].wait(TEST_HANG_GUARD_SECS))
                    self.assertEqual(self.review_save_report(form, attempt, lost), (202, {'outcome': 'pending'}))
                    reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
                    self.assertIs(reopened.outcome(attempt, self.server.delivery_status), serve.ReviewSaveAttemptState.PENDING)
                self.assertEqual(investigation.records(morty.id), [])
                release[first].set()
                self.assertEqual(requests[0].result(TEST_HANG_GUARD_SECS)[0], 409)
                status, report = self.review_save_report(first, first_attempt, lost)
                bug, = investigation.records(morty.id)
                self.assertEqual((status, report), (200, {
                    'outcome': 'refused', 'reason': 'The first card changed.', 'bug': self.review_bug_link(bug)}))
                self.assertEqual(self.review_save_report(second, second_attempt, lost), (202, {'outcome': 'pending'}))
                self.assertEqual(investigation.records(morty.id), [bug])
            finally:
                for ready in release.values():
                    ready.set()
            self.assertEqual(requests[1].result(TEST_HANG_GUARD_SECS)[0], 409)
            self.assertTrue(self.review_posts.wait_until_none_run())
        first_bug, second_bug = investigation.records(morty.id)
        self.assertIn('Refusal: "The first card changed."', first_bug.question)
        self.assertIn('Refusal: "The second card changed."', second_bug.question)

    def test_lost_review_reply_uses_the_existing_refusal_bug(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        first = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep these words.')
        second = case.card_body(cache.get(), 'page-owner/C2', 'works', 'Keep the other words.')
        attempt, existing_attempt = secrets.token_hex(16), secrets.token_hex(16)
        entered, release = threading.Event(), threading.Event()
        lost, refused = 'The connection dropped.', 'The card changed.'

        def refuse(body: str, _status: change_page.DeliveryStatus) -> review_page.ReviewSave:
            if body == first:
                entered.set()
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            raise review_items.ReviewRecordChanged(refused)

        with patch.object(cache, 'save', side_effect=refuse), ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(self.post, review_page.PAGE_PATH, first,
                                    headers={review_page.SAVE_ATTEMPT_HEADER: attempt}, wait_for_delivery=False)
            try:
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(self.review_save_report(first, attempt, lost), (202, {'outcome': 'pending'}))
                status, _ = self.post(review_page.PAGE_PATH, second,
                                      headers={review_page.SAVE_ATTEMPT_HEADER: existing_attempt}, wait_for_delivery=False)
                self.assertEqual(status, 409)
                self.assertEqual(self.review_save_report(second, existing_attempt, refused)[0], 200)
                existing, = investigation.records(morty.id)
            finally:
                release.set()
            self.assertEqual(pending.result(TEST_HANG_GUARD_SECS)[0], 409)
            self.assertTrue(self.review_posts.wait_until_none_run())
        status, report = self.review_save_report(first, attempt, lost)
        self.assertEqual((status, report), (200, {
            'outcome': 'refused', 'reason': refused, 'bug': self.review_bug_link(existing)}))
        bug, = investigation.records(morty.id)
        self.assertEqual(bug.question, existing.question)
        self.assertIn('Keep these words.', bug.log[-1].words)
        self.assertEqual(len(bug.log), 2)

    def test_review_hold_size_refusal_reports_the_full_words(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=1\n')
        words = 'Keep these words.\n' * 128
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', words)
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        reason = 'The send is empty or too large.'
        with patch.object(serve, 'HELD_SEND_LIMIT', len(form.encode()) - 1):
            status, hold, refusal = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
            self.assertEqual((status, hold, refusal['reason']), (400, '', reason))
            status, report = self.review_save_report(form, cast(str, refusal.get('failure_attempt', attempt)), reason)
        self.assertEqual(status, 200)
        self.assertEqual(refusal['failure_attempt'], attempt)
        bug, = investigation.records(morty.id)
        self.assertEqual(report['bug'], self.review_bug_link(bug))
        self.assertIn(reason, bug.question)
        self.assertTrue(bug.question.endswith(words))

    def test_lost_review_reply_without_a_receipt_files_the_connection_bug(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        words = 'Keep the words from the request that did not arrive.'
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', words)
        lost = 'The connection dropped.'
        attempt = secrets.token_hex(16)
        status, report = self.review_save_report(form, attempt, lost)
        bug, = investigation.records(morty.id)
        self.assertEqual((status, report), (200, {'outcome': 'missing', 'reason': lost, 'bug': self.review_bug_link(bug)}))
        self.assertIn(f'Refusal: "{lost}"', bug.question)
        self.assertTrue(bug.question.endswith(words))
        with patch.object(cache, 'save') as save:
            status, _ = self.post(review_page.PAGE_PATH, form, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
        self.assertEqual(status, 404)
        save.assert_not_called()
        status, repeated = self.review_save_report(form, secrets.token_hex(16), lost)
        self.assertEqual((status, repeated), (200, report))
        grouped, = investigation.records(morty.id)
        self.assertEqual(grouped.question, bug.question)
        self.assertEqual(len(grouped.log), 2)

    def test_lost_review_reply_after_a_save_files_no_bug(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep the saved verdict words.')
        attempt = secrets.token_hex(16)
        status, _ = self.post(review_page.PAGE_PATH, form, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
        self.assertEqual(status, 200)
        folder = self.server.review_attempts.folder
        _ = serve.sweep_snapshots(self.root, time.time() + 30 * 86400)
        reopened = serve.ReviewSaveAttempts(folder)
        with patch.object(self.server, 'review_attempts', reopened):
            self.assertEqual(self.review_save_report(form, attempt, 'The connection dropped.'),
                             (200, {'outcome': 'saved', 'words_saved': True}))
        self.assertEqual(investigation.records(morty.id), [])

    def test_lost_review_mark_read_reply_confirms_the_action_without_the_words(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        key = case.change_with_unread_answer()
        words = 'Keep these unsent words.'
        snapshot, _ = cache.publish_record(cache.get(), key)
        form = case.card_body(snapshot, key, 'read', words)
        attempt = secrets.token_hex(16)
        status, _ = self.post(review_page.PAGE_PATH, form, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
        self.assertEqual(status, 200)
        item = cache.get().records[key]
        self.assertFalse(item.unread_answer)
        self.assertNotIn(words, [event.words for event in item.log])
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        with patch.object(self.server, 'review_attempts', reopened):
            self.assertEqual(self.review_save_report(form, attempt, 'The connection dropped.'),
                             (200, {'outcome': 'saved', 'words_saved': False}))
        self.assertEqual(investigation.records(morty.id), [])

    def test_review_refuses_to_save_when_the_pending_receipt_cannot_persist(self) -> None:
        _, case, cache = self.review_save_bug_fixture()
        key = 'page-owner/C1'
        form = case.card_body(cache.get(), key, 'works', 'Keep these verdict words.')
        attempt = secrets.token_hex(16)
        attempts = self.server.review_attempts
        write_atomic = atomic_file.write_text_atomic

        def fail_receipt(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if attempts.folder in path.parents:
                raise OSError('The receipt folder cannot be written.')
            write_atomic(path, text, new_file_mode=new_file_mode)

        with (patch.object(atomic_file, 'write_text_atomic', side_effect=fail_receipt),
              patch.object(cache, 'save', wraps=cache.save) as save):
            status, _ = self.post(review_page.PAGE_PATH, form, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
        reopened = serve.ReviewSaveAttempts(attempts.folder)
        with patch.object(self.server, 'review_attempts', reopened):
            _, report = self.review_save_report(form, attempt, 'The connection dropped.')
        self.assertEqual(status, 503)
        save.assert_not_called()
        self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)
        self.assertEqual(report['outcome'], 'missing')

    def test_review_restart_keeps_a_pending_receipt_when_completion_cannot_persist(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        key = 'page-owner/C1'
        form = case.card_body(cache.get(), key, 'works', 'Keep these saved words.')
        attempt = secrets.token_hex(16)
        attempts = self.server.review_attempts
        write_atomic = atomic_file.write_text_atomic

        def fail_completion(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if attempts.folder in path.parents and json.loads(text) != 'pending':
                raise OSError('The completed receipt cannot be written.')
            write_atomic(path, text, new_file_mode=new_file_mode)

        with patch.object(atomic_file, 'write_text_atomic', side_effect=fail_completion):
            status, _ = self.post(review_page.PAGE_PATH, form, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
        self.assertEqual(status, 200)
        self.assertNotIn(key, cache.get().records)
        reopened = serve.ReviewSaveAttempts(attempts.folder)
        with patch.object(self.server, 'review_attempts', reopened):
            self.assertEqual(self.review_save_report(form, attempt, 'The connection dropped.'),
                             (202, {'outcome': 'pending'}))
        self.assertEqual(investigation.records(morty.id), [])

    def test_lost_held_review_reply_uses_the_saved_outcome_after_expiry(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep the held verdict words.')
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        status, hold, body = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual((status, hold), (202, 'held'))
        hold_id = cast(str, body['hold'])
        reason = 'The connection dropped.'
        self.assertEqual(self.review_save_report(form, attempt, reason), (202, {'outcome': 'pending'}))
        self.assertTrue(self.server.send_holds.send_now(hold_id))
        self.assertEqual(self.held_http('GET', f'{send_hold.HOLD_PATH}/{hold_id}')[0], 200)
        with patch.object(self.server.send_holds, 'result', return_value=send_hold.HoldState.MISSING):
            self.assertEqual(self.review_save_report(form, attempt, reason),
                             (200, {'outcome': 'saved', 'words_saved': True, 'hold': hold_id}))
        self.assertEqual(investigation.records(morty.id), [])

    def test_accepted_review_hold_survives_a_lost_reply_and_receipt_write_failure(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep the held verdict.')
        attempt = secrets.token_hex(16)
        hold_id = send_hold.new_hold_id()
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   send_hold.REQUEST_HEADER: hold_id, review_page.SAVE_ATTEMPT_HEADER: attempt}
        folder = self.server.review_attempts.folder
        hold_folder = self.server.store_folder / send_hold.HOLD_FOLDER
        hold_file = hold_folder / f'{hold_id}.json'
        write_atomic = atomic_file.write_text_atomic
        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        respond = handler.json_response

        def fail_after_hold(path: Path, words: str, *, new_file_mode: int | None = None) -> None:
            if folder in path.parents and hold_file.exists():
                raise OSError('The attempt receipt cannot be written after the hold.')
            write_atomic(path, words, new_file_mode=new_file_mode)

        def lose_admission(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object], *,
                           hold: send_hold.HoldHeader | None = None) -> None:
            if active.path == review_page.PAGE_PATH and status == 202:
                active.close_connection = True
            else:
                respond(active, status, fields, hold=hold)

        with (patch.object(atomic_file, 'write_text_atomic', side_effect=fail_after_hold),
              patch.object(handler, 'json_response', lose_admission)):
            with self.assertRaises(RemoteDisconnected):
                _ = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertTrue(hold_file.is_file())
        self.assertTrue(self.server.send_holds.stop_if_idle())
        restarted = send_hold.Holds(hold_folder, send_hold.replay_to('127.0.0.1', self.port))
        self.addCleanup(restarted.stop_if_idle)
        with (patch.object(self.server, 'review_attempts', serve.ReviewSaveAttempts(folder)),
              patch.object(self.server, 'send_holds', restarted), patch.object(change_page, 'send_to_staff')):
            restarted.recover()
            self.assertEqual(self.review_save_report(form, attempt, 'The admission reply was lost.'),
                             (202, {'outcome': 'pending'}))
            self.assertTrue(restarted.send_now(hold_id))
            self.assertEqual(self.held_http('GET', f'{send_hold.HOLD_PATH}/{hold_id}')[0], 200)
        rows = {row['#']: row for row in change_review.review_rows(case.fixture.review_list)}
        self.assertEqual(rows['C1']['Verdict'], 'works: Keep the held verdict.')
        self.assertEqual(investigation.records(morty.id), [])

    def test_review_refuses_a_hold_when_its_id_cannot_persist(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep these verdict words.')
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        with (patch.object(self.server.review_attempts, '_persist_pending', side_effect=OSError('Receipt write failed.')),
              patch.object(self.server.send_holds, 'hold') as hold):
            status, marker, reply = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual((status, marker, reply), (503, 'refused', {
            'reason': 'The server could not record the hold.', 'failure_attempt': attempt}))
        hold.assert_not_called()
        self.assertEqual(self.hold_states(), [])
        _, report = self.review_save_report(form, attempt, 'The admission reply was lost.')
        bug, = investigation.records(morty.id)
        self.assertEqual((report['outcome'], report['bug']), ('refused', self.review_bug_link(bug)))

    def test_review_hold_release_write_failure_records_a_refusal_before_replay(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        key, attempt = 'page-owner/C1', secrets.token_hex(16)
        words = 'Keep the unsent verdict.'
        form = case.card_body(cache.get(), key, 'works', words)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        status, _, held = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual(status, 202)
        hold_id = cast(str, held['hold'])
        with (patch.object(self.server.send_holds, '_write', side_effect=OSError('Release write failed.')),
              patch.object(cache, 'save', wraps=cache.save) as save):
            self.assertTrue(self.server.send_holds.send_now(hold_id))
            status, _, reply = self.held_http('GET', f'{send_hold.HOLD_PATH}/{hold_id}')
            save.assert_not_called()
        self.assertEqual(status, 503)
        self.assertEqual(self.hold_states(), [])
        reason = 'The server could not release the hold.'
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        with patch.object(self.server, 'review_attempts', reopened):
            status, report = self.review_save_report(form, attempt, 'The held reply was lost.')
            self.assertEqual(status, 200)
            self.assertEqual(reply, {'reason': reason, 'failure_attempt': attempt})
            bug, = investigation.records(morty.id)
            self.assertEqual(report, {'outcome': 'refused', 'reason': reason, 'bug': self.review_bug_link(bug)})
            self.assertTrue(bug.question.endswith(words))
            self.assertEqual(self.review_save_report(form, attempt, 'The held reply was lost.'), (status, report))
        self.assertEqual(investigation.records(morty.id), [bug])
        self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)

    def test_review_records_a_refusal_when_the_replay_connection_cannot_open(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        key, attempt = 'page-owner/C1', secrets.token_hex(16)
        words = 'Keep the verdict after the connection refusal.'
        form = case.card_body(cache.get(), key, 'works', words)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        status, _, held = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual(status, 202)
        hold_id = cast(str, held['hold'])
        connect = HTTPConnection.connect

        def refuse_replay(connection: HTTPConnection) -> None:
            if connection.timeout == send_hold.REPLAY_TIMEOUT_SECONDS:
                raise ConnectionRefusedError('The replay connection was refused.')
            connect(connection)

        with patch.object(HTTPConnection, 'connect', refuse_replay):
            self.assertTrue(self.server.send_holds.send_now(hold_id))
            status, _, reply = self.held_http('GET', f'{send_hold.HOLD_PATH}/{hold_id}')
        self.assertEqual(status, 503)
        self.assertEqual(reply.get('failure_attempt'), attempt)
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        with patch.object(self.server, 'review_attempts', reopened):
            status, report = self.review_save_report(form, attempt, 'The held reply was lost.')
        self.assertEqual((status, report['outcome']), (200, 'refused'))
        bug, = investigation.records(morty.id)
        self.assertEqual(report['bug'], self.review_bug_link(bug))
        self.assertTrue(bug.question.endswith(words))
        self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)

    def test_read_only_hold_folder_records_the_refusal_and_blocks_recovery(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        key, attempt = 'page-owner/C1', secrets.token_hex(16)
        words = 'Keep the verdict when the hold is read-only.'
        form = case.card_body(cache.get(), key, 'works', words)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        status, _, held = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual(status, 202)
        hold_id = cast(str, held['hold'])
        folder = self.server.store_folder / send_hold.HOLD_FOLDER
        folder.chmod(0o500)
        try:
            self.assertTrue(self.server.send_holds.send_now(hold_id))
            result = self.server.send_holds.result(hold_id, wait=1)
            status, report = self.review_save_report(form, attempt, 'The held reply was lost.')
            self.assertEqual((status, report['outcome']), (200, 'refused'))
            self.assertEqual(self.hold_states(), ['pending'])
            with patch.object(send_hold, 'RESULT_KEEP_SECONDS', -1):
                self.server.send_holds.expire()
            self.assertEqual(self.server.send_holds.result(hold_id, wait=0), result)
        finally:
            folder.chmod(0o700)
        bug, = investigation.records(morty.id)
        self.assertEqual(report['bug'], self.review_bug_link(bug))
        self.assertTrue(bug.question.endswith(words))
        self.assertIsInstance(result, send_hold.HeldResponse)
        self.assertFalse(self.server.send_holds.send_now(hold_id))
        self.assertTrue(self.server.send_holds.stop_if_idle())
        restarted = send_hold.Holds(folder, send_hold.replay_to('127.0.0.1', self.port))
        self.addCleanup(restarted.stop_if_idle)
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        with (patch.object(self.server, 'send_holds', restarted),
              patch.object(self.server, 'review_attempts', reopened)):
            restarted.recover()
            self.assertFalse(restarted.send_now(hold_id))
            self.assertEqual(restarted.result(hold_id, wait=0), result)
            self.assertEqual(self.held_http('GET', f'{send_hold.HOLD_PATH}/{hold_id}'),
                             (503, '', {'reason': report['reason'], 'failure_attempt': attempt}))
            self.assertEqual(self.review_save_report(form, attempt, 'The held reply was lost.'), (status, report))
            with patch.object(send_hold, 'RESULT_KEEP_SECONDS', -1):
                restarted.expire()
            self.assertEqual(self.hold_states(), [])
            self.assertIs(restarted.result(hold_id, wait=0), send_hold.HoldState.MISSING)
        self.assertEqual(investigation.records(morty.id), [bug])
        self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)

    def test_review_records_an_unknown_outcome_when_replay_transmission_fails(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep the unconfirmed verdict.')
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        status, _, held = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual(status, 202)
        hold_id = cast(str, held['hold'])
        send = HTTPConnection.send

        def fail_replay_transmission(connection: HTTPConnection, data: bytes) -> None:
            if connection.timeout == send_hold.REPLAY_TIMEOUT_SECONDS:
                raise BrokenPipeError('Replay transmission stopped.')
            send(connection, data)

        with patch.object(HTTPConnection, 'send', fail_replay_transmission):
            self.assertTrue(self.server.send_holds.send_now(hold_id))
            status, _, reply = self.held_http('GET', f'{send_hold.HOLD_PATH}/{hold_id}')
        self.assertEqual((status, reply), (503, {'reason': send_hold.MAY_HAVE_LEFT}))
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        with patch.object(self.server, 'review_attempts', reopened):
            self.assertEqual(self.review_save_report(form, attempt, 'The held reply was lost.'),
                             (200, {'outcome': 'unknown'}))
        self.assertEqual(investigation.records(morty.id), [])

    def test_review_restart_recovers_an_interrupted_hold_replay_as_unknown(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        key, attempt = 'page-owner/C1', secrets.token_hex(16)
        hold_id = send_hold.new_hold_id()
        form = case.card_body(cache.get(), key, 'works', 'Keep the verdict after the server stops.')
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt, send_hold.REQUEST_HEADER: hold_id}
        status, _, held = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual(status, 202)
        self.assertEqual(held['hold'], hold_id)
        self.assertEqual(self.review_save_report(form, attempt, 'The held reply was lost.'),
                         (202, {'outcome': 'pending'}))
        self.assertTrue(self.server.send_holds.stop_if_idle())
        folder = self.server.store_folder / send_hold.HOLD_FOLDER
        guard = send_hold.released_file(send_hold.failed(send_hold.MAY_HAVE_LEFT))
        atomic_file.write_text_atomic(folder / f'{hold_id}.json', json.dumps(guard))
        attempts_folder = self.server.review_attempts.folder
        recovered_attempts = serve.ReviewSaveAttempts(attempts_folder)
        replay = Mock()
        restarted = send_hold.Holds(folder, replay, record_replay=recovered_attempts.record_hold_replay)
        self.addCleanup(restarted.stop_if_idle)
        restarted.recover()
        self.assertFalse(restarted.send_now(hold_id))
        self.assertEqual(restarted.result(hold_id, wait=0), send_hold.failed(send_hold.MAY_HAVE_LEFT))
        replay.assert_not_called()
        with patch.object(send_hold, 'RESULT_KEEP_SECONDS', -1):
            restarted.expire()
        self.assertIs(restarted.result(hold_id, wait=0), send_hold.HoldState.MISSING)
        with (patch.object(self.server, 'review_attempts', serve.ReviewSaveAttempts(attempts_folder)),
              patch.object(self.server, 'send_holds', restarted)):
            self.assertEqual(self.review_save_report(form, attempt, 'The held reply was lost.'),
                             (200, {'outcome': 'unknown'}))
            self.assertEqual(self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers),
                             (202, 'held', {'hold': hold_id, 'seconds': 0}))
            self.assertFalse(restarted.send_now(hold_id))
        self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)
        self.assertEqual(investigation.records(morty.id), [])

    def test_review_retries_a_refused_hold_with_a_new_id(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        key = 'page-owner/C1'
        form = case.card_body(cache.get(), key, 'works', 'Keep the unsent verdict.')
        attempt, hold_id = secrets.token_hex(16), send_hold.new_hold_id()
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   send_hold.REQUEST_HEADER: hold_id, review_page.SAVE_ATTEMPT_HEADER: attempt}
        with patch.object(self.server.send_holds, '_write', side_effect=OSError('Hold write failed.')) as write:
            status, marker, reply = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
            write.assert_called_once()
        self.assertEqual((status, marker, reply), (503, 'refused', {
            'reason': 'The server could not record the hold.', 'failure_attempt': attempt}))
        self.assertEqual(self.hold_states(), [])
        next_attempt, next_hold = secrets.token_hex(16), send_hold.new_hold_id()
        with patch.object(send_hold, 'write_text_atomic', wraps=atomic_file.write_text_atomic) as write:
            self.assertEqual(self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers),
                             (status, marker, reply))
            write.assert_not_called()
            headers[send_hold.REQUEST_HEADER] = next_hold
            headers[review_page.SAVE_ATTEMPT_HEADER] = next_attempt
            self.assertEqual(self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers),
                             (202, 'held', {'hold': next_hold, 'seconds': 30}))
            write.assert_called_once()
        with patch.object(change_page, 'send_to_staff'):
            self.assertTrue(self.server.send_holds.send_now(next_hold))
            self.assertEqual(self.held_http('GET', f'{send_hold.HOLD_PATH}/{next_hold}')[0], 200)
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(self.review_save_report(form, next_attempt, 'The held reply was lost.'),
                         (200, {'outcome': 'saved', 'words_saved': True, 'hold': next_hold}))
        _, report = self.review_save_report(form, attempt, 'The admission reply was lost.')
        bug, = investigation.records(morty.id)
        self.assertEqual(report['bug'], self.review_bug_link(bug))

    def test_review_undo_stays_confirmed_after_the_hold_expires(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        key, attempt = 'page-owner/C1', secrets.token_hex(16)
        form = case.card_body(cache.get(), key, 'works', 'Keep the unsent words.')
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        status, _, held = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual(status, 202)
        self.assertEqual(self.held_http('POST', f"{send_hold.HOLD_PATH}/{held['hold']}/undo")[0], 200)
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        with (patch.object(self.server, 'review_attempts', reopened),
              patch.object(self.server.send_holds, 'result', return_value=send_hold.HoldState.MISSING) as hold_result):
            self.assertEqual(self.review_save_report(form, attempt, 'The Undo reply was lost.'),
                             (200, {'outcome': 'undone'}))
            hold_result.assert_not_called()
        self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)
        self.assertEqual(investigation.records(morty.id), [])

    def answered_review_submission(self, case: test_review_page.ReviewPageTests, cache: review_page.ReviewSnapshotCache
                                   ) -> tuple[str, staff.StaffRow, review_page.ReviewSnapshot]:
        owner = fixture_member('producer', name='item-producer')
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = case.submission_request(kind, owner.id)
        with capture_sender('send_to_staff'):
            created = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(created.status, 200, created.body)
        sent = cast(dict[str, str], json.loads(created.body))
        key = sent['key']
        origin = review_items.submission_origin(cache.get().records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        reply_key = new_item_dialog.submission_key(kind, owner.id, sent['id'], request.request_id)
        self.assertTrue(change_page.answer_item(reply_key, 'Use the wide layout.', origin.reply_token, case.status))
        snapshot, _ = cache.publish_record(cache.get(), key)
        return key, owner, snapshot

    def test_direct_response_delivery_failure_files_the_bug_after_reply(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        key, _, snapshot = self.answered_review_submission(case, cache)
        words = 'Thank you for the answer.\nKeep this line.'
        form = case.card_body(snapshot, key, 'read', words)
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=0\n')
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: '1', review_page.SAVE_ATTEMPT_HEADER: attempt}
        with patch.object(change_page, 'send_to_staff', side_effect=OSError('The owner is offline.')):
            try:
                with investigation.recipient_locks(morty.id):
                    status, reply = self.post(review_page.PAGE_PATH, form, headers=headers, wait_for_delivery=False)
                    self.assertEqual(status, 200)
                    self.assertEqual(investigation.records(morty.id), [])
            finally:
                self.assertTrue(self.review_posts.wait_until_none_run())
        result = cast(dict[str, object], json.loads(reply))
        self.assertEqual(result['send_failure'], 'Delivery failed: The owner is offline.')
        self.assertIs(result['retry_delivery'], True)
        bug, = investigation.records(morty.id)
        self.assertTrue(bug.question.endswith(words))
        _, report = self.review_save_report(form, attempt, 'The reply was lost.')
        self.assertEqual(report['bug'], self.review_bug_link(bug))
        self.assertEqual(investigation.records(morty.id), [bug])

    def test_lost_held_response_reply_reports_the_delivery_failure_after_expiry(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        key, owner, snapshot = self.answered_review_submission(case, cache)
        form = case.card_body(snapshot, key, 'read', 'Thank you for the answer.')
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        status, hold, held = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual((status, hold), (202, 'held'))
        hold_id = cast(str, held['hold'])
        reports: list[tuple[int, dict[str, object]]] = []
        message_keys: set[object] = set()

        def fail_delivery(*_args: object, **_kwargs: object) -> None:
            message_keys.add(_kwargs.get('key'))
            if not reports:
                reports.append(self.review_save_report(form, attempt, 'The held reply was lost.'))
            raise OSError('The owner is offline.')

        with patch.object(change_page, 'send_to_staff', side_effect=fail_delivery):
            try:
                with investigation.recipient_locks(morty.id):
                    self.assertTrue(self.server.send_holds.send_now(hold_id))
                    status, _, reply = self.held_http('GET', f'{send_hold.HOLD_PATH}/{hold_id}')
                    self.assertEqual(investigation.records(morty.id), [])
            finally:
                self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(status, 200)
        self.assertEqual(reports, [(202, {'outcome': 'pending'})])
        self.assertEqual(reply['hold'], hold_id)
        self.assertIs(reply['words_saved'], True)
        self.assertEqual(reply['send_failure'], 'Delivery failed: The owner is offline.')
        bug, = investigation.records(morty.id)
        self.assertIn('Thank you for the answer.', bug.question)
        self.assertIn('Delivery failed: The owner is offline.', bug.question)
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        with (patch.object(self.server, 'review_attempts', reopened),
              patch.object(self.server.send_holds, 'result', return_value=send_hold.HoldState.MISSING)):
            self.assertEqual(self.review_save_report(form, attempt, 'The held reply was lost.'),
                             (200, {'outcome': 'saved', 'words_saved': True, 'hold': hold_id,
                                    'send_failure': reply['send_failure'], 'retry_delivery': True,
                                    'bug': self.review_bug_link(bug)}))
            self.assertNotIn(key, cache.get().records)
            fields = review_page.review_fields(form)
            retry = urlencode({'row': key, 'token': fields['token'][0], 'failure_attempt': attempt})
            origin_url = f'http://127.0.0.1:{self.port}'
            native_path = review_items.source_path(snapshot.records[key])
            closed_response = native_path.read_bytes()
            with (patch.object(cache, 'save') as save,
                  patch.object(change_page, 'send_to_staff', return_value='sent') as send):
                other = review_page.review_fields(case.card_body(snapshot, 'page-owner/C1', 'works'))
                wrong_card = urlencode({'row': other['row'][0], 'token': other['token'][0], 'failure_attempt': attempt})
                self.assertEqual(self.post(review_page.DELIVERY_RETRY_PATH, wrong_card, origin=origin_url)[0], 404)
                self.assertEqual(self.post(review_page.DELIVERY_RETRY_PATH, retry)[0], 403)
                send.assert_not_called()
                for _ in range(2):
                    status, result = self.post(review_page.DELIVERY_RETRY_PATH, retry, origin=origin_url)
                    self.assertEqual((status, json.loads(result)),
                                     (200, {'outcome': 'saved', 'words_saved': True, 'hold': hold_id}))
                save.assert_not_called()
                original_key, = message_keys
                send.assert_called_once_with(owner.id, change_page.SENDER, ANY, key=original_key)
                self.assertIn('Thank you for the answer.', cast(str, send.call_args.args[2]))
            self.assertEqual(native_path.read_bytes(), closed_response)
        self.assertEqual(investigation.records(morty.id), [bug])

    def test_failed_got_it_retry_replies_while_the_bug_store_is_locked(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        key, _, snapshot = self.answered_review_submission(case, cache)
        form = case.card_body(snapshot, key, 'read', 'Thank you for the answer.')
        attempt = secrets.token_hex(16)
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=0\n')
        headers = {send_hold.HOLD_HEADER: '1', review_page.SAVE_ATTEMPT_HEADER: attempt}
        with patch.object(change_page, 'send_to_staff', side_effect=OSError('The owner is offline.')):
            self.assertEqual(self.post(review_page.PAGE_PATH, form, headers=headers)[0], 200)
        original, = investigation.records(morty.id)
        fields = review_page.review_fields(form)
        retry = urlencode({'row': key, 'token': fields['token'][0], 'failure_attempt': attempt})
        origin = f'http://127.0.0.1:{self.port}'
        with (patch.object(change_page, 'send_to_staff', side_effect=OSError('The relay stopped.')),
              ThreadPoolExecutor(max_workers=1) as worker):
            with investigation.recipient_locks(morty.id):
                reply = worker.submit(self.post, review_page.DELIVERY_RETRY_PATH, retry, origin=origin)
                status, body = reply.result(timeout=2)
                self.assertEqual(investigation.records(morty.id), [original])
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(status, 200)
        result = cast(dict[str, object], json.loads(body))
        self.assertEqual(result['send_failure'], 'Delivery failed: The relay stopped.')
        self.assertNotIn('bug', result)
        _, latest = investigation.records(morty.id)
        self.assertEqual(self.review_save_report(form, attempt, 'The retry reply was lost.'), (200, {
            **result, 'bug': self.review_bug_link(latest)}))

    def test_response_delivery_survives_post_save_receipt_write_failures(self) -> None:
        self.check_response_delivery_with_lost_receipt(preparation_fails=True)

    def test_response_recovery_confirms_delivery_before_filing_a_bug(self) -> None:
        self.check_response_delivery_with_lost_receipt(preparation_fails=False)

    def check_response_delivery_with_lost_receipt(self, *, preparation_fails: bool) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        key, owner, snapshot = self.answered_review_submission(case, cache)
        form = case.card_body(snapshot, key, 'read', 'Thank you for the answer.')
        attempt = secrets.token_hex(16)
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=0\n')
        headers = {send_hold.HOLD_HEADER: '1', review_page.SAVE_ATTEMPT_HEADER: attempt}
        folder = self.server.review_attempts.folder
        write_atomic = atomic_file.write_text_atomic
        failed_writes: list[str] = []

        def fail_after_native_save(path: Path, words: str, *, new_file_mode: int | None = None) -> None:
            if folder in path.parents:
                raw = cast(object, json.loads(words))
                if (isinstance(raw, dict) and cast(dict[str, object], raw).get('outcome') == 'saved'
                        and (preparation_fails or 'delivery_running' not in raw)):
                    failed_writes.append(words)
                    raise OSError('The Review outcome cannot be written.')
            write_atomic(path, words, new_file_mode=new_file_mode)

        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        respond = handler.json_response

        def lose_reply(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object], *,
                       hold: send_hold.HoldHeader | None = None) -> None:
            if active.path == review_page.PAGE_PATH and status == 200:
                active.close_connection = True
            else:
                respond(active, status, fields, hold=hold)

        with (patch.object(atomic_file, 'write_text_atomic', side_effect=fail_after_native_save),
              patch.object(change_page, 'send_to_staff', return_value='sent') as send,
              patch.object(handler, 'json_response', lose_reply)):
            with self.assertRaises(RemoteDisconnected):
                _ = self.post(review_page.PAGE_PATH, form, headers=headers)
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(len(failed_writes), 2 if preparation_fails else 1)
        send.assert_called_once_with(owner.id, change_page.SENDER, ANY, key=ANY)
        self.assertNotIn(key, cache.get().records)
        for _ in range(2):
            reopened = serve.ReviewSaveAttempts(folder)
            with patch.object(self.server, 'review_attempts', reopened):
                self.assertEqual(self.review_save_report(form, attempt, 'The save reply was lost.'),
                                 (200, {'outcome': 'saved', 'words_saved': True}))
        self.assertEqual(investigation.records(morty.id), [])

    def test_review_restart_can_retry_when_the_delivery_result_write_fails(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        key, _, snapshot = self.answered_review_submission(case, cache)
        form = case.card_body(snapshot, key, 'read', 'Thank you for the answer.')
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        status, _, held = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual(status, 202)
        hold_id = cast(str, held['hold'])
        folder = self.server.review_attempts.folder
        write_atomic = atomic_file.write_text_atomic
        delivery_started = threading.Event()

        def fail_completion(path: Path, words: str, *, new_file_mode: int | None = None) -> None:
            if folder in path.parents and delivery_started.is_set():
                raise OSError('The delivery result cannot be written.')
            write_atomic(path, words, new_file_mode=new_file_mode)

        def fail_delivery(*_args: object, **_kwargs: object) -> None:
            delivery_started.set()
            raise OSError('The owner is offline.')

        with (patch.object(atomic_file, 'write_text_atomic', side_effect=fail_completion),
              patch.object(change_page, 'send_to_staff', side_effect=fail_delivery)):
            self.assertTrue(self.server.send_holds.send_now(hold_id))
            status, _, reply = self.held_http('GET', f'{send_hold.HOLD_PATH}/{hold_id}')
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(status, 200)
        self.assertIs(reply['retry_delivery'], True)
        self.assertIn('The owner is offline.', cast(str, reply['send_failure']))
        released = self.server.send_holds.result(hold_id, wait=0)
        assert isinstance(released, send_hold.HeldResponse)
        hold_payload = cast(dict[str, object], json.loads(released.body))
        self.assertIs(hold_payload['review_save_record'], True)
        self.assertTrue({'words_saved', 'send_failure', 'retry_delivery', 'hold'}.isdisjoint(hold_payload))
        self.assertNotIn(key, cache.get().records)
        bug, = investigation.records(morty.id)
        with (patch.object(self.server, 'review_attempts', serve.ReviewSaveAttempts(folder)),
              patch.object(self.server.send_holds, 'result', wraps=self.server.send_holds.result) as hold_result,
              patch.object(change_page, 'send_to_staff', return_value='sent') as send):
            status, report = self.review_save_report(form, attempt, 'The held reply was lost.')
            self.assertEqual(status, 200)
            self.assertIs(report.get('retry_delivery'), True)
            self.assertIs(report['words_saved'], True)
            self.assertEqual((report['send_failure'], report['bug']), (reply['send_failure'], self.review_bug_link(bug)))
            fields = review_page.review_fields(form)
            retry = urlencode({'row': key, 'token': fields['token'][0], 'failure_attempt': attempt})
            status, result = self.post(review_page.DELIVERY_RETRY_PATH, retry, origin=f'http://127.0.0.1:{self.port}')
            self.assertEqual((status, json.loads(result)),
                             (200, {'outcome': 'saved', 'words_saved': True, 'hold': hold_id}))
            hold_result.assert_not_called()
            send.assert_called_once()
        self.assertEqual(investigation.records(morty.id), [bug])

    def test_review_failed_retries_file_for_each_cause_and_update_both_hold_attempts(self) -> None:
        morty, case, cache = self.review_save_bug_fixture()
        key, owner, snapshot = self.answered_review_submission(case, cache)
        words = 'Thank you for the answer.\nKeep this line.'
        form = case.card_body(snapshot, key, 'read', words)
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        attempts = [secrets.token_hex(16), secrets.token_hex(16)]
        hold_id = send_hold.new_hold_id()
        for attempt in attempts:
            headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                       send_hold.REQUEST_HEADER: hold_id, review_page.SAVE_ATTEMPT_HEADER: attempt}
            self.assertEqual(self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)[:2],
                             (202, 'held'))
        with patch.object(change_page, 'send_to_staff', side_effect=OSError('The owner is offline.')) as send:
            self.assertTrue(self.server.send_holds.send_now(hold_id))
            self.assertEqual(self.held_http('GET', f'{send_hold.HOLD_PATH}/{hold_id}')[0], 200)
            self.assertTrue(self.review_posts.wait_until_none_run())
            original_key = next(cast(str, call.kwargs['key']) for call in send.call_args_list if call.args[0] == owner.id)
        first, = investigation.records(morty.id)
        self.assertIn('The owner is offline.', first.question)
        fields = review_page.review_fields(form)
        retry = urlencode({'row': key, 'token': fields['token'][0], 'failure_attempt': attempts[1]})
        origin = f'http://127.0.0.1:{self.port}'
        with patch.object(change_page, 'send_to_staff', side_effect=OSError('The relay stopped.')) as send:
            for _ in range(2):
                status, result = self.post(review_page.DELIVERY_RETRY_PATH, retry, origin=origin)
                self.assertEqual(status, 200)
                failure = cast(dict[str, object], json.loads(result))
                self.assertEqual(failure['send_failure'], 'Delivery failed: The relay stopped.')
                self.assertNotIn('bug', failure)
                self.assertTrue(self.review_posts.wait_until_none_run())
                _, latest = investigation.records(morty.id)
                _, report = self.review_save_report(form, attempts[1], 'The retry reply was lost.')
                self.assertEqual(report['bug'], self.review_bug_link(latest))
            self.assertTrue(all(call.kwargs['key'] == original_key for call in send.call_args_list
                                if call.args[0] == owner.id))
        _, latest = investigation.records(morty.id)
        self.assertNotEqual(latest.id, first.id)
        self.assertTrue(latest.question.endswith(words))
        repeats = [event for event in latest.log if event.words.startswith('Save ')]
        self.assertEqual(len(repeats), 1)
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        with patch.object(self.server, 'review_attempts', reopened):
            for attempt in attempts:
                _, report = self.review_save_report(form, attempt, 'The held reply was lost.')
                self.assertEqual((report['send_failure'], report['bug']),
                                 ('Delivery failed: The relay stopped.', self.review_bug_link(latest)))
        with patch.object(change_page, 'send_to_staff', return_value='sent') as send:
            self.assertEqual(self.post(review_page.DELIVERY_RETRY_PATH, retry, origin=origin)[0], 200)
            send.assert_called_once_with(owner.id, change_page.SENDER, ANY, key=original_key)
        for attempt in attempts:
            self.assertEqual(self.review_save_report(form, attempt, 'The held reply was lost.'),
                             (200, {'outcome': 'saved', 'words_saved': True, 'hold': hold_id}))

    def test_response_followup_uses_the_same_owner_and_got_it_closes_the_question(self) -> None:
        _ = self.enterContext(patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")))
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = case.submission_request(kind, owner.id)
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              capture_sender('send_to_staff') as send):
            created = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(created.status, 200, created.body)
            sent = cast(dict[str, str], json.loads(created.body))
            key = sent['key']
            waiting = cache.get().records[key]
            self.assertEqual((waiting.type, waiting.state), (review_items.ReviewType.QUESTION,
                                                            review_items.ReviewState.WAITING))
            path = review_items.source_path(waiting)
            initial = review_items.submission_origin(waiting)
            assert isinstance(initial, new_item_dialog.ReviewSubmission)
            reply_key = new_item_dialog.submission_key(kind, owner.id, sent['id'], request.request_id)
            self.assertTrue(change_page.answer_item(reply_key, 'Use the wide layout.', initial.reply_token, case.status))
            response, _ = cache.publish_record(cache.get(), key)
            self.assertEqual(response.records[key].type, review_items.ReviewType.RESPONSE)
            card_url = review_page.PAGE_PATH + '?' + urlencode({'body': key})
            card = self.request(card_url)
            self.assertEqual(card.status, 200, card.body)
            self.assertIn(b'Use the wide layout.', card.body)
            self.assertIn(b'Got it', card.body)

            send.reset_mock()
            followup = 'Can I use it on a phone?'
            post = case.card_body(response, key, 'question', followup)
            status, body = self.post(review_page.PAGE_PATH, post)
            self.assertEqual(status, 200, body)
            result = cast(dict[str, object], json.loads(body))
            self.assertEqual((result['type'], result['state']), ('question', 'Waiting'))
            self.assertIs(result['words_saved'], True)
            send.assert_called_once_with(owner.id, change_page.SENDER, ANY)
            message = cast(str, send.call_args.args[2])
            self.assertIn(followup, message)
            command = shlex.split(next(line for line in message.splitlines() if ' answer-question ' in line))
            self.assertEqual(command[command.index('--item')+1], reply_key)
            token = command[command.index('--question')+1]
            self.assertNotEqual(token, initial.reply_token)
            self.assertEqual(self.post(review_page.PAGE_PATH, post)[0], 409)
            send.assert_called_once()
            with self.assertRaises(question_record.AnswerRefused):
                _ = change_page.answer_item(reply_key, 'Old reply.', initial.reply_token, case.status)

            self.assertTrue(change_page.answer_item(reply_key, 'Yes, use the narrow layout.', token, case.status))
            self.assertFalse(change_page.answer_item(reply_key, 'Yes, use the narrow layout.', token, case.status))
            returned, _ = cache.publish_record(cache.get(), key)
            self.assertEqual(self.post(review_page.PAGE_PATH, post)[0], 409)
            self.assertEqual(returned.records[key].type, review_items.ReviewType.RESPONSE)
            self.assertEqual(review_items.source_path(returned.records[key]), path)
            self.assertIn(b'Yes, use the narrow layout.', self.request(card_url).body)
            self.assertEqual([record.path for record in update_registration.question_records_for_owner(owner.id)], [path])

            status, body = self.post(review_page.PAGE_PATH, case.card_body(returned, key, 'read'))
            self.assertEqual(status, 200, body)
            result = cast(dict[str, object], json.loads(body))
            self.assertEqual(result['state'], 'Done')
            self.assertIs(result['words_saved'], False)
            self.assertNotIn(key, cache.get().records)
            closed = update_registration.read_review_question(path, owner.id)
            self.assertEqual(closed.status, 'closed')
            self.assertEqual(review_events.decode(closed.item.get('review_log', ''))[-1].words, 'Marked read')
            self.assertEqual(self.request(card_url).status, 404)
            send.assert_called_once()

    def test_response_got_it_sends_words_and_closes_the_question(self) -> None:
        case = self.review_fixture(list_keeper=False)
        owner = fixture_member('producer', name='item-producer')
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id)
        created = cache.create_submission(request)
        sent = created.saved
        self.assertTrue(change_page.answer_item(sent.key, 'Use the wide layout.', sent.reply_token, case.status))
        response, _ = cache.publish_record(cache.get(), created.key)
        self.assertEqual(response.records[created.key].type, review_items.ReviewType.RESPONSE)

        words = 'Thank you. I will use the wide layout.'
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              capture_sender('send_to_staff') as send):
            status, body = self.post(review_page.PAGE_PATH, case.card_body(response, created.key, 'read', words))
        self.assertEqual(status, 200, body)
        result = cast(dict[str, object], json.loads(body))
        self.assertEqual(result['state'], 'Done')
        self.assertIs(result['words_saved'], True)
        send.assert_called_once_with(owner.id, change_page.SENDER, ANY)
        message = cast(str, send.call_args.args[2])
        self.assertIn(words, message)
        self.assertNotIn(' answer-question ', message)
        self.assertNotIn(created.key, cache.get().records)
        closed = update_registration.read_review_question(sent.path, owner.id)
        self.assertEqual(closed.status, 'closed')
        self.assertEqual(review_events.decode(closed.item.get('review_log', ''))[-1].words, 'feedback sent: '+words)

    def test_response_reports_delivery_failure_with_undo_off(self) -> None:
        case = self.review_fixture(list_keeper=False)
        owner = fixture_member('producer', name='item-producer')
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        created = cache.create_submission(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id))
        sent = created.saved
        self.assertTrue(change_page.answer_item(sent.key, 'Use the wide layout.', sent.reply_token, case.status))
        response, _ = cache.publish_record(cache.get(), created.key)
        words = 'Thank you for the answer.'
        form = case.card_body(response, created.key, 'read', words)
        marked = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff", side_effect=OSError("The owner is offline.")) as send):
            status, hold, result = self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=marked)
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual((status, hold), (200, ""), result)
        self.assertEqual(result.get("send_failure"), "Delivery failed: The owner is offline.")
        self.assertIs(result["delivery_pending"], False)
        self.assertIs(result["words_saved"], True)
        self.assertIn(words, cast(str, send.call_args.args[2]))
        saved = update_registration.read_review_question(sent.path, owner.id)
        self.assertEqual(review_events.decode(saved.item.get('review_log', ''))[-1].words, 'feedback sent: '+words)

    def test_answers_a_filed_open_staff_question_from_studio(self) -> None:
        from scripts.review_links import answer_sources

        case = self.review_fixture()
        key = case.question()
        members = staff.snapshot()
        source = review_page.build_snapshot(case.root).records[key].source
        assert isinstance(source, review_items.QuestionSource)
        answer_sources.file_saved_question(source.record, members)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            snapshot = cache.get()
            self.assertNotIn(key, {entry["key"] for entry in snapshot.entries})
            self.assertEqual(self.request(review_page.card_url(key)).status, 303)
            card = self.request(review_page.card_url(key, studio_question=True))
            self.assertEqual(card.status, 200, card.body)
            self.assertIn(b'value="answer"', card.body)
            revision = re.search(rb'name="revision" value="([^"]+)"', card.body)
            self.assertIsNotNone(revision)
            assert revision is not None
            body = case.body(key, "answer", "Use the wide layout.") + "&" + urlencode({"revision": revision[1].decode()})
            status, answer = self.post(review_page.PAGE_PATH, body)
            self.assertEqual(status, 200, answer)
        keeper = record_store.list_keeper(conf.read("console"), members)
        assert keeper is not None
        item, = the_list.records(keeper.id)
        exchange, = item.filed_exchanges
        self.assertEqual(exchange.source_key, key)
        self.assertIsInstance(exchange.answer, answer_sources.ExchangeAnswer)
        assert isinstance(exchange.answer, answer_sources.ExchangeAnswer)
        self.assertIn("Use the wide layout.", exchange.answer.text)


    def filed_studio_team_question(self) -> tuple[test_review_page.ReviewPageTests, str, list_page.ListRecord]:
        case = self.review_fixture()
        key = case.question()
        members = staff.snapshot()
        source = review_page.build_snapshot(case.root).records[key].source
        assert isinstance(source, review_items.QuestionSource)
        parts = update_registration.QuestionParts(
            ask="Which layout should the Review page use?",
            context="Both layouts fit the list. The wide layout gives each card more space.",
            items=[], choices=["Use the compact layout.", "Use the wide layout."],
            recommend="Use the wide layout so readers can see the controls.",
        )
        record = replace(source.record, item={**source.record.item, "parts": parts})
        update_registration.write_question_record(record)
        answer_sources.file_saved_question(record, members)
        keeper = record_store.list_keeper(conf.read("console"), members)
        assert keeper is not None
        item, = the_list.records(keeper.id)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        _ = self.enterContext(patch.object(self.server, "review_cache", cache))
        _ = self.enterContext(patch.object(self.server, "delivery_status", case.status))
        return case, key, list_page.ListRecord(keeper.id, item)

    def test_studio_inline_team_question_uses_the_review_answer(self) -> None:
        case, key, row = self.filed_studio_team_question()
        self.assertEqual(self.list_filter_markup("?show=questions")[0], [str(row.item.number)])
        studio = self.request(studio_page.PAGE_PATH)
        self.assertIn(b'data-studio-question-card=', studio.body)
        self.assertNotIn(b'>Answer question</a>', studio.body)
        fragment = review_page.PAGE_PATH + "?" + urlencode({"body": key, "view": "studio-inline", "item": row.key})
        response = self.request(fragment)
        self.assertEqual(response.status, 200, response.body)
        for part in (b'Both layouts fit the list.', b'Use the compact layout.', b'Use the wide layout.',
                     b'so readers can see the controls.', b'Your words', b'>Answer</button>',
                     b'>Ask question</button>', b'data-later-toggle>Later'):
            self.assertIn(part, response.body)
        self.assertNotIn(b'<dialog', response.body)
        self.assertEqual(self.request(fragment.replace(row.item.id, "L999")).status, 404)
        revision = re.search(rb'name="revision" value="([^"]+)"', response.body)
        assert revision is not None
        body = case.body(key, "answer", "Use the wide layout.") + "&" + urlencode({"revision": revision[1].decode()})
        with capture_sender("send_to_staff") as send:
            status, answer = self.post(review_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
            send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(status, 200, answer)
        self.assert_studio_question_message(send, row, "Use the wide layout.")
        self.assertEqual(self.list_filter_markup("?show=questions")[0], [])
        stored = the_list.load(row.keeper, row.item.id)
        self.assertEqual(stored.state, the_list.ItemState.WORKING)
        exchange, = stored.filed_exchanges
        self.assertIsInstance(exchange.answer, list_exchange.ExchangeAnswer)
        assert isinstance(exchange.answer, list_exchange.ExchangeAnswer)
        self.assertEqual(exchange.answer.text, "Use the wide layout.")
        self.assertEqual(self.request(fragment).status, 404)

    def assert_studio_question_message(self, send: Mock, row: list_page.ListRecord, words: str) -> None:
        send.assert_called_once()
        recipient, sender, message = cast(tuple[str, str, str], send.call_args.args)
        self.assertEqual((recipient, sender), (row.item.owner, change_page.SENDER))
        self.assertIn(words, message)

    def test_studio_inline_team_question_later_sends_words_to_the_owner(self) -> None:
        case, key, row = self.filed_studio_team_question()
        page = self.server.review_cache.get()
        data = page.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        revision = urlencode({"revision": shown[1].decode()})
        later = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        body = case.body(key, "later", "Wait for the desktop check.") + "&" + revision
        with capture_sender("send_to_staff") as send:
            status, reply = self.post(review_page.PAGE_PATH, body + "&" + urlencode({"later": later.isoformat()}),
                                      headers={send_hold.REPLAY_HEADER: "1"})
            self.assertEqual(status, 200, reply)
            send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
            self.assert_studio_question_message(send, row, "Wait for the desktop check.")
            self.assertEqual(self.list_filter_markup("?show=questions")[0], [])
            item = the_list.load(row.keeper, row.item.id)
            self.assertEqual(item.parked_until, later)
            self.assertIn("Later: Wait for the desktop check.", [entry.what for entry in item.log])

    def test_studio_inline_team_question_ask_sends_words_to_the_owner(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        ask = "Does the wide layout fit on a laptop?"
        body = case.body(key, "question", ask) + "&" + urlencode({"revision": shown[1].decode()})
        with capture_sender("send_to_staff") as send:
            status, reply = self.post(review_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
            send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(status, 200, reply)
        self.assert_studio_question_message(send, row, ask)
        current = self.server.review_cache.get().records[key].source
        assert isinstance(current, review_items.QuestionSource)
        self.assertEqual(current.record.item.get("followup", {}).get("text"), ask)

    def test_studio_question_refuses_actions_after_the_list_owner_changes(self) -> None:
        case, key, row = self.filed_studio_team_question()
        snapshot = self.server.review_cache.get()
        data = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        new_owner = fixture_member("producer", name="new-layout-owner")
        reassigned = the_list.update(row.keeper, row.item.id, {"owner": new_owner.id}, source="nate")
        until = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        with capture_sender("send_to_staff") as send:
            for action in ("later", "answer", "question"):
                with self.subTest(action=action):
                    body = case.body(key, action, "Check the desktop layout.") + "&" + urlencode({
                        "revision": shown[1].decode(), "later": until.isoformat()})
                    status, reply = self.post(review_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
                    self.assertEqual(status, 409, reply)
        send.assert_not_called()
        self.assertEqual(the_list.load(row.keeper, row.item.id), reassigned)

    def test_studio_question_rechecks_owner_when_saving_after_validation(self) -> None:
        case, key, row = self.filed_studio_team_question()
        snapshot = self.server.review_cache.get()
        data = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        new_owner = fixture_member("producer", name="new-layout-owner")
        action = review_actions.studio_question_action

        def reassign_then_save(*args: object, **kwargs: object) -> object:
            _ = the_list.update(row.keeper, row.item.id, {"owner": new_owner.id}, source="nate")
            return cast(Callable[..., object], action)(*args, **kwargs)

        with (capture_sender("send_to_staff") as send,
              patch.object(review_actions, "studio_question_action", side_effect=reassign_then_save) as save):
            for outcome in ("answer", "question"):
                with self.subTest(outcome=outcome):
                    _ = the_list.update(row.keeper, row.item.id, {"owner": row.item.owner}, source="nate")
                    body = case.body(key, outcome, "Check the mobile layout.") + "&" + urlencode({"revision": shown[1].decode()})
                    status, reply = self.post(review_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
                    self.assertEqual(status, 409, reply)
            self.assertEqual(save.call_count, 2)
        send.assert_not_called()
        self.assertEqual(the_list.load(row.keeper, row.item.id).filed_exchanges, row.item.filed_exchanges)

    def test_review_links_a_pending_studio_question_to_its_list_item(self) -> None:
        case, key, row = self.filed_studio_team_question()
        snapshot = self.server.review_cache.get()
        data = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        body = case.body(key, "question", "Does the wide layout fit on a laptop?") + "&" + urlencode({"revision": shown[1].decode()})
        with capture_sender("send_to_staff") as send:
            status, reply = self.post(review_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
            send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(status, 200, reply)
        current = self.server.review_cache.get()
        self.assertIs(current.records[key].state, review_items.ReviewState.WAITING)
        detail = current.body(key).decode()
        destination = studio_page.PAGE_PATH + page_frame.list_item_fragment(row.keeper, row.item.number)
        self.assertIn(f'href="{destination}">Open question on List item {row.item.number}</a>', detail)
        self.assertNotIn("data-review-form", detail)

    def test_studio_later_delivers_new_words_at_the_same_deadline(self) -> None:
        case, key, row = self.filed_studio_team_question()
        until = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        _ = the_list.park(row.keeper, row.item.id, until, source=the_list.PAGE_SOURCE)
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        words = "Check the mobile layout too."
        body = case.body(key, "later", words) + "&" + urlencode({"revision": shown[1].decode(), "later": until.isoformat()})
        with capture_sender("send_to_staff") as send:
            status, reply = self.post(review_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
        self.assertEqual(status, 200, reply)
        self.assert_studio_question_message(send, row, words)
        saved = the_list.load(row.keeper, row.item.id)
        self.assertEqual(saved.parked_until, until)
        notice, = the_list.feedback_requests(saved).values()
        self.assertEqual((notice.form_words, notice.state), (words, "sent"))

    def test_studio_later_retries_pending_delivery_without_a_delivery_line(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        until = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        body = case.body(key, "later", "Wait for the desktop check.") + "&" + urlencode({
            "revision": shown[1].decode(), "later": until.isoformat()})
        tries = conf.read("review_links").whole("delivery_tries")
        with (patch.object(change_page, "send_to_staff", side_effect=[*(["pending"] * tries), "skipped"]) as send,
              patch.object(change_page, "studio_alert_targets", return_value=()) as route):
            status, reply = self.post(review_page.PAGE_PATH, body, headers={review_page.DELIVERY_RESULT_HEADER: "1"})
            self.assertEqual(status, 200, reply)
            self.assertNotIn(b"send_failure", reply)
            saved = the_list.load(row.keeper, row.item.id)
            self.assertEqual(saved.parked_until, until)
            notice, = the_list.feedback_requests(saved).values()
            self.assertEqual(notice.state, "pending")
            self.assertFalse(case.status.has_deferred_alerts())
            self.server.retry_studio_notices()
            self.server.retry_studio_notices()
        self.assertEqual(send.call_count, tries + 1)
        self.assertEqual(len({cast(str, call.kwargs["key"]) for call in send.call_args_list}), 1)
        route.assert_not_called()
        self.assertEqual(the_list.feedback_requests(the_list.load(row.keeper, row.item.id))[notice.request].state, "sent")

    def test_submit_snapshot_returns_the_studio_later_delivery(self) -> None:
        case, key, row = self.filed_studio_team_question()
        snapshot = self.server.review_cache.get()
        data = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        until = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        words = "Wait for the desktop check."
        body = case.body(key, "later", words) + "&" + urlencode({"revision": shown[1].decode(), "later": until.isoformat()})
        saved_action = review_page.submit_snapshot(case.root, snapshot, parse_qs(body), case.status)
        delivery = saved_action.delivery
        assert isinstance(delivery, review_actions.ListFeedbackDelivery)
        self.assertEqual((delivery.keeper, delivery.identity), (row.keeper, row.item.id))
        saved = the_list.load(row.keeper, row.item.id)
        self.assertEqual(the_list.feedback_requests(saved)[delivery.request].form_words, words)

    def test_studio_later_save_survives_delivery_write_error_and_retry(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        until = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        request = send_hold.new_hold_id()
        body = case.body(key, "later", "Wait for the desktop check.") + "&" + urlencode({
            "revision": shown[1].decode(), "later": until.isoformat(), "request": request})
        save = the_list._save  # pyright: ignore[reportPrivateUsage]
        fail_result = True

        def save_item(store: record_store.NumberedRecords, item: the_list.ListItem, **options: object) -> None:
            notice = the_list.feedback_requests(item).get(request)
            if fail_result and notice is not None and notice.state == "sent":
                raise OSError("The delivery result could not save.")
            cast(Callable[..., None], save)(store, item, **options)

        headers = {review_page.DELIVERY_RESULT_HEADER: "1"}
        with (patch.object(the_list, "_save", side_effect=save_item),
              patch.object(change_page, "send_to_staff", side_effect=[None, "skipped"]) as send):
            status, reply = self.post(review_page.PAGE_PATH, body, headers=headers)
            self.assertEqual(status, 200, reply)
            self.assertNotIn(b"send_failure", reply)
            parked = the_list.load(row.keeper, row.item.id)
            self.assertEqual(parked.parked_until, until)
            self.assertEqual(the_list.feedback_requests(parked)[request].state, "pending")
            fail_result = False
            self.server.retry_studio_notices()
        first, second = send.call_args_list
        self.assertEqual(cast(object, first.kwargs["key"]), cast(object, second.kwargs["key"]))
        saved = the_list.load(row.keeper, row.item.id)
        self.assertEqual(list(the_list.feedback_requests(saved)), [request])
        self.assertEqual(the_list.feedback_requests(saved)[request].state, "sent")

    def test_studio_later_retries_after_alert_without_a_delivery_line(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        until = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        request = send_hold.new_hold_id()
        body = case.body(key, "later", "Wait for the desktop check.") + "&" + urlencode({
            "revision": shown[1].decode(), "later": until.isoformat(), "request": request})
        headers = {review_page.DELIVERY_RESULT_HEADER: "1"}
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\ndelivery_pause_seconds=0\n")
        failure = RuntimeError("The owner is offline.")
        team = fixture_member("showrunner", name="alert-team")
        with (patch.object(change_page, "send_to_staff", side_effect=[failure, None, failure, "skipped"]) as send,
              patch.object(change_page, "studio_alert_targets", return_value=(team.id,)) as route):
            status, reply = self.post(review_page.PAGE_PATH, body, headers=headers)
            self.assertEqual(status, 200, reply)
            self.assertNotIn(b"send_failure", reply)
            saved = the_list.load(row.keeper, row.item.id)
            self.assertEqual(the_list.feedback_requests(saved)[request].state, "alerted")
            status, reply = self.post(review_page.PAGE_PATH, body, headers=headers)
            self.assertEqual(status, 200, reply)
            self.assertNotIn(b"send_failure", reply)
            self.server.retry_studio_notices()
        self.assertEqual(send.call_count, 4)
        owner_sends = [entry for entry in send.call_args_list if entry.args[0] == row.item.owner]
        self.assertEqual(len(owner_sends), 3)
        self.assertEqual(len({cast(str, entry.kwargs["key"]) for entry in owner_sends}), 1)
        self.assertEqual(send.call_args_list[1].args[0], team.id)
        self.assertIn("Wait for the desktop check.", cast(str, send.call_args_list[1].args[2]))
        route.assert_called_once()
        self.assertEqual(the_list.feedback_requests(the_list.load(row.keeper, row.item.id))[request].state, "sent")

    def test_studio_later_returns_the_same_delivery_from_submit_and_cache(self) -> None:
        case, key, row = self.filed_studio_team_question()
        cache = self.server.review_cache
        snapshot = cache.get()
        data = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        until = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        request = send_hold.new_hold_id()
        body = case.body(key, "later", "Wait for the desktop check.") + "&" + urlencode({
            "revision": shown[1].decode(), "later": until.isoformat(), "request": request})
        result = review_page.submit(case.root, body, case.status, snapshot=snapshot)
        self.assertEqual(result.delivery, review_actions.StudioNoticeDelivery(row.keeper, row.item.id, request, case.status))
        saved = cache.save(body, case.status)
        self.assertEqual(saved.delivery, result.delivery)
        self.assertEqual(saved.answer, result.answer)

    def test_studio_answer_keeps_its_intent_until_delivery_is_confirmed(self) -> None:
        case, key, row = self.filed_studio_team_question()
        snapshot = self.server.review_cache.get()
        data = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        words = "Use the wide layout."
        body = case.body(key, "answer", words) + "&" + urlencode({"revision": shown[1].decode()})
        delivery = review_page.submit(case.root, body, case.status, snapshot=snapshot).delivery
        assert isinstance(delivery, change_page.MessageDelivery)
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\ndelivery_pause_seconds=0\n")
        with (patch.object(change_page, "studio_alert_targets", return_value=()),
              patch.object(change_page, "send_to_staff", side_effect=["pending", "skipped"]) as send):
            self.assertIsInstance(change_page.deliver_with_outcome(delivery, case.status),
                                  change_page.DeliveryUnconfirmed)
            intent, = case.status.slots(delivery.page, delivery.row).intents()
            self.assertEqual(intent.attempt, delivery.attempt)
            self.assertIsInstance(change_page.deliver_with_outcome(delivery, case.status),
                                  change_page.DeliveryConfirmed)
        first, retry = send.call_args_list
        self.assertEqual(first, retry)
        self.assertEqual(retry.args[0], row.item.owner)
        self.assertIn(words, cast(str, retry.args[2]))
        self.assertEqual(case.status.slots(delivery.page, delivery.row).intents(), ())

    def test_studio_answer_retries_when_the_team_record_write_fails(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        words = "Use the wide layout."
        body = case.body(key, "answer", words) + "&" + urlencode({"revision": shown[1].decode()})
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\ndelivery_pause_seconds=0\n")
        with patch.object(change_page, "send_to_staff", side_effect=["pending", None]) as send:
            with patch.object(case.status, "record_studio_failure_locked", side_effect=OSError("The team record failed.")):
                status, reply = self.post(review_page.PAGE_PATH, body, headers={review_page.DELIVERY_RESULT_HEADER: "1"})
            self.assertEqual(status, 200, reply)
            self.assertNotIn(b"send_failure", reply)
            self.assertEqual(case.status.request_attempts, {})
            self.assertTrue(case.status.has_deferred_questions())
            change_page.recover_deferred_questions(case.status)
            change_page.recover_deferred_questions(case.status)
        first, retry = send.call_args_list
        self.assertEqual(first, retry)
        self.assertEqual(retry.args[0], row.item.owner)
        self.assertIn(words, cast(str, retry.args[2]))
        self.assertFalse(case.status.has_deferred_questions())

    def test_studio_ask_and_answer_keep_their_own_pending_delivery_records(self) -> None:
        case, key, row = self.filed_studio_team_question()
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\ndelivery_pause_seconds=0\n")
        words = ("Does the wide layout fit on a laptop?", "Use the wide layout.")
        with (patch.object(change_page, "send_to_staff", return_value="pending") as pending,
              patch.object(change_page, "studio_alert_targets", return_value=())):
            for action, text in zip(("question", "answer"), words, strict=True):
                data = self.server.review_cache.get().body(
                    key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
                shown = re.search(rb'name="revision" value="([^"]+)"', data)
                assert shown is not None
                body = case.body(key, action, text) + "&" + urlencode({"revision": shown[1].decode()})
                status, reply = self.post(review_page.PAGE_PATH, body, headers={review_page.DELIVERY_RESULT_HEADER: "1"})
                self.assertEqual(status, 200, reply)
            self.assertEqual(pending.call_count, 2)
        restarted = change_page.DeliveryStatus(case.status.root)
        with patch.object(change_page, "send_to_staff", return_value=None) as delivered:
            change_page.recover_question_answers(restarted)
            change_page.recover_question_answers(restarted)
        self.assertEqual(delivered.call_count, 2)
        self.assertEqual(len({cast(str, entry.kwargs["key"]) for entry in delivered.call_args_list}), 2)
        for entry, text in zip(pending.call_args_list, words, strict=True):
            self.assertEqual(entry.args[0], row.item.owner)
            self.assertIn(text, cast(str, entry.args[2]))
        first_ask, first_answer = pending.call_args_list
        retried_ask, = (entry for entry in delivered.call_args_list if entry.kwargs == first_ask.kwargs)
        self.assertEqual(retried_ask.args[:2], first_ask.args[:2])
        self.assertIn(words[0], cast(str, retried_ask.args[2]))
        self.assertIn("This question no longer accepts a reply.", cast(str, retried_ask.args[2]))
        self.assertNotIn("answer-question", cast(str, retried_ask.args[2]))
        self.assertIn(first_answer, delivered.call_args_list)

    def test_studio_ask_recovery_uses_the_current_reply_command_after_a_second_ask(self) -> None:
        case, key, row = self.filed_studio_team_question()
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\ndelivery_pause_seconds=0\n")
        first_words = "Does the wide layout fit on a laptop?"
        current_words = "Does the compact layout fit on a phone?"

        def ask(words: str) -> change_page.MessageDelivery:
            cache = self.server.review_cache
            snapshot = cache.get()
            data = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
            shown = re.search(rb'name="revision" value="([^"]+)"', data)
            assert shown is not None
            body = case.body(key, "question", words) + "&" + urlencode({"revision": shown[1].decode()})
            delivery = cache.save(body, case.status).delivery
            assert isinstance(delivery, change_page.MessageDelivery)
            return delivery

        first = ask(first_words)
        with (patch.object(change_page, "send_to_staff", return_value="pending") as pending,
              patch.object(change_page, "studio_alert_targets", return_value=())):
            self.assertIsInstance(change_page.deliver_with_outcome(first, case.status), change_page.DeliveryUnconfirmed)
        current = ask(current_words)
        with patch.object(change_page, "send_to_staff", return_value=None) as sent:
            self.assertIsInstance(change_page.deliver_with_outcome(current, case.status), change_page.DeliveryConfirmed)
            current_message = cast(str, sent.call_args.args[2])
            sent.reset_mock()
            restarted = change_page.DeliveryStatus(case.status.root)
            change_page.recover_question_answers(restarted)
            change_page.recover_question_answers(restarted)
        sent.assert_called_once()
        self.assertEqual(sent.call_args.args[:2], (row.item.owner, change_page.SENDER))
        self.assertEqual(sent.call_args.kwargs, pending.call_args.kwargs)
        retry_message = cast(str, sent.call_args.args[2])
        self.assertIn(first_words, retry_message)
        self.assertIn("A newer question superseded this question.", retry_message)
        self.assertIn(current_words, retry_message)
        self.assertNotIn(first.message.splitlines()[-1], retry_message)
        command = retry_message.splitlines()[-1]
        self.assertEqual(command, current_message.splitlines()[-1])
        arguments = shlex.split(command)
        self.assertTrue(change_page.answer_item(arguments[arguments.index("--item") + 1], "Yes, it fits.",
                                               arguments[arguments.index("--question") + 1], restarted))

    def test_studio_undo_replay_confirms_the_save_while_delivery_is_blocked(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        words = "Use the wide layout."
        body = case.body(key, "answer", words) + "&" + urlencode({"revision": shown[1].decode()})
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        entered, release = threading.Event(), threading.Event()

        def slow_send(_recipient: staff.StaffId, _sender: str, _words: str, *, key: str) -> None:
            self.assertTrue(key.startswith("review:"))
            entered.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))

        marked = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
        with (patch.object(self.server, "verified_tailscale_address", self.server.bound_address),
              patch.object(change_page, "send_to_staff", side_effect=slow_send) as send):
            status, hold, fields = self.held_http("POST", review_page.PAGE_PATH, body.encode(), headers=marked)
            self.assertEqual((status, hold), (202, "held"), fields)
            send.assert_not_called()
            endpoint = f"{send_hold.HOLD_PATH}/{fields['hold']}"
            try:
                self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                with ThreadPoolExecutor(max_workers=1) as executor:
                    result = executor.submit(self.held_http, "GET", endpoint)
                    try:
                        status, _, saved = result.result(timeout=5)
                        self.assertEqual((status, saved.get("answer")), (200, words), saved)
                        self.assertNotIn("send_failure", saved)
                    finally:
                        release.set()
            finally:
                release.set()
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(send.call_count, 1)

    def test_legacy_change_reply_retry_files_the_saved_answer(self) -> None:
        case = self.review_fixture(changes=1)
        page = change_page.ReviewPage(case.fixture.review_list, case.fixture.production, ("C1",), "")
        question = case.status.ask(page, "C1", "Which layout?")
        assert isinstance(question, change_page.QuestionDelivery)
        arguments = ["answer-question", "--production", "page-owner", "--list", str(page.review_list),
                     "--row", "C1", "--question", question.question_id, "--text", "Use the wide layout."]
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        with patch.object(the_list, "_save", side_effect=OSError("The List write failed.")):
            self.assertEqual(change_page.main(arguments), 0)
        self.assertEqual(the_list.records(keeper.id), [])
        self.assertEqual(change_page.main(arguments), 0)
        item, = the_list.records(keeper.id)
        exchange, = item.filed_exchanges
        self.assertEqual(exchange.exchange_id, "question:" + question.question_id)
        self.assertEqual(exchange.question, "Which layout?")
        self.assertEqual(exchange.answerer, item.owner)

    def test_change_reply_retry_files_from_an_explicit_review_root(self) -> None:
        case = self.review_fixture(changes=1)
        status = change_page.DeliveryStatus(case.root / "explicit")
        page = change_page.ReviewPage(case.fixture.review_list, case.fixture.production, ("C1",), "")
        question = status.ask(page, "C1", "Which layout?")
        assert isinstance(question, change_page.QuestionDelivery)
        members = staff.snapshot()
        keeper = record_store.list_keeper(conf.read("console"), members)
        assert keeper is not None
        words = "Use the wide layout."
        saved = status.save_question_answer(page, "C1", question.question_id, words, author=keeper.id)
        self.assertIsInstance(saved, datetime)
        self.assertEqual(the_list.records(keeper.id), [])
        self.assertFalse(change_page.answer_item("page-owner/C1", words, question.question_id, status))
        item, = the_list.records(keeper.id)
        exchange, = item.filed_exchanges
        self.assertEqual((exchange.exchange_id, exchange.question), ("question:" + question.question_id, "Which layout?"))

    def test_filed_review_answer_redirects_to_the_saved_studio_item(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = case.submission_request(kind, owner.id)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            created = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(created.status, 200, created.body)
            sent = cast(dict[str, str], json.loads(created.body))
            key = sent["key"]
            origin = review_items.submission_origin(cache.get().records[key])
            assert isinstance(origin, new_item_dialog.ReviewSubmission)
            reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], request.request_id)
            self.assertTrue(change_page.answer_item(reply, "Use the wide layout.", origin.reply_token, case.status))
            updated, _ = cache.publish_record(cache.get(), key)
            self.assertNotIn(key, {entry["key"] for entry in updated.entries})
            target = updated.filed_item_url(case.root, key)
            self.assertTrue(target.startswith(studio_page.PAGE_PATH + "#item="), target)
            shown_id = updated.records[key].id
            self.assertNotEqual(shown_id, key)
            for value, marker, expected in ((key, {}, target), (shown_id, {}, ''),
                                            (shown_id, {'item-kind': 'id'}, target)):
                with self.subTest(value=value, marker=marker):
                    lookup = self.request(review_page.PAGE_PATH + '?' + urlencode({'filed': value, **marker}))
                    self.assertEqual((lookup.status, json.loads(lookup.body)), (200, {'url': expected}))
                    linked = self.request(review_page.PAGE_PATH + '?' + urlencode({'item': value, **marker}))
                    self.assertEqual((linked.status, linked.headers.get('location', '')),
                                     (303 if expected else 200, expected))
            result = self.request(review_page.card_url(key))
            self.assertEqual((result.status, result.headers.get("location")), (303, target))
            card = self.request(review_page.card_url(key, studio_question=True))
            self.assertEqual(card.status, 200, card.body)
            self.assertIn(b"<div data-review-card ", card.body)
            self.assertIn(b"Use the wide layout.", card.body)
            self.assertNotIn(b"<dialog data-list-review-dialog ", card.body)

    def test_studio_mark_read_restart_files_a_bug_when_the_hold_has_no_list_receipt(self) -> None:
        self.check_studio_mark_read_restart(list_saved=False)

    def test_studio_mark_read_restart_recovers_an_existing_list_receipt(self) -> None:
        self.check_studio_mark_read_restart(list_saved=True)

    def check_studio_mark_read_restart(self, *, list_saved: bool) -> None:
        morty, _, _ = self.review_save_bug_fixture()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        key = "submission/question/interrupted"
        now = the_list.now()
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which layout fits?", now, list_exchange.Nate.USER, morty.id,
            list_exchange.ExchangeAnswer("Use the wide layout.", now, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            destination = the_list.file_exchanges(source, (exchange,), exchange.question,
                                                  linked=the_list.NextNumber.AVAILABLE,
                                                  owner=morty.id, members=staff.snapshot())
        keeper = destination.keeper
        item = the_list.load(keeper, f"L{destination.number}")
        prefix, token = list_page.signed_item_request(list_page.ListRecord(keeper, item),
                                                      list_page.form_secret(self.server.root))
        address = {"keeper": keeper, "id": item.id, "request": prefix, "token": token}
        words = "I will use the wide layout."
        body = urlencode({**address, "action": "read", "words": words, "until": ""})
        attempt = uuid4().hex
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        status, mark, held = self.held_http("POST", studio_page.PAGE_PATH, body.encode(), headers={
            **headers, send_hold.HOLD_HEADER: "1", review_page.SAVE_ATTEMPT_HEADER: attempt})
        self.assertEqual((status, mark), (202, "held"))
        self.assertTrue(self.server.send_holds.stop_if_idle())
        folder = self.server.store_folder / send_hold.HOLD_FOLDER
        guard = send_hold.released_file(send_hold.REPLAY_GUARD_RESPONSE)
        atomic_file.write_text_atomic(folder / f'{held["hold"]}.json', json.dumps(guard))
        if list_saved:
            with capture_sender("send_to_staff") as send:
                status, result = self.post(studio_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
            self.assertEqual(status, 200, result)
            self.assertIs(cast(dict[str, object], json.loads(result))["words_saved"], True)
            send.assert_called_once()
        attempts_folder = self.server.review_attempts.folder
        reopened = serve.ReviewSaveAttempts(attempts_folder)
        replay = Mock()
        holds = send_hold.Holds(folder, replay, record_replay=reopened.record_hold_replay)
        self.addCleanup(holds.stop_if_idle)
        holds.recover()
        replay.assert_not_called()
        report = urlencode({**address, "row": f"{keeper}/{item.id}", "feedback": words,
                            "failure_attempt": attempt, "reason": "The held reply was lost."})
        with (patch.object(self.server, "review_attempts", serve.ReviewSaveAttempts(attempts_folder)),
              patch.object(self.server, "send_holds", holds)):
            first = self.held_http("POST", review_page.SAVE_FAILURE_PATH, report.encode(), headers=headers)
            self.assertEqual(self.held_http("POST", review_page.SAVE_FAILURE_PATH, report.encode(),
                                            headers=headers), first)
        if list_saved:
            self.assertEqual((first[0], first[2]), (200, {"outcome": "saved", "words_saved": True}))
            self.assertEqual(investigation.records(morty.id), [])
            self.assertIs(the_list.load(keeper, item.id).state, the_list.ItemState.CLOSED)
            return
        self.assertEqual((first[0], first[2]["outcome"]), (200, "missing"))
        bug, = investigation.records(morty.id)
        self.assertEqual(first[2]["bug"], self.review_bug_link(bug))
        self.assertTrue(bug.question.endswith(words))
        self.assertEqual(the_list.load(keeper, item.id), item)

    def test_studio_question_returns_as_answered_and_mark_read_sends_words_once(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="layout-owner")
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = replace(case.submission_request(kind, owner.id), page="studio",
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff") as send):
            created = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(created.status, 200, created.body)
            sent = cast(dict[str, str], json.loads(created.body))
            key = sent["key"]
            working, = the_list.records(keeper.id)
            self.assertIs(working.state, the_list.ItemState.WORKING)
            self.assertEqual(working.log[-1].what, the_list.FieldChange("Updated", {"state": working.state}))
            self.assertNotIn(key, {entry["key"] for entry in review_page.build_snapshot(case.root).entries})
            origin = review_items.submission_origin(cache.get().records[key])
            assert isinstance(origin, new_item_dialog.ReviewSubmission)
            reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], request.request_id)
            self.assertTrue(change_page.answer_item(reply, "Use the wide layout.", origin.reply_token, case.status))
            answered, = the_list.records(keeper.id)
            self.assertEqual(answered.id, working.id)
            self.assertIs(answered.state, the_list.ItemState.ANSWERED)
            self.assertIsInstance(answered.unread_since, datetime)
            self.assertEqual(answered.log[-1].what, the_list.FieldChange("Updated", {"state": answered.state}))
            self.assertEqual(sum(isinstance(entry.what, the_list.ReturnedAnswer) for entry in answered.log), 1)
            prefix, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, answered),
                                                         list_page.form_secret(self.server.root))
            words = "I will use that layout."
            body = urlencode({"keeper": keeper.id, "id": answered.id, "request": prefix, "token": token,
                              "action": "read", "words": words, "until": ""})
            send.reset_mock()
            old_request, old_token = list_page.signed_item_request(list_page.ListRecord(keeper.id, working),
                                                                  list_page.form_secret(self.server.root))
            stale_body = urlencode({"keeper": keeper.id, "id": working.id, "request": old_request,
                                    "token": old_token, "action": "read", "words": words, "until": ""})
            self.assertEqual(self.post(studio_page.PAGE_PATH, stale_body)[0], 400)
            send.assert_not_called()
            for _ in range(2):
                status, response = self.post(studio_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
                self.assertEqual(status, 200, response)
                result = cast(dict[str, object], json.loads(response))
                self.assertIs(result["words_saved"], True)
                self.assertEqual(result["item_state"], "Closed")
                send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
            send.assert_called_once_with(owner.id, change_page.SENDER, words)
            closed = the_list.load(keeper.id, answered.id)
            self.assertIs(closed.state, the_list.ItemState.CLOSED)
            self.assertEqual(closed.closing_words, "Read by nate")
            self.assertEqual(the_list.unread_answer_ids(closed), frozenset())
            self.assertEqual(sum(isinstance(entry.what, the_list.FieldChange) and entry.what.action == "Closed"
                                 for entry in closed.log), 1)

    def test_studio_followup_keeps_two_replies_unread_under_questions(self) -> None:
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        item = self.working_studio_question(keeper.id, owner.id)
        status = self.server.delivery_status
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              redirect_stdout(StringIO())):
            for words in ("Which width fits?", "Which margin fits?"):
                request = the_list.PageRequest(uuid4().hex, "question", words)
                change_page.deliver(the_list.ask_question(keeper.id, item.id, request, status), status)
            with patch.object(staff, "caller_identity", return_value=keeper.current_session):
                for question, words in (("Q1", "Use 800 pixels."), ("Q2", "Use 16 pixels.")):
                    self.assertEqual(the_list.main(["answer", item.id, "--question", question, "--text", words]), 0)
            answered = the_list.load(keeper.id, item.id)
            self.assertEqual(the_list.unread_answer_ids(answered), {"Q1", "Q2"})
            followup = the_list.PageRequest(uuid4().hex, "question", "What fits on a phone?")
            change_page.deliver(the_list.ask_question(keeper.id, item.id, followup, status), status)
        pending = the_list.load(keeper.id, item.id)
        self.assertEqual(the_list.unread_answer_ids(pending), {"Q1", "Q2"})
        self.assertEqual(self.list_filter_markup("?show=answers")[0], [])
        self.assertEqual(self.list_filter_markup("?show=questions")[0], [str(item.number)])
        read = the_list.mark_read(keeper.id, item.id, source=the_list.PAGE_SOURCE)
        self.assertEqual(the_list.unread_answer_ids(read), frozenset())
        self.assertTrue(the_list.has_open_followup(read))

    def test_studio_asks_two_followups_on_the_same_answered_item(self) -> None:
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        item = self.working_studio_question(keeper.id, owner.id)
        server_status = self.server.delivery_status
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        marked = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
        with (patch.object(change_page, "send_question", return_value=question_outcome()) as send,
              redirect_stdout(StringIO())):
            initial_words = "Which layout fits?"
            initial = the_list.PageRequest(uuid4().hex, "question", initial_words)
            change_page.deliver(the_list.ask_question(keeper.id, item.id, initial, server_status), server_status)
            answers = ("Use a wide layout.", "Use 800 pixels.", "Use 600 pixels on a phone.")
            questions = (initial_words, "Which width fits?", "What fits on a phone?")
            for index, answer in enumerate(answers):
                answerer = keeper if index == 0 else owner
                with patch.object(staff, "caller_identity", return_value=answerer.current_session):
                    self.assertEqual(the_list.main(["answer", item.id, "--question", f"Q{index + 1}", "--text", answer]), 0)
                answered = the_list.load(keeper.id, item.id)
                self.assertIs(answered.state, the_list.ItemState.ANSWERED)
                self.assertEqual(self.list_filter_markup("?show=answers")[0], [str(item.number)])
                if index + 1 == len(questions):
                    break
                route = the_list.ListQuestionRouting(staff.snapshot()).followup_receiver(owner.id)
                request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, answered),
                    list_page.form_secret(self.root), ask_signature=route.signature)
                body = urlencode({"keeper": keeper.id, "id": item.id, "request": request, "token": token,
                                  "action": "question", "words": questions[index + 1], "until": ""}).encode()
                status, hold, fields = self.held_http("POST", studio_page.PAGE_PATH, body, headers=marked)
                self.assertEqual((status, hold), (202, "held"), fields)
                endpoint = f"{send_hold.HOLD_PATH}/{fields['hold']}"
                self.assertEqual(the_list.load(keeper.id, item.id), answered)
                if index == 0:
                    self.assertEqual(self.held_http("POST", endpoint + "/undo")[0], 200)
                    self.assertEqual(the_list.load(keeper.id, item.id), answered)
                    status, _, fields = self.held_http("POST", studio_page.PAGE_PATH, body, headers=marked)
                    self.assertEqual(status, 202, fields)
                    endpoint = f"{send_hold.HOLD_PATH}/{fields['hold']}"
                self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
                status, _, saved = self.held_http("GET", endpoint)
                self.assertEqual((status, saved.get("open_followup")), (200, "true"), saved)
                self.assertEqual(self.list_filter_markup("?show=answers")[0], [])
                self.assertEqual(self.list_filter_markup("?show=questions")[0], [str(item.number)])
                self.assertEqual(send.call_args.args[0], owner.id)
            self.assertEqual(send.call_count, 3)
        saved_item, = the_list.records(keeper.id)
        self.assertEqual(saved_item.id, item.id)
        detail = list_page.action_state(keeper.id, saved_item, status=server_status, include_detail=True).get("detail_html", "")
        positions = [detail.index(words, detail.index('data-question="Q1"'))
                     for exchange in zip(questions, answers, strict=True) for words in exchange]
        self.assertEqual(positions, sorted(positions))
        for index in range(1, 4):
            self.assertIn(f'data-log-index="Q{index}-answered"', detail)

    def test_studio_question_moves_to_answered_after_unlink(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="layout-owner")
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = replace(case.submission_request(kind, owner.id), page="studio",
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            created = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(created.status, 200, created.body)
        sent = cast(dict[str, str], json.loads(created.body))
        key = sent["key"]
        origin = review_items.submission_origin(cache.get().records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        working, = the_list.records(keeper.id)
        self.assertIs(working.state, the_list.ItemState.WORKING)
        question = the_list.NativeQuestionItem(the_list.QuestionItemKind.FROM_NATE,
                                               f"submission/question/{request.request_id}")
        self.assertEqual(working.native_question, question)
        _ = the_list.unlink(keeper.id, working.id, (key,), source="nate")
        reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], request.request_id)
        self.assertTrue(change_page.answer_item(reply, "Use the wide layout.", origin.reply_token, case.status))
        answered, = the_list.records(keeper.id)
        self.assertEqual((answered.id, answered.reviews, answered.native_question), (working.id, (), question))
        self.assertIs(answered.state, the_list.ItemState.ANSWERED)
        self.assertTrue(the_list.unread_answer_ids(answered))

    def working_studio_question(self, keeper: staff.StaffId, owner: staff.StaffId) -> the_list.ListItem:
        key = "submission/question/studio-workflow"
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which layout?", datetime.now(timezone.utc),
            list_exchange.Nate.USER, owner, list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=owner, members=staff.snapshot())
        self.assertEqual(row.keeper, keeper)
        return the_list.load(keeper, f"L{row.number}")

    def test_studio_marks_a_second_linked_question_read_without_closing_the_item(self) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        item = self.working_studio_question(keeper.id, keeper.id)
        question = review_submissions.submit(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, keeper.id))
        key = review_items.submission_review_key(question)
        _ = the_list.link(keeper.id, item.id, (key,), source="nate")
        words = "Use the links on the right."
        self.assertTrue(change_page.answer_item(question.key, words, question.details.reply_token, case.status))
        snapshot = review_page.build_snapshot(case.root)
        self.assertNotIn(key, {entry["key"] for entry in snapshot.entries})
        current = the_list.load(keeper.id, item.id)
        self.assertIs(current.state, the_list.ItemState.WORKING)
        self.assertEqual(current.native_question, item.native_question)
        answer, = the_list.unread_answer_ids(current)
        self.assertEqual(answer, the_list.ReturnedAnswerId(f"submission/question/{question.request_id}", "followup:1"))
        page = self.request(f"{studio_page.PAGE_PATH}?show=answers")
        self.assertEqual(page.status, 200, page.body)
        summary = re.search(rb'<tbody data-list-item[^>]*data-state="Working"[^>]*>', page.body)
        assert summary is not None
        self.assertNotIn(b" hidden", summary[0])
        self.assertIn(b'<small data-new-answer>New answer</small>', page.body)
        self.assertIn(b'value="read">Mark read</button>', page.body)
        prefix, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, current),
                                                     list_page.form_secret(self.server.root))
        body = urlencode({"keeper": keeper.id, "id": item.id, "request": prefix, "token": token,
                          "action": "read", "words": "", "until": ""})
        status, response = self.post(studio_page.PAGE_PATH, body)
        self.assertEqual(status, 200, response)
        saved = the_list.load(keeper.id, item.id)
        self.assertEqual((saved.state, saved.native_question), (item.state, item.native_question))
        self.assertFalse(the_list.unread_answer_ids(saved))
        self.assertFalse(change_page.answer_item(question.key, words, question.details.reply_token, case.status))
        self.assertEqual(the_list.load(keeper.id, item.id), saved)

    def test_question_state_rejects_ordinary_close_remove_and_update(self) -> None:
        keeper = self.configure_list_keeper()
        item = self.working_studio_question(keeper.id, keeper.id)
        with self.assertRaisesRegex(the_list.ListError, "Only the asker can close this question"):
            _ = the_list.close(keeper.id, item.id, "Cancel the work.", source="fixture")
        with self.assertRaisesRegex(the_list.ListError, "You cannot set a question's state directly"):
            _ = the_list.update(keeper.id, item.id, {"state": the_list.ItemState.DONE}, source="fixture")
        prefix, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
        body = urlencode({"keeper": keeper.id, "id": item.id, "request": prefix, "token": token,
                          "action": "remove", "words": "", "until": ""})
        page = list_page.render(self.root, include_counts=False)
        self.assertNotIn(b'<button name="action" value="remove">Remove</button>', page)
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            code, response = self.post(studio_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
        self.assertEqual(code, 400, response)
        self.assertIn(b"You cannot remove a question.", response)
        self.assertEqual(the_list.load(keeper.id, item.id), item)

    def test_question_ask_and_tell_use_their_own_signed_recipients_on_retry(self) -> None:
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        producer = fixture_member("producer", name="layout-producer")
        item = self.working_studio_question(keeper.id, owner.id)
        item = the_list.update(keeper.id, item.id, {"producer": producer.id}, source="fixture")
        status = change_page.DeliveryStatus(self.root)
        with patch.object(the_list.ListQuestionRouting, "_available", return_value=True):
            page = list_page.render(self.root, include_counts=False)
            entry = list_page.ListRecord(keeper.id, item)
            secret = list_page.form_secret(self.root)
            route = the_list.ListQuestionRouting(staff.snapshot()).receiver(keeper.id, producer.id)
            ask, ask_token = list_page.signed_item_request(entry, secret, ask_signature=route.signature)
            tell, tell_token = list_page.signed_item_request(entry, secret)
        self.assertIn(b'value="question" disabled>Ask layout-producer</button>', page)
        self.assertIn(b'value="tell" disabled>Tell layout-owner</button>', page)
        self.assertIn(b'aria-label="Your words"', page)
        common = {"keeper": keeper.id, "id": item.id, "until": ""}
        ask_body = urlencode({**common, "request": ask, "token": ask_token,
                              "action": "question", "words": "Which size fits?"})
        tell_body = urlencode({**common, "request": tell, "token": tell_token,
                               "action": "tell", "words": "The 800 pixel layout fits."})
        with (patch.object(change_page, "send_question", return_value=question_outcome()) as ask_send,
              patch.object(the_list.ListQuestionRouting, "_available", return_value=True)):
            list_page.deliver(list_page.submit(self.root, ask_body, status))
            _ = the_list.update(keeper.id, item.id, {"producer": keeper.id}, source="fixture")
            list_page.deliver(list_page.submit(self.root, ask_body, status))
        ask_send.assert_called_once()
        self.assertEqual(ask_send.call_args.args[0], producer.id)
        with capture_sender("send_to_staff") as tell_send:
            for _ in range(2):
                list_page.deliver(list_page.submit(self.root, tell_body, status))
        tell_send.assert_called_once()
        self.assertEqual(tell_send.call_args.args[0], owner.id)
        saved = the_list.load(keeper.id, item.id)
        self.assertEqual(saved.questions[0].recipient_id(keeper.id), producer.id)
        self.assertEqual(the_list.feedback_requests(saved)[tell].recipient, owner.id)

    def test_review_card_shows_only_the_unfiled_answer(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="layout-owner")
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        item = the_list.add(keeper.id, "Select a layout", owner=owner.id, source="nate", changes={})
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = case.submission_request(kind, owner.id)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            created = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(created.status, 200, created.body)
        sent = cast(dict[str, str], json.loads(created.body))
        key = sent["key"]
        _ = the_list.link(keeper.id, item.id, (key,), source="nate")
        question = cache.get().records[key].source
        assert isinstance(question, review_items.QuestionSource)
        origin = review_items.submission_origin(cache.get().records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        older = "The old layout reply stays in Review."
        older_reply = review_events.ReviewLog(datetime.now(timezone.utc) - timedelta(days=1), owner.id, "Answer: " + older)
        record = question.record
        log = review_events.decode(record.item.get("review_log", ""))
        record = replace(record, item={**record.item, "review_log": review_events.encode((older_reply, *log))})
        update_registration.write_question_record(record)

        reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], request.request_id)
        words = "Use the compact layout on narrow screens."
        self.assertTrue(change_page.answer_item(reply, words, origin.reply_token, case.status))
        snapshot = review_page.build_snapshot(case.root)
        self.assertIn(key, {row["key"] for row in snapshot.entries})
        self.assertIn(b'<button type="button" hidden id="filter-type-question"', snapshot.page)
        self.assertIn(b'<button type="button" hidden id="filter-type-response"', snapshot.page)
        handoff = snapshot.records[key].exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertEqual(handoff.exchange_ids, {"followup:1"})
        self.assertEqual(len(handoff.answer_events), 1)
        page = list_page.render(case.root, include_counts=False)
        log_html = page.partition(b'class="list-log-scroll"')[2].partition(b'</ol>')[0]
        self.assertEqual(log_html.count(words.encode()), 1)
        card = snapshot.body(key, view=review_page.ReviewBodyView.CARD)
        self.assertIn(older.encode(), card)
        self.assertFalse(words.encode() in card, "The Review card repeats the filed reply.")

        followup = "Which layout works on wide screens?"
        with capture_sender("send_to_staff"):
            delivery, _ = review_page.submit(case.root, case.body(key, "question", followup), case.status)
            assert isinstance(delivery, change_page.MessageDelivery)
            change_page.deliver(delivery, case.status)
        waiting = review_page.build_snapshot(case.root)
        self.assertIs(waiting.records[key].state, review_items.ReviewState.WAITING)
        card = waiting.body(key, view=review_page.ReviewBodyView.CARD)
        self.assertIn(older.encode(), card)
        self.assertIn(followup.encode(), card)
        self.assertFalse(words.encode() in card, "The Waiting card repeats the filed reply.")

    def test_filed_native_pair_hides_its_log_copy_and_keeps_the_unmatched_reply(self) -> None:
        from scripts.review_links import answer_sources

        case = self.review_fixture()
        key = case.question()
        source = review_page.build_snapshot(case.root).records[key].source
        assert isinstance(source, review_items.QuestionSource)
        members = staff.snapshot()
        keeper = record_store.list_keeper(conf.read("console"), members)
        assert keeper is not None
        item = the_list.add(keeper.id, "Select a layout", owner=source.record.owner, source="nate", changes={})
        _ = the_list.link(keeper.id, item.id, (key,), source="nate")
        answered_at = datetime.now(timezone.utc)
        unmatched = review_events.ReviewLog(answered_at - timedelta(minutes=1), source.record.owner,
                                            "Answer: Keep the existing menu.")
        words = "Use the compact layout."
        record = replace(source.record, item={**source.record.item,
            "followups": [{"followup": "Which layout works?", "reply": words, "replied_at": answered_at.isoformat()}],
            "answered_at": answered_at.isoformat(), "review_log": review_events.encode((unmatched,))})
        update_registration.write_question_record(record)
        before = review_page.build_snapshot(case.root)
        self.assertIn(words.encode(), before.body(key))

        answer_sources.file_saved_question(record, members)
        after = review_page.build_snapshot(case.root)
        current = after.records[key]
        handoff = current.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertFalse(handoff.answer_events)
        self.assertTrue(current.unread_answer)
        card = after.body(key)
        self.assertIn(unmatched.words.encode(), card)
        self.assertNotIn(words.encode(), card)
        saved = the_list.load(keeper.id, item.id)
        returned, = (entry.what for entry in saved.log if isinstance(entry.what, the_list.ReturnedAnswer))
        self.assertEqual(returned.words, words)

    def test_review_answer_returns_to_the_linked_list_log_once(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="layout-owner")
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = replace(case.submission_request(kind, owner.id), page="list", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            created = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(created.status, 200, created.body)
        sent = cast(dict[str, str], json.loads(created.body))
        key = sent["key"]
        item, = the_list.records(keeper.id)
        self.assertEqual((item.number, item.reviews), (sent["list_number"], (key,)))
        _ = the_list.park(keeper.id, item.id, the_list.ParkUntilDelivered.DELIVERED, source="nate")
        origin = review_items.submission_origin(cache.get().records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], origin.request_id)
        words = "Use the compact layout on narrow screens."

        def fail_receipt(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("Could not save the List receipt.")
            atomic_file.write_text_atomic(path, text, new_file_mode=new_file_mode)

        with patch.object(the_list, "write_text_atomic", side_effect=fail_receipt), redirect_stderr(StringIO()) as errors:
            self.assertTrue(change_page.answer_item(reply, words, origin.reply_token, case.status))
        self.assertIn("Could not save the List receipt.", errors.getvalue())
        first, = the_list.records(keeper.id)
        self.assertEqual(first.id, item.id)
        self.assertIs(first.state, the_list.ItemState.ANSWERED)
        self.assertIs(first.parked_until, the_list.ParkUntilDelivered.DELIVERED)
        exchange, = first.filed_exchanges
        answer_id = the_list.ReturnedAnswerId(exchange.source_key, exchange.exchange_id)
        saved_answer, = (entry for entry in first.log if isinstance(entry.what, the_list.ReturnedAnswer))
        self.assertEqual((saved_answer.what, saved_answer.source), (the_list.ReturnedAnswer(answer_id, words), owner.id))

        destination = investigation.ListDestination(keeper.id, item.number)
        self.assertFalse(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)))
        snapshot = review_page.build_snapshot(case.root)
        self.assertIn(key, {row["key"] for row in snapshot.entries})
        self.assertTrue(snapshot.records[key].unread_answer)
        self.assertIn(words.encode(), snapshot.body(key))
        self.assertEqual(snapshot.filed_item_url(case.root, key), "")
        target = review_page.report_url(destination)
        page = list_page.render(case.root, include_counts=False, query="show=needs-me")
        self.assertRegex(page, rb'<tbody data-list-item[^>]*data-unread-answer="true"[^>]*><tr')
        self.assertIn(b'<small data-new-answer>New answer</small>', page)
        log = page.partition(b'class="list-log-scroll"')[2].partition(b'</ol>')[0]
        self.assertRegex(log, rb'<strong>Answer</strong>[^<]*<small>[^<]*<span[^>]*>layout-owner</span>')
        self.assertEqual(log.count(words.encode()), 1)
        questions = page.partition(b'<h3>Answer from ')[2].partition(b'<div data-list-item-content')[0]
        self.assertEqual(questions.count(words.encode()), 1)
        self.assertEqual(page.count(words.encode()), 2)

        self.assertFalse(change_page.answer_item(reply, words, origin.reply_token, case.status))
        self.assertEqual(the_list.load(keeper.id, item.id), first)
        self.assertEqual(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)), {exchange})
        snapshot, _ = cache.publish_record(cache.get(), key)
        self.assertNotIn(key, {row["key"] for row in snapshot.entries})
        self.assertEqual(snapshot.filed_item_url(case.root, key), target)

        read = the_list.mark_read(keeper.id, item.id, source=the_list.PAGE_SOURCE)
        self.assertFalse(change_page.answer_item(reply, words, origin.reply_token, case.status))
        self.assertEqual(the_list.load(keeper.id, item.id), read)
        self.assertEqual(the_list.unread_answer_ids(read), frozenset())
        self.assertIs(read.state, the_list.ItemState.CLOSED)
        self.assertIs(read.parked_until, the_list.NoTimestamp.UNSET)
        self.assertEqual(read.closing_words, "Read by nate")
        query = urlencode({"item-state": item.id, "keeper": keeper.id})
        response = self.request(f"{studio_page.PAGE_PATH}?{query}")
        self.assertEqual(response.status, 200, response.body)
        body = cast(list_page.SavedActionState, json.loads(response.body))
        self.assertIs(body.get("detail_closed"), True)
        self.assertEqual(body.get("unread_answer"), "false")
        detail = body.get("detail_html", "")
        self.assertNotIn('<small data-new-answer>New answer</small>', detail)
        self.assertEqual(detail.count(words), 2)

    def test_proposal_reply_retry_saves_the_missing_list_receipt(self) -> None:
        case = self.review_fixture()
        document = case.fixture.production.parent / "producer.md"
        _ = document.write_text(f"# Producer\n- **Proposals:** {document.parent / 'producer-proposals'}\n")
        owner = fixture_member("producer", name="layout-owner", doc=staff.LiveDoc(local_machine(), document))
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        kind = new_item_dialog.SubmissionKind.PROPOSAL
        request = replace(case.submission_request(kind, owner.id), page="list", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            created = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(created.status, 200, created.body)
        sent = cast(dict[str, str], json.loads(created.body))
        key = sent["key"]
        item, = the_list.records(keeper.id)
        self.assertEqual((item.number, item.reviews), (sent["list_number"], (key,)))
        with capture_sender("send_to_staff"):
            delivery, _ = review_page.submit(case.root, case.body(key, "question", "Which checks stay?"), case.status)
            assert isinstance(delivery, change_page.MessageDelivery)
            change_page.deliver(delivery, case.status)
        waiting = review_page.build_snapshot(case.root)
        origin = review_items.submission_origin(waiting.records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], origin.request_id)
        words = "Keep the layout checks."

        def fail_receipt(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("Could not save the List receipt.")
            atomic_file.write_text_atomic(path, text, new_file_mode=new_file_mode)

        with patch.object(the_list, "write_text_atomic", side_effect=fail_receipt), redirect_stderr(StringIO()) as errors:
            self.assertTrue(change_page.answer_item(reply, words, origin.reply_token, case.status))
        self.assertIn("Could not save the List receipt.", errors.getvalue())
        destination = investigation.ListDestination(keeper.id, item.number)
        first = the_list.load(keeper.id, item.id)
        exchange, = first.filed_exchanges
        self.assertEqual(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)), frozenset())
        answer, = (entry.what for entry in first.log if isinstance(entry.what, the_list.ReturnedAnswer))
        self.assertEqual(answer.words, words)
        snapshot = review_page.build_snapshot(case.root)
        self.assertIn(key, {row["key"] for row in snapshot.entries})
        self.assertTrue(snapshot.records[key].unread_answer)
        self.assertIn(words.encode(), snapshot.body(key))

        self.assertFalse(change_page.answer_item(reply, words, origin.reply_token, case.status))
        self.assertEqual(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)), {exchange})
        self.assertEqual(the_list.load(keeper.id, item.id), first)
        snapshot = review_page.build_snapshot(case.root)
        self.assertIn(key, {row["key"] for row in snapshot.entries})
        self.assertFalse(snapshot.records[key].unread_answer)
        self.assertNotIn(words.encode(), snapshot.body(key))

    def test_review_waits_for_directory_sync_and_list_commit_before_feature_closeout(self) -> None:
        case = self.review_fixture(changes=1, feature_project=True)
        key = 'page-owner/C1'
        self.propose_feature(key)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        listing = case.fixture.review_list
        intent = change_review.PendingVerdictCleanup.for_row(case.root, listing, 'C1')
        events: list[str] = []

        def commit(*_args: object, report_warning: Callable[[str], None]) -> None:
            events.append('commit')
            if events.count('commit') == 1:
                report_warning('The fixture commit failed.')

        def sync_directory(_folder: Path) -> None:
            events.append('sync')

        with (patch.object(change_review, 'sync_folder', side_effect=OSError('The fixture directory sync failed.')) as sync,
              patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_page, 'recover_pending', wraps=change_page.recover_pending) as recover,
              patch.object(change_page, 'send_to_staff') as send):
            status, body = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), key, 'works'))
            self.assertEqual(status, 503, body)
            self.assertEqual(case.fixture.proposal(key)['status'], 'open')
            self.assertTrue(intent.intent.exists())
            send.assert_not_called()
            recover.assert_called_once_with(case.status, only=replace(intent, verdict='works', feature_review=key))
            self.assertEqual(sync.call_args_list, [call(listing.parent)] * 3)
        with (patch.object(change_page, 'send_to_staff') as send,
              patch.object(change_review, 'sync_folder', side_effect=sync_directory),
              patch.object(change_review, '_commit', side_effect=commit)):
            change_page.recover_pending(change_page.DeliveryStatus(case.root))
            self.assertEqual(case.fixture.proposal(key)['status'], 'open')
            self.assertTrue(intent.intent.exists())
            send.assert_not_called()
            change_page.recover_pending(change_page.DeliveryStatus(case.root))
        self.assertEqual(events, ['sync', 'commit', 'sync', 'commit'])
        self.assertEqual(case.fixture.proposal(key)['status'], 'landed')
        self.assertFalse(intent.intent.exists())

    def test_review_alerts_once_when_a_durable_feature_closeout_is_permanently_blocked(self) -> None:
        case = self.review_fixture(changes=3, feature_project=True)
        def feature(command: str, title: str, *arguments: str) -> None:
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
                result = feature_log.main([command, '--project', 'claude', '--kind', 'feature',
                    '--title', title, '--summary', title, '--behavior', 'Each group starts at 1',
                    '--see', 'Numbers start at 1', '--link', ({'Old moves': '2', 'First revision': '3', 'Second revision': '4'}[title])*40,
                    '--evidence', 'The page test passes', '--completed', '2026-11-01', *arguments])
            self.assertEqual((result, errors.getvalue()), (0, ''))
        feature('add', 'Old moves')
        feature('propose', 'First revision', '--review', 'page-owner/C1', '--old', 'Old moves')
        feature('propose', 'Second revision', '--review', 'page-owner/C2', '--old', 'Old moves')
        self.propose_feature('page-owner/C3')
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        saved = [cache.save(case.card_body(cache.get(), key, 'works'), case.status)
                 for key in ('page-owner/C1', 'page-owner/C2', 'page-owner/C3')]
        first = saved[0].delivery
        assert isinstance(first, (change_page.MessageDelivery, change_page.NoMessageDelivery))
        _ = change_page.finish_verdict_cleanup(first, case.status)
        _ = feature_log.drop_review('page-owner/C3', 'The proposal was dropped.')
        alerts: list[tuple[staff.StaffId, str]] = []
        refused_states: list[str] = []

        def send(owner: staff.StaffId, _sender: str, message: str, **_options: str) -> None:
            if 'feature log failed' in message:
                alerts.append((owner, message))
                if 'already dropped' in message:
                    intent = change_review.PendingVerdictCleanup.for_row(case.root, case.fixture.review_list, 'C3')
                    refused_states.append(intent.load(intent.intent, intent.path.parent).feature_review)
                    raise RuntimeError('The fixture refused the closeout alert.')

        with patch.object(change_page, 'send_to_staff', side_effect=send), redirect_stderr(StringIO()) as errors:
            for _ in range(2):
                change_page.recover_pending(change_page.DeliveryStatus(case.root))
        self.assertEqual(case.fixture.proposal('page-owner/C1')['status'], 'landed')
        self.assertEqual(case.fixture.proposal('page-owner/C2')['status'], 'open')
        self.assertEqual(case.fixture.proposal('page-owner/C3')['status'], 'dropped')
        self.assertEqual(refused_states, [''])
        self.assertEqual(errors.getvalue().count('The fixture refused the closeout alert.'), 1)
        self.assertEqual(list(case.root.glob('.review-link-scratch-*')), [])
        self.assertEqual(len(alerts), 2)
        assert isinstance(case.fixture.unit.parent, staff.ReportsTo)
        for row, reason in (('C2', 'old note old moves is not live'), ('C3', 'already dropped')):
            matching = [(owner, message) for owner, message in alerts if row in message]
            self.assertEqual(len(matching), 1)
            self.assertEqual(matching[0][0], case.fixture.unit.parent.id)
            self.assertIn(reason, matching[0][1])

    def test_review_recovery_logs_the_saved_wait_supersession(self) -> None:
        case = self.review_fixture(changes=1)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        key = 'page-owner/C1'
        asked = cache.save(case.card_body(cache.get(), key, 'question', 'What changed?'), case.status).delivery
        assert isinstance(asked, change_page.MessageDelivery)
        question = case.status.slots(asked.page, 'C1').question
        assert isinstance(question, change_page.OpenQuestion)
        original = case.fixture.production
        event = f'Review {key}: works superseded the question {question.question_id} before the answer arrived.'
        parent = case.fixture.unit.parent
        assert isinstance(parent, staff.ReportsTo)
        owner = staff.snapshot().by_id(parent.id)
        assert owner is not None
        listing = case.fixture.review_list
        # Recreate a saved verdict and its legacy cleanup record.
        cleanup = replace(change_review.PendingVerdictCleanup.for_row(case.root, listing, 'C1'),
                          verdict='works', superseded_wait=event,
                          wait_log=change_review.WaitSupersessionDestination(
                              owner.id, read_new_production(original, owner.name)))
        cleanup.save()
        saved = change_review.save_verdict(listing, 'C1', 'works', original, cleanup=cleanup, superseded=event)
        self.assertIsInstance(saved, change_review.VerdictSaved)
        moved_doc = case.fixture.temporary / 'destination.md'
        _ = moved_doc.write_text(original.read_text().replace('progress.log', 'destination.log'))
        destination = fixture_member('showrunner', name='destination', doc=staff.LiveDoc(local_machine(), moved_doc))
        with patch.object(change_page, 'log_wait_supersession', side_effect=OSError('The log is unavailable.')):
            _ = change_page.finish_saved_verdict(cleanup, case.status)
        self.assertTrue(cleanup.intent.exists())
        _ = staff.move(case.fixture.unit.id, staff.ReportsTo(destination.id))
        _ = original.write_text(original.read_text().replace('progress.log', 'renamed.log'))
        with patch.object(change_page, 'send_to_staff'):
            for _ in range(2):
                change_page.recover_pending(change_page.DeliveryStatus(case.root))
        log_path = case.fixture.repo / 'progress.log'
        log = log_path.read_text() if log_path.exists() else ''
        self.assertEqual(log.count(event), 1)
        self.assertFalse((case.fixture.repo / 'destination.log').exists())
        self.assertFalse((case.fixture.repo / 'renamed.log').exists())

    def test_selected_change_returns_the_shared_handoff_refusal(self) -> None:
        case = self.review_fixture(changes=2)
        listing = case.fixture.review_list
        production = case.fixture.production
        token = 'stale-selection'
        folder = self.root / 'z12345'
        folder.mkdir()
        manifest: change_page.PageManifest = {"review_list": str(listing), "production": str(production),
                                              "rows": ["C1", "C2"], "token": token}
        _ = (folder / change_page.MANIFEST).write_text(json.dumps(manifest), encoding='utf-8')
        _ = change_review.record_verdict(listing, 'C1', 'works', date(2026, 11, 21), production)
        page = change_page.page_at(self.root, '/z12345/changes.html')
        _ = case.status.begin(page, 'C2', 'validation', 'Check the proof.')
        claim = case.status.path(page, 'C2')
        before = (listing.read_bytes(), claim.read_bytes(), case.fixture.messages[:])

        with patch.object(self.server, 'delivery_status', case.status):
            for row, reason in (('C1', 'this row already has a saved answer'), ('C2', change_page.WITH_SHOWRUNNER)):
                with self.subTest(row=row):
                    status, body = self.post('/z12345/changes.html', urlencode({
                        'row': row, 'token': token, 'outcome': 'validate', 'feedback': ''}))
                    self.assertEqual(status, 400, body)
                    self.assertIn(page_frame.action_failure('change-save-failure', f'Not saved: {reason}').encode(), body)
        self.assertEqual((listing.read_bytes(), claim.read_bytes(), case.fixture.messages), before)

    def test_review_refuses_a_verdict_while_a_change_is_validating(self) -> None:
        case = self.review_fixture(changes=1)
        key = 'page-owner/C1'
        _ = review_page.submit(case.root, case.body(key, 'validate', 'Check the change.'), case.status)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        listing = case.fixture.review_list
        claim = change_routing.delivery_path(case.root, listing, 'C1')
        before = (listing.read_bytes(), claim.read_bytes(), dict(case.status.request_attempts))
        snapshot = cache.get()
        revision = review_page.record_revision(snapshot.records[key], snapshot.assets)
        request = case.body(key, 'works') + '&' + urlencode({'revision': revision})
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_review, 'prepared_replacement') as prepare):
            status, body = self.post(review_page.PAGE_PATH, request)
        prepare.assert_not_called()
        self.assertEqual(status, 400, body)
        self.assertIn(change_page.WITH_SHOWRUNNER.encode(), body)
        self.assertEqual((listing.read_bytes(), claim.read_bytes(), case.status.request_attempts), before)
        self.assertEqual(cache.get().records[key].state, review_items.ReviewState.VALIDATING)
        self.assertEqual(list(case.root.glob('.review-link-scratch-*')), [])

    def test_validating_ask_returns_the_saved_body_and_delivery_state(self) -> None:
        case = self.review_fixture(changes=1)
        key = 'page-owner/C1'
        _ = review_page.submit(case.root, case.body(key, 'validate', 'Check the change.'), case.status)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        started, release = threading.Event(), threading.Event()

        def send(_delivery: change_page.MessageDelivery, _status: change_page.DeliveryStatus) -> None:
            started.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))

        request = case.card_body(cache.get(), key, 'question', 'Which check passed?')
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_page, 'deliver', side_effect=send)):
            try:
                code, body = self.post(review_page.PAGE_PATH, request, wait_for_delivery=False)
                self.assertEqual(code, 200, body)
                result = cast(dict[str, object], json.loads(body))
                self.assertIn('Which check passed?', cast(str, result['detail_html']))
                self.assertIs(result['words_saved'], True)
                self.assertIs(result['delivery_pending'], True)
                version_path = review_page.PAGE_PATH + '?' + urlencode({'version': '1', 'delivery': result['delivery']})
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                pending = cast(dict[str, object], json.loads(self.request(version_path).body))
                self.assertIs(pending['delivery_pending'], True)
            finally:
                release.set()
                self.assertTrue(self.review_posts.wait_until_none_run())
            settled = cast(dict[str, object], json.loads(self.request(version_path).body))
            self.assertIs(settled['delivery_pending'], False)

    def test_review_body_serves_the_validating_question_in_both_card_views(self) -> None:
        case = self.review_fixture(changes=1)
        key = 'page-owner/C1'
        _ = review_page.submit(case.root, case.body(key, 'validate', 'Check the change.'), case.status)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with patch.object(self.server, 'review_cache', cache):
            table = self.request(review_page.PAGE_PATH + '?' + urlencode({'body': key}))
            card = self.request(review_page.card_url(key))
            missing = self.request(review_page.card_url('missing/key'))
        self.assertEqual(table.status, 200)
        self.assertEqual(card.status, 200)
        self.assertIn(b'<template data-card-body><div class="list-panel review-panel change">', card.body)
        for body in (table.body, card.body):
            self.assertIn(b'<h3>How to check</h3>', body)
            heading_match = re.search(rb'<div class="review-action-group">(<span>.*?</span>)<div>', body)
            assert heading_match is not None
            heading = ElementTree.fromstring(heading_match[1])
            self.assertEqual(''.join(heading.itertext()), 'Sends to page-owner')
            name = heading.find('span')
            assert name is not None
            self.assertEqual((name.get('data-color-text'), name.get('style')), ('role.showrunner', 'color:#a379fd'))
            self.assertIn(b'value="question">Ask a question</button>', body)
            self.assertNotIn(b'value="works"', body)
            self.assertNotIn(b'data-later-toggle', body.split(b'</template>', 1)[0])
        self.assertEqual(missing.status, 404)
        self.assertIn(b'role="alert"', missing.body)

    def test_review_recovery_isolates_unreadable_lists_and_releases_locks_before_cleanup(self) -> None:
        case = self.review_fixture(changes=3)
        listing = case.fixture.review_list
        unreadable = listing.with_name('change-review - unreadable.md')
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        recovered = change_page.DeliveryStatus(case.root)
        locks = (case.root/'.review-link-delivery.lock', listing.parent)
        events: list[str] = []
        read_text = Path.read_text

        def read(path: Path, *args: str, **kwargs: str) -> str:
            if path == unreadable:
                raise PermissionError('The unrelated Change list is unreadable.')
            return read_text(path, *args, **kwargs)

        def cleanup(path: Path, row: str) -> list[str]:
            self.assertEqual((path, row), (listing, 'C1'))
            for lock in locks:
                with self.subTest(lock=lock.name):
                    descriptor = os.open(lock, os.O_RDONLY)
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        os.close(descriptor)
            events.append('cleanup')
            return []

        def send(_recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            events.append('deliver')

        for row, condition in (('C1', 'locks'), ('C2', 'unreadable'), ('C3', 'intent alone')):
            with self.subTest(condition=condition):
                _ = cache.save(case.card_body(cache.get(), 'page-owner/'+row, 'works', 'The fixture passes.'), case.status)
                notice = StringIO()
                with patch.object(change_page, 'send_to_staff', side_effect=send), redirect_stderr(notice):
                    if condition == 'locks':
                        with patch.object(change_review, 'end_row_scratch', side_effect=cleanup):
                            change_page.recover_pending(recovered)
                        self.assertEqual(events, ['cleanup', 'deliver', 'deliver'])
                    else:
                        _ = unreadable.write_text('A fixture list.')
                        if condition == 'intent alone':
                            delivery = change_routing.delivery_path(case.root, listing, row)
                            delivery.unlink()
                            unreadable_reads = 0

                            def count_read(path: Path, *args: str, **kwargs: str) -> str:
                                nonlocal unreadable_reads
                                unreadable_reads += int(path == unreadable)
                                return read(path, *args, **kwargs)

                            with patch.object(Path, 'read_text', count_read), patch.object(
                                    change_review, 'end_row_scratch', return_value=[]) as clean:
                                change_page.recover_pending(recovered)
                            clean.assert_called_once_with(listing, row)
                            self.assertEqual(unreadable_reads, 0)
                        else:
                            with patch.object(Path, 'read_text', read), patch.object(
                                    change_review, 'end_row_scratch', return_value=[]) as clean:
                                change_page.recover_pending(recovered)
                            clean.assert_any_call(listing, row)
                            self.assertEqual(notice.getvalue().count('The unrelated Change list is unreadable.'), 1)
        self.assertEqual(list(case.root.glob('.review-link-scratch-*')), [])

    def test_review_restart_finishes_saved_verdict_cleanup_before_delivery(self) -> None:
        case = self.review_fixture(changes=1)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        key = 'page-owner/C1'
        events: list[str] = []

        def cleanup(path: Path, row: str) -> list[str]:
            self.assertEqual((path, row), (case.fixture.review_list, 'C1'))
            events.append('cleanup')
            return []

        def send(_recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            events.append('deliver')

        with patch.object(change_review, 'end_row_scratch', side_effect=cleanup):
            _ = cache.save(case.card_body(cache.get(), key, 'works', 'The fixture passes.'), case.status)
            self.assertEqual(events, [])
            self.assertNotIn(key, cache.get().records)
            self.assertEqual(len(list(case.root.glob('.review-link-scratch-*'))), 1)
            with patch.object(change_page, 'send_to_staff', side_effect=send):
                change_page.recover_pending(change_page.DeliveryStatus(case.root))
                change_page.recover_pending(change_page.DeliveryStatus(case.root))
        self.assertEqual(events, ['cleanup', 'deliver', 'deliver'])
        self.assertEqual(list(case.root.glob('.review-link-scratch-*')), [])

    def test_review_skips_one_change_when_its_delivery_record_is_unreadable(self) -> None:
        case = self.review_fixture(changes=2)
        key = 'page-owner/C1'
        _ = review_page.submit(case.root, case.body(key, 'question', 'What did you see?'), case.status)
        before = review_page.build_snapshot(case.root)
        self.assertEqual(before.records[key].state, review_items.ReviewState.WAITING)
        path = change_routing.delivery_path(case.root, case.fixture.review_list, 'C1')
        read_text = Path.read_text

        def read(source: Path, *args: str, **kwargs: str) -> str:
            if source == path:
                raise PermissionError('The fixture delivery record is unreadable.')
            return read_text(source, *args, **kwargs)

        with (patch.object(Path, 'read_text', read),
              self.assertLogs(review_items.__name__, level='WARNING') as log):
            snapshot = review_page.build_snapshot(case.root)
            repeated = review_page.build_snapshot(case.root)
            legacy_page = change_browser.render(change_page.ReviewBrowser('fixture'), case.status)
        self.assertIn(b'Unavailable sources', legacy_page)
        morty = the_list.producer_id(staff.snapshot(), 'morty')
        bug, = investigation.records(morty)
        self.assertEqual(bug.kind, investigation.InvestigationKind.BUG)
        self.assertIn('The fixture delivery record is unreadable.', bug.question)
        report, = the_list.records(morty)
        bug_key = review_items.investigation_record_key(bug)
        self.assertEqual(report.reviews, (bug_key,))
        self.assertEqual(log.output, [
            f'WARNING:{review_items.__name__}:Review source: Could not load {path} (C1): '
            + 'The fixture delivery record is unreadable.',
        ])
        self.assertEqual(snapshot.records.keys() - {bug_key}, before.records.keys() - {key})
        self.assertEqual(repeated.records.keys(), snapshot.records.keys())
        self.assertTrue(any('C1' in notice for notice in snapshot.notices), snapshot.notices)

    def test_review_snapshot_keeps_a_reply_to_a_question_without_an_id(self) -> None:
        case = self.review_fixture()
        key = case.question()
        path = case.question_path(key)
        lines = path.read_text().splitlines(keepends=True)
        index = next(index for index, line in enumerate(lines) if line.startswith('registration: '))
        fields = cast(update_registration.OutstandingItem, json.loads(lines[index].removeprefix('registration: ')))
        self.assertNotIn('review_id', fields)
        fields['followup'] = update_registration.PendingFollowup(text='Which layout works?', sent='2026-11-12T12:01')
        lines[index] = 'registration: '+json.dumps(fields)+'\n'
        _ = path.write_text(''.join(lines))
        self.assertFalse((investigation.state_root() / 'record-ids' / 'question.water').exists())
        record, = update_registration.selected_question_records([path], (), None)
        identities = update_registration.QuestionStaff.for_record(staff.snapshot())
        native_write = update_registration.write_question_record
        project = review_items.question_item
        replied = False

        def reply() -> None:
            nonlocal replied
            if not replied:
                replied = True
                update_registration.reply_record(record, 'The compact layout works.', 'builder-unit', identities=identities)

        def write(before: update_registration.QuestionRecord) -> None:
            if before.path == path:
                reply()
            native_write(before)

        def project_question(before: update_registration.QuestionRecord, members: staff.StaffSnapshot,
                             *, unowned: bool = False, zone: ZoneInfo | None = None) -> review_items.ReviewItem:
            if before.path == path:
                reply()
            return project(before, members, unowned=unowned, zone=zone)

        with patch.object(update_registration, 'write_question_record', write), patch.object(
                review_items, 'question_item', project_question):
            snapshot = review_page.build_snapshot(case.root)
        self.assertIn(key, snapshot.records)
        self.assertTrue(replied)
        current, = update_registration.selected_question_records([path], (), None)
        self.assertNotIn('followup', current.item)
        self.assertEqual(current.item.get('followups'), [{'followup':'Which layout works?',
                                                        'reply':'The compact layout works.'}])
        self.assertEqual(current.item.get('review_id'), 'Q1')

    def test_review_stale_waiting_question_refuses_after_owner_reply(self) -> None:
        case = self.review_fixture()
        key = case.question()
        path = case.question_path(key)
        _ = review_page.submit(case.root, case.body(key, 'question', 'Which case passed?'), case.status)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        stale = case.card_body(cache.get(), key, 'answer', 'Use that case.')
        record, = update_registration.selected_question_records([path], (), None)
        update_registration.answer_followup(record.item, 'The second case.')
        update_registration.write_question_record(record)
        before = path.read_bytes()
        with patch.object(self.server, 'review_cache', cache), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'):
            status, reply = self.post(review_page.PAGE_PATH, stale)
            self.assertEqual(status, 409, reply)
        self.assertEqual(path.read_bytes(), before)

    def test_review_rejects_an_unavailable_assignee_before_saving(self) -> None:
        case = self.review_fixture()
        proposal, efficiency = case.decisions()
        worker = fixture_member('worker', name='worker', parent=case.fixture.unit.id)
        wrapped = fixture_member('showrunner', name='wrapped',
                                 doc=staff.WrappedDoc(local_machine(), case.fixture.temporary / 'wrapped.md'))
        orphan = fixture_member('unit', name='without-showrunner', parent=wrapped.id)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_page, 'send_to_staff') as send):
            for key in (proposal, efficiency):
                item = snapshot.records[key]
                path = review_items.source_path(item)
                before = path.read_bytes()
                request = case.card_body(snapshot, key, 'approve')
                for assignee in ('unknown', worker.id, wrapped.id):
                    with self.subTest(key=key, assignee=assignee):
                        status, reply = self.post(review_page.PAGE_PATH, request+'&'+urlencode({'assignee': assignee}))
                        self.assertEqual(status, 400, reply)
                        self.assertIn(b'Choose a current showrunner or unit director.', reply)
                if key == proposal:
                    status, reply = self.post(review_page.PAGE_PATH, request+'&'+urlencode({'assignee': orphan.id}))
                    self.assertEqual(status, 400, reply)
                    self.assertIn(b'The selected unit director has no current parent showrunner.', reply)
                self.assertEqual(path.read_bytes(), before)
                current = review_items.read_current(case.root, item, staff.snapshot())
                self.assertEqual(current.state, item.state)
                self.assertEqual(current.log, item.log)
            send.assert_not_called()

    def test_review_shows_a_refused_unit_approval_without_saving(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        path = Path(proposal.removeprefix('proposal/'))
        before = path.read_bytes()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = case.card_body(cache.get(), proposal, 'approve')+'&'+urlencode({'assignee': case.fixture.unit.id})
        row = path.stem
        page = change_page.ReviewPage(path, path.parent, (row,), '')
        reason = 'The issue changed before approval.'
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(proposal_issue, 'write_issue', side_effect=proposal_issue.Refusal(reason)) as write,
              patch.object(change_page, 'send_to_staff') as send):
            status, reply = self.post(review_page.PAGE_PATH, request)
            self.assertEqual(status, 400, reply)
            fields = cast(dict[str, str], json.loads(reply))
            self.assertEqual(fields.keys(), {'reason', 'failure_attempt'})
            self.assertEqual(fields['reason'], reason)
            self.assertTrue(re.fullmatch(r'[0-9a-f]{32}', fields['failure_attempt']))
            write.assert_called_once()
            send.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(case.status.path(page, row).exists())
        self.assertFalse(case.status.request_attempts)

    def test_review_unit_approval_uses_the_parent_after_a_transfer(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        path = Path(proposal.removeprefix('proposal/'))
        previous_parent = fixture_member('showrunner', name='former-parent')
        current_parent = fixture_member('showrunner', name='current-parent')
        unit = fixture_member('unit', name='implementation', parent=previous_parent.id)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        request = case.card_body(snapshot, proposal, 'approve')+'&'+urlencode({'assignee': unit.id})
        issue_lock = proposal_issue.issue_lock

        @contextmanager
        def transfer_under_lock(target: Path) -> Generator[None]:
            with issue_lock(target):
                if target == path:
                    previous = staff.snapshot()
                    _ = staff.move(unit.id, staff.ReportsTo(current_parent.id))
                    with staff.supplied_snapshot(previous):
                        yield
                else:
                    yield

        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(proposal_issue, 'issue_lock', transfer_under_lock),
              patch.object(change_page, 'deliver')):
            status, reply = self.post(review_page.PAGE_PATH, request)
            self.assertEqual(status, 200, reply)
        saved = review_items.read_current(case.root, snapshot.records[proposal], staff.snapshot())
        assert isinstance(saved.source, review_items.ProposalSource)
        self.assertEqual(saved.source.record.value('unit'), unit.id)
        self.assertEqual(saved.source.record.value('approved_in'), current_parent.id)

    def test_review_rejects_the_old_form_after_a_new_revision_is_published(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        previous = cache.get()
        request = case.card_body(previous, proposal, 'approve')
        _ = review_page.submit(case.root, case.body(proposal, 'question', 'What changed?'), case.status)
        fresh, _ = cache.publish_record(previous, proposal)
        self.assertEqual(fresh.records[proposal].state, review_items.ReviewState.WAITING)
        with patch.object(self.server, 'review_cache', cache), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(
                review_actions, 'decision_action', return_value=(change_page.NoMessageDelivery(), 'approved')) as action:
            status, reply = self.post(review_page.PAGE_PATH, request)
            self.assertEqual(status, 409, reply)
            action.assert_not_called()
            reason = cast(dict[str, str], json.loads(reply))['reason']
            self.assertIn('changed', reason)

    def test_review_rejects_a_form_for_changed_text_in_the_same_state(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        previous = cache.get()
        request = case.card_body(previous, proposal, 'approve')
        path = Path(proposal.removeprefix('proposal/'))
        with patch.object(self.server, 'review_cache', cache), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(
                review_actions, 'decision_action', return_value=(change_page.NoMessageDelivery(), 'approved')) as action:
            first = self.request(review_page.card_url(proposal))
            self.assertEqual(first.status, 200)
            _ = path.write_text(path.read_text().replace('Run fewer checks.', 'Run a different check.'))
            status, reply = self.post(review_page.PAGE_PATH, request)
            self.assertEqual(status, 409, reply)
            action.assert_not_called()
            fresh = cache.get()
            self.assertEqual(fresh.records[proposal].state, previous.records[proposal].state)
            revision = review_page.record_revision(fresh.records[proposal], fresh.assets)
            self.assertNotIn(revision.encode(), first.body)
            card = self.request(review_page.card_url(proposal))
            self.assertEqual(card.status, 200)
            self.assertIn(b'Run a different check.', card.body)
            self.assertIn(f'name="revision" value="{revision}"'.encode(), card.body)
            table_body = self.request(review_page.PAGE_PATH + '?' + urlencode({'body': proposal, 'version': fresh.version}))
            self.assertEqual(table_body.status, 200)
            self.assertIn(b'Run a different check.', table_body.body)
            self.assertIn(f'name="revision" value="{revision}"'.encode(), table_body.body)
            status, reply = self.post(review_page.PAGE_PATH, case.card_body(fresh, proposal, 'approve'))
            self.assertEqual(status, 200, reply)
            action.assert_called_once()

    def test_review_returns_success_and_delivers_if_the_saved_record_cannot_be_read(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        snapshot = cache.get()
        request = case.card_body(snapshot, proposal, 'approve')
        complete = threading.Event()
        read = review_items.read_current
        record = read(case.root, snapshot.records[proposal], snapshot.members)
        deliver = change_page.deliver
        messages: list[str] = []

        def send(_recipient: staff.StaffId, _sender: str, message: str, **_options: str) -> None:
            messages.append(message)

        def deliver_then_signal(message: change_page.MessageDelivery | change_page.NoMessageDelivery,
                                status: change_page.DeliveryStatus) -> None:
            deliver(message, status)
            complete.set()

        self.addCleanup(cache.close)
        with patch.object(self.server, 'review_cache', cache), patch.object(
                self.server, 'delivery_status', case.status), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(
                cache, 'invalidate', wraps=cache.invalidate) as invalidate, patch.object(
                change_page, 'send_to_staff', side_effect=send), patch.object(
                change_page, 'deliver', side_effect=deliver_then_signal), patch.object(
                review_items, 'read_current', side_effect=[record, record,
                    OSError('The saved record cannot be read.')]):
            status, reply = self.post(review_page.PAGE_PATH, request)
            self.assertEqual(status, 200, reply)
            self.assertTrue(complete.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(len(messages), 1)
            self.assertIn('Approve accepts the proposed ranking', messages[0])
            self.assertFalse(case.status.request_attempts)
            invalidate.assert_called()
            self.assertIs(cache.get(), snapshot)
        cache.start()
        cache.synchronize()
        self.assertNotEqual(cache.get().version, snapshot.version)
        self.assertNotIn(proposal, cache.get().records)

    def test_review_keeps_a_verdict_after_cleanup_or_message_failure(self) -> None:
        case = self.review_fixture(changes=2)
        shot = case.fixture.temporary/'review.png'
        _ = shot.write_bytes(b'fixture image')
        image = image_store.register_change(shot)
        _ = change_review.edit_row(case.fixture.review_list, 'C1', change_review.KeepRowText(),
                                  datetime(2026, 11, 1).date(), case.fixture.production, image=image)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with patch.object(self.server, 'review_cache', cache), patch.object(
                self.server, 'delivery_status', case.status), patch.object(
                change_page, 'send_to_staff') as sent, patch.object(cache, 'invalidate', wraps=cache.invalidate) as invalidate:
            for finding, row, module, method in (
                    ('F033', 'C1', image_store, 'remove_change'),
                    ('F039', 'C2', change_page, 'review_message')):
                with self.subTest(finding=finding):
                    sent.reset_mock()
                    invalidate.reset_mock()
                    case.fixture.delivery_done.clear()
                    request = case.card_body(cache.get(), 'page-owner/'+row, 'works')
                    with patch.object(module, method, side_effect=PermissionError('The fixture step failed.')) as failed:
                        status, reply = self.post(review_page.PAGE_PATH, request)
                        self.assertEqual(status, 200, reply)
                        self.assertTrue(case.fixture.delivery_done.wait(TEST_HANG_GUARD_SECS))
                        failed.assert_called()
                    self.assertEqual(change_review.review_snapshot(case.fixture.review_list).reviewed[0]['#'], row)
                    sent.assert_called()
                    invalidate.assert_called()

    def test_review_retries_delivery_when_the_claim_fails_after_save(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        deliver = change_page.deliver
        retried = threading.Event()
        first_claim = True

        def fail_first_claim(delivery: change_page.MessageDelivery | change_page.NoMessageDelivery,
                             status: change_page.DeliveryStatus) -> None:
            nonlocal first_claim
            if first_claim:
                first_claim = False
                with patch.object(status, 'locked', side_effect=PermissionError('The claim failed.')):
                    deliver(delivery, status)
            else:
                deliver(delivery, status)
                retried.set()

        with patch.object(self.server, 'review_cache', cache), patch.object(
                self.server, 'delivery_status', case.status), patch.object(
                change_page, 'deliver', side_effect=fail_first_claim), patch.object(
                change_page, 'send_to_staff') as sent:
            status, reply = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), proposal, 'approve'))
            self.assertEqual(status, 200, reply)
            self.assertTrue(retried.wait(TEST_HANG_GUARD_SECS))
            sent.assert_called_once()
            self.assertFalse(case.status.request_attempts)
            self.assertNotIn(proposal, cache.get().records)

    def test_review_conflicts_when_proposal_rank_or_state_changes_or_the_asset_disappears(self) -> None:
        case = self.review_fixture()
        key, _ = case.decisions()
        path = Path(key.removeprefix('proposal/'))
        original = path.read_text()
        lock = proposal_issue.issue_lock
        read = proposal_issue.read_issue
        entered = threading.Event()

        @contextmanager
        def activate_before_lock(target: Path) -> Generator[None]:
            if target == path and not entered.is_set():
                entered.set()
                _ = target.write_text(original.replace('stage: backlog', 'stage: active')+'\n')
            with lock(target):
                yield

        def delete_before_asset_read(target: Path) -> str:
            if target == path:
                target.unlink(missing_ok=True)
            return read(target)

        with patch.object(self.server, 'delivery_status', case.status), patch.object(change_page, 'send_to_staff') as sent:
            for finding in ('F037', 'F040', 'F038'):
                with self.subTest(finding=finding):
                    sent.reset_mock()
                    case.fixture.delivery_done.clear()
                    _ = path.write_text(original)
                    cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
                    self.addCleanup(cache.close)
                    snapshot = cache.get()
                    request = case.card_body(snapshot, key, 'decline')
                    if finding == 'F037':
                        _ = path.write_text(original.replace('stage: backlog', 'stage: backlog\nbacklog_risk: ★★★'))
                    with patch.object(self.server, 'review_cache', cache), patch.object(proposal_issue, 'issue_lock',
                        side_effect=activate_before_lock if finding == 'F040' else lock), patch.object(
                            proposal_issue, 'read_issue', side_effect=delete_before_asset_read if finding == 'F038' else read):
                        status, reply = self.post(review_page.PAGE_PATH, request)
                    if status == 200:
                        self.assertTrue(case.fixture.delivery_done.wait(TEST_HANG_GUARD_SECS))
                    self.assertEqual(status, 409, reply)
                    sent.assert_not_called()
                    if finding == 'F040':
                        self.assertTrue(entered.is_set())
                        self.assertIn('stage: active', path.read_text())
                        self.assertNotIn('style_answer:', path.read_text())

    def test_review_rechecks_each_record_after_the_first_read(self) -> None:
        case = self.review_fixture(changes=1)
        question = case.question()
        report = case.legacy_investigation()
        change = 'page-owner/C1'
        investigation_key = f'investigation/{report.owner}/{report.id}'
        self.assert_stale_review_actions(case, (
            (change, 'works'), (change, 'question'), (change, 'validate'),
            (question, 'answer'), (investigation_key, 'read'), (question, 'later')))

        _, efficiency = case.decisions()
        config = Path(__file__).resolve().parents[2]/'config/nightly_review.conf'
        _ = shutil.copyfile(config, case.fixture.temporary/'config/nightly_review.conf')
        self.assert_stale_review_actions(case, ((efficiency, 'approve'), (efficiency, 'decline')))

    def assert_stale_review_actions(self, case: test_review_page.ReviewPageTests,
                                    scenarios: tuple[tuple[str, str], ...]) -> None:
        for key, outcome in scenarios:
            with self.subTest(key=key, outcome=outcome):
                cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
                try:
                    self.assert_conflict_after_a_new_later_time(case, cache, key, outcome)
                finally:
                    cache.close()
                    review_later.path().unlink(missing_ok=True)

    def assert_conflict_after_a_new_later_time(self, case: test_review_page.ReviewPageTests,
                                               cache: review_page.ReviewSnapshotCache, key: str, outcome: str) -> None:
        read = review_items.read_current
        until = datetime.fromisoformat('2031-12-01T18:30:00-05:00')
        snapshot = cache.get()
        request = case.card_body(snapshot, key, outcome, 'These words must stay unsaved.')
        if outcome == 'later':
            request += '&later=2099-01-01T12%3A00'
        changed = False
        path = review_items.source_path(snapshot.records[key])
        before = path.read_bytes()

        def insert_later_after_read(root: Path, item: review_items.ReviewItem,
                                    members: staff.StaffSnapshot, *, include_filed: bool = False,
                                    sources: list[Path] | None = None) -> review_items.ReviewItem:
            nonlocal changed
            current = read(root, item, members, include_filed=include_filed, sources=sources)
            if not changed:
                changed = True
                review_later.save(key, until)
            return current

        with patch.object(self.server, 'review_cache', cache), patch.object(
                self.server, 'delivery_status', case.status), patch.object(change_page, 'send_to_staff') as sent, patch.object(
                review_items, 'read_current', side_effect=insert_later_after_read):
            status, reply = self.post(review_page.PAGE_PATH, request)
            if status == 200:
                self.assertTrue(case.fixture.delivery_done.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(status, 409, reply)
            sent.assert_not_called()
        self.assertTrue(changed)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(review_later.times().get(key), until)
        self.assertEqual(cache.get().records[key].state, snapshot.records[key].state)

    def test_review_accepts_later_on_an_open_question(self) -> None:
        case = self.review_fixture()
        key = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        snapshot = cache.get()
        self.assertEqual(snapshot.records[key].state, review_items.ReviewState.OPEN)
        with patch.object(self.server, 'review_cache', cache), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'):
            status, reply = self.post(review_page.PAGE_PATH,
                case.card_body(snapshot, key, 'later')+'&later=2030-12-02T18%3A30')
            self.assertEqual(status, 200, reply)
            item = cache.get().records[key]
            self.assertEqual(item.state, review_items.ReviewState.OPEN)
            self.assertIsInstance(item.times.later, datetime)

            with self.subTest('Question log rollback'):
                path = review_items.source_path(item)
                prior_log = path.read_bytes()
                prior_deadline = review_later.path().read_bytes()
                note = 'Keep the previous deadline if this note rolls back.'
                sync = atomic_file.sync_folder
                failed = False

                def fail_question_sync(folder: Path) -> None:
                    nonlocal failed
                    if folder == path.parent and not failed:
                        self.assertIn(note, path.read_text(encoding='utf-8'))
                        failed = True
                        raise OSError('The Question directory sync failed.')
                    sync(folder)

                with patch.object(atomic_file, 'sync_folder', side_effect=fail_question_sync):
                    status, reply = self.post(review_page.PAGE_PATH,
                        case.card_body(cache.get(), key, 'later', note)+'&later=2030-12-03T18%3A30')
                self.assertTrue(failed)
                self.assertEqual(status, 503, reply)
                self.assertEqual(path.read_bytes(), prior_log)
                self.assertEqual(review_later.path().read_bytes(), prior_deadline)

    def test_review_shows_only_current_question_failures(self) -> None:
        case = self.review_fixture(changes=1)
        with patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")):
            report = case.investigation()
        investigation_key = f'investigation/{report.owner}/{report.id}'
        proposal, efficiency = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        for key in ('page-owner/C1', investigation_key, proposal, efficiency):
            with self.subTest(key=key):
                saved = cache.save(case.card_body(cache.get(), key, 'question', 'Which checks passed?'), case.status)
                assert isinstance(saved.delivery, change_page.MessageDelivery)
                with patch.object(change_page, 'send_to_staff', side_effect=ValueError('The fixture owner is offline.')):
                    change_page.deliver(saved.delivery, case.status)
                self.assertNotIn('question-delivery:'+key, cache.get().assets)
                cache.publish_delivery_result(key)
                current = cache.get()
                self.assertIn('Question not delivered.', current.assets['question-delivery:'+key])
                self.assertIn(b'data-question-delivery-failed', current.body(key))
                if key == investigation_key:
                    question = case.status.slots(saved.delivery.page, saved.delivery.row).question
                    assert isinstance(question, change_page.OpenQuestion)
                    self.assertIn(investigation_key, {entry["key"] for entry in current.entries})
                    _ = investigation.answer(report.owner, report.id, 'The smoke checks passed.',
                                             question_id=question.question_id)
                    cache.publish_delivery_result(investigation_key)
                    final = cache.get()
                    self.assertNotIn('question-delivery:'+investigation_key, final.assets)
                    self.assertNotIn(investigation_key, {entry["key"] for entry in final.entries})
                    keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
                    assert keeper is not None
                    row, = the_list.records(keeper.id)
                    pairs = [(exchange.question, exchange.answer.text) for exchange in row.filed_exchanges
                             if isinstance(exchange.answer, list_exchange.ExchangeAnswer)]
                    self.assertCountEqual(pairs, [(report.question, report.answer),
                                                  ("Which checks passed?", "The smoke checks passed.")])
                elif key in (proposal, efficiency):
                    self.assertNotIn('question-delivery:'+investigation_key, current.assets)

    def test_review_returns_conflict_for_a_deleted_investigation(self) -> None:
        case = self.review_fixture()
        report = case.investigation()
        key = f'investigation/{report.owner}/{report.id}'
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = case.card_body(cache.get(), key, 'read')
        (investigation.folder(report.owner)/(report.id+'.md')).unlink()
        with patch.object(self.server, 'review_cache', cache), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'):
            status, reply = self.post(review_page.PAGE_PATH, request)
            self.assertEqual(status, 409, reply)
            self.assertIn(b'no longer on the list', reply)
        self.assertNotIn(key, cache.get().records)

    def test_review_verdict_and_question_answer_read_only_the_selected_source(self) -> None:
        case = self.review_fixture(changes=2)
        question = case.question()
        other = case.question('A different question?')
        request, _ = review_page.submit(case.root, case.body('page-owner/C2', 'question', 'What did you see?'), case.status)
        assert isinstance(request, change_page.MessageDelivery)
        pending = case.status.slots(request.page, request.row).question
        assert isinstance(pending, change_page.OpenQuestion)
        _ = change_page.answer_item('page-owner/C2', 'The check passed.', pending.question_id, case.status)
        path = case.question_path(other)
        _ = path.write_text(path.read_text().replace('registration: {', 'registration: {bad'))
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        with patch.object(self.server, 'review_cache', cache), patch.object(self.server, 'delivery_status', case.status), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(change_page, 'deliver'), patch.object(
                change_browser, 'prepare', side_effect=AssertionError('A save scanned the Review stores.')), patch.object(
                review_items, 'read', side_effect=AssertionError('A save scanned the Review stores.')), patch.object(
                next_item, 'read_queue', side_effect=AssertionError('A save scanned another queue.')):
            for key, outcome in (('page-owner/C1', 'works'), (question, 'answer'), ('page-owner/C2', 'validate')):
                with self.subTest(key=key):
                    status, reply = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), key, outcome, 'Use this result.'))
                    self.assertEqual(status, 200, reply)

    def test_other_text_files_are_readable_as_utf8(self) -> None:
        text = "a report with no standard text extension — café\n"
        _ = (self.root / "report.log").write_text(text, encoding="utf-8")
        reply = self.request("/report.log")
        self.assertEqual(reply.status, 200)
        self.assertTrue(reply.content_type.startswith("text/"), reply.content_type)
        self.assertIn("charset=utf-8", reply.content_type)
        self.assertEqual(reply.body.decode("utf-8"), text)

    def head(self, path: str) -> tuple[int, dict[str, str], bytes]:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, {name.lower(): value for name, value in response.getheaders()}, response.read()
        finally:
            connection.close()

    def test_console_route_renders_current_navigation_at_one_fixed_address(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "REVIEW_LINKS_ROOT": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1",
            "STAFF_FILE": str(self.root.parent / "staff.json")})))
        _ = self.enterContext(patch.object(memory_feed, "page_url", return_value="/builds/memory_live.html", create=True))
        _ = self.enterContext(patch.object(aws_page, "page_url", return_value="/aws/aws_prices.html"))
        status, headers, body = self.head("/console/")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/html; charset=utf-8")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertIn("frame-src 'self'", headers["content-security-policy"])
        self.assertNotEqual(headers.get("x-frame-options"), "DENY")
        self.assertIn(b"<h1>Hana console</h1>", body)
        self.assertIn(b'data-url="/console/review.html" data-title="Review"', body)
        self.assertIn(b'href="?page=rebuilds" data-page="rebuilds"\ndata-url="/console/rebuilds.html"', body)
        self.assertTrue((self.root / change_page.CONSOLE_FOLDER / change_page.BROWSER_MANIFEST).is_file())
        for path in ("/console", "/console?page=questions"):
            with self.subTest(path=path):
                status, headers, _ = self.head(path)
                self.assertEqual((status, headers["location"]), (303, "/console/" + path[len("/console"):]))
        for path in ("/../console/", "/%2e%2e/console/", "/.review-link-console.html"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path).status, 404)

    def post(self, path: str, body: str, *, origin: str = "", headers: Mapping[str, str] | None = None,
             wait_for_delivery: bool = True) -> tuple[int, bytes]:
        review_post = path == review_page.PAGE_PATH
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            sent = {"Content-Type": "application/x-www-form-urlencoded"}
            if origin:
                sent["Origin"] = origin
            connection.request("POST", path, body, {**sent, **(headers or {})})
            response = connection.getresponse()
            content = response.read()
            if review_post and wait_for_delivery:
                self.assertTrue(self.review_posts.wait_until_none_run())
            return response.status, content
        finally:
            connection.close()

    def test_the_disks_measure_returns_its_state_and_sessions(self) -> None:
        from scripts.disks import disks_page, sessions

        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        _ = self.enterContext(patch.object(disks_page, "output_folder", return_value=self.root / "disks"))
        start = self.enterContext(patch.object(disks_page, "start_measure", return_value=disks_page.MeasureRequest(disks_page.MeasureStart.STARTED, 7)))
        folders: sessions.SessionReport = {"root": "/session", "sessions": []}
        _ = self.enterContext(patch.object(session_folder, "session_root", return_value=self.root))
        _ = self.enterContext(patch.object(sessions, "session_report", return_value=folders))
        _ = self.enterContext(patch.object(disks_page, "session_name_registry", return_value={}))
        answer: dict[str, object] = {"state": "started", "target": 7, "sessions": folders, "staff_names": {}}
        status, body = self.post("/disks/measure", "")
        self.assertEqual((status, json.loads(body)), (200, answer))
        self.assertEqual(start.call_count, 1)
        start.assert_called_once_with(ANY, force=False)
        self.assertNotEqual(self.post("/other/measure", "")[0], 200)
        self.assertEqual(start.call_count, 1)
        start.reset_mock()
        status, body = self.post("/disks/measure", "force=1")
        self.assertEqual((status, json.loads(body)), (200, answer))
        start.assert_called_once_with(ANY, force=True)

    def test_the_disks_measure_returns_its_state_when_sessions_are_unavailable(self) -> None:
        from scripts.disks import disks_page, sessions

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(disks_page, "output_folder", return_value=self.root / "disks"),
              patch.object(disks_page, "start_measure", return_value=disks_page.MeasureRequest(
                  disks_page.MeasureStart.STARTED, 7)),
              patch.object(disks_page, "session_name_registry", return_value={}),
              patch.object(session_folder, "session_root", return_value=self.root),
              patch.object(sessions, "session_report", side_effect=OSError("The sessions are unavailable."))):
            status, response = self.post("/disks/measure", "")
        self.assertEqual((status, json.loads(response)),
                         (200, {"state": "started", "target": 7, "sessions": None, "staff_names": {}}))
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(disks_page, "output_folder", return_value=self.root / "disks"),
              patch.object(disks_page, "start_measure", return_value=disks_page.MeasureRequest(
                  disks_page.MeasureStart.STARTED, 7)),
              patch.object(disks_page, "session_name_registry", return_value={}),
              patch.object(session_folder, "session_root", return_value=None)):
            status, response = self.post("/disks/measure", "")
        self.assertEqual((status, json.loads(response)),
                         (200, {"state": "started", "target": 7, "sessions": None, "staff_names": {}}))

    def test_the_disks_refresh_returns_the_role_color_for_a_new_session_folder(self) -> None:
        from scripts.disks import disks_page, sessions

        root = self.root.parent / "sessions"
        root.mkdir()
        folders: sessions.SessionReport = {"root": str(root), "sessions": []}
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        _ = self.enterContext(patch.object(disks_page, "output_folder", return_value=self.root / "disks"))
        _ = self.enterContext(patch.object(disks_page, "start_measure", return_value=disks_page.MeasureRequest(
            disks_page.MeasureStart.CURRENT, 7)))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {session_folder.ROOT_ENV: str(root)})))
        report = self.enterContext(patch.object(sessions, "session_report", return_value=folders))
        scan = self.enterContext(patch.object(session_folder, "session_folders", wraps=session_folder.session_folders))
        snapshot = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())))
        status, body = self.post("/disks/measure", "")
        self.assertEqual((status, json.loads(body)),
                         (200, {"state": "current", "target": 7, "sessions": folders, "staff_names": {}}))

        name = "report-impl-2"
        member = staff.StaffRow(staff.StaffId("worker-id"), "worker", "impl", staff.StaffRoot(),
                                current_session=staff.StaffId("worker-session"))
        path = root / name
        path.mkdir()
        session_folder.write_record(path, {"owner": member.id, "session_id": member.current_session})
        snapshot.return_value = staff.StaffSnapshot((member,))
        folders["sessions"].append({"name": name, "size": None, "state": "running", "held": []})

        scan.reset_mock()
        status, body = self.post("/disks/measure", "")
        answer = cast(dict[str, object], json.loads(body))
        self.assertEqual((status, answer["sessions"]), (200, folders))
        self.assertEqual(scan.call_count, 1)
        report.assert_called_with(root, [(path, {"owner": member.id, "session_id": member.current_session})])
        names = cast(dict[str, str], answer["staff_names"])
        span = ElementTree.fromstring(names[name])
        self.assertEqual((span.tag, span.text, span.get("data-color-text"), span.get("style")),
                         ("span", name, "role.worker", "color:#ff0404"))

        with patch.object(disks_page, "session_name_registry", side_effect=OSError("The staff names are unavailable.")):
            status, body = self.post("/disks/measure", "")
        self.assertEqual((status, json.loads(body)),
                         (200, {"state": "current", "target": 7, "sessions": folders, "staff_names": None}))

    def test_review_records_signed_for_you_completion_once(self) -> None:
        case = self.review_fixture()
        store = ActionStore()
        action = store.add(title='Restore GitHub access', command='github-warmup', machine='natedev',
                           cwd='/fixture', requested_by=case.fixture.unit.id, reason='The login needs your browser.',
                           waits='The release check', concerns='admin-console', dedupe_key='github-access')
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        self.assertIn(b'<code>github-warmup</code>', snapshot.body(action.key))
        request = case.card_body(snapshot, action.key, 'done', 'These words are not a completion note.')
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status)):
            status, reply = self.post(review_page.PAGE_PATH, request.replace('token=', 'token=wrong'))
            self.assertEqual(status, 400, reply)
            self.assertEqual(store.get(action.key), action)
            with patch.object(atomic_file, 'sync_folder', side_effect=OSError('The action directory sync failed.')):
                status, reply = self.post(review_page.PAGE_PATH, request)
            self.assertEqual(status, 200, reply)
            result = cast(dict[str, object], json.loads(reply))
            self.assertEqual(result['state'], 'Done')
            self.assertIs(result['words_saved'], False)
            completed = store.get(action.key)
            self.assertEqual(completed.status, 'done')
            self.assertTrue(completed.completed_at)
            self.assertEqual(completed.evidence, 'Marked Done in Review.')
            with patch.object(ActionStore, 'mark_done', side_effect=AssertionError('Done must not write again.')):
                status, reply = self.post(review_page.PAGE_PATH, request)
            self.assertEqual(status, 200, reply)
            result = cast(dict[str, object], json.loads(reply))
            self.assertEqual(result['state'], 'Done')
            self.assertIs(result['words_saved'], False)
            self.assertEqual(store.get(action.key), completed)
        with self.assertRaises(LookupError):
            _ = cache.get().body(action.key)

    def test_for_you_badge_keeps_open_actions_when_one_record_is_bad(self) -> None:
        store = ActionStore()
        action = store.add(title='Restore GitHub access', command='github-warmup', machine='natedev',
                           cwd='/fixture', requested_by='fixture', reason='The login needs your browser.',
                           waits='The release check', concerns='admin-console', dedupe_key='github-access')
        _ = (store.folder / 'bad.json').write_text('{', encoding='utf-8')
        _ = write_config_fixture(conf.path('statusline'))
        expected = rebuild_row.ExpectedSystems('a' * 40, (), '/nix/store/linux', '/nix/store/mac')
        current = rebuild_row.RebuildAnswer((), False, expected, needs=(),
                                            probes=rebuild_row.RunningSystemProbes(natedev=True, mac=True))
        with patch.object(rebuild_row, 'read', return_value=current):
            response = self.request('/console/for-you.json')
        self.assertEqual(response.status, 200)
        payload = cast(console.ForYouPayload, json.loads(response.body))
        self.assertIs(payload['available'], True)
        assert payload['available'] is True
        self.assertEqual(payload['count'], 1)
        self.assertEqual(payload.get('unavailable'), ['action bad.json'])
        entry, = payload['entries']
        self.assertEqual((entry['key'], entry['title']), (action.key, action.title))

    def test_for_you_json_reads_global_actions_without_caching_the_response(self) -> None:
        payload: console.ForYouPayload = {"available": True, "count": 0, "entries": []}
        with patch.object(console, "for_you_payload", return_value=payload) as read:
            status, headers, body = self.head("/console/for-you.json")
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["content-type"], "application/json; charset=utf-8")
        self.assertEqual(json.loads(body), payload)
        self.assertEqual(read.call_count, 1)
        with patch.object(console, "for_you_payload", side_effect=OSError("Fixture read failed.")):
            reply = self.request("/console/for-you.json")
        self.assertEqual(reply.status, 503)
        self.assertEqual(json.loads(reply.body), {"available": False})

    def test_for_you_count_view_sends_no_command_text(self) -> None:
        row = for_you.ForYouRow("action/fixture", "action", "Long command", "x" * 70000,
                               "mac", "/fixture", "sdlc", "Login", "Release", "", "open", "manual", "")
        rebuild = replace(row, key="rebuild/mac", kind="rebuild", title="Rebuild mac", command="rebuild")
        reasons = {"mac": "Update the editor +2"}
        snapshot = for_you.ForYouSnapshot((row, rebuild), (), ("mac",), rebuild_reasons=reasons)
        with patch.object(for_you, "read", return_value=snapshot) as read:
            status, headers, body = self.head("/console/for-you.json?view=count")
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(json.loads(body), {"available": True, "count": 2, "other_count": 1,
                                           "rebuild_machines": ["mac"], "rebuild_reasons": reasons})
        read.assert_called_once_with(conf.path("statusline"), rebuild=None, include_running_revision=False,
                                     include_status_reasons=True, watch=None)
        partial = replace(snapshot, unavailable=(for_you.UnavailableSource("rebuild needs", "Bad record.", partial=True),))
        with patch.object(for_you, "read", return_value=partial):
            status, _, body = self.head("/console/for-you.json?view=count")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"available": False, "partial": True, "other_count": 1,
                                           "rebuild_machines": ["mac"], "rebuild_reasons": reasons})

    def test_for_you_routes_keep_action_count_when_the_observed_needs_lock_path_is_invalid(self) -> None:
        cache = self.root.parent / "rebuild-cache"
        _ = write_config_fixture(conf.path("statusline"), f"rebuild.cache={cache}\n")
        parent_inode = cache.parent.stat().st_ino
        flock = fcntl.flock

        def fail_cache_lock(descriptor: int | TextIO, operation: int) -> None:
            if isinstance(descriptor, int) and os.fstat(descriptor).st_ino == parent_inode:
                raise OSError(errno.EIO, "Fixture cache lock failed.")
            flock(descriptor, operation)

        reported = 0
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                with patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root.parent / f"actions-{machine}")}):
                    action = ActionStore().add(
                        title="Restore access", command="github-warmup", machine=machine, cwd="/fixture",
                        requested_by="staff-fixture", reason="Access is required.", waits="Release",
                        concerns="console", dedupe_key="restore-access")
                    with (patch.object(fcntl, "flock", side_effect=fail_cache_lock),
                          patch.object(rebuild_row.CacheDirectory, "open_text") as read,
                          redirect_stderr(StringIO()) as log):
                        reply = self.request("/console/for-you.json")
                        count = self.request("/console/for-you.json?view=count")
                read.assert_not_called()
                self.assertEqual((reply.status, count.status), (200, 200))
                payload = cast(console.ForYouPayload, json.loads(reply.body))
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual((payload["count"], payload.get("partial")), (1, True))
                self.assertEqual([entry["key"] for entry in payload["entries"]], [action.key])
                self.assertEqual(json.loads(count.body),
                                 {"available": True, "count": 1, "other_count": 1, "rebuild_machines": []})
                reported += log.getvalue().count("Fixture cache lock failed.")
        self.assertEqual(reported, 1)

    def test_for_you_routes_keep_the_other_machines_count_when_a_lock_close_fails(self) -> None:
        config = conf.path("statusline")
        cache = self.root.parent / "rebuild-cache"
        _ = write_config_fixture(config, f"rebuild.cache={cache}\n")
        expected = rebuild_row.ExpectedSystems("a" * 40, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                                               "/nix/store/expected-natedev", "/nix/store/expected-mac")
        open_text = rebuild_row.CacheDirectory.open_text
        for machine, other in (("mac", "natedev"), ("natedev", "mac")):
            with self.subTest(machine=machine):
                observed = {machine: expected.path_for(machine), other: f"/nix/store/older-{other}"}
                details = comparison_cache_details(expected, observed, rebuild_row.RunningSystemProbes(True, True))
                write_comparison_fixture(cache, f"rebuild {other}", details, source=str(config))
                lock_path = manifest_record_path(cache, machine)
                closed = 0

                def open_with_close_error(directory: rebuild_row.CacheDirectory, filename: str) -> TextIO:
                    stream = open_text(directory, filename)
                    if filename == lock_path.name:
                        close = stream.close

                        def fail_close() -> None:
                            nonlocal closed
                            close()
                            closed += 1
                            raise OSError(errno.EIO, "Fixture lock close failed.")

                        setattr(stream, "close", fail_close)
                    return stream

                with (patch.object(rebuild_row.CacheDirectory, "open_text", autospec=True,
                                   side_effect=open_with_close_error),
                      redirect_stderr(StringIO()) as log):
                    reply = self.request("/console/for-you.json")
                    count = self.request("/console/for-you.json?view=count")
                self.assertEqual(closed, 2)
                self.assertEqual((reply.status, count.status), (200, 200))
                payload = cast(console.ForYouPayload, json.loads(reply.body))
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual((payload["count"], payload.get("partial")), (1, True))
                self.assertEqual([entry["key"] for entry in payload["entries"]], [f"rebuild/{other}"])
                count_payload = cast(dict[str, object], json.loads(count.body))
                self.assertEqual((count_payload["available"], count_payload["count"], count_payload["rebuild_machines"]),
                                 (True, 1, [other]))
                self.assertEqual(log.getvalue().count(f"{cache}: {machine}: [Errno 5] Fixture lock close failed."), 2)
                self.assertNotIn(f"{cache}: {other}:", log.getvalue())

    def test_for_you_route_reports_the_last_observed_mac_system(self) -> None:
        config = conf.path("statusline")
        cache = self.root.parent / "rebuild-cache"
        counts = cache.with_name("counts")
        _ = counts.write_text("Keep this file.\n", encoding="utf-8")
        _ = write_config_fixture(config, f"rebuild.cache={cache}\nrebuild.repo=/etc/nixos\nrebuild.ref=main\n"
                                 + "rebuild.natedev=natedev\nrebuild.mac=MacBook-Pro\nrebuild.ssh=mac\n"
                                 + "rebuild.interval=60\nrebuild.eval_timeout=120\nrebuild.eval_retry_seconds=600\n"
                                 + f"rebuild.generations={cache.with_name('generations')}\n")
        expected = rebuild_row.ExpectedSystems("a" * 40, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                                               "/nix/store/current-natedev", "/nix/store/expected-mac")
        details = comparison_cache_details(expected, {"natedev": expected.natedev},
                                           rebuild_row.RunningSystemProbes(True, False))
        write_comparison_fixture(cache, "", details, source=str(config))
        saved = cache.read_text(encoding="utf-8")
        mac = rebuild_row.ComparedChanges("/nix/store/older-mac", "b" * 40, "a" * 40, ())
        _ = manifest_record_path(cache, "changes").write_text(json.dumps({"mac": asdict(mac)}), encoding="utf-8")
        mac_need = rebuild_row.observed_need_path(cache, "mac")

        def skip_active_probes(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            self.assertIn(command[0], ("sh", "ssh"))
            return ""

        with (patch.object(subprocess, "run", side_effect=AssertionError("The count route ran a command.")),
              redirect_stderr(StringIO()) as log):
            reply = self.request("/console/for-you.json")
            self.assertEqual(self.request("/console/for-you.json").body, reply.body)
            status, _, body = self.head("/console/for-you.json?view=count")
        self.assertNotIn("rebuild comparison", log.getvalue())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"available": True, "count": 1, "other_count": 0,
                                           "rebuild_machines": ["mac"],
                                           "rebuild_reasons": {"mac": rebuild_row.CHANGES_NOT_READ}})
        self.assertEqual(cache.read_text(encoding="utf-8"), saved)
        self.assertEqual(reply.status, 200)
        payload = cast(dict[str, object], json.loads(reply.body))
        self.assertEqual((payload.get("available"), payload.get("count"), payload.get("stale")), (True, 1, True))
        entries = cast(list[dict[str, object]], payload["entries"])
        self.assertEqual([entry["key"] for entry in entries], ["rebuild/mac"])
        self.assertFalse(mac_need.exists())
        rebuild_row.write_changes(config, skip_active_probes)
        observed_need = manifest_record_path(cache, "mac")
        self.assertIs(cast(object, json.loads(observed_need.read_text())), True)
        self.assertEqual(self.request("/console/for-you.json").status, 200)
        self.assertIs(cast(object, json.loads(observed_need.read_text())), True)

        def matching_probes(command: list[str], *, timeout: int = 30) -> str:
            _ = timeout
            if command[0] == "git":
                return expected.commit
            self.assertIn(command[0], ("realpath", "ssh"))
            return expected.mac if command[0] == "ssh" else expected.natedev

        rebuild_row.write(config, matching_probes, clock=lambda: 10_000_000_000, report_failure=self.fail)
        cleared = manifest_record_path(cache, "mac")
        self.assertEqual(cleared.read_text(encoding="utf-8"), "false")
        self.assertNotEqual(cleared, observed_need)
        self.assertFalse(mac_need.exists())
        self.assertEqual(counts.read_text(encoding="utf-8"), "Keep this file.\n")

    def test_review_has_the_rebuild_card_named_by_the_stale_for_you_route(self) -> None:
        case = self.review_fixture()
        config = conf.path("statusline")
        cache = case.root.parent / "rebuild-comparison"
        _ = write_config_fixture(config, f"rebuild.cache={cache}\n")
        expected = rebuild_row.ExpectedSystems("a" * 40, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                                               "/nix/store/current-natedev", "/nix/store/expected-mac")
        details = comparison_cache_details(expected, {"natedev": expected.natedev},
                                           rebuild_row.RunningSystemProbes(True, False))
        write_comparison_fixture(cache, "", details, source=str(config))
        mac = rebuild_row.ComparedChanges("/nix/store/older-mac", "b" * 40, "a" * 40, ())
        _ = manifest_record_path(cache, "changes").write_text(json.dumps({"mac": asdict(mac)}), encoding="utf-8")
        with patch.object(subprocess, "run", side_effect=AssertionError("The reader ran a command.")):
            reply = self.request("/console/for-you.json")
            snapshot = review_page.build_snapshot(case.root)
        self.assertEqual(reply.status, 200)
        payload = cast(dict[str, object], json.loads(reply.body))
        entries = cast(list[dict[str, str]], payload["entries"])
        key = entries[0]["key"]
        self.assertEqual((key, payload["stale"]), ("rebuild/mac", True))
        self.assertIn(key, snapshot.records)
        self.assertIn(b"Rebuild mac", snapshot.body(key))

    def test_review_and_notifier_keep_the_same_actions_when_staff_is_unreadable(self) -> None:
        case = self.review_fixture()
        config = conf.path("statusline")
        cache = case.root.parent / "rebuild-comparison"
        _ = write_config_fixture(config, f"rebuild.cache={cache}\n")
        expected = rebuild_row.ExpectedSystems("a" * 40, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                                               "/nix/store/current-natedev", "/nix/store/expected-mac")
        details = comparison_cache_details(expected, {"natedev": expected.natedev, "mac": "/nix/store/older-mac"},
                                           rebuild_row.RunningSystemProbes(True, True))
        write_comparison_fixture(cache, "rebuild mac", details, source=str(config))
        action = ActionStore().add(title="Restore access", command="github-warmup", machine="mac",
                                   cwd="/fixture", requested_by="staff-fixture", reason="Access is required.",
                                   waits="Release", concerns="console", dedupe_key="restore-access")
        with (patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("Fixture staff failure.")),
              patch.object(subprocess, "run", side_effect=AssertionError("The reader ran a command."))):
            reply = self.request("/console/for-you.json")
            snapshot = review_page.build_snapshot(case.root)
        self.assertEqual(reply.status, 200)
        payload = cast(dict[str, object], json.loads(reply.body))
        entries = cast(list[dict[str, str]], payload["entries"])
        keys = {entry["key"] for entry in entries}
        self.assertEqual((payload["count"], keys), (2, {action.key, "rebuild/mac"}))
        self.assertEqual({key for key, item in snapshot.records.items() if item.type == review_items.ReviewType.FOR_YOU},
                         keys)
        self.assertIn(b"Rebuild mac", snapshot.body("rebuild/mac"))
        self.assertIn(b"Restore access", snapshot.body(action.key))
        self.assertIn("staff: Fixture staff failure.", snapshot.action_notices)

    def test_mac_status_line_renders_the_cached_reason_from_the_count_route(self) -> None:
        configuration = conf.path("statusline")
        cache = self.root.parent / "rebuild-cache"
        _ = write_config_fixture(configuration, f"rebuild.cache={cache}\n")
        running = "/nix/store/running-mac"
        configured = "a" * 40
        systems = rebuild_row.ExpectedSystems(configured, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                                              "/nix/store/current-linux", "/nix/store/configured-mac")
        details = comparison_cache_details(systems, {"natedev": systems.natedev, "mac": running},
                                           rebuild_row.RunningSystemProbes(True, True))
        write_comparison_fixture(cache, "rebuild mac", details, source=str(configuration))
        at = "2026-11-21T12:00:00Z"
        subject = "Update the editor " + "x" * 65
        commits = (rebuild_row.Change(configured, at, subject, ""),
                   rebuild_row.Change("b" * 40, at, "Update the shell", ""),
                   rebuild_row.Change("c" * 40, at, "Update the terminal", ""))
        comparison = rebuild_row.ComparedChanges(running, "d" * 40, configured, commits)
        _ = manifest_record_path(cache, "changes").write_text(json.dumps({"mac": asdict(comparison)}), encoding="utf-8")
        expected = "Update the editor " + "x" * 38 + "… +2"
        with (patch.object(for_you, "console_address", return_value=for_you.ConsoleAddress("127.0.0.1", self.port)),
              patch.object(rebuild_row, "DEFAULT_CONFIG", configuration),
              patch.object(subprocess, "run", side_effect=AssertionError("The count route ran a command."))):
            status, _, body = self.head("/console/for-you.json?view=count")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"available": True, "count": 1, "other_count": 0,
                                               "rebuild_machines": ["mac"], "rebuild_reasons": {"mac": expected}})
            fields = assignment.read_actions(remote=True).value
        jq = Path(rebuild_row.__file__).with_name("statusline.jq")
        result = subprocess.run(["jq", "-r", "--arg", "pwd", str(self.root), "--arg", "for_you", fields.other_count,
                                 "--arg", "rebuild", fields.waiting_rebuilds, "-f", str(jq)],
                                input="{}", text=True, capture_output=True, check=True)
        self.assertIn(f"For you: rebuild mac: {expected}", result.stdout.splitlines())

        actions = ActionStore().folder
        actions.mkdir()
        _ = (actions / "corrupt.json").write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
        with patch.object(subprocess, "run", side_effect=AssertionError("The count route ran a command.")):
            status, _, body = self.head("/console/for-you.json?view=count")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"available": False, "rebuild_machines": ["mac"],
                                           "rebuild_reasons": {"mac": expected}})

    def test_for_you_count_view_keeps_rebuilds_when_the_read_exceeds_the_recursion_limit(self) -> None:
        rebuild = rebuild_row.RebuildAnswer(("natedev", "mac"), False)
        with (patch.object(for_you, "read", side_effect=RecursionError("Fixture read failed.")),
              patch.object(rebuild_row, "read", return_value=rebuild)):
            status, _, body = self.head("/console/for-you.json?view=count")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"available": False, "rebuild_machines": ["natedev", "mac"]})

    def test_console_news_records_the_open_page_and_names_pages_with_new_items(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "REVIEW_LINKS_ROOT": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1",
            "STAFF_FILE": str(self.root.parent / "staff.json")})))
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        _ = self.enterContext(patch.object(change_browser, "waiting_changes", return_value=frozenset({"a/C1"})))
        questions = self.enterContext(patch.object(review_page, "waiting_items", return_value=frozenset({"q1"})))
        studio = self.enterContext(patch.object(list_page, "waiting_updates", return_value=frozenset({"L1"})))
        self.assertEqual(self.post("/console/news", "open=images"), (200, b'{"new": []}'))
        questions.return_value = frozenset({"q1", "q2"})
        self.assertEqual(self.post("/console/news", "open=images"), (200, b'{"new": ["review"]}'))
        self.assertEqual(self.post("/console/news", "open=review"), (200, b'{"new": []}'))
        # The Rebuilds page names no open page; the marks still follow new items.
        questions.return_value = frozenset({"q1", "q2", "q3"})
        self.assertEqual(self.post("/console/news", "open="), (200, b'{"new": ["review"]}'))
        studio_items, review_questions = {"L1"}, {"q1", "q2", "q3"}
        for body, item, question in (("open=studio", "L2", "q4"), ("open=list", "L3", "q5")):
            with self.subTest(body=body):
                self.assertEqual(self.post("/console/news", "open=review"), (200, b'{"new": []}'))
                studio_items.add(item)
                studio.return_value = frozenset(studio_items)
                self.assertEqual(self.post("/console/news", "open=review"), (200, b'{"new": ["studio"]}'))
                review_questions.add(question)
                questions.return_value = frozenset(review_questions)
                self.assertEqual(self.post("/console/news", body), (200, b'{"new": ["review"]}'))
        for body in ("open=nowhere", "", "open=images&open=review"):
            with self.subTest(body=body):
                self.assertEqual(self.post("/console/news", body)[0], 400)
        self.assertEqual(self.request("/console/" + console.SEEN_NAME).status, 404)
        self.assertEqual(self.post("/console/news", "open=review"), (200, b'{"new": []}'))

    def test_investigation_mark_read_saves_and_reports_refused_or_failed_requests(self) -> None:
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        morty = self.configure_list_keeper()
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))))
        owner = staff.StaffId("fixture-owner")
        item = investigation.file(owner, "Find the cause", "Why?", waiting_why='The owner must complete the investigation.')
        fields = {"owner": owner, "id": item.id,
                  "token": investigations_page.request_token(self.root, owner, item.id)}
        self.assertEqual(self.request(investigations_page.PAGE_PATH).status, 303)
        self.assertEqual(self.post(investigations_page.PAGE_PATH, urlencode(fields))[0], 400)
        _ = investigation.answer(owner, item.id, "Found it.")
        for body in (urlencode({**fields, "token": "bad"}), urlencode(fields) + '&owner=other'):
            with self.subTest(body=body):
                self.assertEqual(self.post(investigations_page.PAGE_PATH, body)[0], 400)
                self.assertEqual(investigation.load(owner, item.id).state, investigation.InvestigationState.ANSWER_READY)
        with patch.object(investigations_page, "submit", side_effect=OSError("fixture write failed")):
            status, body = self.post(investigations_page.PAGE_PATH, urlencode(fields))
            self.assertEqual(status, 503)
            self.assertIn(b'"reason"', body)
        self.assertEqual(investigation.load(owner, item.id).state, investigation.InvestigationState.ANSWER_READY)
        self.assertEqual(self.post(investigations_page.PAGE_PATH, urlencode(fields)), (200, b'{"state": "read"}'))
        self.assertEqual(investigation.load(owner, item.id).state, investigation.InvestigationState.READ)
        item = the_list.add(morty.id, "Read the List page", owner=the_list.UnassignedOwner.NATE,
                            source="nate", changes={})
        response = self.request(studio_page.PAGE_PATH)
        self.assertEqual(response.status, 200)
        self.assertIn(b"Read the List page", response.body)
        _ = the_list.update(morty.id, item.id, {"title": "Read the new List page"}, source="morty")
        self.assertIn(b"Read the new List page", self.request(studio_page.PAGE_PATH).body)
        self.assertNotEqual(self.post(list_page.PAGE_PATH, "id=L1")[0], 200)
        with patch.object(list_page, "render", side_effect=OSError("fixture read failed")):
            failed = self.request(studio_page.PAGE_PATH)
            self.assertEqual(failed.status, 503)
            self.assertIn(b"The Studio page is not available.", failed.body)

    def test_retired_list_redirect_preserves_bookmark_query(self) -> None:
        _, item = self.list_keeper_item("Open a retired bookmark")
        query = "?show=working&q=caf%C3%A9&key=a%2Fb&key=c%2Fd"
        response = self.request(list_page.PAGE_PATH + query)
        self.assertEqual(response.status, 303)
        self.assertEqual(response.headers["location"], studio_page.PAGE_PATH + query)
        self.assertEqual(response.body, b"")
        no_query = self.request(list_page.PAGE_PATH)
        self.assertEqual(no_query.headers["location"], studio_page.PAGE_PATH)
        self.assertIn(item.title.encode(), self.request(no_query.headers["location"]).body)

    def test_studio_serves_the_list_rows_under_picture_tabs(self) -> None:
        _, item = self.list_keeper_item("Read the Studio page")
        encoding = {"Accept-Encoding": "gzip"}
        response = self.request(studio_page.PAGE_PATH, headers=encoding)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(response.headers.get("vary"), "Accept-Encoding")
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        page = gzip.decompress(response.body)
        self.assertIn(b"<title>The Studio</title>", page)
        self.assertIn(b'<div data-page-top-controls><div class="studio-tab-row"><div class="studio-tabs">', page)
        self.assertIn(item.title.encode(), page)
        self.assertEqual(page.count(b'aria-label="Producer" data-filter-row="producer">'), 1)
        self.assertIn(f'data-list-path="{studio_page.PAGE_PATH}"'.encode(), page)
        review = self.request(review_page.PAGE_PATH)
        self.assertEqual(review.status, 200)
        self.assertNotIn(b'<div data-page-top-controls>', review.body)
        with (patch.object(list_page, "render", side_effect=OSError("fixture read failed")),
              redirect_stderr(StringIO()) as log):
            failed = self.request(studio_page.PAGE_PATH, headers=encoding)
        self.assertEqual(failed.status, 503)
        self.assertEqual(failed.headers.get("vary"), "Accept-Encoding")
        self.assertEqual(failed.headers.get("content-encoding"), "gzip")
        self.assertIn(b"The Studio page is not available.", gzip.decompress(failed.body))
        self.assertIn("review-links studio: fixture read failed", log.getvalue())

    def test_studio_reads_only_the_requested_closed_log(self) -> None:
        keeper, leaf = self.list_keeper_item("Check the last result")
        _, middle = self.list_keeper_item("Check the middle result")
        _, source = self.list_keeper_item("Check the first result")
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,))):
            _ = the_list.update(keeper.id, middle.id, {"related_to": (leaf.number,)}, source="morty")
            _ = the_list.update(keeper.id, source.id, {"related_to": (middle.number,)}, source="morty")
            _ = the_list.close(keeper.id, leaf.id, "The leaf log is complete.", source="morty")
            _ = the_list.close(keeper.id, middle.id, "The middle log is complete.", source="morty")
            with patch.object(list_page, "item_log", wraps=list_page.item_log) as render_log:
                page = self.request(studio_page.PAGE_PATH)
                self.assertEqual(page.status, 200)
                rendered = [cast(list_page.ListRecord, call.args[0]).item.id for call in render_log.call_args_list]
                self.assertEqual(rendered, [source.id])
                self.assertIn(b'data-list-closed-loading role="status"', page.body)
                self.assertIn(leaf.title.encode(), page.body)
                self.assertNotIn(b"The middle log is complete.", page.body)
                self.assertNotIn(b"The leaf log is complete.", page.body)
                render_log.reset_mock()
                query = urlencode({"item-state": middle.id, "keeper": keeper.id})
                response = self.request(f"{studio_page.PAGE_PATH}?{query}")
                self.assertEqual(response.status, 200)
                rendered = [cast(list_page.ListRecord, call.args[0]).item.id for call in render_log.call_args_list]
                self.assertEqual(rendered, [middle.id])
                body = cast(list_page.SavedActionState, json.loads(response.body))
                self.assertIs(body.get("detail_closed"), True)
                detail = body.get("detail_html", "")
                self.assertIn("The middle log is complete.", detail)
                self.assertNotIn("The leaf log is complete.", detail)
                self.assertNotIn("<form", detail)

    def test_studio_closed_detail_shows_an_unread_answer_without_marking_it_read(self) -> None:
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "Check the result", owner=the_list.UnassignedOwner.NATE,
                            source="nate", changes={})
        closed = the_list.close(keeper.id, item.id, "The report is retired.", source="nate")
        assert isinstance(item.updated, datetime)
        assert isinstance(closed.updated, datetime)
        question = question_record.Question("Q1", item.updated.isoformat(), "Which check passed?")
        path = the_list.folder(keeper.id) / f"{item.id}.md"
        fields = json.dumps(json.dumps([question_record.stored(question)]))
        _ = path.write_text(path.read_text().replace("\n---\n", f"\nquestions: {fields}\n---\n", 1))
        answer = "The page check passed."
        answered_at = closed.updated + timedelta(minutes=1)
        with (patch.object(staff, "caller_identity", return_value=keeper.current_session),
              patch.object(the_list, "now", return_value=answered_at),
              redirect_stdout(StringIO())):
            self.assertEqual(the_list.main(["answer", item.id, "--question", question.question_id, "--text", answer]), 0)
        saved = the_list.load(keeper.id, item.id)
        self.assertEqual(the_list.unread_answer_ids(saved), frozenset({question.question_id}))
        stored = path.read_bytes()

        query = urlencode({"item-state": item.id, "keeper": keeper.id})
        response = self.request(f"{studio_page.PAGE_PATH}?{query}")
        self.assertEqual(response.status, 200)
        body = cast(list_page.SavedActionState, json.loads(response.body))
        self.assertIs(body.get("detail_closed"), True)
        self.assertEqual(body.get("unread_answer"), "true")
        detail = body.get("detail_html", "")
        self.assertIn(question.words, detail)
        self.assertIn(answer, detail)
        self.assertEqual(path.read_bytes(), stored)

    def test_studio_keeps_a_list_row_and_its_review_link_when_one_record_is_bad(self) -> None:
        case = self.review_fixture(changes=1)
        keeper = the_list.producer_id(staff.snapshot(), 'morty')
        open_item = the_list.add(keeper, 'Check the readable List item', owner=the_list.UnassignedOwner.NATE,
                                 source='nate', changes={})
        _ = the_list.link(keeper, open_item.id, ('page-owner/C1',), source='nate')
        damaged = the_list.add(keeper, 'Check the unreadable List item', owner=the_list.UnassignedOwner.NATE,
                               source='nate', changes={})
        path = the_list.folder(keeper) / f'{damaged.id}.md'
        original = path.read_bytes()
        _ = path.write_bytes(b'---\n\xff\n')
        with patch.object(self.server, 'root', case.root):
            response = self.request(studio_page.PAGE_PATH)
            updates = self.request(f'{list_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}')
            _ = path.write_bytes(original)
            repaired = self.request(studio_page.PAGE_PATH)
        self.assertEqual(response.status, 200)
        self.assertIn(open_item.title.encode(), response.body)
        self.assertNotIn(damaged.title.encode(), response.body)
        self.assertIn(f'Unavailable sources · List record {path.name}'.encode(), response.body)
        self.assertIn(b'data-retry-list-read>Retry</button>', response.body)
        self.assertEqual(updates.status, 200)
        self.assertIn(b'>page-owner/C1</a>', updates.body)
        self.assertIn(f'Unavailable sources · List record {path.name}'.encode(), updates.body)
        self.assertEqual(repaired.status, 200)
        self.assertIn(damaged.title.encode(), repaired.body)
        self.assertNotIn(b'<p data-list-source-failure', repaired.body)

    def test_list_counts_keep_a_good_owner_when_another_change_list_is_bad(self) -> None:
        case = self.review_fixture(changes=1)
        bad = case.fixture.review_list.with_name('change-review - unreadable.md')
        _ = bad.write_text('# Missing review table\n')
        with patch.object(self.server, 'root', case.root):
            response = self.request(f'{list_page.PAGE_PATH}?{list_page.COUNTS_QUERY}')
        self.assertEqual(response.status, 200)
        self.assertIn(b'<b>1</b> change', response.body)
        self.assertIn(b'page-owner', response.body)
        self.assertIn(bad.name.encode(), response.body)
        self.assertIn(b'data-retry-list-read>Retry</button>', response.body)

    def test_studio_top_priority_post_names_the_item_and_refuses_other_requests(self) -> None:
        morty, item = self.list_keeper_item("Make this the top item")
        _, closed = self.list_keeper_item("A closed item")
        record = [staff.StaffSnapshot((morty,))]

        def name_top_item(identity: staff.StaffId, top_item: staff.TopItem) -> staff.StaffRow:
            named = replace(morty, top_item=top_item)
            self.assertEqual(identity, morty.id)
            record[0] = staff.StaffSnapshot((named,))
            return named

        def current_record(*_arguments: object, **_options: object) -> staff.StaffSnapshot:
            return record[0]

        def fields(entry: the_list.ListItem) -> dict[str, str]:
            request = uuid4().hex
            return {"keeper": morty.id, "id": entry.id, "request": request,
                    "token": list_page.request_token(self.root, morty.id, entry.id, request),
                    "action": "top", "words": "", "until": ""}

        with (patch.object(staff, "snapshot", side_effect=current_record),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "set_producer_top_item", side_effect=name_top_item) as write):
            _ = the_list.close(morty.id, closed.id, "Done", source="nate")
            refusals = ((list_page.PAGE_PATH, {**fields(item), "token": "bad"}, "", 400),
                        (studio_page.PAGE_PATH, fields(closed), "", 400),
                        (studio_page.PAGE_PATH, {**fields(item), "token": "bad"}, "", 400),
                        (studio_page.PAGE_PATH, fields(item), "https://elsewhere.invalid", 403))
            for path, body, origin, status in refusals:
                with self.subTest(path=path, id=body["id"], origin=origin):
                    self.assertEqual(self.post(path, urlencode(body), origin=origin)[0], status)
            with (patch.object(self.server, "verified_tailscale_address", ""),
                  patch.object(serve, "tailscale_ip", return_value="100.64.0.9")):
                self.assertEqual(self.post(studio_page.PAGE_PATH, urlencode(fields(item)))[0], 403)
            write.assert_not_called()
            top = '<button name="action" value="top">Make top priority</button>'
            for path, redirected in ((studio_page.PAGE_PATH, False), (list_page.PAGE_PATH, True)):
                with self.subTest(path=path):
                    record[0] = staff.StaffSnapshot((morty,))
                    write.reset_mock()
                    refreshed = self.request(path)
                    if redirected:
                        self.assertEqual(refreshed.status, 303)
                        refreshed = self.request(refreshed.headers["location"])
                    self.assertEqual(refreshed.status, 200)
                    panel = re.search(r'<form method="post" data-feedback-form\b[^>]*>(.*?)</form>',
                                      refreshed.body.decode(), re.S)
                    assert panel is not None
                    self.assertIn(top, panel[1])
                    form = dict(re.findall(
                        r'<input type="hidden" name="(keeper|id|request|token)" value="([^"]+)">', panel[1]))
                    query = urlencode({"item-state": item.id, "keeper": morty.id})
                    state = self.request(f"{path}?{query}")
                    self.assertEqual(state.status, 200)
                    self.assertIn(top, cast(dict[str, str], json.loads(state.body))["detail_html"])
                    code, body = self.post(path, urlencode(form | {"action": "top", "words": "", "until": ""}))
                    self.assertEqual(code, 200, body)
                    write.assert_called_once_with(morty.id, staff.TopItem(item.number))
                    response = cast(dict[str, str], json.loads(body))
                    self.assertEqual(response["state"], "saved")
                    self.assertNotIn("Make top priority", response["detail_html"])
                    state = self.request(f"{path}?{query}")
                    self.assertEqual(state.status, 200)
                    self.assertNotIn(top, cast(dict[str, str], json.loads(state.body))["detail_html"])
                    page = self.request(studio_page.PAGE_PATH).body.decode()
                    self.assertIn('<span class="list-top-mark" role="img" aria-label="Top priority"', page)
                    link = html.escape(list_page.item_link(morty.id, item.number))
                    self.assertIn(f'<a class="list-top-link" data-record-jump href="{link}">'
                                  + f'#{item.number} {item.title}</a>', page)

    def test_studio_pictures_are_guarded_named_files_under_the_avatar_root(self) -> None:
        avatars = self.root.parent.resolve() / "studio-avatars"
        pictures = avatars / "all"
        pictures.mkdir(parents=True)
        picture = b"RIFF\x10\x00\x00\x00WEBPVP8 fixture"
        _ = (pictures / "01-64.webp").write_bytes(picture)
        _ = (pictures / "02-64.webp").write_bytes(b"x" * (studio_page.MAX_AVATAR_BYTES + 1))
        (pictures / "03-64.webp").symlink_to(self.outside)
        (avatars / "a898cb38-dbac-4751-b72b-d0b14ab9c38d").symlink_to(pictures, target_is_directory=True)
        _ = self.enterContext(patch.object(studio_page, "avatar_root", return_value=avatars))
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        served = self.request(f"{studio_page.AVATAR_PATH}/all/01-64.webp")
        self.assertEqual((served.status, served.content_type, served.body), (200, "image/webp", picture))
        self.assertEqual(served.headers["cache-control"], "max-age=86400")
        self.assertEqual(served.headers["x-content-type-options"], "nosniff")
        for name in ("all/01-32.webp", "all/1-64.webp", "all/04-64.webp", "all/02-64.webp", "all/03-64.webp",
                     "a898cb38-dbac-4751-b72b-d0b14ab9c38d/01-64.webp", "outside/01-64.webp",
                     "all/../all/01-64.webp", "all/01-64.webp/x", "all/01-64.png"):
            with self.subTest(name=name):
                self.assertEqual(self.request(f"{studio_page.AVATAR_PATH}/{name}").status, 404)
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        self.addCleanup(connection.close)
        connection.request("GET", f"{studio_page.AVATAR_PATH}/all/01-64.webp", headers={"Host": "elsewhere.invalid"})
        response = connection.getresponse()
        _ = response.read()
        self.assertEqual(response.status, 403)
        with (patch.object(self.server, "verified_tailscale_address", ""),
              patch.object(serve, "tailscale_ip", return_value="100.64.0.9")):
            self.assertEqual(self.request(f"{studio_page.AVATAR_PATH}/all/01-64.webp").status, 403)

    def test_list_serves_published_review_links_and_counts_in_separate_requests(self) -> None:
        case = self.review_fixture(changes=1)
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        snapshot = cache.get()
        change = next(item for item in snapshot.records.values() if item.type == review_items.ReviewType.CHANGE)
        owner = fixture_member("producer", name="morty").id
        item = the_list.add(owner, "Read the published review", owner=the_list.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = the_list.link(owner, item.id, (change.key,), source="nate")
        footer = '<aside class="list-counts">2 questions</aside>'
        with (patch.object(self.server, "root", case.root), patch.object(self.server, "review_cache", cache),
              patch.object(list_page, "counts_strip", return_value=footer) as counts,
              patch.object(list_page, "read_linked_reviews", side_effect=AssertionError("The List read all reviews."))):
            encoding = {"Accept-Encoding": "gzip, br"}
            page = self.request(studio_page.PAGE_PATH, headers=encoding)
            self.assertEqual(page.status, 200)
            self.assertEqual(page.headers.get("content-encoding"), "gzip")
            markup = gzip.decompress(page.body)
            self.assertIn(b"Read the published review", markup)
            self.assertIn(b"1 change for you", markup)
            self.assertIn(b'data-list-counts-url="/console/studio.html?counts=1"', markup)
            self.assertNotIn(footer.encode(), markup)
            counts.assert_not_called()
            with patch.object(list_page, "records", side_effect=AssertionError("The counts request read the List.")):
                response = self.request(f"{list_page.PAGE_PATH}?{list_page.COUNTS_QUERY}",
                                        headers=encoding)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get("content-encoding"), "gzip")
            self.assertEqual(gzip.decompress(response.body), footer.encode())
            counts.assert_called_once()

    def add_list_filter_items(self) -> staff.StaffId:
        keeper = self.configure_list_keeper()
        producers = tuple(replace(keeper, id=staff.StaffId(name), name=name) for name in ("pa", "pb"))
        with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((keeper, *producers))):
            for number, producer, parked, unread in (
                    (1, "pa", True, True), (2, "pb", True, True), (3, "pa", True, False),
                    (4, "pa", False, True), (5, "pb", False, True)):
                item = the_list.add(keeper.id, f"Task {number}", owner=the_list.UnassignedOwner.NATE,
                                    source="nate", changes={"producer": staff.StaffId(producer)}, number=number)
                if parked:
                    _ = the_list.park(keeper.id, item.id, the_list.ParkUntilDelivered.DELIVERED, source="nate")
                if not unread:
                    _ = the_list.mark_read(keeper.id, item.id, source="nate")
        return keeper.id

    def list_filter_markup(self, query: str = "", *,
                           path: str = studio_page.PAGE_PATH) -> tuple[list[str], dict[tuple[str, str], tuple[str, str]]]:
        with patch.object(record_table, "count_filter_row", wraps=record_table.count_filter_row) as count:
            response = self.request(path + query)
        self.assertEqual(response.status, 200)
        count.assert_called()
        markup = response.body.decode()
        visible = [match[1] for match in re.finditer(
            r'<tbody data-list-item[^>]+ data-number="([^"]+)"([^>]*)>', markup) if not match[2].endswith(' hidden')]
        rows = re.finditer(r'<div [^>]*data-filter-row="(owner|producer|show)"[^>]*>(.*?)</div>', markup, re.S)
        chips = {(row[1], chip[1]): (chip[2], chip[3]) for row in rows for chip in re.finditer(
            r'<button [^>]*data-filter-value="([^"]+)" aria-pressed="([^"]+)" data-filter-count="([^"]+)"', row[2])}
        return visible, chips

    def test_list_applies_address_filters_before_javascript_runs(self) -> None:
        _ = self.add_list_filter_items()
        query = "?show=parked&producer=pa&unread=1&q=parked"
        for path in (list_page.PAGE_PATH, studio_page.PAGE_PATH):
            with self.subTest(path=path):
                if path == list_page.PAGE_PATH:
                    redirect = self.request(path + query)
                    self.assertEqual(redirect.status, 303)
                    self.assertEqual(redirect.headers["location"], studio_page.PAGE_PATH + query)
                visible, chips = self.list_filter_markup(query)
                self.assertEqual(visible, ["1"])
                self.assertEqual(chips["show", "all"], ("false", "1"))
                self.assertEqual(chips["show", "parked"], ("true", "1"))
                self.assertEqual(chips["show", "working"], ("false", "0"))
                self.assertEqual(chips["producer", "all"], ("false", "2"))
                self.assertEqual(chips["producer", "staff:pa"], ("true", "1"))
                self.assertEqual(chips["producer", "staff:pb"], ("false", "1"))
                self.assertEqual(chips["owner", "all"], ("true", "1"))

    def test_list_search_shows_a_parked_item_with_an_unread_answer_before_javascript_runs(self) -> None:
        morty = self.configure_list_keeper()
        item = the_list.add(morty.id, "Check the result", owner=the_list.UnassignedOwner.NATE,
                            source="nate", changes={}, number=1)
        _ = the_list.park(morty.id, item.id, the_list.ParkUntilDelivered.DELIVERED, source="nate")
        _ = the_list.add(morty.id, "Read the next result", owner=the_list.UnassignedOwner.NATE,
                         source="nate", changes={}, number=2)
        status = self.server.delivery_status
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=morty.current_session),
              redirect_stdout(StringIO())):
            question = the_list.PageRequest(uuid4().hex, "question", "Which check passed?")
            change_page.deliver(the_list.ask_question(morty.id, item.id, question, status), status)
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The gate passed."]), 0)

        visible, chips = self.list_filter_markup("?q=parked")
        self.assertEqual(visible, ["1"])
        self.assertEqual(chips["show", "needs-me"], ("false", "1"))
        self.assertEqual(chips["show", "parked"], ("false", "0"))

    def test_list_drops_a_missing_linked_item_before_counting(self) -> None:
        keeper = self.add_list_filter_items()
        missing = f"{keeper}/L99"
        for keys, expected, all_count in (
                ([missing], ["4", "5"], "5"), ([missing, f"{keeper}/L4"], ["4"], "1")):
            with self.subTest(keys=keys):
                query = urlencode({"show": "working", "key": keys, "item": missing}, doseq=True)
                visible, chips = self.list_filter_markup("?" + query)
                self.assertCountEqual(visible, expected)
                self.assertEqual(chips["show", "all"], ("false", all_count))
                self.assertEqual(chips["show", "working"], ("true", str(len(expected))))

    def test_list_without_a_query_keeps_the_plain_rows_and_counts(self) -> None:
        _ = self.add_list_filter_items()
        visible, chips = self.list_filter_markup()
        self.assertCountEqual(visible, ["1", "2", "3", "4", "5"])
        for group in ("owner", "producer", "show"):
            self.assertEqual(chips[group, "all"], ("true", "5"))
        self.assertEqual(chips["show", "parked"], ("false", "3"))
        self.assertEqual(chips["show", "working"], ("false", "2"))

    def test_list_reads_a_change_missing_from_a_partial_review_snapshot(self) -> None:
        case = self.review_fixture(changes=1)
        change = next(item for item in review_items.read(case.root) if item.type == review_items.ReviewType.CHANGE)
        owner = fixture_member("producer", name="morty").id
        item = the_list.add(owner, "Read the omitted review", owner=the_list.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = the_list.link(owner, item.id, (change.key,), source="nate")
        with patch.dict(os.environ, {"NEXT_STATE_DIR": str(self.root / "fixture-next")}):
            queue = urgency.queue_state_path(change.queue)
            queue.parent.mkdir()
            _ = queue.write_text("invalid JSON", encoding="utf-8")
            cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
            self.assertNotIn(change.key, cache.get().records)
            with (patch.object(self.server, "root", case.root), patch.object(self.server, "review_cache", cache),
                  patch.object(self.server, "delivery_status", case.status), patch.object(list_page, "deliver"),
                  patch.object(list_page, "read_linked_reviews", wraps=list_page.read_linked_reviews) as read):
                page = self.request(studio_page.PAGE_PATH)
                self.assertEqual(page.status, 200)
                self.assertIn(b"Checking linked reviews", page.body)
                self.assertNotIn(b"Reviews done", page.body)
                read.assert_not_called()
                updates = self.request(f"{list_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}")
                read.assert_called_once()
                request = uuid4().hex
                fields = {"keeper": owner, "id": item.id, "request": request, "words": "Which check passed?",
                          "until": "", "token": list_page.request_token(case.root, owner, item.id, request),
                          "action": "question"}
                read.reset_mock()
                status, body = self.post(list_page.PAGE_PATH, urlencode(fields))
                self.assertEqual(status, 200)
                read.assert_called_once()
                recovery = urlencode({"item-state": item.id, "keeper": owner})
                read.reset_mock()
                recovered = self.request(f"{list_page.PAGE_PATH}?{recovery}")
                self.assertEqual(recovered.status, 200)
                read.assert_called_once()
                for source, response in (("action", body), ("recovery", recovered.body)):
                    with self.subTest(source=source):
                        saved = cast(list_page.SavedActionState, json.loads(response))
                        self.assertEqual(saved["waiting_for_answer"], "true")
                        panel = saved.get("waiting_details_html", "")
                        self.assertIn("1 change for you", saved.get("review_summary_html", ""))
                        self.assertIn("1 change for you", panel)
                        self.assertIn(f">{change.id}</a>", panel)
                        self.assertNotIn(list_page.REVIEW_UNAVAILABLE, panel)
            self.assertEqual(updates.status, 200)
            self.assertIn(b"1 change for you", updates.body)

    def test_list_returns_counts_when_the_linked_change_list_is_malformed(self) -> None:
        case = self.review_fixture(changes=1)
        owner = fixture_member("producer", name="morty").id
        item = the_list.add(owner, "Read the malformed review list", owner=the_list.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = the_list.link(owner, item.id, ("page-owner/C1",), source="nate")
        _ = case.fixture.review_list.write_text("# Missing review table\n", encoding="utf-8")
        counts = '<aside class="list-counts">2 questions</aside>'
        with (patch.object(self.server, "root", case.root), patch.object(list_page, "counts_strip", return_value=counts),
              patch.object(list_page, "read_linked_reviews", wraps=list_page.read_linked_reviews) as read):
            response = self.request(f"{list_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}")
            read.assert_called_once()
        self.assertEqual(response.status, 200)
        self.assertIn(counts.encode(), response.body)
        self.assertIn(b"data-list-review-read-error", response.body)
        self.assertNotIn(b"data-list-review-key=", response.body)

    def test_list_serves_linked_items_with_a_producer_directory_document(self) -> None:
        case = self.review_fixture(changes=2)
        _ = conf.path("statusline").write_text(ROLE_COLOR_CONFIG, encoding="utf-8")
        directory = self.root.parent / "brain"
        directory.mkdir()
        producer = fixture_member("producer", name="brain", doc=staff.LiveDoc(local_machine(), directory))
        keeper = fixture_member("producer", name="morty").id
        item = the_list.add(keeper, "Read the linked changes", owner=the_list.UnassignedOwner.NATE,
                            source="nate", changes={"producer": producer.id})
        _ = the_list.link(keeper, item.id, ("page-owner/C1", "page-owner/C2"), source="nate")
        with patch.object(self.server, "root", case.root):
            self.assertEqual(self.request(studio_page.PAGE_PATH).status, 200)
            change_routing.delivery_path(case.root, case.fixture.review_list, "C1").mkdir()
            with patch.object(list_page, "read_linked_reviews", wraps=list_page.read_linked_reviews) as read:
                response = self.request(studio_page.PAGE_PATH)
                read.assert_not_called()
                self.assertEqual(response.status, 200)
                self.assertIn(b"Read the linked changes", response.body)
                self.assertIn(b"Checking linked reviews", response.body)
                review = self.request(f"{list_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}")
                read.assert_called_once()
        self.assertEqual(review.status, 200)
        self.assertIn(b">page-owner/C2</a>", review.body)

    def test_older_console_browser_and_rebuild_links_forward_to_the_fixed_address(self) -> None:
        for path, location in (
            ("/abc123/console.html?page=questions", "/console/?page=questions"),
            ("/abc123/console.html", "/console/"),
            ("/abc123/changes.html?type=questions", "/console/changes.html?type=questions"),
            ("/abc123/rebuilds.html", "/console/rebuilds.html"),
        ):
            with self.subTest(path=path):
                status, headers, _ = self.head(path)
                self.assertEqual((status, headers["location"]), (303, location))
        row = self.root / "def456"
        row.mkdir()
        _ = (row / change_page.MANIFEST).write_text("{}", encoding="utf-8")
        with self.assertRaises(FileNotFoundError):
            _ = serve.old_console_link(self.root, "/def456/changes.html")
        for path in ("/abc123/notes.html", "/ABC123/console.html", "/abc123/sub/console.html"):
            with self.subTest(path=path):
                with self.assertRaises(FileNotFoundError):
                    _ = serve.old_console_link(self.root, path)

    def test_snapshot_update_keeps_a_delivery_park_with_a_ready_change(self) -> None:
        self.server.review_cache.close()
        case = self.review_fixture(changes=1)
        keeper = fixture_member("producer", name="morty").id
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        before = cache.get()
        change = next(item for item in before.records.values() if item.type == review_items.ReviewType.CHANGE)
        item = the_list.add(keeper, "Finish the remaining work", owner=change.owner, source="morty",
                            changes={"state": the_list.ItemState.WORKING})
        _ = the_list.link(keeper, item.id, (change.key,), source="morty")
        parked = the_list.park(keeper, item.id, the_list.ParkUntilDelivered.DELIVERED, source="nate")

        cache.invalidate()
        cache.start()
        cache.synchronize()

        after = cache.get()
        self.assertIsNot(after, before)
        self.assertNotIn(change.key, after.unavailable_cards)
        self.assertTrue(after.records[change.key].for_you(the_list.now()))
        saved = the_list.load(keeper, item.id)
        self.assertIs(saved.state, the_list.ItemState.WORKING)
        self.assertIs(saved.parked_until, the_list.ParkUntilDelivered.DELIVERED)
        self.assertEqual(saved, parked)

    def test_delivery_park_retries_after_list_ask_and_busy_review_locks(self) -> None:
        self.server.review_cache.close()
        case = self.review_fixture(changes=1)
        change = next(item for item in review_items.read(case.root) if item.type == review_items.ReviewType.CHANGE)
        keeper = fixture_member("producer", name="morty").id
        item = the_list.add(keeper, "Keep the park after Ask", owner=change.owner, source="morty",
                            changes={"state": the_list.ItemState.WORKING})
        _ = the_list.link(keeper, item.id, (change.key,), source="morty")
        parked = the_list.park(keeper, item.id, the_list.ParkUntilDelivered.DELIVERED, source="nate")
        list_locked, finish_ask = threading.Event(), threading.Event()
        ask = page_question.ask

        def claim(store: page_question.QuestionStore, target: change_page.QuestionDeliveryTarget, words: str,
                  status: change_page.DeliveryStatus) -> change_page.MessageDelivery:
            list_locked.set()
            if not finish_ask.wait(TEST_HANG_GUARD_SECS):
                raise TimeoutError("The test did not finish Ask.")
            return ask(store, target, words, status)

        with (patch.object(page_question, "ask", side_effect=claim),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              patch.object(change_page, "send_question", return_value=question_outcome()),
              ExitStack() as running):
            pool = running.enter_context(ThreadPoolExecutor(max_workers=1))
            status = change_page.DeliveryStatus(case.root)
            question = the_list.PageRequest("ask", "question", "Which check passed?")
            asked = pool.submit(the_list.ask_question, keeper, item.id, question, status)
            try:
                self.assertTrue(list_locked.wait(TEST_HANG_GUARD_SECS))
                server = running.enter_context(
                    serve.ReviewLinksServer(("127.0.0.1", 0), case.root, initialize_review=True))
                snapshot = server.review_cache.get()
                self.assertIn(change.key, snapshot.records)
                self.assertEqual(the_list.load(keeper, item.id), parked)
                with change_review.review_delivery_lock(case.root, wait=False) as lock:
                    self.assertIs(lock, file_lock.LockResult.BUSY)
                self.assertFalse(asked.done(), "Ask must still be paused.")
            finally:
                finish_ask.set()
            delivery = asked.result(timeout=TEST_HANG_GUARD_SECS)
            with change_review.review_delivery_lock(case.root, wait=False) as lock:
                self.assertIs(lock, file_lock.LockResult.ACQUIRED)
            change_page.deliver(delivery, status)
            pending = the_list.load(keeper, item.id)
            self.assertEqual([saved.words for saved in pending.questions], [question.words])
            self.assertIs(pending.parked_until, the_list.ParkUntilDelivered.DELIVERED)

            with change_review.review_delivery_lock(case.root):
                server.review_cache.invalidate()
                server.review_cache.synchronize()
                self.assertEqual(the_list.load(keeper, item.id), pending)

            directory = os.open(case.fixture.review_list.parent, os.O_RDONLY)
            try:
                fcntl.flock(directory, fcntl.LOCK_EX)
                server.review_cache.invalidate()
                server.review_cache.synchronize()
                self.assertEqual(the_list.load(keeper, item.id), pending)
            finally:
                os.close(directory)

            server.review_cache.invalidate()
            server.review_cache.synchronize()
            self.assertEqual(the_list.load(keeper, item.id), pending)
            delivered = the_list.update(keeper, item.id, {"state": the_list.ItemState.DELIVERED}, source="morty")
            self.assertIs(delivered.parked_until, the_list.NoTimestamp.UNSET)
            self.assertEqual(delivered.log[-1].what, the_list.UnparkedForDelivery(the_list.ItemDelivered.RECORDED))
            self.assertEqual(delivered.questions, pending.questions)
            server.review_cache.invalidate()
            server.review_cache.synchronize()
            self.assertEqual(the_list.load(keeper, item.id), delivered)

    def test_list_feedback_saves_before_delivery_and_recovers_at_server_start(self) -> None:
        morty, item = self.list_keeper_item("The feedback item")
        sent = threading.Event()
        completed = threading.Event()
        real_deliver = list_page.deliver
        def complete_delivery(message: list_page.ListFeedbackDelivery | change_page.NoMessageDelivery) -> None:
            real_deliver(message)
            completed.set()
        def send(_recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            sent.set()
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "deliver", side_effect=complete_delivery),
              patch.object(change_page, "send_to_staff", side_effect=send) as delivery):
            request = list_page.ListFormRequestPrefix(uuid4().hex, the_list.unread_update(item)).format()
            fields = {"keeper": morty.id, "id": item.id, "request": request,
                    "token": list_page.request_token(self.root, morty.id, item.id, request),
                    "action": "read", "words": "Explain this simply.", "until": "2026-12-03"}
            for invalid_words in ("", "\x85", "\x1c\t\u2028\u3000", "x" * 10001):
                with self.subTest(invalid_words=len(invalid_words), action="not works"):
                    verdict = {**fields, "action": "not works", "words": invalid_words}
                    code, body = self.post(list_page.PAGE_PATH, urlencode(verdict))
                    self.assertEqual(code, 400)
                    self.assertEqual(json.loads(body), {
                        "reason": "Enter your words for the owner and the producer.",
                        "not_fixed_receipt": {"request": request, "state": "refused"},
                    })
                    self.assertEqual(the_list.load(morty.id, item.id), item)
                    delivery.assert_not_called()
            for action in ("read", "park", "tell", "remove"):
                fields["action"] = action
                fields["words"] = "" if action in ("read", "park") else "Explain this simply."
                with self.subTest(action=action):
                    before = the_list.load(morty.id, item.id)
                    self.assertEqual(self.post(list_page.PAGE_PATH, urlencode({**fields, "token": "bad"}))[0], 400)
                    self.assertEqual(the_list.load(morty.id, item.id), before)
                    sent.clear()
                    completed.clear()
                    code, body = self.post(list_page.PAGE_PATH, urlencode(fields))
                    self.assertEqual(code, 200)
                    self.assertTrue(completed.wait(TEST_HANG_GUARD_SECS))
                    self.assertEqual(json.loads(body)["state"], "read" if action == "read" else "sent")
                    response = cast(dict[str, str], json.loads(body))
                    self.assertNotIn("request", response)
                    self.assertNotIn("token", response)
                    fields["request"] = f"{request}.{uuid4().hex}"
                    if action == "remove":
                        self.assertIs(cast(dict[str, object], json.loads(body)).get("detail_closed"), True)
                    else:
                        self.assertIn("detail_revision", response)
                        self.assertIn("detail_html", response)
                    if action == "read":
                        delivery.assert_not_called()
                        self.assertEqual(response["unread"], "false")
                    else:
                        self.assertTrue(sent.wait(TEST_HANG_GUARD_SECS))
                        expected = ("nate's words for item 1" if action == "tell" else
                                "nate removed item 1." if action == "remove" else
                                "nate parked item 1 until 2026-12-03.")
                        self.assertIn(expected, cast(str, delivery.call_args.args[2]))
            self.assertEqual(the_list.load(morty.id, item.id).state, the_list.ItemState.CLOSED)
            fields["action"] = "tell"
            fields["request"] = uuid4().hex
            fields["token"] = list_page.request_token(self.root, morty.id, item.id, fields["request"])
            _ = list_page.submit(self.root, urlencode(fields))
            sent.clear()
            recovered = threading.Event()
            recover = list_page.recover_pending
            def recover_and_finish(ledger: Path, *, send_notice: Callable[[review_actions.ListFeedbackDelivery], object]) -> None:
                try:
                    recover(ledger, send_notice=send_notice)
                finally:
                    recovered.set()
            with patch.object(list_page, "recover_pending", side_effect=recover_and_finish):
                restarted = serve.ReviewLinksServer(("127.0.0.1", 0), self.root)
                try:
                    self.assertTrue(recovered.wait(TEST_HANG_GUARD_SECS))
                    self.assertTrue(sent.is_set())
                finally:
                    restarted.server_close()

    def go_fixture(self, *, natedev: bool = False, waiting: bool = False, producer: staff.StaffRow | None = None,
                   page_path: str = list_page.PAGE_PATH
                   ) -> tuple[staff.StaffRow, staff.StaffRow, the_list.ListItem, the_list.Ask, str]:
        """Open one Go ask for a unit row; return the signed Go form body.

        The test client is a loopback address. Without natedev, the fixture accepts it as another device.
        With waiting, the item waits for nate. With a producer, that row produces the item; else morty does.
        """
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=3\ndelivery_pause_seconds=0\n")
        _ = self.enterContext(patch.object(review_link, "tailscale_ip",
                                          side_effect={4: "192.0.2.1", 6: "2001:db8::1"}.__getitem__))
        if not natedev:
            _ = self.enterContext(patch.object(go_ledger, "natedev_address", return_value=False))
        morty, item = self.list_keeper_item("Merge the needsme unit")
        unit = staff.StaffRow(staff.StaffId("fixture-unit"), "unit", "devtools", staff.StaffRoot(),
                              current_session=staff.StaffId("fixture-unit-session"))
        rows = (morty, unit) if producer is None else (morty, unit, producer)
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(rows)))
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        if waiting:
            _ = the_list.update(morty.id, item.id, {"state": the_list.ItemState.WAITING_FOR_NATE}, source="morty")
        if producer is not None:
            with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot(rows)):
                _ = the_list.move_open_producer(morty.id, item.id, morty.id, producer.id, source="morty")
        item = the_list.mark_read(morty.id, item.id, source="morty")
        ask = the_list.add_ask(morty.id, item.id, kind=the_list.AskKind.GO, target=unit.id, what="Merge needsme to main.",
                               why="The merge needs nate's go.", config=False, requester=morty.id, source="morty")
        token = list_page.signed_token(list_page.form_secret(self.root), morty.id, item.id, go_ledger.token_prefix(ask.ask_id))
        body = urlencode({"keeper": morty.id, "id": item.id, "ask": ask.ask_id, "token": token,
                          "page": f"http://127.0.0.1:{self.port}{page_path}"})
        return morty, unit, the_list.load(morty.id, item.id), ask, body

    def go_ledger_records(self) -> list[Path]:
        return sorted((self.root / go_ledger.LEDGER_FOLDER).glob("*.json"))

    def post_go(self, body: str, *, client: str = "127.0.0.1",
                send_error: Exception | Callable[..., Literal["pending"] | None] | None = None
                ) -> tuple[int, bytes, Mock]:
        """Post one Go and wait until its delivery ends."""
        delivered = threading.Event()
        deliver = list_page.deliver_go
        go_post = serve.ReviewLinksHandler.go_post

        def post_from_client(handler: serve.ReviewLinksHandler) -> None:
            handler.client_address = (client, handler.client_address[1])
            go_post(handler)

        def deliver_and_finish(ledger: Path, go_id: str) -> None:
            try:
                _ = deliver(ledger, go_id)
            finally:
                delivered.set()
        with (patch.object(change_page, "send_to_staff", side_effect=send_error) as delivery,
              patch.object(serve.ReviewLinksHandler, "go_post", new=post_from_client),
              patch.object(list_page, "deliver_go", side_effect=deliver_and_finish)):
            code, reply = self.post(go_ledger.GO_PATH, body)
            if code == 200:
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
        return code, reply, delivery

    def test_list_go_writes_the_ledger_sends_the_go_and_closes_the_ask(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture()
        self.assertIsInstance(item.unread_since, datetime)
        code, reply, delivery = self.post_go(body)
        self.assertEqual(code, 200, reply)
        fields = cast(dict[str, str], json.loads(reply))
        self.assertEqual((fields["state"], fields["open_ask"], fields["unread"]), ("sent", "false", "false"))
        entry, = self.go_ledger_records()
        go_id = entry.stem
        record = go_ledger.read(self.root, go_id)
        self.assertEqual({name: record[name] for name in ("ask", "item", "target", "what", "client", "used")},
                         {"ask": "A1", "item": f"{morty.id}/{item.id}", "target": unit.id,
                          "what": "Merge needsme to main.", "client": "127.0.0.1", "used": False})
        self.assertEqual(record["go_id"], go_id)
        self.assertEqual(sorted(cast(str, sent_call.args[0]) for sent_call in delivery.call_args_list),
                         sorted([unit.id, morty.id]))
        self.assertEqual(record["sent"], {unit.id: True, morty.id: True})
        message = cast(str, delivery.call_args.args[2])
        self.assertTrue(message.startswith(f"Studio: nate pressed Go for item {item.number}."))
        self.assertIn("What: Merge needsme to main.", message)
        self.assertIn(f"{go_ledger.CHECK_COMMAND} {go_id}", message)
        saved = the_list.load(morty.id, item.id)
        closed, = saved.asks
        self.assertEqual((closed.is_open, closed.go_id), (False, go_id))
        self.assertEqual(saved.log[-1].what, the_list.GoGiven(closed))
        self.assertNotIsInstance(saved.unread_since, datetime)
        self.assertEqual(the_list.answerable_asks(saved, staff.snapshot()), ())
        again, reply = self.post(go_ledger.GO_PATH, body)
        self.assertEqual((again, json.loads(reply)["reason"]), (400, "This ask is no longer open."))
        self.assertEqual(len(self.go_ledger_records()), 1)

    def sent_messages(self, delivery: Mock) -> dict[str, list[str]]:
        """Group the stubbed sends by recipient."""
        messages: dict[str, list[str]] = {}
        for sent_call in delivery.call_args_list:
            messages.setdefault(cast(str, sent_call.args[0]), []).append(cast(str, sent_call.args[2]))
        return messages

    def test_list_words_http_retries_the_saved_delivery_once_without_parking(self) -> None:
        morty, item = self.list_keeper_item("Park with words")
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))))
        root = self.server.root
        request, token = list_page.signed_item_request(list_page.ListRecord(morty.id, item), list_page.form_secret(root))
        fields = {"keeper": morty.id, "id": item.id, "request": request, "token": token,
                  "action": "park", "until": "delivered", "words": "Keep the notes."}
        started = threading.Event()
        release = threading.Event()
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\ndelivery_pause_seconds=0\n")

        def fail_first(_owner: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            started.set()
            if not release.wait(5):
                raise change_page.UnconfirmedSend("The action response did not arrive first.")
            raise OSError("The recipient is offline.")

        with (patch.object(change_page, "send_to_staff", side_effect=fail_first) as first_send,
              patch.object(change_page, "alert_delivery_failures", return_value=True)):
            try:
                code, payload = self.post(list_page.PAGE_PATH, urlencode(fields))
                self.assertEqual(code, 200, payload)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                reply = cast(dict[str, str], json.loads(payload))
                self.assertTrue(reply["words_receipt"])
                self.assertNotIn("send_failure", reply)
            finally:
                release.set()
            status = {key: fields[key] for key in ("keeper", "id", "request", "token")}
            status.update({"item-state": item.id, "words-status": "1"})
            path = list_page.PAGE_PATH + "?" + urlencode(status)
            response = self.request(path + "&delivery=" + reply["delivery"])
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(json.loads(response.body)["words_delivery"], "failed")
        _ = the_list.unpark(morty.id, item.id, source="morty")
        response = self.request(path)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(json.loads(response.body)["words_delivery"], "failed")

        started.clear()
        release.clear()
        responses: list[tuple[int, bytes]] = []
        retry = urlencode({**fields, "action": "retry-words"})

        def send_saved(_owner: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            started.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise AssertionError("Concurrent retry did not return.")

        with (patch.object(change_page, "send_to_staff", side_effect=send_saved) as send,
              patch.object(the_list, "park", side_effect=AssertionError("Park repeated"))):
            worker = threading.Thread(target=lambda: responses.append(self.post(list_page.PAGE_PATH, retry)))
            worker.start()
            try:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                code, payload = self.post(list_page.PAGE_PATH, retry)
                self.assertEqual(code, 200, payload)
                self.assertEqual(json.loads(payload)["words_delivery"], "unconfirmed")
            finally:
                release.set()
                worker.join(TEST_HANG_GUARD_SECS)
            code, payload = responses[0]
            self.assertEqual(code, 200, payload)
            self.assertEqual(json.loads(payload)["words_delivery"], "delivered")
            self.assertEqual(self.post(list_page.PAGE_PATH, retry), (code, payload))
        self.assertEqual(send.call_args_list, first_send.call_args_list)
        self.assertIs(the_list.load(morty.id, item.id).parked_until, the_list.NoTimestamp.UNSET)

    def test_list_go_on_the_last_ask_of_a_waiting_item_sets_working_and_sends_the_producer_one_message(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture(waiting=True)
        self.assertEqual(item.producer, morty.id)
        code, reply, delivery = self.post_go(body)
        self.assertEqual(code, 200, reply)
        fields = cast(dict[str, str], json.loads(reply))
        self.assertEqual((fields["item_state"], fields["open_ask"], fields["unread"]), ("Working", "false", "false"))
        self.assertIn('<button name="action" value="top">Make top priority</button>', fields["detail_html"])
        go_id = self.go_ledger_records()[0].stem
        command = f"update --id {item.id} --source morty --next-step"
        messages = self.sent_messages(delivery)
        self.assertEqual(sorted(messages), sorted([unit.id, morty.id]))
        (to_producer,), (to_target,) = messages[morty.id], messages[unit.id]
        self.assertIn(f"{go_ledger.CHECK_COMMAND} {go_id}", to_producer)
        self.assertIn(command, to_producer)
        self.assertNotIn(command, to_target)
        saved = the_list.load(morty.id, item.id)
        self.assertEqual(saved.state, the_list.ItemState.WORKING)
        self.assertNotIsInstance(saved.unread_since, datetime)
        notice = the_list.feedback_requests(saved)[the_list.go_next_step_request(go_id)]
        self.assertEqual((notice.recipient, notice.state), (morty.id, "sent"))
        self.assertEqual(go_ledger.read(self.root, go_id)["sent"], {unit.id: True, morty.id: True})

    def test_studio_go_keeps_make_top_priority_in_the_saved_panel(self) -> None:
        _, _, _, _, body = self.go_fixture(waiting=True, page_path=studio_page.PAGE_PATH + "#show=needs-me")
        code, reply, _ = self.post_go(body)
        self.assertEqual(code, 200, reply)
        fields = cast(dict[str, str], json.loads(reply))
        self.assertEqual((fields["item_state"], fields["open_ask"]), ("Working", "false"))
        self.assertIn('<button name="action" value="top">Make top priority</button>', fields["detail_html"])

    def restart_and_recover_all(self, send: Callable[..., None] | None = None) -> list[tuple[str, str]]:
        """Start a second server that runs the Go and List Tell recoveries; return each send and its message."""
        recovered = threading.Event()
        recover = list_page.recover_pending
        def recover_and_finish(ledger: Path, *, send_notice: Callable[[review_actions.ListFeedbackDelivery], object]) -> None:
            try:
                recover(ledger, send_notice=send_notice)
            finally:
                recovered.set()
        with (patch.object(change_page, "send_to_staff", side_effect=send) as delivery,
              patch.object(change_page, "recover_pending"),
              patch.object(list_page, "recover_pending", side_effect=recover_and_finish)):
            restarted = serve.ReviewLinksServer(("127.0.0.1", 0), self.root)
            try:
                self.assertTrue(recovered.wait(TEST_HANG_GUARD_SECS))
            finally:
                restarted.server_close()
        return [(cast(str, sent_call.args[0]), cast(str, sent_call.args[2])) for sent_call in delivery.call_args_list]

    def test_list_go_next_step_goes_only_with_the_go_after_failed_sends(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture(waiting=True)
        def morty_offline(recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            if recipient == morty.id:
                raise OSError("The session is offline.")
        code, _reply, _delivery = self.post_go(body, send_error=morty_offline)
        self.assertEqual(code, 200)
        go_id = self.go_ledger_records()[0].stem
        request = the_list.go_next_step_request(go_id)
        notice = lambda: the_list.feedback_requests(the_list.load(morty.id, item.id))[request]
        self.assertEqual((notice().state, go_ledger.read(self.root, go_id)["sent"]), ("pending", {unit.id: True, morty.id: False}))
        # A List Tell recovery that runs beside the click leaves the notice to the Go path.
        with patch.object(change_page, "send_to_staff") as delivery:
            list_page.recover_pending(self.root)
        delivery.assert_not_called()
        # The start sends the Go again; it fails again, and the List Tell recovery sends nothing alone.
        to_morty = [message for recipient, message in self.restart_and_recover_all(morty_offline) if recipient == morty.id]
        self.assertTrue(to_morty)
        self.assertTrue(all(go_id in message and "--next-step" in message for message in to_morty))
        self.assertEqual(notice().state, "pending")
        # The next start reaches morty with one message: the Go and the next step together.
        sent = self.restart_and_recover_all()
        self.assertEqual([recipient for recipient, _ in sent], [morty.id])
        self.assertIn(go_id, sent[0][1])
        self.assertIn(f"update --id {item.id} --source morty --next-step", sent[0][1])
        self.assertEqual((notice().state, go_ledger.read(self.root, go_id)["sent"]), ("sent", {unit.id: True, morty.id: True}))
        self.assertEqual(self.restart_and_recover_all(), [])

    def test_list_go_words_retry_only_the_recipient_whose_send_is_pending(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture(waiting=True)
        body += "&" + urlencode({"words": "Check the notes."})

        def pending_morty(recipient: staff.StaffId, _sender: str, _message: str,
                          **_options: str) -> Literal["pending"] | None:
            return "pending" if recipient == morty.id else None

        with patch.object(change_page, "alert_delivery_failures") as alert:
            code, reply, initial = self.post_go(body, send_error=pending_morty)
            self.assertEqual(code, 200, reply)
            self.assertEqual([attempt.args[0] for attempt in initial.call_args_list], [unit.id, morty.id])
            go_id = self.go_ledger_records()[0].stem
            entry = go_ledger.read(self.root, go_id)
            self.assertEqual(entry["sent"], {unit.id: True, morty.id: True})
            self.assertEqual(entry["reported"], {unit.id: False, morty.id: False})
            saved = the_list.load(morty.id, item.id)
            next_step = the_list.feedback_requests(saved)[the_list.go_next_step_request(go_id)]
            self.assertEqual(next_step.state, "sent")
            message = cast(str, initial.call_args.args[2])
            self.assertIn("Nate's words:\nCheck the notes.", message)
            self.assertIn("--next-step", message)
            with (patch.object(change_page, "send_to_staff") as retry,
                  patch.object(the_list, "give_go", side_effect=AssertionError("Go repeated"))):
                code, reply = self.post(go_ledger.GO_PATH, body + "&delivery-mode=status")
                self.assertEqual((code, json.loads(reply)["words_delivery"]), (200, "unconfirmed"))
                retry.assert_not_called()
                for _ in range(2):
                    code, reply = self.post(go_ledger.GO_PATH, body + "&delivery-mode=retry")
                    self.assertEqual((code, json.loads(reply)["words_delivery"]), (200, "delivered"))
                code, reply = self.post(go_ledger.GO_PATH, body + "&delivery-mode=status")
                self.assertEqual((code, json.loads(reply)["words_delivery"]), (200, "delivered"))
            self.assertEqual(retry.call_args_list, [initial.call_args])
            self.assertEqual(the_list.load(morty.id, item.id), saved)
        alert.assert_not_called()

    def test_server_restart_resends_pending_park_and_go_words(self) -> None:
        morty, _unit, go_item, _ask, body = self.go_fixture(waiting=True)
        with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((morty,))):
            parked = the_list.add(morty.id, "Park with pending words", owner=morty.id, source="morty", changes={})
        request, token = list_page.signed_item_request(list_page.ListRecord(morty.id, parked),
                                                       list_page.form_secret(self.root))
        park_fields = {"keeper": morty.id, "id": parked.id, "request": request, "token": token,
                       "action": "park", "until": "delivered", "words": "Keep the parking notes."}
        park = list_page.submit(self.root, urlencode(park_fields))
        with patch.object(change_page, "send_to_staff", return_value="pending") as park_send:
            self.assertIsInstance(list_page.deliver_with_outcome(park), change_page.DeliveryUnconfirmed)
        body += "&" + urlencode({"words": "Keep the approval notes."})

        def pending_morty(recipient: staff.StaffId, _sender: str, _message: str,
                          **_options: str) -> Literal["pending"] | None:
            return "pending" if recipient == morty.id else None

        code, reply, go_send = self.post_go(body, send_error=pending_morty)
        self.assertEqual(code, 200, reply)
        go_id = self.go_ledger_records()[0].stem
        go_before = the_list.load(morty.id, go_item.id)
        park_before = the_list.load(morty.id, parked.id)
        self.assertTrue(the_list.feedback_requests(park_before)[request].action_words_unconfirmed)
        self.assertEqual(go_ledger.read(self.root, go_id).get("words_unconfirmed"), [morty.id])
        finished = threading.Event()
        recover = list_page.recover_pending

        def finish_recovery(ledger: Path) -> None:
            try:
                recover(ledger)
            finally:
                finished.set()

        with (patch.object(change_page, "send_to_staff", return_value=None) as send,
              patch.object(change_page, "alert_delivery_failures") as alert,
              patch.object(the_list, "park", side_effect=AssertionError("Park repeated")),
              patch.object(the_list, "give_go", side_effect=AssertionError("Go repeated")),
              patch.object(list_page, "recover_pending", side_effect=finish_recovery),
              serve.ReviewLinksServer(("127.0.0.1", 0), self.root) as restarted):
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(restarted.store_folder, self.root)
            list_page.recover_goes(self.root)
            recover(self.root)
        self.assertEqual(send.call_count, 2)
        self.assertTrue(send.call_args_list == [go_send.call_args, park_send.call_args])
        alert.assert_not_called()
        self.assertEqual(the_list.load(morty.id, go_item.id), go_before)
        park_after = the_list.load(morty.id, parked.id)
        self.assertEqual(park_after.parked_until, park_before.parked_until)
        self.assertFalse(the_list.feedback_requests(park_after)[request].action_words_unconfirmed)
        self.assertFalse(go_ledger.read(self.root, go_id).get("words_unconfirmed"))

    def test_list_go_sends_another_producer_the_next_step_alone(self) -> None:
        bob = staff.StaffRow(staff.StaffId("fixture-bob"), "producer", "bob", staff.StaffRoot(),
                             current_session=staff.StaffId("fixture-bob-session"))
        morty, unit, item, _ask, body = self.go_fixture(waiting=True, producer=bob)
        code, reply, delivery = self.post_go(body)
        self.assertEqual(code, 200, reply)
        go_id = self.go_ledger_records()[0].stem
        messages = self.sent_messages(delivery)
        self.assertEqual(sorted(messages), sorted([unit.id, morty.id, bob.id]))
        (to_producer,) = messages[bob.id]
        self.assertIn(f"update --id {item.id} --source bob --next-step", to_producer)
        self.assertNotIn(go_id, to_producer)
        saved = the_list.load(morty.id, item.id)
        self.assertEqual(saved.state, the_list.ItemState.WORKING)
        self.assertEqual(the_list.feedback_requests(saved)[the_list.go_next_step_request(go_id)].state, "sent")

    def test_list_go_from_natedev_is_refused_and_writes_nothing(self) -> None:
        morty, _unit, item, _ask, body = self.go_fixture(natedev=True)
        self.assertTrue(go_ledger.host_owns(ipaddress.ip_address("127.0.0.1")))
        for client, owned in (("127.0.0.2", False), ("192.0.2.7", True)):
            with (self.subTest(client=client),
                  patch.object(go_ledger, "host_owns", return_value=owned) as owner_check):
                code, reply, delivery = self.post_go(body, client=client)
                self.assertEqual(code, 403)
                self.assertIn("A Go from natedev is refused.", cast(dict[str, str], json.loads(reply))["reason"])
                self.assertEqual(owner_check.called, owned)
                delivery.assert_not_called()
                self.assertFalse((self.root / go_ledger.LEDGER_FOLDER).exists())
                self.assertEqual(the_list.load(morty.id, item.id), item)

    def test_list_go_refuses_both_local_tailscale_addresses(self) -> None:
        morty, _unit, item, _ask, body = self.go_fixture(natedev=True)
        for client in ("192.0.2.1", "::ffff:192.0.2.1", "2001:db8::1"):
            with (self.subTest(client=client), patch.object(go_ledger, "host_owns", return_value=False),
                  patch.object(review_link, "tailscale_ip", side_effect=["192.0.2.1", "2001:db8::1"]) as read):
                status, reply, delivery = self.post_go(body, client=client)
                self.assertEqual(status, 403, reply)
                self.assertEqual(read.call_args_list, [call(4), call(6)])
                delivery.assert_not_called()
                self.assertFalse((self.root / go_ledger.LEDGER_FOLDER).exists())
                self.assertEqual(the_list.load(morty.id, item.id), item)

    def test_list_go_refuses_a_failed_address_read_without_writing(self) -> None:
        morty, _unit, item, _ask, body = self.go_fixture(natedev=True)
        command = ["tailscale", "ip", "-6"]
        for error in (OSError("Tailscale is unavailable."), subprocess.CalledProcessError(1, command),
                      subprocess.TimeoutExpired(command, 0.1), ValueError("Tailscale gave no address.")):
            with (self.subTest(error=error),
                  patch.object(review_link, "tailscale_ip", side_effect=["192.0.2.1", error]) as read,
                  patch.object(go_ledger, "host_owns", return_value=False) as probe):
                status, reply, delivery = self.post_go(body, client="192.0.2.7")
                self.assertEqual((status, json.loads(reply)["reason"]),
                                 (503, "Could not check natedev's addresses. Try again."))
                self.assertEqual(read.call_args_list, [call(4), call(6)])
                probe.assert_not_called()
                delivery.assert_not_called()
                self.assertFalse((self.root / go_ledger.LEDGER_FOLDER).exists())
                self.assertEqual(the_list.load(morty.id, item.id), item)

    def test_list_go_accepts_a_remote_address_after_both_reads(self) -> None:
        morty, _unit, item, _ask, body = self.go_fixture(natedev=True)
        client = "192.0.2.7"
        with (patch.object(go_ledger, "host_owns", return_value=False) as probe,
              patch.object(review_link, "tailscale_ip", side_effect=["192.0.2.1", "2001:db8::1"]) as read):
            status, reply, _delivery = self.post_go(body, client=client)
        self.assertEqual(status, 200, reply)
        self.assertEqual(read.call_args_list, [call(4), call(6)])
        probe.assert_called_once_with(ipaddress.ip_address(client))
        entry, = self.go_ledger_records()
        self.assertEqual(go_ledger.read(self.root, entry.stem)["client"], client)
        self.assertFalse(the_list.load(morty.id, item.id).asks[0].is_open)

    def test_go_refusal_fails_closed_on_a_bind_error_other_than_address_not_available(self) -> None:
        morty, _unit, item, _ask, body = self.go_fixture(natedev=True)
        self.assertTrue(go_ledger.refused_address("not an address"))
        binds: list[tuple[str, int]] = []

        class FailingSocket:
            error: int = errno.EACCES

            def __init__(self, _family: int, _kind: int) -> None:
                pass

            def __enter__(self) -> FailingSocket:
                return self

            def __exit__(self, *_details: object) -> None:
                pass

            def bind(self, address: tuple[str, int]) -> None:
                binds.append(address)
                raise OSError(FailingSocket.error, os.strerror(FailingSocket.error))

        for error in (errno.EACCES, errno.EADDRINUSE, errno.EADDRNOTAVAIL):
            FailingSocket.error = error
            binds.clear()
            with self.subTest(error=errno.errorcode[error]), patch.object(socket, "socket", FailingSocket):
                if error == errno.EADDRNOTAVAIL:
                    self.assertFalse(go_ledger.refused_address("192.0.2.7"))
                else:
                    with self.assertRaises(OSError) as raised:
                        _ = go_ledger.refused_address("192.0.2.7")
                    self.assertEqual(raised.exception.errno, error)
            self.assertEqual(binds, [("192.0.2.7", 0)])
        with patch.object(go_ledger, "host_owns", side_effect=OSError(errno.EACCES, "Bind refused.")):
            status, reply, delivery = self.post_go(body, client="192.0.2.7")
        self.assertEqual((status, json.loads(reply)["reason"]),
                         (503, "Could not check natedev's addresses. Try again."))
        delivery.assert_not_called()
        self.assertFalse((self.root / go_ledger.LEDGER_FOLDER).exists())
        self.assertEqual(the_list.load(morty.id, item.id), item)

    def test_list_go_removes_the_ledger_record_when_the_list_save_fails(self) -> None:
        morty, _unit, item, _ask, body = self.go_fixture()
        with (patch.object(the_list, "give_go", side_effect=OSError("The disk is full.")),
              patch.object(change_page, "send_to_staff") as delivery):
            code, reply = self.post(go_ledger.GO_PATH, body)
        self.assertEqual((code, cast(dict[str, str], json.loads(reply))["reason"]), (503, "The Go could not be saved. Try again."))
        delivery.assert_not_called()
        self.assertEqual(self.go_ledger_records(), [])
        self.assertEqual(the_list.load(morty.id, item.id), item)

    def test_server_start_removes_a_go_record_that_no_ask_holds(self) -> None:
        morty, unit, item, ask, body = self.go_fixture()
        load = the_list.load
        reads: list[str] = []
        def load_fails_after_the_click_read(keeper: staff.StaffId, identity: str) -> the_list.ListItem:
            reads.append(identity)
            if len(reads) > 1:
                raise OSError("The read failed.")
            return load(keeper, identity)
        with (patch.object(the_list, "give_go", side_effect=OSError("The disk is full.")),
              patch.object(the_list, "load", side_effect=load_fails_after_the_click_read)):
            code, reply, _delivery = self.post_go(body)
        self.assertEqual((code, cast(dict[str, str], json.loads(reply))["reason"]), (503, "The Go could not be saved. Try again."))
        kept, = self.go_ledger_records()
        self.assertTrue(load(morty.id, item.id).asks[0].is_open)
        self.assertEqual(go_ledger.check(self.root, kept.stem, unit.id),
                         {"ok": False, "text": "the List has no closed ask for this Go."})
        with patch.object(the_list, "load", side_effect=OSError("The read failed.")):
            self.assertEqual(self.restart_and_recover_goes(), [])
        self.assertEqual(self.go_ledger_records(), [kept])
        self.assertEqual(self.restart_and_recover_goes(), [])
        self.assertEqual(self.go_ledger_records(), [])
        self.assertEqual(load(morty.id, item.id).asks, (ask,))

    def restart_and_recover_goes(self, send: Callable[..., None] | None = None) -> list[str]:
        """Start a second server on the same root and return the recipients of its Go resend."""
        recovered = threading.Event()
        recover = list_page.recover_goes
        def recover_and_finish(ledger: Path) -> None:
            try:
                recover(ledger)
            finally:
                recovered.set()
        with (patch.object(change_page, "send_to_staff", side_effect=send) as delivery,
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              patch.object(list_page, "recover_goes", side_effect=recover_and_finish)):
            restarted = serve.ReviewLinksServer(("127.0.0.1", 0), self.root)
            try:
                self.assertTrue(recovered.wait(TEST_HANG_GUARD_SECS))
            finally:
                restarted.server_close()
        return [cast(str, sent_call.args[0]) for sent_call in delivery.call_args_list]

    def test_list_go_logs_a_failed_send_once_and_server_start_sends_only_unsent(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture()
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=3\n")
        runner = staff.StaffRow(staff.StaffId("fixture-runner"), "showrunner", "devtools", staff.StaffRoot(),
                                current_session=staff.StaffId("fixture-runner-session"))
        unit = replace(unit, parent=staff.ReportsTo(runner.id))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty, unit, runner))))
        _ = the_list.update(morty.id, item.id, {"owner": unit.id}, source="morty")
        retried_messages: list[str] = []
        def unit_offline(recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            if recipient == unit.id:
                retried_messages.append(_message)
                raise OSError("The session is offline.")
        code, _reply, delivery = self.post_go(body, send_error=unit_offline)
        self.assertEqual(code, 200)
        self.assertEqual(sorted(cast(str, sent_call.args[0]) for sent_call in delivery.call_args_list),
                         sorted([unit.id] * 3 + [morty.id, runner.id]))
        alert, = (sent_call for sent_call in delivery.call_args_list if sent_call.args[0] == runner.id)
        self.assertIn("List Go needs attention", cast(str, alert.args[2]))
        entry, = self.go_ledger_records()
        go_id = entry.stem
        record = go_ledger.read(self.root, go_id)
        self.assertEqual((record["sent"], record["reported"]), ({unit.id: False, morty.id: True}, {unit.id: True, morty.id: False}))
        self.assertEqual(go_ledger.unsent(self.root), (go_id,))
        closed = the_list.load(morty.id, item.id).asks[0]
        legacy = {name: value for name, value in record.items() if name != "origin"}
        _ = entry.write_text(json.dumps(legacy))
        retried_messages.clear()
        not_delivered = lambda: [change.what for change in the_list.load(morty.id, item.id).log
                                 if isinstance(change.what, the_list.GoNotDelivered)]
        self.assertEqual(not_delivered(), [the_list.GoNotDelivered(closed, unit.id)])
        open_ask = the_list.add_ask(morty.id, item.id, kind=the_list.AskKind.APPROVAL, target=unit.id, what="Publish.",
                                    why="It needs nate.", config=True, requester=morty.id, source="morty")
        waiting = go_ledger.record(self.root, ask=open_ask, item=f"{morty.id}/{item.id}", recipients=(unit.id, morty.id),
                                   client="192.0.2.9", page="page", moment=the_list.now())
        self.assertEqual(go_ledger.unsent(self.root), tuple(sorted((go_id, waiting["go_id"]))))
        self.assertEqual(self.restart_and_recover_goes(unit_offline), [unit.id] * 3, "no new alert to the showrunner")
        original = cast(str, delivery.call_args_list[0].args[2])
        self.assertEqual(retried_messages, [original.replace("Studio:", "List page:", 1)] * 3)
        self.assertEqual(not_delivered(), [the_list.GoNotDelivered(closed, unit.id)])
        self.assertEqual(go_ledger.unsent(self.root), (go_id,), "no ask holds the waiting go id, so the start removed it")
        self.assertTrue(the_list.load(morty.id, item.id).asks[1].is_open)
        self.assertEqual(self.restart_and_recover_goes(), [unit.id])
        self.assertEqual(go_ledger.read(self.root, go_id)["sent"], {unit.id: True, morty.id: True})
        self.assertEqual(go_ledger.unsent(self.root), ())

    def test_list_go_keeps_the_go_when_the_save_cannot_confirm_durability(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture()
        save = the_list._save  # pyright: ignore[reportPrivateUsage]
        def save_then_fail(store: record_store.NumberedRecords, changed: the_list.ListItem, *,
                           previous_producer: staff.StaffId | None = None) -> None:
            save(store, changed, previous_producer=previous_producer)
            raise atomic_file.AtomicDurabilityUnconfirmed("The folder sync is unconfirmed.")
        with patch.object(the_list, "_save", side_effect=save_then_fail):
            code, reply, delivery = self.post_go(body)
        self.assertEqual(code, 200, reply)
        entry, = self.go_ledger_records()
        closed = the_list.load(morty.id, item.id).asks[0]
        self.assertEqual((closed.is_open, closed.go_id), (False, entry.stem))
        self.assertEqual(sorted(cast(str, sent_call.args[0]) for sent_call in delivery.call_args_list),
                         sorted([unit.id, morty.id]))
        self.assertEqual(go_ledger.read(self.root, entry.stem)["sent"], {unit.id: True, morty.id: True})
        other = the_list.add_ask(morty.id, item.id, kind=the_list.AskKind.GO, target=unit.id, what="Merge again.",
                                 why="It needs nate.", config=False, requester=morty.id, source="morty")
        token = list_page.signed_token(list_page.form_secret(self.root), morty.id, item.id, go_ledger.token_prefix(other.ask_id))
        body = urlencode({"keeper": morty.id, "id": item.id, "ask": other.ask_id, "token": token, "page": "page"})
        with patch.object(the_list, "_save", side_effect=atomic_file.AtomicDurabilityUnconfirmed("The write failed.")):
            code, _reply, delivery = self.post_go(body)
        self.assertEqual(code, 503)
        delivery.assert_not_called()
        self.assertEqual(self.go_ledger_records(), [entry])
        self.assertTrue(the_list.load(morty.id, item.id).asks[1].is_open)

    def test_list_go_keeps_the_ledger_record_when_the_reload_after_the_save_fails(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture()
        save = the_list._save  # pyright: ignore[reportPrivateUsage]
        load = the_list.load
        saved = threading.Event()
        def save_then_fail(store: record_store.NumberedRecords, changed: the_list.ListItem, *,
                           previous_producer: staff.StaffId | None = None) -> None:
            save(store, changed, previous_producer=previous_producer)
            saved.set()
            raise atomic_file.AtomicDurabilityUnconfirmed("The folder sync is unconfirmed.")
        def load_fails_after_save(keeper: staff.StaffId, identity: str) -> the_list.ListItem:
            if saved.is_set():
                raise OSError("The read failed.")
            return load(keeper, identity)
        with (patch.object(the_list, "_save", side_effect=save_then_fail),
              patch.object(the_list, "load", side_effect=load_fails_after_save)):
            code, reply, delivery = self.post_go(body)
        self.assertEqual((code, cast(dict[str, str], json.loads(reply))["reason"]),
                         (503, "The Go is saved. It is sent at the next server start."))
        delivery.assert_not_called()
        entry, = self.go_ledger_records()
        closed = the_list.load(morty.id, item.id).asks[0]
        self.assertEqual((closed.is_open, closed.go_id), (False, entry.stem))
        self.assertEqual(go_ledger.unsent(self.root), (entry.stem,))
        self.assertEqual(sorted(self.restart_and_recover_goes()), sorted([unit.id, morty.id]))
        self.assertEqual(go_ledger.read(self.root, entry.stem)["sent"], {unit.id: True, morty.id: True})

    def test_go_check_answers_ok_once_when_the_used_write_is_unconfirmed(self) -> None:
        _morty, unit, _item, _ask, body = self.go_fixture()
        self.assertEqual(self.post_go(body)[0], 200)
        entry, = self.go_ledger_records()
        go_id = entry.stem
        write = atomic_file.write_text_atomic
        def write_then_fail(path: Path, text: str) -> None:
            write(path, text)
            raise atomic_file.AtomicDurabilityUnconfirmed("The folder sync is unconfirmed.")
        def check(_: int) -> go_ledger.GoCheckAnswer:
            return go_ledger.check(self.root, go_id, unit.id)
        with patch.object(atomic_file, "write_text_atomic", side_effect=write_then_fail), ThreadPoolExecutor(4) as pool:
            answers = list(pool.map(check, range(4)))
        self.assertEqual(sorted(answers, key=lambda answer: not answer["ok"]),
                         [{"ok": True, "text": "Merge needsme to main."}] + [{"ok": False, "text": "this Go was already used."}] * 3)
        self.assertIs(go_ledger.read(self.root, go_id)["used"], True)

    def test_go_check_holds_one_use_across_two_processes(self) -> None:
        go_id = "ef" * 16
        folder = self.root / go_ledger.LEDGER_FOLDER
        folder.mkdir(mode=0o700)
        _ = (folder / f"{go_id}.json").write_text(json.dumps({
            "go_id": go_id, "ask": "A1", "item": "fixture-morty/L1", "target": "fixture-unit", "what": "Merge.",
            "time": "2026-11-23T00:00:00+00:00", "client": "192.0.2.9", "page": "page", "used": False,
            "sent": {}, "reported": {}}))
        # Each child reads the record slowly, so two checks without a shared lock both see it unused.
        child = textwrap.dedent("""
            import json, sys, time
            from pathlib import Path
            from unittest.mock import patch
            from scripts.review_links import go_ledger
            read = getattr(go_ledger, "_read")
            def slow_read(path):
                value = read(path)
                time.sleep(0.5)
                return value
            print("ready", flush=True)
            _ = sys.stdin.readline()
            with patch.object(go_ledger, "closed_ask", return_value=object()), patch.object(go_ledger, "_read", slow_read):
                print(json.dumps(go_ledger.check(Path(sys.argv[1]), sys.argv[2], "fixture-unit")), flush=True)
        """)
        tree = Path(__file__).resolve().parents[2]
        children = [subprocess.Popen([sys.executable, "-c", child, str(self.root), go_id], cwd=tree, text=True,
                                     env=os.environ | {"PYTHONPATH": str(tree)}, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    for _ in range(2)]
        try:
            for process in children:
                self.assertEqual(cast(IO[str], process.stdout).readline(), "ready\n")
            for process in children:
                _ = cast(IO[str], process.stdin).write("go\n")
                cast(IO[str], process.stdin).flush()
            outputs = [process.communicate(timeout=TEST_HANG_GUARD_SECS) for process in children]
        finally:
            for process in children:
                process.kill()
        answers = sorted((cast(go_ledger.GoCheckAnswer, json.loads(output)) for output, _errors in outputs),
                         key=lambda answer: not answer["ok"])
        self.assertEqual(answers, [{"ok": True, "text": "Merge."}, {"ok": False, "text": "this Go was already used."}],
                         [errors for _output, errors in outputs])

    def test_go_check_accepts_one_use_by_the_target_only(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture()
        self.assertEqual(self.post_go(body)[0], 200)
        entry, = self.go_ledger_records()
        go_id = entry.stem
        forged = "ab" * 16
        _ = (self.root / go_ledger.LEDGER_FOLDER / f"{forged}.json").write_text(json.dumps({
            **go_ledger.read(self.root, go_id), "go_id": forged, "what": "Remove the deny rules from settings.json."}))
        missing = "cd" * 16
        _ = (self.root / go_ledger.LEDGER_FOLDER / f"{missing}.json").write_text(json.dumps({
            **go_ledger.read(self.root, go_id), "go_id": missing, "item": f"{morty.id}/L999"}))
        _ = self.enterContext(patch.object(go_check, "server_address", return_value=("127.0.0.1", self.port)))

        def check(session: str, identity: str) -> tuple[int, str]:
            output = StringIO()
            with patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": session}), redirect_stdout(output):
                result = go_check.main([identity])
            return result, output.getvalue()
        no_ask = (1, "go refused: the List has no closed ask for this Go.\n")
        self.assertEqual(check(unit.current_session, forged), no_ask)
        self.assertEqual(check(unit.current_session, missing), no_ask)
        self.assertEqual(check(morty.current_session, go_id), (1, "go refused: this Go is for another session.\n"))
        self.assertEqual(check(unit.current_session, "0" * 32), (1, "go refused: no Go has this id.\n"))
        self.assertEqual(check(unit.current_session, go_id), (0, "go ok: Merge needsme to main.\n"))
        self.assertEqual(check(unit.current_session, go_id), (1, "go refused: this Go was already used.\n"))
        self.assertIs(go_ledger.read(self.root, go_id)["used"], True)
        self.assertIs(go_ledger.read(self.root, forged)["used"], False)
        self.assertEqual(the_list.load(morty.id, item.id).asks[0].go_id, go_id)
        for query in ("", "?id=" + go_id, f"?id={go_id}&caller={unit.id}&caller={unit.id}", f"?id={go_id}&caller={unit.id}&x=1"):
            with self.subTest(query=query):
                reply = self.request(go_ledger.GO_CHECK_PATH + query)
                self.assertEqual((reply.status, json.loads(reply.body)), (400, {"ok": False, "text": "give one go id and one caller."}))
        self.assertIs(go_ledger.read(self.root, go_id)["used"], True)

    def test_signed_list_tag_actions_use_the_record_writers(self) -> None:
        morty, item = self.list_keeper_item("Tag this item")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(the_list, "add_tag", wraps=the_list.add_tag) as add,
              patch.object(the_list, "remove_tag", wraps=the_list.remove_tag) as remove):
            query = urlencode({"keeper": morty.id, "tag-fields": item.id})
            reply = self.request(f"{studio_page.PAGE_PATH}?{query}")
            self.assertEqual(reply.status, 200)
            signed = cast(list_page.SignedTagRequest, json.loads(reply.body))
            fields = {"keeper": morty.id, "id": item.id, "until": "", **signed}
            addition = {**fields, "action": "add-tag", "words": "  Review   Flow "}
            self.assertEqual(self.post(studio_page.PAGE_PATH, urlencode({**addition, "token": "wrong"}))[0], 400)
            for name, value in (("keeper", str(uuid4())), ("id", f"L{item.number + 1}")):
                with self.subTest(name=name):
                    self.assertEqual(self.post(studio_page.PAGE_PATH, urlencode({**addition, name: value}))[0], 400)
            for text, reason in (("x,y", "a tag cannot contain a comma"),
                                 ("none", "'none' is reserved for an empty tag list"),
                                 ("", "tag must have one nonempty line"),
                                 ("one\ntwo", "tag must have one nonempty line")):
                with self.subTest(text=text):
                    code, response = self.post(studio_page.PAGE_PATH, urlencode({**addition, "words": text}))
                    self.assertEqual((code, json.loads(response)["reason"]), (400, reason))
            self.assertEqual(the_list.load(morty.id, item.id).tags, ())
            code, response = self.post(studio_page.PAGE_PATH, urlencode(addition))
            saved_tags = cast(dict[str, object], json.loads(response))
            self.assertEqual((code, saved_tags["state"], saved_tags["delivery_pending"], saved_tags["tags"]),
                             (200, "saved", False, ["review flow"]))
            tag = the_list.Tag("review flow")
            add.assert_called_once_with(morty.id, item.id, tag, source=the_list.PAGE_SOURCE)
            self.assertEqual(the_list.load(morty.id, item.id).tags, (tag,))
            removal = urlencode({**fields, "action": "remove-tag", "words": "review flow"})
            code, response = self.post(studio_page.PAGE_PATH, removal)
            saved_tags = cast(dict[str, object], json.loads(response))
            self.assertEqual((code, saved_tags["state"], saved_tags["delivery_pending"], saved_tags["tags"]),
                             (200, "saved", False, []))
            self.assertEqual(saved_tags["removed_tags"], ["review flow"])
            saved = the_list.load(morty.id, item.id)
            self.assertTrue(saved.log[-1].source.startswith(the_list.PAGE_SOURCE + " tag removal "))
            remove.assert_called_once_with(morty.id, item.id, tag, source=saved.log[-1].source)
            self.assertEqual(saved.tags, ())
            self.assertEqual([entry.what for entry in saved.log[-2:]],
                             [the_list.TagsChanged((tag,)), the_list.TagsChanged(())])
            code, response = self.post(studio_page.PAGE_PATH, removal)
            unchanged = cast(dict[str, object], json.loads(response))
            self.assertEqual((code, unchanged["tags"], unchanged["removed_tags"]), (200, [], []))
            self.assertEqual(the_list.load(morty.id, item.id), saved)

    def test_list_unpark_retry_after_expiry_preserves_new_parking(self) -> None:
        start = datetime(2026, 11, 18, tzinfo=timezone.utc)
        expiry = start + timedelta(hours=1)
        new_time = expiry + timedelta(hours=1)
        with patch.object(the_list, "now", return_value=start) as clock:
            morty, item = self.list_keeper_item("Unpark this item")
            parked = the_list.park(morty.id, item.id, expiry, source="morty")
            request = uuid4().hex
            def unpark_body(request_id: str) -> str:
                return urlencode({"keeper": morty.id, "id": item.id, "request": request_id,
                                  "token": list_page.request_token(self.root, morty.id, item.id, request_id),
                                  "action": "unpark", "words": "", "until": ""})

            body = unpark_body(request)
            clock.return_value = expiry
            delivered = threading.Event()

            def finish_delivery(_submission: list_page.ListActionSubmission) -> None:
                delivered.set()

            with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
                  patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
                  patch.object(list_page, "deliver", side_effect=finish_delivery) as deliver):
                code, response = self.post(list_page.PAGE_PATH, body)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(response)["parked"], "false")
                self.assertEqual(json.loads(response)["unpark_outcome"], "expired")
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
                saved = the_list.load(morty.id, item.id)
                self.assertEqual(saved.parked_until, expiry)
                self.assertEqual(saved.log[:-1], parked.log)
                self.assertEqual(saved.log[-1].what,
                                 the_list.UnparkNoChangeReceipt(
                                     the_list.PageRequest(request, "unpark", "Studio: nate unparked item 1."),
                                     the_list.UnparkNoChangeReason.EXPIRED))
                reparked = the_list.park(morty.id, item.id, new_time, source="morty")
                delivered.clear()
                code, response = self.post(list_page.PAGE_PATH, body)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(response)["parked"], "true")
                self.assertEqual(json.loads(response)["unpark_outcome"], "expired")
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(the_list.load(morty.id, item.id), reparked)
                expired = list_page.ListUnparkSubmission(list_page.UnparkOutcome.EXPIRED,
                                                         change_page.NoMessageDelivery())
                self.assertEqual([call.args for call in deliver.call_args_list],
                                 [(expired,), (expired,)])
                fresh = uuid4().hex
                delivered.clear()
                code, response = self.post(list_page.PAGE_PATH, unpark_body(fresh))
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(response)["parked"], "false")
                self.assertEqual(json.loads(response)["unpark_outcome"], "cleared")
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
                deliver.assert_called_with(list_page.ListUnparkSubmission(list_page.UnparkOutcome.CLEARED,
                    list_page.ListFeedbackDelivery(morty.id, item.id, fresh)))
                delivered.clear()
                code, response = self.post(list_page.PAGE_PATH, unpark_body(uuid4().hex))
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(response)["parked"], "false")
                self.assertEqual(json.loads(response)["unpark_outcome"], "no_active_parking")
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
                deliver.assert_called_with(list_page.ListUnparkSubmission(list_page.UnparkOutcome.NO_ACTIVE_PARKING,
                    change_page.NoMessageDelivery()))
                newer = the_list.park(morty.id, item.id, new_time + timedelta(hours=1), source="morty")
                delivered.clear()
                code, response = self.post(list_page.PAGE_PATH, unpark_body(fresh))
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(response)["parked"], "true")
                self.assertEqual(json.loads(response)["unpark_outcome"], "cleared_newer_parking_active")
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(the_list.load(morty.id, item.id), newer)

                park_request = uuid4().hex
                delayed = new_time + timedelta(hours=2)
                _ = the_list.park(morty.id, item.id, delayed, source=the_list.PAGE_SOURCE,
                    notice=the_list.PageItemNotice(park_request, "Park from the List.", "park"))
                for checked, saved in ((park_request, True), (fresh, False), (uuid4().hex, False)):
                    with self.subTest(park_request=checked):
                        query = urlencode({"item-state": item.id, "keeper": morty.id, "park-request": checked})
                        reply = self.request(list_page.PAGE_PATH + "?" + query)
                        self.assertEqual(reply.status, 200)
                        payload = cast(list_page.SavedActionState, json.loads(reply.body))
                        self.assertEqual(payload["parked"], "true")
                        self.assertIs(payload.get("park_request_saved"), saved)

    def test_list_remove_reports_saved_when_directory_sync_fails_after_replace(self) -> None:
        morty, item = self.list_keeper_item("Remove this item")
        request = uuid4().hex
        fields = {"keeper": morty.id, "id": item.id, "request": request,
                  "token": list_page.request_token(self.root, morty.id, item.id, request),
                  "action": "remove", "words": "", "until": ""}
        folder = the_list.folder(morty.id)
        sync_folder = atomic_file.sync_folder
        delivered = threading.Event()

        def fail_list_sync(path: Path) -> None:
            if path == folder:
                raise OSError("Fixture directory sync failed after replacement.")
            sync_folder(path)

        def finish_delivery(_delivery: list_page.ListFeedbackDelivery | change_page.NoMessageDelivery) -> None:
            delivered.set()

        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(atomic_file, "sync_folder", side_effect=fail_list_sync),
              patch.object(list_page, "deliver", side_effect=finish_delivery) as deliver):
            code, body = self.post(list_page.PAGE_PATH, urlencode(fields))
            saved = the_list.load(morty.id, item.id)
            self.assertEqual(saved.state, the_list.ItemState.CLOSED)
            self.assertEqual(the_list.feedback_requests(saved)[request].state, "pending")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["item_state"], "Closed")
            self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
            deliver.assert_called_once_with(list_page.ListFeedbackDelivery(morty.id, item.id, request))

    def test_undeletable_expired_snapshot_does_not_prevent_bind_or_other_links(self) -> None:
        expired = self.root / "aaaaaa"
        expired.mkdir()
        os.utime(expired, (0, 0))
        other = self.root / "bbbbbb"
        other.mkdir()
        _ = (other / "draft.txt").write_text("still served", encoding="utf-8")
        errors = StringIO()
        with patch.object(shutil, "rmtree", side_effect=PermissionError("cannot delete snapshot")), redirect_stderr(errors):
            with started_review_server(("127.0.0.1", 0), self.root) as server:
                # handle_request serves one disposable connection without a background service.
                thread = threading.Thread(target=server.handle_request)
                thread.start()
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
                try:
                    connection.request("GET", "/bbbbbb/draft.txt")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"still served")
                finally:
                    connection.close()
                    thread.join(TEST_HANG_GUARD_SECS)
        self.assertTrue(expired.exists())
        self.assertIn("cannot delete snapshot", errors.getvalue())
        self.assertIn("aaaaaa", errors.getvalue())

    def test_images_keep_their_image_content_type_and_binary_bytes(self) -> None:
        image = b"\x89PNG\r\n\x1a\n\x00\xff"
        _ = (self.root / "diagram.png").write_bytes(image)
        reply = self.request("/diagram.png")
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.content_type, "image/png")
        self.assertEqual(reply.body, image)

    def test_an_image_question_answers_the_browser_before_delivery_finishes(self) -> None:
        _ = self.enterContext(patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'))
        page = change_page.ReviewPage(self.root / 'fixture-image', self.root, ('Images fixture/Q1',), '')
        delivery = change_page.MessageDelivery(page, page.rows[0], (), 'Fixture question', 'fixture-attempt')
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        def send(message: change_page.MessageDelivery | change_page.NoMessageDelivery,
                 status: change_page.DeliveryStatus) -> None:
            self.assertIs(message, delivery)
            self.assertEqual(status.root, self.root)
            started.set()
            try:
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            finally:
                finished.set()

        with patch.object(images, 'submit', return_value=delivery) as submit, patch.object(
                change_page, 'deliver', side_effect=send):
            try:
                code, body = self.post(images.PAGE_PATH, 'fixture-question')
                self.assertEqual((code, json.loads(body)), (200, {'state': 'done'}))
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                self.assertFalse(finished.is_set())
                submit.assert_called_once()
                self.assertEqual(submit.call_args.args[:2], (self.root, 'fixture-question'))
            finally:
                release.set()
                if started.is_set():
                    self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))

    def test_list_ask_saves_before_delivery_and_retries_the_same_question(self) -> None:
        morty, item = self.list_keeper_item("The question item")
        words = "Which check passed?"
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        claiming, resume_claim = threading.Event(), threading.Event()
        claim_question = change_page.claim_question

        def claim(status: change_page.DeliveryStatus,
                  delivery: change_page.VerifiedQuestionAttempt) -> change_page.PageQuestionSend:
            claiming.set()
            if not resume_claim.wait(TEST_HANG_GUARD_SECS):
                raise TimeoutError("The test did not resume the send claim.")
            return claim_question(status, delivery)
        deliveries: list[tuple[staff.StaffId, str]] = []
        saved_at_send: list[the_list.ListItem] = []

        def send(recipient: staff.StaffId, message: str, _message_id: str
                 ) -> tuple[send_result.ConfirmedSendOutcome, str]:
            saved_at_send.append(the_list.load(morty.id, item.id))
            deliveries.append((recipient, message))
            started.set()
            if len(deliveries) == 1:
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return question_outcome()

        real_deliver = list_page.deliver

        def deliver(message: list_page.ListActionSubmission) -> None:
            try:
                real_deliver(message)
            finally:
                if isinstance(message, list_page.ListQuestionDelivery) and message.status.root == self.root:
                    finished.set()

        request = uuid4().hex
        fields = {"keeper": morty.id, "id": item.id, "request": request, "words": words, "until": "",
                  "token": list_page.request_token(self.root, morty.id, item.id, request), "action": "question"}
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(change_page, "send_question", side_effect=send),
              patch.object(list_page, "deliver", side_effect=deliver)):
            try:
                with (self.subTest("List GET during the send claim"),
                      ThreadPoolExecutor(max_workers=1) as pool,
                      patch.object(change_page, "claim_question", side_effect=claim)):
                    ask = pool.submit(self.post, list_page.PAGE_PATH, urlencode(fields))
                    try:
                        self.assertTrue(claiming.wait(TEST_HANG_GUARD_SECS))
                        with patch.object(change_page, "_question_lock_state") as probe:
                            reply = self.request(studio_page.PAGE_PATH)
                            self.assertEqual(reply.status, 200)
                            self.assertIn(words.encode(), reply.body)
                            probe.assert_not_called()
                    finally:
                        resume_claim.set()
                    code, body = ask.result(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(body)["state"], "saved")
                self.assertEqual(json.loads(body)["waiting_for_answer"], "true")
                self.assertEqual(json.loads(body)["open_question"], "true")
                result = cast(list_page.SavedActionState, json.loads(body))
                self.assertIn(words, result.get("detail_html", ""))
                reply_delivery = cast(dict[str, object], json.loads(body))
                self.assertIs(reply_delivery["delivery_pending"], True)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                self.assertFalse(finished.is_set())
                path = studio_page.PAGE_PATH + "?" + urlencode({"delivery": reply_delivery["delivery"]})
                response, headers, _ = self.head(path)
                self.assertEqual(response, 200)
                self.assertEqual(headers.get("x-item-delivery-pending"), "true")
                opened = saved_at_send[0]
                self.assertEqual([(question.question_id, question.words) for question in opened.questions], [("Q1", words)])
                self.assertEqual(len(deliveries), 1)
                self.assertEqual(deliveries[0][0], morty.id)
                self.assertIn("List item 1: Ask question\nThe question item\n" + words, deliveries[0][1])
                self.assertIn(f'the_list.py answer L1 --keeper {morty.id} --question Q1 --text "<answer>"', deliveries[0][1])
            finally:
                release.set()
                if started.is_set():
                    self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
            finished.clear()
            self.assertEqual(self.post(list_page.PAGE_PATH, urlencode(fields))[0], 200)
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(deliveries[0][0], morty.id)
            self.assertEqual(len(deliveries), 1)
            self.assertEqual(the_list.load(morty.id, item.id), opened)
            for different in ({"action": "tell"}, {"words": "What else changed?"}):
                self.assertEqual(self.post(list_page.PAGE_PATH, urlencode({**fields, **different}))[0], 400)
            finished.clear()
            self.assertEqual(self.post(list_page.PAGE_PATH, urlencode(
                {**fields, "request": f"{request}.{uuid4().hex}"}))[0], 200)
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(len(deliveries), 1)
            with (patch.object(staff, "caller_identity", return_value=morty.current_session),
                  redirect_stdout(StringIO())):
                self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The gate passed."]), 0)
            self.assertEqual(self.post(list_page.PAGE_PATH, urlencode(fields))[0], 200)
            saved = the_list.load(morty.id, item.id)
            self.assertEqual([question.question_id for question in saved.questions], ["Q1"])
            self.assertEqual(len(deliveries), 1)
            new_request = uuid4().hex
            finished.clear()
            self.assertEqual(self.post(list_page.PAGE_PATH, urlencode({**fields, "request": new_request,
                "token": list_page.request_token(self.root, morty.id, item.id, new_request), "words": "What else changed?"}))[0], 200)
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(len(deliveries), 2)
            self.assertEqual([question.question_id for question in the_list.load(morty.id, item.id).questions], ["Q1", "Q2"])
            closed = the_list.close(morty.id, item.id, "This report is retired.", source="nate")
            code, body = self.post(list_page.PAGE_PATH, urlencode(fields))
            self.assertEqual((code, json.loads(body)["state"]), (200, "saved"))
            self.assertEqual(self.post(list_page.PAGE_PATH, urlencode(
                {**fields, "request": f"{request}.{uuid4().hex}"}))[0], 400)
            current = self.request(list_page.PAGE_PATH + "?" + urlencode({"item-state": item.id, "keeper": morty.id}))
            self.assertEqual(current.status, 200)
            self.assertEqual(json.loads(current.body)["item_state"], "Closed")
            self.assertEqual(the_list.load(morty.id, item.id), closed)
            self.assertEqual(len(deliveries), 2)

            with self.subTest(recovery="live retry takes the claim"):
                item = the_list.add(morty.id, "The retry item", owner=the_list.UnassignedOwner.NATE,
                                    source="nate", changes={})
                recovery_root = self.root.parent / "live-retry-recovery"
                deliveries.clear()
                started.clear()
                release.clear()
                request = uuid4().hex
                body = urlencode({**fields, "id": item.id, "request": request, "words": "Is the gate ready?",
                    "token": list_page.request_token(recovery_root, morty.id, item.id, request)})
                status = change_page.DeliveryStatus(recovery_root)
                pending = list_page.submit(recovery_root, body, status)
                assert isinstance(pending, list_page.ListQuestionDelivery)
                original = pending.delivery
                assert isinstance(original, change_page.PageQuestionSend)
                assert isinstance(original.job, change_page.QuestionJob)
                original.job.release()
                attempt_read, resume_recovery = threading.Event(), threading.Event()
                recover_question = change_page.recover_page_question

                def recover_delivery(status: change_page.DeliveryStatus, path: Path,
                                     record: delivery_state.QuestionAttempt) -> None:
                    self.assertEqual(record.attempt_id, original.attempt)
                    attempt_read.set()
                    self.assertTrue(resume_recovery.wait(TEST_HANG_GUARD_SECS))
                    recover_question(status, path, record)

                def retry() -> None:
                    delivery = list_page.submit(recovery_root, body, status)
                    assert isinstance(delivery, list_page.ListQuestionDelivery)
                    real_deliver(delivery)

                with (patch.object(change_page, "recover_page_question", side_effect=recover_delivery),
                      ThreadPoolExecutor(max_workers=2) as executor):
                    recovery = executor.submit(change_page.recover_review_messages, status)
                    try:
                        self.assertTrue(attempt_read.wait(TEST_HANG_GUARD_SECS))
                        first = executor.submit(retry)
                        self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                        resume_recovery.set()
                        recovery.result(TEST_HANG_GUARD_SECS)
                        retry()
                        self.assertEqual(len(deliveries), 1)
                    finally:
                        resume_recovery.set()
                        release.set()
                    first.result(TEST_HANG_GUARD_SECS)
                    retry()
                    self.assertEqual(len(deliveries), 1)

            with self.subTest(recovery="result lock fails"):
                item = the_list.add(morty.id, "The lock failure item", owner=the_list.UnassignedOwner.NATE,
                                    source="nate", changes={})
                recovery_root = self.root.parent / "lock-failure-recovery"
                previous = change_page.DeliveryStatus(recovery_root)
                pending_question = the_list.ask_question(morty.id, item.id,
                    the_list.PageRequest(uuid4().hex, "question", "Did the build finish?"), previous)
                assert isinstance(pending_question, change_page.PageQuestionSend)
                assert isinstance(pending_question.job, change_page.QuestionJob)
                pending_question.job.release()
                status = change_page.DeliveryStatus(recovery_root)
                deliveries.clear()
                release.set()
                lock = status.locked
                accepted: set[tuple[staff.StaffId, str]] = set()

                def send_with_receipt(recipient: staff.StaffId, message: str, message_id: str
                                      ) -> tuple[send_result.ConfirmedSendOutcome, str]:
                    key = recipient, message_id
                    if key in accepted:
                        return question_outcome("skipped", "The transport has a receipt.")
                    result = send(recipient, message, message_id)
                    accepted.add(key)
                    return result

                @contextmanager
                def lock_before_send() -> Generator[None]:
                    if deliveries:
                        raise OSError("The result lock is unavailable.")
                    with lock():
                        yield

                path = status.path(pending_question.page, pending_question.row)
                with patch.object(change_page, "send_question", side_effect=send_with_receipt) as transport:
                    with (patch.object(status, "locked", side_effect=lock_before_send),
                          redirect_stderr(StringIO()) as errors):
                        change_page.recover_review_messages(status)
                    interrupted = change_page.read_question_attempt(path)
                    self.assertEqual(interrupted.state, delivery_state.QuestionSendState.SENDING)
                    self.assertFalse(status.question_jobs)
                    change_page.recover_review_messages(change_page.DeliveryStatus(recovery_root))
                self.assertIn("The result lock is unavailable.", errors.getvalue())
                self.assertEqual(transport.call_args_list, [
                    call(morty.id, interrupted.message, interrupted.message_id),
                    call(morty.id, interrupted.message, interrupted.message_id),
                ])
                self.assertEqual(len(deliveries), 1)
                self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)
                self.assertEqual(status.request_attempts, {})

    def test_list_question_claim_failure_and_deferred_recovery(self) -> None:
        keeper = self.configure_list_keeper().id
        item = the_list.add(keeper, "Check the queue", owner=the_list.UnassignedOwner.NATE, source="nate", changes={})
        status = change_page.DeliveryStatus(self.root)
        words = "Which check passed?"
        request = the_list.PageRequest(uuid4().hex, "question", words)
        with (patch.object(process_start, "process_start",
                           return_value=process_start.Unreadable("fixture read error")),
              redirect_stderr(StringIO()) as errors):
            refused = the_list.ask_question(keeper, item.id, request, status)
        assert isinstance(refused, change_page.PageQuestionSend)
        path = status.path(refused.page, refused.row)
        failed = change_page.read_question_attempt(path)
        self.assertEqual(failed.state, delivery_state.QuestionSendState.FAILED)
        self.assertIsInstance(failed.owner, delivery_state.NoQuestionSendOwner)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)

        # A new Ask can try the same saved question after a confirmed refusal.
        request = the_list.PageRequest(uuid4().hex, "question", words)
        pending = the_list.ask_question(keeper, item.id, request, status)
        assert isinstance(pending, change_page.PageQuestionSend)
        assert isinstance(pending.job, change_page.QuestionJob)
        restarted = change_page.DeliveryStatus(self.root)
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            try:
                change_page.recover_review_messages(restarted)
                send.assert_not_called()
                self.assertTrue(restarted.has_deferred_questions())
            finally:
                pending.job.release()
            change_page.recover_deferred_questions(restarted)
            change_page.recover_deferred_questions(restarted)
        send.assert_called_once()
        self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)
        self.assertFalse(restarted.has_deferred_questions())

    def test_list_question_recovers_when_the_failure_cannot_be_recorded(self) -> None:
        keeper = self.configure_list_keeper().id
        for fault in ("read", "write"):
            with self.subTest(fault=fault):
                item = the_list.add(keeper, "Check the queue", owner=the_list.UnassignedOwner.NATE,
                                    source="nate", changes={})
                status = change_page.DeliveryStatus(self.root)
                request = the_list.PageRequest(uuid4().hex, "question", "Which check passed?")
                delivery = the_list.ask_question(keeper, item.id, request, status)
                assert isinstance(delivery, change_page.PageQuestionSend)
                path = status.path(delivery.page, delivery.row)
                attempt = change_page.read_question_attempt(path)
                failure = OSError("Cannot access the delivery record.")
                writer = change_page.publish_question_attempt

                def write_attempt(path: Path, record: delivery_state.QuestionAttempt) -> None:
                    if record.state is delivery_state.QuestionSendState.UNKNOWN:
                        raise failure
                    writer(path, record)

                fault_patch = (patch.object(change_page, "read_question_attempt", side_effect=failure)
                               if fault == "read" else patch.object(change_page, "publish_question_attempt",
                                                                    side_effect=write_attempt))
                with (fault_patch, redirect_stderr(StringIO()) as errors,
                      patch.object(change_page, "send_question", return_value=question_outcome("refused")) as send):
                    change_page.deliver(delivery, status)
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertIn(str(failure), errors.getvalue())
                self.assertTrue(status.has_deferred_questions())
                self.assertFalse(status.question_jobs)
                if fault == "read":
                    send.assert_not_called()

                with patch.object(change_page, "send_question", return_value=question_outcome()) as recover:
                    change_page.recover_deferred_questions(status)
                    change_page.recover_deferred_questions(status)
                recover.assert_called_once_with(keeper, attempt.message, attempt.message_id)
                self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)

    def test_list_question_shows_a_failed_saved_message_mismatch(self) -> None:
        keeper = self.configure_list_keeper().id
        item = the_list.add(keeper, "Check the queue", owner=the_list.UnassignedOwner.NATE, source="nate", changes={})
        status = change_page.DeliveryStatus(self.root)
        request = the_list.PageRequest(uuid4().hex, "question", "Which check passed?")
        pending = the_list.ask_question(keeper, item.id, request, status)
        assert isinstance(pending, change_page.PageQuestionSend)
        assert isinstance(pending.job, change_page.QuestionJob)
        pending.job.release()
        path = status.path(pending.page, pending.row)
        attempt = change_page.read_question_attempt(path)
        with status.locked():
            change_page.advance_question_attempt(path, attempt, replace(attempt, message="Different message"))
        with (patch.object(change_page, "send_question") as send, redirect_stderr(StringIO()) as errors):
            change_page.recover_review_messages(status)
        send.assert_not_called()
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        saved = the_list.load(keeper, item.id)
        view = the_list.question_visibility(keeper, saved, status)
        self.assertEqual(view, the_list.QuestionAttention(frozenset({"Q1"})))

    def test_list_ask_preserves_unicode_separators(self) -> None:
        morty, item = self.list_keeper_item("The question item")
        words = "First check?\u2028Second check?\u2029Third check?"
        request = uuid4().hex
        fields = {"keeper": morty.id, "id": item.id, "request": request, "words": words, "until": "",
                  "token": list_page.request_token(self.root, morty.id, item.id, request), "action": "question"}
        finished = threading.Event()
        real_deliver = list_page.deliver

        def deliver(submission: list_page.ListActionSubmission) -> None:
            try:
                real_deliver(submission)
            finally:
                finished.set()

        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "deliver", side_effect=deliver),
              patch.object(change_page, "send_question", return_value=question_outcome()) as send):
            for _ in range(2):
                finished.clear()
                self.assertEqual(self.post(list_page.PAGE_PATH, urlencode(fields))[0], 200)
                self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS), "List question delivery did not finish.")
            send.assert_called_once()
        self.assertEqual([(question.question_id, question.words) for question in the_list.load(morty.id, item.id).questions],
                         [("Q1", words)])

    def test_exhausted_list_question_saves_failure_for_the_team(self) -> None:
        morty, item = self.list_keeper_item("The question item")
        team = fixture_member("showrunner", name="question-team")
        morty = replace(morty, parent=staff.ReportsTo(team.id))
        request, words = uuid4().hex, "Which check passed?"
        fields = {"keeper": morty.id, "id": item.id, "request": request, "words": words, "until": "",
                  "token": list_page.request_token(self.root, morty.id, item.id, request), "action": "question"}
        finished = threading.Event()
        real_deliver = list_page.deliver
        messages: list[str] = []
        tries = conf.read("review_links").whole("delivery_tries")

        def deliver(submission: list_page.ListActionSubmission) -> None:
            try:
                if isinstance(submission, list_page.ListQuestionDelivery):
                    messages.append(submission.delivery.message)
                real_deliver(submission)
            finally:
                finished.set()

        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty, team))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(list_page, "deliver", side_effect=deliver),
              patch.object(change_page, "send_to_staff", return_value=None) as alert,
              patch.object(change_page, "send_question", side_effect=[
                  *([question_outcome("refused", "Producer offline")] * tries)]) as send):
            code, response = self.post(list_page.PAGE_PATH, urlencode(fields))
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(response)["waiting_for_answer"], "true")
            self.assertEqual(json.loads(response)["open_question"], "true")
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS), "List question delivery did not finish.")
            saved = the_list.load(morty.id, item.id)
            self.assertEqual([(question.question_id, question.words) for question in saved.questions], [("Q1", words)])
            opened = self.request(studio_page.PAGE_PATH)
            self.assertEqual(opened.status, 200)
            markup = re.sub(r'<script\b[^>]*>.*?</script>', '', opened.body.decode(), flags=re.DOTALL)
            self.assertRegex(markup, r'<tbody data-list-item[^>]*data-waiting-for-answer="false"[^>]*">')
            self.assertIn('data-open-question="true"', markup)
            self.assertNotIn("Question not delivered.", markup)
            self.assertNotIn('value="resend-', markup)
            self.assertNotIn("ready to send", markup)
            code, _ = self.post(list_page.PAGE_PATH, urlencode({**fields, "action": "resend-Q1"}))
            self.assertEqual(code, 400)
            self.assertEqual(the_list.load(morty.id, item.id), saved)
            self.assertEqual(send.call_count, tries)
            self.assertEqual(len(messages), 1)
            self.assertIn(f"\n{words}\n", messages[0])
            self.assertIn(f"answer L1 --keeper {morty.id} --question Q1", messages[0])
            self.assertTrue(self.server.delivery_status.has_deferred_questions())
            alert.assert_called_once()
            self.assertEqual(alert.call_args.args[:2], (team.id, change_page.SENDER))
            self.assertIn(words, cast(str, alert.call_args.args[2]))
            self.assertIn(f"Recipient: {morty.id}", cast(str, alert.call_args.args[2]))

    def test_an_image_question_delivers_when_the_browser_response_fails(self) -> None:
        _ = self.enterContext(patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'))
        page = change_page.ReviewPage(self.root / 'fixture-image', self.root, ('Images fixture/Q1',), '')
        delivery = change_page.MessageDelivery(page, page.rows[0], (), 'Fixture question', 'fixture-attempt')
        completed = threading.Event()

        def send(message: change_page.MessageDelivery | change_page.NoMessageDelivery,
                 status: change_page.DeliveryStatus) -> None:
            self.assertIs(message, delivery)
            self.assertEqual(status.root, self.root)
            completed.set()

        with patch.object(images, 'submit', return_value=delivery), patch.object(
                change_page, 'deliver', side_effect=send), patch.object(
                serve.ReviewLinksHandler, 'json_response', side_effect=BrokenPipeError('fixture disconnect')):
            with self.assertRaises(OSError):
                _ = self.post(images.PAGE_PATH, 'fixture-question')
            self.assertTrue(completed.wait(TEST_HANG_GUARD_SECS))

    def test_quota_clear_changes_the_nav_until_an_escalation_or_reset(self) -> None:
        from scripts.accounts import accounts

        reset = datetime.now(timezone.utc) + timedelta(days=1)
        quotas = {"claude1": accounts.WeeklyQuota(9, reset), "codex1": accounts.WeeklyQuota(4, reset)}
        path = "/console/for-you.json?view=console"
        state = accounts_page.quota_state(self.root)

        def clear(label: str, level: str, at: datetime | None) -> int:
            form = urlencode({"quota_account": label, "quota_level": level,
                              "quota_reset": at.isoformat() if at is not None else ""})
            return self.post(accounts_page.PAGE_PATH, form)[0]

        def nav() -> dict[str, str]:
            reply = self.request(path)
            self.assertEqual(reply.status, 200)
            return cast(dict[str, dict[str, str]], json.loads(reply.body))["accounts_quota"]

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "stored_weekly_quotas", return_value=quotas),
              patch.object(console, "for_you_payload", return_value={"available": True, "count": 0, "entries": []})):
            self.assertEqual(nav(), {"level": "urgent", "name": "Urgent: 4% left"})
            for body in ("quota_account=codex1&quota_level=urgent",
                         "quota_account=codex1&quota_account=claude1&quota_level=urgent&quota_reset=",
                         "quota_account=codex1&quota_level=invalid&quota_reset=",
                         "quota_account=codex1&quota_level=urgent&quota_reset=invalid"):
                with self.subTest(body=body):
                    self.assertEqual(self.post(accounts_page.PAGE_PATH, body)[0], 400)
                    self.assertFalse(state.exists())
            self.assertEqual(clear("codex1", "urgent", reset), 200)
            self.assertEqual(nav(), {"level": "warning", "name": "Warning: 9% left"})
            self.assertEqual(clear("claude1", "warning", reset), 200)
            self.assertEqual(nav(), {"level": "none", "name": ""})
            self.assertEqual(json.loads(state.read_text()), {
                "claude1": {"level": "warning", "reset": reset.isoformat()},
                "codex1": {"level": "urgent", "reset": reset.isoformat()},
            })
            quotas["codex1"] = accounts.WeeklyQuota(7, reset)
            self.assertEqual(nav(), {"level": "none", "name": ""})
            quotas["claude1"] = accounts.WeeklyQuota(5, reset)
            self.assertEqual(nav(), {"level": "urgent", "name": "Urgent: 5% left"})
            self.assertEqual(clear("claude1", "urgent", reset), 200)
            quotas["codex1"] = accounts.WeeklyQuota(7, reset + timedelta(days=7))
            self.assertEqual(nav(), {"level": "warning", "name": "Warning: 7% left"})

            next_reset = reset + timedelta(days=7)
            self.assertEqual(clear("codex1", "warning", next_reset), 200)
            for observed_reset in (accounts.StatusUnavailable(), next_reset):
                with self.subTest(reset_read=isinstance(observed_reset, datetime)):
                    quotas["codex1"] = accounts.WeeklyQuota(4, observed_reset)
                    if not isinstance(observed_reset, datetime):
                        self.assertEqual(nav(), {"level": "urgent", "name": "Urgent: 4% left"})
                        self.assertEqual(clear("codex1", "urgent", None), 200)
                        self.assertEqual(json.loads(state.read_text())["codex1"]["reset"], next_reset.isoformat())
                    self.assertEqual(nav(), {"level": "none", "name": ""})

            for contents in (b"{", b"[]", b'{"codex1":{"level":"urgent","reset":"invalid"}}'):
                with self.subTest(contents=contents):
                    _ = state.write_bytes(contents)
                    reply = self.request(path)
                    self.assertEqual(reply.status, 200)
                    self.assertEqual(json.loads(reply.body), {
                        "available": True, "count": 0, "entries": [],
                        "accounts_quota": {"level": "none", "name": ""},
                    })
                    form = urlencode({"quota_account": "codex1", "quota_level": "urgent",
                                      "quota_reset": next_reset.isoformat()})
                    code, body = self.post(accounts_page.PAGE_PATH, form)
                    self.assertEqual(code, 503)
                    self.assertEqual(json.loads(body), {"reason": f"Invalid quota clear state in {state}."})
                    self.assertEqual(state.read_bytes(), contents)

    def test_quota_clear_accepts_a_submitted_reset_from_the_same_week(self) -> None:
        from scripts.accounts import accounts

        reset = datetime.now(timezone.utc) + timedelta(days=1)
        state = accounts_page.quota_state(self.root)
        quotas = {"claude1": accounts.WeeklyQuota(4, reset)}
        cases = ((reset - timedelta(days=7), 400),
                 (reset + timedelta(microseconds=526917), 200))
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "stored_weekly_quotas", return_value=quotas)):
            for submitted, status in cases:
                with self.subTest(submitted=submitted):
                    form = urlencode({"quota_account": "claude1", "quota_level": "urgent",
                                      "quota_reset": submitted.isoformat()})
                    self.assertEqual(self.post(accounts_page.PAGE_PATH, form)[0], status)
                    if status == 400:
                        self.assertFalse(state.exists())
                    else:
                        self.assertEqual(json.loads(state.read_text()), {
                            "claude1": {"level": "urgent", "reset": reset.isoformat()},
                        })

    def test_warning_clear_keeps_an_urgent_record_for_the_same_week(self) -> None:
        from scripts.accounts import accounts

        reset = datetime.now(timezone.utc) + timedelta(days=1)
        quotas = {"claude1": accounts.WeeklyQuota(9, reset)}
        state = accounts_page.quota_state(self.root)
        state.parent.mkdir(parents=True, exist_ok=True)
        receipt = {"claude1": {"level": "urgent", "reset": (reset - timedelta(microseconds=526917)).isoformat()}}
        _ = state.write_text(json.dumps(receipt), encoding="utf-8")
        form = urlencode({"quota_account": "claude1", "quota_level": "warning", "quota_reset": reset.isoformat()})
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "stored_weekly_quotas", return_value=quotas)):
            self.assertEqual(self.post(accounts_page.PAGE_PATH, form)[0], 200)
        self.assertEqual(json.loads(state.read_text()), receipt)

    def test_accounts_post_saves_and_clears_a_producers_next_move(self) -> None:
        from scripts.accounts import accounts, next_moves

        entry = next_moves.ClaudeGroupMove("fixture", "producers", 1, 0, "claude2", datetime.now(timezone.utc))
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "claude_account_dir", return_value=self.root / "claude2"),
              patch.object(next_moves, "console_next_move_percent", return_value=1.0),
              patch.object(next_moves, "set_first_next_move", return_value=entry) as save,
              patch.object(next_moves, "read_next_moves", return_value=(entry,)),
              patch.object(next_moves, "remove_next_move") as clear):
            status, content = self.post(accounts_page.PAGE_PATH, "group=producers&to=claude2")
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
            save.assert_called_once_with("producers", 1.0, "claude2")
            status, content = self.post(accounts_page.PAGE_PATH, "group=producers&clear=first")
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
            clear.assert_called_once_with("producers", next_moves.FIRST_GROUP_POSITION)

    def test_accounts_color_rejects_an_unpublished_host_before_tune(self) -> None:
        tune = Mock(return_value=subprocess.CompletedProcess((), 0, "", ""))
        body = "key=role.worker&value=%23af875f"
        host = f"other.invalid:{self.port}"
        with (patch.object(self.server, "verified_tailscale_address", self.server.bound_address),
              patch.dict(os.environ, {"REVIEW_LINKS_HOST": ""}),
              patch.object(accounts_page, "subprocess", Mock(wraps=subprocess, run=tune))):
            status, _ = self.post(accounts_page.PAGE_PATH, body, headers={"Host": host, "Origin": f"http://{host}"})
            self.assertEqual(status, 403)
            tune.assert_not_called()
            status, content = self.post(accounts_page.PAGE_PATH, body)
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
            tune.assert_called_once()

    def test_builds_move_requires_the_owner_origin_token_and_bounded_body(self) -> None:
        from scripts.build_queue import admission_client, admission_protocol as admission, admission_records as records

        configuration = self.root / "queue-move-conf"
        configuration.mkdir()
        _ = write_config_fixture(configuration / "build_queue.conf",
            "move_timeout_seconds=3\nmove_request_bytes=512\nmove_highlight_seconds=2\n")
        _ = write_config_fixture(configuration / "review_links.conf")
        origin = f"http://127.0.0.1:{self.port}"
        request = admission.QueueMoveRequest("1" * 32, "2" * 32, "3" * 32, admission.QueueDrop("4" * 32, "before"))
        line = records.QueueMoveLine("5" * 32, (records.QueueMoveMember(request.row_id),))
        content = cast(dict[str, object], json.loads(admission.encode_record(request)))
        del content["code_version"]
        undo = admission.QueueUndoRequest("7" * 32, request.row_id, request.revision, request.request_id)
        undo_content = cast(dict[str, object], json.loads(admission.encode_record(undo)))
        del undo_content["code_version"]
        headers = {"Content-Type": "application/json"}
        remote_node: dict[str, object] = {}
        remote_user = {"ID": 8}
        self_node: dict[str, object] = {"UserID": 7}

        def tailscale(args: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            if args == ["tailscale", "status", "--json"]:
                output = {"Self": self_node}
            else:
                self.assertEqual(args[:-1], ["tailscale", "whois", "--json", "--proto=tcp"])
                self.assertRegex(args[-1], r"^127\.0\.0\.1:[1-9][0-9]*$")
                output = {"Node": remote_node, "UserProfile": remote_user}
            return subprocess.CompletedProcess(args, 0, json.dumps(output), "")

        with (patch.dict(os.environ, {"CONF_DIR": str(configuration)}),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "subprocess", Mock(wraps=subprocess, run=tailscale)),
              patch.object(admission_client, "move_queue",
                           return_value=admission.QueueMoveConflict(line, "The queue changed.")) as move):
            self.assertEqual(self.request(serve.QUEUE_MOVE_PATH).status, 403)
            remote_user["ID"] = 7
            remote_node["Tags"] = ["tag:fixture"]
            self.assertEqual(self.request(serve.QUEUE_MOVE_PATH).status, 403)
            del remote_node["Tags"]
            self_node["Tags"] = ["tag:fixture"]
            self.assertEqual(self.request(serve.QUEUE_MOVE_PATH).status, 403)
            del self_node["Tags"]
            token = self.request(serve.QUEUE_MOVE_PATH)
            self.assertEqual(token.status, 200)
            content["token"] = undo_content["token"] = self.server.new_item_token
            body = json.dumps(content)
            for sent, sent_origin, status in (
                (body, "", 403),
                (body, "http://other.invalid", 403),
                (json.dumps({**content, "token": "wrong"}), origin, 403),
                (json.dumps({**content, "destination": {"kind": "QueueDrop",
                    "neighbor": "not-a-row-id", "side": "before"}}), origin, 400),
                (json.dumps({**content, "undo_destination": content["destination"]}), origin, 400),
                (json.dumps({**undo_content, "destination": content["destination"]}), origin, 400),
                (body + " " * 512, origin, 400),
            ):
                with self.subTest(status=status, origin=sent_origin):
                    actual, _ = self.post(serve.QUEUE_MOVE_PATH, sent, origin=sent_origin, headers=headers)
                    self.assertEqual(actual, status)
            move.assert_not_called()
            status, reply = self.post(serve.QUEUE_MOVE_PATH, body, origin=origin, headers=headers)
            self.assertEqual(status, 409)
            self.assertIn(b'"reason": "The queue changed."', reply)
            move.assert_called_once_with(request, 3)
            move.reset_mock()
            status, _ = self.post(serve.QUEUE_MOVE_PATH, json.dumps(undo_content), origin=origin, headers=headers)
            self.assertEqual(status, 409)
            move.assert_called_once_with(undo, 3)
    def test_build_kill_requires_origin_operator_token_and_bounded_body(self) -> None:
        settings = self.root.parent / "kill-config"
        settings.mkdir()
        _ = write_config_fixture(settings / "review_links.conf",
                                 "page_refresh_seconds=17\n# whole: 1024..65536\nkill.request_bytes=4096")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(settings)})))
        origin = f"http://127.0.0.1:{self.port}"
        token = self.server.new_item_token
        run = kill_action.OutsideKillCandidate(17, "123", "check")
        target = kill_action.OutsideKillTarget(run, kill_action.OutsideCommandTree(), staff.StaffId("fixture"),
                                              "fixture, worker", "fixture", "worker")
        reference = run.reference
        targets = {reference: target}
        actions = kill_action.KillActions(self.root, lambda: targets)
        handle = actions.handle(target)
        form = {"token": token, "reference": reference, "handle": handle, "words": "Use the next slot.",
                "kill_number": "0"}
        result = {"reference": reference, "kill_number": 1, "step": "check", "pid": 17,
                  "stop": "Stopped", "delivery": "Message queued", "time": "12:30 UTC",
                  "recipient_name": "fixture", "recipient_role": "worker"}
        stopped_at = datetime(2026, 11, 25, 12, 30, tzinfo=timezone.utc)
        finished_options: dict[str, object] = {
            "token": token, "listed": [reference], "offers": {}, "results": [result], "refresh_seconds": 17}
        with (patch.object(kill_action, "datetime", Mock(now=Mock(return_value=stopped_at))),
              patch.object(time, "time", return_value=1000) as wall_clock,
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "builds_operator", return_value=False) as operator,
              patch.object(self.server, "kill_actions", actions),
              patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "stop_outside_tree", return_value=kill_action.OutsideTreeEmpty()),
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.QUEUED),
              patch.object(actions, "options", wraps=actions.options) as options,
              patch.object(actions, "stop", wraps=actions.stop) as stop):
            self.publish_kill_rows(reference)
            selected = f"{kill_action.PATH}?reference={reference}"
            self.assertEqual(self.request(kill_action.PATH).status, 403)
            self.assertEqual(self.request(selected).status, 400)
            options.assert_not_called()
            self.assertEqual(self.post(kill_action.PATH, urlencode(form), origin=origin)[0], 403)
            operator.return_value = True
            response = self.request(kill_action.PATH)
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.body), {"token": token, "listed": [reference], "offers": {reference: {
                "handle": handle, "kill_number": 0, "pid": 17, "started_by": "fixture, worker",
                "recipient_name": "fixture",
                "step": "check",
                "message": 'nate killed your run "check" (pid 17) from the Builds page at 12:30 UTC.'}},
                "results": [], "refresh_seconds": 17})
            options.assert_called_once_with(17, frozenset({reference}))
            for sent_origin, values, expected in (
                ("", form, 403),
                ("http://wrong.invalid", form, 403),
                (origin, {**form, "token": "wrong"}, 403),
                (origin, {**form, "words": "x" * 4097}, 400),
            ):
                with self.subTest(origin=sent_origin, status=expected):
                    self.assertEqual(self.post(kill_action.PATH, urlencode(values), origin=sent_origin)[0], expected)
            stop.assert_not_called()
            status, body = self.post(kill_action.PATH, urlencode(form), origin=origin)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"result": result})
            stop.assert_called_once_with(reference, handle, form["words"], 0)
            response = self.request(kill_action.PATH)
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.body), finished_options)

            targets.clear()
            wall_clock.return_value = 1100
            response = self.request(kill_action.PATH)
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.body), finished_options)
            self.publish_kill_rows()
            response = self.request(kill_action.PATH)
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.body), {**finished_options, "listed": [], "results": []})
            self.assertEqual(self.request(selected).status, 400)
            options.assert_called_with(17, frozenset())
            self.assertEqual(self.request(f"{kill_action.PATH}?reference=../saved").status, 400)

    def test_build_kill_refuses_a_post_without_the_kill_number(self) -> None:
        origin = f"http://127.0.0.1:{self.port}"
        form = {"token": self.server.new_item_token, "reference": "a" * 64,
                "handle": "b" * 64, "words": ""}
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "builds_operator", return_value=True),
              patch.object(self.server.kill_actions, "stop", return_value=kill_action.NoStopRoute()) as stop):
            status, body = self.post(kill_action.PATH, urlencode(form), origin=origin)
            self.assertEqual((status, json.loads(body)),
                             (400, {"reason": "The Kill request is invalid or too large."}))
            stop.assert_not_called()

    def publish_kill_rows(self, *references: str, outside: tuple[str, ...] = ()) -> None:
        folder = self.root / "builds"
        folder.mkdir(exist_ok=True)
        configuration = conf.path("review_links").parent / "memory_feed.conf"
        if not configuration.exists():
            _ = write_config_fixture(configuration, f"output_folder={folder}\n")
        _ = (folder / memory_files.DATA_NAME).write_text(json.dumps({
            "walk": [{"kill_ref": reference} for reference in references],
            "outside_queue": [{"kill_ref": reference} for reference in outside]}))

    def check_listed_kill_after_expiry(self, *, read_before_expiry: bool) -> None:
        run = kill_action.OutsideKillCandidate(17, "123", "check")
        saved: kill_action.KillResult = {"reference": run.reference, "kill_number": 2, "step": run.step,
            "pid": run.row_pid, "stop": kill_action.StopState.STOPPED, "delivery": kill_action.DeliveryState.SENT,
            "time": "12:30 UTC", "recipient_name": "fixture", "recipient_role": "worker"}
        record = kill_action.SavedKillAction("a" * 32, run, saved, staff.StaffId("fixture"), "fixture",
                                              kill_action.FinishedStop(1000), kill_action.OutsideCommandTree())
        folder = self.root / ".review-link-build-kill"
        folder.mkdir()
        _ = (folder / f"{run.reference}.json").write_text(admission_wire.encode_record(record))
        self.publish_kill_rows(run.reference)
        actions = kill_action.KillActions(self.root)
        actions.resume()
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "builds_operator", return_value=True),
              patch.object(self.server, "kill_actions", actions),
              patch.object(kill_action, "live_targets", return_value={}),
              patch.object(time, "time", return_value=1000) as clock):
            if read_before_expiry:
                self.assertEqual(json.loads(self.request(kill_action.PATH).body)["results"], [saved])
            clock.return_value = 1100
            response = self.request(kill_action.PATH)
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.body)["results"], [saved])
            self.publish_kill_rows()
            self.assertEqual(json.loads(self.request(kill_action.PATH).body)["results"], [])

    def test_build_kill_keeps_a_settled_result_when_the_recent_results_expire(self) -> None:
        self.check_listed_kill_after_expiry(read_before_expiry=True)

    def test_build_kill_first_read_after_expiry_returns_the_listed_record(self) -> None:
        self.check_listed_kill_after_expiry(read_before_expiry=False)

    def test_build_kill_refuses_a_stale_kill_number_after_an_unconfirmed_stop(self) -> None:
        origin = f"http://127.0.0.1:{self.port}"
        run = kill_action.OutsideKillCandidate(17, "123", "check")
        target = kill_action.OutsideKillTarget(run, kill_action.OutsideCommandTree(), staff.StaffId("fixture"),
                                              "fixture, worker", "fixture", "worker")
        actions = kill_action.KillActions(self.root, lambda: {run.reference: target})
        queued = "a" * 64
        self.publish_kill_rows(queued, outside=(run.reference,))
        form = {"token": self.server.new_item_token, "reference": run.reference,
                "handle": actions.handle(target), "words": "", "kill_number": "0"}
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "builds_operator", return_value=True),
              patch.object(self.server, "kill_actions", actions),
              patch.object(kill_action, "live_targets", return_value={}),
              patch.object(fcntl, "flock", wraps=fcntl.flock) as lock,
              patch.object(kill_action, "stop_outside_tree",
                           return_value=kill_action.OutsideProcessSurvived(run.row_pid)) as stop):
            response = self.request(kill_action.PATH)
            self.assertEqual(response.status, 200)
            snapshot = cast(dict[str, object], json.loads(response.body))
            self.assertEqual(snapshot.get("listed"), sorted((queued, run.reference)))
            self.assertEqual(snapshot.get("outside"), [run.reference])
            status, body = self.post(kill_action.PATH, urlencode(form), origin=origin)
            self.assertEqual(status, 200)
            self.assertEqual(cast(dict[str, kill_action.KillResult], json.loads(body))["result"].get("kill_number"), 1)
            lock.reset_mock()
            status, body = self.post(kill_action.PATH, urlencode(form), origin=origin)
            self.assertEqual((status, json.loads(body)), (409, {"reason": "The run or its stop route changed."}))
            lock.assert_called_once_with(ANY, fcntl.LOCK_EX)
            stop.assert_called_once()

    def test_builds_operator_checks_the_peer_against_the_local_owner(self) -> None:
        settings = self.root.parent / "operator-config"
        settings.mkdir()
        _ = write_config_fixture(settings / "review_links.conf", "operator_login=local-node-owner")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(settings)})))
        peer = ("100.64.0.17", 43210)
        whois = ["tailscale", "whois", "--json", "--proto=tcp", "100.64.0.17:43210"]
        status = ["tailscale", "status", "--json"]
        for user, tags, local_tags, allowed in ((52, [], [], True), (53, [], [], False),
                                               (52, ["tag:shared"], [], False),
                                               (52, [], ["tag:shared"], False)):
            with self.subTest(user=user, tags=tags, local_tags=local_tags):
                remote = subprocess.CompletedProcess(whois, 0, json.dumps(
                    {"Node": {"Tags": tags}, "UserProfile": {"ID": user, "LoginName": "fixture"}}))
                local = subprocess.CompletedProcess(status, 0, json.dumps(
                    {"Self": {"UserID": 52, "Tags": local_tags}}))
                with patch.object(subprocess, "run", side_effect=(remote, local)) as run:
                    self.assertIs(serve.builds_operator(peer), allowed)
                self.assertEqual(run.call_args_list[0].args[0], whois)
                self.assertEqual(run.call_count, 1 if tags else 2)

    def test_console_tune_requires_the_origin_and_token(self) -> None:
        key = "faster_box_max_cost_ratio"
        setting = console_tune.TunableSetting("console_tune_test", "AWS Machines",
            Decimal("1.00"), Decimal("3.00"), Decimal("0.05"))
        origin = f"http://127.0.0.1:{self.port}"
        form = {"page": "aws_machines", "key": key, "value": "1.50"}
        with (patch.dict(console_tune.SETTINGS, {("aws_machines", key): setting}, clear=True),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(console_tune, "run") as publish):
            token_reply = self.request(console_tune.PAGE_PATH)
            self.assertEqual(token_reply.status, 200)
            token = cast(dict[str, str], json.loads(token_reply.body))["token"]
            self.assertEqual(token, self.server.new_item_token)
            for sent_origin, fields in (
                ("", {**form, "token": token}),
                ("http://wrong.invalid", {**form, "token": token}),
                (origin, form),
                (origin, {**form, "token": "wrong"}),
            ):
                with self.subTest(origin=sent_origin, includes_token="token" in fields):
                    status, _ = self.post(console_tune.PAGE_PATH, urlencode(fields), origin=sent_origin)
                    self.assertEqual(status, 403)
            publish.assert_not_called()

    def test_console_tune_reports_live_value_after_publish_failure_and_refusal(self) -> None:
        key = "faster_box_max_cost_ratio"
        document = "console_tune_test"
        config = conf.path(document)
        self.addCleanup(config.unlink, missing_ok=True)
        _ = config.write_text(f"{key}=1.00\n", encoding="utf-8")
        setting = console_tune.TunableSetting(document, "AWS Machines", Decimal("1.00"), Decimal("3.00"), Decimal("0.05"))
        origin = f"http://127.0.0.1:{self.port}"
        token = self.server.new_item_token

        def fail_after_change(*_args: object, **_options: object) -> subprocess.CompletedProcess[str]:
            _ = config.write_text(f"{key}=1.50\n", encoding="utf-8")
            return subprocess.CompletedProcess(["tune"], 2, stderr="two lines\nThe setting stays live.\n")

        with (patch.dict(console_tune.SETTINGS, {("aws_machines", key): setting}, clear=True),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(console_tune, "run", side_effect=fail_after_change) as publish):
            for page, field, value, reason, live in (
                ("aws", key, "1.50", "This page cannot change that setting.", None),
                ("aws_machines", "other", "1.50", "This page cannot change that setting.", None),
                ("aws_machines", key, "3.05", "Enter a value from 1.00 to 3.00.", "1.00"),
                ("aws_machines", key, "1.52", "Use steps of 0.05 from 1.00.", "1.00"),
                ("aws_machines", key, "NaN", "Enter a decimal number.", "1.00"),
            ):
                with self.subTest(page=page, field=field, value=value):
                    form = urlencode({"page": page, "key": field, "value": value, "token": token})
                    status, body = self.post(console_tune.PAGE_PATH, form, origin=origin)
                    self.assertEqual((status, json.loads(body)), (400, {"reason": reason, "live_value": live}))
            publish.assert_not_called()
            form = urlencode({"page": "aws_machines", "key": key, "value": "1.50", "token": token})
            status, body = self.post(console_tune.PAGE_PATH, form, origin=origin)
            self.assertEqual((status, json.loads(body)), (503, {"reason": "The setting stays live.", "live_value": "1.50"}))
            publish.assert_called_once_with((*accounts_page.TUNE, document, key, "1.50",
                "--why", "The user confirmed the change with Go on the AWS Machines page.",
                "--user-words", f"{key} set to 1.50 with Go on the AWS Machines page"),
                capture_output=True, text=True, check=False)
            publish.side_effect = None
            publish.return_value = subprocess.CompletedProcess(["tune"], 0)
            status, body = self.post(console_tune.PAGE_PATH, form, origin=origin)
            self.assertEqual((status, json.loads(body)), (200, {"state": "saved", "live_value": "1.50"}))

    def test_accounts_route_renders_per_request_and_reports_a_failed_read(self) -> None:
        with (patch.object(accounts_page, "render_with_facts", side_effect=OSError("staff file absent")),
              redirect_stderr(StringIO()) as error):
            reply = self.request(accounts_page.PAGE_PATH)
        self.assertEqual(reply.status, 503)
        self.assertIn(b"The Accounts page is not available.", reply.body)
        self.assertNotIn(b"staff file absent", reply.body)
        self.assertIn("review-links accounts: staff file absent", error.getvalue())
        with patch.object(accounts_page, "render_with_facts", return_value=accounts_page.AccountsRender(b"<p>board</p>", 0.5, 100)) as render:
            reply = self.request(accounts_page.PAGE_PATH)
        self.assertEqual((reply.status, reply.content_type, reply.body), (200, "text/html; charset=utf-8", b"<p>board</p>"))
        render.assert_called_once_with()
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            for result, expected, body in (
                (accounts_page.Saved(), 200, {"state": "saved"}),
                (accounts_page.Refused("Unknown key."), 400, {"reason": "Unknown key."}),
                (accounts_page.SaveFailed("tune: refused"), 503, {"reason": "tune: refused"}),
            ):
                with self.subTest(result=result), patch.object(accounts_page, "save_color", return_value=result) as save:
                    status, content = self.post(accounts_page.PAGE_PATH, "key=role.worker&value=%23af875f")
                    self.assertEqual((status, json.loads(content)), (expected, body))
                    save.assert_called_once_with("role.worker", "#af875f")
                with self.subTest(move=result), patch.object(accounts_page, "save_next_move", return_value=result) as move:
                    status, content = self.post(accounts_page.PAGE_PATH, "group=units&to=claude2")
                    self.assertEqual((status, json.loads(content)), (expected, body))
                    move.assert_called_once_with("units", "claude2")
                with self.subTest(clear=result), patch.object(accounts_page, "clear_next_move", return_value=result) as clear:
                    status, content = self.post(accounts_page.PAGE_PATH, "group=showrunners&clear=first")
                    self.assertEqual((status, json.loads(content)), (expected, body))
                    clear.assert_called_once_with("showrunners")
                with self.subTest(model_color=result), patch.object(accounts_page, "save_color", return_value=result) as save:
                    status, content = self.post(accounts_page.PAGE_PATH, "key=model.claude-opus-5-5&value=%23e08a5c")
                    self.assertEqual((status, json.loads(content)), (expected, body))
                    save.assert_called_once_with("model.claude-opus-5-5", "#e08a5c")
            for form in ("", "key=account.claude1", "label=claude1&value=x", "key=account.claude1&value=x&value=y",
                         "key=account.claude1&value=x&extra=y", "group=units", "group=units&to=claude2&value=x",
                         "key=account.claude1&to=claude2", "group=units&clear=all", "group=units&clear=",
                         "group=units&clear=first&to=claude2", "group=units&clear=first&clear=first"):
                with (self.subTest(form=form), patch.object(accounts_page, "save_color") as save,
                      patch.object(accounts_page, "save_next_move") as move,
                      patch.object(accounts_page, "clear_next_move") as clear):
                    status, _ = self.post(accounts_page.PAGE_PATH, form)
                    self.assertEqual(status, 400)
                    save.assert_not_called()
                    move.assert_not_called()
                    clear.assert_not_called()
        with patch.object(accounts_page, "render_with_facts", return_value=accounts_page.AccountsRender(b"new color", .5, 101)):
            self.assertEqual(self.request(accounts_page.PAGE_PATH).body, b"new color")

    def test_accounts_reuses_gzip_for_the_same_final_page(self) -> None:
        body = b"<p>Cached Accounts page</p>"
        first = body + b"<p>Owner One</p>"
        changed = body + b"<p>Owner Two</p>"
        encoding = {"Accept-Encoding": "gzip"}
        with (patch.object(self.server.accounts_cache, "get", return_value=body),
              patch.object(serve, "owned_document", side_effect=(first, first, first, changed)),
              patch.object(gzip, "compress", wraps=gzip.compress) as compress):
            self.assertEqual(self.request(accounts_page.PAGE_PATH).body, first)
            compress.assert_not_called()
            for expected in (first, first, changed):
                reply = self.request(accounts_page.PAGE_PATH, headers=encoding)
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.headers.get("content-encoding"), "gzip")
                self.assertEqual(gzip.decompress(reply.body), expected)
            self.assertEqual(compress.call_count, 2)

    def test_accounts_cache_keeps_the_page_during_one_render_and_after_a_failure(self) -> None:
        cache = serve.AccountsPageCache()
        first = accounts_page.AccountsRender(b'<p data-page-facts>first</p>', 0.25, 100)
        with patch.object(accounts_page, "render_with_facts", return_value=first):
            kept = cache.get()
        for fail in (False, True):
            with self.subTest(failed_render=fail):
                entered, release = threading.Event(), threading.Event()

                def render() -> accounts_page.AccountsRender:
                    entered.set()
                    if not release.wait(TEST_HANG_GUARD_SECS):
                        raise OSError("the test did not release the render")
                    if fail:
                        raise OSError("no stored data")
                    return accounts_page.AccountsRender(b'<p data-page-facts>second</p>', 0.75, 200)

                before = tuple(cache.recent_times)
                with patch.object(accounts_page, "render_with_facts", side_effect=render) as child, redirect_stderr(StringIO()) as errors:
                    try:
                        self.assertEqual(cache.get(), kept)
                        self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                        self.assertEqual(cache.get(), kept)
                        child.assert_called_once_with()
                        self.assertEqual(tuple(cache.recent_times), before)
                    finally:
                        release.set()
                        with cache.condition:
                            self.assertTrue(cache.condition.wait_for(lambda: not cache.rendering, TEST_HANG_GUARD_SECS))
                    if fail:
                        self.assertEqual(cache.page, kept)
                        self.assertEqual(tuple(cache.recent_times), before)
                    else:
                        self.assertIn(b">second</p>", cache.page)
                        self.assertIn(b'data-render-median="0.500000"', cache.page)
                        kept = cache.page
                if fail:
                    self.assertEqual(errors.getvalue(), "review-links accounts: no stored data\n")

    def test_accounts_request_waits_for_a_new_render_when_cached_page_is_old(self) -> None:
        cache = serve.AccountsPageCache()
        refresh = conf.read("review_links").number("page_refresh_seconds")
        with (patch.object(time, "monotonic", return_value=100),
              patch.object(accounts_page, "render_with_facts", return_value=accounts_page.AccountsRender(b"old page", .5, 100))):
            self.assertEqual(cache.get(), b"old page")
        with (patch.object(time, "monotonic", return_value=101 + refresh),
              patch.object(accounts_page, "render_with_facts", return_value=accounts_page.AccountsRender(b"new page", .5, 200)) as render):
            reply = cache.get()
            with cache.condition:
                self.assertTrue(cache.condition.wait_for(lambda: not cache.rendering, TEST_HANG_GUARD_SECS))
            self.assertEqual(reply, b"new page")
            render.assert_called_once_with()

    def test_accounts_request_refreshes_in_background_within_current_configured_period(self) -> None:
        cache = serve.AccountsPageCache()
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = configuration / "review_links.conf"
        _ = write_config_fixture(settings, "page_refresh_seconds=37\n")
        with (patch.dict(os.environ, {"CONF_DIR": str(configuration)}),
              patch.object(time, "monotonic", return_value=100) as clock,
              patch.object(accounts_page, "render_with_facts") as render):
            render.return_value = accounts_page.AccountsRender(b"first page", .5, 100)
            self.assertEqual(cache.get(), b"first page")
            clock.return_value = 130
            render.return_value = accounts_page.AccountsRender(b"second page", .5, 130)
            self.assertEqual(cache.get(), b"first page")
            with cache.condition:
                self.assertTrue(cache.condition.wait_for(lambda: not cache.rendering, TEST_HANG_GUARD_SECS))
            self.assertEqual(cache.page, b"second page")
            self.assertEqual(render.call_count, 2)
            _ = write_config_fixture(settings, "page_refresh_seconds=15\n")
            clock.return_value = 160
            render.return_value = accounts_page.AccountsRender(b"third page", .5, 160)
            reply = cache.get()
            with cache.condition:
                self.assertTrue(cache.condition.wait_for(lambda: not cache.rendering, TEST_HANG_GUARD_SECS))
            self.assertEqual(reply, b"third page")
            self.assertEqual(render.call_count, 3)

    def test_old_accounts_requests_share_the_running_background_render(self) -> None:
        entered, release, waiters_entered = threading.Event(), threading.Event(), threading.Event()
        waiters: set[str] = set()

        class WaiterCondition(threading.Condition):
            @override
            def __enter__(self) -> bool:
                acquired = super().__enter__()
                name = threading.current_thread().name
                if name.startswith("old-accounts-request"):
                    waiters.add(name)
                    if len(waiters) == 2:
                        waiters_entered.set()
                return acquired

        cache = serve.AccountsPageCache(condition=WaiterCondition())
        refresh = conf.read("review_links").number("page_refresh_seconds")
        replies: list[bytes] = []

        def render_page() -> accounts_page.AccountsRender:
            entered.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise OSError("the test did not release the render")
            return accounts_page.AccountsRender(b"new page", .5, 200)

        def request() -> None:
            replies.append(cache.get())

        requests = [threading.Thread(target=request, name=f"old-accounts-request-{index}") for index in range(2)]
        with (patch.object(time, "monotonic", return_value=100) as clock,
              patch.object(accounts_page, "render_with_facts") as render):
            render.return_value = accounts_page.AccountsRender(b"old page", .5, 100)
            self.assertEqual(cache.get(), b"old page")
            render.reset_mock()
            render.side_effect = render_page
            try:
                self.assertEqual(cache.get(), b"old page")
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                clock.return_value = 101 + refresh
                for reader in requests:
                    reader.start()
                self.assertTrue(waiters_entered.wait(TEST_HANG_GUARD_SECS))
            finally:
                release.set()
                for reader in requests:
                    if reader.ident is not None:
                        reader.join(TEST_HANG_GUARD_SECS)
                        self.assertFalse(reader.is_alive())
                with cache.condition:
                    self.assertTrue(cache.condition.wait_for(lambda: not cache.rendering, TEST_HANG_GUARD_SECS))
            self.assertEqual(replies, [b"new page", b"new page"])
            render.assert_called_once_with()

    def test_old_accounts_request_keeps_last_good_page_when_the_new_render_fails(self) -> None:
        cache = serve.AccountsPageCache()
        refresh = conf.read("review_links").number("page_refresh_seconds")
        first = accounts_page.AccountsRender(b'<p data-page-facts>board</p>', .25, 100)
        with (patch.object(time, "monotonic", return_value=100),
              patch.object(accounts_page, "render_with_facts", return_value=first)):
            good = cache.get()
        with (patch.object(time, "monotonic", return_value=101 + refresh),
              patch.object(accounts_page, "render_with_facts", side_effect=OSError("fixture render failure")),
              redirect_stderr(StringIO())):
            failed = cache.get()
            with cache.condition:
                self.assertTrue(cache.condition.wait_for(lambda: not cache.rendering, TEST_HANG_GUARD_SECS))
        self.assertEqual(failed, good.replace(b'data-page-facts', b'data-page-facts data-read-error="The Accounts render failed."'))
        self.assertEqual(cache.page, good)
        self.assertEqual(tuple(cache.recent_times), (.25,))

    def test_accounts_requests_share_a_new_render_after_the_store_changes_during_a_render(self) -> None:
        entered, release, requests_entered = threading.Event(), threading.Event(), threading.Event()
        readers: set[str] = set()

        class ReaderCondition(threading.Condition):
            @override
            def __enter__(self) -> bool:
                acquired = super().__enter__()
                name = threading.current_thread().name
                if name.startswith("accounts-new-usage-"):
                    readers.add(name)
                    if len(readers) == 2:
                        requests_entered.set()
                return acquired

        cache = serve.AccountsPageCache(condition=ReaderCondition())
        store = usage_store.store_file()
        _ = store.write_bytes(b"11%")
        refresh = conf.read("review_links").number("page_refresh_seconds")
        replies: list[bytes] = []

        def render_page() -> accounts_page.AccountsRender:
            usage = store.read_bytes()
            if usage == b"11%":
                entered.set()
                if not release.wait(TEST_HANG_GUARD_SECS):
                    raise OSError("the test did not release the render")
            return accounts_page.AccountsRender(usage, .5, 200)

        def request() -> None:
            replies.append(cache.get())

        requests = [threading.Thread(target=request, name=f"accounts-new-usage-{index}") for index in range(2)]
        with (patch.object(time, "monotonic", return_value=100) as clock,
              patch.object(accounts_page, "render_with_facts") as render):
            render.return_value = accounts_page.AccountsRender(b"11%", .5, 100)
            self.assertEqual(cache.get(), b"11%")
            render.side_effect = render_page
            try:
                self.assertEqual(cache.get(), b"11%")
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                updated = store.with_suffix(".new")
                _ = updated.write_bytes(b"10%")
                _ = updated.replace(store)
                clock.return_value = 101 + refresh
                for reader in requests:
                    reader.start()
                self.assertTrue(requests_entered.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(render.call_count, 2)
            finally:
                release.set()
                for reader in requests:
                    if reader.ident is not None:
                        reader.join(TEST_HANG_GUARD_SECS)
                        self.assertFalse(reader.is_alive())
                with cache.condition:
                    self.assertTrue(cache.condition.wait_for(lambda: not cache.rendering, TEST_HANG_GUARD_SECS))
            self.assertEqual(replies, [b"10%", b"10%"])
            self.assertEqual(render.call_count, 3)

    def test_accounts_request_returns_after_one_new_render_during_repeated_store_updates(self) -> None:
        entered, release, request_waiting = threading.Event(), threading.Event(), threading.Event()

        class ReaderCondition(threading.Condition):
            @override
            def wait(self, timeout: float | None = None) -> bool:
                request_waiting.set()
                return super().wait(timeout)

        cache = serve.AccountsPageCache(condition=ReaderCondition())
        store = usage_store.store_file()
        _ = store.write_bytes(b"1")
        replies: list[bytes] = []

        def render_page() -> accounts_page.AccountsRender:
            usage = store.read_bytes()
            if usage < b"4":
                updated = store.with_suffix(".new")
                _ = updated.write_bytes(str(int(usage) + 1).encode())
                _ = updated.replace(store)
            if usage == b"1":
                entered.set()
                if not release.wait(TEST_HANG_GUARD_SECS):
                    raise OSError("the test did not release the render")
            return accounts_page.AccountsRender(usage, .5, 200)

        def request() -> None:
            replies.append(cache.get())

        with patch.object(accounts_page, "render_with_facts") as render:
            render.return_value = accounts_page.AccountsRender(b"1", .5, 100)
            self.assertEqual(cache.get(), b"1")
            render.side_effect = render_page
            reader = threading.Thread(target=request)
            try:
                self.assertEqual(cache.get(), b"1")
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                reader.start()
                self.assertTrue(request_waiting.wait(TEST_HANG_GUARD_SECS))
            finally:
                release.set()
                if reader.ident is not None:
                    reader.join(TEST_HANG_GUARD_SECS)
                    self.assertFalse(reader.is_alive())
                with cache.condition:
                    self.assertTrue(cache.condition.wait_for(lambda: not cache.rendering, TEST_HANG_GUARD_SECS))
            self.assertEqual(replies, [b"2"])
            self.assertEqual(render.call_count, 3)
            self.assertEqual(cache.get(), b"3")
            self.assertEqual(store.read_bytes(), b"4")
            self.assertEqual(render.call_count, 4)

    def test_accounts_route_keeps_last_good_page_when_refresh_setting_is_unreadable(self) -> None:
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = configuration / "review_links.conf"
        _ = write_config_fixture(settings)
        first = accounts_page.AccountsRender(b'<p data-page-facts>board</p>', .25, 100)
        with (patch.dict(os.environ, {"CONF_DIR": str(configuration)}),
              patch.object(accounts_page, "render_with_facts", return_value=first) as render,
              redirect_stderr(StringIO())):
            good = self.request(accounts_page.PAGE_PATH)
            self.assertEqual(good.status, 200)
            settings.unlink()
            failed = self.request(accounts_page.PAGE_PATH)
            self.assertEqual(failed.status, 200)
            self.assertIn(b'data-read-error="The Accounts refresh setting could not be read."', failed.body)
            self.assertIn(b'data-read-at="100.000000"', failed.body)
            self.assertIn(b'>board</p>', failed.body)

            self.server.accounts_cache = serve.AccountsPageCache()
            first_failure = self.request(accounts_page.PAGE_PATH)
            self.assertEqual(first_failure.status, 503)
            render.assert_called_once_with()

    def test_accounts_cached_http_response_carries_a_render_failure_then_recovers(self) -> None:
        cache = serve.AccountsPageCache()
        first = accounts_page.AccountsRender(b'<p data-page-facts>board</p>', .25, 100)
        refresh = conf.read("review_links").number("page_refresh_seconds")
        with (patch.object(time, "monotonic", return_value=100),
              patch.object(accounts_page, "render_with_facts", return_value=first)):
            good = cache.get()
        with (patch.object(time, "monotonic", return_value=101 + refresh),
              patch.object(accounts_page, "render_with_facts", side_effect=OSError("private failure")),
              redirect_stderr(StringIO())):
            failed = cache.get()
        self.assertIn(b'data-read-error="The Accounts render failed."', failed)
        self.assertIn(b'data-read-at="100.000000"', failed)
        self.assertIn(b'>board</p>', failed)
        self.assertEqual(cache.page, good)
        self.assertEqual(tuple(cache.recent_times), (.25,))
        with patch.object(serve.AccountsPageCache, "get", return_value=failed):
            response = self.request(accounts_page.PAGE_PATH)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, failed)
        with (patch.object(time, "monotonic", return_value=101 + refresh),
              patch.object(accounts_page, "render_with_facts", return_value=first)):
            recovered = cache.get()
        self.assertNotIn(b'data-read-error', recovered)

    def test_accounts_first_request_waits_for_its_render(self) -> None:
        cache = serve.AccountsPageCache()
        entered, release, returned = threading.Event(), threading.Event(), threading.Event()
        replies: list[bytes] = []

        def render() -> accounts_page.AccountsRender:
            entered.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise OSError("the test did not release the render")
            return accounts_page.AccountsRender(b"first page", 0.5, 100)

        def request() -> None:
            replies.append(cache.get())
            returned.set()

        with patch.object(accounts_page, "render_with_facts", side_effect=render) as child:
            threads = [threading.Thread(target=request)]
            try:
                for thread in threads:
                    thread.start()
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                self.assertFalse(returned.is_set())
            finally:
                release.set()
                for thread in threads:
                    thread.join(TEST_HANG_GUARD_SECS)
                    self.assertFalse(thread.is_alive())
            self.assertEqual(replies, [b"first page"])
            child.assert_called_once_with()

    def test_accounts_cache_keeps_only_the_last_ten_successful_render_times(self) -> None:
        cache = serve.AccountsPageCache()
        refresh = conf.read("review_links").number("page_refresh_seconds")
        for seconds in range(1, 13):
            with (patch.object(time, "monotonic", return_value=seconds * (refresh + 1)),
                  patch.object(accounts_page, "render_with_facts",
                               return_value=accounts_page.AccountsRender(b'<p data-page-facts></p>', seconds, seconds + 100))):
                _ = cache.get()
        self.assertEqual(tuple(cache.recent_times), tuple(range(3, 13)))
        self.assertIn(b'data-render-seconds="12.000000"', cache.page)
        self.assertIn(b'data-read-at="112.000000"', cache.page)
        self.assertIn(b'data-render-median="7.500000"', cache.page)
        self.assertIn(b'data-render-count="10"', cache.page)

    def test_accounts_first_render_failure_reaches_every_waiter(self) -> None:
        entered, release, waiters_ready = threading.Event(), threading.Event(), threading.Event()
        waiting: set[str] = set()

        class WaiterCondition(threading.Condition):
            @override
            def __enter__(self) -> bool:
                acquired = super().__enter__()
                name = threading.current_thread().name
                if name.startswith("accounts-waiter-"):
                    waiting.add(name)
                    if len(waiting) == 2:
                        waiters_ready.set()
                return acquired

        cache = serve.AccountsPageCache(condition=WaiterCondition())
        failures: list[str] = []

        def render() -> accounts_page.AccountsRender:
            entered.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise OSError("the test did not release the render")
            raise OSError("the first render timed out")

        def request() -> None:
            try:
                _ = cache.get()
            except OSError as error:
                failures.append(str(error))

        first = threading.Thread(target=request)
        waiters = [threading.Thread(target=request, name=f"accounts-waiter-{index}") for index in range(2)]
        with patch.object(accounts_page, "render_with_facts", side_effect=render) as child:
            try:
                first.start()
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                for waiter in waiters:
                    waiter.start()
                self.assertTrue(waiters_ready.wait(TEST_HANG_GUARD_SECS))
            finally:
                release.set()
                for thread in (first, *waiters):
                    if thread.ident is not None:
                        thread.join(TEST_HANG_GUARD_SECS)
                        self.assertFalse(thread.is_alive())
            self.assertEqual(failures, ["the first render timed out"] * 3)
            child.assert_called_once_with()
        self.assertEqual(tuple(cache.recent_times), ())
        with patch.object(accounts_page, "render_with_facts", return_value=accounts_page.AccountsRender(b"retry page", 0.5, 100)) as retry:
            self.assertEqual(cache.get(), b"retry page")
            retry.assert_called_once_with()

    def test_inaccessible_sweep_entries_do_not_prevent_bind_or_other_links(self) -> None:
        session = self.root / "manual"
        session.mkdir()
        target = self.root.parent / "unsearchable" / "snapshot"
        target.mkdir(parents=True)
        symlink = session / "link"
        symlink.symlink_to(target, target_is_directory=True)
        unreadable = session / "unreadable"
        other = self.root / "bbbbbb"
        other.mkdir()
        _ = (other / "draft.txt").write_text("still served", encoding="utf-8")
        is_dir = Path.is_dir

        for inaccessible in (symlink, unreadable):
            with self.subTest(entry=inaccessible.name):
                if inaccessible == unreadable:
                    unreadable.mkdir()

                def checked_is_dir(path: Path) -> bool:
                    if path == inaccessible:
                        raise PermissionError("cannot inspect entry")
                    return is_dir(path)

                errors = StringIO()
                with patch.object(Path, "is_dir", new=checked_is_dir), redirect_stderr(errors):
                    with started_review_server(("127.0.0.1", 0), self.root) as server:
                        self.port = server.server_port
                        thread = threading.Thread(target=server.handle_request)
                        thread.start()
                        try:
                            reply = self.request("/bbbbbb/draft.txt")
                            self.assertEqual(reply.status, 200)
                            self.assertEqual(reply.body, b"still served")
                        finally:
                            thread.join(TEST_HANG_GUARD_SECS)
                self.assertTrue(symlink.is_symlink())
                self.assertTrue(target.is_dir())
                if inaccessible == unreadable:
                    self.assertIn("cannot inspect entry", errors.getvalue())

    def test_directories_return_404_even_when_an_index_page_exists(self) -> None:
        snapshot = self.root / "session" / "snapshot"
        snapshot.mkdir(parents=True)
        _ = (snapshot / "index.html").write_text("<title>Not a directory endpoint</title>", encoding="utf-8")
        for path in ("/", "/session", "/session/", "/session/snapshot", "/session/snapshot/"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path).status, 404)
        self.assertEqual(self.request("/session/snapshot/index.html").status, 200)

    def test_plain_and_encoded_traversal_cannot_read_a_file_outside_the_root(self) -> None:
        for path in ("/../outside.txt", "/%2e%2e/outside.txt", "/%2e%2e%2foutside.txt"):
            with self.subTest(path=path):
                reply = self.request(path)
                self.assertEqual(reply.status, 404)
                self.assertNotIn(self.outside.read_bytes(), reply.body)

    def test_a_symlink_to_an_outside_file_or_directory_returns_404(self) -> None:
        (self.root / "shortcut.txt").symlink_to(self.outside)
        (self.root / "shortcut").symlink_to(self.outside.parent, target_is_directory=True)
        for path in ("/shortcut.txt", "/shortcut/outside.txt"):
            with self.subTest(path=path):
                reply = self.request(path)
                self.assertEqual(reply.status, 404)
                self.assertNotIn(self.outside.read_bytes(), reply.body)

    def test_url_encoded_filename_with_spaces_and_unicode_is_served(self) -> None:
        payload = b"unchanged snapshot bytes"
        _ = (self.root / "draft café.txt").write_bytes(payload)
        reply = self.request("/draft%20caf%C3%A9.txt")
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.body, payload)

    def test_flat_and_legacy_snapshot_urls_both_keep_serving_their_files(self) -> None:
        for folder in ("k3x9qa", "da928300/20261029T151117462923Z-review-46806d56e97e"):
            with self.subTest(folder=folder):
                snapshot = self.root / folder
                snapshot.mkdir(parents=True)
                _ = (snapshot / "draft.html").write_bytes(b"<title>Review snapshot</title>")
                reply = self.request(f"/{folder}/draft.html")
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.body, b"<title>Review snapshot</title>")

    def test_an_atomic_index_temporary_is_not_served_before_publication(self) -> None:
        private = b"private index source paths and page tokens"
        publish = os.replace
        requested: list[str] = []

        def replace_file(source: Path, destination: Path) -> None:
            requested.append(source.name)
            self.assertEqual(source.read_bytes(), private)
            reply = self.request("/" + source.name)
            self.assertEqual(reply.status, 404)
            self.assertNotIn(private, reply.body)
            publish(source, destination)

        with patch.object(os, "replace", side_effect=replace_file):
            atomic_file.write_bytes_atomic(self.root / ".index.json", private, mode=0o600)
        self.assertEqual(len(requested), 1)
        self.assertEqual((self.root / ".index.json").read_bytes(), private)

    def test_index_and_unfinished_writes_are_not_served(self) -> None:
        for filename in (".index.json", ".review-link-unfinished"):
            _ = (self.root / filename).write_text("private source paths or incomplete bytes", encoding="utf-8")
            self.assertEqual(self.request("/" + filename).status, 404)
            self.assertEqual(self.request("/./" + filename).status, 404)
        (self.root / "index-alias.txt").symlink_to(self.root / ".index.json")
        self.assertEqual(self.request("/index-alias.txt").status, 404)

    def test_private_files_in_any_letter_case_return_404(self) -> None:
        private = "private source paths or incomplete bytes"
        for folder in (self.root, self.root / "session"):
            folder.mkdir(exist_ok=True)
            for filename in (
                ".index.json", ".INDEX.JSON", ".Index.Json",
                ".index.lock", ".INDEX.LOCK", ".Index.Lock",
                ".review-link-x", ".REVIEW-LINK-X", ".Review-Link-x",
                ".review-link-delivery-user-answer.json",
            ):
                with self.subTest(folder=folder.name, filename=filename):
                    _ = (folder / filename).write_text(private, encoding="utf-8")
                    path = (folder / filename).relative_to(self.root).as_posix()
                    for request_path in ("/" + path, "/" + path.replace(".", "%2e", 1)):
                        reply = self.request(request_path)
                        self.assertEqual(reply.status, 404)
                        self.assertNotIn(private.encode("utf-8"), reply.body)
        snapshot = self.root / "abc123"
        snapshot.mkdir()
        _ = (snapshot / "draft.txt").write_bytes(b"review content")
        reply = self.request("/abc123/draft.txt")
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.body, b"review content")

    def test_private_path_parts_are_blocked_before_symlink_resolution(self) -> None:
        snapshot = self.root / "abc123"
        snapshot.mkdir()
        _ = (snapshot / "draft.txt").write_bytes(b"public snapshot through a private alias")
        for name in (".INDEX.JSON", ".Index.Lock", ".Review-Link-x"):
            (self.root / name).symlink_to(snapshot, target_is_directory=True)
            for prefix in (name, "%2e" + name[1:]):
                with self.subTest(prefix=prefix):
                    self.assertEqual(self.request(f"/{prefix}/draft.txt").status, 404)
        self.assertEqual(self.request("/abc123/draft.txt").status, 200)


class SnapshotSweepTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-sweep-test-")))
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = configuration / "review_links.conf"
        _ = write_config_fixture(settings, "snapshot_retention_seconds=604800\nsnapshot_sweep_seconds=3600\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(configuration)})))

    def test_change_image_sweep_keeps_named_and_recent_images(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "change_image_unclaimed_days=10\n")
        now = 1_800_000_000.0
        listing = self.root / "lists"
        listing.mkdir()
        _ = (listing / (change_review.PREFIX + "test.md")).write_text(
            f"## To review\n\n| # | {change_review.IMAGE} |\n| --- | --- |\n| C1 | 111111111111 |\n")
        for identity, age in (("000000000000", 20), ("111111111111", 20), ("222222222222", 2)):
            folder = self.root / "change-images" / identity
            folder.mkdir(parents=True)
            _ = (folder / "image.png").write_bytes(b"fixture image")
            modified = now - age * 86400
            os.utime(folder, (modified, modified))
        with patch("scripts.production.change_review.lists_directory", return_value=listing):
            self.assertEqual(serve.sweep_snapshots(self.root, now), 1)
        self.assertFalse((self.root / "change-images" / "000000000000").exists())
        self.assertTrue((self.root / "change-images" / "111111111111").is_dir())
        self.assertTrue((self.root / "change-images" / "222222222222").is_dir())

    def snapshot(self, session: str, name: str, modified: float) -> Path:
        directory = self.root / session / name
        directory.mkdir(parents=True)
        artifact = directory / "review.html"
        _ = artifact.write_text("<title>Snapshot</title>", encoding="utf-8")
        os.utime(artifact, (modified, modified))
        os.utime(directory, (modified, modified))
        return directory

    def test_sweep_removes_eight_day_snapshots_and_keeps_six_day_snapshots_across_sessions(self) -> None:
        now = 1_800_000_000.0
        six_days_ago = now - 6 * 24 * 60 * 60
        eight_days_ago = now - 8 * 24 * 60 * 60
        kept = self.snapshot("session-a", "recent-review", six_days_ago)
        removed = self.snapshot("session-a", "expired-review", eight_days_ago)
        other_removed = self.snapshot("session-b", "expired-review", eight_days_ago)
        _ = serve.sweep_snapshots(self.root, now)
        self.assertTrue((kept / "review.html").is_file())
        self.assertFalse(removed.exists())
        self.assertFalse(other_removed.exists())

    def test_sweep_keeps_the_fixed_console_folder_at_any_age(self) -> None:
        now = 1_800_000_000.0
        folder = self.root / change_page.CONSOLE_FOLDER
        folder.mkdir()
        _ = (folder / change_page.BROWSER_MANIFEST).write_text("{}", encoding="utf-8")
        os.utime(folder, (now - 30 * 24 * 60 * 60, now - 30 * 24 * 60 * 60))
        self.assertEqual(serve.sweep_snapshots(self.root, now), 0)
        self.assertTrue((folder / change_page.BROWSER_MANIFEST).is_file())

    def test_sweep_tolerates_a_root_that_has_not_been_created(self) -> None:
        missing = self.root / "not-created-yet"
        _ = serve.sweep_snapshots(missing, 1_800_000_000.0)
        self.assertFalse(missing.exists())

    def test_sweep_expires_flat_ids_and_legacy_snapshots_in_the_same_root(self) -> None:
        now = 1_800_000_000.0
        recent = now - 6 * 24 * 60 * 60
        expired = now - 8 * 24 * 60 * 60
        flat_kept = self.snapshot("", "abc123", recent)
        flat_removed = self.snapshot("", "def456", expired)
        legacy_kept = self.snapshot("da928300", "20261029T151117462923Z-review-46806d56e97e", recent)
        legacy_removed = self.snapshot("da928300", "20261020T151117462923Z-review-46806d56e97e", expired)
        manual_kept = self.snapshot("manual", "20261029T151117462923Z-review-46806d56e97e", recent)
        manual_removed = self.snapshot("manual", "20261020T151117462923Z-review-46806d56e97e", expired)
        os.utime(self.root / "manual", (expired, expired))
        self.assertEqual(serve.sweep_snapshots(self.root, now), 3)
        for kept in (flat_kept, legacy_kept, manual_kept):
            self.assertTrue((kept / "review.html").is_file())
        for removed in (flat_removed, legacy_removed, manual_removed):
            self.assertFalse(removed.exists())

    def test_flat_snapshot_id_manual_expires_when_it_contains_files(self) -> None:
        now = 1_800_000_000.0
        folder = self.snapshot("", "manual", now - 8 * 24 * 60 * 60)
        self.assertEqual(serve.sweep_snapshots(self.root, now), 1)
        self.assertFalse(folder.exists())

    def test_expired_manual_session_with_only_a_symlink_keeps_link_and_target(self) -> None:
        now = 1_800_000_000.0
        expired = now - 8 * 24 * 60 * 60
        target = self.root / "outside" / "snapshot"
        target.mkdir(parents=True)
        artifact = target / "keep.txt"
        _ = artifact.write_text("outside the snapshot root", encoding="utf-8")
        os.utime(target, (expired, expired))
        root = self.root / "served"
        manual = root / "manual"
        manual.mkdir(parents=True)
        link = manual / "old-snapshot"
        link.symlink_to(target, target_is_directory=True)
        os.utime(manual, (expired, expired))
        self.assertEqual(serve.sweep_snapshots(root, now), 0)
        self.assertTrue(link.is_symlink())
        self.assertEqual(artifact.read_text(encoding="utf-8"), "outside the snapshot root")

    def test_sweep_ignores_index_and_temporary_files(self) -> None:
        now = 1_800_000_000.0
        expired = now - 8 * 24 * 60 * 60
        for name in (".index.json", ".review-link-unfinished"):
            file = self.root / name
            _ = file.write_text("keep", encoding="utf-8")
            os.utime(file, (expired, expired))
        self.assertEqual(serve.sweep_snapshots(self.root, now), 0)
        self.assertEqual({file.name for file in self.root.iterdir()}, {".index.json", ".review-link-unfinished"})

    def test_sweep_skips_flat_and_legacy_symlinks_and_non_directories(self) -> None:
        now = 1_800_000_000.0
        outside = self.root / "outside"
        outside.mkdir()
        kept_file = outside / "keep.txt"
        _ = kept_file.write_text("outside snapshot storage", encoding="utf-8")
        os.utime(outside, (now - 8 * 24 * 60 * 60, now - 8 * 24 * 60 * 60))
        served = self.root / "served"
        served.mkdir()
        (served / "abc123").symlink_to(outside, target_is_directory=True)
        legacy = served / "da928300"
        legacy.mkdir()
        (legacy / "old-snapshot").symlink_to(outside, target_is_directory=True)
        plain = served / "def456"
        _ = plain.write_text("not a directory", encoding="utf-8")
        _ = serve.sweep_snapshots(served, now)
        self.assertTrue(kept_file.is_file())
        self.assertTrue((served / "abc123").is_symlink())
        self.assertTrue((legacy / "old-snapshot").is_symlink())
        self.assertTrue(plain.is_file())

    def test_server_sweeps_on_startup_and_again_after_an_hour(self) -> None:
        now = 1_800_000_000.0
        expired_at_start = self.snapshot("session", "expired-at-start", now - 8 * 24 * 60 * 60)
        flat_at_start = self.snapshot("", "abc123", now - 8 * 24 * 60 * 60)
        with (patch.object(time, "time", return_value=now),
              patch.object(time, "monotonic", return_value=100.0) as elapsed,
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              started_review_server(("127.0.0.1", 0), self.root) as server):
            self.assertFalse(expired_at_start.exists())
            self.assertFalse(flat_at_start.exists())
            expires_later = self.snapshot("session", "expires-later", now - 8 * 24 * 60 * 60)
            flat_later = self.snapshot("", "def456", now - 8 * 24 * 60 * 60)
            elapsed.return_value = 100.0 + 3599.0
            serve.ReviewLinksServer.service_actions(server)
            self.assertTrue(expires_later.exists())
            self.assertTrue(flat_later.exists())
            elapsed.return_value = 100.0 + 3600.0
            serve.ReviewLinksServer.service_actions(server)
            self.assertFalse(expires_later.exists())
            self.assertFalse(flat_later.exists())

    def test_sweep_does_not_follow_a_session_symlink_outside_the_root(self) -> None:
        outside = self.root / "outside"
        root = self.root / "served"
        root.mkdir()
        expired = outside / "expired-review"
        expired.mkdir(parents=True)
        _ = (expired / "keep.txt").write_text("not a snapshot owned by the service", encoding="utf-8")
        old = 1_800_000_000.0 - 8 * 24 * 60 * 60
        os.utime(expired, (old, old))
        (root / "session-symlink").symlink_to(outside, target_is_directory=True)
        _ = serve.sweep_snapshots(root, 1_800_000_000.0)
        self.assertTrue((expired / "keep.txt").is_file())


class ServingObservationComplete(Exception):
    """The healthy server continued through two scheduled address checks."""


class ServerAddressHealthTests(unittest.TestCase):
    elapsed: float = 100.0
    address_checks: list[float] = []
    next_address: Callable[[], str] = staticmethod(lambda: "127.0.0.1")
    stderr: StringIO = StringIO()

    @override
    def setUp(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory(prefix="review-address-test-"))
        folder = Path(root)
        staff_file = folder / "staff.json"
        _ = staff_file.write_text('{"schema":2,"rows":[]}', encoding="utf-8")
        _ = self.enterContext(patch.object(record_store, "configured_review_vaults", return_value=()))
        self.elapsed = 100.0
        self.address_checks = []
        self.next_address = lambda: "127.0.0.1"
        self.stderr = self.enterContext(redirect_stderr(StringIO()))
        _ = self.enterContext(redirect_stdout(StringIO()))
        _ = cast(dict[str, str], self.enterContext(patch.dict(os.environ, {
            "REVIEW_LINKS_ROOT": root,
            "STAFF_FILE": str(staff_file),
            "CHANGE_REVIEW_DIR": str(folder / "changes"),
            "SHOWRUNNER_STATE_DIR": str(folder / "state"),
            "NEXT_STATE_DIR": str(folder / "next"),
        })))
        _ = self.enterContext(patch.object(time, "monotonic", side_effect=lambda: self.elapsed))
        _ = self.enterContext(patch.object(serve, "tailscale_ip", side_effect=self.read_address))
        _ = self.enterContext(patch.object(review_page.ReviewSnapshotCache, "start"))
        # The restart tests exercise scans of loaded modules.
        _ = self.enterContext(patch.object(serve, "loaded_module_stamps", return_value={}))
        observations = self

        class ClockDrivenServer(serve.ReviewLinksServer):
            @override
            def serve_forever(self, poll_interval: float = 0.5) -> None:
                super().serve_forever(poll_interval=0)

            @override
            def service_actions(self) -> None:
                observations.elapsed += 1
                if observations.elapsed > 221:
                    raise ServingObservationComplete()
                super().service_actions()

        _ = self.enterContext(patch.object(serve, "ReviewLinksServer", ClockDrivenServer))

    def read_address(self) -> str:
        self.address_checks.append(self.elapsed)
        if len(self.address_checks) == 1:
            return "127.0.0.1"
        return self.next_address()

    def test_tailscale_failure_after_startup_leaves_the_serve_loop_and_main_returns_one(self) -> None:
        def unavailable() -> str:
            raise subprocess.CalledProcessError(1, ["tailscale", "ip", "-4"])

        self.next_address = unavailable
        self.assertEqual(serve.main(["--port", "0"]), 1)
        self.assertEqual(self.address_checks, [100.0, 160.0])
        diagnostic = self.stderr.getvalue().splitlines()
        self.assertEqual(len(diagnostic), 1)
        self.assertIn("tailscale", diagnostic[0].lower())
        self.assertIn("gone", diagnostic[0].lower())
        self.assertIn("127.0.0.1", diagnostic[0])

    def test_changed_tailscale_address_leaves_the_serve_loop_and_main_returns_one(self) -> None:
        self.next_address = lambda: "127.0.0.2"
        self.assertEqual(serve.main(["--port", "0"]), 1)
        self.assertEqual(self.address_checks, [100.0, 160.0])
        diagnostic = self.stderr.getvalue().splitlines()
        self.assertEqual(len(diagnostic), 1)
        self.assertIn("tailscale", diagnostic[0].lower())
        self.assertIn("127.0.0.1", diagnostic[0])
        self.assertTrue("changed" in diagnostic[0].lower() or "gone" in diagnostic[0].lower())

    def test_unchanged_tailscale_address_keeps_serving_and_checks_again_after_sixty_seconds(self) -> None:
        with self.assertRaises(ServingObservationComplete):
            _ = serve.main(["--port", "0"])
        self.assertEqual(self.address_checks, [100.0, 160.0, 220.0])
        self.assertEqual(self.stderr.getvalue(), "")


class ServerCodeHealthTests(unittest.TestCase):
    checkout: Path = Path()
    elapsed: float = 100.0
    module_file: Path = Path()

    @override
    def setUp(self) -> None:
        self.checkout = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-code-test-")))
        self.enterContext(patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.checkout / "state")}))
        server_file = self.checkout / "scripts/review_links/serve.py"
        server_file.parent.mkdir(parents=True)
        _ = server_file.write_text("# The server uses this temporary checkout.\n")
        os.utime(server_file, ns=(serve.STARTED_NS - 1_000_000_000, serve.STARTED_NS - 1_000_000_000))
        _ = self.enterContext(patch.object(serve, "__file__", str(server_file)))
        self.elapsed = 100.0
        _ = self.enterContext(patch.object(time, "monotonic", side_effect=lambda: self.elapsed))
        self.module_file = self.checkout / "review_code_fixture.py"
        _ = self.module_file.write_text("VALUE = 'before'\n")
        os.utime(self.module_file, ns=(serve.STARTED_NS - 1_000_000_000, serve.STARTED_NS - 1_000_000_000))
        self.load_module(self.module_file)

    def start_server(self) -> serve.ReviewLinksServer:
        return self.enterContext(started_review_server(("127.0.0.1", 0), self.checkout / "snapshots"))

    def load_module(self, path: Path) -> None:
        spec = importlib.util.spec_from_file_location(path.stem, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        _ = cast(object, self.enterContext(patch.dict(sys.modules, {path.stem: module})))
        spec.loader.exec_module(module)

    def test_unchanged_code_keeps_serving_and_reads_settings_only_when_the_check_is_due(self) -> None:
        server = self.start_server()
        server.review_cache.synchronize()
        service_thread = threading.current_thread()
        read_config = conf.read
        read = Mock(wraps=read_config)

        def count_service_reads(source: str | Path, *,
                                load: Callable[[Path], conf.ConfigurationBytes] | None = None) -> conf.ConfigRead:
            if threading.current_thread() is service_thread:
                return cast(conf.ConfigRead, read(source) if load is None else read(source, load=load))
            return read_config(source, load=load)

        with patch.object(conf, "read", count_service_reads):
            self.elapsed = 104.0
            serve.ReviewLinksServer.service_actions(server)
            serve.ReviewLinksServer.service_actions(server)
            read.assert_not_called()
            self.elapsed = 105.0
            serve.ReviewLinksServer.service_actions(server)
            read.assert_called_once_with("review_links")
            self.elapsed = 109.0
            serve.ReviewLinksServer.service_actions(server)
            read.assert_called_once_with("review_links")
            self.elapsed = 110.0
            serve.ReviewLinksServer.service_actions(server)
            self.assertEqual(read.call_count, 2)

    def test_a_module_imported_through_a_file_symlink_keeps_its_target_stamp(self) -> None:
        outside = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target = self.checkout / "review_code_target.py"
        _ = target.write_text("VALUE = 'loaded through a link'\n")
        alias = outside / "review_code_alias.py"
        alias.symlink_to(target)
        self.load_module(alias)
        stamps = serve.loaded_module_stamps()
        facts = target.stat()
        self.assertEqual(stamps.get(target), (facts.st_mtime_ns, facts.st_size))
        self.assertNotIn(alias, stamps)

    def test_a_deleted_loaded_module_requires_a_restart(self) -> None:
        server = self.start_server()
        self.module_file.unlink()
        self.elapsed = 105.0
        with self.assertRaises(serve.CodeChanged) as changed:
            serve.ReviewLinksServer.service_actions(server)
        self.assertIn(str(self.module_file), str(changed.exception))

    def test_a_module_loaded_after_start_joins_the_checks_without_a_restart(self) -> None:
        server = self.start_server()
        late_module = self.checkout / "late_review_code_fixture.py"
        _ = late_module.write_text("VALUE = 'first'\n")
        os.utime(late_module, ns=(serve.STARTED_NS - 1_000_000_000, serve.STARTED_NS - 1_000_000_000))
        self.load_module(late_module)
        self.elapsed = 105.0
        serve.ReviewLinksServer.service_actions(server)
        _ = late_module.write_text("VALUE = 'changed later'\n")
        self.elapsed = 110.0
        with self.assertRaises(serve.CodeChanged) as changed:
            serve.ReviewLinksServer.service_actions(server)
        self.assertIn(str(late_module), str(changed.exception))

    def test_a_newly_seen_module_modified_after_process_start_requires_a_restart(self) -> None:
        server = self.start_server()
        late_module = self.checkout / "late_review_code_fixture.py"
        _ = late_module.write_text("VALUE = 'promoted before its first check'\n")
        os.utime(late_module, ns=(serve.STARTED_NS + 1_000_000_000, serve.STARTED_NS + 1_000_000_000))
        self.load_module(late_module)
        self.elapsed = 105.0
        with self.assertRaises(serve.CodeChanged) as changed:
            serve.ReviewLinksServer.service_actions(server)
        self.assertIn(str(late_module), str(changed.exception))

    def test_an_active_verdict_defers_restart_and_keeps_the_recorded_stamps(self) -> None:
        server = self.start_server()
        stamps = dict(server.module_stamps)
        page = change_page.ReviewPage(self.checkout / "changes.md", self.checkout / "production.md", ("C1",), "token")
        status = server.delivery_status
        attempt = status.begin(page, "C1", "verdict")
        _ = self.module_file.write_text("VALUE = 'changed during the verdict'\n")
        os.utime(self.module_file, ns=(serve.STARTED_NS - 1_000_000_000, serve.STARTED_NS - 1_000_000_000))
        self.elapsed = 105.0
        serve.ReviewLinksServer.service_actions(server)
        self.assertEqual(server.module_stamps, stamps)
        status.record(change_page.MessageDelivery(page, "C1", (), "", attempt))
        self.elapsed = 110.0
        with self.assertRaises(serve.CodeChanged) as changed:
            serve.ReviewLinksServer.service_actions(server)
        self.assertIn(str(self.module_file), str(changed.exception))

    def test_a_running_send_replay_defers_restart_until_the_holds_stop(self) -> None:
        server = self.start_server()
        stamps = dict(server.module_stamps)
        _ = self.module_file.write_text("VALUE = 'changed during a held send replay'\n")
        os.utime(self.module_file, ns=(serve.STARTED_NS - 1_000_000_000, serve.STARTED_NS - 1_000_000_000))
        self.elapsed = 105.0
        with patch.object(server.send_holds, "stop_if_idle", return_value=False) as stop:
            serve.ReviewLinksServer.service_actions(server)
        stop.assert_called_once_with()
        self.assertEqual(server.module_stamps, stamps)
        self.elapsed = 110.0
        with self.assertRaises(serve.CodeChanged) as changed:
            serve.ReviewLinksServer.service_actions(server)
        self.assertIn(str(self.module_file), str(changed.exception))


class ServerCodeRestartTests(unittest.TestCase):
    def test_a_changed_module_restarts_the_same_process_and_answers_a_request_sent_during_the_restart(self) -> None:
        source = Path(__file__).resolve().parents[2]
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-restart-test-")))
        server_file = checkout / "scripts/review_links/serve.py"
        server_file.parent.mkdir(parents=True)
        _ = server_file.write_text("# The server uses this temporary checkout.\n")
        other_launcher = checkout / "scripts/lib/py"
        other_launcher.parent.mkdir()
        other_launcher.touch()
        module_file = checkout / "review_restart_fixture.py"
        _ = module_file.write_text("VALUE = 'before'\n")
        _ = write_config_fixture(checkout / "review_links.conf", "code_check_seconds=0.05\n")
        root = checkout / "snapshots"
        root.mkdir()
        _ = (root / "answer.txt").write_text("The server answers after the restart.\n")
        driver = checkout / "driver.py"
        _ = driver.write_text('''import importlib.util
import os
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from scripts.production import record_store
from scripts.review_links import serve

checkout = Path(__file__).parent
assert Path(serve.__file__).resolve() == Path.cwd() / "scripts/review_links/serve.py"
if serve.LISTEN_FD in os.environ:
    # Hold the restart open, so the test sends a request before the new server starts.
    print(f"restarting {os.getpid()}", file=sys.__stdout__, flush=True)
    time.sleep(0.5)
serve.__file__ = str(checkout / "scripts/review_links/serve.py")
serve.tailscale_ip = lambda: "127.0.0.1"
spec = importlib.util.spec_from_file_location("review_restart_fixture", checkout / "review_restart_fixture.py")
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)

class ObservedServer(serve.ReviewLinksServer):
    def __init__(self, address, root, *, initialize_review=False):
        super().__init__(address, root, initialize_review=initialize_review)
        os.environ["REVIEW_TEST_PORT"] = str(self.server_port)
        line = f"{os.getpid()} {module.VALUE} {self.server_port}"
        with (checkout / "starts.txt").open("a") as output:
            output.write(line + "\\n")
        print(line, file=sys.__stdout__, flush=True)

serve.ReviewLinksServer = ObservedServer
with patch.object(record_store, "configured_review_vaults", return_value=()), redirect_stdout(sys.stderr):
    raise SystemExit(serve.main(["--port", os.environ.get("REVIEW_TEST_PORT", "0")]))
''')
        errors_path = checkout / "errors.txt"
        errors = self.enterContext(errors_path.open("w"))
        child: subprocess.Popen[str] = subprocess.Popen(
            [str(source / "scripts/lib/py"), "--isolated", "-B", "-c",
             "import runpy, sys; runpy.run_path(sys.argv[1], run_name='__main__')", str(driver)],
            cwd=source, env={**os.environ, "CONF_DIR": str(checkout), "REVIEW_LINKS_ROOT": str(root),
                               "SHOWRUNNER_STATE_DIR": str(checkout / "state"),
                               "STAFF_FILE": str(checkout / "staff.json"),
                               "CLAUDE_PYTHON": sys.executable},
            stdout=subprocess.PIPE, stderr=errors, text=True,
        )

        def stop_child() -> None:
            child.terminate()
            try:
                _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)
            except subprocess.TimeoutExpired:
                child.kill()
                _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)

        self.addCleanup(stop_child)

        def read_start() -> tuple[int, str, int]:
            assert child.stdout is not None
            ready, _, _ = select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)
            self.assertEqual(ready, [child.stdout], errors_path.read_text())
            line = cast(str, child.stdout.readline())
            self.assertTrue(line, errors_path.read_text())
            pid, value, port = line.split()
            return int(pid), value, int(port)

        first = read_start()
        self.assertEqual(first[0], child.pid)
        self.assertEqual(first[1], "before")
        _ = module_file.write_text("VALUE = 'after_code_change'\n")
        assert child.stdout is not None
        ready, _, _ = select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)
        self.assertEqual(ready, [child.stdout], errors_path.read_text())
        self.assertEqual(cast(str, child.stdout.readline()).split(), ["restarting", str(first[0])])
        during = HTTPConnection("127.0.0.1", first[2], timeout=TEST_HANG_GUARD_SECS)
        try:
            during.request("GET", "/answer.txt")
            response = during.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read().decode(), (root / "answer.txt").read_text())
        except ConnectionError as error:
            error.add_note(errors_path.read_text())
            raise
        finally:
            during.close()
        second = read_start()
        self.assertEqual(second, (first[0], "after_code_change", first[2]))
        self.assertEqual((checkout / "starts.txt").read_text().splitlines(),
                         [f"{pid} {value} {port}" for pid, value, port in (first, second)])
        connection = HTTPConnection("127.0.0.1", second[2], timeout=TEST_HANG_GUARD_SECS)
        try:
            connection.request("GET", "/answer.txt")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read().decode(), (root / "answer.txt").read_text())
        finally:
            connection.close()
        self.assertIn(f"review-links: code changed: {module_file}", errors_path.read_text())


class ServerStartupTests(unittest.TestCase):
    def test_list_fixture_serves_private_records_and_exits_when_the_folder_is_removed(self) -> None:
        checkout = Path(__file__).resolve().parents[2]
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-list-fixture-"))).resolve()
        store = temporary / "fixture"
        store.mkdir()
        keeper = staff.StaffId(str(uuid4()))
        producer = staff.StaffRow(keeper, "producer", "morty", staff.StaffRoot(), current_session=keeper)
        staff_file = store / "staff.json"
        _ = staff_file.write_text(json.dumps({"schema": 2, "rows": [producer.to_json()]}))
        configuration = temporary / "config"
        _ = copy_config_fixture(checkout / "config", configuration)
        _ = write_config_fixture(configuration / "console.conf", f"page.list.owner={keeper}\npage.studio.owner={keeper}\n")
        with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(store / "records"),
                                     "STAFF_FILE": str(staff_file), "CONF_DIR": str(configuration)}):
            item = the_list.add(keeper, "Private List item", owner=the_list.UnassignedOwner.NATE,
                                source="morty", changes={})

        tailscale = temporary / "tailscale"
        _ = tailscale.write_text("#!/bin/sh\necho 127.0.0.1\n")
        tailscale.chmod(0o755)
        other_store = temporary / "other-store"
        rebuild_cache = temporary / "rebuild-cache"
        _ = (configuration / "statusline.conf").write_text(f"rebuild.cache={rebuild_cache}\n")
        _ = rebuild_cache.write_text("rebuild mac\n0\n")
        environment = {**os.environ, "PATH": str(temporary), "CLAUDE_PYTHON": sys.executable,
                       "CONF_DIR": str(configuration),
                       "REVIEW_LINKS_ROOT": str(other_store), "SHOWRUNNER_STATE_DIR": str(other_store),
                       "STAFF_FILE": str(other_store / "staff.json")}
        child: subprocess.Popen[str]
        with subprocess.Popen(
            ["/bin/bash", str(checkout / "scripts/lib/py"), str(Path(__file__).with_name("serve.py")),
             "--port", "0", "--list-fixture", str(store)],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as child:
            try:
                assert child.stdout is not None
                ready, _, _ = select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)
                self.assertEqual(ready, [child.stdout])
                start = cast(str, child.stdout.readline())
                self.assertIn(f"serving {store} on 127.0.0.1:", start)
                port = int(start.rsplit(":", 1)[1])
                connection = HTTPConnection("127.0.0.1", port, timeout=TEST_HANG_GUARD_SECS)
                try:
                    connection.request("GET", review_page.PAGE_PATH)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 404)
                    _ = response.read()
                    connection.request("GET", studio_page.PAGE_PATH)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    page = response.read()
                    self.assertIn(b"Private List item", page)
                    self.assertIn(b'data-owner-new aria-label=', page)
                    connection.request("GET", review_page.NEW_ITEM_PATH + "?page=studio",
                                       headers={"X-New-Item-Route": "producer"})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    options = cast(dict[str, object], json.loads(response.read()))
                    self.assertEqual(options["recipients"], [{"id": keeper, "name": "morty", "proposal": True}])
                    self.assertEqual(options["page_owner"], keeper)
                    self.assertEqual(options["token"], "")
                    self.assertEqual(options["send_disabled"], "Sending is off on a practice List.")
                    connection.request("GET", review_page.NEW_ITEM_PATH + "?page=review")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 404)
                    _ = response.read()
                    connection.request("POST", review_page.NEW_ITEM_PATH, b"{}", {"Content-Type": "application/json"})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 404)
                    _ = response.read()
                    with self.subTest("the fixture omits live counts"):
                        self.assertNotIn(b"Waiting on other pages", page)
                    request = uuid4().hex
                    fields = {"keeper": keeper, "id": item.id, "request": request, "words": "", "until": "",
                              "token": list_page.request_token(store, keeper, item.id, request)}
                    headers = {"Content-Type": "application/x-www-form-urlencoded"}
                    connection.request("POST", studio_page.PAGE_PATH,
                                       urlencode(fields | {"action": "tell", "words": "Please check this item."}), headers)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 400)
                    self.assertIn(b"Only Remove is available in this demo.", response.read())
                    connection.request("POST", studio_page.PAGE_PATH, urlencode(fields | {"action": "remove"}), headers)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertIn(b'"item_state": "Closed"', response.read())
                    with scratch.copy_record_lock(store):
                        console_folder = store / change_page.CONSOLE_FOLDER
                        shutil.rmtree(console_folder)
                        connection.request("GET", studio_page.PAGE_PATH)
                        response = connection.getresponse()
                        _ = response.read()
                        with self.subTest("a refresh during removal cannot recreate the console folder"):
                            self.assertFalse(console_folder.exists())
                            self.assertEqual(response.status, 503)
                        connection.request("POST", studio_page.PAGE_PATH,
                                           urlencode(fields | {"action": "remove"}), headers)
                        response = connection.getresponse()
                        _ = response.read()
                        with self.subTest("Remove during removal cannot recreate the console folder"):
                            self.assertFalse(console_folder.exists())
                            self.assertEqual(response.status, 503)
                        shutil.rmtree(store)
                finally:
                    connection.close()
                _, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(child.returncode, 0, errors)
                self.assertFalse(store.exists())
                self.assertFalse(other_store.exists())
            finally:
                if child.poll() is None:
                    child.kill()

    def test_missing_list_fixture_is_reported_before_tailscale(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-missing-fixture-")))
        missing = root / "missing-parent" / "missing-fixture"
        with patch.object(serve, "tailscale_ip", side_effect=OSError("Tailscale lookup failed")) as address:
            with redirect_stderr(StringIO()) as errors:
                result = serve.main(["--list-fixture", str(missing)])
        self.assertEqual(result, 1)
        self.assertIn(str(missing), errors.getvalue())
        address.assert_not_called()

    def test_server_exits_nonzero_when_tailscale_ipv4_is_unavailable(self) -> None:
        with tempfile.TemporaryDirectory(prefix="review-startup-test-") as directory:
            root = Path(directory)
            tailscale = root / "tailscale"
            _ = tailscale.write_text("#!/bin/sh\necho 'Tailscale is down' >&2\nexit 1\n", encoding="utf-8")
            tailscale.chmod(0o755)
            result = subprocess.run(
                ["/bin/bash", str(Path(__file__).resolve().parents[1] / "lib/py"),
                 str(Path(serve.__file__).resolve()), "--port", "0"],
                env={**os.environ, "PATH": str(root), "CLAUDE_PYTHON": sys.executable,
                     "REVIEW_LINKS_ROOT": str(root / "snapshots"), "SHOWRUNNER_STATE_DIR": str(root / "state")},
                text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("tailscale", result.stderr.lower())


class ReviewLinksConfigTests(unittest.TestCase):
    def test_service_polls_read_settings_only_when_a_check_is_due(self) -> None:
        server = serve.ReviewLinksServer.__new__(serve.ReviewLinksServer)
        server.kill_actions = cast(kill_action.KillActions, Mock(spec=kill_action.KillActions))
        server.mode = serve.ServerMode.LIVE
        server.next_attachment_retry = 105.0
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        server.page_captures = serve.PageCaptures(root / "captures")
        server.send_holds = send_hold.Holds(root / send_hold.HOLD_FOLDER, send_hold.replay_to("127.0.0.1", 1))
        server.next_tailscale_check = 200.0
        server.next_sweep = 300.0
        server.next_code_check = 400.0
        server.bound_address = "127.0.0.1"
        server.root = Path("unused")
        with (patch.object(time, "monotonic", return_value=100.0) as elapsed,
              patch.object(conf, "read", wraps=conf.read) as read,
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1") as address,
              patch.object(serve, "sweep_snapshots", return_value=0) as sweep):
            server.service_actions()
            server.service_actions()
            read.assert_not_called()
            address.assert_not_called()
            sweep.assert_not_called()
            elapsed.return_value = 200.0
            server.service_actions()
            read.assert_called_once_with("review_links")
            address.assert_called_once_with()
            sweep.assert_not_called()
            self.assertEqual(server.next_tailscale_check, 260.0)
            server.next_tailscale_check = 1000.0
            elapsed.return_value = 300.0
            server.service_actions()
            self.assertEqual(read.call_count, 2)
            sweep.assert_called_once()
            self.assertEqual(server.next_sweep, 3900.0)

    def test_snapshot_sweeps_read_the_retention_setting_at_use(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = root / "review_links.conf"
            snapshot = root / "abc123"
            snapshot.mkdir()
            _ = (snapshot / "draft.txt").write_text("keep me")
            os.utime(snapshot, (10, 10))
            with patch.dict(os.environ, {"CONF_DIR": str(root)}):
                _ = settings.write_text("# range: 0..\nsnapshot_retention_seconds=100\n")
                self.assertEqual(serve.sweep_snapshots(root, 50), 0)
                self.assertTrue(snapshot.is_dir())
                _ = settings.write_text("# range: 0..\nsnapshot_retention_seconds=1\n")
                self.assertEqual(serve.sweep_snapshots(root, 50), 1)
                self.assertFalse(snapshot.exists())

    def test_shipped_config_supplies_the_settings_used_by_review_links(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "review_links.conf"
        _ = write_config_fixture(path)
        settings = conf.read(path)
        values = settings.values()
        self.assertEqual(settings.text("unrouted_alert_recipient"), values["unrouted_alert_recipient"])
        for key in ("delivery_tries", "server_port", "snapshot_allocation_tries",
                    "card_fade_out_ms", "card_fade_in_ms"):
            with self.subTest(key=key):
                self.assertEqual(settings.whole(key), int(values[key]))
        for key in ("page_refresh_seconds", "delivery_pause_seconds", "unrouted_alert_retry_seconds",
                    "tailscale_timeout_seconds", "snapshot_retention_seconds", "snapshot_sweep_seconds",
                    "tailscale_check_seconds"):
            with self.subTest(key=key):
                self.assertEqual(settings.number(key), float(values[key]))

    def builds_operator_with(self, overrides: str, login_name: str) -> tuple[bool, list[list[str]]]:
        """Run builds_operator against a fake Tailscale peer with one review_links.conf override."""
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(folder / "review_links.conf", overrides)
        commands: list[list[str]] = []

        def tailscale(args: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            commands.append(args)
            self.assertEqual(args[:-1], ["tailscale", "whois", "--json", "--proto=tcp"])
            output = {"Node": {}, "UserProfile": {"ID": 8, "LoginName": login_name}}
            return subprocess.CompletedProcess(args, 0, json.dumps(output), "")

        with (patch.dict(os.environ, {"CONF_DIR": str(folder)}),
              patch.object(serve, "subprocess", Mock(wraps=subprocess, run=tailscale))):
            return serve.builds_operator(("127.0.0.1", 4242)), commands

    def test_builds_operator_refuses_each_peer_when_the_login_is_empty(self) -> None:
        self.assertEqual(self.builds_operator_with("operator_login=\n", "nate@example.com"), (False, []))

    def test_builds_operator_accepts_only_the_named_login(self) -> None:
        allowed, commands = self.builds_operator_with("operator_login=nate@example.com\n", "nate@example.com")
        self.assertTrue(allowed)
        self.assertEqual(len(commands), 1)
        refused, _ = self.builds_operator_with("operator_login=nate@example.com\n", "other@example.com")
        self.assertFalse(refused)

if __name__ == "__main__":
    _ = unittest.main()
