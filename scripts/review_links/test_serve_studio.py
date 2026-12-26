"""Test serve studio."""
from __future__ import annotations
from scripts.build_queue import kill_action, memory_files
from scripts.review_links import go_ledger, review_link, review_save_bug, sequence_unlinks, sequence_view, unapplied_saves
from scripts.production.question_test_support import legacy_question_store
from scripts.production import (
    list_destination, list_records, list_settings, plan_approval, plan_press, list_exchange, change_review, change_routing, investigation, new_records, record_store,
    staff, the_list, tidy_wrapped, unrouted_alert, update_registration,
)
from scripts.review_links import (
    console_paths, list_question_delivery, new_item_dialog, page_frame, receipt_alert, reply_proofs, reply_tokens, review_submissions,
    answer_sources, change_browser, change_page, console, image_store, images, list_page, review_actions,
    review_events, review_later, review_page, review_items, send_hold, serve, settings_page, studio_cache, studio_page,
    test_review_page,
)
from scripts.review_links.change_answer_test_support import answer_as_owner
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission
import base64
import hashlib
import html
import io
import json
import math
import gzip
import os
import queue
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler
from itertools import product
from http.client import HTTPConnection, IncompleteRead, RemoteDisconnected, parse_headers
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from scripts.review_links.test_page_question import question_outcome
from scripts.review_links.old_reply_test_support import OLD_NONCE, old_code, old_proof, put_old_proof_in_note
from unittest.mock import ANY, Mock, ThreadingMock, patch
from typing import BinaryIO, cast, override
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from scripts.agents.remote import local_machine
from scripts.for_you.action import FOR_YOU_QUERY, ActionStore
from scripts.message import send_result
from scripts.review_links.browser_test_support import MarionetteFirefox, firefox_probe_results, shared_chrome, shared_firefox
from scripts.review_links.server_test_support import ReviewLinksTestServer, started_review_server
from scripts.production.issues import Issue
from scripts.production.staff_test_support import fixture_member
from scripts.lib import atomic_file, conf, file_lock, process_group
from scripts.lib.process_supervisor import launch as launch_process
from scripts.feature_log import feature_log
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.review_links.review_links_test_support import (
    console_probe, retired_delivered_page, setUpModule as setUpModule, capture_sender, CONSOLE_EXIT_POLL_SECS,
    ReviewLinksServerFixture, ReviewPageFixture,
)


DOCUMENT_NAVIGATION = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}


@contextmanager
def studio_firefox(*, timeout: float) -> Generator[MarionetteFirefox]:
    """Use the Studio timeout only while the probe owns the shared Firefox."""
    browser = shared_firefox()
    with browser.stop_on_error():
        socket_timeout = browser.connection.gettimeout()
        browser.connection.settimeout(timeout)
        timeouts = cast(dict[str, object], browser.command("WebDriver:GetTimeouts"))
        _ = browser.command("WebDriver:SetTimeouts", {"script": int(timeout * 1000)})
        yield browser
        if not browser.closed:
            _ = browser.command("WebDriver:SetTimeouts", {"script": timeouts["script"]})
            browser.connection.settimeout(socket_timeout)


