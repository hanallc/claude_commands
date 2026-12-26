"""HTTP behavior on localhost and retention in disposable snapshot folders."""
from __future__ import annotations
from scripts.production import list_records, list_settings, change_review, change_routing, record_store, staff, the_list
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission as list_admission
import contextlib
import errno
import fcntl
import base64
import hashlib
import html
import importlib.util
import json
import gzip
import os
import stat
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from http.client import HTTPConnection, RemoteDisconnected
from io import StringIO
from pathlib import Path
from unittest.mock import ANY, DEFAULT, Mock, call, patch  # pyright: ignore[reportAny]
from typing import Literal, cast, override
from urllib.parse import SplitResult, parse_qsl, urlencode
from uuid import uuid4
from xml.etree import ElementTree
from scripts.disks import disks_page, report_health
from scripts.lib import session_folder
from scripts.aws_target import aws_page, quota_amounts
from scripts.accounts import login_sittings, move_faults, moves
from scripts.alerts import aws_reads
from scripts.agents import remote
from scripts.build_queue import kill_action, scheduled_runs
from scripts.build_queue.test_scheduled_runs import SYNC, TimerFixture, journal_run
from scripts.review_links.browser_test_support import MarionetteFirefox, shared_chrome
from scripts.review_links.old_reply_test_support import put_old_proof_in_note
from scripts.review_links.server_test_support import ReviewLinksTestServer, started_review_server
from scripts.review_links.start_order import StartOrder
from scripts.review_links.setting_controls_test_support import MODEL_CONFIG_FIXTURE, copy_console_config_fixture
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import (
    change_browser, for_you, for_you_page, go_ledger, new_item_dialog, review_submissions, console_tune, page_frame, pasted_image, picture_saves, review_link, studio_cache, accounts_page, accounts_ready, change_page, console, image_store, images,
    list_page, profile_move_runs, refusal_answer_index, review_actions, review_page, review_save_bug, save_fault, save_log, save_receipts, send_hold, serve, settings_page, studio_page,
)
from scripts.lib import atomic_file, conf, file_lock, models_registry, scratch, tune
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.maintenance.schedule import IntervalHistory, locked_history
from scripts.whoami import agent_accounts, run_out, usage_store
from scripts.review_links.review_links_test_support import (
    write_server_config, setUpModule as setUpModule, new_item_notice_log as new_item_notice_log,
    read_new_item_notices as read_new_item_notices, HandlerCalls as HandlerCalls, ReviewLinksServerFixture,
    old_review_place,
)


class ReviewLinksServerTests(ReviewLinksServerFixture):
    port: int

    def test_console_health_replaces_one_file_in_the_hold_folder(self) -> None:
        folder = self.root / send_hold.HOLD_FOLDER
        first = self.request("/console/health")
        self.assertEqual((first.status, cast(object, json.loads(first.body))), (200, {"ok": True}))
        probe, = folder.iterdir()
        data = probe.read_bytes()
        self.assertTrue(data)
        _ = probe.write_bytes(b"old")
        second = self.request("/console/health")
        self.assertEqual((second.status, second.body), (200, first.body))
        self.assertEqual(list(folder.iterdir()), [probe])
        self.assertEqual(probe.read_bytes(), data)

        for directory in (False, True):
            def fail_sync(descriptor: int) -> None:
                if stat.S_ISDIR(os.fstat(descriptor).st_mode) == directory:
                    raise OSError("Disk sync failed.")

            with self.subTest(directory=directory), patch.object(os, "fsync", fail_sync):
                reply = self.request("/console/health")
                self.assertEqual((reply.status, cast(object, json.loads(reply.body))), (503, {"code": "console_down"}))

    def test_console_health_reports_a_read_only_hold_folder(self) -> None:
        folder = self.root / send_hold.HOLD_FOLDER
        folder.mkdir(exist_ok=True)
        self.addCleanup(folder.chmod, folder.stat().st_mode)
        folder.chmod(0o500)
        reply = self.request("/console/health")
        self.assertEqual((reply.status, cast(object, json.loads(reply.body))), (503, {"code": "console_down"}))

    def test_console_health_answers_during_a_page_build(self) -> None:
        started = threading.Event()
        release = threading.Event()
        pages = self.server.console_pages

        def busy_pages() -> tuple[console.ConsolePage, ...]:
            started.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return pages()

        with patch.object(self.server, "console_pages", busy_pages), ThreadPoolExecutor(max_workers=1) as requests:
            page = requests.submit(self.request, "/console/")
            try:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                reply = self.request("/console/health")
                self.assertEqual((reply.status, cast(object, json.loads(reply.body))), (200, {"ok": True}))
                self.assertFalse(page.done())
            finally:
                release.set()
            self.assertEqual(page.result().status, 200)

    def mac_server(self, root: Path) -> serve.ReviewLinksServer:
        root.mkdir(exist_ok=True)
        members = staff.snapshot()
        with (patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "authority_snapshot", return_value=members), patch.object(staff, "snapshot", return_value=members),
              patch.object(serve, "loaded_module_stamps", return_value={})):
            mac = self.enterContext(started_review_server(("127.0.0.1", 0), root, initialize_review=True))
        mac.verified_tailscale_address = self.server.verified_tailscale_address = "127.0.0.1"
        thread = threading.Thread(target=mac.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(mac.shutdown)
        owner = for_you.ConsoleAddress("127.0.0.1", self.port)
        _ = self.enterContext(patch.object(for_you, "console_address", return_value=owner))
        secret = change_browser.browser_manifest(change_page.console_folder(self.server.review_cache.root))[0]
        _ = self.enterContext(patch.object(serve, "owner_tokens",
                                           return_value=(self.server.new_item_token, secret)))
        self.port = mac.server_port
        return mac

    def test_mac_keeps_legacy_proof(self) -> None:
        from scripts.review_links.test_review_submissions import request

        owner = fixture_member("producer", name="mac-proof")
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,))))
        with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}):
            saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.INVESTIGATION, recipient=owner.id))
            _ = put_old_proof_in_note(saved)
            before = saved.path.read_bytes()
            _ = self.mac_server(self.root)
            self.assertTrue(saved.path.read_bytes() == before)

    def test_mac_record_pages(self) -> None:
        _ = self.mac_server(self.root.parent / "mac")
        navigation = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
        # A browser sends no Sec-Fetch header over plain HTTP, for the console and for the pages in its frames.
        plain = {"Accept": "text/html,application/xhtml+xml"}
        for headers in (navigation, plain):
            for path in ("/console/", "/console?page=studio"):
                with self.subTest(path=path, headers=headers):
                    reply = self.request(path, headers=headers)
                    self.assertEqual((reply.status, reply.headers.get("location")),
                                     (303, f"http://127.0.0.1:{self.server.server_port}{path}"))
            for path in (review_page.PAGE_PATH + "?item=Q1", studio_page.PAGE_PATH, images.PAGE_PATH, settings_page.PAGE_PATH,
                         "/images/a/b.png", "/abc123/changes.html"):
                with self.subTest(path=path, headers=headers):
                    reply = self.request(path, headers=headers)
                    self.assertNotIn(f"127.0.0.1:{self.server.server_port}", reply.headers.get("location", ""))
                    if path in (studio_page.PAGE_PATH, settings_page.PAGE_PATH):
                        self.assertEqual(reply.status, 200)
                        self.assertIn(self.server.new_item_token.encode(), reply.body)
        reply = self.request("/console/?page=accounts", headers=navigation)
        self.assertNotIn(f"127.0.0.1:{self.server.server_port}", reply.headers.get("location", ""))
        self.assertEqual(reply.status, 200)
        with patch.object(for_you, "console_address") as address:
            self.assertEqual(self.request(review_page.PAGE_PATH, headers={"Origin": "http://other"}).status, 403)
            address.assert_not_called()
        self.assertEqual(self.request(review_page.NEW_ITEM_PATH, method="HEAD").status, 405)

    def test_mac_go_records_on_natedev(self) -> None:
        """natedev has the Go records and the result of each send."""
        mac = self.mac_server(self.root.parent / "mac")
        assert mac.forward is not None
        no_caller = urlencode({"item": "L1", "ask": "a1", "result": "Stopped.", "caller": "nobody"})
        with (patch.object(mac.forward, "send", wraps=mac.forward.send) as send,
              patch.object(list_page, "go_words_states", wraps=list_page.go_words_states) as states):
            status, reply = self.post(go_ledger.GO_WORDS_PATH, urlencode({"go-words": "keeper=x"}))
            self.assertEqual((status, json.loads(reply)),
                             (200, {"go_words": ["unknown"], "closed": [False], "words_field": [True]}))
            self.assertEqual(states.call_args.args[:2], (self.server.root, self.server.store_folder))
            self.assertEqual(self.request(f"{go_ledger.GO_RETURN_PATH}?{no_caller}").status, 403)
            for path in (go_ledger.GO_PATH, go_ledger.GO_NO_PATH):
                self.assertEqual(self.post(path, urlencode({"delivery-mode": "status", "delivery": "x"}))[0], 400)
        self.assertEqual([cast(SplitResult, sent.args[1]).path for sent in send.call_args_list],
                         [go_ledger.GO_WORDS_PATH, go_ledger.GO_RETURN_PATH, go_ledger.GO_PATH, go_ledger.GO_NO_PATH])

    def test_mac_settings_save_on_natedev(self) -> None:
        """The Studio reads its settings on natedev. An old Settings tab has the token of the Mac."""
        mac = self.mac_server(self.root.parent / "mac")
        form = {"Content-Type": "application/x-www-form-urlencoded"}

        def press(name: str, value: str) -> dict[str, object]:
            body = urlencode({name: value, "token": mac.new_item_token}).encode()
            status, _, saved = self.held_http("POST", settings_page.PAGE_PATH, body, headers=form)
            self.assertEqual(status, 200, saved)
            return saved

        config = conf.read("review_links")
        before = settings_page.undo_seconds(self.server.store_folder, config)
        seconds = 3 if before != 3 else 4
        saved = press("seconds", str(seconds))
        # Kill on the Builds page of the Mac uses the copy of the Undo time.
        for folder in (self.server.store_folder, mac.store_folder):
            self.assertEqual(settings_page.undo_seconds(folder, config), seconds)
        self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{saved['hold']}/undo")[0], 200)
        for folder in (self.server.store_folder, mac.store_folder):
            self.assertEqual(settings_page.undo_seconds(folder, config), before)
        assert mac.forward is not None
        held = (202, [("Content-Type", "application/json"), ("X-Send-Hold", "held")], b'{"hold":"other","seconds":0}')
        with patch.object(mac.forward, "send", return_value=held):
            body = urlencode({"seconds": str(seconds), "token": mac.new_item_token}).encode()
            self.assertEqual(self.held_http("POST", settings_page.PAGE_PATH, body, headers=form)[0], 202)
        self.assertEqual(settings_page.undo_seconds(mac.store_folder, config), before)
        _ = press("studio-closed", "on")
        self.assertTrue(settings_page.studio_shows_closed(self.server.store_folder))
        self.assertFalse((mac.store_folder / settings_page.STUDIO_CLOSED_FILE).exists())
        # Accounts and the other pages of the Mac show the same theme.
        _ = press("theme", "light")
        for folder in (self.server.store_folder, mac.store_folder):
            self.assertIs(settings_page.theme(folder), settings_page.Theme.LIGHT)

    def test_mac_question_press(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        words = "Keep the wide layout for the team."
        fields = dict(parse_qsl(case.body(key, "answer", words), keep_blank_values=True))
        mac = self.mac_server(self.root.parent / "mac")
        browser = change_page.ReviewBrowser(*change_browser.browser_manifest(change_page.console_folder(mac.root)))
        fields.update(revision=shown[1].decode(), token=change_browser.row_token(browser, key))
        with (patch.object(mac.review_cache, "save", wraps=mac.review_cache.save) as local_save,
              patch.object(self.server.review_cache, "save", wraps=self.server.review_cache.save) as save,
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed(True)) as send):
            status, _ = self.post(review_page.PAGE_PATH, urlencode(fields), origin=f"http://127.0.0.1:{self.port}",
                                  headers={review_page.DELIVERY_RESULT_HEADER: "1"})
            self.assertEqual(status, 200)
            self.assert_studio_question_message(send, row, words)
        save.assert_called_once()
        local_save.assert_not_called()
        self.assertIn(words, dict(parse_qsl(cast(str, save.call_args.args[0])))["feedback"])
        self.assertFalse(mac.delivery_status.read_view().paths)
        self.assertFalse(list(mac.root.rglob("Q*.md")))

    def test_server_start_applies_an_interrupted_clear(self) -> None:
        from scripts.for_you.action import ActionStore

        store = ActionStore()
        action = store.add(title="Check the release", command="./check-release", machine="natedev", cwd="/work/release",
                           requested_by="release", reason="Check the release before publication.", waits="Release",
                           concerns="tools", dedupe_key="release-check")
        root = self.root.parent / "restart"
        root.mkdir()
        with started_review_server(("127.0.0.1", 0), root) as previous:
            address = (previous.bound_address, previous.server_port)
            host = f"{previous.bound_address}:{previous.server_port}"
            headers = {"Host": host, "Origin": f"http://{host}", "Content-Type": "application/x-www-form-urlencoded"}
            body = urlencode({"token": previous.new_item_token, "card": for_you.action_row(action, "release").clear_id}).encode()
            # Stop after the server stores the action and before the handler applies it.
            with previous.send_holds.direct(for_you_page.CLEAR_PATH, headers, body, send_hold.new_hold_id()) as save:
                self.assertIsInstance(save, send_hold.DirectSave)
                # Block retries before direct() exits because the first server cannot answer them.
                _ = self.enterContext(patch.object(previous.send_holds, "_start_timer"))
            self.assertEqual(store.get(action.key).status, "open")
            self.assertTrue(previous.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
            # The stored action names this port. The next server takes the open socket, as in a restart.
            listener = os.dup(previous.socket.fileno())
        with (patch.dict(os.environ, {serve.LISTEN_FD: str(listener)}),
              patch.object(serve, "tailscale_ip", return_value=address[0]),
              patch.object(serve, "inherited_listener", wraps=serve.inherited_listener) as inherit):
            try:
                with started_review_server(address, root):
                    self.assertEqual(store.get(action.key).status, "done")
            finally:
                # started_review_server restores LISTEN_FD even after inherited_listener takes the socket.
                if not inherit.called and serve.LISTEN_FD in os.environ:
                    os.close(listener)

    def test_mac_held_press(self) -> None:
        root = self.root.parent / "mac"
        root.mkdir()
        card = f"action/{uuid4()}"
        body = urlencode({"token": serve.page_token(root), "card": card}).encode()
        path = for_you_page.CLEAR_PATH
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": "http://127.0.0.1:80"}
        previous = serve.StudioSendHolds(root / send_hold.HOLD_FOLDER, send_hold.replay_to("127.0.0.1", 80))
        saved = previous.hold(path, headers, body, 60)
        self.assertTrue(previous.stop_when_idle(5))
        mac = self.mac_server(root)
        with patch.object(for_you, "clear_card") as clear:
            endpoint = f"{send_hold.HOLD_PATH}/{saved['hold']}"
            self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
            self.assertEqual(self.held_http("GET", endpoint)[0], 200)
            clear.assert_called_once_with(card)
            self.assertTrue(self.server.send_holds.has_hold(saved["hold"]))
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
            request = send_hold.new_hold_id()
            status, marker, fields = self.held_http("POST", path, body, headers={
                "Content-Type": headers["Content-Type"], send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: request})
            self.assertEqual((status, marker, fields.get("hold")), (202, "held", request))
            self.assertFalse(mac.send_holds.has_hold(request))
            self.assertTrue(self.server.send_holds.has_hold(request))
            self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{request}/undo")[0], 200)
            clear.assert_called_once()

    def test_mac_keeps_the_requests_of_a_press_whose_first_write_runs(self) -> None:
        mac = self.mac_server(self.root.parent / "mac")
        assert mac.forward is not None
        holds = mac.send_holds
        write = holds._write  # pyright: ignore[reportPrivateUsage]
        writing, finish = threading.Event(), threading.Event()

        def slow(hold_id: str, saved: send_hold.HoldFile) -> None:
            if saved["state"] == "pending" and not writing.is_set():
                writing.set()
                self.assertTrue(finish.wait(TEST_HANG_GUARD_SECS))
            write(hold_id, saved)

        key = send_hold.new_hold_id()
        endpoint = f"{send_hold.HOLD_PATH}/{key}"
        reply = (200, [("Content-Type", "application/json")], b"{}")
        with (patch.object(holds, "_write", slow), patch.object(mac.forward, "send", return_value=reply) as send,
              ThreadPoolExecutor(1) as threads):
            press = threads.submit(holds.hold, for_you_page.CLEAR_PATH, {}, b"card=action", 600, request_id=key)
            try:
                self.assertTrue(writing.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(self.held_http("GET", endpoint, headers={send_hold.REQUEST_HEADER: key})[:2], (202, "pending"))
                send.assert_not_called()
            finally:
                finish.set()
            self.assertEqual(press.result(TEST_HANG_GUARD_SECS)["hold"], key)
            self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
            self.assertEqual(self.held_result(endpoint)[0], 200)
            send.assert_called_once()

    def test_a_result_read_ends_while_a_later_write_of_the_same_hold_waits(self) -> None:
        self.server.verified_tailscale_address = self.server.bound_address
        holds = self.server.send_holds
        write = holds._write  # pyright: ignore[reportPrivateUsage]
        join = holds._join  # pyright: ignore[reportPrivateUsage]
        applied, joined = send_hold.new_hold_id(), send_hold.new_hold_id()
        write(applied, {"state": "released", "status": 200, "content_type": "application/json",
                        "body": base64.b64encode(b"{}").decode(), "released_at": time.time()})
        # The confirmation keeps the result readable. Before the join is on the disk, its request has no result.
        for key, change, during in ((applied, lambda: holds.confirm(applied), (200, "")),
                                    (joined, lambda: join(joined, applied), (202, "pending"))):
            with self.subTest(during=during):
                writing, finish = threading.Event(), threading.Event()

                def slow(hold_id: str, saved: send_hold.HoldFile, writing: threading.Event = writing,
                         finish: threading.Event = finish) -> None:
                    with holds._turn(hold_id):  # pyright: ignore[reportPrivateUsage]
                        writing.set()
                        self.assertTrue(finish.wait(TEST_HANG_GUARD_SECS))
                        write(hold_id, saved)

                with (patch.object(holds, "_write", slow), patch.object(send_hold, "result_wait", return_value=0),
                      ThreadPoolExecutor(1) as threads):
                    later = threads.submit(change)
                    try:
                        self.assertTrue(writing.wait(TEST_HANG_GUARD_SECS))
                        status, marker, _ = self.held_http("GET", f"{send_hold.HOLD_PATH}/{key}")
                        self.assertEqual((status, marker or ""), during)
                        self.assertFalse(later.done())
                    finally:
                        finish.set()
                    _ = later.result(TEST_HANG_GUARD_SECS)

    def test_mac_stored_press_failures(self) -> None:
        refused = (409, [("Content-Type", "application/json")], b'{"reason":"Item changed."}')
        held = (202, [("X-Send-Hold", "held")], b'{"hold":"other","seconds":0}')
        pending = (202, [("X-Send-Hold", "pending")], b'{"pending":true}')
        lost = serve.AnswerLost("Lost answer")
        # natedev has the press after "held" or "pending". The next request reads its result.
        for name, failures, attempts, status in (("refused", [refused], 1, 409), ("held", [held, pending], 3, 200),
                                                 ("pending", [pending, pending], 3, 200), ("lost", [lost, lost], 3, 200)):
            with self.subTest(name=name):
                self.port = self.server.server_port
                mac = self.mac_server(self.root.parent / f"mac-{name}")
                assert mac.forward is not None
                card = f"action/{uuid4()}"
                body = urlencode({"token": mac.new_item_token, "card": card}).encode()
                headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": f"http://127.0.0.1:{self.port}"}
                holds = mac.send_holds
                key = holds.hold(for_you_page.CLEAR_PATH, headers, body, 60)["hold"]
                endpoint = f"{send_hold.HOLD_PATH}/{key}"
                path = mac.root / send_hold.HOLD_FOLDER / f"{key}.json"
                timer = holds._start_timer  # pyright: ignore[reportPrivateUsage]

                def start_now(identity: str, _seconds: float) -> None:
                    undone.append(holds.undo(identity))
                    timer(identity, 0)

                undone: list[send_hold.UndoResult] = []
                replies = [*failures, DEFAULT]
                with (patch.object(for_you, "clear_card") as clear, redirect_stderr(StringIO()) as errors,
                      patch.object(holds, "_start_timer", side_effect=start_now),
                      patch.object(mac.forward, "send", wraps=mac.forward.send, side_effect=replies) as send):
                    self.assertTrue(holds.send_now(key))
                    code, _, result = self.held_http("GET", endpoint)
                    self.assertEqual((send.call_count, code), (attempts, status))
                    self.assertEqual(set(undone), {send_hold.UndoResult.ALREADY_SENT} if attempts > 1 else set())
                    self.assertEqual(sum(line.startswith("review-links") for line in errors.getvalue().splitlines()), 1)
                    if status == 409:
                        self.assertEqual(result, {"reason": "Item changed."})
                        self.assertTrue(holds.stop_when_idle(5))
                        mac.shutdown()
                        self.port = self.server.server_port
                        restarted = self.mac_server(mac.root)
                        assert restarted.forward is not None
                        with patch.object(restarted.forward, "send") as repeated:
                            self.assertEqual(self.held_http("GET", endpoint)[::2], (409, {"reason": "Item changed."}))
                            repeated.assert_not_called()
                        clear.assert_not_called()
                        kept = cast(dict[str, str], json.loads(path.read_bytes()))
                        self.assertEqual(base64.b64decode(kept["body"]), body)
                        continue
                    self.assertEqual([call.args[0] for call in send.call_args_list],
                                     ["POST", "POST" if name == "lost" else "GET", "POST"])
                    clear.assert_called_once_with(card)
                    self.assertEqual(json.loads(path.read_bytes())["state"], "released")

    def test_mac_names_a_press_that_natedev_applied_before_its_result(self) -> None:
        mac = self.mac_server(self.root.parent / "mac")
        assert mac.forward is not None
        held = (202, [("X-Send-Hold", "held")], b'{"hold":"other","seconds":0}')
        for applied, lost in ((False, False), (True, False), (False, True)):
            with self.subTest(applied=applied, lost=lost):
                fields = {"pending": True} | ({"save_applied": True} if applied else {})
                pending = (202, [("X-Send-Hold", "pending")], json.dumps(fields).encode())
                holds = mac.send_holds
                # A press waits for an older press on the same card, so each case has its own card.
                key = holds.hold(for_you_page.CLEAR_PATH, {}, f"card={applied}-{lost}".encode(), 60)["hold"]
                timer = holds._start_timer  # pyright: ignore[reportPrivateUsage]
                kept, starts = threading.Event(), iter((True,))

                def start_once(identity: str, _seconds: float) -> None:
                    if next(starts, False):
                        timer(identity, 0)
                    else:
                        kept.set()

                # send_now starts the first send. The timer starts one retry with the same result.
                replies = [held, serve.AnswerLost() if lost else pending] * 2
                with (patch.object(mac.forward, "send", side_effect=replies),
                      redirect_stderr(StringIO()) as errors,
                      patch.object(holds, "_start_timer", side_effect=start_once)):
                    self.assertTrue(holds.send_now(key))
                    self.assertTrue(kept.wait(TEST_HANG_GUARD_SECS))
                self.assertIs(holds.save_applied(key), applied)
                self.assertIs(holds.fault(key), save_fault.SaveFault.NO_ANSWER if lost else None, errors.getvalue())

    def test_mac_stored_press_that_natedev_saved_is_no_refusal(self) -> None:
        """The Mac does not refuse a press after a 503, or after a result that another page read.

        Only the facts of that result prove the save.
        """
        mac = self.mac_server(self.root.parent / "mac")
        assert mac.forward is not None
        json_type = ("Content-Type", "application/json")
        waits = (503, [json_type], b'{"saved":true,"reason":"The answer is saved. Its delivery waits."}')
        done = (200, [json_type], b'{"state":"done"}')
        held = (202, [json_type, ("X-Send-Hold", "held")], b'{"hold":"other","seconds":0}')
        confirmed = (404, [json_type, ("X-Send-Hold-Outcome", "confirmed")], b'{"hold_state":"confirmed"}')
        proved = (404, [json_type, ("X-Send-Hold-Outcome", "confirmed")],
                  b'{"hold_state":"confirmed","reply":{"state":"done"}}')
        holds = mac.send_holds
        folder = mac.root / send_hold.HOLD_FOLDER
        timer = holds._start_timer  # pyright: ignore[reportPrivateUsage]

        def start_now(identity: str, _seconds: float) -> None:
            timer(identity, 0)

        for name, replies, methods, result in (
                ("delivery waits", [waits, done], ["POST", "POST"], {"state": "done"}),
                ("result read", [held, confirmed], ["POST", "GET"], {"hold_state": "confirmed"}),
                ("proved result read", [held, proved], ["POST", "GET"], {"state": "done"})):
            with self.subTest(name=name):
                key = holds.hold(for_you_page.CLEAR_PATH, {}, b"card=action", 60)["hold"]
                with (patch.object(mac.forward, "send", side_effect=replies) as send, redirect_stderr(StringIO()) as errors,
                      patch.object(holds, "_start_timer", side_effect=start_now)):
                    self.assertTrue(holds.send_now(key))
                    self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{key}")[::2], (200, result))
                self.assertEqual([call.args[0] for call in send.call_args_list], methods)
                for call in send.call_args_list:
                    if call.args[0] == "POST":
                        self.assertIn((send_hold.REQUEST_HEADER, key), cast(serve.Headers, call.args[2]))
                self.assertNotIn("refused", errors.getvalue())
                self.assertEqual(json.loads((folder / f"{key}.json").read_bytes())["state"], "released")
                self.assertEqual([path for path in mac.root.rglob(f"{key}.json") if path.parent != folder], [])

    def test_mac_sends_a_picture_to_the_machine_that_has_its_words(self) -> None:
        mac = self.mac_server(self.root.parent / "mac")
        assert mac.forward is not None
        local = mac.send_holds.hold(kill_action.PATH, {}, b"reference=a", 60)["hold"]
        stored = {"result": "stored", "path": "/images/a.png"}
        reply = (200, [("Content-Type", "application/json")], json.dumps(stored).encode())
        for hold, expected, sends in ((local, (503, {"result": "retry"}), 0), (send_hold.new_hold_id(), (200, stored), 1)):
            with (self.subTest(sends=sends), redirect_stderr(StringIO()),
                  patch.object(mac.forward, "send", return_value=reply) as send):
                path = pasted_image.PICTURE_PATH + "?" + urlencode({"hold": hold, "number": 1, "name": "a.png"})
                self.assertEqual(self.held_http("POST", path, b"picture", headers={"Content-Type": "image/png"})[::2], expected)
                self.assertEqual(send.call_count, sends)

    def test_mac_stored_press_gives_its_picture_to_the_item(self) -> None:
        """The words of an old press are on natedev, so its picture goes there, also when natedev names another hold."""
        from scripts.review_links.test_review_submissions import PNG

        _, form, _ = self.joined_picture_delete_forms()
        mac = self.mac_server(self.root.parent / "mac")
        holds = mac.send_holds
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": f"http://127.0.0.1:{self.port}",
                   send_hold.PICTURES_HEADER: "1"}
        folder = mac.root / send_hold.HOLD_FOLDER

        def picture_path(hold: str, name: str) -> str:
            return pasted_image.PICTURE_PATH + "?" + urlencode({"hold": hold, "number": 1, "name": name})

        def press(words: str, *, valid: bool = True) -> str:
            request = uuid4().hex
            token = list_page.request_token(mac.root, staff.StaffId(form["keeper"]), form["id"], request) if valid else "0" * 64
            fields = {**form, "action": "tell", "words": words, "request": request, "token": token}
            return holds.hold(studio_page.PAGE_PATH, headers, urlencode(fields).encode(), 60)["hold"]

        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed(True)),
              patch.object(picture_saves, "receive", wraps=picture_saves.receive) as receive):
            for name, other in (("same.png", False), ("other.png", True)):
                with self.subTest(name=name):
                    receive.reset_mock()
                    key = press(f"Words of {name}")
                    if other:
                        # natedev already has different words with this ID, so it makes a hold with another ID.
                        _ = self.server.send_holds.hold(studio_page.PAGE_PATH, {}, b"words=other", 60, request_id=key)
                    self.assertEqual(self.held_http("POST", picture_path(key, name), base64.b64decode(PNG),
                                                    headers={"Content-Type": "image/png"})[0], 503)
                    self.assertTrue(holds.send_now(key))
                    self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{key}")[0], 200)
                    self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{key}/confirm", b"")[0], 200)
                    receive.reset_mock()

                    def send_picture() -> tuple[int, dict[str, object]]:
                        code, _, reply = self.held_http("POST", picture_path(key, name), base64.b64decode(PNG),
                                                        headers={"Content-Type": "image/png"})
                        return code, reply

                    # natedev writes the picture list after its answer, so the browser can need a second attempt.
                    deadline = time.monotonic() + TEST_HANG_GUARD_SECS
                    while (first := send_picture())[0] == 503:
                        self.assertLess(time.monotonic(), deadline, "natedev did not accept the picture.")
                    self.assertEqual((first[0], first[1]["result"]), (200, "stored"))
                    self.assertEqual(send_picture(), first)
                    self.assertTrue(all(call.args[1] is self.server.send_holds for call in receive.call_args_list))
                    self.assertEqual({call.args[2] == key for call in receive.call_args_list}, {not other})
                    item = list_records.load(staff.StaffId(form["keeper"]), form["id"])
                    self.assertIn(f"Words of {name}", str(item))
                    line = f"Picture 1 ({name}) {first[1]['path']}"
                    self.assertEqual(sum(line in saved.words for saved in the_list.feedback_requests(item).values()), 1)
            # A refused press has no picture list. The page gets the refusal and sends no picture.
            with redirect_stderr(StringIO()):
                key = press("Refused words", valid=False)
                self.assertTrue(holds.send_now(key))
                self.assertGreaterEqual(self.held_result(f"{send_hold.HOLD_PATH}/{key}")[0], 400)
            refusal, = (path for path in mac.root.rglob(f"{key}.json") if path.parent != folder)
            self.assertNotIn("pictures", cast(dict[str, object], json.loads(refusal.read_bytes())))
            self.assertIn("body", cast(dict[str, object], json.loads((folder / f"{key}.json").read_bytes())))

    def test_mac_save_log_names_a_press_that_natedev_kept(self) -> None:
        mac = self.mac_server(self.root.parent / "mac")
        assert mac.forward is not None
        holds = mac.send_holds
        states: list[object] = []
        for fields in ({"kept": True}, {"kept": False}):
            key = holds.hold(for_you_page.CLEAR_PATH, {}, b"card=action", 60)["hold"]
            reply = (200, [("Content-Type", "application/json")], json.dumps(fields).encode())
            with patch.object(mac.forward, "send", return_value=reply):
                self.assertTrue(holds.send_now(key))
                self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{key}")[0], 200)
            entries = [cast(dict[str, object], json.loads(line)) for line in (mac.root / save_log.FILE).read_text().splitlines()]
            states.append([entry["state"] for entry in entries if entry["request_id"] == key][-1])
        self.assertEqual(states, ["kept by rule 3", "applied"])

    def test_mac_stored_press_keeps_its_alert_fields(self) -> None:
        mac = self.mac_server(self.root.parent / "mac")
        assert mac.forward is not None
        holds = mac.send_holds
        key = holds.hold(for_you_page.CLEAR_PATH, {}, b"card=action", 60)["hold"]
        path = mac.root / send_hold.HOLD_FOLDER / f"{key}.json"
        route: send_hold.AlertRoute = {"key": "alert", "recipient": "owner"}
        self.assertTrue(holds.update_approval(key, {**holds.open_saves()[key], "approval_since": 5.0,
                                                    "approval_alert": "sent", "approval_route": route}))
        sent: list[dict[str, object]] = []

        def answer(*_arguments: object, **_options: object) -> tuple[int, serve.Headers, bytes]:
            sent.extend((cast(dict[str, object], json.loads(path.read_bytes())), dict(holds.open_saves()[key])))
            return 200, [("Content-Type", "application/json")], b"{}"

        with patch.object(mac.forward, "send", side_effect=answer):
            self.assertTrue(holds.send_now(key))
            self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{key}")[0], 200)
        self.assertEqual([(kept["state"], kept.get("approval_since"), kept.get("approval_alert"), kept.get("approval_route"))
                          for kept in sent], [("applying", 5.0, "sent", route)] * 2)

    def test_mac_undo_after_natedev_saved_a_press_says_already_sent_when_the_result_write_fails(self) -> None:
        mac = self.mac_server(self.root.parent / "mac")
        assert mac.forward is not None
        holds = mac.send_holds
        timer = holds._start_timer  # pyright: ignore[reportPrivateUsage]
        write = atomic_file.write_text_atomic

        def start_late(identity: str, _seconds: float) -> None:
            # The retry must not write the result before the Undo.
            timer(identity, 60)

        def refuse_result(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if cast(dict[str, object], json.loads(text))["state"] == "released":
                raise OSError(errno.ENOSPC, "No space left on device")
            write(path, text, new_file_mode=new_file_mode)

        reply = (200, [("Content-Type", "application/json")], b"{}")
        with (patch.object(mac.forward, "send", return_value=reply) as send, redirect_stderr(StringIO()),
              patch.object(holds, "_start_timer", side_effect=start_late),
              patch.object(send_hold, "write_text_atomic", refuse_result)):
            unsent = holds.hold(for_you_page.CLEAR_PATH, {}, b"card=unsent", 60)["hold"]
            self.assertIs(holds.undo(unsent), send_hold.UndoResult.UNDONE)
            send.assert_not_called()
            key = holds.hold(for_you_page.CLEAR_PATH, {}, b"card=action", 60)["hold"]
            self.assertTrue(holds.send_now(key))
            self.assertIsInstance(holds.result(key, wait=TEST_HANG_GUARD_SECS), send_hold.HeldResponse)
            self.assertIs(holds.undo(key), send_hold.UndoResult.ALREADY_SENT)
            send.assert_called_once()

    def test_mac_starts_no_index_repair_and_no_answer_recovery(self) -> None:
        mac = self.mac_server(self.root.parent / "mac")
        for forward, starts in ((mac.forward, False), (None, True)):
            with (self.subTest(starts=starts), patch.object(mac, "forward", forward), patch.object(mac, "watch_disks", False),
                  patch.object(mac, "next_code_check", 0.0),
                  patch.object(mac, "next_list_projection_check", 0.0),
                  patch.object(mac, "next_tailscale_check", float("inf")),
                  patch.object(serve, "loaded_module_stamps", return_value={}),
                  patch.object(mac, "refusal_index_recovery", None), patch.object(mac, "image_answer_recovery", None),
                  patch.object(mac.refusal_index_check, "due", return_value=True),
                  patch.object(mac.image_answer_check, "due", return_value=True),
                  patch.object(mac, "refresh_list_projections") as lists,
                  patch.object(mac, "start_recovery_thread", return_value=Mock(is_alive=Mock(return_value=False))) as repair,
                  patch.object(mac, "recovery_thread") as recovery):
                # The test server does no maintenance itself.
                serve.ReviewLinksServer.service_actions(mac)
                self.assertEqual(lists.called, starts)
                self.assertEqual("Refusal answer index repair" in [call.args[0] for call in repair.call_args_list], starts)
                self.assertEqual("Image answer recovery" in [call.args[0] for call in recovery.call_args_list], starts)

    def test_mac_stored_list_presses_apply_once(self) -> None:
        """The store adds a field to each form. natedev accepts only the form of the page."""
        picture, first, second = self.joined_picture_delete_forms()
        mac = self.mac_server(self.root.parent / "mac")
        attempt, words = "a" * 32, "Use a & b = c."
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": f"http://127.0.0.1:{self.port}",
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        first["token"] = list_page.request_token(mac.root, staff.StaffId(first["keeper"]), first["id"], first["request"])
        forms = (({**first, "action": "tell", "words": words}, {"failure_attempt": attempt}),
                 (first, {list_page.PICTURE_DELETE_SOURCE: f'{second["keeper"]}/{second["id"]}'}))
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed(True)),
              patch.object(list_page, "save_action", wraps=list_page.save_action) as save):
            for fields, added in forms:
                with self.subTest(action=fields["action"]):
                    save.reset_mock()
                    stored = urlencode({**fields, **added}).encode()
                    key = mac.send_holds.hold(studio_page.PAGE_PATH, headers, stored, 60)["hold"]
                    self.assertTrue(mac.send_holds.send_now(key))
                    status, _, result = self.held_http("GET", f"{send_hold.HOLD_PATH}/{key}")
                    self.assertEqual(status, 200, result)
                    save.assert_called_once()
            # The save report of the form has a row and the signature of the form.
            report = {name: first[name] for name in ("keeper", "id", "request", "token")}
            report.update(row=f'{first["keeper"]}/{first["id"]}', feedback=words, failure_attempt=attempt,
                          reason="The reply was lost.")
            with patch.object(self.server.review_attempts, "outcome", return_value=serve.SavedReviewAttempt(True)):
                for token, expected in ((report["token"], (200, "saved")), ("0" * 64, (403, None))):
                    status, _, receipt = self.held_http(
                        "POST", review_page.SAVE_FAILURE_PATH, urlencode({**report, "token": token}).encode(),
                        headers={"Content-Type": headers["Content-Type"]})
                    self.assertEqual((status, receipt.get("outcome")), expected, receipt)
        item = list_records.load(staff.StaffId(first["keeper"]), first["id"])
        self.assertIn(words, str(item))
        self.assertTrue(image_store.is_removed(picture))

    def test_mac_passes_on_the_older_presses_of_a_press(self) -> None:
        keeper = self.configure_list_keeper()
        mac = self.mac_server(self.root.parent / "mac")
        _ = self.enterContext(patch.object(review_link, "review_root", return_value=self.root))
        _ = self.enterContext(patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed(True)))
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")

        def press(item: list_records.ListItem, action: str) -> bytes:
            request = uuid4().hex
            return urlencode(dict(keeper=keeper.id, id=item.id, request=request, action=action, words="",
                                  until="2099-12-02" if action == "park" else "",
                                  token=list_page.request_token(mac.root, keeper.id, item.id, request))).encode()

        for stored in (False, True):
            with self.subTest(stored=stored):
                item = the_list.add(keeper.id, "Fix the view", owner=list_records.UnassignedOwner.NATE, source="nate", changes={})
                late, newer = send_hold.new_hold_id(), send_hold.new_hold_id()
                body = press(item, "park")
                form = {"Content-Type": "application/x-www-form-urlencoded"}
                headers = {**form, "Origin": f"http://127.0.0.1:{self.port}", "X-Save-Older": late}
                if stored:
                    _ = mac.send_holds.hold(studio_page.PAGE_PATH, headers, press(item, "unpark"), 60, request_id=newer)
                    self.assertTrue(mac.send_holds.send_now(newer))
                    status, _, reply = self.held_result(f"{send_hold.HOLD_PATH}/{newer}")
                else:
                    status, _, reply = self.held_http("POST", studio_page.PAGE_PATH, press(item, "unpark"),
                                                      headers={**headers, send_hold.REQUEST_HEADER: newer})
                self.assertEqual((status, reply.get("applied", True)), (200, True), reply)
                status, _, reply = self.held_http("POST", studio_page.PAGE_PATH, body,
                                                  headers={**form, send_hold.REQUEST_HEADER: late})
                self.assertEqual((status, reply.get("applied")), (200, False), reply)
                self.assertIs(list_records.load(keeper.id, item.id).parked_until, list_records.NoTimestamp.UNSET)

    def test_mac_stored_not_fixed_press_ends(self) -> None:
        """natedev answers this press with a hold, also when the hold has its result. The Mac reads that result."""
        endpoint, fields, _ = self.held_repair()
        self.assertEqual(self.held_http("POST", endpoint + "/undo")[0], 200)
        mac = self.mac_server(self.root.parent / "mac")
        assert mac.forward is not None
        fields["token"] = list_page.request_token(mac.root, staff.StaffId(fields["keeper"]), fields["id"], fields["request"])
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": f"http://127.0.0.1:{self.port}"}
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed(True)),
              patch.object(list_page, "save_action", wraps=list_page.save_action) as save,
              patch.object(mac.forward, "send", wraps=mac.forward.send) as send):
            key = mac.send_holds.hold(studio_page.PAGE_PATH, headers, urlencode(fields).encode(), 60)["hold"]
            self.assertTrue(mac.send_holds.send_now(key))
            status, _, result = self.held_http("GET", f"{send_hold.HOLD_PATH}/{key}")
            self.assertEqual(status, 200, result)
            save.assert_called_once()
            self.assertEqual([call.args[0] for call in send.call_args_list], ["POST", "GET"])
        self.assertEqual(json.loads((mac.root / send_hold.HOLD_FOLDER / f"{key}.json").read_bytes())["state"], "released")
        self.assertIn(fields["words"], str(list_records.load(staff.StaffId(fields["keeper"]), fields["id"])))

    def test_mac_stored_picture_answer(self) -> None:
        """A picture form of the Mac has two signatures. natedev applies it one time and refuses a wrong token one time."""
        from scripts.review_links.test_review_submissions import PNG

        directory = images.images_root(self.server.root)
        shot = self.root / "answer.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        picture = image_store.register_file(shot, directory, "Layout")
        mac = self.mac_server(self.root.parent / "mac")
        secret = images.console_token(mac.root)
        self.assertNotEqual(secret, images.console_token(self.server.root))
        fields = {"image": picture["id"], "token": images.request_token(secret, picture["id"]), "action": "feedback",
                  "feedback": "Use a & b = c.",
                  "owner_reference": images._owner_reference(secret, picture)}  # pyright: ignore[reportPrivateUsage]
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": f"http://127.0.0.1:{self.port}"}
        assert mac.forward is not None
        for token, status, saves in ((fields["token"], 200, 1), ("0" * 64, 400, 0)):
            with (self.subTest(status=status), redirect_stderr(StringIO()),
                  patch.object(images, "save_answer", return_value=images.ImageAnswerSent()) as save,
                  patch.object(mac.forward, "send", wraps=mac.forward.send) as send):
                key = mac.send_holds.hold(images.PAGE_PATH, headers, urlencode({**fields, "token": token}).encode(), 60)["hold"]
                self.assertTrue(mac.send_holds.send_now(key))
                self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{key}")[0], status)
                self.assertEqual((save.call_count, send.call_count), (saves, 1))
                if saves:
                    self.assertIn("Use a & b = c.", save.call_args.args)
                    self.assertEqual(save.call_args.args[-1]["id"], picture["id"])

    def test_mac_open_form_tokens(self) -> None:
        mac = self.mac_server(self.root.parent / "mac")
        path = studio_page.PAGE_PATH + "?" + list_page.DELIVERED_SEEN_QUERY
        body = json.dumps({"token": mac.new_item_token, "keys": []}).encode()
        stale = ("x" * serve.PAGE_TOKEN_LENGTH, "y" * serve.PAGE_TOKEN_LENGTH)
        current = (self.server.new_item_token, change_browser.browser_manifest(
            self.server.review_cache.root / change_page.CONSOLE_FOLDER)[0])
        with (patch.object(serve, "owner_tokens", side_effect=[stale, current]) as read,
              patch.object(list_page, "mark_delivered_seen") as mark):
            self.assertEqual(self.held_http("POST", path, body)[0], 200)
            mark.assert_called_once_with(self.server.root, frozenset())
            self.assertEqual(read.call_count, 2)
            self.assertEqual(self.held_http("POST", path, b'{"token":"wrong","keys":[]}')[0], 403)
            preview = review_page.NEW_ITEM_PATH + "?capture_key=missing"
            self.assertEqual(self.held_http("GET", preview, headers={"X-Review-Token": mac.new_item_token})[0], 404)
            self.assertEqual(self.held_http("GET", preview, headers={"X-Review-Token": "wrong"})[0], 403)
            self.assertEqual(read.call_count, 2)
            mark.assert_called_once()

    def test_mac_owner_unavailable(self) -> None:
        mac = self.mac_server(self.root.parent / "mac")
        send = Mock()
        receive = Mock(side_effect=ConnectionResetError("Lost answer"))
        # natedev can have the press. The page then sees a lost answer and reads the result again.
        with patch("http.client.HTTPConnection", return_value=Mock(endheaders=send, getresponse=receive)):
            for method, path in (("POST", new_item_dialog.NEW_ITEM_PATH), ("GET", f"{send_hold.HOLD_PATH}/{send_hold.new_hold_id()}")):
                with self.subTest(method=method), self.assertRaises(RemoteDisconnected):
                    _ = self.held_http(method, path, b'{"words":"Keep me"}' if method == "POST" else None)
            self.assertEqual((send.call_count, receive.call_count), (2, 2))
        send.reset_mock()
        connect = Mock(side_effect=ConnectionRefusedError("No connection"))
        with (patch("http.client.HTTPConnection", return_value=Mock(connect=connect, endheaders=send)),
              patch.object(serve.ReviewLinksHandler, "json_response", autospec=True,
                           side_effect=serve.ReviewLinksHandler.json_response) as reply):
            status, _, fields = self.held_http("POST", new_item_dialog.NEW_ITEM_PATH, b'{"words":"Keep me"}')
        # The page names the cause of a failed save from this reply.
        self.assertEqual(cast(Mapping[str, object], reply.call_args.kwargs).get("fault"), save_fault.SaveFault.NO_ANSWER)
        self.assertEqual((status, fields["error"]), (503, "The Mac cannot connect to natedev. Nothing was sent. "
                                                          + "Your words stay on this page."))
        send.assert_not_called()
        self.assertFalse(list(mac.root.rglob("Q*.md")))

    def test_direct_post_keeps_a_temporary_failure_and_finishes_once(self) -> None:
        self.server.verified_tailscale_address = self.server.bound_address
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=1\n")
        form = "application/x-www-form-urlencoded"
        for identified in (False, True):
            for path, media, body in (
                (images.PAGE_PATH, form, b"image=bad&action=delete"),
                (review_page.NEW_ITEM_PATH, "application/json", b"[]"),
                (kill_action.PATH, form, b"reference=bad"),
                (console_tune.PAGE_PATH, form, urlencode({"token": self.server.new_item_token, "bad": "field"}).encode()),
                (serve.QUEUE_MOVE_PATH, "application/json", b"[]"),
                (review_page.PAGE_PATH, form, b"bad=field"),
            ):
                headers = {"Content-Type": media}
                if identified:
                    headers[send_hold.REQUEST_HEADER] = send_hold.new_hold_id()
                with (self.subTest(path=path, identified=identified, refused=True),
                      patch.object(serve.ReviewLinksHandler, "queue_move_allowed", return_value=True),
                      patch.object(serve.ReviewLinksHandler, "build_kill_allowed", return_value=True)):
                    status, marker, reply = self.held_http("POST", path, body, headers=headers)
                    self.assertEqual(status, 400, reply)
                    self.assertNotEqual(marker, "held")
                    self.assertEqual(self.server.send_holds.active_bodies(path), ())
        for route in (self.check_picture_delete, self.check_tune_save,
                      self.check_kill, self.check_new_item_save, self.check_review_save):
            for identified in (False, True):
                for after in (False, True):
                    with self.subTest(route=route.__name__, identified=identified, after=after):
                        route(identified, after)

    def test_the_server_does_not_store_or_repeat_a_queue_move(self) -> None:
        from scripts.build_queue import admission_client, admission_protocol as wire

        self.server.verified_tailscale_address = self.server.bound_address
        path, origin = serve.QUEUE_MOVE_PATH, f"http://{self.server.bound_address}:{self.port}"
        request = wire.QueueMoveRequest("1" * 32, "2" * 32, "3" * 32, wire.QueueDrop("4" * 32, "before"))
        fields = cast(dict[str, object], json.loads(wire.encode_record(request)))
        del fields["code_version"]
        body = json.dumps({**fields, "token": self.server.new_item_token}).encode()

        def restart() -> serve.StudioSendHolds:
            restarted = serve.StudioSendHolds(self.server.root / send_hold.HOLD_FOLDER,
                                              send_hold.replay_to(self.server.bound_address, self.port))
            _ = self.enterContext(patch.object(self.server, "send_holds", restarted))
            restarted.recover()
            return restarted

        with (patch.object(serve.ReviewLinksHandler, "queue_move_allowed", return_value=True),
              patch.object(admission_client, "move_queue", side_effect=OSError("The queue is busy.")) as move):
            for headers in ({}, {send_hold.REQUEST_HEADER: send_hold.new_hold_id()}):
                with self.subTest(headers=headers):
                    status, marker, reply = self.held_http("POST", path, body, headers=headers)
                    self.assertEqual(status, 503, reply)
                    self.assertNotEqual(marker, "held")
                    self.assertEqual(self.server.send_holds.active_bodies(path), ())
            self.assertEqual(move.call_count, 2)
            self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
            self.assertEqual(restart().active_bodies(path), ())
            # A stop of an older server during a move leaves it stored. A restart refuses it.
            self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
            key = self.server.send_holds.hold(path, {"Origin": origin, "Content-Type": "application/json"}, body, 0,
                                              immediate=True)["hold"]
            stored = self.server.root / send_hold.HOLD_FOLDER / f"{key}.json"
            _ = stored.write_text(json.dumps({**cast(dict[str, object], json.loads(stored.read_text())), "state": "applying"}))
            restarted = restart()
            result = restarted.result(key, wait=TEST_HANG_GUARD_SECS)
            assert isinstance(result, send_hold.HeldResponse), result
            self.assertEqual(result.status, 409, result.body)
            self.assertTrue(restarted.stop_when_idle(TEST_HANG_GUARD_SECS))
            # No open save remains, so no alert goes out.
            self.assertEqual(restarted.open_saves(), {})
            self.assertEqual(move.call_count, 2)

    def test_direct_form_without_a_valid_token_is_not_stored(self) -> None:
        self.server.verified_tailscale_address = self.server.bound_address
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        kill = {"reference": "a" * 64, "handle": "b" * 64, "words": "", "kill_number": "1"}
        for path, form in ((console_tune.PAGE_PATH, {"page": "aws", "key": "limit", "value": "1.50"}),
                           (for_you_page.CLEAR_PATH, {"card": "card"}), (kill_action.PATH, kill)):
            for token in ("", "wrong", self.server.new_item_token):
                with (self.subTest(path=path, token=token),
                      patch.object(serve.ReviewLinksHandler, "build_kill_allowed", return_value=True),
                      patch.object(self.server.send_holds, "direct", side_effect=OSError("The disk is busy.")) as store):
                    status, _, reply = self.held_http("POST", path, urlencode({**form, "token": token}).encode(), headers=headers)
                    valid = token == self.server.new_item_token
                    self.assertEqual((status, store.call_count), (503, 1) if valid else (403, 0), reply)

    def check_direct_reply(self, path: str, body: bytes, identified: bool, after: bool,
                           owner: object, name: str, action: Callable[..., object]) -> None:
        handler = serve.ReviewLinksHandler
        respond = handler.json_response
        completed: list[object] = []
        failed = False

        def apply(*args: object, **options: object) -> object:
            nonlocal failed
            if not after and not failed:
                failed = True
                if path == console_tune.PAGE_PATH:
                    return console_tune.SaveFailed("The disk is busy.")
                if path in serve.CARD_SAVE_PATHS:
                    raise conf.Unusable("Review cannot read the settings.")
                raise OSError("The disk is busy.")
            result = action(*args, **options)
            completed.append(result)
            return result

        def reply(post: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object], *,
                  hold: send_hold.HoldHeader | None = None,
                  hold_outcome: Literal["undone", "missing"] | None = None) -> None:
            nonlocal failed
            if after and not failed and post.path == path and status == 200:
                failed = True
                respond(post, 503, {"reason": "The reply failed."})
            else:
                respond(post, status, fields, hold=hold, hold_outcome=hold_outcome)

        key = send_hold.new_hold_id()
        headers = {"Content-Type": "application/json" if body.startswith(b"{") else "application/x-www-form-urlencoded"}
        if identified:
            headers[send_hold.REQUEST_HEADER] = key
        if path in serve.CARD_SAVE_PATHS:
            headers[review_page.SAVE_ATTEMPT_HEADER] = uuid4().hex
        with (patch.object(send_hold, "result_wait", return_value=0),
              patch.object(owner, name, apply), patch.object(handler, "json_response", reply)):
            status, marker, fields = self.held_http("POST", path, body, headers=headers)
            if path in serve.CARD_SAVE_PATHS:
                self.assertEqual(status, 503, fields)
                self.assertNotEqual(marker, "held")
                if not identified:
                    self.assertEqual(len(completed), int(after))
                    return
            else:
                self.assertEqual((status, marker), (202, "held"), fields)
                key = cast(str, fields["hold"])
            result = self.server.send_holds.result(key, wait=TEST_HANG_GUARD_SECS)
            assert isinstance(result, send_hold.HeldResponse), result
            self.assertEqual(result.status, 200, result.body)
            self.assertEqual(len(completed), 1)
            self.assertEqual(self.server.send_holds.active_bodies(path), ())

    def check_picture_delete(self, identified: bool, after: bool) -> None:
        from scripts.review_links.test_images import PNG

        shot = self.root.parent / "picture.png"
        _ = shot.write_bytes(PNG)
        directory = images.images_root(self.root)
        identity = image_store.register_file(shot, directory, "Picture", "owner", "Test")["id"]
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode(dict(image=identity, token=token, action="delete")).encode()
        self.check_direct_reply(images.PAGE_PATH, body, identified, after, images, "delete", images.delete)
        self.assertTrue(image_store.is_removed(directory / identity))

    def check_tune_save(self, identified: bool, after: bool) -> None:
        document, key = "console_tune_test", "faster_box_max_cost_ratio"
        setting = console_tune.TunableSetting(document, "AWS", Decimal("1.00"), Decimal("3.00"), Decimal("0.05"))
        config = conf.path(document)
        _ = config.write_text(f"{key}=1.00\n")

        def publish(file: str, field: str, value: str, *, why: str, user_words: str) -> console_tune.Saved:
            del why, user_words
            _ = conf.path(file).write_text(f"{field}={value}\n")
            return console_tune.Saved()

        body = urlencode(dict(page="aws", key=key, value="1.50", token=self.server.new_item_token)).encode()
        with patch.dict(console_tune.SETTINGS, {("aws", key): setting}):
            self.check_direct_reply(console_tune.PAGE_PATH, body, identified, after, console_tune, "publish_setting", publish)
        self.assertEqual(conf.read(document).text(key), "1.50")

    def check_kill(self, identified: bool, after: bool) -> None:
        run = kill_action.OutsideKillCandidate(17, str(123 + 2 * identified + after), "check")
        target = kill_action.OutsideKillTarget(run, kill_action.OutsideCommandTree(), staff.StaffId("fixture"),
                                              "fixture, worker", "fixture", "worker")
        actions = kill_action.KillActions(self.root, lambda reads: {run.reference: target})
        with (patch.object(serve.ReviewLinksHandler, "build_kill_allowed", return_value=True),
              patch.object(self.server, "kill_actions", actions),
              patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "live_gate_targets", return_value={}),
              patch.object(kill_action, "stop_outside_tree", return_value=kill_action.OutsideTreeEmpty()) as stop,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.QUEUED)):
            offers, _ = actions.options(15)
            offer = offers[run.reference]
            body = urlencode(dict(token=self.server.new_item_token, reference=run.reference, handle=offer["handle"],
                                  words="Use the next slot.", kill_number=offer["kill_number"])).encode()
            self.check_direct_reply(kill_action.PATH, body, identified, after, actions, "stop", actions.stop)
            stop.assert_called_once()
            self.assertNotIsInstance(actions.receipt(run.reference, offer["kill_number"]), kill_action.NoStopRoute)

    def check_new_item_save(self, identified: bool, after: bool) -> None:
        from scripts.production import investigation

        case, owner, body = self.held_new_item()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=1\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, "review_cache", cache), patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            self.check_direct_reply(review_page.NEW_ITEM_PATH, body, identified, after,
                                    cache, "create_submission", cache.create_submission)
            self.finish_new_item_posts()
            self.assertEqual(len(investigation.records(owner.id)), 1)
            sent.assert_called_once()

    def check_review_save(self, identified: bool, after: bool) -> None:
        case = self.review_fixture(changes=1)
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=1\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        attempts = serve.ReviewSaveAttempts(case.root / serve.REVIEW_SAVE_ATTEMPTS_FOLDER)
        with (patch.object(self.server, "review_cache", cache), patch.object(self.server, "review_attempts", attempts),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            body = case.card_body(cache.get(), "page-owner/C1", "question", "Which layout?").encode()
            self.check_direct_reply(review_page.PAGE_PATH, body, identified, after, cache, "save", cache.save)
            self.assertTrue(self.review_posts.wait_until_none_run())
            self.assertEqual(sent.call_count, int(identified or after))

    def test_old_review_reads_after_the_question_move(self) -> None:
        from scripts.production import family_move, update_registration

        case, key, row = self.filed_studio_team_question()
        record = update_registration.read_question_record(case.question_path(key))
        update_registration.write_question_record(replace(record, item={**record.item, "review_id": "Q1"}))
        plan = family_move.make_plan(list_settings.Family.QUESTIONS)
        for record in family_move.missing_words(plan).values():
            record.save()
        list_settings.write_routes(list_records.folder(row.keeper), {list_settings.Family.QUESTIONS: list_settings.Route.MOVED})
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        _ = self.enterContext(patch.object(self.server, "review_cache", cache))
        snapshot = cache.get()
        target = studio_page.PAGE_PATH + page_frame.list_item_fragment(row.keeper, row.item.number)
        self.assertEqual(change_page.questions_url(), studio_page.PAGE_PATH + "#type=question")
        self.assertEqual(change_page.page_url(), "/console/changes.html")
        for link in (old_review_place(key), review_page.PAGE_PATH + "?" + urlencode({"item": key}),
                     review_page.PAGE_PATH + "?" + urlencode({"jump": key})):
            with self.subTest(link=link):
                reply = self.request(link + "&_review_fragment=1",
                                     headers={"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"})
                self.assertEqual((reply.status, reply.headers.get("location")), (303, target))
        for field in ("index", "version"):
            with self.subTest(field=field):
                reply = self.request(review_page.PAGE_PATH + "?" + field + "=1")
                self.assertEqual(reply.status, 200)
                self.assertEqual(json.loads(reply.body)["version"], snapshot.version)
        filed = self.request(review_page.PAGE_PATH + "?" + urlencode({"filed": key}))
        self.assertEqual(json.loads(filed.body), {"url": target})
        inline = urlencode({"body": key, "item": row.key})
        old = self.request(review_page.PAGE_PATH + "?" + inline + "&view=studio-inline")
        current = self.request(list_page.STUDIO_CARD_PATH + "?" + inline)
        self.assertEqual((old.status, current.status), (200, 200))
        self.assertIn(b"Both layouts fit the list.", old.body)
        self.assertEqual(old.body, current.body)

    def test_old_change_links_distinguish_full_keys_and_ambiguous_numbers(self) -> None:
        _, _, row = self.filed_studio_team_question(changes=2)
        records = self.server.review_cache.get().records
        cards = records.cards if isinstance(records, review_page.ReviewCardRecords) else records
        first, second = sorted((item for item in cards.values() if item.id.endswith(("/C1", "/C2"))),
                               key=lambda item: item.id)
        other = replace(second, key="other/C1", id="other/C1", owner=row.keeper)
        cards[other.key] = other
        list_settings.write_routes(list_records.folder(row.keeper), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        headers = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
        self.assertEqual(change_page.page_url(), studio_page.PAGE_PATH)
        self.assertEqual(change_page.questions_url(), "/console/changes.html?type=questions")
        for address in (
            "/console/review.html?item=page-owner/C1&item-kind=id",
            "/console/review.html#jump=" + first.key,
            "/console/review.html?item=page-owner/C1&key=page-owner/C1&key=other/C1#show=all",
        ):
            with self.subTest(address=address):
                match, = list_page.item_url_matches(address)
                self.assertEqual(list_page.studio_review_href(match), address)
        bookmark = "/console/review.html?item=C1"
        fragment = self.request(bookmark, headers=headers)
        self.assertEqual(fragment.status, 200)
        self.assertIn(b"location.replace", fragment.body)
        scoped, = list_page.item_url_matches(bookmark + "#showrunner=page-owner")
        self.assertEqual(list_page.studio_review_href(scoped), scoped.text)
        selected = self.request(bookmark + "&" + urlencode({"_review_fragment": "showrunner=page-owner"}), headers=headers)
        self.assertEqual((selected.status, selected.headers.get("location")), (303, review_actions.studio_card_url(first.key)))
        link = review_page.PAGE_PATH + "?" + urlencode({"jump": first.key})
        reply = self.request(link + "&_review_fragment=1", headers=headers)
        self.assertEqual((reply.status, reply.headers.get("location")), (303, review_actions.studio_card_url(first.key)))
        card = self.request(review_actions.studio_card_url(first.key))
        self.assertEqual(card.status, 200)
        self.assertIn(first.title.encode(), card.body)
        for number, reason in (("C1", b"More than one record"), ("C999", b"could not find")):
            with self.subTest(number=number):
                reply = self.request("/console/changes.html?row=" + number + "&_review_fragment=1", headers=headers)
                self.assertEqual(reply.status, 404)
                self.assertIn(reason, reply.body)
                self.assertIn(studio_page.PAGE_PATH.encode(), reply.body)

    def test_disks_publishes_and_refreshes_capacity_without_a_size_report(self) -> None:
        from scripts.buildlog import filesystem
        from scripts.disks import capacity, measure

        drive = str(self.root)
        published = self.root / "disks"
        _ = write_config_fixture(conf.path("disks"),
                                 f"output_folder={published}\ndrives={drive}\ndrives.natedev={drive}\n" +
                                 f"tonnage_file.natedev={self.root / 'missing.json'}\ncache_seconds=600\n")
        path = published / capacity.DATA_FILE
        device = self.root.stat().st_dev
        with (patch.object(conf, "local_host_key_name", return_value="mac"),
              patch.object(measure.ReportSamples, "read") as samples,
              patch.object(measure.ReportSamples, "last_complete") as cached,
              patch.object(capacity, "drive_floors", return_value={device: 10}),
              patch.object(filesystem, "filesystem_usage", side_effect=[
                  filesystem.FilesystemUsage(used=50, free=40, total=100),
                  filesystem.FilesystemUsage(used=60, free=30, total=100),
              ]) as usage):
            status, _, reply = self.head("/disks/sizes.json")
            self.assertEqual(status, 404)
            answer = cast(dict[str, object], json.loads(reply))
            self.assertEqual(answer["size_report_state"], "no_setting")
            self.assertIsNone(answer["last_report"])
            samples.assert_not_called()
            cached.assert_not_called()
            status, headers, body = self.head("/disks/disks.json")
            self.assertEqual((status, headers["cache-control"]), (200, "no-store"))
            self.assertEqual(body, path.read_bytes())
            self.assertEqual(json.loads(body)["drives"],
                             [{"mount": drive, "total": 100, "used": 50, "free": 40, "floor": 10}])
            self.assertEqual(self.head("/disks/disks.json")[2], body)
            usage.assert_called_once_with(drive)
            os.utime(path, (1, 1))
            status, _, body = self.head("/disks/disks.json")
            self.assertEqual(status, 200)
            self.assertEqual(body, path.read_bytes())
            self.assertEqual(json.loads(body)["drives"],
                             [{"mount": drive, "total": 100, "used": 60, "free": 30, "floor": 10}])
            self.assertEqual(usage.call_count, 2)
            self.assertEqual(self.head("/other/disks.json")[0], 404)

    def test_the_disks_measure_uses_the_configured_report_and_force(self) -> None:
        from scripts.disks import measure
        from scripts.disks.test_measure import FIXTURES

        path = self.root.parent / "tonnage.json"
        _ = shutil.copyfile(FIXTURES / "ready.json", path)
        _ = write_config_fixture(conf.path("disks"),
                                 f"output_folder={self.root / 'disks'}\ntonnage_file={path}\ncache_seconds=600\n")
        report = measure.read_report(path)
        fresh: measure.RewalkRequest = {"updated_at": report["updated_at"], "roots": [], "failures": []}
        report["publication_ns"] = str(path.stat().st_mtime_ns)
        requested: measure.RewalkRequest = {"updated_at": report["updated_at"], "roots": [
            {"path": "/build", "state": "ready", "walked_at": report["roots"][0]["walked_at"], "error": None,
             "attempt_id": 1},
        ], "failures": []}
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch("scripts.review_links.serve.time.time", return_value=report["updated_at"] + 60) as clock,
              patch.object(measure, "rewalk", return_value=requested) as start):
            status, body = self.post("/disks/measure", "")
            self.assertEqual((status, json.loads(body)), (200, fresh))
            self.assertNotEqual(self.post("/other/measure", "")[0], 200)
            start.assert_not_called()
            status, body = self.post("/disks/measure", "force=1")
            self.assertEqual((status, json.loads(body)), (200, requested))
            start.assert_called_once_with(report, conf.read("disks").whole("measure.timeout_seconds"))
            clock.return_value = report["updated_at"] + 600
            self.assertEqual(self.post("/disks/measure", "")[0], 200)
            self.assertEqual(start.call_count, 2)

    def test_the_disks_sizes_returns_the_report_when_sessions_are_unavailable(self) -> None:
        from scripts.disks import measure, sessions
        from scripts.disks.test_measure import FIXTURES

        path = self.root.parent / "tonnage.json"
        _ = write_config_fixture(conf.path("disks"), f"output_folder={self.root / 'disks'}\ntonnage_file={path}\n")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(disks_page, "session_name_registry", return_value={}),
              patch.object(session_folder, "session_root", return_value=self.root) as session_root,
              patch.object(sessions, "session_report", side_effect=OSError("The sessions are unavailable."))):
            with (patch.object(report_health, "STATE_ROOT", self.root),
                  patch.object(report_health, "run", return_value=subprocess.CompletedProcess([], 0, b"loaded"))):
                self.assertEqual(self.head("/disks/sizes.json")[0], 404)
            _ = path.write_text('{"version": 1}')
            self.assertEqual(self.head("/disks/sizes.json")[0], 503)
            report = measure.read_report(FIXTURES / "additive-fields.json")
            report["updated_at"] = int(time.time())
            _ = path.write_text(json.dumps(report))
            for root in (self.root, None):
                session_root.return_value = root
                status, headers, response = self.head("/disks/sizes.json")
                content = cast(dict[str, object], json.loads(response))
                self.assertEqual((status, headers["cache-control"]), (200, "no-store"))
                self.assertEqual(content.pop("sessions"), None)
                self.assertEqual(content.pop("staff_names"), {})
                self.assertEqual(content.pop("publication_ns"), str(path.stat().st_mtime_ns))
                self.assertIsInstance(content.pop("render_seconds"), float)
                self.assertEqual(content, report)
            self.assertEqual(self.head("/other/sizes.json")[0], 404)

    def test_the_disks_keep_complete_samples_after_the_server_restarts_during_a_walk(self) -> None:
        from scripts.disks import measure
        from scripts.disks.test_measure import FIXTURES

        path = self.root.parent / "tonnage.json"
        _ = write_config_fixture(conf.path("disks"), f"output_folder={self.root / 'disks'}\ntonnage_file={path}\n")
        _ = shutil.copyfile(FIXTURES / "ready.json", path)
        ready = measure.read_report(path)["roots"][0]["folders"]
        self.assertEqual(self.head("/disks/sizes.json")[0], 200)
        _ = shutil.copyfile(FIXTURES / "rewalk.json", path)
        with (patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(change_page, "recover_pending"),
              patch.object(list_page, "recover_pending"),
              started_review_server(("127.0.0.1", 0), self.root) as restarted):
            worker = threading.Thread(target=restarted.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            worker.start()
            try:
                with patch.object(self, "port", restarted.server_port):
                    status, _, body = self.head("/disks/sizes.json")
            finally:
                restarted.shutdown()
                worker.join(TEST_HANG_GUARD_SECS)
        self.assertEqual(status, 200)
        report = cast(measure.SizeReport, json.loads(body))
        root = report["roots"][0]
        self.assertEqual(root["state"], "walking")
        self.assertEqual(root["folders"], ready)
        self.assertEqual(self.head(f"/{measure.COMPLETE_SAMPLES_FILE}")[0], 404)

    def test_disks_sizes_reports_a_fault_and_returns_the_last_complete_sizes(self) -> None:
        from scripts.alerts import active, registry
        from scripts.disks import measure
        from scripts.disks.test_measure import FIXTURES

        path = self.root.parent / "tonnage.json"
        _ = write_config_fixture(conf.path("disks"),
                                 f"output_folder={self.root / 'disks'}\ntonnage_file={path}\n")
        report = measure.read_report(FIXTURES / "ready.json")
        _ = path.write_text(json.dumps(report))
        url = "/disks/sizes.json"
        self.assertEqual(self.head(url)[0], 200)
        path.unlink()
        with (patch.object(report_health, "STATE_ROOT", self.root),
              patch.object(report_health, "run", side_effect=[
                  subprocess.CompletedProcess([], 0, b"not-found\n"),
                  subprocess.CompletedProcess([], 0, b"loaded\n"),
              ])):
            status, _, body = self.head(url)
            self.assertEqual(status, 404)
            reply = cast(dict[str, object], json.loads(body))
            self.assertEqual(reply["size_report_state"], "not_on_yet")
            saved = cast(measure.SizeReport, reply["last_report"])
            self.assertEqual(saved["roots"][0]["folders"], report["roots"][0]["folders"])
            status, _, body = self.head(url)
        self.assertEqual(status, 404)
        reply = cast(dict[str, object], json.loads(body))
        self.assertEqual(reply["size_report_state"], "fault")
        saved = cast(measure.SizeReport, reply["last_report"])
        self.assertEqual(saved["roots"][0]["folders"], report["roots"][0]["folders"])
        self.assertIn(registry.DISKS_REPORT_ALERT, active.active())
        report["updated_at"] = int(time.time())
        _ = path.write_text(json.dumps(report))
        self.assertEqual(self.head(url)[0], 200)
        self.assertNotIn(registry.DISKS_REPORT_ALERT, active.active())

    def test_the_disks_refresh_returns_the_role_color_for_a_new_session_folder(self) -> None:
        from scripts.disks import measure, sessions
        from scripts.disks.test_measure import FIXTURES

        root = self.root.parent / "sessions"
        root.mkdir()
        path = self.root.parent / "tonnage.json"
        _ = shutil.copyfile(FIXTURES / "ready.json", path)
        _ = write_config_fixture(conf.path("disks"), f"output_folder={self.root / 'disks'}\ntonnage_file={path}\n")
        report = measure.read_report(path)
        report["publication_ns"] = str(path.stat().st_mtime_ns)
        folders: sessions.SessionReport = {"root": str(root), "sessions": []}
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {session_folder.ROOT_ENV: str(root)})))
        session_report = self.enterContext(patch.object(sessions, "session_report", return_value=folders))
        scan = self.enterContext(patch.object(session_folder, "session_folders", wraps=session_folder.session_folders))
        snapshot = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())))
        status, _, body = self.head("/disks/sizes.json")
        initial = cast(dict[str, object], json.loads(body))
        self.assertEqual((status, initial["sessions"], initial["staff_names"]), (200, folders, {}))

        name = "report-impl-2"
        member = staff.StaffRow(staff.StaffId("worker-id"), "worker", "impl", staff.StaffRoot(),
                                current_session=staff.StaffId("worker-session"))
        path = root / name
        path.mkdir()
        session_folder.write_record(path, {"owner": member.id, "session_id": member.current_session})
        snapshot.return_value = staff.StaffSnapshot((member,))
        folders["sessions"].append({"name": name, "size": None, "measured_at": None, "state": "running", "held": []})

        scan.reset_mock()
        status, _, body = self.head("/disks/sizes.json")
        answer = cast(dict[str, object], json.loads(body))
        self.assertEqual((status, answer["sessions"]), (200, folders))
        self.assertEqual(scan.call_count, 1)
        session_report.assert_called_with(root, [(path, {"owner": member.id, "session_id": member.current_session})], report)
        names = cast(dict[str, str], answer["staff_names"])
        span = ElementTree.fromstring(names[name])
        self.assertEqual((span.tag, span.text, span.get("data-color-text"), span.get("style")),
                         ("span", name, "role.worker", "color:#ff0404"))

        with patch.object(disks_page, "session_name_registry", side_effect=OSError("The staff names are unavailable.")):
            status, _, body = self.head("/disks/sizes.json")
        answer = cast(dict[str, object], json.loads(body))
        self.assertEqual((status, answer["sessions"], answer["staff_names"]), (200, folders, None))

    def test_missing_proposal_card_opens_the_linked_list_item(self) -> None:
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "Old proposal", owner=keeper.id, source="nate", changes={})
        _ = the_list.close(keeper.id, item.id, "Closed and stored", source="nate")
        key = f"proposal/{self.root}/issues/old proposal.md"
        _ = the_list.link(keeper.id, item.id, [key], source="morty")
        destination = studio_page.PAGE_PATH + page_frame.list_item_fragment(keeper.id, item.number) + "&reveal=1"
        card = review_page.card_url(key)
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            for headers in (dict[str, str](), {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}):
                reply = self.request(card, headers=headers)
                self.assertEqual((reply.status, reply.headers.get("location")), (303, destination))
            plain = self.request(card, headers={"Accept": "text/html"})
            self.assertEqual(plain.status, 200)
            self.assertIn(f'data-saved-link="{html.escape(destination)}"'.encode(), plain.body)
            self.assertEqual(self.request(card, headers={"Sec-Fetch-Dest": "iframe"}).status, 404)
            self.assertEqual(self.request(review_page.card_url(key + ".missing")).status, 404)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Needs me browser test.")
    def test_clear_records_each_command_and_rebuild_from_needs_me_once(self) -> None:
        from scripts.for_you.action import ActionStore, action_id
        from scripts.rebuild import need
        from scripts.review_links import for_you, for_you_page, save_receipts

        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        store = ActionStore()
        action = store.add(title="Check the release", command="./check-release", machine="natedev", cwd="/work/release",
                           requested_by="release", reason="Check the release before publication.", waits="Release",
                           concerns="tools", dedupe_key="release-check")
        need.add_need("mac", "a" * 40, "Install the new tools.", "tools", "release")
        writes: list[Path] = []
        write = atomic_file.write_text_atomic

        def record_write(path: Path, text: str, *, new_file_mode: int | None = None,
                         before_replace: Callable[[], None] | None = None) -> None:
            write(path, text, new_file_mode=new_file_mode, before_replace=before_replace)
            writes.append(path)

        _ = self.enterContext(patch.object(atomic_file, "write_text_atomic", record_write))
        evaluate = self.open_for_you_browser()
        for row, count, detail in ((for_you.action_row(action, "release"), 1, "Asked at"),
                                   (next(row for row in for_you.read().open_rows if row.kind == "rebuild"),
                                    0, "Rebuild details")):
            with self.subTest(kind=row.kind):
                body = urlencode({"card": row.clear_id}).encode()
                path = for_you_page.CLEAR_PATH
                self.assertIsInstance(save_receipts.check(path, {}, body, ""), save_receipts.NotDone)
                evaluate(f"""
(async()=>{{
 const selector='[data-clear-id="{row.clear_id}"]';
 await until(()=>stops().querySelector(selector));
 const card=stops().querySelector(selector);
 check(card.innerText.includes('{detail}'),'The row shows the action details before Clear.');
 check(!card.innerText.includes('Completion'),'Only Then explains how the card closes.');
 const saved=[];
 const record=event=>{{
  if(event.key?.startsWith('console-save:') && event.oldValue===null && event.newValue){{
   const entry=JSON.parse(event.newValue);
   if(entry.path==='{path}') saved.push(new URLSearchParams(entry.body).get('card'));
  }}
 }};
 // The top page stores each save, so its frame receives the storage event.
 const view=page().defaultView;
 view.addEventListener('storage',record);
 try{{
  const clear=card.querySelector('[data-for-you-clear]');
  clear.click();
  clear.click();
  await until(()=>stops().querySelector('[data-for-you-cards][data-count="{count}"]'));
  await until(()=>saved.length);
  check(saved.length===1 && saved[0]===card.dataset.clearId,'Expected one stored Clear request. Got '+saved);
 }}finally{{view.removeEventListener('storage',record);}}
 check(!stops().querySelector(selector),'The fresh read removes the cleared card.');
}})();
""")
                self.assertEqual(save_receipts.check(path, {}, body, ""), save_receipts.Done({}))
                completed = (store.folder / f"{action_id(action.key)}.json" if row.kind == "action"
                             else for_you.rebuild_clear_path(row.clear_id))
                assert completed is not None
                self.assertEqual(writes.count(completed), 1)
        self.assertEqual(store.get(action.key).evidence, "Cleared in For you.")
        self.assertEqual(len(need.read_needs()), 1)
        self.assertEqual(for_you.read().open_rows, ())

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
              patch.object(console, "for_you_payload", return_value={"available": True, "count": 0})):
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
                    payload = cast(dict[str, object], json.loads(reply.body))
                    self.assertEqual({key: value for key, value in payload.items() if key != "alerts"}, {
                        "available": True, "count": 0,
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
              patch.object(next_moves, "set_first_next_move", return_value=entry) as save,
              patch.object(next_moves, "read_next_moves", return_value=(entry,)),
              patch.object(next_moves, "remove_next_move") as clear):
            status, content = self.post(accounts_page.PAGE_PATH, "group=producers&to=claude2&percent=1&measure=all-models")
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
            save.assert_called_once_with("producers", 1.0, "claude2", measure=next_moves.QuotaMeasure.ALL_MODELS)
            status, content = self.post(accounts_page.PAGE_PATH, "group=producers&clear=first")
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
            clear.assert_called_once_with("producers", next_moves.FIRST_GROUP_POSITION)
            with patch.object(next_moves, "read_next_moves", return_value=()):
                status, content = self.post(accounts_page.PAGE_PATH, "group=producers&clear=first")
            self.assertEqual((status, json.loads(content)), (400, {"reason": "The group has no next move."}))

    def test_accounts_http_saves_and_cancels_a_queued_profile(self) -> None:
        from scripts.accounts import accounts, next_moves, role_map
        from scripts.lib.test_models_registry import write_registry
        from scripts.review_links.test_accounts_page import status_row

        registry = self.root / "pilot.conf"
        _ = write_registry(registry, {"roles": {"unit": "claude:opus:high"}},
                           base_text=MODEL_CONFIG_FIXTURE)
        now = datetime.now(timezone.utc)
        reset = now + timedelta(days=1)
        prefix = f"i1716-{uuid4().hex[:12]}-5"
        parent = fixture_member("test_showrunner", name=prefix + "-parent")
        director = fixture_member("test_unit", name=prefix + "-director", parent=parent.id)
        _ = staff.set_home(director.id, staff.SessionHome(self.root / ".claude2"))
        reading = accounts.StatusReading((replace(status_row("claude1"), selected_roles=("units",), read_at=now),
                                         replace(status_row("codex2"), tool="codex", resets_at=reset, read_at=now)),
                                         (), (), timezone.utc, now, role_accounts={"units": {"claude": "claude1"}})
        routes = role_map.RoleMap(role_map.StoredGroupSelections(units="claude1"), "codex2",
                                  test=role_map.TestAccounts(claude="claude1", codex="codex2"))
        queue = self.root / "next_moves.json"
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(next_moves, "next_moves_file", return_value=queue),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(accounts, "validate_workers_move_target") as destination,
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("", ())),
              patch.object(accounts, "apply_move", side_effect=AssertionError("Scheduling started a move.")),
              patch.dict(os.environ, {"HOME": str(self.root), "MODELS_CONFIG_FILE": str(registry),
                                     moves.PROFILE_PILOT_REGISTRY_ENV: str(registry)})):
            scope = {"group": "units", "member": director.id}
            target = {"profile": "codex:sol:high", "account": "codex2"}
            wrong_reset = (reset + timedelta(hours=1)).isoformat()
            before = registry.read_bytes()
            immediate = self.accounts_move_preview(scope, target)
            self.assertEqual(self.accounts_move_post({**immediate, "when": {"reset": reset.isoformat()}})[0], 409)
            submit = self.accounts_move_preview(scope, target, scheduled=True)
            status, reply = self.accounts_move_post({**submit, "when": {"reset": wrong_reset}})
            self.assertEqual(status, 409, reply)
            status, reply = self.accounts_move_post({**submit,
                "when": {"source": "codex2", "percent": 5, "measure": "fable"}})
            self.assertEqual(status, 400, reply)
            self.assertIn("requires a Claude source", str(reply["reason"]))
            self.assertEqual(next_moves.read_profile_next_moves(), ())
            group_submit = self.accounts_move_preview({"role": "unit"}, target, scheduled=True)
            status, reply = self.accounts_move_post({**group_submit,
                "when": {"source": "claude2", "percent": 5, "measure": "fable"}})
            self.assertEqual(status, 409, reply)
            self.assertIn("source account", str(reply["reason"]))
            for trigger, scheduled_submit in (
                    ({"reset": reset.isoformat()}, submit),
                    ({"source": "claude1", "percent": 5, "measure": "fable"}, group_submit),
                    ({"source": "claude2", "percent": 5, "measure": "fable"},
                     self.accounts_move_preview(scope, target, scheduled=True))):
                with self.subTest(trigger=trigger):
                    request = {**scheduled_submit, "when": trigger}
                    self.assertEqual(self.accounts_move_post(request), (200, {"state": "scheduled"}))
                    self.assertEqual(self.accounts_move_post(request), (200, {"state": "scheduled"}))
                    self.assertEqual(self.accounts_move_post(scheduled_submit)[0], 409)
                    saved, = next_moves.read_profile_next_moves()
                    self.assertEqual(saved.trigger, next_moves.parse_profile_trigger(trigger))
                    self.assertEqual(saved.target, moves.ProfileMoveTarget("sol", "high", "codex2"))
                    listed = self.accounts_move_data(self.port)["queued_profiles"]
                    self.assertIsInstance(listed, list)
                    self.assertEqual(cast(list[dict[str, object]], listed)[0]["id"], saved.id)
                    self.assertEqual(self.accounts_move_post({"action": "cancel-profile-next", "request_id": saved.id}),
                                     (200, {"state": "saved"}))
                    self.assertEqual(next_moves.read_profile_next_moves(), ())
                    self.assertEqual(self.accounts_move_post(request)[0], 409)
            destination.assert_called_with("codex2")
            self.assertEqual(registry.read_bytes(), before)
            admitted = self.accounts_move_preview(scope, target, scheduled=True)
            self.assertEqual(self.accounts_move_post({**admitted, "when": {"reset": reset.isoformat()}}),
                             (200, {"state": "scheduled"}))
            saved, = next_moves.read_profile_next_moves()
            with moves.claim_profile_submission(saved.controller_request, "inputs", "preview-id", "{}",
                                                admission=next_moves.profile_queue_admission(saved)):
                pass
            self.assertEqual(next_moves.read_profile_next_moves(), (saved,))
            listed = cast(list[dict[str, object]], self.accounts_move_data(self.port)["queued_profiles"])
            self.assertTrue(listed[0]["started"])
            status, reply = self.accounts_move_post({"action": "cancel-profile-next", "request_id": saved.id})
            self.assertEqual(status, 400, reply)
            self.assertIn("started", str(reply["reason"]))

    def test_accounts_http_queues_a_role_move_outside_the_pilot_registry(self) -> None:
        from scripts.accounts import accounts, next_moves, role_map
        from scripts.lib.test_models_registry import write_registry
        from scripts.review_links.test_accounts_page import status_row

        registry = self.root / "models.conf"
        _ = write_registry(registry, {"roles": {"producer": "claude:fable:high"}}, base_text=MODEL_CONFIG_FIXTURE)
        now = datetime.now(timezone.utc)
        reading = accounts.StatusReading((replace(status_row("claude1"), selected_roles=("producers",), read_at=now),
                                         replace(status_row("claude2"), read_at=now)), (), (), timezone.utc, now,
                                        role_accounts={"producers": {"claude": "claude1", "codex": "codex1"}})
        current = moves.PreviewProfile(family="claude", model="fable", effort="high")
        wanted = moves.PreviewProfile(family="claude", model="opus", effort="high")

        def preview(scope: moves.ProfileMoveScope, target: moves.ProfileMoveTarget, request_id: str, *,
                    pilot: bool = False, scheduled: bool = False) -> moves.ModelPreview:
            self.assertEqual((scope, pilot, scheduled), (moves.ProfileMoveScope("producer"), True, True))
            return moves.ModelPreview(role="producer", key="producer", source="producer", account=target.account,
                                      requested_account=target.account, account_verified=True, eligible=True, reason="",
                                      actual_profile=current, profile=wanted, revision="1", request_id=request_id,
                                      preview_id="fixture-preview", members=[])

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(next_moves, "next_moves_file", return_value=self.root / "next_moves.json"),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts, "preview_move", side_effect=preview),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("", ())),
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), moves.PROFILE_PILOT_REGISTRY_ENV: ""})):
            target = {"profile": "claude:opus:high", "account": "claude2"}
            submit = self.accounts_move_preview({"role": "producer"}, target, scheduled=True)
            request = {**submit, "when": {"source": "claude1", "percent": 5, "measure": "all-models"}}
            self.assertEqual(self.accounts_move_post(request), (200, {"state": "scheduled"}))
            [saved] = next_moves.read_profile_next_moves()
            self.assertEqual((saved.registry, saved.scope, saved.target),
                             (registry.resolve(), moves.ProfileMoveScope("producer"),
                              moves.ProfileMoveTarget("opus", "high", "claude2")))
            [listed] = cast(list[dict[str, object]], self.accounts_move_data(self.port)["queued_profiles"])
            self.assertEqual((listed["id"], listed["role"]), (submit["request_id"], "producer"))
            self.assertEqual(self.accounts_move_post({"action": "cancel-profile-next", "request_id": saved.id}),
                             (200, {"state": "saved"}))
            self.assertEqual(next_moves.read_profile_next_moves(), ())
            status, reply = self.accounts_move_post({"action": "preview", "request_id": "timed-member",
                "scope": {"group": "producers", "member": "live-producer"}, "target": target})
            self.assertEqual((status, reply["state"]), (400, "refused"), reply)

    def test_accounts_http_preserves_pilot_data_when_the_queue_host_lacks_profile_read(self) -> None:
        from scripts.accounts import accounts, role_map
        from scripts.lib import machines
        from scripts.lib.test_models_registry import write_registry

        registry = self.root / "pilot.conf"
        _ = write_registry(registry, {"roles": {"unit": "claude:opus:high"}},
                           base_text=MODEL_CONFIG_FIXTURE)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "read_status", side_effect=AssertionError("the move data ran a live status read")),
              patch.object(accounts, "claude_status_labels", return_value=frozenset(("claude1", "notes"))),
              patch.object(accounts, "codex_status_labels", return_value=frozenset()),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("", ())),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(machines, "this_machine", return_value="registry-fixture"),
              patch.object(role_map, "ssh_role_map",
                           side_effect=role_map.RemoteCommandRefused("invalid choice: 'next-profile-read'")) as ssh,
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry),
                                     moves.PROFILE_PILOT_REGISTRY_ENV: str(registry)})):
            payload = self.accounts_move_data(self.port)
        ssh.assert_called_once_with(("next-profile-read",))
        self.assertNotIn("queued_profiles", payload)
        roles = cast(list[dict[str, object]], payload["roles"])
        unit = next(row for row in roles if row["role"] == "unit")
        self.assertTrue(unit["editable"])
        self.assertEqual(payload["accounts"], [{"label": "claude1", "family": "claude"}])
        self.assertIn("profiles", payload)
        self.assertIn("receipts", payload)

    def test_accounts_http_refuses_invalid_json_submissions(self) -> None:
        from scripts.lib.test_models_registry import write_registry

        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        origin = f"http://127.0.0.1:{self.port}"
        headers = {"Content-Type": "application/json"}
        fields = {"action": "submit", "request_id": "account-move-1", "preview_id": "preview-1",
                  "scope": {"profile_key": "reviewer.i1716-fixture"}, "target": {"remove_override": True}}
        body = json.dumps(fields)
        registry = Path(os.environ["MODELS_CONFIG_FILE"])
        _ = write_registry(registry, {"roles": {"design_reviewer.layout": "codex:astra:xhigh"}}, update=True)
        original = registry.read_bytes()
        with patch.object(console, "accounts_move") as move:
            for source, payload, expected in (
                ("", body, 403),
                ("https://example.com", body, 403),
                (origin, body + " " * 4096, 400),
                (origin, '{"scope":{},"scope":{}}', 400),
                (origin, json.dumps({**fields, "scope": {"profile_key": "reviewer.i1716-fixture%09"}}), 400),
                (origin, json.dumps({**fields, "request_id": "a" * 65}), 400),
                (origin, json.dumps({**fields, "request_id": "fixture_id"}), 400),
                (origin, json.dumps({**fields, "preview_id": "preview:1"}), 400),
            ):
                with self.subTest(source=source, payload=payload[:140]):
                    status, response = self.post(accounts_page.PAGE_PATH, payload, origin=source, headers=headers)
                    self.assertEqual(status, expected, response)
                    self.assertEqual(cast(dict[str, object], json.loads(response))["state"], "refused")
            move.assert_not_called()
        self.assertEqual(registry.read_bytes(), original)

    def test_accounts_http_reports_move_failures_as_json(self) -> None:
        from scripts.herdr.herdr_types import HerdrFailure

        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        fields = {"action": "preview", "request_id": "fixture-move",
                  "scope": {"profile_key": "reviewer.i1716-fixture"}, "target": {"remove_override": True}}
        for error, short in ((HerdrFailure("The fixture pane failed."), "The fixture pane failed."),
                             (RuntimeError("the fixture process failed"), "The fixture process failed.")):
            with self.subTest(error=error), patch.object(console, "accounts_move", side_effect=error):
                self.assertEqual(self.accounts_move_post(fields),
                                 (503, {"state": "unknown", "reason": str(error), "short_reason": short}))

    def test_accounts_http_serves_another_page_during_a_family_switch(self) -> None:
        from scripts.accounts import accounts, role_map
        from scripts.agents import restart, stop_resume

        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        parent = fixture_member("test_showrunner", name="i1716-fixture-production")
        director = fixture_member("test_unit", name="i1716-fixture-director", parent=parent.id)
        routes = role_map.RoleMap(role_map.StoredGroupSelections(units="claude1"), "codex2",
                                  test=role_map.TestAccounts(claude="claude1", codex="codex2"))
        entered, release = threading.Event(), threading.Event()
        switches = 0

        def switch(*args: object, **kwargs: object) -> stop_resume.ProfileSwitchPending:
            del args, kwargs
            nonlocal switches
            switches += 1
            entered.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return stop_resume.ProfileSwitchPending("The fixture destination has not started.")

        with (patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(restart, "prepare_profile_switch"),
              patch.object(stop_resume, "switch_profile", side_effect=switch),
              patch.dict(os.environ, {"HOME": str(self.root), "MODELS_CONFIG_TIER_ONLY": "1",
                                     "MODELS_LAUNCH_CONFIGURATION": "", "MODELS_CONFIG_PUBLISH": "0"})):
            submission = self.accounts_move_preview(
                {"group": "units", "member": director.id}, {"profile": "codex:astra:xhigh"})
            moving = {"scope": submission["scope"], "target": submission["target"], "request_id": submission["request_id"],
                      "state": "moving", "reason": ""}
            press = send_hold.new_hold_id()
            with patch.object(accounts, "preview_move", side_effect=AssertionError("Submit prepared a second preview.")):
                try:
                    self.assertEqual(self.accounts_move_start(submission, press=press), (200, moving))
                    self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                    # A second press for the row starts no second move.
                    self.assertEqual(self.accounts_move_start({**submission, "request_id": uuid4().hex}), (200, moving))
                    self.assertEqual(self.request("/console/").status, 200)
                    self.assertEqual(self.accounts_move_data(self.port)["moves"], [moving])
                finally:
                    release.set()
                run = self.server.profile_moves.find(str(submission["request_id"]))
                assert run is not None
                status, pending = run.reply.result(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual((status, pending["state"]), (200, "pending"), pending)
            # The browser repeats a press that lost its reply. The server does the move one time.
            waiting = {**moving, "state": "pending", "reason": "The fixture destination has not started."}
            self.assertEqual(self.accounts_move_start(submission, press=press), (200, waiting))
            self.assertEqual(switches, 1)
            self.assertEqual(self.accounts_move_data(self.port)["moves"], [waiting])

    def test_accounts_move_reports_a_fault_and_no_refusal(self) -> None:
        from scripts.herdr.herdr_types import HerdrFailure

        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        fields = {"action": "submit", "request_id": "fixture-move", "preview_id": "preview-1",
                  "scope": {"profile_key": "reviewer.i1716-fixture"}, "target": {"remove_override": True}}
        for error, status, reports in ((ValueError("The preview is stale."), 409, 0),
                                       (HerdrFailure("The fixture pane failed."), 503, 1)):
            with (self.subTest(error=error), patch.object(console, "accounts_move", side_effect=error),
                  patch.object(review_save_bug, "save_failed") as report):
                self.assertEqual(self.accounts_move_post(fields)[0], status)
                self.assertEqual(report.call_count, reports)
                [move] = self.server.profile_moves.entries()
                self.assertEqual((move["state"], move["reason"]), ("failed", str(error)))
        # The browser repeats the request after a 503, so a server that stops loses no press.
        with patch.object(self.server, "start_capture_worker", return_value=False):
            self.assertEqual(self.accounts_move_start(fields)[0], 503)
        saved: dict[str, object] = {"state": "saved", "members": [{"operation_id": "fixture", "state": "saved"}]}
        with (patch.object(console, "accounts_move", return_value=saved),
              patch.object(review_save_bug, "save_succeeded") as clear):
            self.assertEqual(self.accounts_move_post(fields), (200, saved))
            clear.assert_called_once_with(review_save_bug.SavePage.ACCOUNTS)

    def test_a_changed_row_drops_its_failed_move(self) -> None:
        runs = profile_move_runs.ProfileMoveRuns()

        def run_now(name: str, work: Callable[[], None]) -> bool:
            del name
            work()
            return True

        refused = profile_move_runs.MoveReply(409, {"state": "refused", "reason": "The preview is stale."})
        for scope, group in (({"group": "units", "member": "unit-1"}, "units"), ({"role": "unit"}, "units"),
                             ({"role": "worker"}, "workers"), ({"profile_key": "unit-1"}, "designer")):
            with self.subTest(scope=scope):
                row: dict[str, object] = {"id": "unit-1", "name": "fixture", "role": "unit", "group": group,
                                          "profile": "claude:opus:high", "account": "claude1", "override": False}
                _ = runs.start(scope, {"account": "claude2"}, group + json.dumps(scope), lambda: refused, run_now)
                [entry] = [entry for entry in runs.entries() if entry["scope"] == scope]
                # A live member of the role comes, changes and goes. The failure stays.
                live = {**row, "id": "live-1", "live": True}
                for others in ([], [live], [{**live, "account": "claude3"}], []):
                    self.assertEqual(runs.current([entry], [row, *others], [], []), [entry])
                self.assertEqual(runs.current([entry], [{**row, "account": "claude2"}], [], []), [])
                self.assertNotIn(scope, [entry["scope"] for entry in runs.entries()])
        roles: list[dict[str, object]] = [{"role": "unit", "group": "units", "profile": "claude:opus:high", "live": True}]
        for scope, group in (({"role": "unit"}, "units"), ({"role": "worker"}, "workers")):
            with self.subTest(installed=scope):
                inherits: dict[str, object] = {"id": "live-1", "role": "unit", "group": group, "live": True,
                                               "profile": "claude:opus:high", "account": "claude1", "override": False}
                named = {**inherits, "id": "live-2", "override": True}
                _ = runs.start(scope, {"account": "claude2"}, "installed" + group, lambda: refused, run_now)
                [entry] = [entry for entry in runs.entries() if entry["request_id"] == "installed" + group]
                for other in (named, {**named, "account": "claude3"}):
                    self.assertEqual(runs.current([entry], [inherits, other], roles, []), [entry])
                self.assertEqual(runs.current([entry], [{**inherits, "account": "claude2"}, named], roles, []), [])

    def test_a_pending_move_shows_its_reason_until_it_ends(self) -> None:
        runs = profile_move_runs.ProfileMoveRuns()

        def run_now(name: str, work: Callable[[], None]) -> bool:
            del name
            work()
            return True

        waits = profile_move_runs.MoveReply(200, {"state": "pending", "members": [
            {"name": "bob", "operation_id": "one", "state": "saved", "reason": ""},
            {"name": "morty", "operation_id": "two", "state": "pending", "reason": "The resume waits."}]})
        row: dict[str, object] = {"id": "live-1", "role": "producer", "group": "producers", "live": True,
                                  "profile": "claude:opus:high", "account": "claude1", "override": False}
        roles: list[dict[str, object]] = [{"role": "producer", "group": "producers", "live": True}]
        moved = {**row, "account": "claude2"}
        waits_alone = profile_move_runs.MoveReply(200, {"state": "pending", "members": [
            {"name": "morty", "operation_id": "two", "state": "pending", "reason": "The resume waits."}]})
        role, member = {"role": "producer"}, {"group": "producers", "member": "live-1"}
        for scope, reply, reason in ((role, waits, "morty: The resume waits."), (member, waits_alone, "The resume waits.")):
            _ = runs.start(scope, {"account": "claude2"}, json.dumps(scope), partial(profile_move_runs.MoveReply, *reply), run_now)
            [entry] = [entry for entry in runs.entries() if entry["scope"] == scope]
            self.assertEqual((entry["state"], entry["reason"]), ("pending", reason))
        of_role, of_member = runs.entries()
        self.assertEqual(runs.current([of_role], [row], roles, []), [of_role])
        self.assertEqual(runs.current([of_role], [moved], roles, []), [])
        # The session has its new account before the move has a result, so only the receipt can end the move.
        receipt: dict[str, object] = {"member_id": "live-1", "request_id": of_member["request_id"], "state": "pending",
                                      "desired_account": "claude2"}
        later: dict[str, object] = {"member_id": "live-1", "request_id": "later"}
        other: dict[str, object] = {"member_id": "live-2", "request_id": "other", "state": "proved"}
        for current in (row, moved):
            self.assertEqual(runs.current([of_member], [current], roles, [receipt, other]), [of_member])
        # A different move leaves no receipt. The row shows its value.
        for different in ({**row, "account": "claude3"}, {**moved, "profile": "claude:sonnet:high"}):
            with self.subTest(different=different):
                self.assertEqual(runs.current([of_member], [different], roles, [receipt]), [])
        # A retry has the same request ID. It starts from the values that the row has now.
        waits_again = profile_move_runs.MoveReply(200, {"state": "pending", "members": [
            {"name": "morty", "operation_id": "two", "state": "pending", "reason": "The pane is busy."}]})
        _ = runs.start(member, {"account": "claude2"}, str(of_member["request_id"]), lambda: waits_again, run_now)
        [again] = [entry for entry in runs.entries() if entry["scope"] == member]
        self.assertEqual((again["request_id"], again["reason"]), (of_member["request_id"], "The pane is busy."))
        for current in ({**row, "account": "claude3"}, moved):
            self.assertEqual(runs.current([again], [current], roles, [receipt]), [again])
        # The row of a move has the profile of the target. A removal gives the row the role default.
        for name, target in (("alias", {"account": "claude2", "profile": "claude:sonnet:high"}),
                             ("removal", {"remove_override": True})):
            with self.subTest(target=name):
                _ = runs.start(member, target, name, partial(profile_move_runs.MoveReply, *waits_alone), run_now)
                [entry] = [entry for entry in runs.entries() if entry["request_id"] == name]
                own = {**receipt, "request_id": name}
                for current in (row, {**moved, "profile": "claude:sonnet:high"}):
                    self.assertEqual(runs.current([entry], [current], roles, [own]), [entry])
                self.assertEqual(runs.current([entry], [{**row, "account": "claude3"}], roles, [own]), [])
        for receipts in ([{**receipt, "state": "proved"}], [{**receipt, "state": "saved"}], [{**receipt, "state": "failed"}],
                         [receipt, {**later, "state": "proved"}], [receipt, {**later, "state": "pending"}], []):
            with self.subTest(receipts=receipts):
                self.assertEqual(runs.current([of_member], [moved], roles, receipts), [])

    def test_a_row_shows_a_short_reason_and_keeps_the_full_reason(self) -> None:
        from scripts.accounts import accounts

        session = str(uuid4())
        command = f"agents move {session} claude2 --request-id {uuid4()}"
        waits = moves.MoveWaitingForRow(session, "another operation holds this row (pid 4711: agents move)", command)
        full, short = accounts.move_result_line(waits), "Another operation uses this session now."
        self.assertIn(session, full)
        self.assertTrue(full.endswith(f"Run again: {command}"), full)
        profile = moves.PreviewProfile(family="claude", model="opus", effort="high")
        member = moves.ProfileMemberResult(member="morty", owner="live-1", account="claude2", actual_profile=profile,
                                           profile=profile, eligible=True, reason=full, short_reason=short, revision="one",
                                           operation_id="two", status="pending")
        report = cast(moves.ModelPreview, cast(object, {
            "preview_id": "preview", "source": "fixture", "revision": "one", "request_id": "request", "reason": full,
            "status": "pending", "operation_id": "two"}))
        long = f"The pane {'/a/long/path/of/a/fixture ' * 8}did not start."
        cases: tuple[tuple[str, list[moves.ProfileMemberResult], str, str | None], ...] = (
                ("one", [member], full, short),
                ("role", [member, {**member, "member": "bob", "owner": "live-2"}], f"morty: {full}; bob: {full}", "2 sessions wait."),
                ("periods", [{**member, "reason": "One waits."}, {**member, "member": "bob", "reason": "Two waits."}],
                 "morty: One waits; bob: Two waits", "2 sessions wait."),
                ("one of two", [{**member, "status": "scheduled", "reason": ""}, {**member, "member": "bob"}],
                 f"bob: {full}", "bob: Another operation uses this session now."),
                ("no short text", [{**member, "reason": long, "short_reason": ""}], long, None),
                ("older reply", [{**member, "reason": "session has several live processes", "short_reason": ""}],
                 "session has several live processes", "Session has several live processes."),
                ("name first", [{**member, "reason": "codex1 has no room", "short_reason": ""}],
                 "codex1 has no room", "codex1 has no room."))
        for case, items, reason, shown in cases:
            with self.subTest(case=case):
                payload = console.accounts_move_reply({**report, "members": items}, admitted=True)
                run = profile_move_runs.MoveRun({"member": "live-1"}, {"account": "claude2"}, "request")
                run.reply.set_result(profile_move_runs.MoveReply(200, payload))
                entry = run.entry()
                self.assertEqual((entry["state"], entry["reason"], entry.get("short_reason")), ("pending", reason, shown))
        failed: list[moves.ProfileMemberResult] = [
            {**member, "status": "rolled back", "reason": "The start failed."},
            {**member, "member": "bob", "status": "rolled back", "reason": "The stop failed."}]
        run = profile_move_runs.MoveRun({"role": "producer"}, {"account": "claude2"}, "failed")
        run.reply.set_result(profile_move_runs.MoveReply(200, console.accounts_move_reply({**report, "members": failed}, admitted=True)))
        entry = run.entry()
        self.assertEqual((entry["state"], entry["reason"], entry.get("short_reason")),
                         ("failed", "morty: The start failed; bob: The stop failed", "2 sessions."))
        run = profile_move_runs.MoveRun({"role": "producer"}, {"account": "claude2"}, "refused")
        run.reply.set_result(profile_move_runs.MoveReply(409, {"state": "refused", "reason": "the preview changed"}))
        entry = run.entry()
        self.assertEqual((entry["state"], entry["reason"], entry.get("short_reason")),
                         ("failed", "the preview changed", "The preview changed."))

    def test_an_account_move_of_a_role_requires_the_configured_pilot_registry(self) -> None:
        from scripts.accounts import accounts

        request = console.accounts_move_request({"action": "submit", "request_id": "fixture-move", "preview_id": "preview-1",
                                                 "scope": {"role": "unit"}, "target": {"account": "claude2"}})
        assert isinstance(request, console.AccountsMoveSubmission)
        with (patch.dict(os.environ, {moves.PROFILE_PILOT_REGISTRY_ENV: ""}),
              patch.object(accounts, "apply_move", side_effect=AssertionError("The account moved.")),
              self.assertRaisesRegex(ValueError, "configured pilot registry")):
            _ = console.accounts_move(request)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Accounts browser test.")
    def test_served_accounts_form_submits_a_named_profile(self) -> None:
        from scripts.accounts import accounts
        from scripts.lib.test_models_registry import write_registry
        from scripts.review_links.test_accounts_page import sort_reading

        name = f"i1716-{uuid4().hex[:12]}-5-review"
        parent = fixture_member("test_showrunner", name="accounts-profile-form-parent")
        _ = fixture_member("test_worker", name=name, parent=parent.id)
        key = f"reviewer.{name}"
        stored_key = "design_reviewer." + key.removeprefix("reviewer.")
        config = Path(os.environ["CONF_DIR"])
        registry = config / "models.conf"
        _ = write_registry(registry, {"roles": {stored_key: "codex:astra:xhigh"}},
                           base_text=MODEL_CONFIG_FIXTURE)
        browser = shared_chrome(self)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "read_status", return_value=sort_reading()),
              patch.dict(os.environ, {"HOME": str(self.root), "CLAUDE_CONFIG_DIR": str(self.root / ".claude"),
                  "CONF_DIR": str(config), "MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0",
                  "MODELS_CONFIG_TIER_ONLY": "1", "MODELS_LAUNCH_CONFIGURATION": ""})):
            browser.navigate(f"http://127.0.0.1:{self.port}{accounts_page.PAGE_PATH}?view=move-form")
            result = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const until=async(test,message)=>{
  const deadline=performance.now()+7500;
  while(!test() && performance.now()<deadline) await new Promise(resolve=>requestAnimationFrame(resolve));
  if(!test()) throw new Error(message);
 };
 const key=PROFILE_KEY;
 const open=()=>document.querySelector('[data-move-profile-key="'+key+'"]:not([hidden])');
 await until(open,'The endpoint did not load the named profile.');
 open().click();
 const effort=document.querySelector('[data-pilot-effort]');
 effort.value='medium';
 effort.dispatchEvent(new Event('change',{bubbles:true}));
 const submit=document.querySelector('[data-move-submit]');
 await until(()=>!submit.disabled,'The endpoint did not return a preview.');
 submit.click();
 await until(()=>document.querySelector('[data-role-history] [data-move-state="saved"]'),
  'The endpoint did not save the move.');
 await until(()=>document.querySelector('[data-job-profile="'+key+'"] [data-job-setting]')?.textContent==='codex:astra:medium',
  'The page did not reload the new profile.');
})();
""".replace("PROFILE_KEY", json.dumps(key))}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
        self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"][stored_key],
                         "codex:astra:medium")

    def test_accounts_http_recovers_the_published_profile_on_a_second_listener(self) -> None:
        self.assert_accounts_publication_recovery(family_switch=False)

    def test_accounts_http_recovers_the_published_family_switch_on_a_second_listener(self) -> None:
        self.assert_accounts_publication_recovery(family_switch=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Accounts browser test.")
    def test_served_accounts_form_retries_named_removal_after_failed_receipt_write(self) -> None:
        from scripts.accounts import accounts
        from scripts.lib.test_models_registry import write_registry
        from scripts.review_links.test_accounts_page import sort_reading

        key = f"reviewer.i1716-{uuid4().hex[:12]}-5-remove"
        parent = fixture_member("test_showrunner", name="accounts-removal-parent")
        _ = fixture_member("test_worker", name=key.removeprefix("reviewer."), parent=parent.id)
        stored_key = "design_reviewer." + key.removeprefix("reviewer.")
        config = Path(os.environ["CONF_DIR"])
        registry = config / "models.conf"
        _ = write_registry(registry, {"roles": {"design_reviewer": "codex:astra:medium", stored_key: "codex:astra:xhigh"}},
                           base_text=MODEL_CONFIG_FIXTURE)
        browser = shared_chrome(self)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "read_status", return_value=sort_reading()),
              patch.dict(os.environ, {"HOME": str(self.root), "CLAUDE_CONFIG_DIR": str(self.root / ".claude"),
                  "CONF_DIR": str(config), "MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0",
                  "MODELS_CONFIG_TIER_ONLY": "1", "MODELS_LAUNCH_CONFIGURATION": ""})):
            url = f"http://127.0.0.1:{self.port}{accounts_page.PAGE_PATH}?view=move-form"
            browser.navigate(url)
            request = self.accounts_move_preview({"profile_key": key}, {"remove_override": True})
            with patch.object(moves, "finish_profile_submission", side_effect=OSError("The receipt write failed.")):
                status, pending = self.accounts_move_post(request)
            self.assertEqual((status, pending["state"]), (200, "pending"), pending)
            self.assertNotIn(stored_key, models_registry.parse_registry(registry.read_text())["roles"])
            browser.navigate(url)
            with patch.object(accounts, "preview_move", side_effect=AssertionError("The retry requested another preview.")):
                result = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const until=async(test,message)=>{
  const deadline=performance.now()+7500;
  while(!test() && performance.now()<deadline) await new Promise(resolve=>requestAnimationFrame(resolve));
  if(!test()) throw new Error(message);
 };
 const row=()=>document.querySelector('[data-job-profile="'+PROFILE_KEY+'"]');
 const retry=()=>row()?.querySelector('[data-move-profile-entry="remove"]');
 await until(()=>retry()?.textContent==='Retry removal','The named removal has no retry control.');
 if(row().querySelector('[data-job-setting]').textContent!=='codex:astra:medium')
  throw new Error('The row did not show the inherited profile.');
 retry().click();
 const submit=document.querySelector('[data-move-submit]');
 await until(()=>!submit.disabled,'The saved request did not load.');
 submit.click();
 await until(()=>document.querySelector('[data-role-history] [data-move-state="saved"]') && !row(),
  'The retry did not save the removal.');
})();
""".replace("PROFILE_KEY", json.dumps(key))}, browser.session)
                self.assertNotIn("exceptionDetails", result, result)
            [saved] = cast(list[dict[str, object]], self.accounts_move_data(self.port)["receipts"])
            self.assertEqual((saved["state"], saved["operation_id"]), ("saved", pending["operation_id"]))
            self.assertEqual((saved["request_id"], saved["preview_id"]), (request["request_id"], request["preview_id"]))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Accounts browser test.")
    def test_served_accounts_form_retries_pending_removal_after_reload(self) -> None:
        from scripts.accounts import accounts, role_map
        from scripts.agents import set_model
        from scripts.lib.test_models_registry import write_registry
        from scripts.review_links.test_accounts_page import status_row

        config = Path(os.environ["CONF_DIR"])
        registry = config / "models.conf"
        name = f"i1716-{uuid4().hex[:12]}-5-remove"
        key = f"unit.{name}"
        _ = write_registry(registry, {"roles": {"unit": "claude:opus:medium", key: "claude:opus:high"}},
                           base_text=MODEL_CONFIG_FIXTURE)
        browser = shared_chrome(self)
        reading = accounts.StatusReading((status_row("claude1"),), (), (), timezone.utc, datetime.now(timezone.utc))
        routes = role_map.RoleMap(role_map.StoredGroupSelections(units="claude1"), "codex2",
                                  test=role_map.TestAccounts(claude="claude1", codex="codex2"))
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(moves, "member_pin", return_value=moves.FollowMemberGroup()),
              patch.dict(os.environ, {"HOME": str(self.root), "CLAUDE_CONFIG_DIR": str(self.root / ".claude"),
                  "CONF_DIR": str(config), "MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0",
                  "MODELS_CONFIG_TIER_ONLY": "1", "MODELS_LAUNCH_CONFIGURATION": ""})):
            parent = fixture_member("test_showrunner", name=name + "-parent")
            director = fixture_member("test_unit", name=name, parent=parent.id)
            _ = staff.set_home(director.id, staff.SessionHome(self.root / ".claude1"))
            confirmed = set_model.SessionResult(set_model.SessionState.CONFIRMED, account="claude1")
            delayed = set_model.SessionResult(set_model.SessionState.FAILED, "The fixture pane has not confirmed the profile.")
            with (patch.object(set_model, "_update_sessions", return_value={director.id: confirmed}),
                  patch.object(set_model, "_profile_account_proof", side_effect=[delayed, confirmed])):
                request = self.accounts_move_preview({"group": "units", "member": director.id}, {"remove_override": True})
                status, pending = self.accounts_move_post(request)
                self.assertEqual((status, pending["state"]), (200, "pending"), pending)
                self.assertNotIn(key, models_registry.parse_registry(registry.read_text())["roles"])
                [receipt] = cast(list[dict[str, object]], self.accounts_move_data(self.port)["receipts"])
                self.assertEqual((receipt["request_id"], receipt["preview_id"]),
                                 (request["request_id"], request["preview_id"]))
                with (patch.object(accounts, "preview_move", side_effect=AssertionError("The retry requested another preview.")),
                      patch.object(accounts, "apply_move", wraps=accounts.apply_move) as apply):
                    browser.navigate(f"http://127.0.0.1:{self.port}{accounts_page.PAGE_PATH}?view=move-form")
                    result = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const until=async(test,message)=>{
  const deadline=performance.now()+7500;
  while(!test() && performance.now()<deadline) await new Promise(resolve=>requestAnimationFrame(resolve));
  if(!test()) throw new Error(message);
 };
 const retry=()=>document.querySelector('[data-move-profile-entry="remove"][data-move-selected-member="'+MEMBER+'"]');
 await until(()=>retry()?.textContent==='Retry removal','The pending removal has no retry control.');
 retry().click();
 const submit=document.querySelector('[data-move-submit]');
 await until(()=>!submit.disabled,'The saved request did not load.');
 submit.click();
 await until(()=>document.querySelector('[data-role-history] [data-move-state="proved"]') && !retry(),
  'The retry did not prove the removal.');
})();
""".replace("MEMBER", json.dumps(director.id))}, browser.session)
                    self.assertNotIn("exceptionDetails", result, result)
                    apply.assert_called_once_with(request["preview_id"], request["request_id"],
                                                  scope=moves.ProfileMoveScope("unit", director.id),
                                                  target=moves.ProfileMoveTarget(remove_override=True), digest=True, family="", pilot=True)
                [proved] = cast(list[dict[str, object]], self.accounts_move_data(self.port)["receipts"])
                self.assertEqual((proved["state"], proved["operation_id"]), ("proved", pending["operation_id"]))

    def test_document_role_save_matches_command_and_repeats_once(self) -> None:
        from scripts.agents import set_model
        from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed
        from scripts.lib.test_models_registry import write_registry

        self.accounts_form_config(Path(os.environ["CONF_DIR"]))
        registry = self.root / "models.conf"
        _ = write_registry(registry, {"roles": {"design_reviewer": "codex:astra:xhigh"}},
                           base_text=MODEL_CONFIG_FIXTURE)
        before = registry.read_bytes()
        env = {"HOME": str(self.root), "MODELS_CONFIG_FILE": str(registry), "MODELS_LAUNCH_CONFIGURATION": "",
               "MODELS_CONFIG_PUBLISH": "0", "MODELS_CONFIG_TIER_ONLY": "1", moves.PROFILE_PILOT_REGISTRY_ENV: ""}

        def submission(identity: str, role: str = "reviewer") -> console.AccountsMoveRequest:
            fields = {"request_id": identity, "scope": {"role": role}, "target": {"profile": "claude:fable:high"}}
            preview = console.accounts_move(console.accounts_move_request({**fields, "action": "preview"}))
            return console.accounts_move_request({**fields, "action": "submit", "preview_id": preview["preview_id"]})

        def check_log(identity: str, role: str, state: str, message: str) -> None:
            saved = moves.profile_submission_for_request(identity)
            assert saved is not None and saved.ended_ns is not None
            with patch.object(console, "user_zone", return_value=timezone.utc):
                data = console.accounts_move_data()
            receipts = cast(list[dict[str, object]], data["receipts"])
            [receipt] = [item for item in receipts if item["request_id"] == identity]
            self.assertEqual((receipt["member_id"], receipt["state"]), ("role:" + role, state))
            line = str(data["role_history"]).split(f'data-move-row="role:{saved.log_id}"')[1].split("</tr>")[0]
            stamp = datetime.fromtimestamp(saved.ended_ns // 10**9, timezone.utc).strftime("%a %H:%M %Z")
            for value in (f'data-move-state="{state}"', f">{stamp}</td>", f">{role}</td>",
                          ">Codex · gpt-6.2-astra · xhigh</td>", '>Claude · fable · high</td><td class="left"></td>',
                          message, f'data-clear-move="role:{saved.log_id}"'):
                self.assertIn(value, line)

        with (patch.dict(os.environ, env), patch.object(console, "_profile_capacity", return_value={}),
              patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(()))):
            self.assertEqual(set_model.run("reviewer", "fable", "high"), 0)
            expected = registry.read_bytes()
            self.assertNotEqual(before, expected)
            _ = registry.write_bytes(before)
            request = submission("reviewer-default")
            with patch.object(models_registry, "save_registry", wraps=models_registry.save_registry) as save:
                result = console.accounts_move(request)
                self.assertEqual(result["state"], "saved")
                self.assertEqual(console.accounts_move(request), result)
                save.assert_called_once()
            self.assertEqual(registry.read_bytes(), expected)
            data = console.accounts_move_data()
            roles = cast(list[dict[str, object]], data["roles"])
            self.assertEqual(next(row["profile"] for row in roles if row["role"] == "reviewer"), "claude:fable:high")
            history = str(data["role_history"])
            self.assertEqual(history.count("data-move-row="), 1)
            check_log("reviewer-default", "reviewer", "saved", ">Saved</strong>")

            _ = registry.write_bytes(before)
            request = submission("failed-write")
            with patch.object(models_registry, "write_text_atomic", side_effect=OSError("disk full")) as write:
                result = console.accounts_move(request)
                self.assertEqual(console.accounts_move(request), result)
                write.assert_called_once()
            check_log("failed-write", "reviewer", "failed", "Not moved.</strong> Disk full.")
            self.assertEqual(registry.read_bytes(), before)

            save_registry = models_registry.save_registry

            def unconfirmed(path: Path, old: str, new: str, description: str, *,
                            edit_latest: Callable[[str], str]) -> models_registry.SavedRegistry:
                saved = save_registry(path, old, new, description, edit_latest=edit_latest)
                return saved._replace(publication=models_registry.RegistryPublication.UNCONFIRMED, detail="peer unavailable")

            request = submission("failed-publication")
            with patch.object(models_registry, "save_registry", side_effect=unconfirmed) as save:
                result = console.accounts_move(request)
                self.assertEqual(console.accounts_move(request), result)
                save.assert_called_once()
            self.assertEqual(registry.read_bytes(), expected)
            self.assertIn("Saved locally. Publication to the other machine is unconfirmed. peer unavailable",
                          str(console.accounts_move_data()["role_history"]))

            def concurrent_save(path: Path, old: str, new: str, description: str, *,
                                edit_latest: Callable[[str], str]) -> models_registry.SavedRegistry:
                _ = path.write_bytes(before)
                return save_registry(path, old, new, description, edit_latest=edit_latest)

            request = submission("concurrent-save")
            with patch.object(models_registry, "save_registry", side_effect=concurrent_save):
                result = console.accounts_move(request)
                self.assertEqual(result["reason"], "The role default changed after preview.")
                self.assertEqual(registry.read_bytes(), before)

            request = submission("interrupted")
            with patch.object(moves, "record_document_save", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    _ = console.accounts_move(request)
            self.assertIsNone(moves.profile_submission_for_request("interrupted"))
            self.assertEqual(registry.read_bytes(), expected)
            with patch.object(models_registry, "write_text_atomic") as write:
                result = console.accounts_move(request)
                self.assertEqual(console.accounts_move(request), result)
                write.assert_not_called()
            self.assertEqual(result["reason"], "Saved locally. Publication disabled.")

            _ = registry.write_bytes(before)
            mismatch = "The role default has a different value after the save."
            restored = expected.replace(b"design_reviewer=claude:fable:high", b"design_reviewer=claude:opus:high")

            def check_mismatch(request: console.AccountsMoveRequest) -> None:
                result = console.accounts_move(request)
                self.assertEqual(console.accounts_move(request), result)
                self.assertEqual(result["reason"], mismatch)
                [row] = cast(list[dict[str, object]], result["members"])
                self.assertEqual(row["state"], "failed")

            def replaced(path: Path, old: str, new: str, description: str, *,
                         edit_latest: Callable[[str], str] | None = None) -> models_registry.SavedRegistry:
                saved = save_registry(path, old, new, description, edit_latest=edit_latest)
                self.assertEqual(path.read_bytes(), expected)
                _ = path.write_bytes(restored)
                return saved._replace(publication=models_registry.RegistryPublication.SHARED)

            with patch.object(models_registry, "save_registry", side_effect=replaced) as save:
                check_mismatch(submission("replaced-during-publication"))
                save.assert_called_once()
                _ = registry.write_bytes(before)
                with redirect_stderr(StringIO()) as err:
                    self.assertEqual(set_model.run("reviewer", "fable", "high"), 1)
                self.assertIn(mismatch, err.getvalue())
                self.assertNotIn("publication skipped", err.getvalue())
            self.assertIn("Not moved.</strong> " + mismatch, str(console.accounts_move_data()["role_history"]))

            # Journal restoration can replace the same file before the requested edit.
            def restore_failed(path: Path, old: str, new: str, description: str, *,
                               edit_latest: Callable[[str], str] | None = None) -> models_registry.SavedRegistry:
                del old, new, description, edit_latest
                _ = path.write_bytes(restored)
                raise AtomicDurabilityUnconfirmed(5, "folder sync failed", str(path))

            with patch.object(models_registry, "save_registry", side_effect=restore_failed) as save:
                _ = registry.write_bytes(before)
                check_mismatch(submission("journal-sync-failed"))
                save.assert_called_once()
                _ = registry.write_bytes(before)
                with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                    self.assertEqual(set_model.run("reviewer", "fable", "high"), 1)
                self.assertNotIn("100 percent", out.getvalue())
                self.assertIn(mismatch, err.getvalue())
            self.assertEqual(registry.read_bytes(), restored)

            _ = registry.write_bytes(before.replace(b"design_reviewer=", b"design_reviewer=codex:astra:xhigh\nreviewer="))
            check_mismatch(submission("duplicate-reviewer"))
            _ = registry.write_bytes(before)

            def deferred(path: Path, old: str, new: str, description: str, *,
                         edit_latest: Callable[[str], str]) -> models_registry.SavedRegistry:
                saved = save_registry(path, old, new, description, edit_latest=edit_latest)
                return saved._replace(publication=models_registry.RegistryPublication.DEFERRED,
                                      detail="the running merge adds the rows to main")

            with patch.object(models_registry, "save_registry", side_effect=deferred):
                result = console.accounts_move(submission("deferred"))
            self.assertEqual(result["reason"], "Saved locally. Publication deferred. the running merge adds the rows to main")

            def sync_failed(path: Path, text: str) -> None:
                _ = path.write_text(text)
                raise AtomicDurabilityUnconfirmed("folder sync failed")

            _ = registry.write_bytes(before)
            request = submission("sync-failed")
            with patch.object(models_registry, "write_text_atomic", side_effect=sync_failed):
                result = console.accounts_move(request)
                self.assertEqual(console.accounts_move(request), result)
                [row] = cast(list[dict[str, object]], result["members"])
                self.assertEqual(row["state"], "saved")
                self.assertIn("folder sync failed", str(result["reason"]))
                self.assertEqual(registry.read_bytes(), expected)
                _ = registry.write_bytes(before)
                self.assertEqual(set_model.run("reviewer", "fable", "high"), 0)
                self.assertEqual(registry.read_bytes(), expected)

            with (patch.dict(os.environ, {moves.PROFILE_PILOT_REGISTRY_ENV: str(registry)}),
                  patch.object(set_model, "_update_sessions") as update):
                request = submission("pilot", "designer")
                unrelated = before.replace(b"opus:medium", b"opus:high").replace(b"sonnet=medium", b"sonnet=xhigh")
                _ = registry.write_bytes(unrelated)
                result = console.accounts_move(request)
                [row] = cast(list[dict[str, object]], result["members"])
                self.assertEqual(row["state"], "saved")
                update.assert_not_called()
                check_log("pilot", "designer", "saved", ">Saved</strong>")
                self.assertIn("designer=claude:fable:high", registry.read_text())
                self.assertIn("unit=claude:opus:high", registry.read_text())

    def test_accounts_role_defaults_are_editable_on_both_registries(self) -> None:
        from scripts.accounts import accounts, role_map
        from scripts.lib.test_models_registry import write_registry

        config = Path(os.environ["CONF_DIR"])
        self.accounts_form_config(config)
        registry = self.root / "models.conf"
        _ = write_registry(registry, {"roles": {"unit": "claude:opus:high"}},
                           base_text=MODEL_CONFIG_FIXTURE)
        reading = accounts.StatusReading((), (), (), timezone.utc, datetime.now(timezone.utc))
        routes = role_map.RoleMap(role_map.StoredGroupSelections(units="claude1"), "codex2")
        env = {"HOME": str(self.root), "MODELS_CONFIG_FILE": str(registry), "MODELS_LAUNCH_CONFIGURATION": "",
               "MODELS_CONFIG_PUBLISH": "0", "MODELS_CONFIG_TIER_ONLY": "1"}
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.dict(os.environ, env)):
            with patch.dict(os.environ, {moves.PROFILE_PILOT_REGISTRY_ENV: str(registry)}):
                roles = cast(list[dict[str, object]], self.accounts_move_data(self.port)["roles"])
                unit = next(row for row in roles if row["role"] == "unit")
                self.assertTrue(unit["editable"])
                self.assertEqual(unit["group"], "units")
                self.assertTrue(all(row["editable"] for row in roles if row["profile"]))
                self.assertFalse(any(row["live"] for row in roles))
            for opt_in, installed in (("", registry.with_name("installed.conf")),
                                      (str(registry.with_name("other.conf")), registry.with_name("installed.conf")),
                                      (str(registry), registry)):
                with (self.subTest(opt_in=opt_in, installed=installed.name),
                      patch.dict(os.environ, {moves.PROFILE_PILOT_REGISTRY_ENV: opt_in}),
                      patch.object(models_registry, "DEFAULT_PATH", installed)):
                    roles = cast(list[dict[str, object]], self.accounts_move_data(self.port)["roles"])
                    self.assertEqual({row["role"] for row in roles if row["editable"]},
                                     {row["role"] for row in roles if row["profile"]})
                    self.assertTrue(next(row for row in roles if row["role"] == "unit")["editable"])
                    self.assertTrue(all(row["live"] for row in roles))

    def test_accounts_resolve_shared_worker_profiles_once_per_read(self) -> None:
        from scripts.accounts import accounts
        from scripts.lib.test_models_registry import write_registry

        self.accounts_form_config(Path(os.environ["CONF_DIR"]))
        registry = write_registry(self.root / "models.conf", {"roles": {
            "worker": "codex:sol:high, claude:opus:medium"}}, base_text=MODEL_CONFIG_FIXTURE)
        parents = tuple(fixture_member("showrunner", name=name) for name in ("zulu", "alpha"))
        workers = tuple(staff.StaffRow(staff.StaffId(f"member-{i}"), "worker", f"review-{i // 2:03}",
                        staff.ReportsTo(parents[i % 2].id), current_session=staff.StaffId(f"session-{i}"),
                        role=staff.KnownWorkerRole("review"), home=staff.SessionHome(self.root / ".claude1"),
                        worktree=staff.PresentWorktree("natedev", self.root)) for i in range(400))
        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_LAUNCH_CONFIGURATION": "",
                                      "MODELS_CONFIG_TIER_ONLY": "1"}),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("", ()))):
            productions = tuple(fixture_member("showrunner", name=name) for name in ("west", "east"))
            desks = tuple(staff.StaffRow(staff.StaffId(f"desk-{i}"), "unit", "desk", staff.ReportsTo(parent.id),
                                        current_session=staff.StaffId(f"desk-session-{i}"))
                          for i, parent in enumerate(productions))
            writers = tuple(replace(workers[3 * i], name="writer", parent=staff.ReportsTo(desk.id))
                            for i, desk in enumerate(desks))
            nested = (*productions, *desks, *writers, workers[1], workers[2])
            for size, roster in ((2, workers[:2]), (400, workers), (4, nested)):
                record = staff.StaffSnapshot((*parents, *roster))
                with (staff.supplied_snapshot(record), patch.object(subprocess, "run", wraps=subprocess.run) as run):
                    data = console.accounts_move_data()
                shells = [cast(list[str], call.args[0]) for call in run.call_args_list if "launch-settings" in call.args[0]]
                entries = [item for item in cast(list[dict[str, object]], data["members"]) if item["group"] == "workers"]
                if size == 4:
                    self.assertEqual([(item["id"], item["name"]) for item in entries[1:-1]],
                                     [(writers[1].id, "east/desk/writer"), (writers[0].id, "west/desk/writer")])
                self.assertEqual(len(entries), size)
                self.assertEqual((entries[0]["id"], entries[0]["name"], entries[-1]["name"]),
                                 (workers[1].id, "alpha/review-000", f"zulu/review-{size // 2 - 1:03}"))
                self.assertEqual({item["profile"] for item in entries}, {"claude:opus:medium"})
                self.assertEqual(len(shells), len({tuple(command[-3:-1]) for command in shells}))
                self.assertGreater(len(shells), 0)

    def test_accounts_lists_each_effort_from_least_to_most(self) -> None:
        from scripts.accounts import accounts
        from scripts.lib.test_models_registry import write_registry

        self.accounts_form_config(Path(os.environ["CONF_DIR"]))
        registry = write_registry(self.root / "models.conf", {"codex.agents": {
            "gpt-order": "ultra,high,later,low,persistent,max,medium,xhigh"}}, base_text=MODEL_CONFIG_FIXTURE)
        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_LAUNCH_CONFIGURATION": "",
                                      "MODELS_CONFIG_TIER_ONLY": "1"}),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("", ()))):
            profiles = cast(list[str], console.accounts_move_data()["profiles"])
        self.assertEqual([value.rpartition(":")[2] for value in profiles if value.startswith("codex:gpt-order:")],
                         ["low", "medium", "high", "xhigh", "max", "ultra", "persistent", "later"])

    def test_accounts_capacity_preselects_the_picker_fallback(self) -> None:
        from scripts.accounts import accounts
        from scripts.lib.test_models_registry import write_registry

        config = Path(os.environ["CONF_DIR"])
        self.accounts_form_config(config)
        registry = self.root / "models.conf"
        _ = write_registry(registry, {"roles": {"unit": "claude:opus:high"}},
                           base_text=MODEL_CONFIG_FIXTURE)
        at = datetime.now(timezone.utc)
        reading = accounts.StatusReading((), (), (), timezone.utc, at)
        reasons = tuple(accounts.PickReason(label, accounts.NoWindow(), accounts.NoWindow(), "no fresh reading")
                        for label in ("codex1", "codex2"))
        fallback = accounts.PickedAccount("codex2", self.root / ".codex2", 0, accounts.NoResetKnown(), reasons)

        def pick(tool: str, _now: datetime, **_options: object) -> accounts.PickedAccount | accounts.NoAccountWithRoom:
            return fallback if tool == "codex" else accounts.NoAccountWithRoom(accounts.NoResetKnown(), ())

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts, "pick", side_effect=pick) as picker,
              patch.dict(os.environ, {"HOME": str(self.root), "MODELS_CONFIG_FILE": str(registry),
                                      moves.PROFILE_PILOT_REGISTRY_ENV: "",
                                      "MODELS_LAUNCH_CONFIGURATION": "", "MODELS_CONFIG_TIER_ONLY": "1"})):
            expected = [{"label": "codex2", "left": "", "fable": "", "picked": True}]
            installed = self.accounts_move_data(self.port)
            self.assertEqual(cast(dict[str, object], installed["capacity"])["codex:sol"], expected)
            picker.assert_called()
            with patch.dict(os.environ, {moves.PROFILE_PILOT_REGISTRY_ENV: str(registry)}):
                data = self.accounts_move_data(self.port)
                rows = cast(list[dict[str, object]], data["members"])
                self.assertTrue(all("profile_key" in row for row in rows))
                choices = cast(dict[str, list[dict[str, object]]], data["capacity"])
                self.assertEqual(choices["codex:sol"], expected)
            _ = fixture_member("producer", name="live-fallback")
            live = self.accounts_move_data(self.port)
            self.assertEqual(cast(dict[str, object], live["capacity"])["codex:sol"], expected)
            parent = fixture_member("test_showrunner", name="i1716-fixture-5-fallback-parent")
            _ = fixture_member("test_unit", name="i1716-fixture-5-fallback-unit", parent=parent.id)
            choices = cast(dict[str, list[dict[str, object]]], self.accounts_move_data(self.port)["capacity"])
            self.assertEqual(choices["codex:sol"], expected)
            with patch.object(accounts, "pick", side_effect=OSError("The fixture cannot read capacity.")):
                unavailable = self.accounts_move_data(self.port)
            self.assertEqual(unavailable["capacity"], {})
            self.assertEqual(unavailable["capacity_error"], "The account capacity could not be read.")

    def test_accounts_retries_a_published_switch_before_fencing(self) -> None:
        from scripts.accounts import accounts, role_map
        from scripts.agents import restart, stop_resume
        from scripts.lib.test_models_registry import write_registry

        config = Path(os.environ["CONF_DIR"])
        self.accounts_form_config(config)
        registry = self.root / "models.conf"
        parent = fixture_member("test_showrunner", name="i1716-fixture-5-retry-parent")
        director = fixture_member("test_unit", name="i1716-fixture-5-retry-unit", parent=parent.id)
        _ = staff.set_home(director.id, staff.SessionHome(self.root / ".claude1"))
        former_key = f"unit.{director.name}"
        key = staff.test_unit_profile_key(director.id).removesuffix(".model")
        _ = write_registry(registry, {"roles": {former_key: "claude:opus:high"}},
                           base_text=MODEL_CONFIG_FIXTURE)
        routes = role_map.RoleMap(role_map.StoredGroupSelections(units="claude1"), "codex2",
                                  test=role_map.TestAccounts(claude="claude1", codex="codex3"))
        choice = accounts.PickReason("codex3", accounts.NoWindow(), accounts.NoWindow(), "picked", has_room=True)
        attempts: list[tuple[str, str]] = []

        def switch(_row: staff.StaffRow, _record: staff.StaffSnapshot, settings: models_registry.LaunchSettings,
                   account: str, operation: str, _revision: str, before: models_registry.LaunchSettings, *,
                   publish_profile: Callable[[], object], **_options: object) -> stop_resume.ProfileSwitchResult:
            self.assertEqual((before.kind, settings.kind, account), ("claude", "codex", "codex3"))
            attempts.append((operation, account))
            if len(attempts) == 1:
                _ = publish_profile()
                return stop_resume.ProfileSwitchPending("Fixture interrupted before fencing.")
            return stop_resume.ProfileSwitchConfirmed(director)

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity("codex3", (choice,))),
              patch.object(restart, "prepare_profile_switch"),
              patch.object(stop_resume, "switch_profile", side_effect=switch),
              patch.object(stop_resume, "profile_switch_is_fenced", return_value=False),
              patch.dict(os.environ, {"HOME": str(self.root), "MODELS_CONFIG_FILE": str(registry),
                  "MODELS_CONFIG_PUBLISH": "0", "MODELS_CONFIG_TIER_ONLY": "1", "MODELS_LAUNCH_CONFIGURATION": ""})):
            request = self.accounts_move_preview({"group": "units", "member": director.id},
                                                 {"profile": "codex:sol:medium", "account": "codex3"})
            status, pending = self.accounts_move_post(request)
            self.assertEqual((status, pending["state"]), (200, "pending"), pending)
            profiles = models_registry.parse_registry(registry.read_text())["roles"]
            self.assertEqual(profiles[key], "codex:sol:medium, claude:opus:high")
            self.assertEqual(profiles[former_key], "claude:opus:high")
            status, saved = self.accounts_move_post(request)
            self.assertEqual((status, saved["state"], saved["operation_id"]),
                             (200, "saved", pending["operation_id"]), saved)
            self.assertEqual(attempts, [(str(pending["operation_id"]), "codex3")] * 2)
            self.assertEqual(self.accounts_move_post(request), (200, saved))
            self.assertEqual(len(attempts), 2)

    def test_accounts_http_profile_actions_use_current_registry_after_reload(self) -> None:
        from scripts.accounts import accounts, next_moves, role_map
        from scripts.agents import member_launch, shutdown
        from scripts.accounts.test_role_map import set_fixture_test_route
        from scripts.lib.test_models_registry import write_registry
        from scripts.review_links.test_accounts_page import status_row

        self.accounts_form_config(Path(os.environ["CONF_DIR"]))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root),
            "CLAUDE_CONFIG_DIR": str(self.root / ".claude")}))
        set_fixture_test_route(self.root, claude="claude1")
        prefix = f"i1716-{uuid4().hex[:12]}-5"
        parent = fixture_member("test_showrunner", name=prefix + "-parent")
        director = fixture_member("test_unit", name=prefix + "-director", parent=parent.id)
        live_parent = fixture_member("showrunner", name="accounts-live-parent")
        control = fixture_member("unit", name="accounts-control", parent=live_parent.id)
        control = staff.rename(control.id, director.name)
        worker = fixture_member("test_worker", name=prefix + "-worker", parent=director.id)
        self.assertTrue((self.root / ".claude/projects/fixture" / f"{worker.current_session}.jsonl").is_file())
        _ = staff.set_worker_role(worker.id, staff.KnownWorkerRole("review"))
        _ = staff.set_hold(director.id, staff.Paused(datetime.now(timezone.utc).isoformat(), "", "Fixture pause."))
        _ = staff.set_home(director.id, staff.SessionHome(self.root / ".claude1"))
        director_key = staff.test_unit_profile_key(director.id).removesuffix(".model")
        control_key = f"unit.{control.name}"
        worker_key = f"worker.{worker.id}"
        reviewer = fixture_member("test_worker", name=prefix + "-idle", parent=director.id)
        reviewer = staff.rename(reviewer.id, "accounts-idle-reviewer")
        reviewer = staff.set_worker_role(reviewer.id, staff.KnownWorkerRole("astra-reviewer"))
        job_name = reviewer.name
        live_name = "i1716-accounts-live-reviewer"
        live_reviewer = fixture_member("worker", name="accounts-live-reviewer", parent=control.id)
        _ = staff.rename(live_reviewer.id, live_name)
        missing_name = "i1716-accounts-unlisted-reviewer"
        job_key = f"reviewer.{job_name}"
        job_model_key = f"design_reviewer.{job_name}"
        registry = self.root / "models.conf"
        _ = write_registry(registry, {"roles": {
            "worker": "codex:sol:high", worker_key: "codex:sol:medium", job_model_key: "claude:opus:medium",
            control_key: "claude:sonnet:medium",
            f"design_reviewer.{live_name}": "claude:opus:medium",
            f"design_reviewer.{missing_name}": "claude:opus:medium",
        }}, base_text=MODEL_CONFIG_FIXTURE)
        reading = accounts.StatusReading((status_row("claude1"), status_row("claude2"),
            replace(status_row("codex2"), tool="codex")), (), (), timezone.utc, datetime.now(timezone.utc))
        schedule = next_moves.ClaudeGroupMove(prefix, "units", 10, 0, "claude2", reading.checked_at)
        routes = role_map.RoleMap(role_map.StoredGroupSelections(units="claude1", showrunners="claude1"), "codex2",
                                  test=role_map.TestAccounts(claude="claude1", codex="codex2"))
        member_scope = {"group": "units", "member": director.id}

        def member(data: dict[str, object], identity: str) -> dict[str, object]:
            return next(row for row in cast(list[dict[str, object]], data["members"]) if row["id"] == identity)

        def roles() -> dict[str, str]:
            return models_registry.parse_registry(registry.read_text())["roles"]

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes),
              patch.object(next_moves, "next_moves_file", return_value=self.root / "next-moves.json"),
              patch.dict(os.environ, {"HOME": str(self.root), "MODELS_CONFIG_FILE": str(registry),
                  moves.PROFILE_PILOT_REGISTRY_ENV: str(registry),
                  "MODELS_CONFIG_PUBLISH": "0", "MODELS_CONFIG_TIER_ONLY": "1", "MODELS_LAUNCH_CONFIGURATION": ""})):
            next_moves.write_next_moves((schedule,))
            initial = self.accounts_move_data(self.port)
            self.assertEqual(member(initial, job_key)["profile"], "claude:opus:medium")
            self.assertTrue(member(initial, job_key)["editable"])
            for name in (live_name, missing_name):
                key = f"reviewer.{name}"
                self.assertFalse(member(initial, key)["editable"])
                status, refused = self.accounts_move_post({"action": "preview", "request_id": uuid4().hex,
                    "scope": {"profile_key": key}, "target": {"profile": "claude:fable:high"}})
                self.assertEqual(status, 400, refused)
                self.assertIn("must belong to a test role", str(refused["reason"]))
            self.assertEqual(member(initial, worker.id)["profile"], "codex:sol:medium")
            self.assertTrue(member(initial, control.id)["live"])
            self.assertFalse(member(initial, director.id)["live"])
            self.assertEqual(member(initial, control.id)["profile"], "claude:sonnet:medium")

            profile = {"profile": "claude:fable:medium"}
            stale = self.accounts_move_preview(member_scope, profile)
            _ = write_registry(registry, {"roles": {"unit": "claude:opus:high"}}, update=True)
            before = registry.read_bytes(), Path(os.environ["STAFF_FILE"]).read_bytes()
            for fields, reason in (
                (stale, "preview is stale"),
                ({**stale, "preview_id": ""}, "fields"),
                ({**stale, "request_id": ""}, "fields"),
                ({**stale, "scope": {"group": "units"}}, "member"),
                ({**stale, "scope": {"group": "units", "member": control.id}}, "preview is stale"),
                ({**stale, "target": {"remove_override": True, "account": "claude2"}}, "no account or profile"),
                ({**stale, "target": {"remove_override": True, **profile}}, "no account or profile"),
                ({**stale, "scope": {"profile_key": "reviewer"}}, "exact named"),
            ):
                with self.subTest(reason=reason):
                    status, refused = self.accounts_move_post(fields)
                    self.assertIn(status, (400, 409), refused)
                    self.assertIn(reason, str(refused["reason"]).casefold())
                    self.assertEqual((registry.read_bytes(), Path(os.environ["STAFF_FILE"]).read_bytes()), before)
                    self.assertEqual(self.accounts_move_data(self.port)["receipts"], [])

            for target in (profile, {"profile": "claude:sonnet:high", "account": "claude1"}):
                with self.subTest(target=target):
                    status, saved = self.accounts_move_post(self.accounts_move_preview(member_scope, target))
                    self.assertEqual((status, saved["state"]), (200, "saved"), saved)
                    [receipt] = cast(list[dict[str, object]], saved["members"])
                    self.assertEqual((receipt["member_id"], receipt["desired_profile"]), (director.id, target["profile"]))
                    self.assertEqual(receipt["actual_account"], "claude1")
                    self.assertEqual(roles()[director_key], target["profile"])
                    owner = models_registry.resolve_profile_owner("unit", control.id, staff.local_snapshot())
                    live_profile = models_registry.resolve_owned_profile(owner, models_registry.preview_snapshot())
                    self.assertEqual((live_profile.key, live_profile.triple.value()),
                                     (f"{control_key}.model", "claude:sonnet:medium"))

            next_job = self.accounts_move_preview({"profile_key": job_key}, {"profile": "claude:fable:high"})
            status, saved_job = self.accounts_move_post(next_job)
            self.assertEqual((status, saved_job["state"]), (200, "saved"), saved_job)
            [job_receipt] = cast(list[dict[str, object]], saved_job["members"])
            self.assertEqual((job_receipt["member_id"], job_receipt["actual_profile"], job_receipt["desired_profile"]),
                             (job_key, "claude:opus:medium", "claude:fable:high"))
            self.assertTrue(job_receipt["operation_id"])
            self.assertEqual(roles()[job_model_key], "claude:fable:high")
            status, rejected = self.accounts_move_post({**next_job, "target": {"profile": "claude:opus:medium"}})
            self.assertEqual((status, rejected["state"]), (409, "refused"), rejected)
            self.assertEqual(self.accounts_move_post(next_job), (200, saved_job))
            self.assertEqual(Path(os.environ["STAFF_FILE"]).read_bytes(), before[1])
            with redirect_stdout(StringIO()) as output:
                code = shutdown.main(["set-model", "reviewer", "fable", "high", "--member", job_name, "--dry-run"])
            self.assertEqual(code, 0)
            cli = cast(moves.ModelPreview, json.loads(output.getvalue()))
            self.assertEqual((cli["key"], cli["actual_profile"]),
                             (job_model_key, {"family": "claude", "model": "fable", "effort": "high"}))

            self.assertEqual(reviewer.kind, "test_worker")
            running_model = accounts.ObservedSessionModel("claude-fable-fixture", "high")
            home = self.root / ".claude1"
            identity = reviewer.current_session
            local = accounts.LocalRoleSessions({(home, "workers"): {identity: "busy"}}, {}, (), (), (), False, frozenset(),
                models={(home, identity): running_model}, model_session_names={(home, identity): reviewer.name},
                document_workers={identity: accounts.DocumentJobSession("reviewer", reviewer.name)})
            source_account = replace(reading.rows[0], folder=str(home), roles=())
            counted, _ = accounts._count_role_sessions((source_account,), local)  # pyright: ignore[reportPrivateUsage]
            observed = replace(reading, rows=(*counted, *reading.rows[1:]), local_sessions=local)
            _ = write_registry(registry, {"roles": {job_model_key: "claude:sonnet:medium"}}, update=True)
            self.assertEqual(self.accounts_move_post(next_job), (200, saved_job))
            with (patch.object(accounts, "read_status", return_value=observed),
                  patch.object(accounts, "roles_history_file", return_value=self.root / "roles.jsonl"),
                  patch.object(run_out, "READINGS_LOG", self.root / "readings.jsonl"),
                  patch.object(accounts_page, "active_faults", return_value=""),
                  patch.object(login_sittings, "login_requests",
                               return_value=login_sittings.LoginRequests((), login_sittings.NoLoginRequest())),
                  patch.dict(os.environ, {"AGENT_NOTES_DIR": str(self.root / "agents")})):
                running = self.request(f"{accounts_page.PAGE_PATH}?view=move-form")
            self.assertEqual(running.status, 200)
            self.assertIn(b'id="role-count-test_worker-busy" tabindex="0" aria-label="1: claude1: 1"', running.body)
            for role in ("reviewer", "workers"):
                self.assertNotIn(f'id="model-count-{running_model.model}-{running_model.effort}-{role}"'.encode(),
                                 running.body)

            remove = self.accounts_move_preview(member_scope, {"remove_override": True})
            status, saved_remove = self.accounts_move_post(remove)
            self.assertEqual((status, saved_remove["state"]), (200, "saved"), saved_remove)
            [removed] = cast(list[dict[str, object]], saved_remove["members"])
            self.assertEqual((removed["source"], removed["desired_profile"]), ("unit", "claude:opus:high"))
            self.assertNotIn(director_key, roles())
            default_request = self.accounts_move_preview({"role": "unit"}, {"profile": "claude:opus:medium"})
            self.assertEqual(roles()["unit"], "claude:opus:high")
            status, default_reply = self.accounts_move_post(default_request)
            self.assertEqual((status, default_reply["state"]), (200, "saved"), default_reply)
            [default_member] = cast(list[dict[str, object]], default_reply["members"])
            self.assertEqual(default_member["member_id"], director.id)
            self.assertEqual(default_member["scope"], {"role": "unit"})
            self.assertNotIn(director_key, roles())
            self.assertEqual(roles()["unit"], "claude:opus:medium")
            self.assertEqual(roles()[worker_key], "codex:sol:medium")
            self.assertEqual(next_moves.read_next_moves(), (schedule,))
            self.assertEqual(self.accounts_move_post(default_request), (200, default_reply))
            self.assertEqual(self.accounts_move_post(remove), (200, saved_remove))
            folder = moves.store_file().parent / "profile-move-requests"
            _ = (folder / "corrupt.json").write_text("{", encoding="utf-8")

            peer_root = self.root.parent / "peer-console"
            peer_root.mkdir()
            with (patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
                  started_review_server(("127.0.0.1", 0), peer_root) as peer):
                reader = threading.Thread(target=peer.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                reader.start()
                try:
                    reloaded = self.accounts_move_data(peer.server_port)
                finally:
                    peer.shutdown()
                    reader.join(TEST_HANG_GUARD_SECS)
            self.assertNotEqual(member(reloaded, job_key)["revision"], saved_job["revision"])
            self.assertNotEqual(member(reloaded, director.id)["revision"], saved_remove["revision"])
            self.assertEqual(member(reloaded, director.id)["profile"], "claude:opus:medium")
            self.assertFalse(member(reloaded, director.id)["override"])
            with (patch.object(role_map, "read_role_map", return_value=routes),
                  patch.object(moves, "member_pin", return_value=moves.FollowMemberGroup())):
                launch = member_launch.configured_launch(director.id)
            self.assertEqual(launch.arguments(), ["--model", "opus", "--effort", "medium"])
            self.assertEqual(member(reloaded, job_key)["profile"], "claude:sonnet:medium")
            self.assertEqual(member(reloaded, worker.id)["profile"], "codex:sol:medium")
            self.assertEqual(next_moves.read_next_moves(), (schedule,))

    def test_accounts_http_retries_one_account_move_and_reloads_native_proof(self) -> None:
        from scripts.accounts import accounts, role_map
        from scripts.accounts.test_accounts import PaneWorkerMoveTests
        from scripts.accounts.test_moves import ProfileWorkerGroupTests, WorkerGroupAdmissionTests
        from scripts.agents import restart
        from scripts.herdr.test_worker_panes import PaneWorld
        from scripts.lib.fixture_test_support import FixtureConfiguration, set_up_fixture
        from scripts.review_links.test_accounts_page import status_row

        configuration_fixture = FixtureConfiguration.capture(Path(os.environ["CONF_DIR"]))
        fixture = set_up_fixture(self.addCleanup, PaneWorkerMoveTests(configuration=configuration_fixture, test_roles=True))
        world = cast(object, fixture.world)
        assert isinstance(world, PaneWorld)
        _ = self.enterContext(world.process_starts())
        prefix = f"i1716-{uuid4().hex[:12]}-5"
        worker = fixture.worker(prefix + "-worker")
        fixture.dispatch(worker)
        registry = ProfileWorkerGroupTests.profile_registry(fixture, "claude")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)})))
        WorkerGroupAdmissionTests.record_pane_receipts(fixture, worker, "claude2")
        source = fixture.account_home("claude1")
        _ = staff.set_home(worker.id, staff.SessionHome(source))
        _ = staff.set_home(fixture.owner.id, staff.SessionHome(source))
        source_pid = fixture.world.foreground["w1:p1"][0]
        fixture.world.processes[source_pid].environment["CLAUDE_CONFIG_DIR"] = str(source)
        now = datetime.now(timezone.utc)
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture group.", now.isoformat()))
        from scripts.accounts.test_role_map import set_fixture_test_route

        set_fixture_test_route(fixture.root / "home", claude="claude2")
        peer = WorkerGroupAdmissionTests().use_pane_peer(fixture)
        finishes: list[tuple[str, ...]] = []

        def send(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
            del record_timeout
            if arguments[:2] == ("member-move-claim", "finish"):
                finishes.append(arguments)
                if len(finishes) == 1:
                    raise OSError("The fixture peer did not confirm the move.")
            return peer(arguments)

        def receipt(operation: object) -> dict[str, object]:
            rows = cast(list[dict[str, object]], self.accounts_move_data(self.port)["receipts"])
            return next(row for row in rows if row["operation_id"] == operation and row["member_id"] == worker.id)

        reading = accounts.StatusReading((status_row("claude1"), status_row("claude2")), (), (), timezone.utc, now)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(role_map, "ssh_role_map", side_effect=send),
              patch.object(restart, "session_launch", return_value=("claude", {"CLAUDE_CONFIG_DIR": str(source)},
                             ["--model", "claude-opus-4-8", "--effort", "high"])),
              patch.object(fixture.world, "command_footer", return_value=("Opus 4.8 high",)),
              patch.object(accounts, "move_profile_account", wraps=accounts.move_profile_account) as executor):
            submit = self.accounts_move_preview({"group": "workers", "member": worker.id}, {"account": "claude2"})
            configuration = registry.read_bytes()
            status, pending = self.accounts_move_post(submit)
            self.assertEqual((status, pending["state"]), (200, "pending"), pending)
            operation = pending["operation_id"]
            self.assertTrue(operation)
            pending_row = receipt(operation)
            self.assertEqual((pending_row["state"], pending_row["actual_account"], pending_row["desired_account"]),
                             ("pending", "claude1", "claude2"))
            self.assertNotIn("proof", pending_row)
            status, saved = self.accounts_move_post(submit)
            self.assertEqual((status, saved["state"], saved["operation_id"]), (200, "saved", operation), saved)
            self.assertEqual(self.accounts_move_post(submit), (200, saved))
            proved = receipt(operation)
            proof = {"account": proved["desired_account"], "profile": proved["desired_profile"], "revision": proved["revision"]}
            self.assertEqual((proved["state"], proved["proof"]), ("proved", proof))
            self.assertEqual(proved["desired_account"], "claude2")
            executor.assert_called_once()
            self.assertEqual(registry.read_bytes(), configuration)
            self.assertEqual(len(fixture.world.launches), 1)
            self.assertEqual(fixture.world.stops, [worker.current_session])
            self.assertEqual(len(finishes), 2)
            self.assertEqual(finishes[0], finishes[1])

            requests = moves.store_file().parent / "profile-move-requests"
            [path] = sorted(requests.glob("*.json"))
            recorded = cast(dict[str, object], json.loads(path.read_text()))
            terminal = cast(moves.ModelPreview, json.loads(str(recorded["result"])))
            [native] = terminal.get("members", [])
            responses: list[tuple[str, moves.ProfileMemberResult, str]] = [
                ("wrong account", {**native, "observed_account": "claude3"}, "pending"),
                ("wrong profile", {**native, "observed_profile": {**native["profile"], "effort": "medium"}}, "pending"),
                ("wrong revision", {**native, "revision": hashlib.sha256(b"another registry").hexdigest()}, "pending"),
                ("failed restart", {**native, "status": "rolled back", "reason": "The fixture restart failed."}, "failed"),
                ("matching proof", native, "proved"),
            ]
            for case, observed, expected in responses:
                with self.subTest(case=case):
                    report = {**terminal, "members": [observed], "status": observed["status"]}
                    _ = path.write_text(json.dumps({**recorded, "result": json.dumps(report)}))
                    restored = receipt(operation)
                    data = self.accounts_move_data(self.port)
                    history = str(data["role_history"])
                    [current] = [row for row in cast(list[dict[str, object]], data["members"]) if row["id"] == worker.id]
                    self.assertIn(str(current["name"]), history)
                    self.assertIn("claude2", history)
                    self.assertNotIn(str(operation), history)
                    self.assertNotIn(str(proof["revision"]), history)
                    self.assertIn("data-clear-move=", history)
                    self.assertEqual(">Moved</strong>" in history, expected == "proved")
                    self.assertEqual(">Not confirmed.</strong>" in history, expected == "pending")
                    self.assertEqual("Not moved.</strong> The fixture restart failed." in history, expected == "failed")
                    self.assertEqual((restored["state"], restored["desired_account"]), (expected, "claude2"))
                    self.assertEqual((restored["desired_profile"], restored["revision"]), (proof["profile"], proof["revision"]))
                    if expected == "proved":
                        self.assertEqual(restored["proof"], proof)
                    else:
                        self.assertNotIn("proof", restored)
                    if expected == "pending":
                        self.assertEqual(restored["reason"], "The page cannot confirm the selected model and account.")
                        self.assertIn(f'Not confirmed.</strong> {restored["reason"]}', history)
                    if expected == "failed":
                        self.assertIn("The fixture restart failed.", str(restored["reason"]))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Accounts browser test.")
    def test_accounts_http_waits_for_combined_worker_move_authority(self) -> None:
        from scripts.accounts import accounts, role_map
        from scripts.accounts.test_accounts import PaneWorkerMoveTests
        from scripts.accounts.test_moves import ProfileWorkerGroupTests, WorkerGroupAdmissionTests
        from scripts.agents import restart, set_model
        from scripts.herdr import herdr
        from scripts.herdr.test_worker_panes import PaneWorld
        from scripts.lib.fixture_test_support import FixtureConfiguration, set_up_fixture
        from scripts.message import codex_daemon
        from scripts.production import session_staff, unit_lookup
        from scripts.review_links.test_accounts_page import status_row

        configuration_fixture = FixtureConfiguration.capture(Path(os.environ["CONF_DIR"]))
        from scripts.accounts.test_role_map import set_fixture_test_route

        fixture = set_up_fixture(self.addCleanup, PaneWorkerMoveTests(configuration=configuration_fixture, test_roles=True))
        world = cast(object, fixture.world)
        assert isinstance(world, PaneWorld)
        _ = self.enterContext(world.process_starts())
        prefix = f"i1716-{uuid4().hex[:12]}-5"
        worker = fixture.worker(prefix + "-worker")
        fixture.dispatch(worker)
        registry = ProfileWorkerGroupTests.profile_registry(fixture, "claude")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)})))
        WorkerGroupAdmissionTests.record_pane_receipts(fixture, worker, "claude2")
        source = fixture.account_home("claude1")
        _ = staff.set_home(worker.id, staff.SessionHome(source))
        _ = staff.set_home(fixture.owner.id, staff.SessionHome(source))
        pane = "w1:p1"
        pid = fixture.world.foreground[pane][0]
        fixture.world.processes[pid].environment["CLAUDE_CONFIG_DIR"] = str(source)
        now = datetime.now(timezone.utc)
        routes = role_map.RoleMap(role_map.StoredGroupSelections(showrunners="claude2"), "codex2",
                                  test=role_map.TestAccounts(claude="claude1", codex="codex2"))
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude2", "Fixture group.", now.isoformat()))
        reading = accounts.StatusReading((status_row("claude1"), status_row("claude2")), (), (), timezone.utc, now)
        effort = "high"
        authority_store = moves.store_file()
        worker_store = fixture.root / "worker-state" / "moves.jsonl"
        on_authority = ContextVar("on_authority", default=False)
        peer_lock = threading.Lock()
        finishes: list[tuple[str, ...]] = []
        browser = shared_chrome(self)

        def move_store() -> Path:
            return authority_store if on_authority.get() else worker_store

        def send(arguments: tuple[str, ...], *, record_timeout: bool = True) -> str:
            del record_timeout
            if arguments[:2] == ("member-move-claim", "finish"):
                finishes.append(arguments)
                if len(finishes) <= 2:
                    raise OSError("The fixture peer did not confirm the move.")
            # Keep authority state local to this request while another HTTP request can run.
            with peer_lock, redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
                token = on_authority.set(True)
                try:
                    self.assertEqual(accounts.main(list(arguments)), 0, errors.getvalue())
                finally:
                    on_authority.reset(token)
                return output.getvalue()

        def observe(*, probe_address: bool) -> session_staff.SessionLabelObservations:
            self.assertFalse(probe_address)
            native_pid = fixture.world.foreground[pane][0]
            native = fixture.world.processes[native_pid]
            live = session_staff.LiveClaude(worker.name, native.current_identity, "", native_pid)
            label = session_staff.LabeledSession(worker.name, live, herdr.HerdrPlace(fixture.world.session, pane),
                session_staff.ObservedProcess(native_pid, "claude"), session_staff.LiveSession(native.current_identity),
                generation=session_staff.ProvedProcessGeneration(native_pid, native.started))
            return session_staff.SessionLabelObservations((label,))

        def update(place: herdr.HerdrPlace, identity: str, settings: models_registry.LaunchSettings,
                   checks: set_model.ScreenChecks) -> str:
            del place, checks
            self.assertEqual(identity, worker.current_session)
            nonlocal effort
            effort = settings.effort
            return ""

        def footer(*args: object, **kwargs: object) -> tuple[str, ...]:
            del args, kwargs
            return (f"Opus 4.8 {effort}",)

        def launch(identity: str, name: str) -> tuple[str, dict[str, str], list[str]]:
            del identity, name
            return "claude", {"CLAUDE_CONFIG_DIR": str(source)}, ["--model", "opus-4-8", "--effort", effort]

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(review_link, "review_root", return_value=self.root),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts, "read_authoritative_role_map", return_value=routes) as read_routes,
              patch.object(moves, "store_file", side_effect=move_store),
              patch.object(role_map, "is_role_map_host", side_effect=on_authority.get),
              patch.object(role_map, "ssh_role_map", side_effect=send),
              patch.object(unit_lookup, "observed_session_labels", side_effect=observe),
              patch.object(codex_daemon, "read_daemons", return_value=[]),
              patch.object(remote, "run_remote", return_value=(0, json.dumps({worker.id: ["absent", ""]}))),
              patch.object(restart, "claude_account_model", return_value="opus-4-8"),
              patch.object(set_model, "claude_account_model", return_value="opus-4-8"),
              patch.object(set_model, "update_pane", side_effect=update),
              patch.object(fixture.world, "command_footer", side_effect=footer),
              patch.object(restart, "session_launch", side_effect=launch),
              patch.object(accounts, "move_profile_account", wraps=accounts.move_profile_account) as executor):
            for target, account in (({"profile": "claude:opus:medium"}, "claude1"),
                                    ({"profile": "claude:opus:high", "account": "claude2"}, "claude2")):
                with self.subTest(target=target):
                    set_fixture_test_route(fixture.root / "home", claude=account)
                    read_routes.return_value = replace(routes, test=role_map.TestAccounts(claude=account))
                    submission = self.accounts_move_preview({"group": "workers", "member": worker.id}, target)
                    if account == "claude2":
                        url = f"http://127.0.0.1:{self.port}{accounts_page.PAGE_PATH}?view=move-form"
                        browser.navigate(url)
                        for _ in range(2):
                            status, pending = self.accounts_move_post(submission)
                            self.assertEqual((status, pending["state"]), (200, "pending"), pending)
                            receipts = cast(list[dict[str, object]], self.accounts_move_data(self.port)["receipts"])
                            self.assertEqual(receipts[-1]["operation_id"], pending["operation_id"])
                            self.assertNotIn("proof", receipts[-1])
                            claim = moves.read_member_move_claims(worker.id).admitted
                            self.assertIsInstance(claim, moves.MemberMoveClaim)
                        [current] = [row for row in cast(list[dict[str, object]], self.accounts_move_data(self.port)["members"])
                                     if row["id"] == worker.id]
                        self.assertEqual((current["account"], current["profile"]), ("claude2", "claude:opus:high"))
                        with redirect_stderr(StringIO()) as errors:
                            page = self.request(f"{accounts_page.PAGE_PATH}?view=move-form")
                        self.assertEqual(page.status, 200, errors.getvalue())
                        browser.navigate(url)
                        with patch.object(accounts, "apply_move", wraps=accounts.apply_move) as apply:
                            result = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const until=async(test,message)=>{
  const deadline=performance.now()+7500;
  while(!test() && performance.now()<deadline) await new Promise(resolve=>requestAnimationFrame(resolve));
  if(!test()) throw new Error(message);
 };
 const current=state=>document.querySelector('[data-move-member-mark="'+MEMBER+'"]')?.dataset.moveState===state;
 await until(()=>current('pending'),'The worker move is missing after reload.');
 document.querySelector('[data-move-profile-entry="change"][data-move-selected-member="'+MEMBER+'"]').click();
 const dialog=document.querySelector('[data-move-dialog]'), field=selector=>dialog.querySelector(selector);
 await until(()=>dialog.open,'The worker window did not open.');
 if(!field('[data-pilot-model]').value.includes('opus') || field('[data-pilot-effort]').value!=='high' ||
    field('[name=target]:checked')?.value!=='' || !field('[name=when][value=now]').checked)
  throw new Error('The window does not show the current worker settings.');
 const send=window.fetch;
 let posts=0;
 window.fetch=(path,options)=>{posts+=options?.method==='POST';return send(path,options);};
 field('[data-move-submit]').click();
 for(let frame=0;frame<2;frame++) await new Promise(resolve=>requestAnimationFrame(resolve));
 if(dialog.open || posts || !current('pending')) throw new Error('Save must close the window and leave the move pending.');
})();
""".replace("MEMBER", json.dumps(worker.id))}, browser.session)
                            if "exceptionDetails" in result:
                                self.fail(str((result, self.accounts_move_data(self.port)["receipts"], finishes)))
                            apply.assert_not_called()
                        self.assertEqual(len(finishes), 2)
                    status, saved = self.accounts_move_post(submission)
                    self.assertEqual((status, saved["state"]), (200, "saved"), saved)
                    [result] = cast(list[dict[str, object]], saved["members"])
                    self.assertEqual((result["actual_account"], result["state"]), ("claude1", "proved"))
                    self.assertEqual(result["proof"], {"account": account, "profile": target["profile"],
                                                        "revision": result["revision"]})
                    self.assertEqual(self.accounts_move_post(submission), (200, saved))
                    receipts = cast(list[dict[str, object]], self.accounts_move_data(self.port)["receipts"])
                    self.assertEqual(receipts[-1]["proof"], result["proof"])
            browser.navigate("about:blank")
            executor.assert_called_once()
            self.assertEqual(len(finishes), 3)
            self.assertEqual(finishes, [finishes[0]] * 3)
            self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
            self.assertEqual(fixture.world.stops, [worker.current_session])

    def test_accounts_http_shows_the_test_pin_cleanup_failure(self) -> None:
        from scripts.accounts import accounts
        from scripts.review_links.test_accounts_page import sort_reading

        operation = f"i1716-{uuid4().hex[:12]}-5-expiry"
        failure = "fixture test pin owner is busy"
        with (patch.object(moves, "expire_test_group_pins", side_effect=OSError(failure)), redirect_stderr(StringIO()) as errors):
            result = accounts.main(["expire-test-group-pins", "units", operation, "--record-failure", "--stale"])
        self.assertEqual(result, 1, errors.getvalue())

        def render() -> accounts_page.AccountsRender:
            return accounts_page.AccountsRender(accounts_page.page(), .1, time.time())

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "read_status", return_value=sort_reading()),
              patch.object(accounts_page, "render_with_facts", side_effect=render),
              patch.dict(os.environ, {"HOME": str(self.root), "MODELS_CONFIG_TIER_ONLY": "1"})):
            with patch.object(console, "accounts_move_notes", wraps=console.accounts_move_notes) as notes:
                reply = self.request(accounts_page.PAGE_PATH)
                self.assertEqual(reply.status, 200)
                self.assertNotIn(failure.encode(), reply.body)
                notes.assert_not_called()

            def has_controls(content: bytes) -> bool:
                markup = re.sub(rb"<script\b[^>]*>.*?</script>", b"", content, flags=re.S)
                return b"data-pilot-fields" in markup

            self.assertTrue(has_controls(reply.body))
            controls = self.request(f"{accounts_page.PAGE_PATH}?view=move-form")
            self.assertEqual(controls.status, 200)
            self.assertTrue(has_controls(controls.body))
            self.assertIn(b"data-accounts-move-endpoint", controls.body)
            page = html.unescape(controls.body.decode())
            self.assertIn(f"Test pin cleanup pending: {failure}.", page)
            self.assertIn(f"expire-test-group-pins units {operation} --stale", page)
            self.assertNotIn("notes", self.accounts_move_data(self.port))

            with redirect_stdout(StringIO()) as output:
                result = accounts.main(["expire-test-group-pins", "units", operation, "--stale"])
            self.assertEqual(result, 0, output.getvalue())
            self.assertNotIn(failure.encode(), self.request(f"{accounts_page.PAGE_PATH}?view=move-form").body)

    def test_accounts_post_launches_the_standard_hand_move_for_a_failed_member(self) -> None:
        from scripts.agents import member_account, pane_record, stop_resume
        from scripts.agents.stop_results import ClaudeStartState
        from scripts.herdr import herdr

        _ = write_config_fixture(self.root.parent / "config" / "accounts.conf", "move.stuck_seconds=75\n")
        parent = fixture_member("showrunner", name="fixture-production")
        row = fixture_member("unit", name="fixture", parent=parent.id)
        now = datetime.now(timezone.utc)
        failed = moves.MoveMemberProgress(moves.MoveMember(row.id, row.name),
            moves.MemberMoveFailed(now, timedelta(), "Fixture start failed.", "claude2"), moves.MoveMemberKind.STAFF)
        completed = moves.MoveMemberProgress(moves.MoveMember("other", "other"), moves.MemberMoved(now, timedelta()))
        batch = moves.MoveProgress("b" * 32, "units", "claude3", "scheduled quota limit", moves.MoveInitiator.AUTOMATIC,
                                   now, (failed, completed))
        origin = f"http://127.0.0.1:{self.port}"
        form = urlencode({"retry_move": batch.batch_id, "member": row.id})
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(moves, "store_file", return_value=self.root / "moves.jsonl"),
              patch.object(stop_resume, "shutdown_state_root", return_value=self.root / "shutdown"),
              patch.object(stop_resume, "_detach", return_value=self.root / "move.log") as detach):
            moves.finish_move_progress(moves.TrackedMove(batch, moves.own_claim_owner(), now))
            unknown_target = replace(failed, state=moves.MemberMoveFailed(now, timedelta(), "Fixture target refusal."))
            unavailable = replace(batch, members=(unknown_target,))
            with (patch.object(moves, "read_tracked_move", wraps=moves.read_tracked_move) as read_move,
                  redirect_stderr(StringIO()) as errors):
                words = {"reason": "The retry did not start. Try again."}
                status, content = self.post(accounts_page.PAGE_PATH, form)
                self.assertEqual((status, json.loads(content)), (403, words))
                malformed = (form + "&member=other", urlencode({"retry_move": batch.batch_id}),
                             form + "&key=fixture&value=fixture")
                for invalid in malformed:
                    status, content = self.post(accounts_page.PAGE_PATH, invalid, origin=origin)
                    self.assertEqual((status, json.loads(content)), (400, words))
                status, content = self.post(accounts_page.PAGE_PATH, "group=units&clear=fixture", origin=origin)
                self.assertEqual((status, json.loads(content)),
                                 (400, {"reason": "Send one Accounts action with its required fields."}))
                read_move.assert_not_called()
                for batch_id, member in (("c" * 32, row.id), (batch.batch_id, "unknown"), (batch.batch_id, "other")):
                    with self.subTest(batch=batch_id, member=member):
                        invalid = urlencode({"retry_move": batch_id, "member": member})
                        status, content = self.post(accounts_page.PAGE_PATH, invalid, origin=origin)
                        self.assertEqual((status, json.loads(content)), (400, words))
                read_move.return_value = moves.TrackedMove(unavailable, moves.own_claim_owner(), now)
                status, content = self.post(accounts_page.PAGE_PATH, form, origin=origin)
                self.assertEqual((status, json.loads(content)), (400, words))
                read_move.reset_mock(return_value=True)
                detach.assert_not_called()
                detach.side_effect = subprocess.CalledProcessError(1, ["fixture"], stderr="fixture launch failed\nfixture detail")
                status, content = self.post(accounts_page.PAGE_PATH, form, origin=origin)
                self.assertEqual((status, json.loads(content)), (409, words | {"fault": True}))
            log_lines = [line for line in errors.getvalue().splitlines() if line.startswith("review-links: could not start")]
            self.assertEqual(log_lines, ["review-links: could not start the move retry: " + detail for detail in (
                "Open the retry button on this console.",
                *(["Send one Accounts action with its required fields."] * len(malformed)),
                "The move batch is unavailable.",
                "This batch has no failed move for that member.",
                "This batch has no failed move for that member.",
                "This move has no recorded destination.",
                "CalledProcessError: fixture launch failed fixture detail",
            )])
            detach.side_effect = None
            detach.reset_mock()
            with (patch.object(staff, "session_operation", side_effect=AssertionError("POST checked a row lock")),
                  patch.object(moves, "queue_hand_move", side_effect=AssertionError("POST admitted the move"))):
                for _attempt in range(2):
                    status, content = self.post(accounts_page.PAGE_PATH, form, origin=origin)
                    self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
            arguments = ["batch", "--target", "claude2", "--user-command", "--why", "retry account move", "--", str(row.id)]
            self.assertEqual(detach.call_args_list, [call(arguments, "move", initiator=moves.MoveInitiator.CONSOLE)] * 2)
            up = stop_resume.ClaudeUp(row.current_session, "fixture-pane", "claude2",
                                     start_state=ClaudeStartState.ALREADY_RUNNING)
            source = stop_resume.LiveMoveSource(up, 100, "fixture")
            with (patch.object(stop_resume, "_restart_holds", return_value=False),
                  patch.object(stop_resume, "_load_batch_modules"),
                  patch.object(pane_record, "read_strict", return_value={}),
                  patch.object(herdr, "shared_session", return_value="fixture"),
                  patch.object(stop_resume, "_read_move_source", return_value=source),
                  patch.object(member_account, "repair_home"),
                  patch.object(stop_resume, "_stop") as stop,
                  patch.object(stop_resume, "_send_move_push"),
                  patch.object(move_faults, "send", return_value=True)):
                for _attempt in range(2):
                    with patch.dict(os.environ, {"ACCOUNTS_MOVE_INITIATOR": moves.MoveInitiator.CONSOLE.value}):
                        self.assertEqual(stop_resume.main(["batch", "--log", str(self.root / "retry.log"), *arguments[1:]]), 0)
            stop.assert_not_called()
            self.assertFalse(moves.move_holds_session(row.current_session))
            original = moves.read_tracked_move(batch.batch_id)
            self.assertEqual(original.progress.members[0], failed)
            confirmed = [move for move in moves.read_move_progress() if move.batch_id != batch.batch_id]
            self.assertEqual(len(confirmed), 2)
            for move in confirmed:
                self.assertEqual(move.initiator, moves.MoveInitiator.CONSOLE)
                self.assertIsInstance(move.members[0].state, moves.MemberAlreadyOnTarget)

    def test_accounts_post_calls_the_credit_save_with_both_fields(self) -> None:
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts_page, "save_credit_use", return_value=accounts_page.Saved()) as save):
            for label in ("claude1", "codex2"):
                with self.subTest(label=label):
                    status, content = self.post(accounts_page.PAGE_PATH, f"credit_account={label}&credit_use=off")
                    self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
                    save.assert_called_once_with(label, "off")
                    save.reset_mock()

    def test_accounts_post_saves_the_displayed_context_plus_reserve(self) -> None:
        registry = self.root / "models.conf"
        original = "[compact_windows]\nproducer=300000\nunit=283800\n"
        _ = registry.write_text(original, encoding="utf-8")
        origin = f"http://127.0.0.1:{self.port}"
        form = "context_role=unit&context_tokens=251000"
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}), redirect_stderr(StringIO())):
            status, _ = self.post(accounts_page.PAGE_PATH, form)
            self.assertEqual(status, 403)
            for invalid in ("context_role=spare&context_tokens=251000", "context_role=unit&context_tokens=250800",
                            "context_role=unit&context_tokens=975000", form + "&context_tokens=275000"):
                with self.subTest(form=invalid):
                    status, _ = self.post(accounts_page.PAGE_PATH, invalid, origin=origin)
                    self.assertEqual(status, 400)
            self.assertEqual(registry.read_text(encoding="utf-8"), original)

            cache = self.server.accounts_cache
            status, content = self.post(accounts_page.PAGE_PATH, form, origin=origin)
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved", "window": 284000, "notice": ""}))
            self.assertIs(self.server.accounts_cache, cache)
            saved_text = registry.read_text(encoding="utf-8")
            self.assertEqual(models_registry.parse_registry(saved_text)["compact_windows"],
                             {"producer": "300000", "unit": "284000"})
            self.assertEqual(models_registry.compact_window_arguments("unit"), ["--autocompact", "284000"])

            with patch.object(models_registry, "write_text_atomic", side_effect=OSError("Fixture disk error.")):
                status, content = self.post(accounts_page.PAGE_PATH, "context_role=unit&context_tokens=275000", origin=origin)
            self.assertEqual((status, json.loads(content)), (503, {"reason": "Max context could not be saved. Fixture disk error."}))
            self.assertEqual(registry.read_text(encoding="utf-8"), saved_text)
            self.assertIs(self.server.accounts_cache, cache)

            status, content = self.post(accounts_page.PAGE_PATH, "context_role=unit&context_tokens=auto", origin=origin)
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved", "window": 0, "notice": ""}))
            self.assertIs(cache.context_saves["unit"], models_registry.AutomaticWindow.AUTO)
            self.assertNotIsInstance(cache.context_saves["unit"], int)

    def test_accounts_post_rejects_an_invalid_context_section_before_writing(self) -> None:
        registry = self.root / "models.conf"
        original = "[compact_windows]\nunit=283800\nworker=broken\n"
        _ = registry.write_text(original, encoding="utf-8")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}), redirect_stderr(StringIO())):
            status, content = self.post(accounts_page.PAGE_PATH, "context_role=unit&context_tokens=275000",
                                        origin=f"http://127.0.0.1:{self.port}")
        self.assertEqual(status, 503)
        self.assertEqual(registry.read_text(encoding="utf-8"), original)
        self.assertIn(b"worker", content)

    def test_accounts_context_save_returns_and_caches_the_reconciled_window(self) -> None:
        from scripts.accounts import accounts

        _ = write_config_fixture(conf.path("accounts"))
        registry = self.root / "models.conf"
        _ = registry.write_text("[compact_windows]\nunit=308000\n", encoding="utf-8")
        reading = accounts.StatusReading((), (), (), timezone.utc, datetime.now(timezone.utc))

        def render() -> accounts_page.AccountsRender:
            return accounts_page.AccountsRender(accounts_page.page(), .1, time.time())

        def reconcile(path: Path, before: str, after: str, description: str, *,
                      edit_latest: Callable[[str], str] | None = None,
                      read_after_failed_publish: bool = False) -> models_registry.SavedRegistry:
            del description, edit_latest, read_after_failed_publish
            self.assertEqual((path, before, after), (registry, "[compact_windows]\nunit=308000\n",
                                                    "[compact_windows]\nunit=308000\n"))
            text = "[compact_windows]\nunit=333k\n"
            _ = path.write_text(text, encoding="utf-8")
            return models_registry.SavedRegistry(text, False, models_registry.RegistryPublication.SHARED)

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts_page, "render_with_facts", side_effect=render),
              patch.object(models_registry, "save_registry", side_effect=reconcile)):
            cache = self.server.accounts_cache
            self.assertIn(b'data-context-value="308000"', cache.get())
            status, content = self.post(accounts_page.PAGE_PATH, "context_role=unit&context_tokens=275000",
                                        origin=f"http://127.0.0.1:{self.port}")
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved", "window": 333000, "notice": ""}))
            self.assertIn(b'data-context-value="333000"', cache.page)

    def test_accounts_context_save_uses_the_registry_after_publication_fails(self) -> None:
        def advance_then_fail(_repository: Path, path: Path, *_arguments: object) -> bool:
            self.assertEqual(models_registry.checked_compact_windows(path.read_text(encoding="utf-8"))["unit"], "308000")
            _ = path.write_text("[compact_windows]\nunit=333000\n", encoding="utf-8")
            raise OSError("Fixture publication error.")

        with patch.dict(os.environ, REVIEW_LINKS_ROOT=str(self.root), MODELS_CONFIG_FILE=str(self.root / "models.conf")):
            status, content = self.post_context_after_failed_publication(advance_then_fail)
            recovered = save_receipts.check(accounts_page.PAGE_PATH, {}, b"context_role=unit&context_tokens=300000",
                                            send_hold.new_hold_id())
            self.assertEqual(recovered, send_hold.Done(cast(dict[str, object], json.loads(content))))
        self.assertEqual((status, json.loads(content)), (200, {
            "state": "saved", "window": 333000,
            "notice": "Max context is saved locally. Publication failed. Fixture publication error.",
        }))
        cache = self.server.accounts_cache
        self.assertEqual(cache.context_saves, {"unit": 333000})
        self.assertIn(b'data-context-value="333000"', cache.page)

    def test_accounts_context_save_confirms_no_window_if_the_registry_read_fails(self) -> None:
        def remove_then_fail(_repository: Path, path: Path, *_arguments: object) -> bool:
            path.unlink()
            raise OSError("Fixture publication error.")

        status, content = self.post_context_after_failed_publication(remove_then_fail)
        registry = self.root / "models.conf"
        reason = "Max context could not be saved. Cannot read the registry after publication failed. "
        self.assertEqual((status, json.loads(content)), (503, {
            "reason": reason + f"[Errno 2] No such file or directory: '{registry}'",
        }))
        cache = self.server.accounts_cache
        self.assertEqual(cache.context_saves, {})
        self.assertIn(b'data-context-value="283800"', cache.page)

    def test_accounts_keeps_a_confirmed_context_save_when_the_next_render_fails(self) -> None:
        from scripts.accounts import accounts

        _ = write_config_fixture(conf.path("accounts"))
        registry = self.root / "models.conf"
        _ = registry.write_text("[compact_windows]\nunit=283800\n", encoding="utf-8")
        reading = accounts.StatusReading((), (), (), timezone.utc, datetime.now(timezone.utc))

        def render() -> accounts_page.AccountsRender:
            return accounts_page.AccountsRender(accounts_page.page(), .1, time.time())

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts_page, "render_with_facts", side_effect=render), redirect_stderr(StringIO())):
            cache = self.server.accounts_cache
            self.assertIn(b'data-context-value="283800"', cache.get())
            status, content = self.post(accounts_page.PAGE_PATH, "context_role=unit&context_tokens=275000",
                                        origin=f"http://127.0.0.1:{self.port}")
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved", "window": 308000, "notice": ""}))
            registry.unlink()
            failed = cache.get()
        self.assertIn(b'data-read-error="The Accounts render failed."', failed)
        self.assertIn(b'data-context-value="308000"', failed)
        self.assertNotIn(b'data-context-value="283800"', failed)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_accounts_second_tab_gets_the_confirmed_context_when_a_read_fails(self) -> None:
        from scripts.accounts import accounts

        _ = write_config_fixture(conf.path("accounts"))
        registry = self.root / "models.conf"
        _ = registry.write_text("[compact_windows]\nunit=283800\n", encoding="utf-8")
        reading = accounts.StatusReading((), (), (), timezone.utc, datetime.now(timezone.utc))
        url = f"http://127.0.0.1:{self.port}{accounts_page.PAGE_PATH}"
        window_value = "return document.querySelector('#context-value-units')?.dataset.contextValue;"

        def render() -> accounts_page.AccountsRender:
            return accounts_page.AccountsRender(accounts_page.page(), .1, time.time())

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(accounts_page, "render_with_facts", side_effect=render), redirect_stderr(StringIO())):
            browser = MarionetteFirefox(self.root.parent)
            self.addCleanup(browser.close)
            with browser.single_origin_page(url, 1366, 768):
                browser.wait_for_load(url)
                first = cast(dict[str, str], browser.command("WebDriver:GetWindowHandle"))["value"]
                second = cast(dict[str, str], browser.command("WebDriver:NewWindow", {"type": "tab"}))["handle"]
                try:
                    _ = browser.command("WebDriver:SwitchToWindow", {"handle": second})
                    _ = browser.command("WebDriver:Navigate", {"url": url})
                    browser.wait_for_load(url)
                    self.assertEqual(browser.script(window_value, []), "283800")
                    _ = browser.command("WebDriver:SwitchToWindow", {"handle": first})
                    self.assertEqual(browser.script(window_value, []), "283800")
                    saved = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript", {"args": [], "script": """