class ReviewLinksServerTests(ReviewLinksServerFixture):
    port: int

    def test_studio_builds_only_for_changes_to_the_inputs_it_uses(self) -> None:
        case = self.review_fixture()
        keeper, identity, key, _, _ = case.linked_question_copies()
        linked = case.fixture.file_user_question("Check the link", question=f"Should we change item {identity[1:]}?")
        answer_sources.file_saved_question(update_registration.read_question_record(case.question_path(linked)),
                                           staff.snapshot())
        unrelated = case.question("Unlinked question")
        reviews = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(reviews.close)
        snapshot = reviews.get()
        members = staff.snapshot()
        person = members.by_id(keeper)
        assert person is not None
        cache = self.server.studio_cache
        root = record_store.state_root()
        with (patch.object(self.server, "root", case.root), patch.object(self.server, "review_cache", reviews),
              patch.object(staff, "snapshot", return_value=members) as read_staff):
            page = cache.read("")
            now = datetime.now(timezone.utc)
            pending = staff.PendingDelivery("test", 1, staff.DeliveryPhase.STARTED)
            for field, changed in (
                    ("role", replace(person, role=staff.KnownWorkerRole("impl"))),
                    ("home", replace(person, home=staff.SessionHome(root))),
                    ("receipt", replace(person, delivery_receipts={"message": now})),
                    ("settlement", replace(person, delivery_settlements={"message": now})),
                    ("pending", replace(person, pending_deliveries={"message": pending})),
                    ("name", replace(person, name="Renamed producer"))):
                with self.subTest(field=field):
                    read_staff.return_value = replace(members, rows=tuple(
                        changed if row.id == keeper else row for row in members.rows))
                    if field == "name":
                        self.assertIsNot(cache.read(""), page)
                    else:
                        self.assertTrue(cache.current(page))
            read_staff.return_value = members
            page = cache.read("")
            (root / "temporary").touch()
            with self.subTest(change="temporary file"):
                self.assertTrue(cache.current(page))
            folder = list_records.folder(staff.StaffId("another-owner"))
            folder.mkdir(parents=True)
            self.assertIsNot(cache.read(""), page)
            page = cache.read("")
            folder.rmdir()
            self.assertIsNot(cache.read(""), page)
            page = cache.read("")
            cards = {**snapshot.records, unrelated: replace(snapshot.records[unrelated], title="Other title")}
            with (self.subTest(change="unlinked card"),
                  patch.object(reviews, "_snapshot", replace(snapshot, version="other", records=cards))):
                self.assertTrue(cache.current(page))
            details = {**snapshot.list_detail_records, key: replace(snapshot.list_detail_records[key], title="New title")}
            with patch.object(reviews, "_snapshot", replace(snapshot, list_detail_records=details)):
                self.assertIsNot(cache.read(""), page)
            page = cache.read("")
            number = int(identity[1:])
            items = snapshot.item_targets.items
            targets = replace(snapshot.item_targets, items={**items, number: replace(items[number], title="New target")})
            with (self.subTest(change="inline question target"),
                  patch.object(reviews, "_snapshot", replace(snapshot, item_targets=targets))):
                self.assertIsNot(cache.read(""), page)
            page = cache.read("")
            target = sequence_unlinks.SequenceUnlinkTarget(folder, keeper, 1, 2, ())
            held = sequence_unlinks.HeldSequenceUnlink("hold", target, time.time())
            with patch.object(self.server.send_holds, "sequence_unlinks", return_value={folder: (held,)}):
                self.assertFalse(cache.current(page))
            with patch.object(settings_page, "theme", return_value=settings_page.Theme.DARK):
                self.assertFalse(cache.current(page))

            fresh = replace(snapshot, list_detail_records=details)
            wake = Mock()
            reviews.on_review_publication = wake
            with patch.object(reviews, "_rebuild", return_value=fresh):
                reviews.start()
                reviews.invalidate()
                reviews.synchronize()
                self.assertIs(reviews.get(), fresh)
                self.assertEqual(fresh.version, snapshot.version)
                wake.assert_called()

    def test_studio_worker_checks_kept_pages_after_review_checks_the_save(self) -> None:
        class StudioWorker(studio_cache.StudioPageCache):
            @override
            def _warm_once(self) -> None:
                super()._warm_once()
                passed.set()

        for row in ("unchanged", "changed", "refresh", "failure", "start", "stopped", "replay", "uninitialized"):
            with self.subTest(row=row), ExitStack() as stack:
                case = self.review_fixture()
                key = case.question()
                root = case.root if row != "uninitialized" else case.root / "unused"
                reviews = serve.ConsoleReviewSnapshotCache(root, start_worker=False, interval=30)
                _ = stack.callback(reviews.close)
                _ = stack.enter_context(patch.object(self.server, "review_cache", reviews))
                _ = stack.enter_context(patch.object(self.server, "root", root))
                record = case.root / "studio.txt"
                _ = record.write_bytes(b"before")
                renders: list[bytes] = []

                def render(_query: str) -> bytes:
                    renders.append(record.read_bytes())
                    return renders[-1]

                compare = Mock(wraps=self.server.studio_inputs)
                studio = StudioWorker(render, compare, interval=10,
                                      defer_comparison=reviews.defer_studio_comparison)
                _ = stack.callback(studio.close)
                reviews.readers.studio = studio.readers.studio
                studio.readers = reviews.readers
                reviews.on_review_publication = studio.wake_worker
                reader = studio.readers.studio
                if row != "start":
                    self.assertEqual(studio.read("").body, b"before")
                    renders.clear()
                if row == "replay":
                    reader.last_read -= 600
                    reviews.readers.review.last_read -= 600
                with studio.record_save() if row == "replay" else studio.saving():
                    if row != "uninitialized":
                        form = case.card_body(reviews.retained(), key, "later") + "&later=2030-12-02T18%3A30"
                        _ = reviews.save(form, case.status)
                    if row != "unchanged":
                        _ = record.write_bytes(b"saved")

                held, release, passed = threading.Event(), threading.Event(), threading.Event()
                moved = review_page.ReviewSourceWatch.moved

                def check(watch: review_page.ReviewSourceWatch) -> dict[Path, record_store.FileStamp]:
                    held.set()
                    self.assertTrue(release.wait(1))
                    if row == "failure":
                        raise OSError("Review check failed.")
                    return moved(watch)

                _ = stack.enter_context(patch.object(review_page.ReviewSourceWatch, "moved", check))
                _ = stack.callback(release.set)
                if row != "stopped":
                    reviews.start()
                    reviews.wake_for_check()
                if row not in ("stopped", "replay", "uninitialized"):
                    self.assertTrue(held.wait(1))
                if row == "replay":
                    self.assertFalse(reviews.readers.review.active())
                    self.assertFalse(reader.active())
                compare.reset_mock()
                # The save woke the worker before its start. A second pass for that wake could end the next wait early.
                reader.ready.clear()
                studio.start()
                self.assertTrue(passed.wait(1))
                if row in ("start", "stopped", "replay", "uninitialized"):
                    self.assertEqual(renders, [b"saved"])
                    continue
                self.assertIs(reviews.linked_records(), list_page.LinkedReviewRead.FROM_DISK)
                self.assertEqual(renders, [])
                compare.assert_not_called()
                if row == "refresh":
                    now = time.monotonic()
                    page = studio.refresh("", now, now + 1)
                    assert isinstance(page, studio_cache.StudioPage)
                    self.assertEqual(page.body, b"saved")
                    continue
                passed.clear()
                release.set()
                self.assertTrue(passed.wait(1))
                if row == "failure":
                    self.assertIs(reviews.linked_records(), list_page.LinkedReviewRead.FROM_DISK)
                else:
                    self.assertIs(reviews.linked_records(), reviews.retained().records)
                # The check reads the inputs, and a render reads them again.
                self.assertEqual(compare.call_count, 1 if row == "unchanged" else 2)
                self.assertEqual(renders, [] if row == "unchanged" else [b"saved"])
                self.assertEqual(studio.read("").body, record.read_bytes())

    def test_sequence_undo_during_render_keeps_the_unheld_version(self) -> None:
        cache = self.server.studio_cache
        folder = self.root / "list"
        target = sequence_unlinks.SequenceUnlinkTarget(folder, staff.StaffId("keeper"), 1, 2, ())
        held = sequence_unlinks.HeldSequenceUnlink("hold", target, time.time() + 30)
        sequence = sequence_view.SequenceGroup(((1,), (2,)), {}, {}, (), (), datetime.now(timezone.utc), {}, {})

        def render(_root: Path, *, held_unlinks: sequence_unlinks.HeldSequenceUnlinks, **_kwargs: object) -> bytes:
            holds = tuple(sequence_view.Hold(unlink.hold, unlink.target.number, unlink.undo_until)
                          for unlink in held_unlinks.get(folder, ()))
            shown = replace(sequence, held_unlinks=holds)
            return shown.version.encode()

        def build(query: str) -> bytes:
            # The hold starts after the cache reads its inputs. Undo ends it before the source check.
            with patch.object(self.server.send_holds, "sequence_unlinks", return_value={folder: (held,)}):
                return self.server.studio_build(query)

        with patch.object(cache, "build", build), patch.object(list_page, "render", side_effect=render):
            page = cache.read("")
            self.assertTrue(cache.current(page))
            self.assertIn(sequence.version.encode(), page.body)

    def test_a_slow_studio_refresh_keeps_rendering_after_202(self) -> None:
        cache = self.server.studio_cache
        path = studio_page.PAGE_PATH
        entered, release = threading.Event(), threading.Event()
        renders: list[str] = []
        source = self.root / "studio-source"
        _ = source.write_bytes(b"kept page")

        def build(query: str) -> bytes:
            body = source.read_bytes()
            if body == b"kept page":
                return body
            renders.append(query)
            entered.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise ValueError("The test did not release the render.")
            return body

        limit = conf.read("review_links").whole("page_request_timeout_seconds")
        refresh = cache.refresh
        budgets: list[float] = []

        def expire(query: str, started: float, deadline: float, continuation: str) -> studio_cache.StudioPage | studio_cache.PendingRefresh:
            budgets.append(deadline - started)
            return refresh(query, started, started, continuation)

        # The background worker must not render the writes of this test: not after a save, and not as its first render.
        with (patch.object(cache, "build", build), patch.object(cache, "defer_comparison", return_value=True),
              patch.object(cache, "_start_tried", math.inf),
              patch.object(self.server, "item_delivery_pending", return_value=True),
              patch.object(serve.ReviewLinksHandler, "studio_delivered_seen", return_value='["seen"]')):
            kept = self.request(path, headers=DOCUMENT_NAVIGATION)
            self.assertEqual(kept.body, page_frame.complete_detail(b"kept page"))
            for query in ("", "?delivery=receipt"):
                with self.subTest(query=query):
                    _ = source.write_bytes(b"new page")
                    entered.clear()
                    release.clear()
                    previous = len(renders)
                    try:
                        with patch.object(cache, "refresh", expire):
                            pending = self.request(path + query, headers={"X-Studio-Refresh": "new", "Accept-Encoding": "gzip"})
                        self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                        self.assertAlmostEqual(budgets.pop(), limit / 2)
                        self.assertEqual((pending.status, pending.body), (202, b""))
                        self.assertEqual(pending.headers["cache-control"], "no-store")
                        if not query:
                            load = self.request(path, headers=DOCUMENT_NAVIGATION)
                            self.assertEqual((load.status, load.body), (200, kept.body))
                        self.assertEqual(pending.headers["x-item-delivery-pending"], "true")
                        self.assertEqual(pending.headers[list_page.DELIVERED_SEEN_HEADER.lower()], '["seen"]')
                        _ = source.write_bytes(b"later write")
                    finally:
                        release.set()
                    ready = self.request(path + query, headers={"X-Studio-Refresh": pending.headers["x-studio-refresh"]})
                    self.assertEqual((ready.status, ready.body), (200, page_frame.complete_detail(b"new page")))
                    self.assertEqual(len(renders), previous + 1)
                    with patch.object(cache, "refresh", wraps=refresh) as read:
                        plain = self.request(path + query)
                    self.assertEqual((plain.status, plain.body), (200, page_frame.complete_detail(b"later write")))
                    self.assertEqual(read.call_args.args[2], math.inf)

    def test_studio_refresh_uses_each_tabs_render_as_the_delta_base(self) -> None:
        keeper, first = self.list_keeper_item("Original first title")
        _, second = self.list_keeper_item("Original second title")
        path = studio_page.PAGE_PATH
        cache = self.server.studio_cache
        build_page = cache.build
        now = time.monotonic()
        clock = Mock(wraps=time, monotonic=lambda: now)

        def slow_build(query: str) -> bytes:
            nonlocal now
            now += 5.19
            return build_page(query)

        timing = studio_page.RENDER_HEADER.lower()
        with (patch.object(serve, "time", clock), patch.object(studio_cache, "time", clock),
              patch.object(cache, "build", slow_build)):
            initial = self.request(path, headers=DOCUMENT_NAVIGATION)
            oldest = initial.headers["etag"]
            self.assertEqual(initial.headers[timing], "5.190000,5.190000,1")
            self.assertIn(b'data-render-seconds="5.190000"', initial.body)
            for headers, status in ((DOCUMENT_NAVIGATION, 200), ({}, 200), ({"If-None-Match": oldest}, 304)):
                with self.subTest(response=status, headers=headers):
                    kept = self.request(path, headers=headers)
                    self.assertEqual((kept.status, kept.headers["etag"]), (status, oldest))
                    self.assertEqual(kept.headers[timing], "0.000000,5.190000,1")
                    if headers == DOCUMENT_NAVIGATION:
                        self.assertIn(b'data-render-seconds="0.000000" data-render-median="5.190000" '
                                      + b'data-render-count="1"', kept.body)
        with patch.object(self.server.studio_cache, "build", wraps=self.server.studio_cache.build) as build:
            for target, reveal in ((first, ""), (second, "&reveal=1")):
                with self.subTest(item=target.id):
                    link = path + "?" + urlencode({"item": f"{keeper.id}/{target.id}"}) + reveal
                    reply = self.request(link, headers=DOCUMENT_NAVIGATION)
                    self.assertEqual((reply.status, reply.headers["etag"]), (200, oldest))
                    build.assert_not_called()
        _ = the_list.update(keeper.id, first.id, {"title": "Updated first title"}, source="morty")
        prior = self.request(path).headers["etag"]
        _ = the_list.update(keeper.id, second.id, {"title": "Updated second title"}, source="morty")
        with (patch.object(serve, "time", clock), patch.object(studio_cache, "time", clock),
              patch.object(cache, "build", slow_build)):
            current = self.request(path).headers["etag"]
        for base, changed in ((prior, 1), (oldest, 2), (prior, 1), (oldest, 2)):
            with self.subTest(base=base):
                reply = self.request(path, headers={"If-None-Match": base, studio_page.DELTA_HEADER: "1",
                                                    "Accept-Encoding": "gzip"})
                self.assertEqual((reply.status, reply.content_type, reply.headers["etag"]),
                                 (200, studio_page.DELTA_MEDIA, current))
                elapsed, median, count = reply.headers[timing].split(",")
                self.assertLess(float(elapsed), 5.19)
                self.assertEqual((median, count), ("5.190000", "3"))
                delta = cast(studio_cache.StudioDeltaPayload, json.loads(gzip.decompress(reply.body)))
                self.assertEqual(delta["base"], base)
                self.assertEqual(delta["rows"].count("<tbody data-list-item"), changed)
                self.assertIn("Updated second title", delta["rows"])
                self.assertEqual("Updated first title" in delta["rows"], base == oldest)

        # Leave room for the current page and two prior bodies after the next edit.
        page = self.server.studio_cache.read("")
        limit = len(page.gzip_body) + 3 * len(page.body) + len(page.body) // 2
        with patch.object(studio_cache, "render_byte_limit", return_value=limit):
            _ = the_list.update(keeper.id, second.id, {"title": "Another second title"}, source="morty")
            latest = self.request(path)
            for base, media in ((oldest, latest.content_type), (prior, studio_page.DELTA_MEDIA)):
                with self.subTest(after_eviction=base):
                    reply = self.request(path, headers={"If-None-Match": base, studio_page.DELTA_HEADER: "1"})
                    self.assertEqual((reply.status, reply.content_type, reply.headers["etag"]),
                                     (200, media, latest.headers["etag"]))
                    if base == oldest:
                        self.assertEqual(reply.body, latest.body)
                    else:
                        patch_body = cast(studio_cache.StudioDeltaPayload, json.loads(reply.body))
                        self.assertEqual(patch_body["base"], prior)
                        self.assertIn("Another second title", patch_body["rows"])
                        self.assertNotIn("Updated second title", patch_body["rows"])

    def test_saved_links_on_plain_http_without_fetch_metadata(self) -> None:
        _, key, row = self.filed_studio_team_question()
        destination = studio_page.PAGE_PATH + page_frame.list_item_fragment(row.keeper, row.item.number)
        card = review_actions.studio_card_url(key)
        attachment = review_page.ATTACHMENT_PATH + "?" + urlencode({"key": key, "id": "a123456789ab"})
        address = "100.103.14.30"
        with (patch.object(self.server, "bound_address", address),
              patch.object(self.server, "verified_tailscale_address", address),
              patch.object(self.server, "server_port", 8765)):
            for path, target in (
                (review_page.PAGE_PATH + "?" + urlencode({"body": key}), destination),
                (attachment, destination),
                (card, destination),
                (console_paths.console_place_url("studio", card), console_paths.console_place_url("studio", destination)),
            ):
                for accept in ("text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                               "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"):
                    with self.subTest(path=path, accept=accept):
                        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
                        try:
                            connection.request("GET", path, headers={"Host": address + ":8765", "Accept": accept})
                            response = connection.getresponse()
                            body = response.read()
                            self.assertIsNone(response.getheader("Location"))
                            self.assertIn(f'data-saved-link="{html.escape(target)}"'.encode(), body)
                            self.assertIn(b"window.top === window", body)
                        finally:
                            connection.close()

    def test_saved_query_links_open_the_list_item(self) -> None:
        _, key, row = self.filed_studio_team_question()
        destination = studio_page.PAGE_PATH + page_frame.list_item_fragment(row.keeper, row.item.number)
        card = review_actions.studio_card_url(key)
        attachment = review_page.ATTACHMENT_PATH + "?" + urlencode({"key": key, "id": "a123456789ab"})
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            for path, target in (
                (review_page.PAGE_PATH + "?" + urlencode({"body": key}), destination),
                (attachment, destination),
                (card, destination),
                (console_paths.console_place_url("studio", card), console_paths.console_place_url("studio", destination)),
            ):
                with self.subTest(path=path):
                    reply = self.request(path, headers=DOCUMENT_NAVIGATION)
                    self.assertEqual((reply.status, reply.headers.get("location")), (303, target))
            for headers in (
                dict[str, str](), {"Accept": "image/avif,image/webp,image/*,*/*;q=0.8"},
                {"Accept": "*/*"}, {"Sec-Fetch-Dest": "image"}, {"Sec-Fetch-Dest": "document"},
                {"Sec-Fetch-Mode": "navigate"}, {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Mode": "navigate"},
                {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "cors"},
            ):
                with self.subTest(headers=headers):
                    self.assertEqual(self.request(attachment, headers=headers).status, 404)
        missing = "question/unknown/missing.md"
        self.assertEqual(self.request(review_actions.studio_card_url(missing)).status, 404)
        self.assertEqual(self.request(review_page.PAGE_PATH + "?" + urlencode({"body": missing})).status, 404)
        lookup = self.request(review_page.PAGE_PATH + "?" + urlencode({"filed": missing}))
        self.assertEqual(json.loads(lookup.body), {"url": ""})

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for Studio.")
    def test_saved_question_fragment_opens_read_only_over_studio(self) -> None:
        case = self.review_fixture()
        key = case.question("Stored layout Question")
        record = update_registration.read_question_record(case.question_path(key))
        parts = update_registration.QuestionParts(ask="Stored layout Question", context="Select a layout.",
                                                  items=[], choices=["Wide", "Compact", "Default"], recommend="Wide")
        update_registration.write_question_record(replace(record, status="closed", item={**record.item, "parts": parts}))
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        origin = f"http://127.0.0.1:{self.port}"
        url = origin + review_page.PAGE_PATH + "#" + urlencode({"jump": key})
        send_head = serve.ReviewLinksHandler.send_head

        def plain_http(handler: serve.ReviewLinksHandler) -> BinaryIO | None:
            del handler.headers["Sec-Fetch-Dest"]
            del handler.headers["Sec-Fetch-Mode"]
            return send_head(handler)

        with (patch.object(self.server, "review_cache", cache),
              patch.object(serve.ReviewLinksHandler, "send_head", plain_http),
              studio_firefox(timeout=TEST_HANG_GUARD_SECS) as browser):
            for target in (url, origin + review_actions.studio_card_url(key),
                           origin + review_page.ATTACHMENT_PATH + "?" + urlencode({"key": key}),
                           origin + review_page.PAGE_PATH + "?" + urlencode({"body": key})):
                with self.subTest(target=target), browser.page(target, 1440, 900):
                    browser.wait_for_load(origin + studio_page.PAGE_PATH)
                    self.assertEqual(browser.script("""
const frame=document.querySelector('[data-list-review-dialog][open] iframe');
if(!frame) return 'No open record';
const doc=frame.contentDocument;
const row=doc.querySelector('.list-row.open');
if(!row || !doc.querySelector('[data-record-inline-detail]')) return 'No open item view';
if(doc.querySelector('[data-review-form]')) return 'Editable question';
const choices=doc.querySelectorAll('input[name=choice]');
if(choices.length!==3) return 'Missing choices';
for(const choice of choices){
 choice.click();
 if(!choice.disabled || choice.checked) return 'Active choice';
 const style=doc.defaultView.getComputedStyle(choice.closest('label'));
 if(style.cursor!=='default' || Number(style.opacity)>=1) return 'Active choice style';
}
return doc.body.innerText.includes('Stored layout Question');
""", []), True)
                    if target == url:
                        card = origin + review_actions.studio_card_url(key)
                        result = browser.command("WebDriver:ExecuteAsyncScript", {"args": [card], "script": """
const [url,done]=arguments;
const frame=document.createElement('iframe');
frame.onload=()=>done(frame.contentWindow.location.href);
frame.src=url;
document.body.append(frame);
"""})
                        self.assertEqual(cast(dict[str, object], result)["value"], card)

    def test_saved_links_prefer_reviews_then_the_newest_item(self) -> None:
        case, key, row = self.filed_studio_team_question()
        native = case.legacy_investigation()
        investigation_key = review_items.investigation_record_key(native)
        record = replace(native, list_destination=list_destination.ListDestination(row.keeper, 4))
        review = review_items.investigation_item(record, staff.snapshot(), investigation.review_record_path(native.owner, native.id))
        scope = f"submission/bug/{native.owner}/{native.id}/r6-{'a'*32}-bug-{native.owner}"
        report = list_records.ListReport(list_records.ReportKind.BUG, investigation_key, "Problem", scope)

        def candidate(number: int, reviews: tuple[str, ...] = ()) -> the_list.ListReviewRow:
            item = replace(row.item, number=number, reviews=reviews, report=report)
            return the_list.ListReviewRow(row.keeper, item, "")

        newest = candidate(4)
        older = candidate(2)
        links = review_page.saved_item_links([newest, older], (review,))
        for alias in (key, investigation_key, scope):
            self.assertEqual(links[alias], studio_page.PAGE_PATH + page_frame.list_item_fragment(row.keeper, 4))
        first = candidate(1, (key, investigation_key))
        links = review_page.saved_item_links([first, newest, older], (review,))
        for alias in (key, investigation_key, scope):
            self.assertEqual(links[alias], studio_page.PAGE_PATH + page_frame.list_item_fragment(row.keeper, 1))

        state = list_records.ItemState
        early = datetime(2026, 1, 1, tzinfo=timezone.utc)
        late = early + timedelta(days=1)

        def saved(number: int, status: list_records.ItemState, time: datetime, direct: bool) -> the_list.ListReviewRow:
            reviews = (investigation_key,) if direct else ()
            return replace(first, item=replace(row.item, number=number, opened=time, state=status, reviews=reviews,
                                            report=report))

        for left, right, expected in (
            (saved(495, state.WORKING, early, True), saved(509, state.CLOSED, late, True), 495),
            (saved(1, state.CLOSED, early, True), saved(2, state.CLOSED, late, False), 1),
            (saved(3, state.DELIVERED, early, False), saved(4, state.CLOSED, late, True), 3),
            (saved(5, state.NEW, early, True), saved(6, state.WORKING, late, False), 5),
            (saved(8, state.NEW, early, False), saved(7, state.WORKING, late, False), 7),
            (saved(9, state.CLOSED, late, False), saved(10, state.CLOSED, late, False), 10),
        ):
            with self.subTest(expected=expected):
                mention = replace(first, item=replace(row.item, number=99, title=investigation_key, reviews=(),
                                                    report=list_records.NoListReport.ABSENT))
                links = review_page.saved_item_links([right, mention, left], ())
                for alias in (investigation_key, scope):
                    self.assertIn(page_frame.list_item_fragment(row.keeper, expected), links[alias])

        later = replace(report, evidence_key="later", original_evidence_key="original")
        extra = replace(first, item=replace(first.item, later_reports=(later,)))
        original = replace(newest, item=replace(newest.item, number=11, reviews=("original",), opened=late))
        extra = replace(extra, item=replace(extra.item, opened=early))
        links = review_page.saved_item_links([newest, extra, original], ())
        self.assertIn(page_frame.list_item_fragment(row.keeper, 11), links[investigation_key])
        for alias in ("later", "original", scope):
            self.assertEqual(links[alias], links[investigation_key])
        stored = case.question("Stored without an item")
        question = update_registration.read_question_record(case.question_path(stored))
        update_registration.write_question_record(replace(question, status="closed"))
        snapshot = review_page.build_snapshot(case.root)
        self.assertEqual(snapshot.saved_item_url(stored), studio_page.PAGE_PATH + "#" + urlencode({"stored-question": stored}))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for Studio.")
    def test_browser_saved_review_fragments_open_the_list_item(self) -> None:
        case = self.review_fixture(changes=1)
        keeper, identity, investigation_key, _ = case.completed_list_investigation()
        question = case.question()
        change = "page-owner/C1"
        scope = f"submission/bug/{keeper}/I7/r6-{'a'*32}-bug-{keeper}"
        item = the_list.link(keeper, identity, (question, change, scope), source="test")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        origin = f"http://127.0.0.1:{self.port}"
        destination = origin + studio_page.PAGE_PATH + page_frame.list_item_fragment(keeper, item.number)
        with (patch.object(self.server, "review_cache", cache),
              studio_firefox(timeout=TEST_HANG_GUARD_SECS) as browser):
            for field, key in (("jump", question), ("jump", investigation_key), ("jump", scope), ("item", change)):
                url = origin + review_page.PAGE_PATH + "#" + urlencode({field: key})
                with self.subTest(key=key), browser.page(url, 1440, 900):
                    browser.wait_for_load(destination)
                    self.assertEqual(browser.script("return new URLSearchParams(location.hash.slice(1)).get('item');", []),
                                     f"{keeper}/{identity}")

    def test_review_report_card_routes_open_studio(self) -> None:
        case = self.review_fixture()
        proposal, efficiency = case.decisions()
        native = case.legacy_investigation()
        investigation_key = review_items.investigation_record_key(native)
        active = review_page.build_snapshot(case.root)
        _ = investigation.mark_read(native.owner, native.id)
        done = review_page.build_snapshot(case.root)
        self.assertNotIn(investigation_key, done.records)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with patch.object(self.server, 'review_cache', cache):
            for snapshot in (active, done):
                with patch.object(cache, 'get', return_value=snapshot):
                    for key in (investigation_key, proposal, efficiency):
                        with self.subTest(key=key, retained=key in snapshot.records):
                            destination = studio_page.PAGE_PATH + '?' + urlencode({'report': key})
                            for extra in ({}, {'from': 'studio-question'}, {'version': 'stale', 'index': '1'}):
                                query = urlencode({'body': key, 'view': 'card', **extra})
                                response = self.request(review_page.PAGE_PATH + '?' + query)
                                expected = destination + '&view=linked-card' if 'from' in extra else destination
                                self.assertEqual((response.status, response.headers.get('location')), (303, expected))
                            report = self.request(destination)
                            self.assertEqual(report.status, 200, report.body)
                            self.assertIn(b'<title>Studio</title>', report.body)
            legacy = self.request('/console/investigations.html?' + urlencode({'item': active.records[investigation_key].id}))
            self.assertEqual((legacy.status, legacy.headers.get('location')),
                             (303, studio_page.PAGE_PATH + '?' + urlencode({'report': investigation_key})))

        first = replace(active.records[investigation_key], id="first/I82", key="investigation/first/I82")
        second = replace(first, id="second/I82", key="investigation/second/I82", state=review_items.ReviewState.DONE)
        targets = {first.key: "L495", second.key: "L509"}
        snapshot = replace(active, records={first.key: first}, saved_links=targets)
        for query, completed, expected in (
            ("item=I82", [], "L495"),
            ("item=I82", [second], ""),
            ("I82", [second], None),
            ("owner=first&item=I82", [second], "L495"),
            ("item=second/I82", [second], "L509"),
        ):
            with (self.subTest(query=query, expected=expected),
                  patch.object(review_items, "completed_records_by_shown_id", return_value=completed)):
                if expected is None:
                    with self.assertRaises(LookupError):
                        _ = snapshot.linked_card(case.root, query, legacy="investigation")
                    continue
                self.assertEqual(review_page.legacy_completed_item(
                    case.root, "/console/investigations.html", query, snapshot), expected)
        renamed = replace(second, id="shown/C1", key="saved/C1", type=review_items.ReviewType.CHANGE)
        with patch.object(review_items, "records_by_key", return_value=[renamed]):
            self.assertEqual(review_page.legacy_number_item(case.root, "saved/C1", "change", snapshot), renamed)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for Studio.")
    def test_browser_review_proposal_jump_opens_studio(self) -> None:
        from scripts.review_links import decision_items

        case = self.review_fixture()
        key, _ = case.decisions()
        members = staff.snapshot()
        proposal = next(item for item in review_items.read(case.root, members=members) if item.key == key)
        target = decision_items.file_item(decision_items.DECISIONS["proposal"], proposal, members)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        origin = f"http://127.0.0.1:{self.port}"
        bookmark = origin + review_page.PAGE_PATH + "#" + urlencode({"jump": key})
        destination = origin + review_page.filed_item_target(target, cache.get().item_targets).studio_url()
        with (patch.object(self.server, "review_cache", cache),
              studio_firefox(timeout=TEST_HANG_GUARD_SECS) as browser):
            with browser.page(bookmark, 1440, 900):
                browser.wait_for_load(destination)
                result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript", {
                    "args": [target.number], "script": """
const [number, done] = arguments;
const row = document.querySelector('tbody[data-number="' + number + '"]');
const toggle = row?.querySelector('.list-toggle');
if (!toggle) { done(false); return; }
const observer = new MutationObserver(check);
function check() {
 if (toggle.getAttribute('aria-expanded') !== 'true') return;
 observer.disconnect();
 done(true);
}
observer.observe(toggle, {attributes:true});
check();
"""}))
                self.assertIs(result.get("value"), True, result)

    def test_review_links_for_enhancements_and_tasks_open_studio(self) -> None:
        case = self.review_fixture()
        owner = case.fixture.unit.id
        members = staff.snapshot()
        for purpose, kind in ((investigation.InvestigationPurpose.ENHANCEMENT, list_records.ReportKind.ENHANCEMENT),
                              (investigation.InvestigationPurpose.TASK, list_records.ReportKind.TASK)):
            with self.subTest(kind=kind):
                words = f'Read the {kind} report.'
                with investigation.file_for_list(purpose):
                    native = investigation.write_record(owner, f'Check the {kind}', words,
                                                waiting_why='The owner checks the report.')
                path, = (path for path in investigation.review_record_paths(owner) if path.stem == native.id)
                filed = investigation.file_on_list(path, lambda current: the_list.file_investigation_report(
                    current, kind, members, route=review_submissions.NoListFiling(),
                    reservation=the_list.NextNumber.AVAILABLE, source='nate'))
                destination = filed.list_destination
                assert isinstance(destination, list_destination.ListDestination)
                key = review_items.investigation_record_key(native)
                cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
                self.addCleanup(cache.close)
                snapshot = cache.get()
                url = review_page.filed_item_target(destination, snapshot.item_targets).studio_url()
                self.assertTrue(review_items.on_list(snapshot.records[key]))
                row = list_records.load(destination.keeper, f'L{destination.number}')
                self.assertEqual(row.report, list_records.ListReport(kind, key, words))
                with patch.object(self.server, 'review_cache', cache):
                    for query in ({'body': key}, {'body': key, 'view': 'card'},
                                  {'body': key, 'view': 'card', 'index': '1'}):
                        reply = self.request(review_page.PAGE_PATH + '?' + urlencode(query))
                        self.assertEqual((reply.status, reply.headers.get('location')), (303, url))
                    linked = self.request(review_page.card_url(key, studio_question=True))
                    linked_url = studio_page.PAGE_PATH + '?' + urlencode({'report': key, 'view': 'linked-card'})
                    self.assertEqual((linked.status, linked.headers.get('location')), (303, linked_url))
                    self.assertIn(words.encode(), self.request(linked_url).body)
                    card_path = list_page.STUDIO_CARD_PATH + '?' + urlencode({'body': key})
                    studio_card = self.request(card_path, headers=DOCUMENT_NAVIGATION)
                    self.assertEqual((studio_card.status, studio_card.headers.get('location')), (303, url))
                    self.assertEqual(self.request(card_path).status, 200)
                    inline = self.request(list_page.STUDIO_CARD_PATH + '?' + urlencode(
                        {'body': key, 'list-item': f'{destination.keeper}/{row.id}'}))
                    self.assertEqual(inline.status, 200)
                    self.assertIn(words.encode(), inline.body)
                    self.assertIn(words.encode(), self.studio_detail(destination.keeper, row).body)
                self.assertEqual(list_records.load(destination.keeper, row.id), row)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for Studio.")
    def test_browser_studio_report_preserves_efficiency_actions(self) -> None:
        case = self.review_fixture()
        _, key = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        url = studio_page.PAGE_PATH + '?' + urlencode({'report': key})
        with patch.object(self.server, 'review_cache', cache):
            report = self.request(url)
        self.assertEqual(report.status, 200)
        probe = br"""<script>
addEventListener('DOMContentLoaded',()=>{
const failures = [];
const form = document.querySelector('form[data-review-form]');
if (!form || form.elements.row.value !== __KEY__) failures.push('The action form is missing.');
if (form?.closest('[data-review-card]')?.dataset.actionPath !== '/console/review.html')
 failures.push('Studio does not use the shared action endpoint.');
for (const [value, label] of [['approve','Approve'], ['decline','Decline'],
                             ['feedback','Send feedback'], ['question','Ask question']]) {
 const button = form?.querySelector('button[name="outcome"][value="'+value+'"]');
 if (!button?.getClientRects().length || !button.textContent.includes(label))
  failures.push(label + ' is missing.');
}
const later = form?.querySelector('[data-later-toggle]');
later?.click();
if (form?.querySelector('[data-later-menu]')?.hidden !== false) failures.push('Later does not open.');
for (const error of window.consoleScriptErrors || []) failures.push(error.message);
void fetch('/results', {method:'POST',body:JSON.stringify(failures)});
},{once:true});
</script>"""
        script = probe.replace(b"__KEY__", json.dumps(key).encode())
        self.assertEqual(firefox_probe_results(report.body.replace(b"</body>", script + b"</body>")), [[]])

    def test_studio_delivered_seen_refuses_invalid_posts(self) -> None:
        self.server.verified_tailscale_address = "127.0.0.1"
        path = f"{studio_page.PAGE_PATH}?{list_page.DELIVERED_SEEN_QUERY}"
        origin = f"http://127.0.0.1:{self.port}"
        keeper, item = self.list_keeper_item("Current Studio delivery")
        with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((keeper,))):
            item = the_list.update(keeper.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
        delivered = item.state_entered
        assert isinstance(delivered, datetime)
        key = f"{keeper.id}/{item.id}/{delivered.isoformat()}"
        keys = frozenset({key})
        token = self.server.new_item_token
        cases = (
            ("missing origin", "", {"keys": ["fixture/L499"]}, 403),
            ("different origin", "http://example.invalid", {"keys": ["fixture/L499"]}, 403),
            ("invalid keys", origin, {"token": token, "keys": [499]}, 400),
            ("missing token", origin, {"keys": [key]}, 403),
            ("valid token", origin, {"token": token, "keys": [key]}, 200),
        )
        for case, request_origin, payload, expected in cases:
            with self.subTest(case=case):
                status, body = self.post(path, json.dumps(payload), origin=request_origin,
                                         headers={"Content-Type": "application/json"})
                self.assertEqual(status, expected, body)
                self.assertEqual(console.item_news(self.root, list_page.DELIVERED_NEWS_SCOPE, keys),
                                 frozenset() if expected == 200 else keys)

    def test_a_list_stop_allows_held_build_and_settings_actions(self) -> None:
        sent: list[str] = []

        def replay(path: str, _headers: Mapping[str, str], body: bytes) -> send_hold.HeldResponse:
            sent.append(path)
            return send_hold.HeldResponse(200, "text/plain", body)

        holds = serve.StudioSendHolds(self.root / send_hold.HOLD_FOLDER, replay)
        with self.list_stop():
            for path in (kill_action.PATH, settings_page.PAGE_PATH + "?save"):
                with self.subTest(path=path):
                    hold = holds.hold(path, {}, b"saved", 0)["hold"]
                    self.assertEqual(holds.result(hold, wait=3), send_hold.HeldResponse(200, "text/plain", b"saved"))
            self.assertTrue(holds.stop_if_idle())
        self.assertEqual(sent, [kill_action.PATH, settings_page.PAGE_PATH + "?save"])

    def test_direct_go_uses_its_limit_when_new_item_settings_fail(self) -> None:
        _, _, _, _, body = self.go_fixture()
        with patch.object(new_item_dialog, "read_new_item_limits", side_effect=conf.Unusable("No limits")):
            self.assertEqual(self.post_go(body)[0], 200)
        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        self.assertEqual(self.hold_states(), ["released"])

    def test_unreadable_shared_values_keep_the_order(self) -> None:
        keeper = self.configure_list_keeper()
        rows = [the_list.add(keeper.id, title, owner=keeper.id, source="nate", changes={})
                for title in ("First", "Second", "Unrelated")]
        response = send_hold.HeldResponse(200, "application/json", b"{}")

        def replay(path: str, headers: Mapping[str, str], body: bytes) -> send_hold.HeldResponse:
            del path, headers, body
            return response

        for action in ("queue-top", "top"):
            with self.subTest(action=action):
                holds = serve.StudioSendHolds(self.root / send_hold.HOLD_FOLDER, replay)
                self.addCleanup(holds.stop_if_idle)
                bodies = [urlencode({"keeper": keeper.id, "id": row.id, "action": action if i < 2 else "tell"}).encode()
                          for i, row in enumerate(rows)]
                path = studio_page.PAGE_PATH
                first, second = send_hold.new_hold_id(), send_hold.new_hold_id()
                with (patch.object(list_records, "load", side_effect=OSError("Item unavailable")),
                      holds.direct(path, {}, bodies[0], first) as running):
                    assert isinstance(running, send_hold.DirectSave)
                    running.result = response
                    with holds.direct(path, {}, bodies[1], second) as later:
                        self.assertIsInstance(later, dict)
                    with holds.direct(path, {}, bodies[2], send_hold.new_hold_id()) as unrelated:
                        assert isinstance(unrelated, send_hold.DirectSave)
                        unrelated.result = response
                self.assertEqual(holds.result(second, wait=5), response)

    @contextmanager
    def unavailable_signature(self, failures: int = 1) -> Generator[threading.Event]:
        """Keep the successful read behind the reply so the client sees the hold."""
        resume = threading.Event()
        secret = list_page.form_secret

        def read(root: Path) -> str:
            nonlocal failures
            if failures:
                failures -= 1
                raise OSError("The form secret is unavailable.")
            if not resume.wait(TEST_HANG_GUARD_SECS):
                raise TimeoutError("The client did not receive the hold.")
            return secret(root)

        with patch.object(list_page, "form_secret", read), patch.object(send_hold, "result_wait", return_value=0):
            try:
                yield resume
            finally:
                resume.set()

    def test_list_signature_on_replay(self) -> None:
        keeper = self.configure_list_keeper()
        self.server.verified_tailscale_address = self.server.bound_address
        owner = list_records.UnassignedOwner.NATE
        target = the_list.add(keeper.id, "Read the notes", owner=owner, source="nate", changes={})
        for case, undo, failures in (("held", 60, 1), ("direct", 0, 1), ("unlink", 0, 1),
                                     ("retry", 60, 2), ("wrong signature", 60, 1)):
            with self.subTest(case=case):
                _ = write_config_fixture(conf.path("review_links"),
                                         f"undo_seconds={undo}\nundo_seconds.remove=60\nsave.retry_seconds=1\n")
                item = the_list.add(keeper.id, "Check the page", owner=owner, source="nate",
                                    changes={"related_to": (target.number,)})
                request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item),
                                                              list_page.form_secret(self.root))
                action, words = "edit-title", json.dumps([item.title, "Check the menu"])
                if case == "unlink":
                    action = "sequence-unlink"
                    words = json.dumps([target.number, [link.fields() for link in the_list.SequenceLink.of(item)]])
                if case == "wrong signature":
                    token = "wrong"
                body = urlencode(dict(keeper=keeper.id, id=item.id, request=request, token=token,
                                      action=action, words=words, until="")).encode()
                key = send_hold.new_hold_id()
                headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: key,
                           "Content-Type": "application/x-www-form-urlencoded"}
                refused = threading.Event()
                keep = serve.ReviewLinksHandler.keep_unproved

                def record(handler: serve.ReviewLinksHandler, error: ValueError, *, seen: threading.Event = refused) -> bool:
                    kept = keep(handler, error)
                    if kept:
                        seen.set()
                    return kept

                with self.unavailable_signature(failures) as resume, patch.object(serve.ReviewLinksHandler, "keep_unproved", record):
                    status, marker, reply = self.held_http("POST", studio_page.PAGE_PATH, body, headers=headers)
                    self.assertEqual((status, marker, reply.get("hold")), (202, "held", key), reply)
                    path = self.server.store_folder / send_hold.HOLD_FOLDER / f"{key}.json"
                    pending = cast(send_hold.PendingFile, json.loads(path.read_text()))
                    self.assertNotIn("accepted_list", pending)
                    self.assertEqual(list_records.load(keeper.id, item.id), item)
                    resume.set()
                    if case != "direct":
                        self.assertTrue(self.server.send_holds.send_now(key))
                    if case == "wrong signature":
                        self.assertTrue(refused.wait(TEST_HANG_GUARD_SECS), "The server did not check the signature.")
                        self.assertNotIsInstance(self.server.send_holds.result(key, wait=0), send_hold.HeldResponse)
                        kept = cast(send_hold.PendingFile, json.loads(path.read_text()))
                        self.assertEqual(parse_qs(base64.b64decode(kept["body"]).decode())["words"], [words])
                        self.assertEqual(list_records.load(keeper.id, item.id), item)
                        continue
                    result = self.server.send_holds.result(key, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(result, send_hold.HeldResponse), result
                saved = list_records.load(keeper.id, item.id)
                self.assertEqual(result.status, 200, result.body)
                edits = [entry.what for entry in saved.log[len(item.log):]
                         if isinstance(entry.what, list_records.FieldChange)]
                if case == "unlink":
                    self.assertEqual(saved.related_to, ())
                    self.assertEqual(sum("related_to" in edit.fields for edit in edits), 1)
                else:
                    self.assertEqual(saved.title, "Check the menu")
                    self.assertEqual(sum("title" in edit.fields for edit in edits), 1)

    def test_unchecked_picture_delete_keeps_its_own_hold(self) -> None:
        picture, first, second = self.joined_picture_delete_forms()
        status, marker, held = self.post_picture_delete_hold(first)
        self.assertEqual((status, marker), (202, "held"), held)
        secret = list_page.form_secret(self.root)
        for read in ("admission", "join"):
            with self.subTest(read=read):
                failure = OSError("The form secret is unavailable.")
                with patch.object(list_page, "form_secret", side_effect=[failure] if read == "admission" else [secret, failure]):
                    status, marker, reply = self.post_picture_delete_hold(second)
                self.assertEqual((status, marker), (202, "held"), reply)
                key = cast(str, reply["hold"])
                self.assertNotEqual(key, held["hold"])
                path = self.server.store_folder / send_hold.HOLD_FOLDER / f"{key}.json"
                self.assertNotIn("accepted_list", cast(send_hold.PendingFile, json.loads(path.read_text())))
                self.assertEqual(self.server.send_holds.undo(key), send_hold.UndoResult.UNDONE)
        original = cast(str, held["hold"])
        self.assertTrue(self.server.send_holds.send_now(original))
        self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{original}")[0], 200)
        self.assertTrue(image_store.is_removed(picture))

    def test_not_fixed_checks_the_signature_on_replay(self) -> None:
        _, fields, first = self.held_repair()
        self.assertEqual(self.server.send_holds.undo(first), send_hold.UndoResult.UNDONE)
        key = send_hold.new_hold_id()
        headers = {send_hold.REQUEST_HEADER: key, "Content-Type": "application/x-www-form-urlencoded"}
        body = urlencode(fields).encode()
        keeper = staff.StaffId(fields["keeper"])
        before = list_records.load(keeper, fields["id"])
        with patch.object(change_page, "send_to_staff", return_value=None) as send, self.unavailable_signature() as resume:
            status, marker, held = self.held_http("POST", studio_page.PAGE_PATH, body, headers=headers)
            self.assertEqual((status, marker, held.get("hold")), (202, "held", key), held)
            path = self.server.store_folder / send_hold.HOLD_FOLDER / f"{key}.json"
            self.assertNotIn("accepted_list", cast(send_hold.PendingFile, json.loads(path.read_text())))
            resume.set()
            result = self.server.send_holds.result(key, wait=TEST_HANG_GUARD_SECS)
            assert isinstance(result, send_hold.HeldResponse), result
            self.assertEqual(result.status, 200, result.body)
            self.assertCountEqual([sent.args[0] for sent in send.call_args_list], [before.producer, before.owner])
        saved = list_records.load(keeper, fields["id"])
        self.assertEqual(saved.state, list_records.ItemState.WORKING)
        self.assertEqual(sum(isinstance(entry.what, list_records.FieldChange)
                             and entry.what.fields.get("state") is list_records.ItemState.WORKING
                             for entry in saved.log[len(before.log):]), 1)
        self.assertEqual(list(the_list.feedback_requests(saved)), [fields["request"]])

    def repeat_direct_save(self, path: str, body: bytes, *, attempt: str = "", crash: bool = False) -> None:
        key = send_hold.new_hold_id()
        headers = {send_hold.REQUEST_HEADER: key, "Content-Type": "application/x-www-form-urlencoded"}
        if attempt:
            headers[review_page.SAVE_ATTEMPT_HEADER] = attempt
        error = RuntimeError("The handler stopped.") if crash else OSError("The item is unavailable.")
        replies: list[int] = []
        respond = serve.ReviewLinksHandler.send_response

        def count_reply(handler: serve.ReviewLinksHandler, code: int, message: str | None = None) -> None:
            if handler.headers.get(send_hold.REQUEST_HEADER) == key and not handler.headers.get(send_hold.REPLAY_HEADER):
                replies.append(code)
            if handler.headers.get(send_hold.REPLAY_HEADER) and handler.path == path and code == 200:
                replies.append(code)
            respond(handler, code, message)

        with (patch.object(serve.ReviewLinksHandler, "send_response", count_reply), ExitStack() as stack):
            _ = stack.enter_context(patch.object(send_hold, "result_wait", return_value=0))
            if list_page.DELIVERED_SEEN_QUERY in path:
                headers["Content-Type"] = "application/json"
                read = stack.enter_context(patch.object(the_list, "display_list_records", side_effect=error))
            else:
                read = stack.enter_context(patch.object(list_records, "load", side_effect=error))
            for press in range(2):
                status, marker, reply = self.held_http("POST", path, body, headers=headers)
                self.assertEqual((status, marker, reply.get("hold")), (202, "held", key), (press, reply))
                self.assertTrue(read.called)
            stack.close()
            result = self.server.send_holds.result(key, wait=TEST_HANG_GUARD_SECS)
        self.assertEqual(replies, [202, 202, 200])
        assert isinstance(result, send_hold.HeldResponse), result
        self.assertEqual(result.status, 200, result.body)
        if attempt:
            outcome = self.server.review_attempts.outcome(attempt, self.server.delivery_status)
            self.assertIsInstance(outcome, serve.SavedReviewAttempt)

    def test_one_press_finishes_on_the_same_server(self) -> None:
        self.check_automatic_plan_repeat(restart=False)

    def test_a_new_server_finishes_the_open_press(self) -> None:
        self.check_automatic_plan_repeat(restart=True)

    def check_automatic_plan_repeat(self, *, restart: bool) -> None:
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="editor")
        list_settings.write_model(list_records.folder(keeper.id), list_settings.Model.NEW)
        self.server.verified_tailscale_address = self.server.bound_address
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=1\n")
        plan = the_list.add(keeper.id, "Prepare the release", owner=keeper.id, source="nate",
                            changes={"item_type": list_records.ItemType.PLAN, "state": list_records.ItemState.NEW})
        _ = the_list.reserve_numbers(keeper.id, 2)
        text = (f"### Item 2 — Draft\n**Owner:** {keeper.name}\n**After:** none\n"
                + f"### Item 3 — Review\n**Owner:** {owner.name}\n**After:** none\n")
        revision = hashlib.sha256(text.encode()).hexdigest()
        path = plan_approval.approved_text(keeper.id, revision)
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")
        request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, plan), list_page.form_secret(self.root))
        body = urlencode({"keeper": keeper.id, "id": plan.id, "request": request, "token": token,
                          "action": "approve-plan", "revision": revision, "words": "Work on now", "until": ""})
        key = send_hold.new_hold_id()
        headers = {"Content-Type": "application/x-www-form-urlencoded", send_hold.REQUEST_HEADER: key}
        start = the_list.work_on_now
        calls: list[str] = []
        sent_before: list[int] = []
        replies: list[send_hold.HeldResponse] = []
        defer = send_hold.DirectSave.defer_reply

        def record(save: send_hold.DirectSave, response: send_hold.HeldResponse) -> bool:
            replies.append(response)
            return defer(save, response)

        def interrupt(keeper: staff.StaffId, identity: str, request: str, *,
                      check: Callable[[list_records.ListItem], None]) -> list_records.ListItem:
            calls.append(identity)
            if identity == "L3":
                sent_before.append(sent.call_count)
                if calls.count(identity) < 3:
                    raise OSError("The item is busy.")
            return start(keeper, identity, request, check=check)

        with capture_sender("send_to_staff") as sent, patch.object(the_list, "work_on_now", interrupt):
            with (patch.object(send_hold, "result_wait", return_value=0),
                  patch.object(send_hold.DirectSave, "defer_reply", record)):
                code, marker, reply = self.held_http("POST", studio_page.PAGE_PATH, body.encode(), headers=headers)
            self.assertEqual((code, marker, reply.get("hold")), (202, "held", key), reply)
            response, = replies
            self.assertEqual((response.status, json.loads(response.body)), (202, {"outcome": "pending"}))
            if restart:
                self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
            pending = plan_press.read(keeper.id, plan.id)
            assert isinstance(pending, plan_press.OpenPress)
            self.assertEqual(pending.request, request)
            self.assertEqual([row.number for row in pending.lines], [2])
            self.assertTrue(self.list_posts.wait_until_none_run())
            # The pass that completes the press sends this notice.
            first, = the_list.feedback_requests(list_records.load(keeper.id, "L2")).values()
            self.assertEqual(first.state, "pending")
            sent.assert_not_called()
            if restart:
                restarted = serve.StudioSendHolds(self.server.root / send_hold.HOLD_FOLDER,
                                                  send_hold.replay_to(self.server.bound_address, self.port))
                _ = self.enterContext(patch.object(self.server, "send_holds", restarted))
                _ = self.enterContext(patch.object(self.server, "new_item_token", "a later token"))
                restarted.recover()
            result = self.server.send_holds.result(key, wait=TEST_HANG_GUARD_SECS)
            assert isinstance(result, send_hold.HeldResponse), result
            self.assertEqual(result.status, 200, result.body)
            done = plan_press.read(keeper.id, plan.id)
            assert isinstance(done, plan_press.CompletePress)
            self.assertEqual(done.request, pending.request)
            self.assertEqual(done.texts, {2: "Started", 3: "Started"})
        self.assertEqual((calls, sent_before), (["L2", "L3", "L3", "L3"], [0, 0, 0]))
        expected: list[tuple[staff.StaffId, str, str]] = []
        for identity, recipient in (("L2", keeper.id), ("L3", owner.id)):
            item = list_records.load(keeper.id, identity)
            self.assertEqual((item.state, item.working_count), (list_records.ItemState.WORKING, 1))
            notice, = the_list.feedback_requests(item).values()
            self.assertEqual(notice.state, "sent")
            expected.append((recipient, change_page.SENDER, notice.words))
        self.assertCountEqual([call.args for call in sent.call_args_list], expected)

    def test_tell_and_a_later_approval_finish_before_the_open_approval_repeats(self) -> None:
        keeper = self.configure_list_keeper()
        list_settings.write_model(list_records.folder(keeper.id), list_settings.Model.NEW)
        self.server.verified_tailscale_address = self.server.bound_address
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=60\nsave.receipt_alert_minutes=60\n")
        plan = the_list.add(keeper.id, "Prepare the release", owner=keeper.id, source="nate",
                            changes={"item_type": list_records.ItemType.PLAN, "state": list_records.ItemState.NEW})
        text = f"### Item 2 — Draft\n**Owner:** {keeper.name}\n**After:** none\n"
        revision = hashlib.sha256(text.encode()).hexdigest()
        path = plan_approval.approved_text(keeper.id, revision)
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")

        def post(action: str, words: str, status: int) -> str:
            fields = list_page.signed_tag_request(self.root, keeper.id, plan.id)
            data = dict(keeper=keeper.id, id=plan.id, **fields, action=action, words=words, until="")
            if action == "approve-plan":
                data["revision"] = revision
            key = send_hold.new_hold_id()
            headers = {"Content-Type": "application/x-www-form-urlencoded", send_hold.REQUEST_HEADER: key}
            code, _, reply = self.held_http("POST", studio_page.PAGE_PATH, urlencode(data).encode(), headers=headers)
            self.assertEqual(code, status, reply)
            self.assertTrue(self.list_posts.wait_until_none_run())
            return key

        with capture_sender("send_to_staff") as sent, patch.object(send_hold, "result_wait", return_value=0):
            _ = the_list.reserve_numbers(keeper.id, 1)
            with patch.object(the_list, "add", side_effect=OSError("The item is busy.")):
                first = post("approve-plan", "Work on now", 202)
                source = list_records.folder(keeper.id) / f"{plan.id}.md"
                receipt_alert.check_saves(self.server.send_holds, stopped=False)
                start = time.time()
                with (patch.object(time, "time", return_value=start) as clock,
                      patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert):
                    for minutes, count in ((59, 0), (60, 1), (120, 1)):
                        clock.return_value = start + 60 * minutes
                        receipt_alert.check_saves(self.server.send_holds, stopped=False)
                        self.assertEqual(alert.call_count, count)
                alert.assert_called_once_with(
                    plan.producer, change_page.SENDER,
                    f"An approval needs attention\nList: {source}\nRow: {plan.id}\n"
                    + "Last error: The approval has not finished.\nThe press is saved. The server repeats it.", purpose="alert",
                    key=change_page.review_delivery_key(source, plan.id, first, purpose="approval"))
            pending = plan_press.read(keeper.id, plan.id)
            assert isinstance(pending, plan_press.OpenPress)
            _ = post("tell", "Check the draft.", 200)
            note, = the_list.feedback_requests(list_records.load(keeper.id, plan.id)).values()
            self.assertEqual((note.words, note.state), ("Check the draft.", "sent"))
            self.assertEqual(plan_press.read(keeper.id, plan.id), pending)
            _ = post("approve-plan", "Add to queue", 200)
            done = plan_press.read(keeper.id, plan.id)
            assert isinstance(done, plan_press.CompletePress)
            self.assertEqual((done.button, done.replaced), ("Add to queue", (pending.request,)))
            self.assertIs(list_records.load(keeper.id, "L2").state, list_records.ItemState.QUEUED)
            before = the_list.records(keeper.id)
            self.assertTrue(self.server.send_holds.send_now(first))
            result = self.server.send_holds.result(first, wait=TEST_HANG_GUARD_SECS)
            assert isinstance(result, send_hold.HeldResponse), result
            self.assertEqual(result.status, 200, result.body)
            self.assertEqual(plan_press.read(keeper.id, plan.id), done)
            self.assertEqual(the_list.records(keeper.id), before)
            sent.assert_called_once_with(keeper.id, change_page.SENDER,
                                         f"{note.origin}: nate's words for item {plan.number}\n{note.words}")

    def test_direct_list_save_retries_after_a_failed_read(self) -> None:
        keeper = self.configure_list_keeper()
        self.server.verified_tailscale_address = self.server.bound_address
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=1\n")
        # One capture for all cases shows a second message of an earlier save too.
        sent = self.enterContext(capture_sender("send_to_staff"))
        for action, words in (("tell", "Check the menu."), ("question", "Which menu?"),
                              ("edit-title", json.dumps(["The menu", "New menu"])),
                              ("edit-description", json.dumps(["", "The top row."])), ("add-tag", "red"),
                              ("park", ""), ("read", ""), ("top", "Start here."), ("remove", ""),
                              ("delivered-seen", ""), ("exception", "Check the form."), ("no ID", "Check again.")):
            with self.subTest(action=action):
                item = the_list.add(keeper.id, "The menu", owner=keeper.id, source="nate",
                                    changes={"state": list_records.ItemState.WORKING})
                if action == "delivered-seen":
                    item = the_list.update(keeper.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
                    assert isinstance(item.state_entered, datetime)
                    key = f"{keeper.id}/{item.id}/{item.state_entered.isoformat()}"
                    body = json.dumps({"token": self.server.new_item_token, "keys": [key]}).encode()
                    self.repeat_direct_save(f"{studio_page.PAGE_PATH}?{list_page.DELIVERED_SEEN_QUERY}", body)
                    self.assertFalse(console.item_news(self.root, list_page.DELIVERED_NEWS_SCOPE, frozenset({key})))
                    continue
                fields = list_page.signed_tag_request(self.root, keeper.id, item.id)
                body = urlencode(dict(keeper=keeper.id, id=item.id, **fields, words=words,
                                      action="tell" if action in ("exception", "no ID") else action,
                                      until="2099-12-02" if action == "park" else "")).encode()
                if action == "no ID":
                    with (patch.object(list_records, "load", side_effect=OSError("The item is unavailable.")),
                          patch.object(send_hold, "result_wait", return_value=0)):
                        status, marker, reply = self.held_http("POST", studio_page.PAGE_PATH, body,
                            headers={"Content-Type": "application/x-www-form-urlencoded"})
                    self.assertEqual((status, marker), (202, "held"), reply)
                    hold = reply["hold"]
                    assert isinstance(hold, str)
                    result = self.server.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS)
                    assert isinstance(result, send_hold.HeldResponse), result
                    self.assertEqual(result.status, 200, result.body)
                    saved = list_records.load(keeper.id, item.id)
                    self.assertEqual([note.words for note in the_list.feedback_requests(saved).values()], [words])
                    self.check_words_message(sent, item, words)
                    continue
                self.repeat_direct_save(studio_page.PAGE_PATH, body, crash=action == "exception",
                                        attempt=uuid4().hex if action == "read" else "")
                saved = list_records.load(keeper.id, item.id)
                if action in ("tell", "exception"):
                    self.assertEqual([note.words for note in the_list.feedback_requests(saved).values()], [words])
                    self.check_words_message(sent, item, words)
                elif action == "edit-title":
                    self.assertEqual(saved.title, "New menu")
                elif action == "edit-description":
                    self.assertEqual(saved.description, "The top row.")
                elif action == "remove":
                    self.assertEqual(saved.state, list_records.ItemState.CLOSED)
                elif action == "add-tag":
                    self.assertEqual(saved.tags, (list_records.Tag(words),))
                elif action == "park":
                    self.assertNotEqual(saved.parked_until, item.parked_until)
                elif action != "read":
                    self.assertNotEqual(saved, item)
        messages = Counter(cast(tuple[str, str, str], call.args) for call in sent.call_args_list)
        self.assertEqual(set(messages.values()), {1}, messages)

    def check_words_message(self, sent: ThreadingMock, item: list_records.ListItem, words: str) -> None:
        """Wait for the message of this save. The server sends it after the reply, so it can come during a later case."""
        message = f"Studio: nate's words for item {item.number}\n{words}"
        sent.wait_until_any_call_with(item.producer, "change_page", message)
        told = [cast(str, call.args[2]) for call in sent.call_args_list]
        self.assertEqual([text for text in told if f"item {item.number}\n" in text], [message])

    def test_queued_read_keeps_its_attempt_until_replay(self) -> None:
        keeper = self.configure_list_keeper()
        self.server.verified_tailscale_address = self.server.bound_address
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\npage_request_timeout_seconds=1\n")
        holds = self.server.send_holds
        attempts = self.server.review_attempts
        whole = conf.ConfigRead.whole

        def unavailable(settings: conf.ConfigRead, key: str) -> int:
            if key == "page_request_timeout_seconds":
                raise conf.Unusable("The page timeout is unavailable.")
            return whole(settings, key)

        for fault in ("none", "receipt", "timeout"):
            with self.subTest(fault=fault):
                item = the_list.add(keeper.id, "Check the menu", owner=keeper.id, source="nate", changes={})
                fields = list_page.signed_tag_request(self.root, keeper.id, item.id)
                body = urlencode(dict(keeper=keeper.id, id=item.id, **fields, action="read", words="", until="")).encode()
                key, attempt = send_hold.new_hold_id(), uuid4().hex
                headers = {send_hold.REQUEST_HEADER: key, review_page.SAVE_ATTEMPT_HEADER: attempt,
                           send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
                with holds.direct(studio_page.PAGE_PATH, {}, body, send_hold.new_hold_id()) as first, ExitStack() as stack:
                    assert isinstance(first, send_hold.DirectSave)
                    first.result = send_hold.HeldResponse(200, "application/json", b"{}")
                    if fault == "receipt":
                        _ = stack.enter_context(patch.object(attempts, "_write", side_effect=OSError("No space.")))
                    if fault == "timeout":
                        _ = stack.enter_context(patch.object(conf.ConfigRead, "whole", unavailable))
                    status, marker, reply = self.held_http("POST", studio_page.PAGE_PATH, body, headers=headers)
                    self.assertEqual((status, marker, reply.get("hold")), (202, "held", key), reply)
                    self.assertIs(attempts.outcome(attempt, self.server.delivery_status), serve.ReviewSaveAttemptState.PENDING)
                    self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{key}")[0], 202)
                result = holds.result(key, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(result, send_hold.HeldResponse), result
                self.assertEqual(result.status, 200, result.body)
                self.assertEqual(attempts.outcome(attempt, self.server.delivery_status), serve.SavedReviewAttempt(True, key))

    def test_queued_card_status_does_not_refuse_replay(self) -> None:
        attempts = self.server.review_attempts
        key, attempt = send_hold.new_hold_id(), uuid4().hex
        attempts.link_direct(attempt, key, first=False)
        self.assertIs(attempts.outcome(attempt, self.server.delivery_status), serve.ReviewSaveAttemptState.PENDING)
        with attempts.processing(attempt, from_hold=True) as admission:
            self.assertIs(admission, serve.ReviewSaveAdmission.ACCEPTED)
            self.assertEqual(attempts.start_save(attempt), key)

    def test_started_save_with_an_absent_hold_does_not_submit_again(self) -> None:
        attempts = self.server.review_attempts
        key, attempt = send_hold.new_hold_id(), uuid4().hex
        attempts.link_direct(attempt, key, first=False)
        self.assertEqual(attempts.start_save(attempt), key)
        submit = Mock()
        self.assertEqual(attempts.hold(attempt, key, submit),
                         {"hold": key, "seconds": 0})
        submit.assert_not_called()

    def test_direct_save_sends_one_reply_when_the_handler_then_fails(self) -> None:
        keeper = self.configure_list_keeper()
        self.server.verified_tailscale_address = self.server.bound_address
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        item = the_list.add(keeper.id, "Check the page", owner=keeper.id, source="nate", changes={})
        fields = list_page.signed_tag_request(self.root, keeper.id, item.id)
        body = urlencode(dict(keeper=keeper.id, id=item.id, **fields, action="add-tag", words="red", until="")).encode()
        post = serve.ReviewLinksHandler.list_post

        def fail_after_reply(handler: serve.ReviewLinksHandler, received: bytes | None = None) -> None:
            post(handler, received)
            raise ValueError("The reply already started.")

        host = f"127.0.0.1:{self.port}"
        request = (f"POST {studio_page.PAGE_PATH} HTTP/1.1\r\nHost: {host}\r\nOrigin: http://{host}\r\n"
                   f"{send_hold.HOLD_HEADER}: 1\r\n{send_hold.REQUEST_HEADER}: {send_hold.new_hold_id()}\r\n"
                   f"Content-Type: application/x-www-form-urlencoded\r\nContent-Length: {len(body)}\r\n\r\n")
        with (patch.object(serve.ReviewLinksHandler, "list_post", fail_after_reply),
              socket.create_connection(("127.0.0.1", self.port), timeout=TEST_HANG_GUARD_SECS) as client,
              client.makefile("rb") as replies):
            client.sendall(request.encode() + body)
            response = replies.read()
        self.assertEqual(response.count(b"HTTP/1."), 1, response)
        self.assertIn(b" 200 ", response.splitlines()[0])
        self.assertEqual(list_records.load(keeper.id, item.id).tags, (list_records.Tag("red"),))

    def answer_list_question(self, keeper: staff.StaffRow, identity: str, words: str, *, minutes_later: int = 0) -> None:
        """Ask a question of nate on the item and save its answer."""
        _ = list_question_delivery.ask_question(
            keeper.id, identity, list_records.PageRequest(uuid4().hex, "question", "Is it ready?"), self.server.delivery_status)
        question = list_records.load(keeper.id, identity).questions[-1]
        with (patch.object(staff, "caller_identity", return_value=keeper.current_session),
              patch.object(the_list, "now", return_value=the_list.now() + timedelta(minutes=minutes_later)), redirect_stdout(StringIO())):
            self.assertEqual(the_list.main(["answer", identity, "--keeper", keeper.id, "--question", question.question_id,
                                            "--text", words]), 0)

    def shown_answer_read(self, keeper: staff.StaffRow, identity: str) -> str:
        """Give the read of the answers that a page shows now, as an action sends it."""
        shown = list_page.signed_tag_request(self.root, keeper.id, identity)
        self.assertTrue(shown["change_read"])
        return "&" + urlencode({"answer_read": urlencode({"keeper": keeper.id, "id": identity, **shown})})

    def undelivered_words(self, action: str) -> tuple[staff.StaffRow, str, str, str]:
        """Save the words of an action whose send fails. Give the path and the form of its Retry."""
        keeper, _unit, item, _ask, go = self.go_fixture()
        offline = OSError("The recipient is offline.")
        if action == "Go":
            body = go + "&" + urlencode({"words": "Merge the changes."})
            code, reply, _ = self.post_go(body, send_error=offline)
            self.assertEqual(code, 200, reply)
            return keeper, item.id, go_ledger.GO_PATH, body + "&delivery-mode=retry"
        fields = {"keeper": keeper.id, "id": item.id, **list_page.signed_tag_request(self.root, keeper.id, item.id),
                  "words": "Check the menu.", "until": ""}
        with (patch.object(change_page, "send_to_staff", side_effect=offline),
              patch.object(change_page, "alert_delivery_failures", return_value=True)):
            code, reply = self.post(studio_page.PAGE_PATH, urlencode({**fields, "action": "tell"}))
            # The server answers before it sends. The send must fail before the patches end.
            self.assertTrue(self.list_posts.wait_until_none_run())
        self.assertEqual(code, 200, reply)
        return keeper, item.id, studio_page.PAGE_PATH, urlencode({**fields, "action": "retry-words"})

    def test_a_retry_of_saved_words_reads_only_the_shown_answer(self) -> None:
        for action, between in (*product(("Tell", "Go"), ("nothing", "owner status", "new answer", "failed read")), ("Go", "lost record")):
            with self.subTest(action=action, between=between):
                keeper, identity, path, retry = self.undelivered_words(action)
                self.answer_list_question(keeper, identity, "The menu is ready.")
                retry += self.shown_answer_read(keeper, identity)
                first = list_records.unread_answer_ids(list_records.load(keeper.id, identity))
                self.assertEqual(len(first), 1)
                if between == "owner status":
                    _ = the_list.update(keeper.id, identity, {"latest_status": "The tests pass."}, source="morty")
                elif between == "new answer":
                    self.answer_list_question(keeper, identity, "The page is ready.", minutes_later=1)
                elif between == "lost record":
                    for record in self.go_ledger_records():
                        record.unlink()
                failure = (patch.object(the_list, "mark_read_after_action", side_effect=OSError("The item is locked."))
                           if between == "failed read" else nullcontext())
                with capture_sender("send_to_staff"), failure, redirect_stderr(StringIO()) as errors:
                    code, reply = self.post(path, retry)
                    self.assertTrue(self.go_posts.wait_until_none_run())
                    self.assertTrue(self.list_posts.wait_until_none_run())
                self.assertEqual(code, 200, reply)
                result = cast(dict[str, object], json.loads(reply))
                saved = list_records.load(keeper.id, identity)
                self.assertEqual([notice.words for notice in the_list.feedback_requests(saved).values()].count("Check the menu."),
                                 int(action == "Tell"))
                self.assertEqual(sum(isinstance(entry.what, list_records.GoGiven) for entry in saved.log), int(action == "Go"))
                unread = list_records.unread_answer_ids(saved)
                if between == "lost record":
                    self.assertEqual(result, {"words_receipt": True, "words_delivery": "lost"})
                    self.assertEqual(unread, first)
                    self.assertEqual(list_page.recover_answer_read(self.root, path, retry.encode(), code, result), {})
                    self.assertEqual(list_records.unread_answer_ids(list_records.load(keeper.id, identity)), first)
                    continue
                if between == "failed read":
                    self.assertEqual(unread, first)
                    self.assertIs(result["answer_unread"], True)
                    self.assertNotIn(b"The item is locked.", reply)
                    self.assertIn("The item is locked.", errors.getvalue())
                    continue
                self.assertIs(result["answer_read"], True)
                self.assertEqual(len(unread), int(between == "new answer"))
                self.assertFalse(unread & first)
                state = list_page.saved_action_state(keeper.id, identity, status=self.server.delivery_status)
                self.assertEqual(state["reply_chip"] == "answered", between == "new answer")

    def recover_saved_action(self, path: str, form: str, attempt: str) -> None:
        """Start the server again after the save of an action and before its read. The recovery completes the read."""
        hold = send_hold.new_hold_id()
        host = f"127.0.0.1:{self.port}"
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": f"http://{host}", "Host": host,
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        with self.server.send_holds.direct(path, headers, form.encode(), hold, token_checked=True) as stored:
            self.assertIsInstance(stored, send_hold.DirectSave)
        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        holds = serve.StudioSendHolds(self.root / send_hold.HOLD_FOLDER,
                                      send_hold.replay_to(self.server.bound_address, self.port))
        self.server.send_holds = holds
        holds.recover()
        result = holds.result(hold, wait=TEST_HANG_GUARD_SECS)
        assert isinstance(result, send_hold.HeldResponse), result
        self.assertEqual(result.status, 200, result.body)
        self.assertIs(cast(dict[str, object], json.loads(result.body))["answer_read"], True)

    def test_a_no_reads_the_shown_answer_after_an_owner_update(self) -> None:
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                keeper, _unit, item, ask, form = self.go_fixture()
                self.answer_list_question(keeper, item.id, "The menu is ready.")
                shown = the_list.unread_update(list_records.load(keeper.id, item.id))
                assert isinstance(shown, list_records.UnreadUpdate)
                form += "&" + urlencode({"seen_update": shown.fingerprint})
                read = self.shown_answer_read(keeper, item.id)
                _ = the_list.update(keeper.id, item.id, {"latest_status": "The tests pass."}, source="morty")
                sent = ThreadingMock(return_value="")
                with patch.object(list_page, "deliver_go_no", sent):
                    if stopped:
                        # The server stops after the save of the No and before its message.
                        _ = list_page.save_go_no(self.root, form)
                        self.assertTrue(list_records.unread_answer_ids(list_records.load(keeper.id, item.id)))
                        self.recover_saved_action(go_ledger.GO_NO_PATH, form + read, uuid4().hex)
                    else:
                        code, reply = self.post(go_ledger.GO_NO_PATH, form + read)
                        self.assertEqual(code, 200, reply)
                        self.assertIs(cast(dict[str, object], json.loads(reply))["answer_read"], True)
                    sent.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
                    sent.assert_called_once()
                saved = list_records.load(keeper.id, item.id)
                self.assertFalse(next(row for row in saved.asks if row.ask_id == ask.ask_id).is_open)
                self.assertFalse(list_records.unread_answer_ids(saved))
                self.assertIsInstance(saved.unread_since, datetime, "The owner update stays unread.")
                self.assertNotEqual(list_page.saved_action_state(keeper.id, item.id)["reply_chip"], "answered")

    def saved_record(self, keeper: staff.StaffRow, identity: str) -> dict[str, object]:
        """Give the whole record file of an item: its header, its text and each log line.

        The fields below hold an identity, a request id or a time, which differ between two items.
        Each identity becomes its order of appearance and each time becomes <time>. An empty value stays."""
        identities = {"id", "number", "question_id", "request", "go_id", "first", "reply_to", "local_question", "source_slot",
                      "intent", "source_key", "exchange_id", "read_update"}
        times = {"opened", "updated", "closed", "unread_since", "time", "through", "asked_at", "answered_at"}
        labels: dict[object, str] = {}

        def compared(value: object, name: str = "") -> object:
            if isinstance(value, dict):
                return {key: compared(part, key) for key, part in cast(dict[str, object], value).items()}
            if isinstance(value, list):
                return [compared(part, name) for part in cast(list[object], value)]
            if name in identities and value:
                return labels.setdefault(value, f"<identity {len(labels) + 1}>")
            if not isinstance(value, str):
                return value
            if name in times and value[:1].isdigit():
                return "<time>"
            # A sentence can name the item.
            return re.sub(rf"\b{identity}\b", "<item>", value)

        fields, body = list_records.item_store(keeper.id).read(identity)
        text, _, log = body.partition(record_store.section("Log"))
        return {"header": {key: compared(cast(object, json.loads(value)) if value[:1] in ("[", "{") else value, key)
                           for key, value in fields.items()},
                "text": compared(text),
                "log": [compared(cast(object, json.loads(line.removeprefix("- ")))) for line in log.splitlines()]}

    def test_a_go_or_no_with_the_read_saves_the_record_of_the_press_and_mark_read(self) -> None:
        self.maxDiff: int | None = None
        presses = ((go_ledger.GO_NO_PATH, "deliver_go_no", ""), (go_ledger.GO_PATH, "deliver_go", change_page.DeliveryConfirmed()))
        # The Go box also sends the update that it showed. The signed read alone shows which of the two makes a difference.
        for (path, sender, delivered), shows_update in product(presses, (False, True)):
            records: list[dict[str, object]] = []
            for reads_with_press in (True, False):
                keeper, _unit, item, _ask, form = self.go_fixture()
                self.answer_list_question(keeper, item.id, "The menu is ready.")
                shown = the_list.unread_update(list_records.load(keeper.id, item.id))
                assert isinstance(shown, list_records.UnreadUpdate)
                if reads_with_press:
                    form += self.shown_answer_read(keeper, item.id)
                    if shows_update:
                        form += "&" + urlencode({"seen_update": shown.fingerprint})
                sent = ThreadingMock(return_value=delivered)
                with patch.object(list_page, sender, sent), capture_sender("send_to_staff"):
                    code, reply = self.post(path, form)
                    self.assertEqual(code, 200, reply)
                    sent.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
                    if not reads_with_press:
                        self.assertTrue(list_records.unread_answer_ids(list_records.load(keeper.id, item.id)))
                        code, reply = self.post(studio_page.PAGE_PATH, urlencode({
                            "keeper": keeper.id, "id": item.id, "words": "", "until": "", "action": "read",
                            **list_page.signed_tag_request(self.root, keeper.id, item.id)}))
                        self.assertEqual(code, 200, reply)
                self.assertFalse(list_records.unread_answer_ids(list_records.load(keeper.id, item.id)))
                records.append(self.saved_record(keeper, item.id))
            with self.subTest(press=path, shows_update=shows_update):
                pressed, marked = records
                header = cast(dict[str, object], marked["header"])
                conversation = cast(dict[str, object], header["conversation"])
                *before, receipt, marks, read = cast(list[dict[str, object]], marked["log"])
                self.assertEqual((conversation["turn"], header["unread_since"]), ("closed", ""))
                # Only Mark read is a page action of its own, so only it saves a receipt.
                self.assertEqual(receipt, {"time": "<time>", "source": list_records.PAGE_SOURCE, "receipt": {
                    "request": "<identity 10>", "action": "read", "words": "", "form_words": ""}})
                # Only Mark read ends the turn of nate. A read with another action never moves it.
                expected = {**header, "conversation": {**conversation, "turn": "nate"}}
                if shows_update:
                    # The save of the press reads the whole update as nate, before the notice, so it needs no shown time.
                    at = len(before) - (2 if path == go_ledger.GO_NO_PATH else 1)
                    whole_read = {key: value for key, value in read.items() if key != "through"}
                    log = [*before[:at], {**marks, "source": "nate"}, before[at], whole_read, *before[at + 1:]]
                else:
                    # The page did not show the change that the press saves, so the item keeps an unread time.
                    expected["unread_since"] = "<time>"
                    log = [*before, marks, read]
                self.assertEqual(pressed, {**marked, "header": expected, "log": log})

    def test_a_server_stop_before_the_read_completes_it_without_a_second_save(self) -> None:
        for action in ("card", "tell", "retry-words"):
            with self.subTest(action=action), capture_sender("send_to_staff") as sent:
                path, attempt = studio_page.PAGE_PATH, uuid4().hex
                if action == "card":
                    case, key, row = self.filed_studio_team_question()
                    member = staff.snapshot().by_id(row.keeper)
                    assert member is not None
                    keeper, identity, path = member, row.item.id, list_page.STUDIO_CARD_PATH
                    data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
                    shown = re.search(rb'name="revision" value="([^"]+)"', data)
                    assert shown is not None
                    form = case.body(key, "question", "Check the menu.") + "&" + urlencode({"revision": shown[1].decode()})
                    with patch.object(change_page, "send_question", return_value=question_outcome()):
                        code, reply = self.post(path, form, headers={send_hold.REPLAY_HEADER: "1", review_page.SAVE_ATTEMPT_HEADER: attempt})
                    self.assertEqual(code, 200, reply)
                    self.answer_list_question(keeper, identity, "The menu is ready.")
                    form += self.shown_answer_read(keeper, identity)
                elif action == "tell":
                    keeper, _unit, item, _ask, _go = self.go_fixture()
                    identity = item.id
                    self.answer_list_question(keeper, identity, "The menu is ready.")
                    form = urlencode({"keeper": keeper.id, "id": identity, "words": "Check the menu.", "until": "", "action": action,
                                      **list_page.signed_tag_request(self.root, keeper.id, identity)})
                    # The server stops after the save of the Tell and its send.
                    with patch.object(the_list, "mark_read_after_action", side_effect=OSError("The server stops.")):
                        list_page.deliver(list_page.submit(self.root, form, self.server.delivery_status))
                else:
                    keeper, identity, path, form = self.undelivered_words("Tell")
                    code, reply = self.post(path, form)
                    self.assertTrue(self.list_posts.wait_until_none_run())
                    self.assertEqual(code, 200, reply)
                    self.answer_list_question(keeper, identity, "The menu is ready.")
                    form += self.shown_answer_read(keeper, identity)
                self.assertTrue(list_records.unread_answer_ids(list_records.load(keeper.id, identity)))
                sends = sent.call_count
                self.recover_saved_action(path, form, attempt)
                self.assertTrue(self.list_posts.wait_until_none_run())
                saved = list_records.load(keeper.id, identity)
                self.assertFalse(list_records.unread_answer_ids(saved))
                words = ([question.words for question in saved.questions] if action == "card" else
                         [notice.words for notice in the_list.feedback_requests(saved).values()])
                self.assertEqual(words.count("Check the menu."), 1)
                self.assertEqual(sent.call_count, sends)

    def test_an_item_open_does_not_read_the_waiting_presses(self) -> None:
        keeper, _unit, item, _ask, _go = self.go_fixture()
        with patch("scripts.review_links.waiting_presses.read") as read:
            _ = self.studio_detail(keeper.id, item)
        read.assert_not_called()

    def test_direct_go_retries_with_the_same_words(self) -> None:
        keeper, unit, item, ask, body = self.go_fixture()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=1\n")
        words = "Merge the changes."
        with capture_sender("send_to_staff") as sent:
            self.repeat_direct_save(go_ledger.GO_PATH, (body + "&" + urlencode({"words": words})).encode())
            for recipient in (unit.id, keeper.id):
                sent.wait_until_any_call_with(recipient, ANY, ANY)
            # The server answers before it sends the Go messages.
            self.assertTrue(self.go_posts.wait_until_none_run())
        saved = list_records.load(keeper.id, item.id)
        go_id = next(row.go_id for row in saved.asks if row.ask_id == ask.ask_id)
        self.assertEqual([path.stem for path in self.go_ledger_records()], [go_id])
        self.assertEqual(go_ledger.read(self.root, go_id).get("feedback"), words)
        self.assertCountEqual([call.args[0] for call in sent.call_args_list], [unit.id, keeper.id])
        for call in sent.call_args_list:
            self.assertEqual(cast(str, call.args[2]).count(words), 1)

    def open_save_form(self, item: list_records.ListItem) -> Callable[[str], object]:
        browser = shared_chrome(self)
        browser.navigate(f"http://127.0.0.1:{self.port}{studio_page.PAGE_PATH}")

        def evaluate(expression: str) -> object:
            answer = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                                          "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", answer, answer)
            return cast(dict[str, object], answer["result"]).get("value")

        _ = evaluate("""
window.pressAction=(action)=>{
 const form=recordDetails(titleRow())?.querySelector('[data-feedback-form]');
 const button=form?.querySelector('[value="'+action+'"]');
 if(!button || !button.getClientRects().length) return;
 form.elements.words.value='Check the page.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 button.click();
};
window.watchPost=send=>new Promise((resolve,reject)=>{
 const post=window.fetch;
 window.fetch=async(url,options)=>{
  const response=await post(url,options);
  if(options?.method==='POST'){
   window.fetch=post;
   resolve([response.status,response.headers.get('X-Send-Hold')]);
  }
  return response;
 };
 send();
 setTimeout(()=>reject(Error('The save did not reply.')),8000);
});
window.titleRow=()=>document.querySelector('[data-list-item][data-number="NUMBER"]');
window.titleWait=ready=>new Promise((resolve,reject)=>{
 const observer=new MutationObserver(read);
 function read(){if(ready()){observer.disconnect();clearTimeout(timer);resolve(true);}}
 const timer=setTimeout(()=>{observer.disconnect();reject(Error('The title did not update.'));},8000);
 observer.observe(document.body,{childList:true,subtree:true,attributes:true});
 read();
});
titleRow().querySelector('.list-toggle').click();
titleWait(()=>recordDetails(titleRow())?.querySelector('[data-feedback-form]'))
""".replace("NUMBER", str(item.number)))
        return evaluate

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for Studio.")
    def test_browser_waits_for_direct_saves(self) -> None:
        keeper = self.configure_list_keeper()
        self.server.verified_tailscale_address = self.server.bound_address
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=1\n")
        item = the_list.add(keeper.id, "Read the page", owner=keeper.id, source="nate",
                            changes={"state": list_records.ItemState.WORKING})
        evaluate = self.open_save_form(item)
        _ = evaluate("""
window.failures=new Set();
window.changes=new MutationObserver(()=>{
 for(const line of document.body.innerText.split('\\n')) if(/not saved|not sent/i.test(line)) failures.add(line.trim());
});
window.waitingText=()=>recordDetails(titleRow())?.querySelector('[data-saved-text]')?.textContent;
changes.observe(document.body,{childList:true,subtree:true,characterData:true});
""")
        with capture_sender("send_to_staff") as sent, patch.object(send_hold, "result_wait", return_value=0.1):
            with patch.object(list_records, "load", side_effect=OSError("The item is unavailable.")):
                self.assertEqual(evaluate("watchPost(()=>pressAction('tell'))"), [202, "held"])
                self.assertTrue(evaluate("""
recordDetails(titleRow()).querySelector('[data-feedback-form] [value="tell"]').disabled
"""))
                waiting = ("Your words are not saved yet, because of a fault in the Studio. "
                           + "They stay here until they are saved. You do nothing.")
                self.assertTrue(evaluate(f"titleWait(()=>waitingText()==={json.dumps(waiting)})"))
            # The page shows no refusal, and the waiting text goes away after the save.
            self.assertEqual(evaluate("""
titleWait(()=>recordDetails(titleRow())?.textContent.includes('Check the page.') &&
 !/not saved|not sent/i.test(document.body.innerText)).then(()=>{
 changes.disconnect();
 return [...failures];
})
"""), [waiting])
            sent.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
            sent.assert_called_once()
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual([note.words for note in the_list.feedback_requests(saved).values()], ["Check the page."])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for Studio.")
    def test_browser_shows_direct_save_refusals(self) -> None:
        keeper = self.configure_list_keeper()
        self.server.verified_tailscale_address = self.server.bound_address
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        for action, status, reason in (("tell", 400, "No words."), ("top", 409, "The priority request did not save.")):
            with self.subTest(action=action):
                item = the_list.add(keeper.id, "Read the page", owner=keeper.id, source="nate",
                                    changes={"state": list_records.ItemState.WORKING})
                evaluate = self.open_save_form(item)
                with patch.object(list_page, "save_action", side_effect=ValueError("No words.") if status == 400 else None,
                                  return_value=(list_page.RefusedPriorityWords.NOT_SAVED, None)):
                    self.assertEqual(evaluate(f"watchPost(()=>pressAction('{action}')).then(reply=>reply[0])"), status)
                    self.assertTrue(evaluate("titleWait(()=>document.body.innerText.includes('" + reason + "'))"))
                self.assertEqual(list_records.load(keeper.id, item.id), item)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for Studio.")
    def test_browser_follows_tag_and_delivered_holds(self) -> None:
        keeper = self.configure_list_keeper()
        self.server.verified_tailscale_address = self.server.bound_address
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=1\n")
        item = the_list.add(keeper.id, "Read the page", owner=keeper.id, source="nate",
                            changes={"state": list_records.ItemState.WORKING})
        _ = list_page.delivered_seen(self.root)
        delivery = the_list.add(keeper.id, "Review the menu", owner=keeper.id, source="nate", changes={})
        delivery = the_list.update(keeper.id, delivery.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
        evaluate = self.open_save_form(item)
        _ = evaluate("""
window.tagPending=()=>titleRow().querySelector('[data-open-tag-editor] [data-tag-pending]:not([hidden])');
window.deliveryMark=()=>document.querySelector('#filter-show-delivered .new-mark');
""")
        with patch.object(send_hold, "result_wait", return_value=0.1):
            with patch.object(list_records, "load", side_effect=OSError("The item is unavailable.")):
                self.assertEqual(evaluate("""
watchPost(()=>{
 const input=titleRow().querySelector('[data-open-tag-editor] input');
 input.focus();
 input.value='red';
 input.dispatchEvent(new Event('input',{bubbles:true}));
 input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
})
"""), [202, "held"])
                self.assertTrue(evaluate("!!tagPending()"))
            self.assertEqual(evaluate("""
titleWait(()=>!tagPending()).then(()=>[titleRow().dataset.tags,
 !!titleRow().querySelector('[data-tag-error]:not([hidden])')])
"""), ['["red"]', False])
            self.assertTrue(evaluate("!!deliveryMark()"))
            with patch.object(the_list, "display_list_records", side_effect=OSError("The List is unavailable.")):
                self.assertEqual(evaluate("""
window.deliveryResult=new Promise((resolve,reject)=>{
 const fetchPage=window.fetch;
 window.fetch=async(url,options)=>{
  const response=await fetchPage(url,options);
  if(String(url).includes('/send-hold/') && response.status!==202){
   window.fetch=fetchPage;
   resolve(response.status);
  }
  return response;
 };
 setTimeout(()=>reject(Error('The page did not read the delivery result.')),8000);
});
watchPost(()=>document.querySelector('#filter-show-delivered').click())
"""), [202, "held"])
            self.assertEqual(evaluate("deliveryResult"), 200)
            self.assertTrue(evaluate("""
titleWait(()=>!deliveryMark() && document.querySelector('#delivered-seen-failure').hidden)
"""))
        assert isinstance(delivery.state_entered, datetime)
        key = f"{keeper.id}/{delivery.id}/{delivery.state_entered.isoformat()}"
        self.assertFalse(console.item_news(self.root, list_page.DELIVERED_NEWS_SCOPE, frozenset({key})))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for Studio.")
    def test_browser_saves_title_after_a_failed_secret_read(self) -> None:
        keeper = self.configure_list_keeper()
        self.server.verified_tailscale_address = self.server.bound_address
        item = the_list.add(keeper.id, "Read the page", owner=keeper.id, source="nate",
                            changes={"state": list_records.ItemState.WORKING})
        evaluate = self.open_save_form(item)
        with self.unavailable_signature() as resume:
            self.assertEqual(evaluate("""
new Promise((resolve,reject)=>{
 titleRow().querySelector('[data-edit-title]').click();
 const editor=titleRow().querySelector('[data-title-editor]');
 editor.elements.title.value='Read the menu';
 window.titleRefused=false;
 window.titleChanges=new MutationObserver(()=>{if(document.body.innerText.includes('Not saved')) titleRefused=true;});
 titleChanges.observe(document.body,{childList:true,subtree:true,characterData:true});
 const post=window.fetch;
 window.fetch=async(url,options)=>{
  const response=await post(url,options);
  if(new URLSearchParams(options?.body).get('action')==='edit-title'){
   window.fetch=post;
   resolve([response.status,response.headers.get('X-Send-Hold')]);
  }
  return response;
 };
 editor.requestSubmit();
 setTimeout(()=>reject(Error('The title save did not reply.')),8000);
})
"""), [202, "held"])
            resume.set()
        self.assertEqual(evaluate("""
titleWait(()=>document.querySelector('[aria-label="Undo title change"]')).then(()=>{
 titleChanges.disconnect();
 return [titleRow().querySelector('[data-label="Item"] strong').textContent,titleRefused];
})
"""), ["Read the menu", False])
        self.assertEqual(list_records.load(keeper.id, item.id).title, "Read the menu")

    def test_invalid_removal_words_survive_until_release(self) -> None:
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "Remove a link", owner=keeper.id, source="nate", changes={})
        self.server.verified_tailscale_address = self.server.bound_address
        for action, mark in (("sequence-unlink", "1"), ("delete-picture", list_page.PICTURE_DELETE_HOLD)):
            with self.subTest(action=action):
                request = uuid4().hex
                token = list_page.request_token(self.root, keeper.id, item.id, request)
                data = urlencode({"keeper": keeper.id, "id": item.id, "request": request, "token": token,
                                  "action": action, "words": "Invalid removal words", "until": ""}).encode()
                status, _, held = self.held_http("POST", studio_page.PAGE_PATH, data, headers={
                    send_hold.HOLD_HEADER: mark, "Content-Type": "application/x-www-form-urlencoded"})
                self.assertEqual(status, 202, held)
                hold = cast(str, held["hold"])
                path = self.server.store_folder / send_hold.HOLD_FOLDER / f"{hold}.json"
                pending = cast(send_hold.PendingFile, json.loads(path.read_text()))
                self.assertEqual(base64.b64decode(pending["body"]), data)
                self.assertTrue(self.server.send_holds.send_now(hold))
                status, _, reply = self.held_result(f"{send_hold.HOLD_PATH}/{hold}")
                self.assertEqual(status, 400, reply)

    def test_direct_not_fixed_keeps_both_action_ids(self) -> None:
        _, fields, first = self.held_repair()
        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        headers = {send_hold.REQUEST_HEADER: first, "Content-Type": "application/x-www-form-urlencoded"}
        body = urlencode({**fields, "words": "The second choice is missing."}).encode()
        status, _, held = self.held_http("POST", studio_page.PAGE_PATH, body, headers=headers)
        self.assertEqual(status, 202, held)
        second = cast(str, held["hold"])
        self.assertNotEqual(first, second)
        path = self.server.store_folder / send_hold.HOLD_FOLDER / f"{second}.json"
        saved = cast(send_hold.PendingFile, json.loads(path.read_text()))
        changed = parse_qs(base64.b64decode(saved["body"]).decode())
        self.assertNotEqual(changed["request"], [fields["request"]])
        self.assertEqual(changed["words"], ["The second choice is missing."])
        self.assertEqual(self.held_http("POST", studio_page.PAGE_PATH, body, headers=headers)[2]["hold"], second)

    def test_a_list_stop_keeps_the_go_for_the_next_check(self) -> None:
        _, unit, _, _, body = self.go_fixture()
        self.assertEqual(self.post_go(body)[0], 200)
        entry, = self.go_ledger_records()
        path = f"{go_ledger.GO_CHECK_PATH}?id={entry.stem}&caller={unit.id}"
        with self.list_stop():
            reply = self.request(path)
            self.assertEqual((reply.status, json.loads(reply.body)), (
                503, {"ok": False, "text": "The List is stopped. Run the same command again after the release."}))
            self.assertFalse(go_ledger.read(self.root, entry.stem)["used"])
        self.assertEqual(self.request(path).status, 200)
        self.assertTrue(go_ledger.read(self.root, entry.stem)["used"])

    def test_the_list_stop_fixture_waits_for_an_operation_in_flight(self) -> None:
        started, seen = threading.Event(), threading.Event()
        holders = admission.holders

        def work() -> None:
            with admission.operation():
                started.set()
                _ = seen.wait(TEST_HANG_GUARD_SECS)

        def read_holders(root: Path) -> tuple[int, ...]:
            found = holders(root)
            seen.set()
            return found

        thread = threading.Thread(target=work)
        thread.start()
        self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
        with patch.object(admission, "holders", side_effect=read_holders), self.list_stop():
            self.assertEqual(self.request(f"{go_ledger.GO_CHECK_PATH}?id=none&caller=none").status, 503)
        thread.join(TEST_HANG_GUARD_SECS)

    def test_a_list_stop_defers_review_moves_until_before_delivery_recovery(self) -> None:
        order: list[str] = []
        delivery = threading.Event()
        moves = tidy_wrapped.recover_review_moves

        def recover_moves(root: Path) -> None:
            moves(root)
            order.append("moves")

        def recover_delivery(*_args: object, **_kwargs: object) -> None:
            order.append("delivery")
            delivery.set()

        with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}),
              patch.object(tidy_wrapped, "recover_review_moves", recover_moves),
              patch.object(change_page, "recover_pending", recover_delivery), ExitStack() as servers):
            with self.list_stop():
                _ = servers.enter_context(ReviewLinksTestServer(("127.0.0.1", 0), self.root))
                self.assertEqual(order, [])
            self.assertTrue(delivery.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(order, ["moves", "delivery"])

    def test_a_held_tag_edit_shows_only_the_server_reason(self) -> None:
        probe = """<template id="list-value-picker"></template><script>
const submit=fetch.bind(window);
const heldFetch=(url,options)=>window.fetch(url,options);
heldFetch.newId=()=>'a'.repeat(24);
const activeListCard=()=>null,tableView={preserveRecordRowTop:draw=>draw(),apply(){},clearSavedPressNotice(){},showHiddenActionResults(){}};
window.onerror=message=>submit('/results',{method:'POST',body:JSON.stringify([message])});
</script><script>
const content=document, rowIn=()=>null, recordDetails=()=>null, listRequestSignal=()=>undefined;
const listRequestSeconds=()=>1;
""" + list_page.TAG_SCRIPT + """
const key='keeper/L1', edit={action:'add-tag',words:'red'};
tagRequests.set(key,{request:'request',token:'token'});
tagSaves.set(key,{edits:[edit],latest:edit});
window.fetch=async ()=>Response.json({hold:'a'.repeat(24),reason:REASON},{status:202});
(async()=>{
 await saveListTag(key,edit,{},false);
 const reason=tagErrors.get(key).message;
 tagErrors.clear();
 let reads=0;
 window.fetch=async(url,options)=>{
  if(options.method==='POST') return Response.json({state:'saved',answer:'',delivery_pending:false,detail_unavailable:true});
  if(new URL(url,location.href).searchParams.get('item-state')==='L1') reads++;
  return Response.json({tags:['red']});
 };
 const saved=await saveListTag(key,edit,{},false);
 await submit('/results',{method:'POST',body:JSON.stringify([reason,saved,reads,tagErrors.has(key)])});
})().catch(error=>submit('/results',{method:'POST',body:JSON.stringify([String(error)])}));
</script>"""
        self.assertEqual(firefox_probe_results(probe.replace("REASON", json.dumps(serve.LIST_STOP_WAIT)).encode()),
                         [[serve.LIST_STOP_WAIT, True, 1, False]])

    def test_an_older_tag_edit_that_fails_late_changes_nothing_after_a_newer_edit_is_saved(self) -> None:
        probe = """<template id="list-value-picker"></template><script>
const submit=fetch.bind(window);
const heldFetch=(url,options)=>window.fetch(url,options);
const row=document.createElement('div');
let drawing=false;
const activeListCard=()=>null,tableView={preserveRecordRowTop:draw=>{drawing=true;draw();drawing=false;},
 apply(){},clearSavedPressNotice(){},showHiddenActionResults(){}};
window.onerror=message=>submit('/results',{method:'POST',body:JSON.stringify([message])});
</script><script>
const content=document, rowIn=()=>drawing ? row : null, recordDetails=()=>null, listRequestSignal=()=>undefined;
const listRequestSeconds=()=>1, startListSave=()=>{saving++;}, refreshAfterListSave=()=>{};
let saving=0;
const readAnswer=()=>({repeat(){},undo(){},end(){}});
""" + list_page.TAG_SCRIPT + """
const key='keeper/L1', replies={red:Promise.withResolvers(),blue:Promise.withResolvers(),read:Promise.withResolvers()};
const reading=Promise.withResolvers();
tagRequests.set(key,{request:'request',token:'token'});
let signings=0;
window.fetch=(url,options)=>{
 if(options.method==='POST') return replies[options.body.get('words')].promise;
 if(String(url).includes('?tag-fields=')){signings++;return Promise.resolve(Response.json({request:'request',token:'token'}));}
 reading.resolve();
 return replies.read.promise;
};
(async()=>{
 const older=queueTagSave(key,'add-tag','red'), newer=queueTagSave(key,'add-tag','blue');
 replies.red.resolve(Response.json({reason:'The red tag is refused.'},{status:409}));
 await reading.promise;
 replies.blue.resolve(Response.json({tags:['blue']}));
 const saved=await newer;
 replies.read.resolve(Response.json({tags:[]}));
 await older;
 const late=[tagErrors.get(key)?.message ?? '',row.dataset.tags];
 replies.red=Promise.withResolvers();
 replies.red.resolve(Response.json({reason:'The red tag is refused.'},{status:409}));
 replies.read=Promise.withResolvers();
 replies.read.resolve(Response.json({tags:['blue']}));
 await queueTagSave(key,'add-tag','red');
 const refused=tagErrors.get(key)?.message ?? '';
 for(const tag of ['red','blue']) replies[tag]=Promise.withResolvers();
 const slow=queueTagSave(key,'add-tag','red'), quick=queueTagSave(key,'add-tag','blue');
 replies.blue.resolve(Response.json({tags:['blue']}));
 await quick;
 replies.red.resolve(Response.json({tags:['blue','red']}));
 await slow;
 await submit('/results',{method:'POST',body:JSON.stringify([saved,...late,refused,row.dataset.tags,saving,tagSaves.size,signings])});
})().catch(error=>submit('/results',{method:'POST',body:JSON.stringify([String(error)])}));
</script>"""
        self.assertEqual(firefox_probe_results(probe.encode()),
                         [[True, "", '["blue"]', "The red tag is refused.", '["blue","red"]', 0, 0, 2]])

    def test_a_list_stop_accepts_a_new_token_for_the_same_draft_once(self) -> None:
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.check_draft_token(legacy)

    def check_draft_token(self, legacy: bool) -> None:
        case, recipient, body = self.held_new_item()
        self.server.verified_tailscale_address = "127.0.0.1"
        _ = write_config_fixture(conf.path("review_links"), "page_request_timeout_seconds=1\n")
        # The worker rebuilds the snapshot that a List stop makes unavailable.
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=True)
        self.addCleanup(cache.close)
        headers = {send_hold.REQUEST_HEADER: send_hold.new_hold_id()}
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_message") as send):
            with self.list_stop():
                if legacy:
                    # Main stores the complete body before the browser loses its reply.
                    host = f"127.0.0.1:{self.port}"
                    saved_headers = {"Host": host, "Origin": f"http://{host}", "Content-Type": "application/json"}
                    old = self.server.send_holds.hold(
                        review_page.NEW_ITEM_PATH, saved_headers, body, 0,
                        request_id=headers[send_hold.REQUEST_HEADER], token_checked=True)
                    self.assertEqual(old["hold"], headers[send_hold.REQUEST_HEADER])
                status, _, first = self.held_http("POST", review_page.NEW_ITEM_PATH, body, headers=headers)
                self.assertEqual(status, 202, first)
                self.assertEqual(first["hold"], headers[send_hold.REQUEST_HEADER])
                _ = self.enterContext(patch.object(self.server, "new_item_token", secrets.token_urlsafe(32)))
                for path in serve.NEW_ITEM_PATHS:
                    self.assertEqual(self.held_http("POST", path, body)[::2], (
                        403, {"code": "stale_token", "error": serve.STALE_NEW_ITEM_TOKEN}))
                fresh = json.dumps({**json.loads(body), "token": self.server.new_item_token}).encode()
                status, _, second = self.held_http("POST", review_page.NEW_ITEM_PATH, fresh, headers=headers)
                self.assertEqual(status, 202, second)
                self.assertEqual(first["hold"], second["hold"])
                self.assertEqual(investigation.records(recipient.id), [])
            for held in (first, second):
                result = self.server.send_holds.result(str(held["hold"]), wait=TEST_HANG_GUARD_SECS)
                assert isinstance(result, send_hold.HeldResponse)
                self.assertEqual(result.status, 200, result.body)
            self.finish_new_item_posts()
            status, _, repeated = self.held_http("POST", review_page.NEW_ITEM_PATH, fresh, headers=headers)
            self.assertEqual(status, 200, repeated)
            self.assertEqual(len(investigation.records(recipient.id)), 1)
            send.assert_called_once()

    def test_a_direct_save_in_a_list_stop_applies_one_time_after_a_restart(self) -> None:
        self.server.verified_tailscale_address = "127.0.0.1"
        _ = write_config_fixture(conf.path("review_links"), "page_request_timeout_seconds=1\n")
        path = f"{studio_page.PAGE_PATH}?{list_page.DELIVERED_SEEN_QUERY}"
        keeper, item = self.list_keeper_item("Current Studio delivery")
        with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((keeper,))):
            item = the_list.update(keeper.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
        delivered = item.state_entered
        assert isinstance(delivered, datetime)
        key = f"{keeper.id}/{item.id}/{delivered.isoformat()}"
        keys = frozenset({key})

        def body(token: str) -> bytes:
            return json.dumps({"token": token, "keys": [key]}).encode()

        with patch.object(list_page, "mark_delivered_seen", wraps=list_page.mark_delivered_seen) as save:
            with self.list_stop():
                self.assertEqual(self.held_http("POST", path, body("wrong"))[0], 403)
                status, marker, fields = self.held_http("POST", path, body(self.server.new_item_token))
                self.assertEqual((status, marker, fields["reason"]), (202, "held", serve.LIST_STOP_WAIT))
                self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
                save.assert_not_called()
                # A server that starts in the stop has another token.
                restarted = serve.StudioSendHolds(self.server.root / send_hold.HOLD_FOLDER,
                                                  send_hold.replay_to(self.server.bound_address, self.port))
                _ = self.enterContext(patch.object(self.server, "send_holds", restarted))
                _ = self.enterContext(patch.object(self.server, "new_item_token", "a later token"))
                restarted.recover()
                self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{fields['hold']}")[0], 202)
                self.assertEqual(console.item_news(self.root, list_page.DELIVERED_NEWS_SCOPE, keys), keys)
            _ = restarted.result(cast(str, fields["hold"]), wait=TEST_HANG_GUARD_SECS)
            self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{fields['hold']}")[::2], (200, {}))
            save.assert_called_once()
        self.assertEqual(console.item_news(self.root, list_page.DELIVERED_NEWS_SCOPE, keys), frozenset())

    def test_live_server_protects_drafts_during_the_first_index_repair(self) -> None:
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "A List item", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        class HeldRepairServer(ReviewLinksTestServer):
            @override
            def publish_list_projections(self) -> bool:
                started.set()
                if not release.wait(TEST_HANG_GUARD_SECS):
                    return False
                ready = super().publish_list_projections()
                finished.set()
                return ready

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              HeldRepairServer(("127.0.0.1", 0), self.root, initialize_review=False) as server,
              patch.object(self, "port", server.server_port)):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                headers = {"Accept": "*/*"}
                early = self.request(serve.LEGACY_DELIVERED_PATH, headers=headers)
                self.assertEqual(early.status, 200)
                self.assertFalse(server.delivered_draft_keys.ready)
                self.assertNotIn(b"data-script-version", early.body)
                release.set()
                self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
                ready = self.request(serve.LEGACY_DELIVERED_PATH, headers=headers)
                self.assertIn(f'data-delivered-key="{keeper.id}/{item.id}"'.encode(), ready.body)
                self.assertIn(b"data-script-version", ready.body)
            finally:
                release.set()
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)

    def test_legacy_delivered_refresh_keeps_published_keys_until_repair(self) -> None:
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "A List item", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = self.server.publish_list_projections()
        headers = {"Accept": "*/*"}
        place = serve.LEGACY_DELIVERED_PATH
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            with patch.object(record_store, "state_root", return_value=self.root / "missing-list"):
                missing = self.request(place, headers=headers)
            refresh = self.request(place, headers=headers)
            navigation = self.request(place, headers={**headers, "Sec-Fetch-Mode": "navigate"})
        key = f'data-delivered-key="{keeper.id}/{item.id}"'.encode()
        self.assertEqual(missing.status, 200)
        self.assertIn(key, missing.body)
        self.assertNotIn(b"data-script-version", missing.body)
        self.assertEqual(refresh.status, 200)
        self.assertIn(key, refresh.body)
        self.assertIn(b"data-script-version", refresh.body)
        self.assertEqual(navigation.status, 303)
        self.assertEqual(navigation.headers["location"], serve.STUDIO_DELIVERED_PLACE)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for Studio.")
    def test_legacy_delivered_links_open_the_studio_filter_and_item(self) -> None:
        _ = self.check_console_browser(console_probe(br"""
 const delivered=page=>page?.querySelector(
  '[data-filter-row="show"] [data-filter-value="delivered"][aria-pressed="true"]');
 const openFrame=place=>{
  const frame=document.createElement('iframe');
  frame.src=place;
  document.body.append(frame);
  return frame;
 };
 const reviewPlace='/console/review.html#type=change';
 const saved=new URLSearchParams({page:'delivered','at.review':reviewPlace,'at.studio':'/console/studio.html?show=parked',
  'at.delivered':'/console/delivered.html'});
 const shell=openFrame('/console/?'+saved);
 const studio=()=>shell.contentDocument?.querySelector('iframe[data-console-page="studio"]');
 await until(()=>delivered(studio()?.contentDocument),'The legacy console URL did not select Delivered in Studio.');
 const redirected=new URL(shell.contentWindow.location.href).searchParams;
 check(redirected.get('page')==='studio' && redirected.get('at.review')===reviewPlace,
  'The redirect did not preserve the saved Review location.');
 check(!redirected.has('at.delivered'),'The redirect kept the old Delivered location.');
 check(!shell.contentDocument.querySelector('[data-page="delivered"]'),'The console still has a Delivered page.');
 shell.remove();
 const page=openFrame('/console/delivered.html');
 const item=frame=>frame.contentDocument?.querySelector('[data-list-item][data-number="504"]');
 await until(()=>delivered(page.contentDocument) && item(page),'The old Delivered page did not open its Studio filter.');
 const key=item(page).dataset.key;
 check(!item(page).hidden && item(page).dataset.state==='Delivered','The fixture item is not visible in Delivered.');
 page.remove();
 const linked=openFrame('/console/delivered-item/'+encodeURIComponent(key));
 await until(()=>delivered(linked.contentDocument) && item(linked) && !item(linked).hidden &&
  linked.contentWindow.recordIsOpen?.(item(linked)), 'The old item URL did not open the fixture item in Delivered.');
 linked.remove();
 const oldPage=openFrame('/console-browser-old-delivered');
 const itemFrame=()=>oldPage.contentDocument?.querySelector('.delivered-item');
 await until(()=>itemFrame()?.contentDocument?.listItemHasWork,'The refresh script did not load.');
 const old=oldPage.contentWindow;
 const card=itemFrame();
 card.dataset.itemKey=key;
 const words=card.contentDocument.querySelector('textarea');
 words.value='An unsaved draft.';
 words.dispatchEvent(new card.contentWindow.Event('input',{bubbles:true}));
 check(card.contentDocument.listItemHasWork(),'The item frame did not hold the draft.');
 old.history.replaceState(null,'','/console/delivered.html');
 const response=await old.fetch(old.location.pathname,{cache:'no-store'});
 const markup=await response.text();
 const update=new old.DOMParser().parseFromString(markup,'text/html');
 const form=update.querySelector('[data-delivered]');
 check(response.ok && form,'The old tab did not receive a refresh marker.');
 const shown=[...form.querySelectorAll('[data-delivered-key]')].map(row=>row.dataset.deliveredKey);
 check(shown.includes(key),'The old tab cannot check for a draft on the item.');
 const result=await old.refresh(false,()=>true);
 check(result.busy==='','The refresh did not wait for the item draft.');
 check(old.location.pathname==='/console/delivered.html','The old tab reloaded while a draft was open.');
 check(words.value==='An unsaved draft.','The draft changed during the refresh.');
 const documentFrame=document.createElement('iframe');
 documentFrame.srcdoc=markup;
 document.body.append(documentFrame);
 await until(()=>documentFrame.contentWindow.location.pathname==='/console/studio.html' &&
  delivered(documentFrame.contentDocument),'The refresh response did not open Studio as a document.');
 documentFrame.remove();
 words.value='';
 words.dispatchEvent(new card.contentWindow.Event('input',{bubbles:true}));
 old.reloadWhenHoldEnds();
 await until(()=>old.location.pathname==='/console/studio.html' && delivered(oldPage.contentDocument),
  'The open tab did not reload into the Studio Delivered filter.');
"""), delivered_item=True)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for Studio.")
    def test_browser_studio_tell_saves_in_a_filtered_row(self) -> None:
        with capture_sender("send_to_staff") as send:
            keeper = self.check_console_browser(console_probe(br"""
 const frame=document.querySelector('iframe[data-console-page="studio"]');
 const row=()=>frame.contentDocument.querySelector('[data-number="504"]');
 const ready=()=>frame.contentDocument.readyState==='complete' && row() &&
  typeof frame.contentWindow.recordDetails==='function';
 await until(ready,'Studio did not open.');
 const page=frame.contentDocument,realm=frame.contentWindow;
 await new Promise(resolve=>realm.requestAnimationFrame(()=>realm.requestAnimationFrame(resolve)));
 const end=()=>page.querySelector('[data-closed-rows-end]');
 await until(end,'Studio did not show the end of the open rows.');
 end().scrollIntoView();
 const closed=()=>page.querySelector('[data-closed-row][data-number="493"]');
 try{await until(closed,'The Closed row did not load.');}
 catch(error){
  const markup=await (await fetch('/console/studio.html?closed-rows=1')).text();
  throw new Error(error.message+' Endpoint row: '+markup.includes('data-number="493"')+
   '. Frame paint: '+realm.performance.getEntriesByType('paint').map(entry=>entry.name).join(',')+'.');
 }
 realm.scrollTo(0,0);
 const filter=()=>page.querySelector('[data-filter-row="producer"] [data-filter-value="'+
  CSS.escape('staff:'+row().dataset.producer)+'"]');
 const visible=()=>page.querySelectorAll('tbody[data-list-item]:not([hidden])');
 filter().click();
 check(filter().getAttribute('aria-pressed')==='true' && !row().hidden,'The producer filter shows the row.');
 check(!closed().hidden && visible().length===52,'The producer filter shows the Closed row among all 52 items.');
 row().querySelector('.list-toggle').click();
 const details=()=>realm.recordDetails(row());
 const tell=()=>details()?.querySelector('[data-feedback-form]');
 await until(tell,'The Tell form did not load.');
 const form=tell();
 form.elements.words.value='Tell from the filtered row.';
 form.elements.words.dispatchEvent(new realm.Event('input',{bubbles:true}));
 form.querySelector('[value="tell"]:enabled').click();
 const undo=()=>document.querySelector('[data-send-undo]:not([hidden]) button');
 await until(undo,'Tell did not show Undo.');
 check(undo().previousElementSibling.textContent==='Sent to morty.','Tell names the recipient.');
 await until(()=>realm.recordIsOpen(row()) && details()?.textContent.includes('Tell from the filtered row.'),
  'Tell did not save in the open filtered row.');
 check(filter().getAttribute('aria-pressed')==='true','The producer filter stays active.');
 check(closed() && !closed().hidden && visible().length===52,'The Closed row stays visible after Tell saves.');
"""), undo_seconds=1, show_closed=True)
            # The row can show the saved words before the server sends them.
            self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        item = list_records.load(keeper, "L504")
        self.assertEqual([entry.words for entry in the_list.feedback_requests(item).values()],
                         ["Tell from the filtered row."])
        send.assert_called_once()

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for Studio.")
    def test_browser_studio_reload_keeps_an_accepted_tell(self) -> None:
        with capture_sender("send_to_staff") as send:
            keeper = self.check_console_browser(console_probe(br"""
 const key='studio-reload-hold';
 const words='Save these words after reload.';
 const saved=sessionStorage.getItem(key);
 if(saved){
  const {id,started,seconds}=JSON.parse(saved);
  check(!document.querySelector('[data-send-undo]:not([hidden])'),'Reload removes the old Undo toast.');
  const result=await fetch('/send-hold/'+id,{cache:'no-store'});
  check(result.ok && result.headers.get('X-Send-Hold')!=='pending','The server must finish the held Tell.');
  check(Date.now()-started>=seconds*1000,'The server must wait for the hold time.');
  return;
 }
 const frame=document.querySelector('iframe[data-console-page="studio"]');
 const row=()=>frame.contentDocument.querySelector('[data-number="504"]');
 await until(()=>row() && typeof frame.contentWindow.recordDetails==='function','Studio did not open.');
 const realm=frame.contentWindow,send=realm.fetch.bind(realm),hold=Promise.withResolvers();
 realm.fetch=async(url,init)=>{
  const path=new URL(url,location.href).pathname;
  if(path.startsWith('/send-hold/')) return new Response(null,{status:503});
  const response=await send(url,init);
  if(response.headers.get('X-Send-Hold')==='held') hold.resolve(await response.clone().json());
  return response;
 };
 row().querySelector('.list-toggle').click();
 const tell=()=>realm.recordDetails(row())?.querySelector('[data-feedback-form]');
 await until(tell,'The Tell form did not load.');
 const form=tell();
 form.elements.words.value=words;
 form.elements.words.dispatchEvent(new realm.Event('input',{bubbles:true}));
 const started=Date.now();
 form.querySelector('[value="tell"]:enabled').click();
 const {hold:id,seconds}=await hold.promise;
 await until(()=>document.querySelector('[data-send-undo]:not([hidden]) button'),'Tell must show Undo before reload.');
 sessionStorage.setItem(key,JSON.stringify({id,started,seconds}));
 location.reload();
 await new Promise(()=>{});
"""), undo_seconds=5)
        item = list_records.load(keeper, "L504")
        self.assertEqual([entry.words for entry in the_list.feedback_requests(item).values()],
                         ["Save these words after reload."])
        send.assert_called_once()

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for Studio.")
    def test_browser_studio_item_accepts_a_pasted_image(self) -> None:
        _ = self.check_console_browser(console_probe(br"""
 const studio=document.querySelector('iframe[data-console-page="studio"]');
 const row=()=>studio.contentDocument.querySelector('[data-number="504"]');
 const ready=()=>row() && typeof studio.contentWindow.recordDetails==='function';
 await until(ready,'Studio did not open.');
 const page=studio.contentDocument,win=studio.contentWindow;
 row().querySelector('.list-toggle').click();
 const words=()=>win.recordDetails(row())?.querySelector('textarea[name="words"]');
 await until(words,'The Studio item did not show the words box.');
 const box=words();
 const canvas=page.createElement('canvas');
 canvas.width=canvas.height=4;
 const png=await new Promise(resolve=>canvas.toBlob(resolve,'image/png'));
 const clipboard=new win.DataTransfer();
 clipboard.items.add(new win.File([png],'pasted.png',{type:'image/png'}));
 const paste=new win.ClipboardEvent('paste',{bubbles:true,cancelable:true});
 Object.defineProperty(paste,'clipboardData',{value:clipboard});
 box.focus();
 box.setSelectionRange(box.value.length,box.value.length);
 box.dispatchEvent(paste);
 check(paste.defaultPrevented,'Studio did not handle the image paste.');
 // Studio shows the picture at once.
 const preview=box.nextElementSibling?.querySelector('[data-upload="pending"] img');
 check(preview,'Studio did not show the pasted image preview.');
 const pasted=await fetch(preview.src); // The blob request starts before the upload replaces the preview.
 check(pasted.ok,'The pasted image could not be read.');
 const image=await createImageBitmap(await pasted.blob());
 check(image.width===4,'Studio did not keep the pasted image.');
 image.close();
 await until(()=>/^Image: .+\.png\n$/.test(box.value),'The draft did not get the saved picture.');
"""))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for Studio.")
    def test_browser_studio_row_closes_one_second_after_tell(self) -> None:
        self.check_browser_close_during_tell(seconds=1)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for Studio.")
    def test_browser_studio_row_escape_preserves_tell_undo(self) -> None:
        self.check_browser_close_during_tell(seconds=1, escape=True, undo=True)

    def check_browser_close_during_tell(self, *, seconds: int,
                                       escape: bool = False, undo: bool = False) -> None:
        words = "Save these words after Close."
        options = json.dumps(dict(seconds=seconds, escape=escape, undo=undo, words=words))
        with capture_sender("send_to_staff") as send:
            keeper = self.check_console_browser(console_probe(br"""
  const {seconds,escape,undo:undoSend,words}=PROBE_OPTIONS;
  const studio=document.querySelector('iframe[data-console-page="studio"]');
  const row=page=>page?.querySelector('[data-number="504"]');
  // The row can parse before the frame's script defines recordDetails.
  const ready=f=>row(f?.contentDocument) && typeof f.contentWindow.recordDetails==='function';
  await until(()=>ready(studio),'Studio did not open.');
  const page=studio.contentDocument,realm=studio.contentWindow;
  row(page).querySelector('.list-toggle').click();
  const feedbackForm=()=>realm.recordDetails(row(page))?.querySelector('[data-feedback-form]');
  await until(feedbackForm,'The Tell form did not load.');
  const form=feedbackForm();
  form.elements.words.value=words;
  form.elements.words.dispatchEvent(new realm.Event('input',{bubbles:true}));
  const start=performance.now();
  form.querySelector('[value="tell"]:enabled').click();
  const undo=()=>document.querySelector('[data-send-undo]:not([hidden]) button');
  await until(undo,'Tell did not show Undo.');
  const pill=()=>row(page).querySelector('[data-label="State"] .list-state').textContent;
  check(row(page).getClientRects().length && pill()==='Answering','The Studio row shows Answering in its place during Undo.');
  await new Promise(resolve=>setTimeout(resolve,Math.max(0,seconds*1000-(performance.now()-start))));
  const pressEscape=control=>control.dispatchEvent(new realm.KeyboardEvent('keydown',{
   key:'Escape',bubbles:true,cancelable:true}));
  check(row(page).getClientRects().length,'The Studio row stays in its place during Undo.');
  check(undo()?.getClientRects().length && undo().previousElementSibling.textContent==='Sent to morty.',
   'The console must keep the recipient and Undo visible.');
  if(undoSend) undo().click();
  await until(()=>!undo() && !form.hasAttribute('data-sending'),'The held action did not finish.');
  if(undoSend){
   const details=realm.recordDetails(row(page));
   const draft=details.querySelector('[name="words"]');
   check(draft.value===words,'Undo must keep the draft.');
   if(escape){
    check(realm.recordIsOpen(row(page)),'Undo must reopen the Studio row.');
    pressEscape(draft);
    check(!realm.recordIsOpen(row(page)),'Escape must close the focused Studio row.');
   }
  }
""".replace(b"PROBE_OPTIONS", options.encode())), undo_seconds=seconds + 3)
        item = list_records.load(keeper, "L504")
        saved_words = [entry.words for entry in the_list.feedback_requests(item).values()]
        if undo:
            self.assertNotIn(words, saved_words)
            send.assert_not_called()
        else:
            self.assertEqual(saved_words.count(words), 1)
            send.assert_called_once()

    def test_console_probe_closes_firefox_when_watcher_start_fails(self) -> None:
        handler = self.server.RequestHandlerClass
        failure = RuntimeError("The watcher did not start.")
        process = self.enterContext(launch_process([sys.executable, "-c", "pass"]))
        close = Mock(side_effect=process.close)
        start = Mock(side_effect=failure)
        join = Mock()
        browser = Mock(spec=MarionetteFirefox, process=process, close=close)
        watcher = Mock(spec=threading.Thread, start=start, join=join)
        with ExitStack() as patches:
            @contextmanager
            def open_browser(*_args: object, **_kwargs: object) -> Generator[Mock]:
                _ = patches.enter_context(patch.object(threading, "Thread", return_value=watcher))
                yield browser

            _ = patches.enter_context(patch.object(sys.modules[__name__], "studio_firefox", side_effect=open_browser))
            with self.assertRaises(RuntimeError) as raised:
                _ = self.check_console_browser(b"")

        self.assertIs(raised.exception, failure)
        start.assert_called_once_with()
        close.assert_called_once_with()
        self.assertIs(self.server.RequestHandlerClass, handler)
        join.assert_not_called()

    def test_console_probe_reports_the_firefox_exit_status(self) -> None:
        process = self.enterContext(launch_process([sys.executable, "-c", "raise SystemExit(7)"]))

        log = self.root.parent / "firefox.log"
        _ = log.write_bytes("earlier probe — done\n".encode())

        @contextmanager
        def page(*_args: object, **_kwargs: object) -> Generator[None]:
            with log.open("ab") as stream:
                _ = stream.write(b"fixture exit\n")
            yield

        @contextmanager
        def open_browser(*, timeout: float) -> Generator[SimpleNamespace]:
            self.assertEqual(timeout, TEST_HANG_GUARD_SECS)
            yield SimpleNamespace(process=process, page=page, close=process.close, log=log)

        with patch.object(sys.modules[__name__], "studio_firefox", side_effect=open_browser), \
             self.assertRaisesRegex(AssertionError, "Firefox exited with status 7") as raised:
            _ = self.check_console_browser(b"")
        self.assertIn("fixture exit", str(raised.exception))
        self.assertNotIn("earlier probe", str(raised.exception))

    def test_late_firefox_watcher_uses_the_exit_event_registered_before_cleanup(self) -> None:
        # The workload runs until the browser closes, so the watch registers before the exit.
        process = self.enterContext(launch_process([sys.executable, "-c", "import sys; sys.stdin.read(); raise SystemExit(7)"],
                                                   stdin=subprocess.PIPE))
        failure = RuntimeError("The page did not open.")
        event = object()
        operations: list[str] = []

        def control(changes: list[object] | None, count: int, timeout: float | None) -> list[object]:
            if changes:
                self.assertEqual(changes, [event])
                self.assertIsNone(process.returncode)
                self.assertEqual((count, timeout), (0, 0))
                operations.append("register")
                return []
            self.assertEqual(process.returncode, 7)
            self.assertEqual((count, timeout), (1, CONSOLE_EXIT_POLL_SECS))
            operations.append("read exit")
            return [event]

        kernel_queue = SimpleNamespace(control=control, close=lambda: operations.append("close"))
        mac_select = SimpleNamespace(kqueue=Mock(return_value=kernel_queue), kevent=Mock(return_value=event),
                                     KQ_FILTER_PROC=-5, KQ_EV_ADD=1, KQ_EV_ONESHOT=16, KQ_NOTE_EXIT=0x80000000)

        def make_watcher(*, target: Callable[[], None], daemon: bool) -> SimpleNamespace:
            self.assertTrue(daemon)

            def join(_timeout: float) -> None:
                target()

            return SimpleNamespace(start=Mock(), join=join)

        def close_browser() -> None:
            assert process.stdin is not None
            process.stdin.close()
            self.assertEqual(process.wait(timeout=5), 7)

        @contextmanager
        def open_browser(*_args: object, **_kwargs: object) -> Generator[SimpleNamespace]:
            _ = patches.enter_context(patch.object(threading, "Thread", side_effect=make_watcher))
            log = self.root.parent / "firefox.log"
            log.touch()
            yield SimpleNamespace(process=process, page=Mock(side_effect=failure), close=close_browser, log=log)

        with (ExitStack() as patches, patch.object(sys.modules[__name__], "studio_firefox", side_effect=open_browser),
              patch.object(process_group, "sys", SimpleNamespace(platform="darwin")),
              patch.object(process_group, "os", SimpleNamespace()), patch.object(process_group, "select", mac_select),
              self.assertRaises(RuntimeError) as raised):
            _ = self.check_console_browser(b"")

        self.assertIs(raised.exception, failure)
        self.assertEqual(operations, ["register", "read exit", "close"])

    def check_console_browser(self, probe: bytes, *, undo_seconds: int | None = None,
                              show_closed: bool = False, delivered_item: bool = False) -> staff.StaffId:
        self.server.verified_tailscale_address = "127.0.0.1"
        case = self.review_fixture(changes=1)
        keeper = fixture_member("producer", name="morty")
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        _ = self.enterContext(patch.object(self.server, "root", case.root))
        _ = self.enterContext(patch.object(self.server, "review_cache", cache))
        _ = self.enterContext(patch.object(self.server, "delivery_status", case.status))
        _ = self.enterContext(patch.object(self.server, "news_items", console.NewsItemCache(case.root)))
        if undo_seconds is not None:
            _ = write_config_fixture(conf.path("review_links"), f"undo_seconds={undo_seconds}\n")
        change = next(item for item in cache.get().records.values() if item.type == review_items.ReviewType.CHANGE)
        for number, title in (
            (493, "Umbrella items show their linked items and state."),
            (499, "The Review window shows its List item number."),
            (504, "The Studio filters stay in view."),
        ):
            changes_for_item: the_list.ItemChanges = {"next_step": "Read the change in the console."}
            item = the_list.add(keeper.id, title, owner=list_records.UnassignedOwner.NATE, source="nate", number=number,
                                changes=changes_for_item)
            if number == 493:
                _ = the_list.close(keeper.id, item.id, "The List item is closed.", source="nate")
            if number == 504:
                _ = the_list.link(keeper.id, item.id, (change.key,), source="nate")
                if delivered_item:
                    _ = the_list.update(keeper.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="nate")
        if delivered_item:
            _ = self.server.publish_list_projections()
        if show_closed:
            _ = settings_page.save_studio_closed(case.root, "on")
            for number in range(600, 649):
                _ = the_list.add(keeper.id, f"Producer item {number}", owner=list_records.UnassignedOwner.NATE,
                                 source="nate", number=number, changes={})

        class FirefoxExited(Exception):
            pass

        results: queue.Queue[list[str] | FirefoxExited] = queue.Queue()
        step = "Load the console."
        shell = self.request("/console/").body
        page = shell.replace(b"</body>", probe + b"</body>", 1)
        self.assertEqual(self.request(studio_page.PAGE_PATH + "?detail=1&item=missing").status, 404)

        class ConsoleBrowser(serve.ReviewLinksHandler):
            @override
            def send_head(self) -> BinaryIO | None:
                route = urlsplit(self.path)
                if route.path == "/console-browser":
                    self.html_response(200, page)
                    return None
                if delivered_item and route.path == "/console-browser-old-delivered":
                    self.html_response(200, retired_delivered_page())
                    return None
                if delivered_item and route.path == "/console-browser-old-item":
                    self.html_response(200, ('<!doctype html><textarea aria-label="Words"></textarea><script>'
                                             + page_frame.REFRESH_SCRIPT
                                             + 'document.listItemHasWork=pageHoldsInput;</script>').encode())
                    return None
                return super().send_head()

            @override
            def do_POST(self) -> None:
                nonlocal step
                if self.path in ("/console-step", "/console-results"):
                    payload = self.rfile.read(int(self.headers["Content-Length"]))
                    if self.path == "/console-step":
                        step = payload.decode("utf-8")
                    else:
                        results.put(cast(list[str], json.loads(payload)))
                    self.json_response(200, {})
                    return
                super().do_POST()

        route = "/console-browser?page=studio"

        origin = f"http://127.0.0.1:{self.port}"
        with studio_firefox(timeout=TEST_HANG_GUARD_SECS) as browser, ExitStack() as process_watches:
            handler = self.server.RequestHandlerClass
            started_watcher: threading.Thread | None = None
            passed = False
            test_ended = threading.Event()
            try:
                wait_for_exit = process_watches.enter_context(browser.process.exit_watch())

                def watch_exit() -> None:
                    while not test_ended.is_set():
                        try:
                            wait_for_exit(CONSOLE_EXIT_POLL_SECS)
                        except subprocess.TimeoutExpired:
                            continue
                        results.put(FirefoxExited())
                        return

                watcher = threading.Thread(target=watch_exit, daemon=True)

                def run(place: str) -> None:
                    nonlocal step
                    step = "Load the console."
                    log_start = browser.log.stat().st_size
                    with browser.page(origin + place, 1440, 900, dark=True, reduced_motion=True):
                        try:
                            result = results.get(timeout=TEST_HANG_GUARD_SECS)
                        except queue.Empty:
                            self.fail(browser.probe_failure(f"The console probe stopped at this step. {step}"))
                        if isinstance(result, FirefoxExited):
                            with browser.log.open("rb") as stream:
                                _ = stream.seek(log_start)
                                log = stream.read().decode(errors="replace")
                            raise FirefoxExited(f"during this step. {step}\n{log}")
                        self.assertEqual(result, [])

                self.server.RequestHandlerClass = ConsoleBrowser
                watcher.start()
                started_watcher = watcher
                run(route)
                passed = True
            except FirefoxExited as error:
                with suppress(subprocess.TimeoutExpired):
                    _ = browser.process.wait(TEST_HANG_GUARD_SECS)
                self.fail(f"Firefox exited with status {browser.process.returncode} {error}")
            finally:
                self.server.RequestHandlerClass = handler
                try:
                    if passed:
                        test_ended.set()
                    else:
                        browser.close()
                finally:
                    if started_watcher is not None:
                        started_watcher.join(TEST_HANG_GUARD_SECS)
        return keeper.id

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
        marked = page_frame.complete_detail(page)
        with patch.object(list_page, "render", return_value=page):
            for headers in (None, {"Accept-Encoding": "br, gzip;q=0"}):
                with self.subTest(headers=headers):
                    reply = self.request(studio_page.PAGE_PATH, headers=headers)
                    self.assertEqual(reply.status, 200)
                    self.assertEqual(reply.body, marked)
                    self.assertNotIn("content-encoding", reply.headers)
                    self.assertEqual(reply.headers.get("content-length"), str(len(marked)))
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
        marker = page_frame.STUDIO_DETAIL_END.encode()
        html_body = b"<main><h1>The List</h1></main>"
        page = html_body + marker + b"\n"
        expected = html_body + b"\n<body>" + marker
        with patch.object(list_page, "render", return_value=page):
            reply = self.request(studio_page.PAGE_PATH, headers={"Accept-Encoding": "identity;q=0, *;q=1"})
            refused = self.request(studio_page.PAGE_PATH, headers={"Accept-Encoding": "*;q=1, gzip;q=0"})
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.headers.get("content-encoding"), "gzip")
        self.assertEqual(reply.headers.get("vary"), "Accept-Encoding")
        self.assertEqual(gzip.decompress(reply.body), expected)
        self.assertNotIn("content-encoding", refused.headers)
        self.assertEqual(refused.body, expected)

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

        self.assertFalse(self.server.review_cache.readers.review.active())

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
            ("memory.json", "text/plain; charset=utf-8", feed),
        ):
            with self.subTest(filename=filename):
                _ = (self.root / filename).write_text(payload, encoding="utf-8")
                reply = self.request("/" + filename)
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.content_type, content_type)
                self.assertEqual(reply.body.decode("utf-8"), payload)

        _ = (self.root / "notes.html").write_text(text, encoding="utf-8")
        reply = self.request("/notes.html")
        self.assertEqual((reply.status, reply.content_type), (200, "text/html; charset=utf-8"))
        self.assertEqual(reply.body, page_frame.complete_detail(text.encode()))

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

    def test_only_a_browser_read_of_the_builds_data_marks_an_open_page(self) -> None:
        folder = self.root / "builds"
        self.publish_kill_rows()
        chart = folder / memory_files.CHART_FOLDER / "run.json"
        chart.parent.mkdir()
        for path in (folder / "notes.txt", chart, self.root / memory_files.DATA_NAME):
            _ = path.write_text("{}")
        viewed = folder / memory_files.VIEWED_NAME
        # No feed runs, so the first read waits for the whole age limit.
        with patch.object(memory_files, "page_age_limit", return_value=0.1):
            for method, path, marked in (("HEAD", "/builds/memory.json", False), ("GET", "/builds/notes.txt", False),
                                         ("GET", "/builds/program_memory/run.json", False),
                                         ("GET", "/memory.json", False), ("GET", "/builds/memory.json", True)):
                with self.subTest(method=method, path=path):
                    connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
                    self.addCleanup(connection.close)
                    connection.request(method, path)
                    self.assertEqual(connection.getresponse().status, 200)
                    self.assertIs(viewed.exists(), marked)
        with patch.object(memory_files, "page_age_limit", return_value=TEST_HANG_GUARD_SECS):
            self.assertTrue(memory_files.viewer_present(folder))
        self.assertFalse((self.root / memory_files.VIEWED_NAME).exists())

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
                self.assertEqual(reply.body, page_frame.complete_detail(b'Review'))
                render.assert_called_once_with(show=show)

    def test_review_initial_html_falls_back_to_open_for_unavailable_show(self) -> None:
        snapshot = review_page.build_snapshot(self.review_fixture().root)
        with patch.object(review_page.ReviewSnapshotCache, 'get', return_value=snapshot):
            for kind, show in (('', 'Closed'), ('', 'Waiting'), ('change', 'Validating'),
                               ('investigations', 'Waiting'), ('response', 'Validating')):
                with self.subTest(kind=kind, show=show):
                    query = urlencode({'state': show, 'type': kind})
                    reply = self.request(review_page.PAGE_PATH+'?'+query)
                    self.assertEqual(reply.status, 200)
                    self.assertIn(b'data-show="open"', reply.body)
                    self.assertIn(b'data-filter-value="open" aria-pressed="true"', reply.body)
                    self.assertNotIn(f'data-filter-value="{show}" aria-pressed="true"'.encode(), reply.body)

    def test_review_opens_old_action_filters_without_a_missing_card(self) -> None:
        snapshot = review_page.build_snapshot(self.review_fixture().root)
        with patch.object(self.server.review_cache, "get", return_value=snapshot):
            for show in ("", "open", "all"):
                with self.subTest(show=show):
                    reply = self.request(review_page.PAGE_PATH + "?type=for-you" + ("&show=" + show if show else ""))
                    self.assertEqual(reply.status, 200)
                    self.assertIn(b'data-review data-version=', reply.body)
                    self.assertIn(b'id="filter-type-all" data-filter-value="all" aria-pressed="true"', reply.body)
                    self.assertIn(f'data-show="{show or "open"}"'.encode(), reply.body)
                    self.assertIn(b'<p data-review-notice role="status" hidden></p>', reply.body)
            for field in ("item", "jump", "row", "key", "filter-key", "body"):
                for prefix in ("type=for-you&show=open&", ""):
                    with self.subTest(field=field, prefix=prefix):
                        key = f"action/{uuid4()}" if field == "item" else "rebuild/mac"
                        reply = self.request(review_page.PAGE_PATH + "?" + prefix + urlencode({field: key}))
                        self.assertEqual((reply.status, reply.headers["location"]), (303, "/console/" + FOR_YOU_QUERY))
            for key in ("action/C1", "rebuild/C1"):
                link = self.request(review_page.PAGE_PATH + "?" + urlencode({"item": key}))
                self.assertEqual((link.status, link.headers["location"]), (303, review_page.card_url(key)))

    def assert_page_facts(self, browser: MarionetteFirefox, script: str, expected: list[object]) -> None:
        """Wait for the expected facts. The load command returns before the page is ready."""
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while (facts := browser.script(script, [])) != expected and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(facts, expected)

    def test_browser_old_action_filters_open_review(self) -> None:
        case = self.review_fixture()
        question = case.question()
        origin = f"http://127.0.0.1:{self.port}"
        review = origin + review_page.PAGE_PATH
        saved = origin + "/console/?" + urlencode({"page": "review", "at.review": review_page.PAGE_PATH + "?type=for-you"})
        check = r"""
const doc=document;
return [doc.location.pathname,doc.querySelector('#filter-type-all')?.getAttribute('aria-pressed'),
 doc.querySelector('[data-review]')?.dataset.show,doc.querySelector('[data-review-notice]')?.textContent,
 !decodeURIComponent(location.href).match(/for-you|rebuild\/mac|action\//)];
"""
        with studio_firefox(timeout=TEST_HANG_GUARD_SECS) as browser:
            with browser.page(review + "#type=for-you&show=all", 1440, 900, dark=True):
                self.assert_page_facts(browser, check, [review_page.PAGE_PATH, "true", "all", "", True])
                _ = browser.command("WebDriver:ExecuteAsyncScript", {
                    "script": """const done=arguments[0];addEventListener('hashchange',()=>done(true),{once:true});
location.hash='type=for-you&show=open';""", "args": []})
                self.assert_page_facts(browser, check, [review_page.PAGE_PATH, "true", "open", "", True])
                _ = browser.command("WebDriver:ExecuteAsyncScript", {
                    "script": """const done=arguments[1];addEventListener('hashchange',()=>done(true),{once:true});
location.hash='type=for-you&show=all&filter-key='+encodeURIComponent(arguments[0]);""", "args": [question]})
                self.assert_page_facts(browser, check, [review_page.PAGE_PATH, "true", "all", "", True])
                _ = browser.script("window.consoleNavigate(arguments[0]);", ["?type=for-you&item=action%2F" + str(uuid4())])
                browser.wait_for_load(origin + "/console/" + FOR_YOU_QUERY)
                self.assertEqual(browser.script("return new URL(location.href).searchParams.get('page');", []), "studio")
            for place in ("#item=action%2F" + str(uuid4()) + "&item-kind=key",
                          "#item=U1&row=rebuild/mac", "#row=U1&row=rebuild/mac", "?key=U1#key=rebuild/mac",
                          "#type=for-you&jump=rebuild%2Fmac", "?type=for-you&filter-key=rebuild%2Fmac"):
                framed = origin + "/console/?" + urlencode({"page": "review", "at.review": review_page.PAGE_PATH + place})
                for url in (review + place, framed):
                    with self.subTest(url=url), browser.page(url, 1440, 900):
                        if url.startswith(review):
                            browser.wait_for_load(origin + "/console/" + FOR_YOU_QUERY)
                        self.assert_page_facts(browser, """
const frame=document.querySelector('iframe[data-console-page=studio]:not([hidden])');
return [new URL(location.href).searchParams.get('page'),
 frame?.contentDocument.querySelector('#filter-show-needs-me')?.getAttribute('aria-pressed'),
 [...document.querySelectorAll('iframe')].some(child=>child.contentDocument.querySelector('#console-shell'))];
""", ["studio", "true", False])
            with browser.page(saved, 1440, 900, dark=True):
                self.assert_page_facts(browser, check, [review_page.PAGE_PATH, "true", "open", "", True])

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
            rows = test_review_page.unpack_index(json.dumps(json.loads(index.body)['index']))
            self.assertIn(key, {entry['key'] for entry in rows})
            self.assertNotIn(action.key, {entry['key'] for entry in rows})
            for query in ('?' + urlencode({'item': action.key}),
                          '?' + urlencode({'body': action.key, 'view': 'card'})):
                with self.subTest(query=query):
                    link = self.request(review_page.PAGE_PATH + query)
                    self.assertEqual((link.status, link.headers['location']), (303, '/console/' + FOR_YOU_QUERY))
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

    @contextmanager
    def held_first_review(self, case: ReviewPageFixture) -> Generator[threading.Event]:
        started, release = threading.Event(), threading.Event()

        class HeldReview(review_page.ReviewSnapshotCache):
            @override
            def _build_from_stores(self) -> review_page.ReviewSnapshot:
                started.set()
                if not release.wait(TEST_HANG_GUARD_SECS):
                    raise AssertionError("The test did not release the first build.")
                return super()._build_from_stores()

        cache = HeldReview(case.root, initialize_on_start=True)
        self.addCleanup(cache.close)
        with patch.object(self.server, "review_cache", cache):
            try:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                yield release
            finally:
                release.set()

    def test_early_answer_waits_for_the_first_review_build(self) -> None:
        case = self.review_fixture()
        holds = self.server.send_holds
        retry = holds._retry_reply  # pyright: ignore[reportPrivateUsage]
        words = "Use the wide layout."
        _ = self.enterContext(patch.object(settings_page, "undo_seconds", return_value=1))
        _ = self.enterContext(patch.object(send_hold, "RELEASE_GRACE_SECONDS", 0.0))
        _ = write_config_fixture(conf.path("review_links"), "save.retry_seconds=1\n")
        for mode in ("held", "direct", "failed build"):
            key = case.question(f"Which layout for {mode}?")
            hold_id = send_hold.new_hold_id()
            path = f"{send_hold.HOLD_PATH}/{hold_id}"
            attempted, failed = threading.Event(), threading.Event()

            def observe_retry(identity: str, reply: send_hold.HeldResponse | None) -> None:
                retry(identity, reply)
                if identity == hold_id:
                    attempted.set()
                    if holds.fault(identity) is not None:
                        failed.set()

            with (self.subTest(mode=mode), self.held_first_review(case) as release,
                  patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff"),
                  patch.object(holds, "_retry_reply", observe_retry)):
                cache = self.server.review_cache
                card = self.request(list_page.STUDIO_CARD_PATH + "?" + urlencode({"body": key}))
                self.assertEqual(card.status, 200, card.body)
                revision = re.search(rb'name="revision" value="([^"]+)"', card.body)
                assert revision is not None
                form = case.body(key, "answer", words) + "&" + urlencode({"revision": revision[1].decode()})
                headers = {"Content-Type": "application/x-www-form-urlencoded", send_hold.REQUEST_HEADER: hold_id,
                           review_page.SAVE_ATTEMPT_HEADER: secrets.token_hex(16)}
                if mode != "direct":
                    headers[send_hold.HOLD_HEADER] = "1"
                with (patch.object(review_page, "SNAPSHOT_WAIT_SECONDS", 0.05),
                      patch.object(send_hold, "result_wait", return_value=0)):
                    status, header, held = self.held_http("POST", list_page.STUDIO_CARD_PATH, form.encode(), headers=headers)
                    self.assertEqual((status, header, held.get("hold")), (202, "held", hold_id), held)
                    self.assertTrue(attempted.wait(TEST_HANG_GUARD_SECS))
                    status, header, pending = self.held_http("GET", path)
                    self.assertEqual((status, header), (202, "pending"))
                    self.assertNotIn("save_failed", pending)
                    self.assertNotIn("save_applied", pending)
                    if mode == "failed build":
                        rebuilding, resume = threading.Event(), threading.Event()
                        read = cache._read_stores  # pyright: ignore[reportPrivateUsage]

                        def retry_build() -> review_page.ReviewSnapshot:
                            if not failed.is_set():
                                raise OSError("Cannot read Review.")
                            rebuilding.set()
                            if not resume.wait(TEST_HANG_GUARD_SECS):
                                raise AssertionError("The test did not release the next build.")
                            return read()

                        with patch.object(cache, "_read_stores", retry_build):
                            try:
                                release.set()
                                self.assertTrue(failed.wait(TEST_HANG_GUARD_SECS))
                                self.assertIs(self.held_http("GET", path)[2].get("save_failed"), True)
                                cache.invalidate()
                                self.assertTrue(rebuilding.wait(TEST_HANG_GUARD_SECS))
                                attempted.clear()
                                self.assertTrue(attempted.wait(TEST_HANG_GUARD_SECS))
                                self.assertIs(self.held_http("GET", path)[2].get("save_failed"), True)
                            finally:
                                resume.set()
                release.set()
                self.assertIsInstance(holds.result(hold_id, wait=TEST_HANG_GUARD_SECS), send_hold.HeldResponse)
                status, _, result = self.held_http("GET", path)
                self.assertEqual((status, result.get("words_saved")), (200, True), result)
                route = the_list.exchange_reservation(key)
                assert isinstance(route, the_list.ExchangeDestination)
                row = list_records.load(route.destination.keeper, f"L{route.destination.number}")
                assert row.conversation is not None
                self.assertEqual([message.words for message in row.conversation.messages].count(words), 1)

    def test_pasted_cards_keep_the_moved_question_report_reason_and_change_revision(self) -> None:
        case = self.review_fixture(changes=1)
        key = case.question()
        record = update_registration.read_question_record(case.question_path(key))
        record = replace(record, item={**record.item, "review_id": "Q1"})
        update_registration.write_question_record(record)
        members = staff.snapshot()
        answer_sources.file_saved_question(record, members, required=True)
        keeper = staff.list_keeper_id()
        question, = the_list.records(keeper)
        destination = list_destination.ListDestination(keeper, question.number)
        moved = answer_sources.moved_question(record, question, destination, members, was_open=True)
        the_list.save_moved_history(keeper, question.id, moved)
        list_settings.write_routes(list_records.folder(keeper), {
            list_settings.Family.QUESTIONS: list_settings.Route.MOVED,
            list_settings.Family.INVESTIGATIONS: list_settings.Route.MOVED})
        report = case.investigation(False)
        report_key = review_items.investigation_record_key(report)
        _ = list_question_delivery.ask_work(keeper, report.id, report_key, case.fixture.unit.id, "Which test?", case.status)
        copy = review_page.list_review_copy_at(report_key, list_records.item_store(keeper).path(report.id))
        change = "page-owner/C1"
        linked = the_list.add(keeper, "Check the change", owner=list_records.UnassignedOwner.NATE, source="nate", changes={})
        change_review.save_item_link(case.fixture.review_list, "C1", linked.id, case.fixture.production)
        _ = the_list.link(keeper, linked.id, (change,), source="nate")
        review_later.save(change, datetime.now(timezone.utc) + timedelta(days=1))
        paths = [list_page.STUDIO_CARD_PATH + "?" + urlencode({"body": name, **fields}) for name, fields in (
            (key, {"list-item": f"{keeper}/{question.id}"}),
            (report_key, {"list-item": f"{keeper}/{report.id}"}),
            (report_key, {"list-copy": copy}),
            (change, {"list-item": f"{keeper}/{linked.id}"}))]
        with self.held_first_review(case) as release:
            early = [self.request(path) for path in paths]
            release.set()
            snapshot = self.server.review_cache.get()
            self.assertIs(snapshot.records[key].state, review_items.ReviewState.OPEN)
            self.assertEqual(snapshot.records[report_key].waiting_why, "Which test?")
            for path, response in zip(paths, early, strict=True):
                with self.subTest(path=path):
                    self.assertEqual(response.status, 200)
                    self.assertNotIn(review_page.CARD_ERROR, response.body)
                    self.assertEqual(response.body, self.request(path).body)

    def test_uncertain_card_links_use_the_first_publication(self) -> None:
        case = self.review_fixture()
        keeper = case.prepare_list_handoff()
        item, = the_list.records(keeper)
        old = f"investigation/{case.fixture.unit.id}/L{item.number + 1}"
        _ = the_list.link(keeper, item.id, (old,), source="test")
        report = studio_page.PAGE_PATH + "?" + urlencode({"report": old})
        key = case.question()
        source = case.question_path(key)
        archive = source.parent / "archive" / source.name
        archive.parent.mkdir(exist_ok=True)
        _ = archive.write_text(re.sub(r"(?m)^registration: .*$", "registration: {bad", source.read_text()))
        damaged = list_page.STUDIO_CARD_PATH + "?" + urlencode({"body": key})
        valid = case.question("Which folder?")
        broken = list_records.folder(staff.StaffId("unavailable"))
        broken.parent.mkdir(exist_ok=True)
        broken.symlink_to(broken.parent / "absent", target_is_directory=True)
        pasted = list_page.STUDIO_CARD_PATH + "?" + urlencode({"body": valid, "list-item": "unavailable/L1"})
        with self.held_first_review(case) as release:
            for path in (pasted, damaged):
                with self.subTest(path=path):
                    response = self.request(path)
                    self.assertEqual((response.status, json.loads(response.body)), (503, {"code": "starting"}))
            broken.unlink()
            waiting = threading.Event()
            retained = self.server.review_cache.retained

            def observed_read() -> review_page.ReviewSnapshot:
                waiting.set()
                return retained()

            with (patch.object(self.server.review_cache, "retained", side_effect=observed_read),
                  ThreadPoolExecutor() as requests):
                pending = requests.submit(self.request, report, headers={"Sec-Fetch-Dest": "iframe"})
                try:
                    self.assertTrue(waiting.wait(TEST_HANG_GUARD_SECS))
                    self.assertFalse(pending.done())
                finally:
                    release.set()
                redirect = pending.result()
            self.assertEqual((redirect.status, redirect.headers.get("location")),
                             (303, studio_page.PAGE_PATH + page_frame.list_item_fragment(keeper, item.number)))
            reply = self.request(damaged)
            self.assertEqual(reply.status, 200)
            self.assertIn(b"Which layout should the page use?", reply.body)
            self.assertNotIn(review_page.CARD_ERROR, reply.body)

    def test_live_startup_worker_prepares_questions_before_it_builds_the_snapshot(self) -> None:
        case = self.review_fixture(changes=1)
        keeper = case.prepare_list_handoff()
        target, = list_records.scan_list_records()
        _ = the_list.add_tag(keeper, target.item.id, list_records.Tag("layout"), source="test")
        key = case.fixture.file_user_question(question=f"Compare List {target.item.number} with #layout.")
        native = case.legacy_investigation()
        report_key = review_items.investigation_record_key(native)
        question, = review_items.records_by_key(case.root, key, staff.snapshot())
        shown = list_page.STUDIO_CARD_PATH + "?" + urlencode({"body": question.id, "item-kind": "id"})
        early: dict[str, bytes] = {}
        started = threading.Event()
        release = threading.Event()
        prepare = review_page.prepare_review_questions
        assemble = review_page.build_snapshot

        def read(root: Path, *, question_queue: review_items.QuestionQueueCache) -> review_page.PreparedReviewQuestions:
            if root == case.root:
                self.assertEqual(threading.current_thread().name, 'review-snapshot')
                started.set()
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return prepare(root, question_queue=question_queue)

        def build(root: Path, *, prepared: review_page.PreparedReviewQuestions) -> review_page.ReviewSnapshot:
            if root == case.root:
                self.assertIn(key, {item.key for item in prepared.questions})
            return assemble(root, prepared=prepared)

        with (patch.object(review_page, 'prepare_review_questions', side_effect=read),
              patch.object(review_page, 'build_snapshot', side_effect=build),
              started_review_server(('127.0.0.1', 0), case.root, initialize_review=True) as server,
              patch.object(self.server, 'review_cache', server.review_cache)):
            try:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                card = list_page.STUDIO_CARD_PATH + "?" + urlencode({"body": key})
                attachment = review_page.ATTACHMENT_PATH + "?" + urlencode({"key": key, "id": "000000000001"})
                report = studio_page.PAGE_PATH + "?" + urlencode({"report": key})
                change = list_page.STUDIO_CARD_PATH + "?" + urlencode({"body": "page-owner/C1"})
                investigation_page = studio_page.PAGE_PATH + "?" + urlencode({"report": report_key})
                for path in (card, change, report + "&view=linked-card", investigation_page,
                             investigation_page + "&view=linked-card"):
                    response = self.request(path)
                    self.assertEqual(response.status, 200, (path, response.body[-500:]))
                    self.assertNotIn(review_page.CARD_ERROR, response.body)
                    early[path] = response.body
                self.assertIn(f">{target.item.number}</a>".encode(), early[card])
                self.assertIn(b">#layout</a>", early[card])
                missing = card + "&" + urlencode({"list-item": f"{keeper}/{target.item.id}"})
                self.assertEqual(self.request(missing).status, 404)
                for path in (attachment, shown):
                    response = self.request(path)
                    self.assertEqual((response.status, json.loads(response.body)), (503, {"code": "starting"}))
                for query in ("index=1", "version=1", urlencode({"body": key}), urlencode({"filed": key})):
                    result = self.request(review_page.PAGE_PATH + "?" + query)
                    self.assertEqual((result.status, json.loads(result.body)), (503, {"code": "starting"}))
                waiting = threading.Event()
                retained = server.review_cache.retained

                def observed_read() -> review_page.ReviewSnapshot:
                    waiting.set()
                    return retained()

                with (patch.object(server.review_cache, "retained", side_effect=observed_read),
                      ThreadPoolExecutor() as requests):
                    pending = requests.submit(self.request, shown, headers={"Sec-Fetch-Dest": "iframe"})
                    try:
                        self.assertTrue(waiting.wait(TEST_HANG_GUARD_SECS))
                        self.assertFalse(pending.done())
                    finally:
                        release.set()
                    self.assertEqual(pending.result().body, early[card])
            finally:
                release.set()
            server.review_cache.synchronize()
            # Only the response header can gain a snapshot version. The card bytes stay the same.
            for path, body in early.items():
                with self.subTest(path=path):
                    self.assertEqual(self.request(path).body, body)
            reply = self.request(review_page.PAGE_PATH + '?index=1')
        self.assertEqual(reply.status, 200)
        rows = test_review_page.unpack_index(json.dumps(json.loads(reply.body)['index']))
        self.assertIn(key, {entry['key'] for entry in rows})

    def test_server_recovers_legacy_transfer_before_moving_its_proof(self) -> None:
        from scripts.review_links.test_review_submissions import request

        source_owner = fixture_member("producer", name="proof-source")
        owner = fixture_member("producer", name="proof-destination")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)})))
        saved = review_submissions.submit(request(review_submissions.SubmissionKind.INVESTIGATION,
                                                  recipient=source_owner.id))
        proof, token = old_proof(saved), old_code(saved)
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
        self.assertTrue(review_submissions.answer(saved.key, "Recovered reply", saved.owner))

    def test_server_binds_with_an_unavailable_staff_authority(self) -> None:
        bind = serve.ReviewLinksServer.server_bind

        def check_bind(server: serve.ReviewLinksServer) -> None:
            self.assertIs(change_routing.unrouted_alert_policy, change_routing.UnroutedAlertPolicy.LOG_ONLY)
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
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO())):
            self.assertEqual(serve.main(["--port", "0"]), 0)
        self.assertRegex(output.getvalue(), r"review-links: serving .*\nreview-links start: .*, Accounts program [\d.]+\n")
        observed.assert_called_once()
        serve_requests.assert_called_once()

    def test_server_moves_proofs_in_a_restored_vault_without_staff(self) -> None:
        from scripts.review_links.test_review_submissions import request

        vault = self.root.parent / "vault"
        issues = vault / "restored" / "notes"
        issues.mkdir(parents=True)
        _ = subprocess.run(["git", "init", "-q", str(vault)], check=True, capture_output=True)
        doc = vault / "restored" / "production.md"
        _ = doc.write_text("# Restored\n> **Status: PRODUCTION — running.**\n\n"
                           + "- **Merge branch:** main\n"
                           + f"- **Proposals:** `{issues}`\n")
        owner = fixture_member("showrunner", name="restored-vault", doc=staff.LiveDoc(local_machine(), doc))
        producer = fixture_member("producer", name="restored-state")
        members = staff.StaffSnapshot((owner, producer))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)})))
        fixtures: list[tuple[review_submissions.SavedSubmission, str, bytes, reply_tokens.LegacyReplyProof]] = []
        for kind, recipient in ((new_item_dialog.SubmissionKind.QUESTION, owner.id),
                                (new_item_dialog.SubmissionKind.QUESTION, producer.id),
                                (new_item_dialog.SubmissionKind.INVESTIGATION, producer.id),
                                (new_item_dialog.SubmissionKind.PROPOSAL, producer.id)):
            with staff.supplied_snapshot(members):
                for archive_inside in (True, False):
                    with legacy_question_store():
                        saved = review_submissions.submit(request(kind, f"archive-{archive_inside}", recipient=recipient))
                    self.assertEqual(saved.path.parent, issues if recipient == owner.id else
                                     record_store.state_root() / recipient / (kind.value + "s"))
                    old = put_old_proof_in_note(saved)
                    proof, token, clean = old.proof, old.code, old.clean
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

        with (patch.object(staff, "is_owner", return_value=True),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(staff, "authority_snapshot", side_effect=staff.StaffUnreadable("Authority unavailable")) as authority,
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              patch.object(serve.ReviewLinksServer, "server_bind", autospec=True, side_effect=check_bind)):
            _ = self.enterContext(started_review_server(("127.0.0.1", 0), self.root, initialize_review=True))
        for saved, token, _, _ in fixtures:
            self.assertTrue(review_submissions.answer(saved.key, "Restored reply", saved.owner, members=members))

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
        _ = subprocess.run(["git", "init", "-q", str(vault)], check=True, capture_output=True)
        folder = vault / "notes"
        document = vault / "production.md"
        _ = document.write_text("# Restored\n> **Status: PRODUCTION — running.**\n\n"
                                + "- **Merge branch:** main\n"
                                + f"- **Proposals:** `{folder}`\n")
        owner = fixture_member("showrunner", name="ownerless-question", doc=staff.LiveDoc(local_machine(), document))
        members = staff.StaffSnapshot((owner,))
        self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}))
        with staff.supplied_snapshot(members):
            with legacy_question_store():
                saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.QUESTION, recipient=owner.id))
        old = put_old_proof_in_note(saved)
        proof, clean = old.proof, old.clean
        owner_line = f"production_id: {owner.id}\n".encode()
        self.assertTrue(owner_line in clean)
        legacy = saved.path.read_bytes().replace(owner_line, b"", 1)
        _ = saved.path.write_bytes(legacy)
        shutil.rmtree(record_store.state_root() / "review-folders")

        with (patch.object(staff, "is_owner", return_value=True),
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
        self.assertTrue(review_submissions.answer(saved.key, "Restored reply", saved.owner, members=members))

    def test_server_moves_proofs_before_a_waiting_wrap(self) -> None:
        from scripts.review_links.test_review_submissions import request

        checkout = self.root.parent / "checkout"
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
        parent_doc, child_doc = (checkout / f"{role}.md" for role in ("parent", "child"))
        text = ("# Showrunner\n> **Status: PRODUCTION — running.**\n\n"
                + "- **Merge branch:** main\n")
        _ = parent_doc.write_text(text)
        _ = child_doc.write_text(text)
        parent = fixture_member("showrunner", name="wrap-parent", doc=staff.LiveDoc(local_machine(), parent_doc))
        child = fixture_member("showrunner", name="wrap-child", parent=parent.id, doc=staff.LiveDoc(local_machine(), child_doc))
        members = staff.StaffSnapshot((parent, child))
        self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}))
        with staff.supplied_snapshot(members):
            with legacy_question_store():
                saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.QUESTION, recipient=child.id))
        old = put_old_proof_in_note(saved)
        proof, clean = old.proof, old.clean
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
                self.assertTrue(review_submissions.answer(saved.key, "Reply after wrap", saved.owner, members=members))

    def test_server_skips_notes_that_vanish_during_the_reply_proof_scan(self) -> None:
        from scripts.review_links.test_review_submissions import request

        owner = fixture_member("producer", name="vanished-note")
        members = staff.StaffSnapshot((owner,))
        self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}))
        for stage in ("enumeration", "header", "locked reread"):
            with self.subTest(stage=stage), staff.supplied_snapshot(members):
                with legacy_question_store():
                    saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.QUESTION, stage, recipient=owner.id))
                _ = put_old_proof_in_note(saved)
                self.check_vanished_proof_source(saved.path, stage)
                self.assertFalse(saved.path.exists())
                self.assertFalse(reply_proofs.path_for(saved.details.proof_identity(saved.id)).exists())

    def test_server_refuses_proof_move_read_and_write_failures_before_bind(self) -> None:
        from scripts.review_links.test_review_submissions import request

        owner = fixture_member("producer", name="move-failure")
        members = staff.StaffSnapshot((owner,))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)})))
        saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.INVESTIGATION, recipient=owner.id))
        _ = put_old_proof_in_note(saved)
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
        for saved in notes:
            content = put_old_proof_in_note(saved).clean
            clean[saved.path] = content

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
        for saved in notes:
            self.assertTrue(saved.path.read_bytes() == clean[saved.path])
            self.assertTrue(review_submissions.answer(saved.key, "Reply after restart", saved.owner))

    def test_server_reuses_a_synced_journal_line_when_startup_stops_before_rewrite(self) -> None:
        from scripts.review_links.test_review_submissions import request

        owner = fixture_member("producer", name="journal-restart")
        members = staff.StaffSnapshot((owner,))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}))
        saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.INVESTIGATION, recipient=owner.id))
        clean = put_old_proof_in_note(saved).clean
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
        self.assertTrue(review_submissions.answer(saved.key, "Reply after restart", saved.owner))

    def test_server_moves_reply_proofs_before_serving(self) -> None:
        from scripts.review_links.test_review_submissions import request

        owner = fixture_member("producer", name="proof-owner")
        members = staff.StaffSnapshot((owner,))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)})))
        saved = review_submissions.submit(request(review_submissions.SubmissionKind.INVESTIGATION, recipient=owner.id))
        proof = old_proof(saved)
        identity = saved.details.proof_identity(saved.id)
        clean = saved.path.read_text(newline="")
        marker = json.dumps('"images": []')[1:-1]

        def legacy_note(digest: str) -> str:
            fields = {"reply_token_sha256": digest, "reply_token_nonce": OLD_NONCE}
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
        self.assertTrue(review_submissions.current_reply_details(saved.key).reply_proof == proof)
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

    def test_change_card_omits_an_unknown_handoff_time(self) -> None:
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
        entries: dict[str, review_page.ReviewIndexEntry] = {}
        with patch.object(review_page.ReviewSnapshotCache, 'get', return_value=snapshot):
            for row in ('C1', 'C2'):
                key = f'page-owner/{row}'
                reply = self.request(review_page.PAGE_PATH + '?' + urlencode({'body': key}))
                self.assertEqual(reply.status, 200)
                summary = reply.body.split(b'data-review-summary>', 1)[1].split(b'</script>', 1)[0]
                entries[key], = test_review_page.unpack_index(summary.decode())
        unknown = entries['page-owner/C1']
        self.assertEqual(unknown['state'], review_items.ReviewState.VALIDATING)
        self.assertNotIn('handoff', unknown)
        self.assertEqual(entries['page-owner/C2'].get('handoff'), (saved, 'Nov 16 12:49 EST'))

    def test_review_omits_changes_and_keeps_the_card_link(self) -> None:
        case = self.review_fixture(changes=1)
        question = case.question()
        key = 'page-owner/C1'
        original = case.fixture.review_list.read_bytes()
        snapshot = review_page.build_snapshot(case.root)
        with patch.object(self.server.review_cache, 'get', return_value=snapshot):
            shell = self.request(review_page.PAGE_PATH + '?show=all')
            self.assertEqual(shell.status, 200)
            self.assertNotIn(b'data-filter-value="change"', shell.body)
            embedded = shell.body.split(b'data-review-index>', 1)[1].split(b'</script>', 1)[0]
            self.assertEqual({entry['key'] for entry in test_review_page.unpack_index(embedded.decode())}, {question})
            index = self.request(review_page.PAGE_PATH + '?index=1')
            self.assertEqual(index.status, 200)
            entries = test_review_page.unpack_index(json.dumps(json.loads(index.body)['index']))
            self.assertEqual({entry['key'] for entry in entries}, {question})
            link = self.request(review_page.PAGE_PATH + '?' + urlencode({'item': key}))
            self.assertEqual((link.status, link.headers['location']), (303, review_page.card_url(key)))
            lookup = self.request(review_page.PAGE_PATH + '?' + urlencode({'filed': key}))
            self.assertEqual(json.loads(lookup.body), {'url': review_page.card_url(key)})
            card = self.request(link.headers['location'])
            self.assertEqual(card.status, 200)
            self.assertIn(b'<template data-card-body><div class="list-panel review-panel change">', card.body)
            self.assertIn(b'name="row" value="page-owner/C1"', card.body)
        self.assertEqual(case.fixture.review_list.read_bytes(), original)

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
                        self.assertEqual(gzip.decompress(wire) if compressed else wire, snapshot.full_index.body)
                    finally:
                        connection.close()

    def test_review_returns_the_kept_page_and_checks_again_after_a_quiet_period(self) -> None:
        case = self.review_fixture()
        key = case.question()
        path = case.question_path(key)
        published = threading.Event()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False, interval=30,
                                                on_review_publication=published.set)
        self.addCleanup(cache.close)
        old = cache.retained()
        _ = path.write_text(path.read_text().replace(old.records[key].title, 'A different layout?'))
        with patch.object(self.server, 'review_cache', cache):
            page = self.request(review_page.PAGE_PATH)
            self.assertIn(b' data-checking data-request-timeout-seconds=', page.body)
            version = review_page.PAGE_PATH + '?version=1'
            before = cast(dict[str, object], json.loads(self.request(version).body))
            self.assertEqual((before['version'], before['checking']), (old.version, True))
            cache.start()
            self.assertTrue(published.wait(TEST_HANG_GUARD_SECS))
            after = cast(dict[str, object], json.loads(self.request(version).body))
            self.assertFalse(after['checking'])
            self.assertNotEqual(after['version'], old.version)
            self.assertEqual(cache.retained().records[key].title, 'A different layout?')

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
        readers = self.server.studio_cache.readers
        prior = readers.saves
        sent: list[int] = []
        flush = SimpleHTTPRequestHandler.flush_headers

        def send_headers(handler: SimpleHTTPRequestHandler) -> None:
            sent.append(readers.saves)
            flush(handler)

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
                SimpleHTTPRequestHandler, 'flush_headers', send_headers), patch.object(
                serve.ReviewLinksHandler, 'json_response', response), patch.object(
                change_page, 'deliver', side_effect=deliver):
            self.assertEqual(self.post(review_page.PAGE_PATH, case.card_body(cache.get(), key, 'later')+'&later=2030-12-02T18%3A30')[0], 200)
            self.assertTrue(complete.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(events, ['invalidate', 'respond', 'deliver'])
            self.assertGreater(sent[0], prior)

    def test_change_verdict_reply_does_not_wait_for_the_review_publication(self) -> None:
        # List 5921: the reply waited up to 46 s for the lock of a New item save.
        case = self.review_fixture(changes=1)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        key = 'page-owner/C1'
        replied, published = threading.Event(), threading.Event()

        def publish(row: str) -> None:
            self.assertEqual(row, key)
            if replied.wait(TEST_HANG_GUARD_SECS):
                published.set()

        headers = {review_page.DELIVERY_RESULT_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded'}
        with (patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'),
              patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_page, 'send_to_staff', return_value=None) as send,
              patch.object(cache, 'publish_delivery_result', side_effect=publish)):
            try:
                form = case.card_body(cache.get(), key, 'not works', 'The menu hides a choice.')
                status, _, result = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
            finally:
                replied.set()
            self.assertTrue(published.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(status, 200, result)
        self.assertIs(result['detail_closed'], True)
        self.assertIs(result['delivery_pending'], False)
        send.assert_called()

    def test_review_words_http_reports_a_retry_and_its_confirmed_replay(self) -> None:
        case = self.review_fixture()
        row = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        owner = snapshot.records[row].owner
        body = case.card_body(snapshot, row, 'later', 'Keep the notes.') + '&later=2099-12-02T18%3A30'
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
        record = case.legacy_investigation()
        key = review_items.investigation_record_key(record)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        body = case.card_body(cache.get(), key, 'read', 'Keep the notes.')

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
                    _ = self.post_kept(review_page.PAGE_PATH, case.card_body(before, proposal, 'decline'), "Decline", "")
                after_decline = next(item for item in review_items.read(case.root) if item.key == proposal)
                self.assertEqual((after_decline.state, after_decline.owner), (before_decline.state, before_decline.owner))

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
        doc = case.fixture.production_copy("destination")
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
            _ = self.post_kept(review_page.PAGE_PATH, form, "Approve", "")
            self.assertEqual(deliveries, [])
            fresh, _ = cache.publish_record(cache.get(), proposal)
            self.assertEqual(fresh.records[proposal].owner, runner.id)
            status, body = self.post(review_page.PAGE_PATH, case.card_body(fresh, proposal, 'approve'))
            self.assertEqual(status, 200, body)
            self.assertNotIn(b'"applied": false', body)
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
        from scripts.review_links.test_review_submissions import PNG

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

            with self.subTest(operation='read picture answers for a Not works verdict'):
                keeper = fixture_member('producer', name='morty')
                shot = case.fixture.temporary / 'picture.png'
                _ = shot.write_bytes(base64.b64decode(PNG))
                directory = images.images_root(case.root)
                picture = image_store.register_file(shot, directory, 'Picture to delete')
                identity = picture['id']
                live_identity = image_store.register_file(shot, directory, 'Picture to keep')['id']
                item = the_list.add(keeper.id, 'Check the picture', owner=case.fixture.unit.id, source='nate',
                                    changes={'evidence': f'See {images.PAGE_PATH}#image={live_identity}.'})
                words = f'Check {images.PAGE_PATH}#image={identity}.'
                _ = the_list.file_change_verdict_report(item.id, key, words, title=item.title)
                image_store.write_answers(directory, image_store.new_answers(picture))
                shutil.rmtree(directory / identity)
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(images.main(['clean-links', '--write']), 0)
                answers, = directory.glob(f'*{identity}.json')
                saved_answers = answers.read_bytes()
                answers.unlink()
                answers.mkdir()
                form = case.card_body(cache.get(), key, 'not works', words)

                status, body = self.post(review_page.PAGE_PATH, form)
                self.assertEqual(status, 400, body)
                self.assertIn(b'Cannot check the picture links. Try again.', body)
                page = change_page.ReviewPage(case.fixture.review_list, case.fixture.production, ('C1',), '')
                self.assertIsInstance(case.status.slots(page, 'C1').verdict, change_page.NoDelivery)
                self.assertEqual(case.status.request_attempts, {})
                self.assertEqual(case.fixture.review_list.read_bytes(), before)

                answers.rmdir()
                _ = answers.write_bytes(saved_answers)
                status, body = self.post(review_page.PAGE_PATH, form)
                self.assertEqual(status, 200, body)
                self.assertTrue(case.fixture.delivery_done.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(case.fixture.proposal(key)['status'], 'dropped')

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
            for row, outcome, kind in (('C1', 'not works', list_records.ReportKind.CHANGE),
                                       ('C2', 'feedback', list_records.ReportKind.CHANGE),
                                       ('C3', 'validate', list_records.ReportKind.VALIDATION)):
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
                    self.assertEqual(report, list_records.ListReport(kind, key, words, validation_log=validation_log))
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
        self.assertTrue(answer_as_owner(key, 'The layout changed.', asked.question_id, recovered))

    def test_review_reports_whether_each_action_saved_words(self) -> None:
        case = self.review_fixture(changes=2)
        report = case.legacy_investigation()
        investigation_key = f'investigation/{report.owner}/{report.id}'
        question = case.question()
        change = 'page-owner/C2'
        delivery, _ = review_page.submit(case.root, case.body(change, 'question', 'Did the check pass?'), case.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        pending = case.status.slots(delivery.page, delivery.row).question
        assert isinstance(pending, change_page.OpenQuestion)
        with patch.object(answer_sources, 'file_saved_review'):
            self.assertTrue(answer_as_owner(change, 'The check passed.', pending.question_id, case.status))
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_page, 'deliver')):
            for key, action, words, answer, expected in (
                (investigation_key, 'read', 'I checked the repair.', 'marked read', True),
                (question, 'answer', 'Use the wide layout.', 'Use the wide layout.', True),
                (change, 'read', 'These words are still a draft.', 'marked read', False),
            ):
                with self.subTest(key=key, action=action):
                    form = case.card_body(cache.get(), key, action, words)
                    status, body = self.post(review_page.PAGE_PATH, form)
                    self.assertEqual(status, 200, body)
                    result = cast(dict[str, object], json.loads(body))
                    self.assertEqual(result['answer'], answer)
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

    def test_a_review_save_report_without_a_manifest_leaves_the_store_absent(self) -> None:
        morty, case, cache = self.review_save_fault_fixture()
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep these words.')
        removed_root = self.root / 'removed'
        empty_cache = review_page.ReviewSnapshotCache(removed_root, start_worker=False)
        with patch.object(self.server, 'review_cache', empty_cache):
            status, report = self.review_save_report(form, secrets.token_hex(16), 'The reply was lost.')
        self.assertEqual((status, report), (403, {'reason': 'Report the save from Review.'}))
        self.assertFalse(removed_root.exists())
        self.assertEqual(investigation.records(morty.id), [])

    def test_a_refused_save_alerts_the_duty_holder_on_review_and_studio(self) -> None:
        holder, case, cache = self.review_save_fault_fixture()
        key = 'page-owner/C1'
        words = 'Keep the draft words.'
        form = case.card_body(cache.get(), key, 'works', words)
        for path, referral, page in ((review_page.PAGE_PATH, review_page.PAGE_PATH, 'Review'),
                                     (list_page.STUDIO_CARD_PATH, studio_page.PAGE_PATH, 'Studio')):
            with self.subTest(page=page):
                attempt = secrets.token_hex(16)
                changed = re.sub(r'revision=[^&]+', 'revision=stale', form)
                _ = self.post_kept(path, changed, "Works", words, attempt=attempt)
                self.assertEqual(self.review_save_report(form, attempt, "lost", referral=referral),
                                 (200, {"outcome": "saved", "words_saved": True}))
                # A retry without a first save is still an invalid request.
                attempt = secrets.token_hex(16)
                reason = "No saved Review words were found."
                status, body = self.post(path, form + "&feedback_retry=1",
                                         headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
                self.assertEqual((status, json.loads(body)), (400, {'reason': reason, 'failure_attempt': attempt}))
                status, result = self.review_save_report(form, attempt, reason, referral=referral)
                self.assertEqual((status, result), (200, {'outcome': 'refused', 'reason': reason,
                    'save_fault': 'Save failed at 7:30 AM; sent to save-holder', 'alert_pending': False}))
                self.assert_save_fault(result)
                self.assertIn(f'Page: {page}.', self.save_alerts[-1])
                self.assertIn(key, self.save_alerts[-1])
                self.assertIn("Check the failed operation on the page.", self.save_alerts[-1])
                self.assertNotIn(words, self.save_alerts[-1])
        self.assertEqual(len(self.save_alerts), 2)
        self.assertEqual(investigation.records(holder.id), [])
        self.assertEqual(the_list.records(holder.id), [])

    def test_missing_save_retries_after_restart_without_another_report(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep the draft words.')
        attempt, reason = secrets.token_hex(16), 'The connection dropped.'
        with patch.object(review_save_bug, '_send', return_value=review_save_bug.UNSENT):
            status, result = self.review_save_report(form, attempt, reason, retry_alert=False)
        self.assertEqual((status, result), (200, {'outcome': 'missing', 'reason': reason,
            'save_fault': 'Save failed at 7:30 AM. ' + review_save_bug.UNSENT, 'alert_pending': True}))
        self.assertEqual(self.save_alerts, [])
        with (patch.object(self.server, "delivery_status", change_page.DeliveryStatus(case.root)),
              patch.object(review_save_bug, "datetime", wraps=datetime) as clock):
            clock.now = Mock(return_value=datetime.now(timezone.utc) + timedelta(hours=1))
            self.server.recover_alerts(True)
            self.server.recover_alerts(True)
        self.assertEqual(len(self.save_alerts), 1)
        self.assert_save_fault(self.review_save_report(form, attempt, reason)[1])

    def test_review_refusal_arrives_while_the_fault_store_is_locked(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep the words.')
        attempt = secrets.token_hex(16)
        lock = record_store.state_root() / ".review-save-faults" / "state.lock"
        lock.parent.mkdir(exist_ok=True)
        with file_lock.exclusive(lock):
            status, body = self.post(review_page.PAGE_PATH, form + "&feedback_retry=1",
                                     headers={review_page.SAVE_ATTEMPT_HEADER: attempt}, wait_for_delivery=False)
            self.assertEqual((status, json.loads(body)), (400, {"reason": "No saved Review words were found.",
                                                                 "failure_attempt": attempt}))
            self.assertEqual(self.save_alerts, [])
        self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(len(self.save_alerts), 1)

    def test_review_save_refusal_survives_a_failed_fault_write(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep the words.')
        attempt = secrets.token_hex(16)
        with patch.object(review_save_bug, "_write", side_effect=OSError("disk full")):
            status, body = self.post(review_page.PAGE_PATH, form + "&feedback_retry=1",
                                     headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
            self.assertEqual((status, json.loads(body)), (400, {"reason": "No saved Review words were found.",
                                                                 "failure_attempt": attempt}))
            self.assertEqual(self.review_save_report(form, attempt, "lost", retry_alert=False), (200, {
                "outcome": "refused", "reason": "No saved Review words were found.", "alert_pending": True}))
        self.assertEqual(self.save_alerts, [])
        self.assert_save_fault(self.review_save_report(form, attempt, "lost")[1])

    def test_repeated_review_save_refusals_count_each_attempt_once(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep the words.')
        invalid = form + "&feedback_retry=1"
        _ = write_config_fixture(conf.path("review_links"), "save_fault.repeat_minutes=2\n")
        with patch.object(review_save_bug, "datetime", wraps=datetime) as clock:
            for minute in (0, 1, 2):
                clock.now = Mock(return_value=datetime(2026, 6, 3, 12, tzinfo=timezone.utc) + timedelta(minutes=minute))
                attempt = secrets.token_hex(16)
                status, body = self.post(review_page.PAGE_PATH, invalid, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
                self.assertEqual((status, json.loads(body)), (400, {"reason": "No saved Review words were found.",
                                                                     "failure_attempt": attempt}))
                self.assert_save_fault(self.review_save_report(form, attempt, "lost")[1])
        self.assertEqual(len(self.save_alerts), 2)
        self.assertIn("2 more since 7:30 AM", self.save_alerts[1])

    def test_successful_review_save_clears_a_refusal_alert(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'save.retry_seconds=1\n')
        key, reason = 'page-owner/C1', 'The disk could not write.'
        form = case.card_body(cache.get(), key, 'works', 'Keep the verdict.')
        attempt = secrets.token_hex(16)
        with patch.object(cache, 'save', side_effect=OSError(reason)):
            status, reply = self.post(review_page.PAGE_PATH, form, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
        self.assertEqual((status, json.loads(reply)),
                         (503, {'reason': 'The answer could not be saved.', 'failure_attempt': attempt}))
        status, report = self.review_save_report(form, attempt, 'The connection dropped.')
        self.assertEqual((status, report['outcome']), (200, 'refused'))
        self.assert_save_fault(report)
        status, _ = self.post(review_page.PAGE_PATH, form,
                              headers={review_page.SAVE_ATTEMPT_HEADER: secrets.token_hex(16)})
        self.assertEqual(status, 200)
        first, clear = self.save_alerts
        self.assertIn('The answer could not be saved.', first)
        self.assertIn('Review saves work again since', clear)

    def test_held_review_save_refusal_recovers_the_alert_after_a_lost_result(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=1\n')
        key, words = 'page-owner/C1', 'Keep my held words.'
        form = case.card_body(cache.get(), key, 'works', words)
        form = re.sub(r'revision=[^&]+', 'revision=stale', form)
        attempt = secrets.token_hex(16)
        marked = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                  review_page.SAVE_ATTEMPT_HEADER: attempt}
        with (patch.object(send_hold, 'RELEASE_GRACE_SECONDS', 0.0),
              patch.object(self.server, "store_folder", case.root),
              patch.object(review_link, "review_root", return_value=case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            status, hold, fields = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=marked)
            self.assertEqual((status, hold), (202, 'held'))
            status, hold, reply = self.held_result(f"{send_hold.HOLD_PATH}/{fields['hold']}")
            self.assertEqual((status, hold, reply.get("applied")), (200, '', False), reply)
            note = unapplied_saves.find(case.root, str(fields["hold"]))
            assert isinstance(note, unapplied_saves.Note)
            self.assertEqual(note.words, words)
            sent.assert_called_once()
            self.assertIn(words, str(sent.call_args))
        self.assertTrue(self.review_posts.wait_until_none_run())
        with patch.object(self.server.send_holds, 'result', return_value=send_hold.HoldState.MISSING):
            status, hold, expired = self.held_result(f"{send_hold.HOLD_PATH}/{fields['hold']}")
        self.assertEqual((status, hold, expired), (404, '', {
            'reason': 'This send was undone or its result expired.', 'hold_state': 'missing',
            'keep_seconds': send_hold.result_keep_seconds()}))
        status, report = self.review_save_report(form, attempt, cast(str, expired['reason']))
        self.assertEqual(status, 200)
        self.assertEqual(report, {"outcome": "saved", "words_saved": True, "hold": fields["hold"]})
        self.assertEqual(self.save_alerts, [])

    def test_lost_review_replies_wait_for_their_own_outcomes(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        first = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep the first words.')
        second = case.card_body(cache.get(), 'page-owner/C2', 'works', 'Keep the second words.')
        first_attempt, second_attempt = secrets.token_hex(16), secrets.token_hex(16)
        lost = 'The connection dropped.'
        entered = {first: threading.Event(), second: threading.Event()}
        release = {first: threading.Event(), second: threading.Event()}

        def refuse(body: str, _status: change_page.DeliveryStatus, *, request: str) -> review_page.ReviewSave:
            self.assertEqual(request, first_attempt if body == first else second_attempt)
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
                release[first].set()
                self.assertEqual(requests[0].result(TEST_HANG_GUARD_SECS)[0], 409)
                status, report = self.review_save_report(first, first_attempt, lost)
                self.assertEqual((status, report['outcome'], report['reason']),
                                 (200, 'refused', 'The first card changed.'))
                self.assert_save_fault(report)
                self.assertEqual(self.review_save_report(second, second_attempt, lost), (202, {'outcome': 'pending'}))
            finally:
                for ready in release.values():
                    ready.set()
            self.assertEqual(requests[1].result(TEST_HANG_GUARD_SECS)[0], 409)
            self.assertTrue(self.review_posts.wait_until_none_run())
        alert, = self.save_alerts
        self.assertIn('Check the failed operation on the page.', alert)
        self.assertNotIn('The first card changed.', alert)

    def test_lost_review_reply_uses_the_existing_refusal_alert(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        first = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep these words.')
        second = case.card_body(cache.get(), 'page-owner/C2', 'works', 'Keep the other words.')
        attempt, existing_attempt = secrets.token_hex(16), secrets.token_hex(16)
        entered, release = threading.Event(), threading.Event()
        lost, refused = 'The connection dropped.', 'The card changed.'

        def refuse(body: str, _status: change_page.DeliveryStatus, *, request: str) -> review_page.ReviewSave:
            self.assertEqual(request, attempt if body == first else existing_attempt)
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
            finally:
                release.set()
            self.assertEqual(pending.result(TEST_HANG_GUARD_SECS)[0], 409)
            self.assertTrue(self.review_posts.wait_until_none_run())
        status, report = self.review_save_report(first, attempt, lost)
        self.assertEqual((status, report['outcome'], report['reason']), (200, 'refused', refused))
        self.assert_save_fault(report)
        self.assertEqual(len(self.save_alerts), 1)

    def test_review_hold_size_refusal_keeps_draft_words_out_of_the_alert(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=1\n'
                                 + '# whole: 1..3\nnew_item.max_total_image_bytes=3\n'
                                 + '# whole: 1..64\nnew_item.max_page_data_bytes=64\n'
                                 + '# whole: 1..64\nnew_item.max_bug_page_state_bytes=64\n')
        words = 'Keep these words.\n' * 15_000
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', words)
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        reason = 'The send is empty or too large.'
        status, hold, refusal = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual((status, hold, refusal['reason']), (400, '', reason))
        status, report = self.review_save_report(form, cast(str, refusal.get('failure_attempt', attempt)), reason)
        self.assertEqual(status, 200)
        self.assertEqual(refusal['failure_attempt'], attempt)
        self.assert_save_fault(report)
        self.assertIn(reason, self.save_alerts[0])
        self.assertNotIn(words, self.save_alerts[0])

    def test_lost_review_reply_without_a_receipt_sends_the_connection_alert(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        words = 'Keep the words from the request that did not arrive.'
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', words)
        lost = 'The connection dropped.'
        attempt = secrets.token_hex(16)
        status, report = self.review_save_report(form, attempt, lost)
        self.assertEqual((status, report['outcome'], report['reason']), (200, 'missing', lost))
        self.assert_save_fault(report)
        self.assertIn(lost, self.save_alerts[0])
        self.assertNotIn(words, self.save_alerts[0])
        with patch.object(cache, 'save') as save:
            status, _ = self.post(review_page.PAGE_PATH, form, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
        self.assertEqual(status, 404)
        save.assert_not_called()
        status, repeated = self.review_save_report(form, secrets.token_hex(16), lost)
        self.assertEqual((status, repeated['outcome'], repeated['reason']), (200, 'missing', lost))
        self.assert_save_fault(repeated)
        self.assertEqual(len(self.save_alerts), 1)

    def test_lost_review_reply_after_a_save_sends_no_alert(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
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
        self.assertEqual(self.save_alerts, [])

    def test_review_receipts_end_after_the_retention_time(self) -> None:
        _ = write_config_fixture(conf.path('review_links'), 'snapshot_retention_seconds=604800\nsnapshot_sweep_seconds=3600\n')
        _ = self.enterContext(patch.object(self.server, 'service_actions'))
        attempts = serve.ReviewSaveAttempts(Path(self.enterContext(tempfile.TemporaryDirectory())))
        saved = serve.SavedReviewAttempt(True, serve.ReviewHoldAbsent.DIRECT_SAVE)

        def submit(hold: str) -> send_hold.HeldFields:
            return {'hold': hold, 'seconds': 30}

        def direct() -> str:
            attempt = secrets.token_hex(16)
            _ = attempts.start_save(attempt)
            attempts.finish(attempt, saved)
            return attempt

        def held() -> tuple[str, str, str]:
            hold, first, second = send_hold.new_hold_id(), secrets.token_hex(16), secrets.token_hex(16)
            for attempt in (first, second):
                _ = attempts.hold(attempt, hold, submit)
            attempts.finish(hold, saved)
            return hold, first, second

        def path(attempt: str) -> Path:
            return attempts.folder / attempt[:2] / f'{attempt}.json'

        old, recent, active, unreadable = direct(), direct(), direct(), direct()
        _ = path(unreadable).write_text('{', encoding='utf-8')
        cut = path(old).with_name(f'.{old}.json.1.cut.tmp')
        _ = cut.write_text('{', encoding='utf-8')
        ended, kept = held(), held()
        now = time.time()
        for receipt in attempts.folder.glob('??/*'):
            os.utime(receipt, (now - 604_900, now - 604_900))
        for attempt in (recent, kept[2]):
            os.utime(path(attempt), (now - 604_700, now - 604_700))
        stays = {path(attempt) for attempt in (recent, active, *kept)}

        def sweep(expected: set[Path]) -> None:
            with patch.object(self.server, 'review_attempts', attempts), patch.object(self.server, 'next_sweep', 0.0):
                serve.ReviewLinksServer.service_actions(self.server)
            self.assertEqual(set(attempts.folder.glob('??/*')), expected)

        with attempts.retrying(active):
            sweep(stays)
        for attempt in kept[1:]:
            self.assertEqual(attempts.outcome(attempt, self.server.delivery_status), saved)
        for attempt in ended[1:]:
            self.assertEqual(attempts.outcome(attempt, self.server.delivery_status), serve.ReviewSaveAttemptState.MISSING)
        missing = {path(attempt) for attempt in ended[1:]}
        sweep(stays - {path(active)} | missing)

    def interrupt_review_hold(self, form: str, path: str = review_page.PAGE_PATH) -> dict[str, str]:
        hold, attempt = send_hold.new_hold_id(), uuid4().hex
        headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: hold, review_page.SAVE_ATTEMPT_HEADER: attempt,
                   "Content-Type": "application/x-www-form-urlencoded"}
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        with self.list_stop():
            status, _, reply = self.held_http("POST", path, form.encode(), headers=headers)
            self.assertEqual((status, reply.get("hold")), (202, hold))
            self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        self.assertEqual(self.server.review_attempts.start_save(attempt), hold)
        return headers

    def restart_with_damaged_hold(self, hold: str) -> serve.StudioSendHolds:
        folder = self.server.store_folder / send_hold.HOLD_FOLDER
        _ = (folder / f"{hold}.json").write_text("{")
        attempts = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        restarted = serve.StudioSendHolds(folder, send_hold.replay_to("127.0.0.1", self.port), attempts=attempts)
        self.addCleanup(restarted.stop_if_idle)
        _ = self.enterContext(patch.object(self.server, "review_attempts", attempts))
        _ = self.enterContext(patch.object(self.server, "send_holds", restarted))
        restarted.recover()
        return restarted

    def test_damaged_hold_without_a_form_digest_stays_pending(self) -> None:
        self.check_damaged_list_mark_read(legacy=True)

    def test_damaged_list_mark_read_waits_for_the_original_words(self) -> None:
        self.check_damaged_list_mark_read(other_words="Keep the title.")

    def test_damaged_hold_recovers_list_mark_read_after_restart(self) -> None:
        self.check_damaged_list_mark_read()

    def check_damaged_list_mark_read(self, *, other_words: str = "", legacy: bool = False) -> None:
        keeper, _, item, _, _ = self.go_fixture()
        self.answer_list_question(keeper, item.id, "The menu is ready.")
        signed = list_page.signed_tag_request(self.root, keeper.id, item.id)
        form = urlencode({"keeper": keeper.id, "id": item.id, "action": "read", "words": "", "until": "", **signed})
        headers = self.interrupt_review_hold(form, studio_page.PAGE_PATH)
        saved = the_list.mark_read(keeper.id, item.id, source=list_records.PAGE_SOURCE,
                                   page_request=list_records.PageRequest(signed["request"], "read", ""))
        hold = headers[send_hold.REQUEST_HEADER]
        receipt = self.server.review_attempts.folder / hold[:2] / f"{hold}.json"
        if legacy:
            fields = cast(dict[str, object], json.loads(receipt.read_bytes()))
            _ = fields.pop("digest")
            _ = receipt.write_text(json.dumps(fields))
        restarted = self.restart_with_damaged_hold(hold)
        with patch.object(restarted, "hold", wraps=restarted.hold) as submit:
            if legacy or other_words:
                before = receipt.read_bytes()
                repeated = form.replace("words=", urlencode({"words": other_words}))
                self.assertEqual(self.held_http("POST", studio_page.PAGE_PATH, repeated.encode(), headers=headers),
                                 (202, "held", {"hold": hold, "seconds": 0}))
                self.assertEqual(receipt.read_bytes(), before)
                self.assertEqual(list_records.load(keeper.id, item.id), saved)
                submit.assert_not_called()
                if legacy:
                    return
            self.assertEqual(self.held_http("POST", studio_page.PAGE_PATH, form.encode(), headers=headers),
                             (200, "", {"outcome": "saved", "words_saved": True, "hold": hold}))
            submit.assert_not_called()
        attempt = headers[review_page.SAVE_ATTEMPT_HEADER]
        self.assertEqual(self.server.review_attempts.outcome(attempt, self.server.delivery_status),
                         serve.SavedReviewAttempt(True, hold))
        self.assertEqual(list_records.load(keeper.id, item.id), saved)

    def test_damaged_mark_read_keeps_draft_words_and_allows_the_next_press(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        key = case.change_with_unread_answer()
        words = "read"
        snapshot, _ = cache.publish_record(cache.get(), key)
        form = case.card_body(snapshot, key, "read", words)
        headers = self.interrupt_review_hold(form)
        hold = headers[send_hold.REQUEST_HEADER]
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        _ = self.enterContext(patch.object(self.server, "review_cache", cache))
        _ = cache.publish_record(cache.get(), key)
        _ = cache.save(form, case.status, request=headers[review_page.SAVE_ATTEMPT_HEADER])
        item = cache.get().records[key]
        self.assertFalse(item.unread_answer)
        self.assertNotIn(words, [event.words for event in item.log])
        restarted = self.restart_with_damaged_hold(hold)
        with (patch.object(restarted, "hold", wraps=restarted.hold) as submit,
              patch.object(cache, "save", wraps=cache.save) as save,
              patch.object(change_page, "send_to_staff") as send):
            self.assertEqual(self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=headers),
                             (202, "held", {"hold": hold, "seconds": 0}))
            submit.assert_not_called()
            save.assert_not_called()
            send.assert_not_called()
        self.assertEqual(cache.get().records[key], item)
        later = send_hold.new_hold_id()
        headers.update({send_hold.REQUEST_HEADER: later, review_page.SAVE_ATTEMPT_HEADER: uuid4().hex})
        form = case.card_body(cache.get(), key, "works")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            status, _, reply = self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=headers)
            self.assertEqual((status, reply.get("hold")), (202, later))
            self.assertTrue(restarted.send_now(later))
            self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{later}")[0], 200)

    def test_damaged_hold_proof_read_error_preserves_the_receipt(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        form = case.card_body(cache.get(), "page-owner/C1", "works", "Keep these words.")
        headers = self.interrupt_review_hold(form)
        hold = headers[send_hold.REQUEST_HEADER]
        restarted = self.restart_with_damaged_hold(hold)
        receipt = self.server.review_attempts.folder / hold[:2] / f"{hold}.json"
        before = receipt.read_bytes()
        with (patch.object(unapplied_saves, "find", side_effect=OSError("Cannot read the receipt.")) as read,
              patch.object(restarted, "hold", wraps=restarted.hold) as submit):
            self.assertEqual(self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=headers),
                             (202, "held", {"hold": hold, "seconds": 0}))
            read.assert_called_once()
            submit.assert_not_called()
        self.assertEqual(receipt.read_bytes(), before)

    def test_lost_review_mark_read_reply_confirms_the_action_without_the_words(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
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
        self.assertEqual(self.save_alerts, [])

    def test_review_refuses_to_save_when_the_pending_receipt_cannot_persist(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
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

    def test_stored_review_retries_only_unfinished_saves(self) -> None:
        case = self.review_fixture(changes=3)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        attempts = self.server.review_attempts
        host = f"127.0.0.1:{self.port}"
        with (patch.object(self.server, "root", case.root), patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            for state, key in (("pending", "page-owner/C1"), ("temporary", "page-owner/C2"),
                               ("written", "page-owner/C3"), ("final", "page-owner/C1")):
                with self.subTest(state=state):
                    words = "Keep these words for " + state
                    attempt = uuid4().hex
                    form = (case.card_body(cache.get(), key, "works", words)
                            if state != "final" else case.body(key, "works", words))
                    _ = attempts.start_save(attempt)
                    if state in ("temporary", "final"):
                        attempts.finish(attempt, serve.RefusedReviewSave(503 if state == "temporary" else 409,
                                                                         "The save failed.", attempt))
                    elif state == "written":
                        _ = cache.save(form, case.status, request=attempt)
                    headers = {"Content-Type": "application/x-www-form-urlencoded", "Host": host,
                               "Origin": f"http://{host}", review_page.SAVE_ATTEMPT_HEADER: attempt}
                    hold = self.server.send_holds.hold(review_page.PAGE_PATH, headers, form.encode(), 0)["hold"]
                    status, _, reply = self.held_result(f"{send_hold.HOLD_PATH}/{hold}")
                    self.assertEqual(status, 409 if state == "final" else 200, reply)
                    if state == "final":
                        self.assertEqual(reply["failure_attempt"], attempt)
                        continue
                    self.assertTrue(reply["words_saved"])
                    records = review_items.records_by_key(case.root, key, staff.snapshot())
                    item = review_page.pick_list_review(records, staff.snapshot())
                    assert item is not None
                    self.assertEqual(sum(words in event.words for event in item.log), 1)

    def test_review_attempt_headers_share_one_saved_request(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        for seconds, key in ((0, "page-owner/C1"), (30, "page-owner/C2")):
            with self.subTest(seconds=seconds), capture_sender("send_to_staff"):
                _ = write_config_fixture(conf.path("review_links"), f"undo_seconds={seconds}\n")
                hold = send_hold.new_hold_id()
                form = case.card_body(cache.get(), key, "works", "Save the verdict once.")
                attempts = [uuid4().hex, uuid4().hex]
                for index, attempt in enumerate(attempts):
                    headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: hold,
                               "Content-Type": "application/x-www-form-urlencoded",
                               review_page.SAVE_ATTEMPT_HEADER: attempt}
                    status, _, reply = self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=headers)
                    if seconds:
                        self.assertEqual((status, reply.get("hold")), (202, hold), reply)
                    else:
                        self.assertEqual(status, 200, (index, reply))
                if seconds:
                    self.assertTrue(self.server.send_holds.send_now(hold))
                    self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{hold}")[0], 200)
                self.assertTrue(self.review_posts.wait_until_none_run())
                outcomes = [self.server.review_attempts.outcome(attempt, case.status) for attempt in attempts]
                self.assertIsInstance(outcomes[0], serve.SavedReviewAttempt)
                self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(self.hold_states(), ["released", "released"])

    def test_review_restart_recovers_a_save_when_completion_cannot_persist(self) -> None:
        for held in (False, True):
            with self.subTest(held=held):
                self.check_review_save_with_lost_completion(held=held)

    def test_lost_held_review_reply_uses_the_saved_outcome_after_expiry(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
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
        self.assertEqual(self.held_result(f'{send_hold.HOLD_PATH}/{hold_id}')[0], 200)
        attempts = self.server.review_attempts
        old = time.time() - 8 * 86400
        for receipt in attempts.folder.glob("??/*.json"):
            os.utime(receipt, (old, old))
        self.server.expire_review_attempts(conf.read("review_links"))
        status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{hold_id}")
        self.assertEqual((status, result.get("words_saved")), (200, True))
        with patch.object(self.server.send_holds, 'result', return_value=send_hold.HoldState.MISSING):
            self.assertEqual(self.review_save_report(form, attempt, reason),
                             (200, {'outcome': 'saved', 'words_saved': True, 'hold': hold_id}))
        self.assertEqual(self.save_alerts, [])

    def test_accepted_review_hold_survives_a_lost_reply_and_receipt_write_failure(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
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
        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        reopened = serve.ReviewSaveAttempts(folder)
        restarted = serve.StudioSendHolds(hold_folder, send_hold.replay_to('127.0.0.1', self.port), attempts=reopened)
        self.addCleanup(restarted.stop_if_idle)
        with (patch.object(self.server, 'review_attempts', reopened),
              patch.object(self.server, 'send_holds', restarted), patch.object(change_page, 'send_to_staff')):
            restarted.recover()
            self.assertEqual(self.review_save_report(form, attempt, 'The admission reply was lost.'),
                             (202, {'outcome': 'pending'}))
            self.assertTrue(restarted.send_now(hold_id))
            self.assertEqual(self.held_result(f'{send_hold.HOLD_PATH}/{hold_id}')[0], 200)
        rows = {row['#']: row for row in change_review.review_rows(case.fixture.review_list)}
        self.assertEqual(rows['C1']['Verdict'], 'works: Keep the held verdict.')
        self.assertEqual(self.save_alerts, [])

    def test_review_refuses_a_hold_when_its_id_cannot_persist(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep these verdict words.')
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        with (patch.object(self.server.review_attempts, '_persist_pending', side_effect=OSError('Receipt write failed.')),
              patch.object(self.server.send_holds, 'hold') as hold):
            status, marker, reply = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual((status, marker, reply), (503, 'refused', {
            'reason': 'The server could not record the hold.', 'failure_attempt': attempt, 'code': 'console_down'}))
        hold.assert_not_called()
        self.assertEqual(self.hold_states(), [])
        self.assertTrue(self.review_posts.wait_until_none_run())
        _, report = self.review_save_report(form, attempt, 'The admission reply was lost.')
        self.assertEqual(report['outcome'], 'refused')
        self.assert_save_fault(report)

    def test_hold_refusal_finishes_its_alert_before_cleanup(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep these verdict words.')
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        report_failure = handler.report_review_failure
        stop_if_idle = self.server.send_holds.stop_if_idle
        stop_results: list[bool] = []

        def delayed_failure(active: serve.ReviewLinksHandler, reason: str, fields: dict[str, list[str]],
                            failure_attempt: str) -> None:
            started.set()
            try:
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
                report_failure(active, reason, fields, failure_attempt)
            finally:
                finished.set()

        def try_to_stop() -> bool:
            idle = stop_if_idle()
            stop_results.append(idle)
            release.set()
            return idle

        with (patch.object(self.server.review_attempts, '_persist_pending', side_effect=OSError('Receipt write failed.')),
              patch.object(handler, 'report_review_failure', delayed_failure)):
            try:
                status, marker, _ = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
                self.assertEqual((status, marker), (503, 'refused'))
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                with patch.object(self.server.send_holds, 'stop_if_idle', try_to_stop):
                    self.finish_background_writes()
                self.assertFalse(stop_results[0], 'Cleanup accepted a hold with a save alert in progress.')
                self.assertTrue(finished.is_set())
            finally:
                release.set()
                if started.is_set():
                    self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
        alert, = self.save_alerts
        self.assertIn('The server could not record the hold.', alert)

    def check_review_retry(self, failure: str) -> None:
        _, case, cache = self.review_save_fault_fixture()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        key, attempt = "page-owner/C1", secrets.token_hex(16)
        words = "Keep the verdict after " + failure
        form = case.card_body(cache.get(), key, "works", words)
        headers = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded",
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        status, _, held = self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual(status, 202)
        hold_id = cast(str, held["hold"])
        folder = self.server.store_folder / send_hold.HOLD_FOLDER
        holds = self.server.send_holds
        connect, send = HTTPConnection.connect, HTTPConnection.send

        def refuse_replay(connection: HTTPConnection) -> None:
            if connection.timeout == send_hold.REPLAY_TIMEOUT_SECONDS:
                raise ConnectionRefusedError("The replay connection was refused.")
            connect(connection)

        def fail_transmission(connection: HTTPConnection, data: bytes) -> None:
            if connection.timeout == send_hold.REPLAY_TIMEOUT_SECONDS:
                raise BrokenPipeError("Replay transmission stopped.")
            send(connection, data)

        with ExitStack() as fault:
            if failure == "write":
                _ = fault.enter_context(patch.object(holds, "_write", side_effect=OSError("Release write failed.")))
            elif failure == "read only":
                folder.chmod(0o500)
                _ = fault.callback(folder.chmod, 0o700)
            elif failure == "connect":
                _ = fault.enter_context(patch.object(HTTPConnection, "connect", refuse_replay))
            else:
                _ = fault.enter_context(patch.object(HTTPConnection, "send", fail_transmission))
            with patch.object(cache, "save", wraps=cache.save) as save:
                self.assertTrue(holds.send_now(hold_id))
                self.assertIs(holds.result(hold_id, wait=0.5), send_hold.HoldState.PENDING)
                self.assertTrue(holds.stop_when_idle(TEST_HANG_GUARD_SECS))
                save.assert_not_called()
            self.assertEqual(self.hold_states(), ["pending" if failure in ("write", "read only") else "applying"])
            status, report = self.review_save_report(form, attempt, "The held reply was lost.")
            if failure in ("write", "read only"):
                self.assertEqual((status, report), (
                    503, {"code": "console_down", "reason": "The server could not record the hold."}))
            else:
                self.assertEqual((status, report), (202, {"hold": ANY, "seconds": 0}))
            self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        restarted = serve.StudioSendHolds(folder, send_hold.replay_to("127.0.0.1", self.port),
                                          attempts=reopened)
        self.addCleanup(restarted.stop_if_idle)
        with (patch.object(self.server, "send_holds", restarted), patch.object(self.server, "review_attempts", reopened),
              patch.object(change_page, "send_to_staff"), patch.object(cache, "save", wraps=cache.save) as save):
            restarted.recover()
            if failure in ("write", "read only"):
                self.assertTrue(restarted.send_now(hold_id))
            endpoint = f"{send_hold.HOLD_PATH}/{hold_id}"
            self.assertEqual(self.held_result(endpoint)[0], 200)
            self.assertTrue(self.review_posts.wait_until_none_run())
            save.assert_called_once()
            self.assertEqual(self.review_save_report(form, attempt, "The held reply was lost."),
                             (200, {"outcome": "saved", "words_saved": True, "hold": hold_id}))
            self.assertEqual(self.held_http("POST", endpoint + "/confirm")[0], 200)
            self.assertEqual(self.held_result(endpoint)[0], 404)
        self.assertEqual(self.save_alerts, [])

    def test_review_retry_after_release_write_failure(self) -> None:
        self.check_review_retry("write")

    def test_review_retry_after_connection_refusal(self) -> None:
        self.check_review_retry("connect")

    def test_review_retry_after_read_only_hold_folder(self) -> None:
        self.check_review_retry("read only")

    def test_review_retry_after_transmission_failure(self) -> None:
        self.check_review_retry("transmission")

    def test_interrupted_review_save_reads_only_the_question_in_the_attempt(self) -> None:
        case = self.review_fixture()
        key = case.question('Recover this saved Question')
        other = case.question('Leave this Question alone')
        snapshot = review_page.build_snapshot(case.root)
        source = snapshot.records[key].source
        unrelated = snapshot.records[other].source
        assert isinstance(source, review_items.QuestionSource)
        assert isinstance(unrelated, review_items.QuestionSource)
        words = 'Use the wide layout for this Question.'
        form = case.card_body(snapshot, key, 'answer', words)
        attempt = secrets.token_hex(16)
        _ = self.server.review_attempts.start_save(attempt)
        interrupted = self.server.review_attempts.interrupted(attempt)
        assert isinstance(interrupted, serve.InterruptedReviewSave)
        event = review_events.ReviewLog(interrupted.since, 'nate', 'Answer: ' + words)
        for record in (source.record, unrelated.record):
            update_registration.write_question_record(replace(record, status='closed', item={
                **record.item, 'review_log': review_events.encode((event,)),
            }))
        with (patch.object(self.server, 'root', case.root), patch.object(self.server.review_cache, 'root', case.root),
              patch.object(record_store, 'read_header', wraps=record_store.read_header) as header):
            status, report = self.review_save_report(form, attempt, 'The reply was lost.')
        self.assertEqual(status, 200, report)
        self.assertEqual((status, report['outcome'], report['words_saved']), (200, 'saved', True))
        opened = {cast(Path, invocation.args[0]) for invocation in header.call_args_list}
        self.assertIn(source.record.path, opened)
        self.assertNotIn(unrelated.record.path, opened)

    def test_interrupted_review_save_uses_the_last_closed_question_in_queue_order(self) -> None:
        case = self.review_fixture()
        _, _, key, current, archive = case.linked_question_copies()
        words = 'Keep the answer on the selected Question.'
        form = case.card_body(review_page.build_snapshot(case.root), key, 'answer', words)
        attempt = secrets.token_hex(16)
        _ = self.server.review_attempts.start_save(attempt)
        interrupted = self.server.review_attempts.interrupted(attempt)
        assert isinstance(interrupted, serve.InterruptedReviewSave)
        event = review_events.ReviewLog(interrupted.since, 'nate', 'Answer: ' + words)
        update_registration.write_question_record(replace(current, status='closed', item={
            **current.item, 'since': '2026-11-12T12:00', 'review_log': review_events.encode((event,)),
        }))
        other_key = case.question('A Question follows the archived copy')
        other = update_registration.read_question_record(case.question_path(other_key))
        update_registration.write_question_record(replace(other, status='closed', item={
            **other.item, 'since': '2026-11-11T12:00', 'follows': 'Archived question copy',
        }))

        with (patch.object(self.server, 'root', case.root), patch.object(self.server.review_cache, 'root', case.root)):
            status, report = self.review_save_report(form, attempt, 'The reply was lost.')
        self.assertEqual((status, report.get('outcome'), report.get('words_saved')), (200, 'saved', True), report)
        copies = review_items.records_by_key(case.root, key, staff.snapshot(), states=(review_items.ReviewState.DONE,))
        self.assertEqual([review_items.source_path(item) for item in copies], [archive, current.path])

    def test_interrupted_review_save_recovers_the_open_copy_after_a_closed_copy(self) -> None:
        case = self.review_fixture()
        _, _, key, current, archive = case.linked_question_copies()
        update_registration.write_question_record(replace(current, item={
            **current.item, 'since': '2026-11-14T12:00',
        }))
        copies = review_items.records_by_key(case.root, key, staff.snapshot())
        self.assertEqual([review_items.source_path(item) for item in copies], [archive, current.path])
        self.assertEqual([item.state for item in copies], [review_items.ReviewState.DONE, review_items.ReviewState.OPEN])

        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        words = 'Keep the notes on the open Question.'
        form = case.card_body(cache.get(), key, 'later', words) + '&later=2099-12-02T18%3A30'
        attempt = secrets.token_hex(16)
        write_receipt = self.server.review_attempts._write  # pyright: ignore[reportPrivateUsage]

        def omit_saved_receipt(identity: str, receipt: serve.ReviewSaveReceipt | serve.ReviewAttemptHoldReference) -> None:
            if not isinstance(receipt, serve.SavedReviewAttempt):
                write_receipt(identity, receipt)

        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status), patch.object(change_page, 'send_to_staff')):
            with patch.object(self.server.review_attempts, '_write', omit_saved_receipt):
                status, body = self.post(review_page.PAGE_PATH, form, headers={review_page.SAVE_ATTEMPT_HEADER: attempt})
            self.assertEqual(status, 200, body)
            self.assertIsInstance(self.server.review_attempts.interrupted(attempt), serve.InterruptedReviewSave)
            self.assertNotIn(words, archive.read_text())
            self.assertIn(words, current.path.read_text())
            status, report = self.review_save_report(form, attempt, 'The reply was lost.')
        self.assertEqual((status, report.get('outcome'), report.get('words_saved')), (200, 'saved', True), report)

    def test_review_restart_recovers_an_interrupted_hold_replay_as_unknown(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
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
        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        folder = self.server.store_folder / send_hold.HOLD_FOLDER
        legacy = send_hold.failed('The send may have left. Check before you send again.')
        atomic_file.write_text_atomic(folder / f'{hold_id}.json', json.dumps(send_hold.released_file(legacy)))
        attempts_folder = self.server.review_attempts.folder
        recovered_attempts = serve.ReviewSaveAttempts(attempts_folder)
        replay = Mock()
        restarted = serve.StudioSendHolds(folder, replay, attempts=recovered_attempts)
        self.addCleanup(restarted.stop_if_idle)
        restarted.recover()
        self.assertFalse(restarted.send_now(hold_id))
        self.assertEqual(restarted.result(hold_id, wait=0), legacy)
        replay.assert_not_called()
        with patch.object(send_hold, 'result_keep_seconds', return_value=-1):
            restarted.expire()
            self.assertIs(restarted.result(hold_id, wait=0), send_hold.HoldState.CONFIRMED)
            restarted.expire()
        self.assertIs(restarted.result(hold_id, wait=0), send_hold.HoldState.MISSING)
        with (patch.object(self.server, 'review_attempts', serve.ReviewSaveAttempts(attempts_folder)),
              patch.object(self.server, 'send_holds', restarted)):
            self.assertEqual(self.review_save_report(form, attempt, 'The held reply was lost.'),
                             (202, {'outcome': 'unknown'}))
            self.assertEqual(self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers),
                             (202, 'held', {'hold': hold_id, 'seconds': 0}))
            self.assertFalse(restarted.send_now(hold_id))
        self.assertEqual(cache.get().records[key].state, review_items.ReviewState.OPEN)
        self.assertEqual(self.save_alerts, [])

    @staticmethod
    def stored_requests(write: Mock) -> list[str]:
        """Return the ID of each new request that the server stored."""
        calls = [cast(tuple[Path, str], call.args) for call in write.call_args_list]
        return [path.stem for path, text in calls if cast(dict[str, object], json.loads(text))['state'] == 'pending']

    def test_review_retries_a_refused_hold_with_a_new_id(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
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
            'reason': 'The server could not record the hold.', 'failure_attempt': attempt, 'code': 'console_down'}))
        self.assertEqual(self.hold_states(), [])
        self.assertTrue(self.review_posts.wait_until_none_run())
        _, report = self.review_save_report(form, attempt, 'The admission reply was lost.')
        self.assert_save_fault(report)
        self.assertTrue(self.review_posts.wait_until_none_run())
        next_attempt, next_hold = secrets.token_hex(16), send_hold.new_hold_id()
        with patch.object(send_hold, 'write_text_atomic', wraps=atomic_file.write_text_atomic) as write:
            self.assertEqual(self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers),
                             (status, marker, reply))
            # The result of the earlier report can still reach the disk after its reply.
            self.assertEqual(self.stored_requests(write), [])
            headers[send_hold.REQUEST_HEADER] = next_hold
            headers[review_page.SAVE_ATTEMPT_HEADER] = next_attempt
            self.assertEqual(self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers),
                             (202, 'held', {'hold': next_hold, 'seconds': 30}))
            self.assertEqual(self.stored_requests(write), [next_hold])
        with patch.object(change_page, 'send_to_staff'):
            self.assertTrue(self.server.send_holds.send_now(next_hold))
            self.assertEqual(self.held_result(f'{send_hold.HOLD_PATH}/{next_hold}')[0], 200)
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(self.review_save_report(form, next_attempt, 'The held reply was lost.'),
                         (200, {'outcome': 'saved', 'words_saved': True, 'hold': next_hold}))
        _, report = self.review_save_report(form, attempt, 'The admission reply was lost.')
        self.assertEqual(report, {'outcome': 'refused', 'reason': 'The server could not record the hold.'})
        self.assertIn('Review saves work again since', self.save_alerts[-1])

    def test_review_undo_stays_confirmed_after_the_hold_expires(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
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
        self.assertEqual(self.save_alerts, [])

    def test_two_response_saves_with_failed_delivery_send_one_alert(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        owner = fixture_member("producer", name="response-owner")
        for words in ("First reply.", "Second reply."):
            key, _, snapshot = self.answered_review_submission(case, cache, recipient=owner)
            form = case.card_body(snapshot, key, "read", words)
            headers = {send_hold.HOLD_HEADER: "1", review_page.SAVE_ATTEMPT_HEADER: secrets.token_hex(16)}
            with patch.object(change_page, "send_to_staff", side_effect=OSError("The owner is offline.")):
                status, reply = self.post(review_page.PAGE_PATH, form, headers=headers)
            self.assertEqual(status, 200)
            self.assert_pending_response(cast(dict[str, object], json.loads(reply)))
            self.assertEqual(len(self.save_alerts), 1)
        self.assertIn("Delivery failed.", self.save_alerts[0])

    def test_direct_response_delivery_failure_sends_the_alert_after_reply(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        lock = record_store.state_root() / ".review-save-faults" / "state.lock"
        lock.parent.mkdir(exist_ok=True)
        key, _, snapshot = self.answered_review_submission(case, cache)
        words = 'Thank you for the answer.\nKeep this line.'
        form = case.card_body(snapshot, key, 'read', words)
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=0\n')
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: '1', review_page.SAVE_ATTEMPT_HEADER: attempt}
        with patch.object(change_page, 'send_to_staff', side_effect=OSError('The owner is offline.')):
            try:
                with file_lock.exclusive(lock):
                    status, reply = self.post(review_page.PAGE_PATH, form, headers=headers, wait_for_delivery=False)
                    self.assertEqual(status, 200)
                    self.assertEqual(self.save_alerts, [])
            finally:
                self.assertTrue(self.review_posts.wait_until_none_run())
        result = cast(dict[str, object], json.loads(reply))
        self.assert_pending_response(result)
        self.assertNotIn(words, self.save_alerts[0])
        _, report = self.review_save_report(form, attempt, 'The reply was lost.')
        self.assert_pending_response(report)

    def test_response_without_undo_repeats_only_the_message_after_restart(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        owner = fixture_member("producer", name="response-owner")
        for action, words in (("read", "Keep the wide layout."), ("question", "Does it fit a phone?")):
            with self.subTest(action=action):
                key, _, snapshot = self.answered_review_submission(case, cache, recipient=owner)
                # A List conversation uses a separate sender. Keep this question in Review.
                if action == "question":
                    _ = write_config_fixture(conf.path("console"), f"page.list.owner={uuid4()}\n")
                body = case.card_body(snapshot, key, action, words)
                hold = send_hold.new_hold_id()
                attempt = secrets.token_hex(16)
                headers = {send_hold.REQUEST_HEADER: hold, review_page.SAVE_ATTEMPT_HEADER: attempt}
                with patch.object(change_page, "send_to_staff", side_effect=OSError("Offline")) as first:
                    status, answer = self.post(review_page.PAGE_PATH, body, headers=headers)
                    self.assertEqual(status, 200, answer)
                _, report = self.review_save_report(body, attempt, "The reply was lost.")
                self.assert_pending_response(report)
                self.assertIs(self.server.send_holds.result(hold, wait=0), send_hold.HoldState.PENDING)
                with (patch.object(cache, "save") as save,
                      patch.object(change_page, "send_to_staff", return_value="sent") as repeat):
                    self.restart_response(hold)
                    save.assert_not_called()
                    repeat.assert_called_once()
                    self.assertIn(words, cast(str, repeat.call_args.args[2]))
                    self.assertEqual(repeat.call_args.kwargs["key"], first.call_args_list[0].kwargs["key"])

    def test_pending_response_matches_the_confirmed_answer(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        owner = fixture_member("producer", name="response-owner")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        for action, expected in (("read", "feedback sent"), ("question", "follow-up sent")):
            with self.subTest(action=action):
                key, _, snapshot = self.answered_review_submission(case, cache, recipient=owner)
                if action == "question":
                    _ = write_config_fixture(conf.path("console"), f"page.list.owner={uuid4()}\n")
                body = case.card_body(snapshot, key, action, "Check the phone layout.")
                hold = send_hold.new_hold_id()
                headers = {send_hold.REQUEST_HEADER: hold, review_page.SAVE_ATTEMPT_HEADER: uuid4().hex,
                           send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
                status, mark, saved = self.held_http("POST", review_page.PAGE_PATH, body.encode(), headers=headers)
                self.assertEqual((status, mark, saved["hold"]), (202, "held", hold))
                path = f"{send_hold.HOLD_PATH}/{hold}"
                with patch.object(change_page, "send_to_staff", side_effect=OSError("Offline")):
                    self.release_pending_response(hold)
                    status, mark, pending = self.held_http("GET", path, headers={send_hold.REQUEST_HEADER: hold})
                self.assertEqual((status, mark), (202, "pending"))
                self.assertIs(pending["pending"], True)
                self.assertEqual(pending["hold"], hold)
                self.assert_pending_response(pending)
                with patch.object(change_page, "send_to_staff", return_value="sent"):
                    self.restart_response(hold)
                status, _, confirmed = self.held_http("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(confirmed["answer"], expected)
                self.assertEqual(pending.get("answer"), confirmed["answer"], pending)

    def test_restart_clears_the_alert_after_a_confirmed_response(self) -> None:
        failed = self.failed_delivery_on_one_hold()
        status = self.server.delivery_status
        receipt = self.server.review_attempts.outcome(failed.attempts[0], status)
        assert isinstance(receipt, serve.SavedReviewAttempt)
        assert isinstance(receipt.response_delivery, serve.ResponseFeedbackDeliveryTarget)
        assert isinstance(receipt.delivery_id, str)
        delivery = receipt.response_delivery.claim(status, receipt.delivery_id)
        assert isinstance(delivery, change_page.MessageDelivery)
        with patch.object(change_page, "send_to_staff", return_value="sent") as send:
            outcome = change_page.deliver_with_outcome(delivery, status)
            self.assertIsInstance(outcome, change_page.DeliveryConfirmed)
            attempt = failed.attempts[0]
            self.server.review_attempts.record_delivery(attempt, receipt.with_delivery_result(outcome, attempt))
            self.assertEqual(len(self.save_alerts), 1)
            self.restart_response(failed.hold_id)
            send.assert_called_once()
        self.assertEqual(len(self.save_alerts), 2)
        self.assertIn("work again", self.save_alerts[-1])

    def test_saved_review_retry_preserves_the_accepted_delivery_after_transfer(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        member = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-4-review-owner")
        member = staff.publish_owner(member, member.current_session, "claude", "natedev", started_at=datetime.now(timezone.utc))
        key, _, snapshot = self.answered_review_submission(case, cache, recipient=member)
        form = case.card_body(snapshot, key, "read", "Keep these words with the decision.")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        attempt = secrets.token_hex(16)
        headers = {send_hold.HOLD_HEADER: "1", review_page.SAVE_ATTEMPT_HEADER: attempt}
        request = send_hold.new_hold_id()
        headers[send_hold.REQUEST_HEADER] = request
        with self.lose_first_staff_delivery_reply(member.id) as calls:
            status, reply = self.post(review_page.PAGE_PATH, form, headers=headers)
            self.assertEqual(status, 200, reply)
            reply_fields = cast(dict[str, object], json.loads(reply))
            self.assert_pending_response(reply_fields)
            self.assertNotIn(b"generation", reply)
            _ = staff.publish_owner(member, staff.StaffId(str(uuid4())), "codex", "natedev", started_at=datetime.now(timezone.utc))
            self.finish_response(request)
        self.assertEqual(calls, calls[:1] * 2)

    def test_reopened_review_card_uses_the_current_test_owner(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        _ = write_config_fixture(conf.path("machines"))
        _ = write_registry(conf.path("models"))
        prefix = f"i1716-{uuid4().hex[:8]}-4"
        member = fixture_member("test_producer", name=f"{prefix}-before")
        member = staff.publish_owner(member, member.current_session, "claude", "natedev", started_at=datetime.now(timezone.utc))
        key, _, snapshot = self.answered_review_submission(case, cache, recipient=member)
        moved = staff.publish_owner(member, staff.StaffId(str(uuid4())), "codex", "natedev", started_at=datetime.now(timezone.utc))
        current = staff.rename(moved.id, f"{prefix}-current")
        with patch.object(cache, "get", return_value=snapshot):
            reply = self.request(review_page.PAGE_PATH + "?" + urlencode({"body": key, "view": "card"}))
        self.assertEqual(reply.status, 200, reply.body)
        self.assertIn(current.name.encode(), reply.body)
        self.assertNotIn(current.current_session.encode(), reply.body)

    def test_reopened_change_card_reads_the_changed_assignee_with_the_same_staff_rows(self) -> None:
        case = self.review_fixture(changes=1)
        prefix = f"i1716-{uuid4().hex[:8]}-4"
        unit = case.fixture.unit
        before = fixture_member("test_showrunner", name=f"{prefix}-before",
                                doc=staff.LiveDoc(local_machine(), case.fixture.production_copy("before")))
        after = fixture_member("test_showrunner", name=f"{prefix}-after",
                               doc=staff.LiveDoc(local_machine(), case.fixture.production_copy("after")))
        first_unit = fixture_member("test_unit", name=f"{prefix}-one", parent=before.id)
        next_unit = fixture_member("test_unit", name=f"{prefix}-two", parent=after.id)
        listing = case.fixture.review_list
        source = listing.read_text().replace(unit.id, first_unit.id)
        _ = listing.write_text(source)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        previous = cache.get()
        key = "page-owner/C1"
        self.assertEqual(previous.records[key].owner, before.id)
        _ = listing.write_text(source.replace(first_unit.id, next_unit.id))
        with (patch.object(self.server, "review_cache", cache), patch.object(self.server, "root", case.root),
              patch.object(cache, "get", return_value=previous)):
            response = self.request(review_page.PAGE_PATH + "?" + urlencode({"body": key, "view": "card"}))
        self.assertEqual(response.status, 200, response.body)
        self.assertIn(after.name.encode(), response.body)
        self.assertNotIn(before.name.encode(), response.body)

    def test_explicit_resend_reply_reaches_the_test_owner_after_a_family_switch(self) -> None:
        case = self.review_fixture()
        _ = write_config_fixture(conf.path("staff"))
        _ = write_config_fixture(conf.path("machines"))
        member = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-4-reply-owner")
        member = staff.publish_owner(member, member.current_session, "claude", "natedev", started_at=datetime.now(timezone.utc))
        request = case.submission_request(new_item_dialog.SubmissionKind.QUESTION, member.id)
        saved = review_submissions.submit(request)
        accepted: list[tuple[str, str]] = []

        def send(recipient: str, _sender: str, _message: str, *options: str
                 ) -> tuple[change_page.ConsoleWordsOutcome, str]:
            self.assertEqual(recipient, f"staff:{member.id}")
            key = options[options.index("--delivery-id") + 1]
            self.assertEqual(options[options.index("--key") + 1], key)
            if staff.delivery_recorded(member.id, key):
                return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader(
                    "skipped", "the earlier copy has durable acceptance", "")), ""
            owner = staff.resolve_owner(staff.authority_snapshot(), member.id)
            assert isinstance(owner, staff.StaffOwner)
            reservation = staff.reserve_delivery(owner, key)
            assert isinstance(reservation, staff.DeliveryReservation)
            self.assertTrue(staff.start_delivery(reservation))
            self.assertTrue(staff.mark_delivery_proof(reservation, "accepted"))
            self.assertTrue(staff.confirm_delivery(reservation))
            accepted.append((owner.native_address, key))
            return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", "")), ""

        with patch.object(unrouted_alert, "message_outcome", side_effect=send), capture_sender("send_message"):
            self.assertEqual(change_page.resend_submission_reply(saved.key), saved.id)
            moved = staff.publish_owner(member, staff.StaffId(str(uuid4())), "codex", "natedev",
                                        started_at=datetime.now(timezone.utc))
            self.assertEqual(change_page.resend_submission_reply(saved.key), saved.id)
        before, after = accepted
        self.assertEqual(before[0], f"session:{member.current_session}")
        self.assertEqual(after[0], f"codex:{moved.current_session}")
        self.assertNotEqual(before[1], after[1])

    def test_lost_held_response_reply_reports_the_delivery_failure_after_expiry(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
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
            if _kwargs.get('purpose') != 'alert':
                message_keys.add(_kwargs.get('key'))
            if not reports:
                self.assertEqual(self.save_alerts, [])
                reports.append(self.review_save_report(form, attempt, 'The held reply was lost.'))
            raise OSError('The owner is offline.')

        with patch.object(change_page, 'send_to_staff', side_effect=fail_delivery):
            self.release_pending_response(hold_id)
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(reports, [(202, {'outcome': 'pending'})])
        self.assertNotIn('Thank you for the answer.', self.save_alerts[0])
        self.assertIn('Delivery failed.', self.save_alerts[0])
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        with (patch.object(self.server, 'review_attempts', reopened),
              patch.object(self.server.send_holds, 'result', return_value=send_hold.HoldState.MISSING)):
            self.assertEqual(self.held_http('GET', f'{send_hold.HOLD_PATH}/{hold_id}')[0], 404)
            status, report = self.review_save_report(form, attempt, 'The held reply was lost.')
            self.assertEqual(status, 200)
            self.assertEqual(report['hold'], hold_id)
            self.assert_pending_response(report)
        self.assertNotIn(key, cache.get().records)
        native_path = review_items.source_path(snapshot.records[key])
        closed_response = native_path.read_bytes()
        with (patch.object(cache, 'save') as save,
              patch.object(change_page, 'send_to_staff', return_value='sent') as send):
            self.restart_response(hold_id)
            save.assert_not_called()
            original_key, = message_keys
            send.assert_called_once_with(owner.id, change_page.SENDER, ANY, key=original_key)
            self.assertIn('Thank you for the answer.', cast(str, send.call_args.args[2]))
        self.assertEqual(native_path.read_bytes(), closed_response)
        self.assertEqual(len(self.save_alerts), 2)
        self.assertIn("work again", self.save_alerts[-1])

    def test_failed_response_repeat_keeps_the_saved_words(self) -> None:
        failed = self.failed_delivery_on_one_hold()
        with patch.object(change_page, 'send_to_staff', side_effect=OSError('The relay stopped.')) as send:
            self.release_pending_response(failed.hold_id)
            self.assertTrue(self.review_posts.wait_until_none_run())
            keys = [call.kwargs['key'] for call in send.call_args_list if call.args[0] == failed.owner.id]
            self.assertEqual(keys, [failed.original_key])
        receipt = self.server.review_attempts.outcome(failed.attempts[0], self.server.delivery_status)
        assert isinstance(receipt, serve.SavedReviewAttempt)
        assert isinstance(receipt.response_delivery, serve.ResponseFeedbackDeliveryTarget)
        record = update_registration.read_review_question(receipt.response_delivery.source)
        events = review_events.decode(record.item.get("review_log", ""))
        self.assertEqual([event.words for event in events].count("feedback sent: " + failed.words), 1)
        self.assertEqual(len(self.save_alerts), 1)

    def test_restart_confirms_a_delivery_outside_response_feedback(self) -> None:
        for outcome in ('works', 'question'):
            for delivered in (True, False):
                with self.subTest(outcome=outcome, delivered=delivered):
                    self.check_saved_delivery_with_lost_completion(outcome, delivered=delivered)

    def test_response_delivery_survives_post_save_receipt_write_failures(self) -> None:
        self.check_response_delivery_with_lost_receipt(preparation_fails=True)

    def test_response_recovery_confirms_delivery_before_sending_an_alert(self) -> None:
        self.check_response_delivery_with_lost_receipt(preparation_fails=False)

    def check_response_after_native_result_loss(self, *, sent: bool, receipt_fails: bool) -> None:
        """Lose the native delivery result and the reply. Then restart and recover."""
        _, case, cache = self.review_save_fault_fixture()
        key, owner, snapshot = self.answered_review_submission(case, cache)
        form = case.card_body(snapshot, key, 'read', 'Thank you for the answer.')
        attempt = secrets.token_hex(16)
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=0\ndelivery_tries=1\n')
        folder = self.server.review_attempts.folder
        write_closeout = case.status.write_closeout

        def lose_result(path: Path, fields: change_page.StoredDeliveryCloseout) -> None:
            dispatch = fields.get('review_dispatch')
            if dispatch is not None and dispatch['state'] == 'finished':
                raise OSError('The delivery result cannot be written.')
            write_closeout(path, fields)

        handler = cast(type[serve.ReviewLinksHandler], self.server.RequestHandlerClass)
        respond = handler.json_response

        def lose_reply(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object], *,
                       hold: send_hold.HoldHeader | None = None) -> None:
            if active.path == review_page.PAGE_PATH and status == 200:
                active.close_connection = True
            else:
                respond(active, status, fields, hold=hold)

        receipts = self.lost_completed_receipts() if receipt_fails else nullcontext()
        with (patch.object(case.status, 'write_closeout', side_effect=lose_result),
              receipts,
              patch.object(change_page, 'send_to_staff', side_effect=None if sent else OSError('The owner is offline.'),
                           return_value='sent') as original,
              patch.object(handler, 'json_response', lose_reply)):
            with self.assertRaises(RemoteDisconnected):
                _ = self.post(review_page.PAGE_PATH, form,
                              headers={send_hold.HOLD_HEADER: '1', review_page.SAVE_ATTEMPT_HEADER: attempt})
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(len(self.save_alerts), 0 if sent else 1)
        case.status.startup_recovery_pending.set()
        saved = (200, {'outcome': 'saved', 'words_saved': True})
        with (patch.object(self.server, 'review_attempts', serve.ReviewSaveAttempts(folder)),
              patch.object(change_page, 'send_to_staff', return_value='skipped' if sent else 'sent') as send):
            if not (sent and not receipt_fails):
                self.assertEqual(self.review_save_report(form, attempt, 'The save reply was lost.'),
                                 (202, {'outcome': 'pending'}))
            change_page.recover_pending(case.status)
            case.status.startup_recovery_pending.clear()
            send.assert_called_once_with(owner.id, change_page.SENDER, ANY, key=original.call_args.kwargs['key'])
            for _ in range(2):
                self.assertEqual(self.review_save_report(form, attempt, 'The save reply was lost.'), saved)
        self.assertEqual(len(self.save_alerts), 0 if sent else 1)

    def test_lost_result_keeps_the_sender_outcome_and_clears_a_stale_failure(self) -> None:
        case = self.review_fixture(changes=1)
        question = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        for action, row in (("works", "page-owner/C1"), ("later", question)):
            with self.subTest(action=action):
                form = case.card_body(cache.get(), row, action, "Keep these notes.")
                if action == "later":
                    form += "&later=2099-12-02T18%3A30"
                delivery = cache.save(form, case.status).delivery
                assert isinstance(delivery, change_page.MessageDelivery)
                kept = change_page.DeliveryUnconfirmed(held=True, kept=True)
                expected = kept if action == "works" else change_page.DeliveryConfirmed()
                with (patch.object(change_page, "send_to_staff", return_value=expected),
                      patch.object(case.status, "record_result_locked", side_effect=OSError("Disk full."))):
                    self.assertEqual(change_page.deliver_with_outcome(delivery, case.status), expected)
                intents = case.status.slots(delivery.page, delivery.row).intents()
                self.assertIn(delivery.attempt, [intent.attempt for intent in intents])
                if action == "later":
                    attempt = secrets.token_hex(16)
                    target = serve.SavedReviewDelivery(delivery.page.review_list, delivery.row)
                    stale = serve.SavedReviewAttempt(True, delivery_id=delivery.attempt, response_delivery=target,
                        delivery_outcome=serve.ReviewDeliveryFailure("The reply was lost.", attempt))
                    self.server.review_attempts.record_delivery(attempt, stale)
                    case.status.record(delivery)
                    reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
                    result = reopened.outcome(attempt, case.status)
                    assert isinstance(result, serve.SavedReviewAttempt)
                    self.assertEqual(result.reply_fields(), {"words_saved": True})

    def test_review_restart_after_native_result_loss(self) -> None:
        for sent, receipt_fails in ((True, False), (True, True), (False, False)):
            with self.subTest(sent=sent, receipt_fails=receipt_fails):
                self.check_response_after_native_result_loss(sent=sent, receipt_fails=receipt_fails)

    def test_review_restart_can_retry_when_the_delivery_result_write_fails(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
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
            self.release_pending_response(hold_id)
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertIs(self.server.send_holds.result(hold_id, wait=0), send_hold.HoldState.PENDING)
        self.assertNotIn(key, cache.get().records)
        with (patch.object(self.server, 'review_attempts', serve.ReviewSaveAttempts(folder)),
              patch.object(change_page, 'send_to_staff', return_value='sent') as send):
            status, report = self.review_save_report(form, attempt, 'The held reply was lost.')
            self.assertEqual(status, 200)
            self.assert_pending_response(report)
            self.restart_response(hold_id)
            send.assert_called_once()

    def test_good_retry_with_a_lost_completion_clears_the_failure_of_both_hold_attempts(self) -> None:
        failed = self.failed_delivery_on_one_hold()
        alerts = tuple(self.save_alerts)
        with self.lost_completed_receipts(), patch.object(change_page, 'send_to_staff', return_value='sent'):
            self.restart_response(failed.hold_id)
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        with patch.object(self.server, 'review_attempts', reopened):
            for attempt in failed.attempts:
                self.assertEqual(self.review_save_report(failed.form, attempt, 'The held reply was lost.'),
                                 (200, {'outcome': 'saved', 'words_saved': True, 'hold': failed.hold_id}))
        self.assertEqual(tuple(self.save_alerts[:-1]), alerts)
        self.assertIn("work again", self.save_alerts[-1])

    def test_a_refused_attempt_follows_the_hold_of_a_good_retry(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=30\n')
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep these verdict words.')
        first, second = secrets.token_hex(16), secrets.token_hex(16)
        hold_id = send_hold.new_hold_id()
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   send_hold.REQUEST_HEADER: hold_id, review_page.SAVE_ATTEMPT_HEADER: first}
        with patch.object(self.server.send_holds, 'answering', side_effect=serve.ReviewHoldReceiptFailed):
            status, marker, refused = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual((status, marker, refused['failure_attempt']), (503, 'refused', first))
        lost = 'The admission reply was lost.'
        status, report = self.review_save_report(form, first, lost)
        self.assertEqual((status, report['outcome'], len(self.save_alerts)), (200, 'refused', 1))
        headers[review_page.SAVE_ATTEMPT_HEADER] = second
        self.assertEqual(self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers),
                         (202, 'held', {'hold': hold_id, 'seconds': 30}))
        headers[review_page.SAVE_ATTEMPT_HEADER] = first
        with patch.object(self.server.send_holds, 'answering', side_effect=serve.ReviewHoldReceiptFailed):
            # A late repeat of the first try cannot cancel the accepted hold.
            status, _, _ = self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)
        self.assertEqual(status, 503)
        for attempt in (first, second):
            self.assertEqual(self.review_save_report(form, attempt, lost), (202, {'outcome': 'pending'}))
        with patch.object(change_page, 'send_to_staff'):
            self.assertTrue(self.server.send_holds.send_now(hold_id))
            self.assertEqual(self.held_result(f'{send_hold.HOLD_PATH}/{hold_id}')[0], 200)
            self.assertTrue(self.review_posts.wait_until_none_run())
        restarted = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        for attempts in (self.server.review_attempts, restarted):
            with patch.object(self.server, 'review_attempts', attempts):
                for attempt in (first, second):
                    self.assertEqual(self.review_save_report(form, attempt, lost),
                                     (200, {'outcome': 'saved', 'words_saved': True, 'hold': hold_id}))
        self.assertEqual(self.save_alerts[1:], ['Review saves work again since 7:30 AM.'])

    def test_a_retry_cannot_get_a_hold_while_a_refusal_ends_it(self) -> None:
        attempts = self.server.review_attempts
        first, second = secrets.token_hex(16), secrets.token_hex(16)
        hold_id = send_hold.new_hold_id()
        accepted: list[str] = []

        def accept(hold: str) -> send_hold.HeldFields:
            accepted.append(hold)
            return {'hold': hold, 'seconds': 30}

        with self.assertRaises(serve.ReviewHoldReceiptFailed):
            _ = attempts.hold(first, hold_id, Mock(side_effect=send_hold.StoreError))
        retry = threading.Thread(target=attempts.hold, args=(second, hold_id, accept))

        def start_retry(_: str) -> bool:
            retry.start()
            # A retry that does not wait for the lock ends here.
            retry.join(0.2)
            return bool(accepted)

        finish = attempts.finish

        def finish_after_retry(attempt: str, outcome: serve.ReviewSaveOutcome) -> None:
            retry.join()
            finish(attempt, outcome)

        with patch.object(attempts, 'finish', finish_after_retry):
            attempts.refuse_hold(first, hold_id, serve.RefusedReviewSave(503, 'Send again.', first), start_retry)
        retry.join()
        self.assertEqual(accepted, [])
        self.assertIsInstance(attempts.outcome(second, self.server.delivery_status), serve.RefusedReviewSave)

    def test_a_send_with_two_request_ids_does_not_follow_a_hold(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        form = case.card_body(cache.get(), 'page-owner/C1', 'works', 'Keep these verdict words.')
        attempt, hold_id = secrets.token_hex(16), send_hold.new_hold_id()
        headers = {send_hold.HOLD_HEADER: '1', 'Content-Type': 'application/x-www-form-urlencoded',
                   send_hold.REQUEST_HEADER: hold_id, send_hold.REQUEST_HEADER.lower(): hold_id,
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        self.assertEqual(self.held_http('POST', review_page.PAGE_PATH, form.encode(), headers=headers)[0], 400)
        attempts = self.server.review_attempts
        attempts.finish(hold_id, serve.SavedReviewAttempt(True))
        self.assertIsInstance(attempts.outcome(attempt, self.server.delivery_status), serve.RefusedReviewSave)

    def test_review_failed_retries_share_an_alert_and_update_both_hold_attempts(self) -> None:
        _, owner, form, _, attempts, hold_id, original_key = self.failed_delivery_on_one_hold()
        first, = self.save_alerts
        self.assertIn('Delivery failed.', first)
        with patch.object(change_page, 'send_to_staff', side_effect=OSError('The relay stopped.')) as send:
            for _ in range(2):
                self.release_pending_response(hold_id)
                self.assertTrue(self.review_posts.wait_until_none_run())
                _, report = self.review_save_report(form, attempts[1], 'The retry reply was lost.')
                self.assert_pending_response(report)
            self.assertTrue(all(call.kwargs['key'] == original_key for call in send.call_args_list
                                if call.args[0] == owner.id))
        self.assertEqual(self.save_alerts, [first])
        reopened = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        with patch.object(self.server, 'review_attempts', reopened):
            for attempt in attempts:
                _, report = self.review_save_report(form, attempt, 'The held reply was lost.')
                self.assert_pending_response(report)
        with patch.object(change_page, 'send_to_staff', return_value='sent') as send:
            self.restart_response(hold_id)
            send.assert_called_once_with(owner.id, change_page.SENDER, ANY, key=original_key)
        for attempt in attempts:
            self.assertEqual(self.review_save_report(form, attempt, 'The held reply was lost.'),
                             (200, {'outcome': 'saved', 'words_saved': True, 'hold': hold_id}))

    def test_response_followup_uses_the_same_owner_and_got_it_closes_the_question(self) -> None:
        case = self.review_fixture(list_keeper=False)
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
            self.assertTrue(review_submissions.answer(reply_key, 'Use the wide layout.', owner.id))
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
            self.assertEqual(command[command.index('--question')+1], new_item_dialog.read_submission_key(reply_key).item_id + '-2')
            _ = self.post_kept(review_page.PAGE_PATH, post, "Ask question", followup)
            send.assert_called_once()
            self.assertTrue(review_submissions.answer(reply_key, 'Yes, use the narrow layout.', owner.id))
            self.assertFalse(review_submissions.answer(reply_key, 'Yes, use the narrow layout.', owner.id))
            returned, _ = cache.publish_record(cache.get(), key)
            _ = self.post_kept(review_page.PAGE_PATH, post, "Ask question", followup)
            self.assertEqual(returned.records[key].type, review_items.ReviewType.RESPONSE)
            self.assertEqual(review_items.source_path(returned.records[key]), path)
            self.assertIn(b'Yes, use the narrow layout.', self.request(card_url).body)
            self.assertEqual([record.path for record in update_registration.question_records_for_owner(owner.id)], [path])

            current, _ = cache.publish_record(cache.get(), key)
            status, body = self.post(review_page.PAGE_PATH, case.card_body(current, key, 'read'))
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
        self.assertTrue(review_submissions.answer(sent.key, 'Use the wide layout.', sent.owner))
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
        self.assertTrue(review_submissions.answer(sent.key, 'Use the wide layout.', sent.owner))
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
        self.assertIs(result["delivery_pending"], True)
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
            self.assertTrue(self.server.studio_cache.readers.studio.active())
            self.assertIn(b'value="answer"', card.body)
            revision = re.search(rb'name="revision" value="([^"]+)"', card.body)
            self.assertIsNotNone(revision)
            assert revision is not None
            body = case.body(key, "answer", "Use the wide layout.") + "&" + urlencode({"revision": revision[1].decode()})
            status, answer = self.post(review_page.PAGE_PATH, body)
            self.assertEqual(status, 200, answer)
        keeper = record_store.list_keeper(conf.read("console"), members)
        assert keeper is not None
        item, = the_list.records(keeper.id, include_closed=True)
        self.assertIs(item.state, list_records.ItemState.CLOSED)
        exchange, = the_list.displayed_exchanges(item)
        self.assertEqual(exchange.source_key, key)
        self.assertIsInstance(exchange.answer, answer_sources.ExchangeAnswer)
        assert isinstance(exchange.answer, answer_sources.ExchangeAnswer)
        self.assertIn("Use the wide layout.", exchange.answer.text)

    def test_studio_card_reads_a_refusal_filed_after_the_snapshot(self) -> None:
        _ = self.enterContext(legacy_question_store())
        case = self.review_fixture()
        with patch.object(answer_sources, "file_saved_question"):
            question = case.file_refusal(case.fixture.unit)
        key = review_items.question_record_key(question)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        retained = cache.get()
        self.assertFalse(review_page.studio_question_open(retained.records[key]))
        update_registration.file_open_refusal_in_studio(question, staff.snapshot())
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        item = f"{route.destination.keeper}/L{route.destination.number}"
        path = list_page.STUDIO_CARD_PATH + "?" + urlencode({"body": key, "item": item})
        with patch.object(self.server, "review_cache", cache):
            self.assertEqual(cache.get().version, retained.version)
            response = self.request(path)
        self.assertEqual(response.status, 200, response.body[-1000:])
        self.assertEqual(len(re.findall(rb'<form\b[^>]*\sdata-review-form(?=[\s>])', response.body)), 1)
        answers = re.findall(rb'<button\b[^>]*\svalue="answer"[^>]*\sdata-refusal-answer="([^"]+)"', response.body)
        self.assertEqual(answers, [b"Move it", b"Keep it"])
        self.assertNotEqual(cache.get().version, retained.version)
        self.assertEqual(response.headers["x-review-version"], cache.get().version)

    def test_saved_review_link_opens_the_studio_card_by_shown_id(self) -> None:
        case = self.review_fixture()
        key = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        shown_id = cache.get().records[key].id
        self.assertNotEqual(shown_id, key)
        fields = urlencode({"item": shown_id.lower(), "item-kind": "id"})
        legacy = review_page.PAGE_PATH
        places = (legacy + "?" + fields, legacy + "#" + fields,
                  console_paths.console_place_url("review", legacy + "#" + fields))
        with patch.object(self.server, "review_cache", cache):
            for place in places:
                with self.subTest(place=place):
                    match, = list_page.item_url_matches(place)
                    saved = urlsplit(list_page.studio_review_href(match))
                    self.assertEqual(parse_qs(saved.query)["page"], ["studio"])
                    path, = parse_qs(saved.query)["at.studio"]
                    response = self.request(path)
                    self.assertEqual(response.status, 200, response.body[-1000:])
                    self.assertTrue(response.body.endswith(list_page.STUDIO_DETAIL_END.encode()), response.body[-100:])
                    settings = re.search(rb'<div data-card-settings hidden>([^<]+)</div>', response.body)
                    assert settings is not None
                    self.assertEqual(json.loads(html.unescape(settings[1].decode()))["entry"]["key"], key)

    def test_saved_question_reads_only_matching_history(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        case = self.review_fixture()
        key = case.question('Saved layout Question')
        other = case.question('Another Question for the same owner')
        snapshot = review_page.build_snapshot(case.root)
        source = snapshot.records[key].source
        unrelated = snapshot.records[other].source
        assert isinstance(source, review_items.QuestionSource)
        assert isinstance(unrelated, review_items.QuestionSource)
        owner = fixture_member('producer', name='other-question-owner').id
        unrelated_store = record_store.default_question_folder(owner)
        elsewhere = unrelated_store / 'question-unrelated.md'
        elsewhere.parent.mkdir(parents=True)
        update_registration.write_question_record(replace(unrelated.record, owner=owner, path=elsewhere, status='closed'))
        update_registration.write_question_record(replace(unrelated.record, status='closed'))
        image = new_item_dialog.ImageReference('a123456789ab', 'image.png')
        origin = new_item_dialog.ReviewSubmission('saved-layout', 'saved', new_item_dialog.NoEvidence(), (image,))
        png = base64.b64decode(PNG)
        path = review_submissions.image_folder(origin) / image.id / image.file
        path.parent.mkdir(parents=True)
        _ = path.write_bytes(png)
        archive = source.record.path.parent / 'archive' / source.record.path.name
        archive.parent.mkdir()
        source.record.path.unlink()
        update_registration.write_question_record(replace(source.record, path=archive, status='closed', item={
            **source.record.item, 'review_id': 'Q8', 'review_submission': new_item_dialog.stored_submission(origin),
        }))
        snapshot = review_page.build_snapshot(case.root, prepared=review_page.prepare_review_questions(
            case.root, question_queue=review_items.QuestionQueueCache()))
        self.assertNotIn(key, snapshot.records)
        review = review_page.PAGE_PATH
        studio = list_page.STUDIO_CARD_PATH
        shown_id = f'{review_items.name(source.record.owner, snapshot.members).lower()}/q8'
        attachment = html.unescape(review_page.attachment_url(key, image))
        old_attachment = review_page.ATTACHMENT_PATH + '?' + urlencode({'key': key, 'id': image.id})
        with (patch.object(self.server.review_cache, 'get', return_value=snapshot),
              patch.object(self.server.review_cache, 'root', case.root),
              patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'),
              patch.object(record_store, 'read_header', wraps=record_store.read_header) as header,
              patch.object(record_store, 'read_question_index_header', wraps=record_store.read_question_index_header) as index,
              patch.object(review_items, 'question_item', wraps=review_items.question_item) as project):
            destination = studio_page.PAGE_PATH + '#' + urlencode({'stored-question': key})
            for route in (review + '?' + urlencode({'body': key}), review_page.card_url(key),
                          review_actions.studio_card_url(key), old_attachment):
                with self.subTest(route=route):
                    reply = self.request(route, headers=DOCUMENT_NAVIGATION)
                    self.assertEqual((reply.status, reply.headers.get('location')), (303, destination))
                    plain = self.request(route, headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
                    self.assertIn(f'data-saved-link="{html.escape(destination)}"'.encode(), plain.body)
            image_reply = self.request(old_attachment, headers={"Accept": "image/avif,image/webp,image/*,*/*;q=0.8"})
            self.assertEqual(image_reply.body, png)
            console_card = console_paths.console_place_url("studio", review_actions.studio_card_url(key))
            console_target = console_paths.console_place_url("studio", destination)
            self.assertEqual(self.request(console_card, headers=DOCUMENT_NAVIGATION).headers.get("location"), console_target)
            plain_console = self.request(console_card, headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
            self.assertIn(f'data-saved-link="{html.escape(console_target)}"'.encode(), plain_console.body)
            for route, shown in (
                    (review + '?' + urlencode({'filed': key}), False),
                    (studio + '?' + urlencode({'stored-question': key}), False),
                    (attachment, False),
                    (review + '?' + urlencode({'filed': shown_id, 'item-kind': 'id'}), True),
                    (studio + '?' + urlencode({'body': shown_id, 'item-kind': 'id'}), True)):
                with self.subTest(route=route):
                    header.reset_mock()
                    index.reset_mock()
                    project.reset_mock()
                    reply = self.request(route)
                    self.assertEqual(reply.status, 200, reply.body[-500:])
                    if 'filed=' in route:
                        self.assertEqual(json.loads(reply.body), {'url': '' if shown else destination})
                    elif route == attachment:
                        self.assertEqual(reply.body, png)
                    else:
                        self.assertIn(b'Saved layout Question', reply.body)
                    opened = {cast(Path, invocation.args[0]) for invocation in [*header.call_args_list, *index.call_args_list]}
                    self.assertIn(archive, opened)
                    self.assertNotIn(elsewhere, opened)
                    if not shown:
                        self.assertNotIn(unrelated.record.path, opened)
                    self.assertEqual({cast(update_registration.QuestionRecord, invocation.args[0]).path
                                      for invocation in project.call_args_list}, {archive})

    def test_studio_inline_team_question_uses_the_review_answer(self) -> None:
        case, key, row = self.filed_studio_team_question()
        self.assertEqual(self.list_filter_markup("?show=question")[0], [str(row.item.number)])
        studio = self.request(studio_page.PAGE_PATH)
        self.assertNotIn(b'>Answer question</a>', studio.body)
        detail = self.studio_detail(row.keeper, row.item)
        self.assertIn(b'data-studio-question-card=', detail.body)
        self.assertNotIn(b'>Answer question</a>', detail.body)
        legacy = review_page.PAGE_PATH + "?" + urlencode({"body": key, "view": "studio-inline", "item": row.key})
        fragment = list_page.STUDIO_CARD_PATH + "?" + urlencode({"body": key, "item": row.key})
        response = self.request(fragment)
        self.assertEqual(self.request(legacy).body, response.body)
        self.assertEqual(response.status, 200, response.body)
        self.assertTrue(response.body.endswith(list_page.STUDIO_DETAIL_END.encode()), response.body[-100:])
        for part in (b'Both layouts fit the list.', b'Use the compact layout.', b'Use the wide layout.',
                     b'so readers can see the controls.', b'Your words', b'>Answer</button>',
                     b'>Ask question</button>'):
            self.assertIn(part, response.body)
        self.assertNotIn(b'data-later-toggle', response.body)
        self.assertNotIn(b'<dialog', response.body)
        self.assertEqual(self.request(fragment.replace(row.item.id, "L999")).status, 404)
        revision = re.search(rb'name="revision" value="([^"]+)"', response.body)
        assert revision is not None
        body = case.body(key, "answer", "Use the wide layout.") + "&" + urlencode({"revision": revision[1].decode()})
        with self.without_review_page(), capture_sender("send_to_staff") as send:
            self.assertEqual(self.request(legacy).status, 404)
            status, answer = self.post(list_page.STUDIO_CARD_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
            send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(status, 200, answer)
        self.assert_studio_question_message(send, row, "Use the wide layout.")
        # Studio has no open rows to count after the answer closes the only item.
        waiting = self.request(studio_page.PAGE_PATH + "?show=needs-me")
        self.assertEqual(waiting.status, 200)
        self.assertNotIn(b"<tbody data-list-item", waiting.body)
        stored = list_records.load(row.keeper, row.item.id)
        self.assertEqual(stored.state, list_records.ItemState.CLOSED)
        assert stored.conversation is not None
        self.assertIs(stored.conversation.membership(), list_exchange.ConversationMembership.CLOSED)
        exchange, = the_list.displayed_exchanges(stored)
        self.assertIsInstance(exchange.answer, list_exchange.ExchangeAnswer)
        assert isinstance(exchange.answer, list_exchange.ExchangeAnswer)
        self.assertEqual(exchange.answer.text, "Use the wide layout.")
        self.assertEqual(self.request(fragment).status, 404)

    def test_studio_inline_question_attachment_carries_its_copy(self) -> None:
        _, key, row = self.filed_studio_team_question()
        page = self.server.review_cache.get()
        item = page.records[key]
        source = item.source
        assert isinstance(source, review_items.QuestionSource)
        image = new_item_dialog.ImageReference('a123456789ab', 'image.png')
        origin = new_item_dialog.ReviewSubmission('inline-question', 'inline', new_item_dialog.NoEvidence(), (image,))
        record = replace(source.record,
                         item={**source.record.item, 'review_submission': new_item_dialog.stored_submission(origin)})
        item = replace(item, source=replace(source, record=record))
        assets = {**page.assets, 'submission:' + key: review_page.submission_assets(key, origin)}
        page = replace(page, records={**page.records, key: item}, assets=assets)
        body = page.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        self.assertIn(f'list-copy={review_page.list_review_copy(item)}'.encode(), body)

    def test_studio_card_bad_query_marks_the_complete_error(self) -> None:
        reply = self.request(list_page.STUDIO_CARD_PATH + "?body=one&unknown=two")
        self.assertEqual(reply.status, 400)
        self.assertEqual(reply.body, page_frame.complete_detail(b"Open the card from Studio."))

    def test_detail_write_failures_log_each_started_response_once(self) -> None:
        case, question, row = self.filed_studio_team_question(changes=1)
        change = "page-owner/C1"
        linked = the_list.add(row.keeper, "Check the linked change", owner=list_records.UnassignedOwner.NATE,
                              source="nate", changes={})
        change_review.save_item_link(case.fixture.review_list, "C1", linked.id, case.fixture.production)
        _ = the_list.link(row.keeper, linked.id, (change,), source="nate")
        linked_item = f"{row.keeper}/{linked.id}"
        routes = (
            (review_page.card_url(change), change),
            (review_page.card_url(question, studio_question=True), question),
            (review_page.PAGE_PATH + "?" + urlencode({"body": change, "version": "1"}), change),
            (list_page.STUDIO_CARD_PATH + "?" + urlencode({"body": change}), change),
            (list_page.STUDIO_CARD_PATH + "?" + urlencode({"body": question, "item": row.key}), question),
            (review_page.PAGE_PATH + "?" + urlencode(
                {"body": question, "view": "studio-inline", "item": row.key}), question),
            (studio_page.PAGE_PATH + "?" + urlencode({"detail": "1", "item": row.key}), row.key),
            (studio_page.PAGE_PATH + "?" + urlencode({"change-card": change, "item": linked_item}), change),
        )
        attempts: list[tuple[int, int]] = []
        send = serve.ReviewLinksHandler.send_encoded_response
        value_errors = (
            (review_page.card_url(change) + "&write-error=value", change),
            (review_page.PAGE_PATH + "?version=1", review_page.PAGE_PATH + "?version"),
            (review_page.PAGE_PATH + "?index=1", review_page.PAGE_PATH + "?index"),
            (review_page.PAGE_PATH, review_page.PAGE_PATH),
        )
        value_error_paths = {path for path, _ in value_errors}

        def disconnect(handler: serve.ReviewLinksHandler, status: int, content: bytes, media: str,
                       headers: dict[str, str], prepared: bytes, *, cache_gzip: bool = False) -> None:
            attempts.append((status, len(content)))
            write = handler.wfile.write

            def write_headers(data: bytes) -> int:
                if data.startswith(b"HTTP/"):
                    return write(data)
                if handler.path in value_error_paths:
                    raise ValueError("The fixture disconnected.")
                raise BrokenPipeError("The fixture disconnected.")

            with patch.object(handler.wfile, "write", write_headers):
                send(handler, status, content, media, headers, prepared, cache_gzip=cache_gzip)

        with (patch.object(self.server, "root", case.root),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1")):
            for path, key in (*routes, *value_errors):
                with self.subTest(path=path):
                    attempts.clear()
                    errors = io.StringIO()
                    with (patch.object(serve.ReviewLinksHandler, "send_encoded_response", disconnect),
                          redirect_stderr(errors),
                          closing(HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)) as connection):
                        connection.request("GET", path)
                        response = connection.getresponse()
                        self.assertEqual(response.status, 200, errors.getvalue())
                        size = int(response.getheader("Content-Length", "0"))
                        self.assertGreater(size, 0)
                        with self.assertRaises(IncompleteRead) as failure:
                            _ = response.read()
                        self.assertEqual(failure.exception.partial, b"")
                    self.assertEqual(attempts, [(200, size)])
                    self.assertEqual(errors.getvalue().count("The fixture disconnected."), 1)
                    self.assertRegex(errors.getvalue(), re.escape(f"Detail write failed for {key}: render ")
                                     + r"\d+\.\d{3}" + re.escape(f" s, body {size} bytes: The fixture disconnected."))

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
            self.assertEqual(self.list_filter_markup("?show=needs-me")[0], [])
            item = list_records.load(row.keeper, row.item.id)
            self.assertEqual(item.parked_until, later)
            self.assertIn("Later: Wait for the desktop check.", [entry.what for entry in item.log])

    def test_studio_inline_team_question_ask_sends_words_to_the_owner(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        ask = "Does the wide layout fit on a laptop?"
        body = case.body(key, "question", ask) + "&" + urlencode({"revision": shown[1].decode()})
        sends: list[tuple[staff.StaffId, str]] = []

        def send(recipient: staff.StaffId, words: str, _identity: str) -> tuple[send_result.ConfirmedSendOutcome, str]:
            saved = list_records.load(row.keeper, row.item.id)
            assert saved.conversation is not None
            self.assertEqual(saved.conversation.messages[-1].words, ask)
            self.assertIs(saved.conversation.membership(), list_exchange.ConversationMembership.WAITING)
            sends.append((recipient, words))
            return question_outcome()

        with patch.object(change_page, "send_question", side_effect=send):
            status, reply = self.post(review_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
        self.assertEqual(status, 200, reply)
        (recipient, words), = sends
        self.assertEqual(recipient, row.item.owner)
        self.assertIn(ask, words)
        current = self.server.review_cache.get().records[key].source
        assert isinstance(current, review_items.QuestionSource)
        self.assertNotIn("followup", current.record.item)
        self.assertEqual(self.list_filter_markup("?show=question")[0], [])
        self.assertEqual(self.list_filter_markup("?show=answered")[0], [])

    def test_review_answer_files_and_saves_the_message_on_the_list(self) -> None:
        case = self.review_fixture()
        key = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        body = case.card_body(snapshot, key, "answer", "Use the wide layout.")
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_to_staff") as send):
            status, reply = self.post(review_page.PAGE_PATH, body)
            self.assertEqual(status, 200, reply)
            send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        row = list_records.load(route.destination.keeper, f"L{route.destination.number}")
        assert row.conversation is not None
        self.assertIs(row.conversation.membership(), list_exchange.ConversationMembership.CLOSED)
        self.assertEqual(row.conversation.messages[-1].words, "Use the wide layout.")

    def studio_answer(self, case: ReviewPageFixture, key: str, row: list_page.ListRecord, words: str) -> str:
        """Give the form that answers the question in its Studio card."""
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        return case.body(key, "answer", words) + "&" + urlencode({"revision": shown[1].decode()})

    def test_later_words_after_a_saved_answer_reach_the_asker(self) -> None:
        case, key, row = self.filed_studio_team_question()
        first = self.studio_answer(case, key, row, "Use the wide layout.")
        with (capture_sender("send_to_staff") as send, patch.object(review_save_bug, "save_failed") as failed):
            status, reply = self.post(review_page.PAGE_PATH, first)
            self.assertEqual(status, 200, reply)
            send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
            for outcome, words in (("answer", "Use the wide layout."), ("feedback", " Use the wide layout. ")):
                with self.subTest(outcome=outcome):
                    status, reply = self.post(review_page.PAGE_PATH, case.body(key, outcome, words) + "&revision=old")
                    self.assertEqual(status, 200, reply)
                    send.assert_called_once()
            later = case.body(key, "answer", "Use the compact layout.") + "&revision=old"
            for _ in range(2):
                status, reply = self.post(review_page.PAGE_PATH, later)
                self.assertEqual(status, 200, reply)
            failed.assert_not_called()
        self.assertEqual(send.call_count, 2)
        recipient, _, message = cast(tuple[str, str, str], send.call_args.args)
        self.assertEqual(recipient, row.item.owner)
        self.assertIn("Use the compact layout.", message)
        self.assertIn("These words came after the saved answer: Use the wide layout.", message)
        saved = list_records.load(row.keeper, row.item.id)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        notices = [entry.what for entry in saved.log if isinstance(entry.what, list_records.PageFeedback)]
        self.assertEqual([notice.words for notice in notices].count(message), 1)
        self.assertEqual(len(notices), 2)

    def test_later_words_reach_the_asker_while_a_moved_change_waits(self) -> None:
        case, key, row = self.filed_studio_team_question()
        with capture_sender("send_to_staff") as send:
            status, reply = self.post(review_page.PAGE_PATH, self.studio_answer(case, key, row, "Use the wide layout."))
            self.assertEqual(status, 200, reply)
            send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
        change = "sdlc/C1"
        details: new_records.ChangeDetails = {
            "merge": "", "live": "2026-12-20", "check": "Press it.", "image": "", "production": "Studio",
            "producer": row.keeper, "from_record": False, "request": "", "listing": "change-review - sdlc.md", "urgency": ""}
        store = list_records.item_store(row.keeper)
        with store.locked():
            item = list_records.load(row.keeper, row.item.id)
            asked = list_exchange.Message(change + "/1", list_exchange.Nate.USER, "Which switch?", item.log[-1].time,
                                          recipient=staff.StaffId(row.item.owner), source_slot="1")
            item = list_records.with_report(item, list_records.ListReport(list_records.ReportKind.CHANGE, change, "New switch."))
            assert item.conversation is not None
            the_list.save_item(store, replace(item, state=list_records.ItemState.WORKING, closed=list_records.NoTimestamp.UNSET, closing_words="",
                                              record_details={**item.record_details, change: details},
                                              conversation=item.conversation.append(asked)))
        list_settings.write_routes(list_records.folder(row.keeper),
                                   {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        saved = list_records.load(row.keeper, row.item.id)
        assert saved.conversation is not None
        self.assertIs(saved.conversation.membership(), list_exchange.ConversationMembership.WAITING)
        with capture_sender("send_to_staff") as send:
            status, reply = self.post(review_page.PAGE_PATH, case.body(key, "answer", "Use the compact layout.") + "&revision=old")
            self.assertEqual(status, 200, reply)
            send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
        recipient, _, message = cast(tuple[str, str, str], send.call_args.args)
        self.assertEqual(recipient, row.item.owner)
        self.assertIn("Use the compact layout.", message)
        self.assertIn("These words came after the saved answer: Use the wide layout.", message)

    def test_later_words_keep_their_action_in_the_message(self) -> None:
        case, key, row = self.filed_studio_team_question()
        with capture_sender("send_to_staff") as send:
            status, reply = self.post(review_page.PAGE_PATH, self.studio_answer(case, key, row, "Use the wide layout."))
            self.assertEqual(status, 200, reply)
            send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
        leads = {"question": change_page.REVIEW_ASK_LEAD, "feedback": "From the user (via Review), feedback sent: "}
        for action, lead in leads.items():
            with self.subTest(action=action), capture_sender("send_to_staff") as send:
                status, reply = self.post(review_page.PAGE_PATH, case.body(key, action, f"Later {action}.") + "&revision=old")
                self.assertEqual(status, 200, reply)
                send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
                recipient, _, message = cast(tuple[str, str, str], send.call_args.args)
                self.assertEqual(recipient, row.item.owner)
                self.assertTrue(message.startswith(lead), message)
                self.assertIn(f"Later {action}.", message)
                self.assertIn("These words came after the saved answer: Use the wide layout.", message)

    def test_a_list_fault_keeps_later_words_unsaved_for_the_next_try(self) -> None:
        case = self.review_fixture()
        key = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        body = case.card_body(cache.get(), key, "answer", "Use the wide layout.")
        later = case.card_body(cache.get(), key, "answer", "Use the compact layout.")
        with (patch.object(self.server, "review_cache", cache), patch.object(self.server, "delivery_status", case.status),
              patch.object(review_save_bug, "save_failed"), capture_sender("send_to_staff") as send):
            with patch.object(answer_sources, "file_saved_review", side_effect=OSError("The List is offline.")):
                with self.assertLogs(level="WARNING"):
                    self.assertEqual(cache.save(body, case.status).answer, "Use the wide layout.")
                status, reply = self.post(review_page.PAGE_PATH, later)
            # The page keeps the draft under Not saved for each reply that is not 200.
            self.assertGreaterEqual(status, 400, reply)
            self.assertNotIn(b"words_saved", reply)
            self.assertNotIsInstance(the_list.exchange_reservation(key), the_list.ExchangeDestination)
            status, reply = self.post(review_page.PAGE_PATH, later)
            self.assertEqual(status, 200, reply)
            send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        saved = list_records.load(route.destination.keeper, f"L{route.destination.number}")
        self.assertTrue(any("Use the compact layout." in entry.what.words for entry in saved.log
                            if isinstance(entry.what, list_records.PageFeedback)))

    def test_an_answer_goes_to_the_list_after_the_save_lock_ends(self) -> None:
        case = self.review_fixture()
        key = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        body = case.card_body(cache.get(), key, "answer", "Use the wide layout.")
        lock = cast(threading.Lock, vars(cache)["_save_lock"])
        file_review = answer_sources.file_saved_review
        locked: list[bool] = []

        def file_after_save(item: review_items.ReviewItem, members: staff.StaffSnapshot, root: Path) -> None:
            locked.append(lock.locked())
            file_review(item, members, root)

        with patch.object(answer_sources, "file_saved_review", file_after_save):
            _ = cache.save(body, case.status)
        self.assertEqual(locked, [False])
        self.assertIsInstance(the_list.exchange_reservation(key), the_list.ExchangeDestination)

    def test_each_save_asks_for_a_source_check_or_a_new_page_build(self) -> None:
        case = self.review_fixture()
        key = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        body = case.card_body(cache.get(), key, "answer", "Use the wide layout.")
        removed = body.replace(urlencode({"row": key}), urlencode({"row": key.replace(".md", "-removed.md")}))
        self.assertNotEqual(removed, body)
        steps: list[str] = []

        def fail_to_file() -> review_items.ReviewItem | review_page.ReviewRecordNotPublished:
            steps.append("file")
            raise OSError("The List is offline.")

        def file_answer() -> review_items.ReviewItem | review_page.ReviewRecordNotPublished:
            steps.append("file")
            return cache.retained().records[key]

        saved = review_page.ReviewActionSave(change_page.NoMessageDelivery(), "answer sent", words_saved=True)
        # A delivery retry can succeed after its row went away.
        for name, request, action, expected in (
                ("nothing to file", body, saved, ["check"]), ("removed row", removed, saved, ["build"]),
                ("filed answer", body, replace(saved, file_answer=file_answer), ["check", "file", "check"]),
                ("failed filing", body, replace(saved, file_answer=fail_to_file), ["check", "file", "build"])):
            steps.clear()
            with (self.subTest(name), patch.object(review_page, "submit_snapshot", return_value=action),
                  patch.object(cache, "wake_for_check", side_effect=lambda: steps.append("check")),
                  patch.object(cache, "invalidate", side_effect=lambda: steps.append("build"))):
                with suppress(OSError):
                    _ = cache.save(request, case.status)
                self.assertEqual(steps, expected)

    def test_the_next_try_files_an_answer_that_the_list_missed(self) -> None:
        case = self.review_fixture()
        key = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        body = case.card_body(cache.get(), key, "answer", "Use the wide layout.")
        with (patch.object(answer_sources, "file_saved_review", side_effect=OSError("The List is offline.")),
              self.assertLogs(level="WARNING") as logs):
            self.assertEqual(cache.save(body, case.status).answer, "Use the wide layout.")
        self.assertIn("The List is offline.", logs.output[0])
        self.assertNotIsInstance(the_list.exchange_reservation(key), the_list.ExchangeDestination)
        saved = cache.save(body, case.status)
        self.assertIsInstance(saved.delivery, change_page.NoMessageDelivery)
        self.assertEqual(saved.answer, "Use the wide layout.")
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        row = list_records.load(route.destination.keeper, f"L{route.destination.number}")
        exchange, = the_list.displayed_exchanges(row)
        assert isinstance(exchange.answer, list_exchange.ExchangeAnswer)
        self.assertEqual(exchange.answer.text, "Use the wide layout.")

    def test_review_ask_files_the_message_before_the_send(self) -> None:
        case = self.review_fixture()
        key = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        words = "Does the wide layout fit?"
        body = case.card_body(cache.get(), key, "question", words)
        send = ThreadingMock(return_value=question_outcome(), timeout=TEST_HANG_GUARD_SECS)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "send_question", send)):
            status, reply = self.post(review_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
            self.assertEqual(status, 200, reply)
        send.assert_called_once()
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        saved = list_records.load(route.destination.keeper, f"L{route.destination.number}")
        assert saved.conversation is not None
        self.assertEqual(saved.conversation.messages[-1].words, words)
        self.assertIs(saved.conversation.membership(), list_exchange.ConversationMembership.WAITING)

    def test_legacy_reply_commands_save_to_the_bound_list_item(self) -> None:
        for use_registration in (False, True):
            with self.subTest(registration=use_registration):
                case, key, row = self.filed_studio_team_question()
                cache = self.server.review_cache
                snapshot = cache.get()
                data = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
                shown = re.search(rb'name="revision" value="([^"]+)"', data)
                assert shown is not None
                words = "Does the wide layout fit?"
                body = case.body(key, "question", words) + "&" + urlencode({"revision": shown[1].decode()})
                with (patch.object(review_actions, "list_question_action", return_value=None),
                      capture_sender("send_to_staff") as send):
                    status, result = self.post(list_page.STUDIO_CARD_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
                    self.assertEqual(status, 200, result)
                    send.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
                source = cache.get().records[key].source
                assert isinstance(source, review_items.QuestionSource)
                record = update_registration.read_question_record(source.record.path, source.record.owner)
                page = change_page.ReviewPage(record.path, record.path.parent, (record.path.stem,), "")
                question = case.status.slots(page, record.path.stem).question
                assert isinstance(question, change_page.OpenQuestion)
                reply = "The wide layout fits."
                if use_registration:
                    update_registration.prepare_reply_record(
                        record, reply, record.owner, identities=update_registration.QuestionStaff.read(),
                        question_id=question.question_id)()
                else:
                    self.assertTrue(answer_as_owner(key, reply, question.question_id, case.status))
                saved = list_records.load(row.keeper, row.item.id)
                assert saved.conversation is not None
                self.assertEqual([message.words for message in saved.conversation.messages][-2:], [words, reply])
                self.assertIs(saved.conversation.membership(), list_exchange.ConversationMembership.QUESTIONS)

    def test_studio_owner_reply_returns_to_questions_only(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        body = case.body(key, "question", "Does the wide layout fit?") + "&" + urlencode({"revision": shown[1].decode()})
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            status, reply = self.post(list_page.STUDIO_CARD_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
        self.assertEqual(status, 200, reply)
        current = list_records.load(row.keeper, row.item.id)
        question, = current.questions
        assert not isinstance(current.owner, list_records.UnassignedOwner)
        member = staff.snapshot().by_id(current.owner)
        assert member is not None
        with (patch.object(staff, "caller_identity", return_value=member.current_session),
              redirect_stdout(StringIO())):
            result = the_list.main(["answer", row.item.id, "--keeper", row.keeper, "--question", question.question_id,
                                    "--text", "The wide layout fits."])
        self.assertEqual(result, 0)
        self.assertEqual(self.list_filter_markup("?show=question")[0], [str(row.item.number)])
        self.assertEqual(self.list_filter_markup("?show=answered")[0], [])

    def legacy_page_action(self, action: str) -> None:
        case, key, row = self.filed_studio_team_question()
        self.assertIsNone(row.item.conversation)
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        until = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        body = case.body(key, action, "Check the desktop layout.") + "&" + urlencode({
            "revision": shown[1].decode(), "later": until.isoformat()})
        with (patch.object(answer_sources, "conversation_source", return_value=None),
              patch.object(serve.ReviewLinksHandler, "deliver_review", return_value=change_page.DeliveryConfirmed())):
            status, reply = self.post(review_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
        self.assertEqual(status, 200, reply)

    def test_legacy_page_allows_ask(self) -> None:
        self.legacy_page_action("question")

    def test_legacy_page_allows_answer(self) -> None:
        self.legacy_page_action("answer")

    def test_legacy_page_allows_later(self) -> None:
        self.legacy_page_action("later")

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
            for path in (review_page.PAGE_PATH, list_page.STUDIO_CARD_PATH):
                for action in ("later", "answer", "question"):
                    with self.subTest(path=path, action=action):
                        body = case.body(key, action, "Check the desktop layout.") + "&" + urlencode({
                            "revision": shown[1].decode(), "later": until.isoformat()})
                        label = {"later": "Later", "answer": "Answer", "question": "Ask question"}[action]
                        _ = self.post_kept(path, body, label, "Check the desktop layout.")
        send.assert_not_called()
        current = list_records.load(row.keeper, row.item.id)
        self.assertEqual(replace(current, log=reassigned.log, updated=reassigned.updated), reassigned)

    def test_studio_question_rechecks_owner_when_saving_after_validation(self) -> None:
        case, key, row = self.filed_studio_team_question()
        snapshot = self.server.review_cache.get()
        data = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        new_owner = fixture_member("producer", name="new-layout-owner")
        action = review_actions.save_studio_question_action

        def reassign_then_save(*args: object, **kwargs: object) -> object:
            _ = the_list.update(row.keeper, row.item.id, {"owner": new_owner.id}, source="nate")
            return cast(Callable[..., object], action)(*args, **kwargs)

        with (capture_sender("send_to_staff") as send,
              patch.object(review_actions, "save_studio_question_action", side_effect=reassign_then_save) as save):
            for outcome in ("answer", "question"):
                with self.subTest(outcome=outcome):
                    _ = the_list.update(row.keeper, row.item.id, {"owner": row.item.owner}, source="nate")
                    body = case.body(key, outcome, "Check the mobile layout.") + "&" + urlencode({"revision": shown[1].decode()})
                    label = "Answer" if outcome == "answer" else "Ask question"
                    _ = self.post_kept(review_page.PAGE_PATH, body, label, "Check the mobile layout.")
            self.assertEqual(save.call_count, 2)
        send.assert_not_called()
        self.assertEqual(list_records.load(row.keeper, row.item.id).filed_exchanges, row.item.filed_exchanges)

    def test_review_links_a_pending_studio_question_to_its_list_item(self) -> None:
        case, key, row = self.filed_studio_team_question()
        snapshot = self.server.review_cache.get()
        data = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        body = case.body(key, "question", "Does the wide layout fit on a laptop?") + "&" + urlencode({"revision": shown[1].decode()})
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            status, reply = self.post(review_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
            send.assert_called_once()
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
        _ = the_list.park(row.keeper, row.item.id, until, source=list_records.PAGE_SOURCE)
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        words = "Check the mobile layout too."
        body = case.body(key, "later", words) + "&" + urlencode({"revision": shown[1].decode(), "later": until.isoformat()})
        with capture_sender("send_to_staff") as send:
            status, reply = self.post(review_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
        self.assertEqual(status, 200, reply)
        self.assert_studio_question_message(send, row, words)
        saved = list_records.load(row.keeper, row.item.id)
        self.assertEqual(saved.parked_until, until)
        notice, = the_list.feedback_requests(saved).values()
        self.assertEqual((notice.form_words, notice.state), (words, "sent"))

    def test_studio_later_keeps_expired_words_once(self) -> None:
        _, key, row = self.filed_studio_team_question()
        now = datetime.now(timezone.utc).replace(microsecond=0)
        for expired, words in ((True, "Please check the smaller screen."), (False, "Check the desktop.")):
            with self.subTest(expired=expired):
                path = list_page.STUDIO_CARD_PATH
                page = self.request(path + "?" + urlencode({"body": key, "item": row.key}))
                self.assertEqual(page.status, 200)
                fields = {match[1]: html.unescape(match[2]) for match in re.finditer(
                    r'<input type="hidden" name="([^"]+)" value="([^"]*)"', page.body.decode())}
                self.assertEqual(fields["row"], key)
                until = now + timedelta(hours=-1 if expired else 1)
                body = urlencode({**fields, "outcome": "later", "feedback": words, "later": until.isoformat()})
                headers = {send_hold.REQUEST_HEADER: send_hold.new_hold_id(),
                           review_page.SAVE_ATTEMPT_HEADER: secrets.token_hex(16)}
                with capture_sender("send_to_staff") as send:
                    for _ in range(2):
                        status, reply = self.post(path, body, headers=headers)
                        self.assertEqual(status, 200, reply)
                        result = cast(dict[str, object], json.loads(reply))
                        self.assertIs(result["words_saved"], True)
                        if expired:
                            self.assertIs(result["applied"], False)
                            self.assertIn("future parking date", str(result["reason"]))
                    send.assert_called_once()
                saved = list_records.load(row.keeper, row.item.id)
                notices = the_list.feedback_requests(saved).values()
                if expired:
                    notice, = notices
                    self.assertEqual(notice.form_words, words)
                    self.assertEqual(saved.parked_until, row.item.parked_until)
                else:
                    self.assertEqual(saved.parked_until, until)
                    self.assertEqual([entry.what for entry in saved.log].count("Later: " + words), 1)

    def test_studio_later_retries_pending_delivery_without_a_delivery_line(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        until = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        body = case.body(key, "later", "Wait for the desktop check.") + "&" + urlencode({
            "revision": shown[1].decode(), "later": until.isoformat()})
        with (patch.object(change_page, "send_to_staff", side_effect=[change_page.DeliveryUnconfirmed(), change_page.DeliveryConfirmed(True)]) as send,
              patch.object(change_page, "studio_alert_targets", return_value=()) as route):
            status, reply = self.post(review_page.PAGE_PATH, body, headers={review_page.DELIVERY_RESULT_HEADER: "1"})
            self.assertEqual(status, 200, reply)
            self.assertNotIn(b"send_failure", reply)
            saved = list_records.load(row.keeper, row.item.id)
            self.assertEqual(saved.parked_until, until)
            notice, = the_list.feedback_requests(saved).values()
            self.assertEqual(notice.state, "pending")
            self.assertFalse(case.status.has_deferred_alerts())
            self.server.resend_list_words()
            self.server.resend_list_words()
        self.assertEqual(send.call_count, 2)
        self.assertEqual(len({cast(str, call.kwargs["key"]) for call in send.call_args_list}), 1)
        route.assert_not_called()
        self.assertEqual(the_list.feedback_requests(list_records.load(row.keeper, row.item.id))[notice.request].state, "sent")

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
        saved = list_records.load(row.keeper, row.item.id)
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

        def save_item(store: record_store.NumberedRecords, item: list_records.ListItem, **options: object) -> None:
            notice = the_list.feedback_requests(item).get(request)
            if fail_result and notice is not None and notice.state == "sent":
                raise OSError("The delivery result could not save.")
            cast(Callable[..., None], save)(store, item, **options)

        headers = {review_page.DELIVERY_RESULT_HEADER: "1"}
        with (patch.object(the_list, "_save", side_effect=save_item),
              patch.object(change_page, "send_to_staff", side_effect=[None, change_page.DeliveryConfirmed(True)]) as send):
            status, reply = self.post(review_page.PAGE_PATH, body, headers=headers)
            self.assertEqual(status, 200, reply)
            self.assertNotIn(b"send_failure", reply)
            parked = list_records.load(row.keeper, row.item.id)
            self.assertEqual(parked.parked_until, until)
            self.assertEqual(the_list.feedback_requests(parked)[request].state, "pending")
            fail_result = False
            self.server.resend_list_words()
        first, second = send.call_args_list
        self.assertEqual(cast(object, first.kwargs["key"]), cast(object, second.kwargs["key"]))
        saved = list_records.load(row.keeper, row.item.id)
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
        failure = RuntimeError("The owner is offline.")
        team = fixture_member("showrunner", name="alert-team")
        with (patch.object(change_page, "send_to_staff", side_effect=[failure, None, failure, change_page.DeliveryConfirmed(True)]) as send,
              patch.object(change_page, "studio_alert_targets", return_value=(team.id,)) as route):
            status, reply = self.post(review_page.PAGE_PATH, body, headers=headers)
            self.assertEqual(status, 200, reply)
            self.assertNotIn(b"send_failure", reply)
            saved = list_records.load(row.keeper, row.item.id)
            self.assertEqual(the_list.feedback_requests(saved)[request].state, "alerted")
            status, reply = self.post(review_page.PAGE_PATH, body, headers=headers)
            self.assertEqual(status, 200, reply)
            self.assertNotIn(b"send_failure", reply)
            self.server.resend_list_words()
        self.assertEqual(send.call_count, 4)
        owner_sends = [entry for entry in send.call_args_list if entry.args[0] == row.item.owner]
        self.assertEqual(len(owner_sends), 3)
        self.assertEqual(len({cast(str, entry.kwargs["key"]) for entry in owner_sends}), 1)
        self.assertEqual(send.call_args_list[1].args[0], team.id)
        self.assertIn("Wait for the desktop check.", cast(str, send.call_args_list[1].args[2]))
        route.assert_called_once()
        self.assertEqual(the_list.feedback_requests(list_records.load(row.keeper, row.item.id))[request].state, "sent")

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
        with (patch.object(change_page, "studio_alert_targets", return_value=()),
              patch.object(change_page, "send_to_staff", side_effect=[change_page.DeliveryUnconfirmed(), change_page.DeliveryConfirmed(True)]) as send):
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

    def test_held_studio_answer_returns_its_save_receipt_before_delivery(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        body = case.body(key, "answer", "Use the wide layout.") + "&" + urlencode({"revision": shown[1].decode()})
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        sending, release = threading.Event(), threading.Event()

        def send_answer(*_args: object, **_kwargs: object) -> str:
            sending.set()
            return "sent" if release.wait(5) else "pending"

        with patch.object(change_page, "send_to_staff", side_effect=send_answer) as send:
            status, marker, held = self.held_http("POST", review_page.PAGE_PATH, body.encode(), headers={
                "Content-Type": "application/x-www-form-urlencoded", send_hold.HOLD_HEADER: "1",
                review_page.DELIVERY_RESULT_HEADER: "studio-answer"})
            self.assertEqual((status, marker), (202, "held"), held)
            send.assert_not_called()
            endpoint = f"{send_hold.HOLD_PATH}/{held['hold']}"
            try:
                self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
                status, _, reply = self.held_result(endpoint)
                self.assertEqual(status, 200, reply)
                self.assertIs(reply.get("words_saved"), True)
                self.assertEqual(reply.get("words_delivery"), "pending")
                self.assertTrue(sending.wait(2))
                self.assertEqual(self.held_result(endpoint)[2], reply)
            finally:
                release.set()
        send.assert_called_once()

    def test_studio_keeps_the_ask_and_answer_in_one_conversation(self) -> None:
        case, key, row = self.filed_studio_team_question()
        words = ("Does the wide layout fit on a laptop?", "Use the wide layout.")
        with (patch.object(change_page, "send_question", return_value=question_outcome()) as ask,
              capture_sender("send_to_staff") as answer):
            for action, text in zip(("question", "answer"), words, strict=True):
                data = self.server.review_cache.get().body(
                    key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
                shown = re.search(rb'name="revision" value="([^"]+)"', data)
                assert shown is not None
                body = case.body(key, action, text) + "&" + urlencode({"revision": shown[1].decode()})
                status, reply = self.post(review_page.PAGE_PATH, body, headers={review_page.DELIVERY_RESULT_HEADER: "1"})
                self.assertEqual(status, 200, reply)
            ask.assert_called_once()
            answer.assert_called_once()
        saved = list_records.load(row.keeper, row.item.id)
        assert saved.conversation is not None
        question, response = saved.conversation.messages[-2:]
        self.assertEqual((question.words, response.words), words)
        assert question.intent is not None and response.intent is not None
        self.assertNotEqual(question.intent.key, response.intent.key)
        self.assertEqual(response.reply_to, saved.conversation.first)

    @patch.object(review_actions, "list_question_action", new=Mock(return_value=None))
    def test_studio_answer_retries_when_the_team_record_write_fails(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        words = "Use the wide layout."
        body = case.body(key, "answer", words) + "&" + urlencode({"revision": shown[1].decode()})
        with patch.object(change_page, "send_to_staff", side_effect=[change_page.DeliveryUnconfirmed(), None]) as send:
            with patch.object(case.status, "record_studio_failure_locked", side_effect=OSError("The team record failed.")):
                status, reply = self.post(review_page.PAGE_PATH, body, headers={review_page.DELIVERY_RESULT_HEADER: "1"})
            self.assertEqual(status, 200, reply)
            self.assertNotIn(b"send_failure", reply)
            self.assertEqual(case.status.request_attempts, {})
            self.assertTrue(case.status.has_deferred_studio_notices())
            change_page.recover_deferred_studio_notices(case.status)
            change_page.recover_deferred_studio_notices(case.status)
        first, retry = send.call_args_list
        self.assertEqual(first, retry)
        self.assertEqual(retry.args[0], row.item.owner)
        self.assertIn(words, cast(str, retry.args[2]))
        self.assertFalse(case.status.has_deferred_studio_notices())


if __name__ == "__main__":
    _ = unittest.main()