const done=arguments[0];
fetch(location.pathname,{method:'POST',body:new URLSearchParams({context_role:'unit',context_tokens:'275000'})})
 .then(response=>response.json()).then(done,error=>done(String(error)));
"""}))
                    self.assertEqual(saved["value"], {"state": "saved", "window": 308000, "notice": ""})
                    registry.unlink()
                    _ = browser.command("WebDriver:SwitchToWindow", {"handle": second})
                    refreshed = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript", {"args": [], "script": """
const done=arguments[0], view=document.querySelector('[data-accounts]');
const observer=new MutationObserver(()=>{
 if(view.isConnected) return;
 observer.disconnect();clearTimeout(deadline);
 done(document.querySelector('#context-value-units')?.dataset.contextValue);
});
const deadline=setTimeout(()=>{observer.disconnect();done('No Accounts refresh.');},5000);
observer.observe(view.parentElement,{childList:true});
dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
"""}))
                    self.assertEqual(refreshed["value"], "308000")
                finally:
                    _ = browser.command("WebDriver:SwitchToWindow", {"handle": second})
                    _ = browser.command("WebDriver:CloseWindow")
                    _ = browser.command("WebDriver:SwitchToWindow", {"handle": first})

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_accounts_repeats_an_action_after_a_lost_reply_and_does_it_one_time(self) -> None:
        from scripts.accounts import accounts, next_moves
        from scripts.agents import stop_resume
        from scripts.review_links.test_accounts_page import sort_reading

        for name in ("accounts", "machines"):
            _ = write_config_fixture(conf.path(name))
        batch, member = "b" * 32, "c278a59b-8f28-4b73-9e28-32dbfca17648"
        entries = [next_moves.new_next_move("units", percent, "claude2") for percent in (9, 4)]
        first, second = entries
        url = f"http://127.0.0.1:{self.port}{accounts_page.PAGE_PATH}"

        def remove_first(_group: str, _position: object) -> None:
            _ = entries.pop(0)

        def render() -> accounts_page.AccountsRender:
            return accounts_page.AccountsRender(accounts_page.page(), .1, time.time())

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts, "read_status", return_value=sort_reading()),
              patch.object(accounts_page, "render_with_facts", side_effect=render),
              patch.object(next_moves, "read_next_moves", side_effect=lambda: tuple(entries)),
              patch.object(next_moves, "remove_next_move", side_effect=remove_first) as remove,
              patch.object(next_moves, "cancel_profile_next_move") as cancel,
              patch.object(moves, "clear_moves", return_value=1) as clear,
              patch.object(accounts, "claude_account_dir", return_value=self.root / ".claude1"),
              patch.object(accounts, "stored_hand_move_capacity_refusal", return_value=None),
              patch.object(moves, "read_tracked_move", return_value=Mock()),
              patch.object(stop_resume, "detach", return_value=self.root / "move.log") as start,
              patch.object(stop_resume, "start_console_retry", return_value=stop_resume.ConsoleRetryStarted()) as retry,
              patch.object(accounts, "stop_group_move", return_value="") as stop,
              redirect_stderr(StringIO())):
            browser = MarionetteFirefox(self.root.parent)
            self.addCleanup(browser.close)
            with browser.single_origin_page(url, 1366, 768):
                browser.wait_for_load(url)
                shown = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript", {"args": [batch, member], "script": """
const [batch,member,done]=arguments, realFetch=window.fetch, lost=new Set(), sent=[];
window.fetch=async(path,options)=>{
 const response=await realFetch(path,options);
 if(options?.method==='POST' && new URL(path,location.href).pathname===location.pathname){
  const body=String(options.body);
  sent.push(body);
  // The server did the action. The page loses the first reply.
  if(!lost.has(body)){lost.add(body);throw new TypeError('The reply is lost.');}
 }
 return response;
};
const view=document.querySelector('[data-accounts]');
view.insertAdjacentHTML('beforeend','<ul><li><button data-cancel-profile-next="timed-fixture">Cancel move</button></li></ul>');
const press=data=>{
 const button=document.createElement('button');
 Object.assign(button.dataset,data);document.body.append(button);button.click();button.remove();
};
view.querySelector('[data-cancel-profile-next]').click();
press({clearMove:'all'});
press({stopMove:'units'});
press({moveBack:batch});
press({retryMove:batch,moveMember:member});
const dialog=document.querySelector('[data-move-dialog]');
const end=performance.now()+20000;
const until=async ready=>{while(performance.now()<end && !ready()) await new Promise(resolve=>setTimeout(resolve,20));};
const choose=async(group,target,when)=>{
 document.querySelector('[data-next-button][data-move-group='+group+']').click();
 await until(()=>dialog.open);
 dialog.querySelector('[name=target][value="'+target+'"]').click();
 if(when) dialog.querySelector('[name=when][value='+when+']').click();
 dialog.querySelector('[data-move-submit]').click();
 await until(()=>!dialog.querySelector('form').hasAttribute('aria-busy'));
};
(async()=>{
 await choose('units','');
 await choose('showrunners','claude1','now');
 while(performance.now()<end && (sent.length<14 || Object.keys(localStorage).some(key=>key.startsWith('console-save:'))))
  await new Promise(resolve=>setTimeout(resolve,20));
 const failures=[...document.querySelectorAll('[data-color-save-error],#moves-clear-failure,[data-queued-profile-error]')]
  .filter(line=>!line.hidden && line.textContent).map(line=>line.textContent);
 done({open:dialog.open,lost:lost.size,failures,kept:Object.keys(localStorage).filter(key=>/^console-(save|refused):/.test(key))});
})().catch(error=>done(String(error)));
"""}))["value"]
        self.assertEqual(shown, {"open": False, "lost": 7, "failures": [], "kept": []})
        remove.assert_called_once_with("units", next_moves.FIRST_GROUP_POSITION)
        self.assertEqual(entries, [second], first)
        clear.assert_called_once_with(None)
        self.assertEqual({call.args[1] for call in cancel.call_args_list}, {"timed-fixture"})
        stop.assert_called_once_with("units")
        retry.assert_called_once_with(batch, member)
        self.assertEqual(sorted(call.args[0] for call in start.call_args_list),
                         [["console-group-move", "showrunners", "claude1"], ["console-move-back", batch]])

    def test_a_restart_does_not_run_an_accounts_action_a_second_time(self) -> None:
        self.server.verified_tailscale_address = self.server.bound_address
        path, origin = accounts_page.PAGE_PATH, f"http://{self.server.bound_address}:{self.port}"
        bodies = (b"group=units&clear=first", b"group=units&move_now=claude2", b"clear_moves=stop%2Funits",
                  b"clear_moves=back%2F" + b"b" * 32, b"retry_move=" + b"b" * 32 + b"&member=fixture")
        for body in bodies:
            with self.subTest(body=body), patch.object(serve.ReviewLinksHandler, "accounts_post") as post:
                self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
                key = self.server.send_holds.hold(path, {"Origin": origin, "Content-Type": "application/x-www-form-urlencoded"},
                                                  body, 0, immediate=True)["hold"]
                stored = self.server.root / send_hold.HOLD_FOLDER / f"{key}.json"
                _ = stored.write_text(json.dumps({**cast(dict[str, object], json.loads(stored.read_text())), "state": "applying"}))
                restarted = serve.StudioSendHolds(self.server.root / send_hold.HOLD_FOLDER,
                                                  send_hold.replay_to(self.server.bound_address, self.port))
                restarted.recover()
                result = restarted.result(key, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(result, send_hold.HeldResponse), result
                self.assertEqual((result.status, json.loads(result.body)), (409, {"reason": accounts_page.UNFINISHED_ACTION, "fault": True}))
                self.assertTrue(restarted.stop_when_idle(TEST_HANG_GUARD_SECS))
                post.assert_not_called()

    def test_a_repeat_of_a_running_accounts_action_waits_for_it_and_other_saves_continue(self) -> None:
        path, origin = accounts_page.PAGE_PATH, f"http://127.0.0.1:{self.port}"
        bodies = {"move_group_now": "group=units&move_now=claude2", "stop_move": "clear_moves=stop%2Funits",
                  "move_back": "clear_moves=back%2F" + "b" * 32}
        next_move = "group=units&to=claude2&percent=5&measure=fable"
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(send_hold, "result_wait", return_value=.05),
              patch.object(accounts_page, "save_next_move_settings", return_value=accounts_page.Saved()) as save,
              ThreadPoolExecutor(max_workers=1) as workers):
            for name, body in (*bodies.items(), ("retry_account_move", "retry_move=" + "b" * 32 + "&member=fixture")):
                entered, release = threading.Event(), threading.Event()

                def run(*_arguments: str, entered: threading.Event = entered,
                        release: threading.Event = release) -> accounts_page.Saved:
                    entered.set()
                    self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
                    return accounts_page.Saved()

                headers = {send_hold.REQUEST_HEADER: send_hold.new_hold_id()}
                save.reset_mock()
                with (self.subTest(action=name),
                      patch.object(accounts_page if name in bodies else serve, name, side_effect=run) as action):
                    first = workers.submit(self.post, path, body, origin=origin, headers=headers)
                    try:
                        self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                        status, content = self.post(path, body, origin=origin, headers=headers)
                        self.assertEqual((status, cast(dict[str, object], json.loads(content))["hold"]),
                                         (202, headers[send_hold.REQUEST_HEADER]))
                        self.assertEqual(self.post(path, next_move, origin=origin)[0], 200)
                        save.assert_called_once()
                    finally:
                        release.set()
                    self.assertEqual(first.result(TEST_HANG_GUARD_SECS)[0], 200)
                    status, content = self.post(path, body, origin=origin, headers=headers)
                    self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
                    action.assert_called_once()

    def test_a_failed_accounts_action_is_final_also_when_the_server_sends_it_again(self) -> None:
        self.server.verified_tailscale_address = self.server.bound_address
        path, origin = accounts_page.PAGE_PATH, f"http://{self.server.bound_address}:{self.port}"
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value=self.server.bound_address))
        reason, retry = "The fixture failed.", moves.MoveRetryRefusal.ALREADY_ON_TARGET.value
        failed = accounts_page.SaveFailed(reason)
        cases = ((accounts_page, "move_group_now", "group=units&move_now=claude2", failed, accounts_page.MOVE_NOT_STARTED),
                 (accounts_page, "stop_move", "clear_moves=stop%2Funits", failed, reason),
                 (accounts_page, "move_back", "clear_moves=back%2F" + "b" * 32, failed, reason),
                 (accounts_page, "clear_next_move", "group=units&clear=first", failed, reason),
                 (serve, "retry_account_move", "retry_move=" + "b" * 32 + "&member=fixture",
                  accounts_page.SaveFailed(retry), retry))
        for module, name, body, result, shown in cases:
            with (self.subTest(action=name), patch.object(module, name, return_value=result) as action,
                  redirect_stderr(StringIO())):
                headers = {"Host": f"{self.server.bound_address}:{self.port}", "Origin": origin,
                           "Content-Type": "application/x-www-form-urlencoded"}
                hold = self.server.send_holds.hold(path, headers, body.encode(), 0, immediate=True)["hold"]
                reply = self.server.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(reply, send_hold.HeldResponse), reply
                self.assertEqual((reply.status, json.loads(reply.body)), (409, {"reason": shown, "fault": True}))
                action.assert_called_once()
                action.reset_mock()
                status, content = self.post(path, body, origin=origin)
                self.assertEqual((status, json.loads(content)), (409, {"reason": shown, "fault": True}))
                action.assert_called_once()

    def test_accounts_post_clears_moves_from_this_console_only(self) -> None:
        origin = f"http://127.0.0.1:{self.port}"
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts_page, "clear_moves", return_value=accounts_page.Saved()) as clear):
            status, _ = self.post(accounts_page.PAGE_PATH, "clear_moves=all")
            self.assertEqual(status, 403)
            clear.assert_not_called()
            cache = self.server.accounts_cache
            status, content = self.post(accounts_page.PAGE_PATH, "clear_moves=all", origin=origin)
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
            self.assertIsNot(self.server.accounts_cache, cache)
            clear.assert_called_once_with("all")
            clear.return_value = accounts_page.Refused("A running move cannot be cleared.")
            status, content = self.post(accounts_page.PAGE_PATH, f"clear_moves={'a' * 32}", origin=origin)
        self.assertEqual((status, json.loads(content)), (400, {"reason": "A running move cannot be cleared."}))

    def test_accounts_post_clears_100_finished_role_moves_through_the_shown_time(self) -> None:
        origin = f"http://127.0.0.1:{self.port}"
        profile = dict(family="claude", model="opus", effort="high")
        inputs = moves.profile_submission_inputs(moves.ProfileMoveScope("test"), moves.ProfileMoveTarget("opus", "high"))

        def finish(request: str, observed: str = "claude6") -> str:
            member = dict(member="impl", owner="worker", account="claude6", actual_profile=profile, profile=profile,
                          eligible=True, reason="", revision="rev", operation_id=request, status="preview")
            report = dict(role="test", request_id=request, preview_id="preview", source="test", eligible=True,
                          reason="", actual_profile=profile, profile=profile, account="claude6", revision="rev", members=[member])
            with moves.claim_profile_submission(request, inputs, "preview", json.dumps(report)) as saved:
                member.update(status="confirmed", observed_profile=profile, observed_account=observed)
                moves.finish_profile_submission(saved, json.dumps({**report, "status": "confirmed"}))
                return "role:" + saved.log_id

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(moves, "store_file", return_value=self.root / "history" / "store")):
            _ = finish("unproved", "claude3")
            for index in range(99):
                _ = finish(str(index))
            _, history = console._move_receipts({})  # pyright: ignore[reportPrivateUsage]
            page = accounts_page.role_move_history(history, timezone.utc, {})
            self.assertEqual(page.count("data-move-row="), 100)
            [action] = [match[1] for match in re.finditer(r'data-clear-move="(role:all:[0-9]+)"', page)]
            later = finish("later")
            body = urlencode({"clear_moves": action})
            self.assertLessEqual(len(body), 4096)
            status, content = self.post(accounts_page.PAGE_PATH, body, origin=origin)
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
            records = list(moves.profile_submissions())
            self.assertEqual(len(records), 101)
            self.assertEqual({"role:" + row.log_id for row in records if row.cleared_order_ns is None}, {later})

    def test_accounts_post_reads_login_dates_once_and_refuses_a_busy_lock(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "login_sitting_machine=natedev\n")
        state_path = self.root / "login_sittings.json"
        local_end = login_sittings.LoginEnd("natedev", "claude1", datetime(2026, 12, 28, tzinfo=timezone.utc))
        local = Mock(return_value=(local_end,))
        read_now = partial(login_sittings.read_now, state_path=state_path, machine=lambda: "natedev",
                           read_local=local)

        def run_reader(argv: tuple[str, ...], *, capture_output: bool, timeout: float,
                       check: bool) -> subprocess.CompletedProcess[bytes]:
            self.assertEqual(argv[-2:], ("scripts.accounts.login_sittings", "read-now"))
            self.assertTrue(capture_output)
            self.assertFalse(check)
            self.assertEqual(timeout, conf.read("review_links").number("accounts_page_seconds"))
            status = login_sittings.main(["read-now"], StringIO())
            return subprocess.CompletedProcess(argv, status, b"", b"")

        origin = f"http://127.0.0.1:{self.port}"
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(remote, "this_machine", return_value="natedev"),
              patch.object(login_sittings, "read_now", new=read_now),
              patch.object(subprocess, "run", side_effect=run_reader)):
            with locked_history(state_path.with_suffix("")) as lock:
                self.assertIsInstance(lock, IntervalHistory)
                status, content = self.post(accounts_page.PAGE_PATH, "read_logins=now", origin=origin)
                self.assertEqual((status, json.loads(content)), (400, {"reason": "A login date read is in progress."}))
                self.assertFalse(state_path.exists())
                local.assert_not_called()
            cache = self.server.accounts_cache
            status, content = self.post(accounts_page.PAGE_PATH, "read_logins=now", origin=origin)
        self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
        self.assertIsNot(self.server.accounts_cache, cache)
        self.assertEqual(login_sittings.load_state(state_path, "natedev").local, (local_end,))
        local.assert_called_once_with("natedev")

    def test_accounts_post_returns_live_credit_use_after_a_tune_failure(self) -> None:
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            for live, expected in (
                (agent_accounts.CreditsOn(), {"credit_use": True}),
                (agent_accounts.CreditsOff(), {"credit_use": False}),
                (conf.UnavailableValue("The setting is unavailable."), {}),
            ):
                with (self.subTest(live=live), patch.object(accounts_page, "save_credit_use",
                        return_value=accounts_page.CreditUseSaveFailed("Fixture failure.", live))):
                    status, content = self.post(accounts_page.PAGE_PATH, "credit_account=codex2&credit_use=on")
                    self.assertEqual((status, json.loads(content)), (503, {"reason": "Fixture failure.", **expected}))

    def test_accounts_post_refuses_a_mixed_credit_and_color_request(self) -> None:
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts_page, "save_credit_use") as credit, patch.object(accounts_page, "save_color") as color):
            status, content = self.post(accounts_page.PAGE_PATH,
                "credit_account=codex2&credit_use=off&key=account.codex2&value=%23123456")
        self.assertEqual((status, json.loads(content)), (400, {"reason": "Send one Accounts action with its required fields."}))
        credit.assert_not_called()
        color.assert_not_called()

    def test_accounts_color_rejects_an_unpublished_host_before_tune(self) -> None:
        tune = Mock(return_value=subprocess.CompletedProcess((), 0, "", ""))
        body = "key=role.worker&value=%23af875f"
        host = f"other.invalid:{self.port}"
        with (patch.object(self.server, "verified_tailscale_address", self.server.bound_address),
              patch.dict(os.environ, {"REVIEW_LINKS_HOST": ""}),
              patch.object(console_tune, "subprocess", Mock(wraps=subprocess, run=tune))):
            status, _ = self.post(accounts_page.PAGE_PATH, body, headers={"Host": host, "Origin": f"http://{host}"})
            self.assertEqual(status, 403)
            tune.assert_not_called()
            status, content = self.post(accounts_page.PAGE_PATH, body)
            self.assertEqual((status, json.loads(content)), (200, {"state": "saved"}))
            tune.assert_called_once()

    def test_scheduled_run_logs_return_service_output_for_a_known_timer(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        at = int(now.timestamp()) * 1_000_000
        timer = TimerFixture((SYNC,))
        timer.journal.extend(journal_run(SYNC, 1, now - timedelta(minutes=10)))
        path = f"{scheduled_runs.LOG_PATH}?timer={SYNC}.timer&at={at}&before={at}&limit=2"
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(scheduled_runs, "subprocess", Mock(wraps=subprocess, run=timer.run))):
            self.assertEqual(self.request(path, method="POST").status, 405)
            self.assertEqual(self.request(path, method="HEAD").status, 405)
            self.assertEqual(self.request(path, headers={"Origin": "http://other.invalid"}).status, 403)
            self.assertEqual(timer.commands, [])
            reply = self.request(path)
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual(reply.headers.get("cache-control"), "no-store")
        page = cast(scheduled_runs.LogPage, json.loads(reply.body))
        self.assertEqual([run["id"] for run in page["runs"]], [f"{1:032x}"])
        self.assertIn("--- production/test_fixture_1.py exit=0 ---", "\n".join(page["runs"][0]["lines"]))
        self.assertIsNone(page["before"])

    def test_scheduled_run_logs_refuse_unknown_timers_and_invalid_bounds(self) -> None:
        at = int(time.time()) * 1_000_000
        timer = TimerFixture(())
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(scheduled_runs, "subprocess", Mock(wraps=subprocess, run=timer.run))):
            for name, before, limit in (
                ("unknown.timer", at, 2),
                (f"{SYNC}.timer", at + 1, 2),
                (f"{SYNC}.timer", "../journal", 2),
                (f"{SYNC}.timer", at, 11),
            ):
                with self.subTest(timer=name, before=before, limit=limit):
                    query = urlencode({"timer": name, "at": at, "before": before, "limit": limit})
                    reply = self.request(f"{scheduled_runs.LOG_PATH}?{query}")
                    self.assertEqual(reply.status, 400, reply.body)
            self.assertEqual(timer.commands, [])
            reply = self.request(f"{scheduled_runs.LOG_PATH}?timer={SYNC}.timer&at={at}&before={at}&limit=2")
        self.assertEqual(reply.status, 400, reply.body)
        self.assertEqual(json.loads(reply.body), {"error": "Unknown scheduled timer."})
        self.assertEqual(len(timer.commands), 1)
        self.assertEqual(timer.commands[0][0], "systemctl")

    def test_scheduled_run_logs_return_the_next_ten_older_invocations(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        at = int(now.timestamp()) * 1_000_000
        timer = TimerFixture((SYNC,))
        for invocation in range(1, 14):
            timer.journal.extend(journal_run(SYNC, invocation, now - timedelta(hours=14 - invocation)))
        path = f"{scheduled_runs.LOG_PATH}?timer={SYNC}.timer&at={at}"
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(scheduled_runs, "subprocess", Mock(wraps=subprocess, run=timer.run))):
            newest = self.request(f"{path}&before={at}&limit=2")
            self.assertEqual(newest.status, 200, newest.body)
            first = cast(scheduled_runs.LogPage, json.loads(newest.body))
            self.assertEqual([run["id"] for run in first["runs"]], [f"{n:032x}" for n in (13, 12)])
            older = self.request(f"{path}&before={first['before']}&limit=10")
        self.assertEqual(older.status, 200, older.body)
        second = cast(scheduled_runs.LogPage, json.loads(older.body))
        self.assertEqual([run["id"] for run in second["runs"]], [f"{n:032x}" for n in range(11, 1, -1)])
        self.assertLess(second["runs"][0]["end"], first["runs"][-1]["end"])
        limits = [arg for cmd in timer.commands if "--reverse" in cmd for arg in cmd if arg.startswith("--lines=")]
        self.assertEqual(limits, ["--lines=2", "--lines=10"])

    def test_builds_move_requires_the_owner_origin_token_and_bounded_body(self) -> None:
        from scripts.build_queue import admission_client, admission_protocol as admission, admission_records as records

        configuration = self.root / "queue-move-conf"
        configuration.mkdir()
        _ = write_config_fixture(configuration / "build_queue.conf",
            "move_timeout_seconds=3\nmove_request_bytes=512\nmove_highlight_seconds=2\n")
        _ = write_config_fixture(configuration / "review_links.conf",
            "undo_seconds=7\npage_request_timeout_seconds=9\nframe_retry_seconds=0.5\n")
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
                           return_value=admission.QueueMoveConflict(line, "That step left the queue.")) as move):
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
            self.assertEqual(json.loads(token.body),
                             {"token": self.server.new_item_token, "highlight_seconds": 2, "undo_seconds": 7,
                              "reply_seconds": 9, "repeat_seconds": 0.5})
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
            self.assertIn(b'"reason": "That step left the queue."', reply)
            move.assert_called_once_with(request, 3)
            move.reset_mock()
            status, _ = self.post(serve.QUEUE_MOVE_PATH, json.dumps(undo_content), origin=origin, headers=headers)
            self.assertEqual(status, 409)
            move.assert_called_once_with(undo, 3)
            # List 944: the answer time tells the page which readings hold the move.
            move.return_value = admission.QueueMoved(request.row_id, line, 2, 1)
            before = time.time()
            status, reply = self.post(serve.QUEUE_MOVE_PATH, body, origin=origin, headers=headers)
            self.assertEqual(status, 200)
            answered = cast(dict[str, object], json.loads(reply))["answered_at"]
            assert isinstance(answered, float)
            self.assertGreaterEqual(answered, before)
            move.return_value = admission.Refused("The move is invalid.")
            status, reply = self.post(serve.QUEUE_MOVE_PATH, body, origin=origin, headers=headers)
            self.assertEqual((status, json.loads(reply)), (400, {"reason": "The move is invalid."}))
            self.assertEqual(self.server.send_holds.active_bodies(serve.QUEUE_MOVE_PATH), ())

    def test_build_kill_requires_origin_operator_token_and_valid_words(self) -> None:
        settings = self.root.parent / "kill-config"
        settings.mkdir()
        _ = write_config_fixture(settings / "review_links.conf",
                                 "page_refresh_seconds=17\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(settings)})))
        origin = f"http://127.0.0.1:{self.port}"
        token = self.server.new_item_token
        run = kill_action.OutsideKillCandidate(17, "123", "check")
        target = kill_action.OutsideKillTarget(run, kill_action.OutsideCommandTree(), staff.StaffId("fixture"),
                                              "fixture, worker", "fixture", "worker")
        reference = run.reference
        targets = {reference: target}
        actions = kill_action.KillActions(self.root, lambda _: targets)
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
              patch.object(kill_action, "live_merge_targets", return_value={}),
              patch.object(kill_action, "live_ci_targets", return_value={}),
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
                (origin, {**form, "words": "\0"}, 400),
            ):
                with self.subTest(origin=sent_origin, status=expected):
                    self.assertEqual(self.post(kill_action.PATH, urlencode(values), origin=sent_origin)[0], expected)
            stop.assert_not_called()
            status, body = self.post(kill_action.PATH, urlencode(form), origin=origin)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"result": result})
            stop.assert_called_once_with(reference, handle, form["words"], 0, stored=False)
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

    def test_build_kill_waits_for_undo_and_undo_keeps_the_run(self) -> None:
        """List 281: a confirmed Kill waits for the Undo time. Undo stops it; undo_seconds 0 sends it at once."""
        _ = write_config_fixture(conf.path("review_links"),
                                 "undo_seconds=1\n")
        reference, handle = "a" * 64, "b" * 64
        form = urlencode({"token": self.server.new_item_token, "reference": reference, "handle": handle,
                          "words": "Use the next slot.", "kill_number": "0"}).encode()
        marked = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
        result = {"reference": reference, "kill_number": 1, "stop": "Stopped"}
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "builds_operator", return_value=False) as operator,
              patch.object(send_hold, "RELEASE_GRACE_SECONDS", 0.0),
              patch.object(self.server.kill_actions, "stop", return_value=result) as stop):
            self.assertEqual(self.held_http("POST", kill_action.PATH, form, headers=marked)[:2], (403, ""))
            self.assertEqual(self.hold_states(), [])
            operator.return_value = True
            status, hold, fields = self.held_http("POST", kill_action.PATH, form, headers=marked)
            self.assertEqual((status, hold, fields["seconds"]), (202, "held", 1), fields)
            self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{fields['hold']}/undo")[:1], (200,))
            time.sleep(1.5)
            stop.assert_not_called()
            status, hold, fields = self.held_http("POST", kill_action.PATH, form, headers=marked)
            self.assertEqual((status, hold), (202, "held"))
            # The operator and token checks ran when the hold started. The replay from this server does not repeat them.
            operator.return_value = False
            with patch.object(self.server, "new_item_token", "token-of-a-later-start"):
                status, hold, answer = self.held_result(f"{send_hold.HOLD_PATH}/{fields['hold']}")
            self.assertEqual((status, hold, answer), (200, "", {"result": result}))
            stop.assert_called_once_with(reference, handle, "Use the next slot.", 0, stored=True)
            # A replay without a valid proof is refused.
            replay = {"Content-Type": "application/x-www-form-urlencoded", send_hold.REPLAY_HEADER: "1",
                      send_hold.REPLAY_PROOF_HEADER: f"{fields['hold']}.wrong"}
            self.assertEqual(self.held_http("POST", kill_action.PATH, form, headers=replay)[:1], (409,))
            stop.assert_called_once()
            operator.return_value = True
            _ = write_config_fixture(conf.path("review_links"),
                                     "undo_seconds=0\n")
            self.assertEqual(self.held_http("POST", kill_action.PATH, form, headers=marked),
                             (200, "", {"result": result}))
            self.assertEqual(stop.call_count, 2)

    def test_build_kill_keeps_a_settled_result_when_the_recent_results_expire(self) -> None:
        self.check_listed_kill_after_expiry(read_before_expiry=True)

    def test_build_kill_first_read_after_expiry_returns_the_listed_record(self) -> None:
        self.check_listed_kill_after_expiry(read_before_expiry=False)

    def test_build_kill_refuses_a_stale_kill_number_after_an_unconfirmed_stop(self) -> None:
        origin = f"http://127.0.0.1:{self.port}"
        run = kill_action.OutsideKillCandidate(17, "123", "check")
        target = kill_action.OutsideKillTarget(run, kill_action.OutsideCommandTree(), staff.StaffId("fixture"),
                                              "fixture, worker", "fixture", "worker")
        actions = kill_action.KillActions(self.root, lambda _: {run.reference: target})
        queued = "a" * 64
        self.publish_kill_rows(queued, outside=(run.reference,))
        form = {"token": self.server.new_item_token, "reference": run.reference,
                "handle": actions.handle(target), "words": "", "kill_number": "0"}
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "builds_operator", return_value=True),
              patch.object(self.server, "kill_actions", actions),
              patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "live_merge_targets", return_value={}),
              patch.object(kill_action, "live_ci_targets", return_value={}),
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
        for platform, prefix, user, tags, local_tags, allowed in (
            ("linux", ["tailscale"], 52, (), (), True),
            ("linux", ["tailscale"], 53, (), (), False),
            ("linux", ["tailscale"], 52, ("tag:shared",), (), False),
            ("linux", ["tailscale"], 52, (), ("tag:shared",), False),
            ("darwin", ["tailscale", "--socket=/var/run/tailscaled.socket"], 52, (), (), True),
        ):
            with (self.subTest(platform=platform, user=user, tags=tags, local_tags=local_tags),
                  patch.object(sys, "platform", platform)):
                whois = [*prefix, "whois", "--json", "--proto=tcp", "100.64.0.17:43210"]
                status = [*prefix, "status", "--json"]
                remote = subprocess.CompletedProcess(whois, 0, json.dumps(
                    {"Node": {"Tags": tags}, "UserProfile": {"ID": user, "LoginName": "fixture"}}))
                local = subprocess.CompletedProcess(status, 0, json.dumps(
                    {"Self": {"UserID": 52, "Tags": local_tags}}))
                with patch.object(subprocess, "run", side_effect=(remote, local)) as run:
                    self.assertIs(serve.builds_operator(peer), allowed)
                self.assertEqual(run.call_args_list[0].args[0], whois)
                self.assertEqual(run.call_count, 1 if tags else 2)
                if not tags:
                    self.assertEqual(run.call_args_list[1].args[0], status)

    def test_console_tune_requires_the_origin_and_token(self) -> None:
        key = "faster_box_max_cost_ratio"
        setting = console_tune.TunableSetting("console_tune_test", "AWS",
            Decimal("1.00"), Decimal("3.00"), Decimal("0.05"))
        origin = f"http://127.0.0.1:{self.port}"
        form = {"page": "aws", "key": key, "value": "1.50"}
        with (patch.dict(console_tune.SETTINGS, {("aws", key): setting}, clear=True),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(subprocess, "run") as publish):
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

    def test_aws_quota_amounts_save_needs_the_token_and_writes_whole_numbers(self) -> None:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        origin = f"http://127.0.0.1:{self.port}"
        document = {"version": 1, "amounts": {"standard": {"eu-north-1": 256, "eu-south-2": 256}, "gpu": {}}}
        form = {"amounts": json.dumps(document)}
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(quota_amounts, "configured_directory", return_value=folder),
              patch.object(aws_page, "publish_configured", return_value=0) as publish):
            token_reply = self.request(serve.QUOTA_AMOUNTS_PATH)
            token = cast(dict[str, str], json.loads(token_reply.body))["token"]
            for sent_origin, fields in (("", {**form, "token": token}), (origin, {**form, "token": "wrong"})):
                with self.subTest(origin=sent_origin):
                    status, _ = self.post(serve.QUOTA_AMOUNTS_PATH, urlencode(fields), origin=sent_origin)
                    self.assertEqual(status, 403)
            broken = {"version": 1, "amounts": {"standard": {"eu-north-1": 25.5}, "gpu": {}}}
            status, _ = self.post(serve.QUOTA_AMOUNTS_PATH,
                                  urlencode({"amounts": json.dumps(broken), "token": token}), origin=origin)
            self.assertEqual(status, 400)
            self.assertFalse((folder / quota_amounts.FILE_NAME).exists())
            publish.assert_not_called()
            status, body = self.post(serve.QUOTA_AMOUNTS_PATH, urlencode({**form, "token": token}), origin=origin)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"amounts": document["amounts"]})
            self.assertEqual(quota_amounts.read(folder), document["amounts"])
            publish.assert_called_once_with(notice_sender=aws_reads.send_notice)

    def test_aws_image_read_requires_the_origin_and_one_read_action(self) -> None:
        path = serve.AWS_IMAGE_READ_PATH
        origin = f"http://127.0.0.1:{self.port}"
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(aws_page, "read_images_now", side_effect=OSError("Private diagnostic")) as publish):
            self.assertEqual(self.request(path).status, 404)
            for sent_origin in ("", "http://wrong.invalid"):
                with self.subTest(origin=sent_origin):
                    status, _ = self.post(path, "read_images=now", origin=sent_origin)
                    self.assertEqual(status, 403)
            for request, body, headers in (
                (path + "?read_images=now", "read_images=now", {}),
                (path, "read_images=now", {"Content-Type": "text/plain"}),
                (path, "read_images=later", {}),
                (path, "read_images=now&read_images=now", {}),
            ):
                with self.subTest(request=request, body=body, headers=headers):
                    status, _ = self.post(request, body, origin=origin, headers=headers)
                    self.assertEqual(status, 400)
            publish.assert_not_called()
            status, response = self.post(path, "read_images=now", origin=origin)
            self.assertEqual((status, json.loads(response)["state"]), (202, "reading"))
            _ = self.server.image_read.result(TEST_HANG_GUARD_SECS)
            publish.assert_called_once_with()
            reply = self.request(path + "?status=1")
            self.assertEqual(json.loads(reply.body), {"state": "failed", "failed_regions": [], "last_read_at": ""})

    def test_aws_image_read_joins_a_slow_read_and_reports_failed_regions(self) -> None:
        path = serve.AWS_IMAGE_READ_PATH
        origin = f"http://127.0.0.1:{self.port}"
        stamp = "2026-12-01T12:00:00+00:00"

        def slow_read(*_args: object, **_options: object) -> aws_page.ImageStorageData:
            _ = threading.Event().wait(2)
            return {"last_read_at": stamp, "last_read_label": stamp, "periods": {}, "rows": [],
                    "errors": [{"region": region, "text": "Unavailable"} for region in ("us-east-2", "eu-west-1")]}

        with (self.bounded_aws_publish(), patch.object(aws_page, "image_storage", side_effect=slow_read) as read):
            for _ in range(2):
                start = time.monotonic()
                status, body = self.post(path, "read_images=now", origin=origin)
                self.assertLess(time.monotonic() - start, 0.5)
                self.assertEqual((status, json.loads(body)["state"]), (202, "reading"))
            self.assertEqual(json.loads(self.request(path + "?status=1").body)["state"], "reading")
            _ = self.server.image_read.result(TEST_HANG_GUARD_SECS)
            read.assert_called_once()
            self.assertTrue(read.call_args.kwargs["force"])
            self.assertEqual(json.loads(self.request(path + "?status=1").body),
                             {"state": "failed", "last_read_at": stamp, "failed_regions": ["us-east-2", "eu-west-1"]})

    def test_aws_read_now_publishes_with_bounded_history_reads(self) -> None:
        origin = f'http://127.0.0.1:{self.port}'
        with self.bounded_aws_publish() as page:
            status, body = self.post(serve.AWS_IMAGE_READ_PATH, 'read_images=now', origin=origin)
            self.assertEqual((status, json.loads(body)['state']), (202, 'reading'))
            result = self.server.image_read.result(TEST_HANG_GUARD_SECS)
            self.assertEqual(result.state, serve.ImageReadState.DONE)
            self.assertTrue(result.last_read_at)
            self.assertIn(result.last_read_at, page.read_text())
        self.assertIn('"code": "AuthFailure"', page.read_text())

    def test_aws_quota_save_publishes_with_bounded_history_reads(self) -> None:
        origin = f'http://127.0.0.1:{self.port}'
        amounts = {'standard': {'us-east-2': 256}, 'gpu': {}}
        with self.bounded_aws_publish() as page:
            token = self.server.new_item_token
            form = urlencode({'token': token, 'amounts': json.dumps({'version': 1, 'amounts': amounts})})
            status, body = self.post(serve.QUOTA_AMOUNTS_PATH, form, origin=origin)
        self.assertEqual((status, json.loads(body)), (200, {'amounts': amounts}))
        self.assertIn('"code": "AuthFailure"', page.read_text())
        self.assertIn('"quota_amounts": {"standard": {"us-east-2": 256}', page.read_text())

    def test_machines_tune_saves_only_existing_lane_settings_and_returns_the_live_value(self) -> None:
        document = "build_targets"
        config = conf.path(document)
        key = "lanes.natedev.hana.gpu_tests"
        cloud_key = "lanes.claude-aws.claude_commands"
        initial = f"# whole: 1..\n{key}=4\n# whole: 1..\n{cloud_key}=8\n"
        _ = config.write_text(initial, encoding="utf-8")
        self.addCleanup(config.unlink, missing_ok=True)
        origin = f"http://127.0.0.1:{self.port}"

        def save(args: tuple[str, ...], **_options: object) -> subprocess.CompletedProcess[str]:
            if args[5] == "5":
                return subprocess.CompletedProcess(args, console_tune.BuildSaveExit.CONFLICT, stdout="3 123.0")
            _ = config.write_text(initial.replace(f"{key}=4", f"{key}=3"), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, stdout="")

        form = {"page": "machines", "key": key, "value": "3", "shown_value": "4"}
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(subprocess, "run", side_effect=save) as publish):
            reply = self.request(console_tune.PAGE_PATH)
            self.assertEqual(reply.status, 200)
            token = cast(dict[str, str], json.loads(reply.body))["token"]
            for fields, expected in ((form, 403), ({**form, "token": token, "value": "0"}, 400),
                    ({**form, "token": token, "key": "max_runs.natedev.bevy_brp"}, 400),
                    ({**form, "token": token, "key": "lanes.natedev.bevy_brp"}, 400),
                    ({**form, "token": token, "key": "gpu_test_slots"}, 400),
                    ({**form, "token": token, "key": "gpu_test_repositories"}, 400)):
                status, _ = self.post(console_tune.PAGE_PATH, urlencode(fields), origin=origin)
                self.assertEqual(status, expected)
            publish.assert_not_called()
            status, body = self.post(console_tune.PAGE_PATH, urlencode({**form, "token": token}), origin=origin)
            self.assertEqual(status, 200)
            result = cast(dict[str, object], json.loads(body))
            self.assertEqual((result["state"], result["live_value"]), ("saved", "3"))
            self.assertIsInstance(result["live_read_at"], float)
            publish.assert_called_once()
            self.assertEqual(publish.call_args.args[0],
                             (*console_tune.CONSOLE_TUNE, "--build-limit", "--", key, "3", "4"))
            stale = {**form, "token": token, "value": "5"}
            status, body = self.post(console_tune.PAGE_PATH, urlencode(stale), origin=origin)
            self.assertEqual(status, 409)
            conflict = cast(dict[str, object], json.loads(body))
            self.assertEqual(conflict["live_value"], "3")
            self.assertIsInstance(conflict["live_read_at"], float)
            self.assertEqual(publish.call_count, 2)
            self.assertIn(f"{key}=3", config.read_text())
            self.assertIn(f"{cloud_key}=8", config.read_text())

    def test_a_setting_save_has_no_undo_and_refuses_a_wrong_replay_proof(self) -> None:
        path = console_tune.PAGE_PATH
        origin = f"http://127.0.0.1:{self.port}"
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(settings_page, "undo_seconds", return_value=30),
              patch.object(console_tune, "save") as save):
            token = self.server.new_item_token
            lane = {"page": "machines", "key": "lanes.natedev.hana", "shown_value": "4", "value": "3", "token": token}
            setting = {"page": "settings", "key": "github_unlock_days", "value": "7", "token": token}
            status, _ = self.post(path, urlencode(lane), origin=origin,
                                  headers={send_hold.REPLAY_HEADER: "1", send_hold.REPLAY_PROOF_HEADER: "wrong"})
            self.assertEqual(status, 409)
            for form in (lane, setting):
                with self.subTest(page=form["page"]):
                    status, body = self.post(path, urlencode(form), origin=origin, headers={
                        send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: send_hold.new_hold_id()})
                    self.assertEqual(status, 400, body)
                    self.assertIn(b"This setting has no Undo.", body)
            save.assert_not_called()

    def test_console_tune_reports_live_value_after_publish_failure_and_refusal(self) -> None:
        key = "faster_box_max_cost_ratio"
        document = "console_tune_test"
        config = conf.path(document)
        self.addCleanup(config.unlink, missing_ok=True)
        _ = config.write_text(f"{key}=1.00\n", encoding="utf-8")
        setting = console_tune.TunableSetting(document, "AWS", Decimal("1.00"), Decimal("3.00"), Decimal("0.05"))
        origin = f"http://127.0.0.1:{self.port}"
        token = self.server.new_item_token

        def fail_after_change(*_args: object, **_options: object) -> subprocess.CompletedProcess[str]:
            _ = config.write_text(f"{key}=1.50\n", encoding="utf-8")
            return subprocess.CompletedProcess(["tune"], 2, stderr="two lines\nThe setting stays live.\n")

        with (patch.dict(console_tune.SETTINGS, {("aws", key): setting}, clear=True),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(subprocess, "run", side_effect=fail_after_change) as publish):
            for page, field, value, reason, live in (
                ("disks", key, "1.50", "This page cannot change that setting.", None),
                ("aws", "other", "1.50", "This page cannot change that setting.", None),
                ("aws", key, "3.05", "Enter a value from 1.00 to 3.00.", "1.00"),
                ("aws", key, "1.52", "Use steps of 0.05 from 1.00.", "1.00"),
                ("aws", key, "NaN", "Enter a decimal number.", "1.00"),
            ):
                with self.subTest(page=page, field=field, value=value):
                    form = urlencode({"page": page, "key": field, "value": value, "token": token})
                    request = send_hold.new_hold_id()
                    status, body = self.post(console_tune.PAGE_PATH, form, origin=origin,
                                             headers={send_hold.REQUEST_HEADER: request})
                    self.assertEqual((status, json.loads(body)), (400, {"reason": reason, "live_value": live}))
                    # The reply leaves before the save closes. An open save makes the next one a held save.
                    closed = self.server.send_holds.result(request, wait=TEST_HANG_GUARD_SECS)
                    assert isinstance(closed, send_hold.HeldResponse), closed
                    self.assertEqual(closed.status, 400)
            publish.assert_not_called()
            # A save that waits for an earlier save of the setting answers with the result of its repeat.
            holds = self.server.send_holds
            with holds._lock:  # pyright: ignore[reportPrivateUsage]
                self.assertTrue(holds._lock.wait_for(  # pyright: ignore[reportPrivateUsage]
                    lambda: not holds._releasing, TEST_HANG_GUARD_SECS))  # pyright: ignore[reportPrivateUsage]
            form = urlencode({"page": "aws", "key": key, "value": "1.50", "token": token})
            # The test starts the repeat itself, so a slow machine cannot start it before the first answer.
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=3600\n")
            answers: list[send_hold.HeldResponse] = []
            defer = send_hold.DirectSave.defer_reply

            def record(save: send_hold.DirectSave, response: send_hold.HeldResponse) -> bool:
                answers.append(response)
                return defer(save, response)

            with (patch.object(send_hold, "result_wait", return_value=0),
                  patch.object(send_hold.DirectSave, "defer_reply", record)):
                status, body = self.post(console_tune.PAGE_PATH, form, origin=origin)
            self.assertEqual(status, 202, body)
            hold = cast(dict[str, str], json.loads(body))["hold"]
            publish.assert_called_once()
            # The first attempt fails with the live value. The server keeps this answer and repeats the save.
            self.assertEqual([(answer.status, json.loads(answer.body)) for answer in answers],
                             [(503, {"reason": "The setting stays live.", "live_value": "1.50"})])
            until = time.monotonic() + TEST_HANG_GUARD_SECS
            while not self.server.send_holds.send_now(hold):
                self.assertLess(time.monotonic(), until, "The repeat timer did not start.")
                time.sleep(0.01)
            result = self.server.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS)
            assert isinstance(result, send_hold.HeldResponse), result
            self.assertEqual((result.status, json.loads(result.body)), (200, {"state": "saved", "live_value": "1.50"}))
            publish.assert_called_once_with((*console_tune.TUNE, document, key, "1.50",
                "--why", "The user confirmed the change with Go on the AWS page.",
                "--user-words", f"{key} set to 1.50 with Go on the AWS page",
                "--changed-by", tune.ON_THE_CONSOLE),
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
        self.assertEqual((reply.status, reply.content_type, reply.body),
                         (200, "text/html; charset=utf-8", page_frame.complete_detail(b"<p>board</p>")))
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
                with self.subTest(move=result), patch.object(accounts_page, "save_next_move_settings", return_value=result) as move:
                    status, content = self.post(accounts_page.PAGE_PATH, "group=units&to=claude2&percent=20&measure=fable")
                    self.assertEqual((status, json.loads(content)), (expected, body))
                    move.assert_called_once_with("units", "claude2", "20", "fable")
                with (self.subTest(clear=result), patch.object(accounts_page, "clear_next_move", return_value=result) as clear,
                      redirect_stderr(StringIO()) as errors):
                    status, content = self.post(accounts_page.PAGE_PATH, "group=showrunners&clear=first")
                    # The server runs Clear one time, so its failure is final.
                    final = (409, body | {"fault": True}) if expected == 503 else (expected, body)
                    self.assertEqual((status, json.loads(content)), final)
                    clear.assert_called_once_with("showrunners")
                    if isinstance(result, (accounts_page.Refused, accounts_page.SaveFailed)):
                        self.assertEqual(errors.getvalue().count(f"review-links accounts POST: {result.reason}\n"), 1)
                with self.subTest(model_color=result), patch.object(accounts_page, "save_color", return_value=result) as save:
                    status, content = self.post(accounts_page.PAGE_PATH, "key=model.claude-opus-5-5&value=%23e08a5c")
                    self.assertEqual((status, json.loads(content)), (expected, body))
                    save.assert_called_once_with("model.claude-opus-5-5", "#e08a5c")
            for form in ("", "key=account.claude1", "label=claude1&value=x", "key=account.claude1&value=x&value=y",
                         "key=account.claude1&value=x&extra=y", "group=units", "group=units&to=claude2",
                         "group=units&to=claude2&value=x",
                         "key=account.claude1&to=claude2", "group=units&clear=all", "group=units&clear=",
                         "group=units&clear=first&to=claude2", "group=units&clear=first&clear=first"):
                with (self.subTest(form=form), patch.object(accounts_page, "save_color") as save,
                      patch.object(accounts_page, "save_next_move_settings") as move,
                      patch.object(accounts_page, "clear_next_move") as clear):
                    status, _ = self.post(accounts_page.PAGE_PATH, form)
                    self.assertEqual(status, 400)
                    save.assert_not_called()
                    move.assert_not_called()
                    clear.assert_not_called()
        with patch.object(accounts_page, "render_with_facts", return_value=accounts_page.AccountsRender(b"new color", .5, 101)):
            self.assertEqual(self.request(accounts_page.PAGE_PATH).body, page_frame.complete_detail(b"new color"))

    def test_accounts_move_now_refuses_the_latest_empty_quota_for_the_roles_model(self) -> None:
        from scripts.accounts import accounts, next_moves, role_map
        from scripts.agents import member_launch, pane_record, restart, stop_resume

        _ = write_config_fixture(conf.path("machines"))
        directory = self.root / ".claude2"
        registry = self.root / "models.conf"
        usage_file = self.root / "usage.json"
        checked_at = datetime.now(timezone.utc)
        weekly = usage_store.StoredWindow(left=60, at=checked_at.isoformat(),
                                          resets=(checked_at + timedelta(days=1)).isoformat())
        store_key = usage_store.key("Claude", "fixture-login")
        origin = f"http://127.0.0.1:{self.port}"
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry)}),
              patch.object(accounts, "claude_account_dir", return_value=directory),
              patch.object(accounts, "account_identity",
                           return_value=agent_accounts.NumberedAccount("claude2", directory, "fixture-login")),
              patch.object(usage_store, "store_file", return_value=usage_file),
              patch.object(moves, "read_move_progress", return_value=()),
              patch.object(next_moves, "read_next_moves", return_value=()),
              patch.object(stop_resume, "detach", return_value=self.root / "move.log") as detach,
              redirect_stderr(StringIO())):
            model_catalog = "[claude.families]\nfable=fable\nopus=opus\n[claude.agents]\nfable=high\nopus=high\n"
            for model, left, reason in (
                ("opus", 0, "claude2 has 0% left this week. The showrunners cannot move to it now."),
                ("fable", 60, "claude2 has no Fable capacity left (0%). The showrunners run on Fable and cannot move to it now."),
            ):
                with self.subTest(group="showrunners", model=model, left=left):
                    _ = registry.write_text(model_catalog + f"[roles]\nshowrunner=claude:{model}:high\n")
                    usage_store.write({store_key: {"weekly": {**weekly, "left": left},
                                                   "weekly_fable": {**weekly, "left": 0}}})
                    status, body = self.post(accounts_page.PAGE_PATH, "group=showrunners&move_now=claude2", origin=origin)
                    self.assertEqual((status, json.loads(body)), (400, {"state": "capacity-refused", "reason": reason}))
            detach.assert_not_called()

            usage_store.write({store_key: {"weekly": weekly, "weekly_fable": {**weekly, "left": 0}}})
            producer = fixture_member("producer", name="active-producer")
            entry = pane_record.launch("w1:p1", str(producer.current_session), str(self.root), {},
                                       ["claude", "--model", "opus"])
            fable_refusal = {"state": "capacity-refused", "reason":
                "claude2 has no Fable capacity left (0%). The producers run on Fable and cannot move to it now."}
            for model_rows, resumed_model, expected in (
                ("[roles]\nproducer=claude:fable:high\nproducer.active-producer=claude:opus:high\n",
                 "opus", (200, {"state": "saved"})),
                ("[roles]\nproducer=claude:opus:high\nproducer.active-producer=claude:fable:high\n",
                 "fable", (400, fable_refusal)),
                ("[roles]\nproducer=claude:fable:high\n",
                 "fable", (400, fable_refusal)),
            ):
                with self.subTest(group="producers", model_rows=model_rows):
                    _ = registry.write_text(model_catalog + model_rows)
                    _, _, arguments = restart.producer_resume(producer, entry, mode=pane_record.NORMAL_CLAUDE_RESUME)
                    self.assertEqual(arguments[arguments.index("--model") + 1], resumed_model)
                    detach.reset_mock()
                    status, body = self.post(accounts_page.PAGE_PATH, "group=producers&move_now=claude2", origin=origin)
                    self.assertEqual((status, json.loads(body)), expected)
                    self.assertEqual(detach.call_count, int(status == 200))

            _ = fixture_member("producer", name="default-producer")
            _ = registry.write_text(model_catalog + "[roles]\nproducer=claude:fable:high\n"
                                    + "producer.active-producer=claude:opus:high\n")
            status, body = self.post(accounts_page.PAGE_PATH, "group=producers&move_now=claude2", origin=origin)
            self.assertEqual((status, json.loads(body)), (400, fable_refusal))
            detach.assert_not_called()

            detach.reset_mock()
            _ = registry.write_text(model_catalog + "[roles]\nshowrunner=claude:opus:high\n")
            status, body = self.post(accounts_page.PAGE_PATH, "group=showrunners&move_now=claude2", origin=origin)
            self.assertEqual((status, json.loads(body)), (200, {"state": "saved"}))
            detach.assert_called_once()

            _ = fixture_member("showrunner", name="active-runner")
            routes = role_map.RoleMap(role_map.StoredGroupSelections(showrunners="claude1"), "codex1")
            for model, override, expected_status in (("fable", "opus", 400), ("opus", "fable", 200)):
                with self.subTest(model=model, override=override):
                    _ = registry.write_text(
                        model_catalog + f"[roles]\nshowrunner=claude:{model}:high\nshowrunner.active-runner=claude:{override}:high\n")
                    with role_map.supplied_role_map(routes):
                        self.assertEqual(member_launch.director_launch("showrunner").model, model)
                    detach.reset_mock()
                    status, body = self.post(accounts_page.PAGE_PATH, "group=showrunners&move_now=claude2", origin=origin)
                    self.assertEqual(status, expected_status)
                    if expected_status == 400:
                        self.assertEqual(json.loads(body), {"state": "capacity-refused", "reason":
                            "claude2 has no Fable capacity left (0%). The showrunners run on Fable and cannot move to it now."})
                        detach.assert_not_called()
                    else:
                        self.assertEqual(json.loads(body), {"state": "saved"})
                        detach.assert_called_once()

    def test_accounts_reuses_gzip_for_the_same_final_page(self) -> None:
        body = b"<p>Cached Accounts page</p>"
        first = body + b"<p>Owner One</p>"
        changed = body + b"<p>Owner Two</p>"
        encoding = {"Accept-Encoding": "gzip"}
        with (patch.object(self.server.accounts_cache, "get", return_value=body),
              patch.object(serve, "owned_document", side_effect=(first, first, first, changed)),
              patch.object(gzip, "compress", wraps=gzip.compress) as compress):
            self.assertEqual(self.request(accounts_page.PAGE_PATH).body, page_frame.complete_detail(first))
            compress.assert_not_called()
            for expected in (first, first, changed):
                reply = self.request(accounts_page.PAGE_PATH, headers=encoding)
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.headers.get("content-encoding"), "gzip")
                self.assertEqual(gzip.decompress(reply.body), page_frame.complete_detail(expected))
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

    def test_accounts_request_renders_again_at_once_when_a_move_record_changes(self) -> None:
        cache = serve.AccountsPageCache()
        folder = moves.store_file().parent / "move-progress"
        folder.mkdir(parents=True)
        record = folder / f"{'e' * 32}.json"
        _ = record.write_text("{}", encoding="utf-8")
        with (patch.object(time, "monotonic", return_value=100),
              patch.object(accounts_page, "render_with_facts", return_value=accounts_page.AccountsRender(b"old page", .5, 100))):
            self.assertEqual(cache.get(), b"old page")
        _ = record.write_text('{"members": []}', encoding="utf-8")
        with (patch.object(time, "monotonic", return_value=101),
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
        self.assertEqual(response.body, page_frame.complete_detail(failed))
        with (patch.object(time, "monotonic", return_value=101 + refresh),
              patch.object(accounts_page, "render_with_facts", return_value=first)):
            recovered = cache.get()
        self.assertNotIn(b'data-read-error', recovered)

    def test_two_initial_accounts_requests_share_one_prepared_program(self) -> None:
        entered = threading.Event()
        joined = threading.Event()

        class RequestCondition(threading.Condition):
            @override
            def __enter__(self) -> bool:
                acquired = super().__enter__()
                if entered.is_set():
                    joined.set()
                return acquired

        program = accounts_ready.ReadyProgram(accounts_page.CHILD)

        def render(_deadline: float) -> subprocess.CompletedProcess[bytes]:
            entered.set()
            if not joined.wait(TEST_HANG_GUARD_SECS):
                raise AssertionError("The second request did not enter the cache.")
            return subprocess.CompletedProcess((), 0, b"shared page", b"")

        self.server.accounts_cache.render_page = lambda: accounts_page.render_with_facts(program)
        self.server.reset_accounts_cache()
        cache = self.server.accounts_cache
        cache.condition = RequestCondition()
        with (patch.object(program, "run", side_effect=render) as run, ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(cache.get)
            self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
            second = pool.submit(cache.get)
            self.assertEqual(first.result(TEST_HANG_GUARD_SECS), b"shared page")
            self.assertEqual(second.result(TEST_HANG_GUARD_SECS), b"shared page")
            run.assert_called_once()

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
        unmarked = b"<title>Review snapshot</title>"
        marker = page_frame.STUDIO_DETAIL_END.encode()
        legacy = unmarked + marker + b"\n"
        for folder, content, trailing in (
            ("k3x9qa", unmarked, b""),
            ("da928300/20261029T151117462923Z-review-46806d56e97e", legacy, b"\n"),
        ):
            with self.subTest(folder=folder):
                marked = unmarked + trailing + b"<body>" + marker
                snapshot = self.root / folder
                snapshot.mkdir(parents=True)
                _ = (snapshot / "draft.html").write_bytes(content)
                path = f"/{folder}/draft.html"
                identity = self.request(path)
                self.assertEqual((identity.status, identity.body), (200, marked))
                self.assertEqual(identity.headers["content-length"], str(len(marked)))
                current_etag = identity.headers["etag"]
                old_etag = current_etag.replace("-html-body-end", "-html-end")
                self.assertNotEqual(old_etag, current_etag)
                self.assertEqual(self.request(path, headers={"If-None-Match": old_etag}).status, 200)
                encoding = {"Accept-Encoding": "gzip"}
                reply = self.request(path, headers=encoding)
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.headers["content-encoding"], "gzip")
                self.assertEqual(gzip.decompress(reply.body), marked)
                self.assertEqual(reply.headers["content-length"], str(len(reply.body)))
                head = self.request(path, method="HEAD", headers=encoding)
                self.assertEqual((head.status, head.body), (200, b""))
                self.assertEqual(head.headers["content-length"], reply.headers["content-length"])
                cached = self.request(path, headers={**encoding, "If-None-Match": reply.headers["etag"]})
                self.assertEqual((cached.status, cached.body), (304, b""))

    def test_mockups_video_ranges(self) -> None:
        folder = images.images_root(self.root) / "0123456789ab"
        folder.mkdir(parents=True)
        for suffix, media in (("webm", "video/webm"), ("mp4", "video/mp4"), ("png", "image/png")):
            file = folder / f"image.{suffix}"
            data = b"0123456789"
            _ = file.write_bytes(data)
            url = "/" + file.relative_to(self.root).as_posix()
            full = self.request(url)
            self.assertEqual((full.status, full.content_type, full.body), (200, media, data))
            if suffix == "png":
                self.assertEqual(self.request(url, headers={"Range": "bytes=1-3"}), full)
                continue
            self.assertEqual(full.headers["accept-ranges"], "bytes")
            for span, start, stop in (("0-1", 0, 2), ("3-6", 3, 7), ("8-", 8, 10), ("-3", 7, 10), ("6-20", 6, 10)):
                reply = self.request(url, headers={"Range": "bytes=" + span})
                self.assertEqual((reply.status, reply.content_type, reply.body), (206, media, data[start:stop]))
                self.assertEqual(reply.headers["content-range"], f"bytes {start}-{stop-1}/10")
                self.assertEqual(reply.headers["content-length"], str(stop-start))
            for invalid in ("10-", "6-2", "-", "-0", "bad"):
                reply = self.request(url, headers={"Range": "bytes=" + invalid})
                self.assertEqual((reply.status, reply.body, reply.headers["content-range"]), (416, b"", "bytes */10"))
            self.assertEqual(self.request(url, headers={"Range": "bytes=0-1,4-5"}), full)

    def test_mockups_static_requests_serve_only_picture_files(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        picture = base64.b64decode(PNG)
        shot = self.outside.with_suffix('.png')
        _ = shot.write_bytes(picture)
        directory = images.images_root(self.root)
        record = image_store.register_file(shot, directory, 'Kept picture')
        images.delete(self.root, record['id'])
        folder = directory / record['id']
        _ = (folder / 'notes.txt').write_text('Picture notes')
        (self.root / 'marker.png').symlink_to(folder / image_store.REMOVED)
        for path in (images.image_path(record, image_store.REMOVED),
                     images.image_path(record, 'notes.txt'), '/marker.png'):
            for method in ('GET', 'HEAD'):
                with self.subTest(path=path, method=method):
                    self.assertEqual(self.request(path, method=method).status, 404)
        reply = self.request(images.image_path(record))
        self.assertEqual((reply.status, reply.body), (200, picture))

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


class SnapshotSweepTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-sweep-test-")))
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = configuration / "review_links.conf"
        _ = write_config_fixture(settings, "snapshot_retention_seconds=604800\nsnapshot_sweep_seconds=3600\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(configuration)})))

    def test_sweep_keeps_all_change_images_and_expires_a_snapshot(self) -> None:
        pictures = self.root / image_store.CHANGE_FOLDER
        old = self.old_change_image("111111111111")
        recent = self.old_change_image("222222222222")
        os.utime(recent)
        os.utime(pictures, (1, 1))
        expired = self.snapshot("", "abc123", 1)
        listing, state = self.root / "lists", Path(self.enterContext(tempfile.TemporaryDirectory()))
        listing.mkdir()
        _ = (listing / (change_review.PREFIX + "test.md")).write_text(change_review.BODY)
        # The List and the review list are readable, and neither names the picture.
        with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(state), "REVIEW_LINKS_ROOT": str(self.root),
                                     "CHANGE_REVIEW_DIR": str(listing)}):
            self.assertEqual(serve.sweep_snapshots(self.root, time.time()), 1)
        self.assertFalse(expired.exists())
        for folder in (old, recent):
            self.assertEqual((folder / "image.png").read_bytes(), b"fixture image")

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

    def test_server_start_removes_old_delivered_state(self) -> None:
        version = self.root / ".review-link-version.json"
        lock = version.with_suffix(".json.lock")
        _ = version.write_text("{}", encoding="utf-8")
        lock.touch()
        seen = change_page.console_folder(self.root) / console.SEEN_NAME
        _ = seen.write_text(json.dumps({"delivered": ["old"], "studio": ["keep"]}), encoding="utf-8")
        with started_review_server(("127.0.0.1", 0), self.root):
            self.assertFalse(version.exists())
            self.assertFalse(lock.exists())
            self.assertEqual(json.loads(seen.read_text(encoding="utf-8")), {"studio": ["keep"]})

    def test_server_start_skips_delivered_cleanup_when_the_seen_lock_is_busy(self) -> None:
        version = self.root / ".review-link-version.json"
        _ = version.write_text("{}", encoding="utf-8")
        folder = change_page.console_folder(self.root)
        seen = folder / console.SEEN_NAME
        saved = {"delivered": ["old"], "studio": ["keep"]}
        _ = seen.write_text(json.dumps(saved), encoding="utf-8")
        with (file_lock.exclusive(folder / console.SEEN_LOCK), redirect_stderr(StringIO()) as errors,
              started_review_server(("127.0.0.1", 0), self.root)):
            self.assertTrue(version.exists())
            self.assertEqual(json.loads(seen.read_text(encoding="utf-8")), saved)
        self.assertEqual(errors.getvalue().splitlines().count(
            "review-links Delivered cleanup: the console seen lock is busy"), 1)
        with started_review_server(("127.0.0.1", 0), self.root):
            self.assertFalse(version.exists())
            self.assertEqual(json.loads(seen.read_text(encoding="utf-8")), {"studio": ["keep"]})

    def test_server_start_removes_version_files_when_console_seen_is_invalid(self) -> None:
        version = self.root / ".review-link-version.json"
        lock = version.with_suffix(".json.lock")
        seen = change_page.console_folder(self.root) / console.SEEN_NAME
        depth = 10_000
        nested = "[" * depth + "]" * depth
        for label, saved in (("malformed", "{"), ("nested", nested)):
            with self.subTest(seen=label):
                _ = version.write_text("{}", encoding="utf-8")
                lock.touch()
                _ = seen.write_text(saved, encoding="utf-8")
                with (redirect_stderr(StringIO()) as errors,
                      started_review_server(("127.0.0.1", 0), self.root)):
                    self.assertFalse(version.exists())
                    self.assertFalse(lock.exists())
                    self.assertEqual(seen.read_text(encoding="utf-8"), saved)
                cleanup_errors = [line for line in errors.getvalue().splitlines()
                                  if line.startswith("review-links Delivered cleanup:")]
                self.assertEqual(len(cleanup_errors), 1)

    @contextmanager
    def serving(self) -> Generator[serve.ReviewLinksServer]:
        """Serve requests and do not wait for the first sweep."""
        with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root)}),
              ReviewLinksTestServer(("127.0.0.1", 0), self.root) as server):
            loop = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            loop.start()
            try:
                yield server
            finally:
                server.shutdown()
                loop.join(TEST_HANG_GUARD_SECS)

    def finish_sweep(self, server: serve.ReviewLinksServer) -> None:
        assert server.snapshot_sweep is not None
        server.snapshot_sweep.join(TEST_HANG_GUARD_SECS)
        self.assertFalse(server.snapshot_sweep.is_alive())

    def assert_page_answers(self, server: serve.ReviewLinksServer) -> None:
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
        with contextlib.closing(connection):
            connection.request("GET", "/abc123/review.html")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn(b"<title>Snapshot</title>", response.read())

    def test_page_answers_while_the_first_sweep_runs(self) -> None:
        _ = self.snapshot("", "abc123", time.time())
        entered, release = threading.Event(), threading.Event()

        def held(_root: Path, _now: float, *, stopping: Callable[[], bool]) -> int:
            self.assertFalse(stopping())
            entered.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return 0

        with patch.object(serve, "sweep_snapshots", side_effect=held), self.serving() as server:
            try:
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                self.assert_page_answers(server)
                assert server.snapshot_sweep is not None
                self.assertTrue(server.snapshot_sweep.is_alive())
            finally:
                release.set()
            self.finish_sweep(server)

    def test_page_answers_while_the_hourly_sweep_runs(self) -> None:
        _ = self.snapshot("", "abc123", time.time())
        entered, release = threading.Event(), threading.Event()

        def held(_root: Path, _now: float, *, stopping: Callable[[], bool]) -> int:
            self.assertFalse(stopping())
            entered.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return 0

        with self.serving() as server:
            self.finish_sweep(server)
            with patch.object(serve, "sweep_snapshots", side_effect=held):
                try:
                    server.next_sweep = 0.0
                    # The accept loop makes this call, so its return lets the loop take the next request.
                    serve.ReviewLinksServer.service_actions(server)
                    self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                    self.assert_page_answers(server)
                    assert server.snapshot_sweep is not None
                    self.assertTrue(server.snapshot_sweep.is_alive())
                finally:
                    release.set()
                self.finish_sweep(server)

    def test_a_due_sweep_does_not_start_beside_a_running_sweep(self) -> None:
        release = threading.Event()

        def held(_root: Path, _now: float, *, stopping: Callable[[], bool]) -> int:
            self.assertFalse(stopping())
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return 0

        with patch.object(serve, "sweep_snapshots", side_effect=held) as sweep, self.serving() as server:
            try:
                running = server.snapshot_sweep
                server.next_sweep = 0.0
                serve.ReviewLinksServer.service_actions(server)
                self.assertIs(server.snapshot_sweep, running)
            finally:
                release.set()
            self.finish_sweep(server)
            self.assertEqual(sweep.call_count, 1)
            server.next_sweep = 0.0
            serve.ReviewLinksServer.service_actions(server)
            self.finish_sweep(server)
            self.assertEqual(sweep.call_count, 2)

    def old_change_image(self, identity: str) -> Path:
        folder = self.root / image_store.CHANGE_FOLDER / identity
        folder.mkdir(parents=True)
        _ = (folder / "image.png").write_bytes(b"fixture image")
        os.utime(folder, (1, 1))
        return folder

    def test_a_stop_ends_the_sweep_before_the_next_folder_of_a_session(self) -> None:
        folders = [self.snapshot("session", name, 1) for name in ("first", "second", "third")]
        removed = serve.sweep_snapshots(self.root, time.time(),
                                        stopping=lambda: not all(folder.exists() for folder in folders))
        self.assertEqual(removed, 1)
        self.assertEqual(sum(folder.exists() for folder in folders), 2)

    def test_a_failed_sweep_is_one_line_and_the_next_sweep_runs(self) -> None:
        with (redirect_stderr(StringIO()) as errors,
              patch.object(serve, "sweep_snapshots", side_effect=[ValueError("first line\nsecond line"), 0]) as sweep,
              self.serving() as server):
            self.finish_sweep(server)
            server.next_sweep = 0.0
            serve.ReviewLinksServer.service_actions(server)
            self.finish_sweep(server)
            self.assertEqual(sweep.call_count, 2)
        self.assertEqual([line for line in errors.getvalue().splitlines() if line.startswith("review-links sweep:")],
                         ["review-links sweep: first line second line"])

    def test_close_ends_a_running_sweep_and_starts_no_other(self) -> None:
        picture = self.old_change_image("111111111111")
        entered, pause = threading.Event(), threading.Event()

        def sweep_until_stop(root: Path, now: float, *, stopping: Callable[[], bool]) -> int:
            entered.set()
            while not stopping():
                _ = pause.wait(0.01)
            return serve_sweep(root, now, stopping=stopping)

        serve_sweep = serve.sweep_snapshots
        with (redirect_stderr(StringIO()) as errors,
              patch.object(serve, "sweep_snapshots", side_effect=sweep_until_stop)):
            with self.serving() as server:
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
            ended = server.snapshot_sweep
            assert ended is not None
            self.assertFalse(ended.is_alive())
            server.start_snapshot_sweep()
            self.assertIs(server.snapshot_sweep, ended)
        self.assertNotIn("Snapshot sweep", errors.getvalue())
        self.assertTrue(picture.is_dir())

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
            self.finish_sweep(server)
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
        self.addCleanup(change_routing.set_unrouted_alert_policy, change_routing.unrouted_alert_policy)
        root = self.enterContext(tempfile.TemporaryDirectory(prefix="review-address-test-"))
        folder = Path(root)
        configuration = folder / "config"
        _ = write_config_fixture(configuration / "review_links.conf", "tailscale_check_seconds=60\n")
        _ = write_config_fixture(configuration / "disks.conf", "page.poll_seconds=5\n")
        _ = write_config_fixture(configuration / "statusline.conf", f"rebuild.cache={folder / 'rebuilds'}\n")
        staff_file = folder / "staff.json"
        _ = staff_file.write_text('{"schema":2,"rows":[]}', encoding="utf-8")
        _ = self.enterContext(patch.object(record_store, "configured_review_vaults", return_value=()))
        self.elapsed = 100.0
        self.address_checks = []
        self.next_address = lambda: "127.0.0.1"
        self.stderr = self.enterContext(redirect_stderr(StringIO()))
        _ = self.enterContext(redirect_stdout(StringIO()))
        _ = cast(dict[str, str], self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(configuration),
            "XDG_STATE_HOME": str(folder / "key-state"),
            "REVIEW_LINKS_ROOT": root,
            "STAFF_FILE": str(staff_file),
            "CHANGE_REVIEW_DIR": str(folder / "changes"),
            "SHOWRUNNER_STATE_DIR": str(folder / "state"),
            "NEXT_STATE_DIR": str(folder / "next"),
        })))
        _ = self.enterContext(patch.object(time, "monotonic", side_effect=lambda: self.elapsed))
        _ = self.enterContext(patch.object(serve, "tailscale_ip", side_effect=self.read_address))
        _ = self.enterContext(patch.object(review_page.ReviewSnapshotCache, "start"))
        # These tests check the address only; a Studio render reads settings that the fixture does not hold.
        _ = self.enterContext(patch.object(studio_cache.StudioPageCache, "start"))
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
        release = threading.Event()
        maintain = refusal_answer_index.RefusalAnswerIndexMaintenance.maintain
        close = serve.ReviewLinksServer.server_close

        def hold_repair(index: refusal_answer_index.RefusalAnswerIndexMaintenance, *,
                        stopping: Callable[[], bool] = lambda: False) -> bool:
            return release.wait(TEST_HANG_GUARD_SECS) and maintain(index, stopping=stopping)

        def close_with_pending_repair(server: serve.ReviewLinksServer) -> None:
            worker = server.refusal_index_recovery
            assert worker is not None
            join = worker.join

            def release_and_join(timeout: float | None = None) -> None:
                release.set()
                join(timeout)

            try:
                self.assertTrue(worker.is_alive(), "The refusal index repair must be active at shutdown.")
                marker = server.root / refusal_answer_index.SCANNED
                marker.unlink()
                with patch.object(worker, "join", release_and_join):
                    close(server)
                self.assertFalse(worker.is_alive(), "The refusal index repair outlived server_close.")
                self.assertFalse(marker.exists(), "The refusal index repair recreated the scan marker.")
            finally:
                release.set()
                if worker.is_alive():
                    join(TEST_HANG_GUARD_SECS)

        with (patch.object(refusal_answer_index.RefusalAnswerIndexMaintenance, "maintain", hold_repair),
              patch.object(serve.ReviewLinksServer, "server_close", close_with_pending_repair),
              self.assertRaises(ServingObservationComplete)):
            _ = serve.main(["--port", "0"])
        self.assertEqual(self.address_checks, [100.0, 160.0, 220.0])
        self.assertEqual(self.stderr.getvalue(), "")

    def test_server_close_reports_a_worker_that_exceeds_the_join_timeout(self) -> None:
        release = threading.Event()
        worker = threading.Thread(target=release.wait, name="Stalled index repair", daemon=True)
        join = worker.join

        def join_with_bound(timeout: float | None = None) -> None:
            self.assertEqual(timeout, 0)
            join(timeout)

        with started_review_server(("127.0.0.1", 0), review_link.review_root()) as server:
            worker.start()
            try:
                with (patch.object(server, "_shutdown_timeout", 0),
                      patch.object(server, "refusal_index_recovery", worker),
                      patch.object(worker, "join", side_effect=join_with_bound)):
                    server.server_close()
                self.assertTrue(worker.is_alive())
                self.assertEqual(self.stderr.getvalue(), "review-links shutdown timeout: Stalled index repair\n")
                self.assertEqual(server.socket.fileno(), -1)
            finally:
                release.set()
                join(TEST_HANG_GUARD_SECS)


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
        self.check_code_restart(inherit_child=False)

    @unittest.skipUnless(sys.platform == "linux", "The child exit check needs Linux pidfds.")
    def test_code_restart_reaps_a_child_from_the_old_process_image(self) -> None:
        self.check_code_restart(inherit_child=True)

    def check_code_restart(self, *, inherit_child: bool) -> None:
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
import subprocess
import sys
import threading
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
        first_start = "REVIEW_TEST_PORT" not in os.environ
        os.environ["REVIEW_TEST_PORT"] = str(self.server_port)
        line = f"{os.getpid()} {module.VALUE} {self.server_port}"
        with (checkout / "starts.txt").open("a") as output:
            output.write(line + "\\n")
        print(line, file=sys.__stdout__, flush=True)
        if first_start and os.environ['REVIEW_TEST_INHERIT_CHILD'] == '1':
            sys.stdin.readline()
            def run_child():
                with subprocess.Popen([sys.executable, "-IS", "-c", "import sys; sys.stdin.read()"],
                                      stdin=subprocess.PIPE) as child:
                    print(f"child {child.pid}", file=sys.__stdout__, flush=True)
                    child.wait()

            threading.Thread(target=run_child, daemon=True).start()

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
                               "REVIEW_TEST_INHERIT_CHILD": str(int(inherit_child)),
                               "CLAUDE_PYTHON": sys.executable},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, text=True,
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
        assert child.stdout is not None
        poller = select.poll() if inherit_child else None
        if poller is not None:
            assert child.stdin is not None
            _ = child.stdin.write("start child\n")
            child.stdin.flush()
            self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
            label, pid = cast(str, child.stdout.readline()).split()
            self.assertEqual(label, "child")
            descriptor = os.pidfd_open(int(pid))
            self.addCleanup(os.close, descriptor)
            poller.register(descriptor, select.POLLHUP)
        _ = module_file.write_text("VALUE = 'after_code_change'\n")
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
        if poller is not None:
            events = poller.poll(3000)
            self.assertTrue(events and events[0][1] & select.POLLHUP,
                            "the child from the old process image still belongs to the server")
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
    def test_list_fixture_remove_replay_waits_for_a_studio_read(self) -> None:
        self.assert_list_fixture_hold_waits_for_a_studio_read("replay")

    def test_list_fixture_remove_undo_waits_for_a_studio_read(self) -> None:
        self.assert_list_fixture_hold_waits_for_a_studio_read("undo")

    def test_list_fixture_remove_undo_wins_when_the_timer_expires_during_a_studio_read(self) -> None:
        self.assert_list_fixture_hold_waits_for_a_studio_read("undo", expire_hold=True)

    def test_list_fixture_remove_early_release_waits_for_a_studio_read(self) -> None:
        self.assert_list_fixture_hold_waits_for_a_studio_read("send")

    def test_list_fixture_remove_releases_at_once_after_a_failed_undo(self) -> None:
        self.assert_list_fixture_hold_waits_for_a_studio_read("undo", undo_error="write")

    def test_list_fixture_remove_stays_undone_when_the_directory_sync_fails(self) -> None:
        with redirect_stderr(StringIO()) as errors:
            self.assert_list_fixture_hold_waits_for_a_studio_read("undo", undo_error="sync")
        self.assertIn("warning:", errors.getvalue())
        self.assertIn("new content visible; durability unconfirmed", errors.getvalue())

    def test_list_fixture_send_without_a_hold_waits_for_the_store_before_the_admission(self) -> None:
        server, keeper, item = self.list_fixture_server()
        waits = threading.Event()
        store_access = server.list_store_access

        @contextmanager
        def observe_access(*, wait: bool = False) -> Generator[None]:
            if wait:
                waits.set()
            with store_access(wait=wait):
                yield

        @contextmanager
        def stopped(*, wait: bool) -> Generator[list_admission.Admission]:
            del wait
            yield list_admission.Admission.STOPPED

        request_id = uuid4().hex
        remove = urlencode({"keeper": keeper, "id": item.id, "request": request_id, "action": "remove", "words": "",
                            "until": "", "token": list_page.request_token(server.root, keeper, item.id, request_id)})

        def post() -> int:
            origin = f"127.0.0.1:{server.server_port}"
            with contextlib.closing(HTTPConnection(origin, timeout=TEST_HANG_GUARD_SECS)) as connection:
                connection.request("POST", studio_page.PAGE_PATH, remove, {
                    "Origin": f"http://{origin}", "Content-Type": "application/x-www-form-urlencoded"})
                return connection.getresponse().status

        with (patch.object(list_admission, "operation", stopped), patch.object(send_hold, "result_wait", return_value=0),
              ThreadPoolExecutor(2) as workers):
            serving = workers.submit(server.serve_forever)
            try:
                with store_access(wait=True):
                    server.list_store_access = observe_access
                    sending = workers.submit(post)
                    sending.add_done_callback(lambda _: waits.set())
                    self.assertTrue(waits.wait(TEST_HANG_GUARD_SECS))
                    # A held send has the store here and needs the admission.
                    self.assertTrue(server.send_holds.admission_lock.acquire(blocking=False))
                    server.send_holds.admission_lock.release()
                self.assertEqual(sending.result(TEST_HANG_GUARD_SECS), 202)
                self.assertEqual(len(server.send_holds.open_saves()), 1)
            finally:
                self.assertTrue(server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
                server.shutdown()
                serving.result(timeout=TEST_HANG_GUARD_SECS)

    def list_fixture_server(self) -> tuple[ReviewLinksTestServer, staff.StaffId, list_records.ListItem]:
        """Return a List fixture server that does not serve yet, with one item in its private store."""
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-list-replay-"))).resolve()
        store = temporary / "fixture"
        store.mkdir()
        config = temporary / "config"
        config.mkdir()
        environment = write_server_config(config)
        _ = write_config_fixture(config / "review_links.conf", "undo_seconds=60\n")
        staff_file = store / "staff.json"
        keeper = staff.StaffId(str(uuid4()))
        producer = staff.StaffRow(keeper, "producer", "morty", staff.StaffRoot(), current_session=keeper)
        _ = staff_file.write_text(json.dumps({"schema": 2, "rows": [producer.to_json()]}))
        _ = write_config_fixture(config / "console.conf", f"page.list.owner={keeper}\n")
        self.enterContext(patch.dict(os.environ, {**environment, "REVIEW_LINKS_ROOT": str(store),
                                                 "SHOWRUNNER_STATE_DIR": str(store / "records"),
                                                 "STAFF_FILE": str(staff_file)}))
        item = the_list.add(keeper, "Private List item", owner=list_records.UnassignedOwner.NATE,
                            source="morty", changes={})
        self.enterContext(contextlib.chdir(store))
        server = self.enterContext(ReviewLinksTestServer(("127.0.0.1", 0), store, mode=serve.ServerMode.LIST_FIXTURE))
        server.verified_tailscale_address = "127.0.0.1"
        return server, keeper, item

    def assert_list_fixture_hold_waits_for_a_studio_read(
        self, action: Literal["replay", "undo", "send"], *, expire_hold: bool = False,
        undo_error: Literal["none", "write", "sync"] = "none",
    ) -> None:
        server, keeper, item = self.list_fixture_server()
        store = server.root
        port = server.server_port
        studio_started = threading.Event()
        replay_started = threading.Event()
        hold_contended = threading.Barrier(2, timeout=TEST_HANG_GUARD_SECS)
        finish_studio = threading.Event()
        finish_undo = threading.Event()
        check_hold_lock = threading.Event()
        expiry_checked = threading.Event()
        waits: list[bool] = []
        store_access = server.list_store_access
        send = server.send_holds._send  # pyright: ignore[reportPrivateUsage]
        write = server.send_holds._write  # pyright: ignore[reportPrivateUsage]
        schedule = server.send_holds._schedule  # pyright: ignore[reportPrivateUsage]
        studio_page_body = b"<p>Private Studio</p>"

        def studio(_query: str) -> bytes:
            check_hold_lock.set()
            studio_started.set()
            self.assertTrue(finish_studio.wait(TEST_HANG_GUARD_SECS))
            return studio_page_body

        def observe_send(hold_id: str) -> bool:
            if action == "replay":
                replay_started.set()
                self.assertTrue(studio_started.wait(TEST_HANG_GUARD_SECS))
            expiry_checked.set()
            return send(hold_id)

        def expire(hold_id: str) -> None:
            # Run the timer callback as if it already started when Undo canceled the timer.
            server.send_holds._release(hold_id)  # pyright: ignore[reportPrivateUsage]
            expiry_checked.set()

        def write_hold(hold_id: str, saved: send_hold.HoldFile) -> None:
            if saved["state"] != "undone" or undo_error == "none":
                write(hold_id, saved)
                return
            if undo_error == "write":
                raise OSError("The fixture refused the Undo write.")
            with patch.object(atomic_file, "sync_folder", side_effect=OSError(errno.EIO, "Undo folder sync failed.")):
                write(hold_id, saved)

        @contextmanager
        def observe_access(*, wait: bool = False) -> Generator[None]:
            if check_hold_lock.is_set():
                check_hold_lock.clear()
                with scratch.directory_record_lock(store, wait=False) as available:
                    self.assertFalse(available)
                waits.append(wait)
                _ = hold_contended.wait()
                if undo_error != "none":
                    self.assertTrue(finish_undo.wait(TEST_HANG_GUARD_SECS))
            with store_access(wait=wait):
                yield

        def request(method: str, path: str, body: str | None = None, *, hold: bool = False) -> tuple[int, bytes]:
            connection = HTTPConnection("127.0.0.1", port, timeout=TEST_HANG_GUARD_SECS)
            headers = {"Origin": f"http://127.0.0.1:{port}"}
            if hold:
                headers.update({"Content-Type": "application/x-www-form-urlencoded", send_hold.HOLD_HEADER: "1"})
            try:
                connection.request(method, path, body, headers)
                response = connection.getresponse()
                return response.status, response.read()
            finally:
                connection.close()

        request_id = uuid4().hex
        remove = urlencode({"keeper": keeper, "id": item.id, "request": request_id, "action": "remove",
                            "words": "", "until": "", "token": list_page.request_token(store, keeper, item.id, request_id)})
        with (patch.object(server, "studio_document", side_effect=studio),
              patch.object(server.send_holds, "_send", side_effect=observe_send) as sending,
              patch.object(server.send_holds, "_schedule", wraps=schedule) as scheduling,
              patch.object(server.send_holds, "_write", side_effect=write_hold),
              patch.object(server, "list_store_access", observe_access),
              ThreadPoolExecutor(max_workers=4) as workers):
            serving = workers.submit(server.serve_forever)
            try:
                status, reply = request("POST", studio_page.PAGE_PATH, remove, hold=True)
                self.assertEqual(status, 202, reply)
                with LauncherHangGuard("Remove hold admission").protect(), store_access(wait=True):
                    pass
                held = cast(send_hold.HeldFields, json.loads(reply))
                hold_id = held["hold"]
                endpoint = f"{send_hold.HOLD_PATH}/{hold_id}"
                if action == "replay":
                    self.assertEqual(request("POST", endpoint + "/send")[0], 200)
                    self.assertTrue(replay_started.wait(TEST_HANG_GUARD_SECS))
                reading = workers.submit(request, "GET", studio_page.PAGE_PATH)
                self.assertTrue(studio_started.wait(TEST_HANG_GUARD_SECS))
                changing = workers.submit(request, "POST", endpoint + "/" + action) if action != "replay" else None
                _ = hold_contended.wait()
                self.assertEqual(waits, [True])
                expiring = workers.submit(expire, hold_id) if expire_hold else None
                if expiring is not None:
                    self.assertTrue(expiry_checked.wait(TEST_HANG_GUARD_SECS))
                    pending = (store / send_hold.HOLD_FOLDER / f"{hold_id}.json").read_text(encoding="utf-8")
                    self.assertEqual(json.loads(pending)["state"], "pending")
                self.assertEqual(list_records.load(keeper, item.id).state, item.state)
                finish_studio.set()
                self.assertEqual(reading.result(timeout=TEST_HANG_GUARD_SECS),
                                 (200, page_frame.complete_detail(studio_page_body)))
                if expiring is not None:
                    expiring.result(timeout=TEST_HANG_GUARD_SECS)
                if undo_error != "none":
                    status, reply = request("POST", endpoint + "/send")
                    self.assertEqual(status, 200, reply)
                    self.assertEqual(list_records.load(keeper, item.id).state, item.state)
                    finish_undo.set()
                if changing is not None:
                    status, reply = changing.result(timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(status, 503 if undo_error == "write" else 200, reply)
                    if action == "undo" and undo_error != "write":
                        self.assertEqual(json.loads(reply), {"outcome": "undone"})
                status, reply = request("GET", endpoint)
                if action == "undo" and undo_error != "write":
                    self.assertEqual(status, 404, reply)
                    self.assertEqual(json.loads(reply)["hold_state"], "undone")
                    self.assertEqual(list_records.load(keeper, item.id).state, item.state)
                else:
                    self.assertEqual(status, 200, reply)
                    self.assertEqual(list_records.load(keeper, item.id).state, list_records.ItemState.CLOSED)
                if undo_error == "sync":
                    scheduling.assert_called_once()
                    sending.assert_not_called()
            finally:
                finish_studio.set()
                finish_undo.set()
                studio_started.set()
                hold_contended.abort()
                server.shutdown()
                serving.result(timeout=TEST_HANG_GUARD_SECS)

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
        _ = copy_console_config_fixture(checkout / "config", configuration)
        _ = shutil.copyfile(checkout / "config" / "console.conf", configuration / "console.conf")
        _ = write_config_fixture(configuration / "console.conf", f"page.list.owner={keeper}\n")
        _ = write_config_fixture(configuration / "review_links.conf", "undo_seconds=60\n")
        build_root = temporary / "build"
        build_root.mkdir()
        _ = write_config_fixture(configuration / "build_folders.conf",
                                 f"roots.build={build_root}\nroots.build.natedev={build_root}\n")
        with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(store / "records"),
                                     "STAFF_FILE": str(staff_file), "CONF_DIR": str(configuration)}):
            item = the_list.add(keeper, "Private List item", owner=list_records.UnassignedOwner.NATE,
                                source="morty", changes={})
            pending_item = the_list.add(keeper, "Another private item", owner=list_records.UnassignedOwner.NATE,
                                        source="morty", changes={})

        tailscale = temporary / "tailscale"
        _ = tailscale.write_text("#!/bin/sh\necho 127.0.0.1\n")
        tailscale.chmod(0o755)
        other_store = temporary / "other-store"
        rebuild_cache = temporary / "rebuild-cache"
        _ = (configuration / "statusline.conf").write_text(f"rebuild.cache={rebuild_cache}\n")
        _ = rebuild_cache.write_text("rebuild mac\n0\n")
        environment = {**os.environ, "PATH": str(temporary), "CLAUDE_PYTHON": sys.executable,
                       "CONF_DIR": str(configuration), "MODELS_CONFIG_FILE": str(configuration / "models.conf"),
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
                    connection.request("GET", studio_page.PAGE_PATH, headers={"If-None-Match": 'W/"prior-studio"'})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    page = response.read()
                    self.assertIn(b"Private List item", page)
                    self.assertIn(b'data-owner-new aria-label=', page)
                    connection.request("GET", review_page.NEW_ITEM_PATH + "?page=list")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    options = cast(dict[str, object], json.loads(response.read()))
                    self.assertEqual(options["recipients"], [{"id": keeper, "name": "morty", "proposal": True}])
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
                    remove = urlencode(fields | {"action": "remove"})
                    connection.request("POST", studio_page.PAGE_PATH, remove, headers)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertIn(b'"item_state": "Closed"', response.read())
                    pending_request = uuid4().hex
                    pending_remove = urlencode(fields | {"action": "remove", "id": pending_item.id,
                        "request": pending_request, "token": list_page.request_token(store, keeper, pending_item.id,
                                                                                      pending_request)})
                    origin = {"Origin": f"http://127.0.0.1:{port}"}
                    hold_headers = headers | origin | {send_hold.HOLD_HEADER: "1"}
                    connection.request("POST", studio_page.PAGE_PATH, pending_remove, hold_headers)
                    response = connection.getresponse()
                    pending = cast(dict[str, object], json.loads(response.read()))
                    self.assertEqual((response.status, response.getheader("X-Send-Hold")), (202, "held"), pending)
                    with (patch.dict(os.environ, {"CONF_DIR": str(configuration)}),
                          scratch.copy_record_lock(store)):
                        console_folder = store / change_page.CONSOLE_FOLDER
                        shutil.rmtree(console_folder)
                        connection.request("GET", studio_page.PAGE_PATH)
                        response = connection.getresponse()
                        _ = response.read()
                        with self.subTest("a refresh during removal cannot recreate the console folder"):
                            self.assertFalse(console_folder.exists())
                            self.assertEqual(response.status, 503)
                        connection.request("POST", studio_page.PAGE_PATH, remove, headers)
                        response = connection.getresponse()
                        _ = response.read()
                        with self.subTest("Remove during removal cannot recreate the console folder"):
                            self.assertFalse(console_folder.exists())
                            self.assertEqual(response.status, 503)
                        connection.request("POST", studio_page.PAGE_PATH, pending_remove, hold_headers)
                        response = connection.getresponse()
                        self.assertEqual(response.status, 503, response.read())
                        hold_folder = store / send_hold.HOLD_FOLDER
                        shutil.rmtree(hold_folder)
                        connection.request("POST", f"{send_hold.HOLD_PATH}/{pending['hold']}/undo", headers=origin)
                        response = connection.getresponse()
                        with self.subTest("Undo during removal cannot recreate the hold folder"):
                            self.assertEqual(response.status, 503, response.read())
                            self.assertFalse(hold_folder.exists())
                        request = send_hold.new_hold_id()
                        connection.request("POST", f"{send_hold.HOLD_PATH}/{request}/send",
                                           headers=origin | {send_hold.REQUEST_HEADER: request})
                        response = connection.getresponse()
                        with self.subTest("Early release during removal cannot recreate the hold folder"):
                            self.assertEqual(response.status, 503, response.read())
                            self.assertFalse(hold_folder.exists())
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
            # The script start is tested in test_list_fixture_serves_private_records_and_exits_when_the_folder_is_removed.
            with (patch.dict(os.environ, {"PATH": str(root), "REVIEW_LINKS_ROOT": str(root / "snapshots"),
                                          "SHOWRUNNER_STATE_DIR": str(root / "state")}),
                  patch.object(serve, "ReviewLinksServer",
                               side_effect=AssertionError("The server must not start without a Tailscale address.")),
                  redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
                result = serve.main(["--port", "0"])
            self.assertNotEqual(result, 0)
            self.assertIn("tailscale", errors.getvalue().lower())


class ReviewLinksConfigTests(unittest.TestCase):
    def test_service_polls_read_settings_only_when_a_check_is_due(self) -> None:
        server = serve.ReviewLinksServer.__new__(serve.ReviewLinksServer)
        server.kill_actions = cast(kill_action.KillActions, Mock(spec=kill_action.KillActions))
        server.mode = serve.ServerMode.LIVE
        server.forward = None
        server.next_attachment_retry = 105.0
        server.next_list_projection_check = 500.0
        server.watch_disks = True
        server.next_disks_check = 500.0
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        server.page_captures = serve.PageCaptures(root / "captures")
        server.send_holds = serve.StudioSendHolds(root / send_hold.HOLD_FOLDER, send_hold.replay_to("127.0.0.1", 1))
        server.review_attempts = serve.ReviewSaveAttempts(root / "attempts")
        server.next_tailscale_check = 200.0
        server.next_sweep = 300.0
        server.snapshot_sweep = None
        server.studio_cache = cast(studio_cache.StudioPageCache, Mock(readers=Mock(start_order=StartOrder())))
        server.next_code_check = 400.0
        server.bound_address = "127.0.0.1"
        server.root = Path("unused")
        server.store_folder = root
        with (patch.object(server, "_stopping", threading.Event(), create=True),
              patch.object(time, "monotonic", return_value=100.0) as elapsed,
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
            assert server.snapshot_sweep is not None
            server.snapshot_sweep.join(TEST_HANG_GUARD_SECS)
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
                _ = settings.write_text("# range: 0..\nsnapshot_retention_seconds=100\n"
                                        + "# range: 0..60\npage_typing_quiet_seconds=2\n")
                self.assertEqual(serve.sweep_snapshots(root, 50), 0)
                self.assertTrue(snapshot.is_dir())
                _ = settings.write_text("# range: 0..\nsnapshot_retention_seconds=1\n"
                                        + "# range: 0..60\npage_typing_quiet_seconds=2\n")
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
                    "card_fade_out_ms", "card_fade_in_ms", "save_fault.repeat_minutes"):
            with self.subTest(key=key):
                self.assertEqual(settings.whole(key), int(values[key]))
        for key in ("page_refresh_seconds", "unrouted_alert_retry_seconds",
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
              patch.object(sys, "platform", "linux"),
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
