"""Test serve new_items."""
from __future__ import annotations
from scripts.review_links import review_save_bug
from scripts.production.question_test_support import legacy_question_store
from scripts.production import (
    list_destination, list_records, list_settings, list_exchange, change_review, change_routing, investigation, record_store,
    staff, the_list, tidy_wrapped, unrouted_alert, update_registration, waiting_why,
)
from scripts.lint.memory_test_support import write_config_fixture
import contextlib
import base64
import hashlib
import html
import io
from itertools import product
import json
import gzip
import os
import secrets
import shlex
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import zlib
from scripts.production.staff_test_support import legacy_producer_fixture, fixture_member
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from http.client import HTTPConnection, RemoteDisconnected, parse_headers
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch
from typing import BinaryIO, cast, override
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from scripts.aws_target import aws_page
from scripts.alerts import switch
from scripts.agents import remote
from scripts.agents.remote import local_machine
from scripts.build_queue import memory_feed, memory_files
from scripts.disks import disks_page
from scripts.message import send_result
from scripts.review_links.test_page_question import question_outcome
from scripts.review_links.browser_test_support import Chrome, browser_stall_text, shared_chrome
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links import (
    capture_profile, console_tune, for_you_page, item_details, new_item_dialog, page_frame, reply_proofs, reply_tokens,
    review_link, review_submissions,
    accounts_page, alerts_page, answer_sources, change_browser, change_page, console, image_store, images,
    list_page, new_item, placement_disk, review_actions, review_page, review_items, send_hold,
    serve, settings_page, studio_page, workflow_page,
)
from scripts.lib import atomic_file, conf, live_settings, machines, user_zone, zone
from scripts.lib.process_group import run_process_group
from scripts.lib.socket_test_support import browser_socket_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.review_links.review_links_test_support import (
    png_chunk, HttpReply, fake_firefox, FIXTURE_CAPTURE, FIXTURE_CAPTURE_LIMIT, FIXTURE_DOCUMENT, live_capture,
    capture_fields, setUpModule as setUpModule, capture_sender, new_item_notice_log, read_new_item_notices,
    ReviewLinksServerFixture,
)


class ReviewLinksServerTests(ReviewLinksServerFixture):
    def test_remote_staff_reads_reuse_the_snapshot_until_it_expires(self) -> None:
        case = self.review_fixture(changes=1)
        change = next(item for item in review_items.read(case.root) if item.type == review_items.ReviewType.CHANGE)
        keeper = fixture_member("producer", name="morty").id
        item = the_list.add(keeper, "Read the published review", owner=list_records.UnassignedOwner.NATE,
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
              patch.object(console_tune, "publish_setting", return_value=console_tune.Saved()),
              patch.dict(os.environ, {"AGENT_NOTES_DIR": str(self.root.parent / "agents")}),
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
        limits = new_item_dialog.read_new_item_limits()
        oversized = limits.body_read_bytes + limits.capture_read_chars + 1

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
                (encoded(payload), '', {'Content-Length': str(oversized)}, 400),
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
                self.assertEqual(self.failed_new_item(encoded(payload)).status, 503)
            self.assertEqual(cache.get().records, {})
            with patch.object(change_page, "send_to_staff") as send:
                repeated = self.repeat_new_item(encoded(payload))
                self.assertEqual((repeated.status, json.loads(repeated.body)), (400, {"error": "Pick a producer."}))
                send.assert_not_called()
            self.assertEqual(cache.get().records, {})
            unavailable = encoded({**asdict(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id)),
                                   'token': token})
            with patch.object(review_submissions, 'submit',
                              side_effect=reply_tokens.UnavailableReplyWait("Cannot find the note for this item.")):
                refused = self.failed_new_item(unavailable)
            self.assertEqual((refused.status, json.loads(refused.body)),
                             (503, {"error": "Cannot find the note for this item. Try Send again."}))
            self.assertEqual(self.repeat_new_item(unavailable).status, 400)
            with self.subTest(limit="new_item.max_bug_page_state_bytes"):
                configuration = conf.path("review_links")
                self.addCleanup(configuration.write_bytes, configuration.read_bytes())
                _ = write_config_fixture(configuration, "new_item.max_total_image_bytes=3\n"
                                         + "new_item.max_bug_page_state_bytes=1\n")
                body = encoded(payload) + b" " * (512 * 1024)
                with patch.object(change_page, "send_to_staff"):
                    reply = self.new_item_http(body, finished=True)
                self.assertEqual((reply.status, json.loads(reply.body)),
                                 (400, {"error": "Invalid New item request size."}))
                self.assertEqual(cache.get().records, {})

    def test_new_item_accepts_a_request_at_the_machine_limits(self) -> None:
        case = self.review_fixture(list_keeper=False)
        producer = fixture_member("producer", name="fixture-producer")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        configuration = conf.path("review_links")
        self.addCleanup(configuration.write_bytes, configuration.read_bytes())
        _ = write_config_fixture(
            configuration,
            "# whole: 1..60\nnew_item.max_total_image_bytes=60\n"
            + "# whole: 1..\nnew_item.max_total_image_bytes.testhost=600\n"
            + "# whole: 1..128\nnew_item.max_page_data_bytes=128\n"
            + "# whole: 1..128\nnew_item.max_bug_page_state_bytes=128\n")
        words = "Check the worker queue today."
        request = case.submission_request(new_item_dialog.SubmissionKind.QUESTION, producer.id)
        body = self.new_item_body(replace(request, words=words))
        machine_request_bytes = 256 * 1024 + 800 + 128 + 128
        padded_body = body.ljust(machine_request_bytes, b" ")
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff") as deliver):
            with patch.object(conf, "local_host_key_name", return_value="otherhost"):
                refused = self.new_item_http(padded_body, finished=True)
                self.assertEqual((refused.status, json.loads(refused.body)),
                                 (400, {"error": "Invalid New item request size."}))
                deliver.assert_not_called()
            with patch.object(conf, "local_host_key_name", return_value="testhost"):
                limits = new_item_dialog.read_new_item_limits()
                self.assertEqual(limits.body_read_bytes, len(padded_body))
                reply = self.new_item_http(padded_body, finished=True)
                self.assertEqual(reply.status, 200, reply.body)
                deliver.assert_called_once()

    def test_new_item_route_lists_producers_and_uses_the_pages_assignee(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        unit = case.fixture.unit
        morty = fixture_member("producer", name="morty")
        dwight = fixture_member("producer", name="dwight")
        retired = fixture_member("producer", name="retired")
        _ = legacy_producer_fixture(retired.id, "test-profile")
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

    def test_each_new_item_asks_one_agent_for_a_summary_title(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        unit = case.fixture.unit
        producer = fixture_member("producer", name="dwight")
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\npage.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        words = "The console page server uses 647 MB after 20 days of run time and it must use much less than that now."
        kinds: tuple[new_item_dialog.SubmissionKind | new_item_dialog.ListKind, ...] = (
            new_item_dialog.SubmissionKind.BUG, "enhancement", "feature", new_item_dialog.SubmissionKind.INVESTIGATION, "task",
            new_item_dialog.SubmissionKind.QUESTION, new_item_dialog.SubmissionKind.PROPOSAL)
        other = fixture_member("producer", name="other")
        assignments = (new_item_dialog.ProducerAssigns(), new_item_dialog.ChosenAssignee(unit.id))
        command_filing = new_item_dialog.CommandFiling(new_item_dialog.SessionFiler("fixture-session"),
                                                       new_item_dialog.FilingWords.NATE)
        cases = (*product(kinds, (None, new_item_dialog.NoCommandFiling.RECORDED), (True,), assignments),
                 *product(kinds[:1], (command_filing,), (True, False), assignments),
                 (kinds[0], None, True, new_item_dialog.ChosenAssignee(other.id)))
        for kind, filing, nate_filed, assignment in cases:
            assignee = assignment.id if isinstance(assignment, new_item_dialog.ChosenAssignee) else None
            source = nullcontext() if nate_filed else patch.object(the_list, "nate_filed_with_new_item", return_value=False)
            with (self.subTest(kind=kind, filing=filing, nate_filed=nate_filed, assignee=assignee), source,
                  patch.object(self.server, "review_cache", cache),
                  patch.object(self.server, "delivery_status", case.status), capture_sender("send_message") as send):
                request = new_item_dialog.NewItemRequest(
                    "r6-" + uuid4().hex, kind, producer.id, words, new_item_dialog.NoEvidence(), page="list",
                    page_recipient=new_item_dialog.PageRecipient.PRODUCER, assignment=assignment)
                body = cast(dict[str, object], json.loads(self.new_item_body(request)))
                if filing is not None:
                    # /new_item sends the List window fields with a command notice.
                    body["notice"] = new_item_dialog.SubmissionNotice(kind, from_command=True, filing=filing).fields()
                reply = self.new_item_http(json.dumps(body).encode(), finished=True)
                self.assertEqual(reply.status, 200, reply.body)
                saved = cast(dict[str, str], json.loads(reply.body))
                row = list_records.load(morty.id, f"L{saved['list_number']}")
                self.assertEqual(row.producer, producer.id)
                messages = [cast(str, sent.args[2]) for sent in send.call_args_list]
                self.assertEqual([cast(str, sent.args[0]) for sent in send.call_args_list],
                                 [f"staff:{producer.id}", *([f"staff:{assignee}"] if assignee else [])])
                for message in messages:
                    self.assertIn(f"List item {row.number}", message.splitlines()[0])
                    self.assertNotIn(saved["id"], message.splitlines()[0])
                command = f'the_list.py update --id {row.id} --title "<title>"'
                # The producer writes the title if the List refuses the owner update of the assignee.
                owner_writes = nate_filed and assignee == unit.id
                asked = [not owner_writes, owner_writes] if assignee else [True]
                self.assertEqual([command in message for message in messages], asked)
                # The assignee answers first, so its copy has the command. The guide of a report is on the line before it.
                if assignee:
                    *guide, answer = messages[1].rpartition("\n\n")[2].splitlines()
                    self.assertTrue(answer.startswith(
                        f"~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py answer {row.id} "), messages[1])
                    guides = int(kind in tuple(new_item_dialog.SubmissionKind) and kind != new_item_dialog.SubmissionKind.QUESTION)
                    self.assertEqual((len(guide), messages[1].count("Answer with the result or a decision.")), (guides, guides))
                fix = kind in (new_item_dialog.SubmissionKind.BUG, "enhancement")
                self.assertEqual(['Start with "Fix:"' in message for message in messages], [fix and ask for ask in asked])

    def test_the_asked_agent_sets_the_title_of_a_bug_with_the_command_from_the_message(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        unit = case.fixture.unit
        producer = fixture_member("producer", name="dwight")
        other = fixture_member("producer", name="other")
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\npage.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = new_item_dialog.NewItemRequest(
            "r6-" + uuid4().hex, new_item_dialog.SubmissionKind.BUG, producer.id,
            "The page shows two Save buttons and only one of them saves the words.", new_item_dialog.NoEvidence(),
            page="review", page_recipient=new_item_dialog.PageRecipient.PRODUCER,
            assignment=new_item_dialog.ChosenAssignee(unit.id))
        title = "Fix: Show one Save button"
        for recipient, assignee, writer in ((producer, unit, unit), (producer, other, producer),
                                            (producer, keeper, producer), (keeper, None, keeper), (keeper, unit, unit)):
            with self.subTest(recipient=recipient.name, assignee=assignee.name if assignee else ""):
                filed = replace(request, request_id="r6-" + uuid4().hex, recipient_id=recipient.id,
                                assignment=(new_item_dialog.ChosenAssignee(assignee.id) if assignee
                                            else new_item_dialog.ProducerAssigns()))
                with (patch.object(self.server, "review_cache", cache),
                      patch.object(self.server, "delivery_status", case.status), capture_sender("send_message") as send):
                    reply = self.new_item_http(self.new_item_body(filed), finished=True)
                self.assertEqual(reply.status, 200, reply.body)
                row = list_records.load(keeper.id, f"L{cast(dict[str, str], json.loads(reply.body))['list_number']}")
                lines = [(cast(str, sent.args[0]), line) for sent in send.call_args_list
                         for line in cast(str, sent.args[2]).splitlines() if "the_list.py update" in line]
                (address, line), = lines
                self.assertEqual(address, f"staff:{writer.id}")
                self.assertEqual("--source" in line, writer == keeper)
                if writer == unit:
                    message = cast(str, send.call_args.args[2])
                    self.assertTrue(message.startswith(
                        f"New bug List item {row.number}. You are the assignee.\n\n"
                        + the_list.summary_title_request(row.id, list_records.ItemType.BUG)
                        + "\n\nNate's words:\n" + request.words), message)
                _, script, *options = shlex.split(line.strip("`").replace("<title>", title))
                self.assertTrue(script.endswith("/scripts/production/the_list.py"))
                errors = StringIO()
                with (patch.dict(os.environ, {"CODEX_THREAD_ID": writer.current_session, "CLAUDE_CODE_SESSION_ID": ""}),
                      redirect_stderr(errors)):
                    self.assertEqual(the_list.main(options), 0, errors.getvalue())
                saved = list_records.load(keeper.id, row.id)
                self.assertEqual((saved.title, saved.log[-1].source), (title, writer.name))
                self.assertIn(title.encode(), self.studio_detail(keeper.id, saved).body)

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
                    row = list_records.load(morty.id, f"L{saved['list_number']}")
                    self.assertEqual((row.owner, row.producer, row.unit, row.reviews),
                                     (assignee.id if assignee else producer.id, producer.id,
                                      assignee.name if assignee else "", ()))
                    self.assertIsInstance(row.report, list_records.ListReport)
                    assert isinstance(row.report, list_records.ListReport)
                    self.assertEqual(row.report.evidence_key, saved["key"])
                    self.assertEqual((saved["list_owner"], saved["list_producer"]),
                                     (assignee.name if assignee else producer.name, producer.name))
                    retry = self.new_item_http(body, finished=True)
                    self.assertEqual(retry.status, 200, retry.body)
                    repeated = cast(dict[str, str], json.loads(retry.body))
                    self.assertEqual(repeated["version"], cache.get().version)
                    self.assertEqual(repeated, saved | {"version": repeated["version"]})
                    if assignee is None:
                        send.assert_called_once_with(f"staff:{producer.id}", change_page.SENDER, ANY)
                    else:
                        primary, copy = send.call_args_list
                        self.assertEqual(primary.args[0], f"staff:{producer.id}")
                        self.assertIn(f"{assignee.name} is the assignee.", cast(str, primary.args[2]))
                        self.assertEqual(copy.args[0], f"staff:{assignee.id}")
                        message = cast(str, copy.args[2])
                        self.assertEqual(message.splitlines()[0], f"New investigation List item {row.number}. You are the assignee.")
                        list_reply = review_submissions.list_reply(str(row.report.submission_scope))
                        assert list_reply is not None and list_reply.guide
                        self.assertTrue(message.endswith(
                            "\n\nNate's words:\n" + request.words + "\n\n" + list_reply.guide + "\n"
                            + the_list.question_answer_command(morty.id, row.id, saved["id"])), message)
                        self.assertEqual(message.count("Answer with"), 1)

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

            with self.subTest("New evidence"):
                target = urlsplit(row.evidence)
                self.assertEqual(target.path, "/console/")
                self.assertEqual(parse_qs(target.query), {
                    "page": ["studio"], "at.studio": ["/console/studio/card?" + urlencode({"body": saved["key"]})],
                })
                self.assertIn(b'href="' + html.escape(row.evidence, quote=True).encode() + b'"', self.studio_detail(keeper.id, row).body)
            with self.subTest("Native Waiting reason"):
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(waiting_why.main([
                        "--root", str(case.root), "set", "--item", str(saved["key"]),
                        "--text", "The owner checks the new build.",
                    ]), 0)
                self.assertEqual(output.getvalue(), "")
                detail = self.studio_detail(keeper.id, row)
                self.assertEqual(detail.status, 200)
                self.assertIn(b'class="review-waiting-why">Waiting reason: The owner checks the new build.</span>', detail.body)
                studio = self.request(studio_page.PAGE_PATH)
                self.assertRegex(studio.body, rb'\.review-waiting-why\{[^}]*color:var\(--ink-3\);font-size:\.85em')

            _ = the_list.update(keeper.id, row.id, {"owner": owner.id, "producer": keeper.id}, source="morty")
            retry = self.new_item_http(body, finished=True)
            self.assertEqual(retry.status, 200, retry.body)
            saved = cast(dict[str, object], json.loads(retry.body))
            self.assertEqual((saved["list_number"], saved.get("list_owner"), saved.get("list_producer")),
                             (row.number, owner.name, keeper.name))

            with self.subTest("Legacy Note and Evidence share a URL"):
                legacy = "https://example.invalid" + review_page.PAGE_PATH + "?" + urlencode({"item": saved["key"]})
                _ = the_list.update(keeper.id, row.id, {"evidence": legacy}, source="morty")
                path = list_records.folder(keeper.id) / f"{row.id}.md"
                _ = path.write_text(path.read_text().replace("## Log\n\n",
                    f"## Log\n\n- 2020-01-01 12:00:00+00:00 {legacy} — morty\n", 1))
                detail = self.studio_detail(keeper.id, row).body
                href = html.escape("https://example.invalid" + row.evidence, quote=True).encode()
                links = detail.split(b'<section class="item-links">', 1)[1].split(b"</section>", 1)[0]
                self.assertIn(b'href="' + href + b'" target="_blank" rel="noopener">Review item</a>'
                              + b'<span class="item-link-field">Note</span>', links)
                log = detail.split(b'<ol class="list-log">', 1)[1].split(b"</ol>", 1)[0]
                self.assertNotIn(b'href="' + legacy.encode() + b'"', log)
                self.assertEqual(log.count(b'href="' + href + b'"'), 2)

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
        path = review_items.source_path(cache.get().records[saved["key"]])
        self.assertEqual(path.name, saved["id"] + ".md")
        self.assertIsNotNone(list_records.load_question_item(path).conversation)
        self.assertFalse(list(record_store.default_question_folder(producer.id).glob("*.md")))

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
  const saved = await filed;
  if (!saved.detail.id.startsWith(__PREFIX__)) failures.push('Send returned the wrong item number.');
 } catch (error) {
  failures.push(String(error));
 }
 await nativeFetch('/probe-result', {method:'POST', body:JSON.stringify(failures)});
});
</script>'''.replace("__MORTY__", json.dumps(morty.id))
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
        for route in (list_settings.Route.SOURCE, list_settings.Route.MOVED):
            complete.clear()
            list_settings.write_routes(list_records.folder(morty.id), {list_settings.Family.INVESTIGATIONS: route})
            prefix = "I" if route is list_settings.Route.SOURCE else "L"
            script = probe.replace("__PREFIX__", json.dumps(prefix))
            _ = (folder / memory_files.PAGE_NAME).write_text(memory_feed.page_document(60).replace("</body>", script + "</body>"))
            profile = self.root.parent / ("profile-" + route.value)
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
            send.assert_called_once_with(f"staff:{morty.id}", change_page.SENDER, ANY)
            self.assertIn("\nYou assign it.\n", cast(str, send.call_args.args[2]))
            if route is list_settings.Route.MOVED:
                self.assertEqual(len(the_list.records(morty.id)), 2)
                continue
            bug, = investigation.records(morty.id)
            item = next(item for item in cache.get().records.values() if item.title == bug.title and item.owner == morty.id)
            details = review_items.submission_origin(item)
            assert isinstance(details, new_item_dialog.ReviewSubmission)
            self.assert_no_saved_submission_page(review_items.source_path(item))
            self.assertEqual(details.assignment, new_item_dialog.ProducerAssigns())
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
            self.assertEqual(list_records.load(keeper.id, f"L{saved['list_number']}").producer, producer.id)
            send.assert_called_once_with(f"staff:{producer.id}", change_page.SENDER, ANY)

    def test_new_item_options_refuse_an_unpublished_host(self) -> None:
        host = f"other.invalid:{self.port}"
        with (patch.object(self.server, "verified_tailscale_address", self.server.bound_address),
              patch.object(staff, "is_owner", return_value=True),
              patch.dict(os.environ, {"REVIEW_LINKS_HOST": ""})):
            reply = self.new_item_http(headers={"Host": host, "Origin": f"http://{host}"})
        self.assertEqual((reply.status, json.loads(reply.body)),
                         (403, {"error": "Open the dialog from a console page owner."}))

    def test_unusable_new_item_limit_keeps_the_draft_for_retry(self) -> None:
        _, cache, request = self.page_bug_fixture()
        configuration = conf.path("review_links")
        self.addCleanup(configuration.write_bytes, configuration.read_bytes())
        body = self.new_item_body(request)
        _ = write_config_fixture(configuration, "# whole: 1..4\nnew_item.max_images=0\n")
        with patch.object(change_page, "send_to_staff") as deliver, redirect_stderr(StringIO()) as errors:
            response = self.failed_new_item(body)
            self.assertEqual(response.status, 503, response.body)
            problem = cast(dict[str, str], json.loads(response.body))
            self.assertIn("Try Send again", problem["error"])
            self.assertIn("new_item.max_images='0'", errors.getvalue())
            self.assertEqual(cache.get().records, {})
            deliver.assert_not_called()
            _ = write_config_fixture(configuration, "new_item.max_images=4\n")
            self.assertEqual(self.repeat_new_item(body).status, 200)
            self.assertEqual(len(cache.get().records), 1)
            deliver.assert_called_once()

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
        _ = write_config_fixture(config, f"page.review.owner={owner.id}\npage.aws.owner={aws.id}\n"
                                 + f"page.list.owner={other.id}\npage.review.label=Review\n"
                                 + "page.aws.label=AWS\npage.studio.label=Studio\n")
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
                ("aws", builds,
                 "(why builds? because aws owns the AWS page and builds is its showrunner!)"),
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
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        with patch.object(self.server, "review_cache", cache):
            review = self.request(review_page.PAGE_PATH)
            options = self.new_item_http(query="?page=review")
        self.assertEqual(review.status, 200)
        self.assertEqual(review.body.count(b'data-owner-new aria-label="New item"'), 1)
        self.assertEqual(review.body.count(b'<dialog id="review-new-item"'), 1)
        self.assertEqual(options.status, 200)
        fields = cast(dict[str, object], json.loads(options.body))
        self.assertEqual((fields["page_owner"], fields["page_owner_reason"]), ("", ""))
        self.assertEqual(fields["recipients"], [{"id": other.id, "name": other.name, "proposal": True}])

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
        assert isinstance(row.report, list_records.ListReport)
        self.assertEqual(row.report.evidence_key, saved["key"])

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
        assert isinstance(row.report, list_records.ListReport)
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
        assert isinstance(row.report, list_records.ListReport)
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
        capture = live_capture(replace(FIXTURE_CAPTURE, place=list_page.PAGE_PATH))
        key = server.page_captures.start(capture, limit=FIXTURE_CAPTURE_LIMIT)
        image = new_item_dialog.PageScreenshot(base64.b64decode(PNG), new_item_dialog.PageViewport(876, 640, True))
        _ = server.page_captures.complete(key, image)
        body = json.dumps({**asdict(request), "token": server.new_item_token, "capture_key": key}).encode()

        with (patch.object(server, "review_cache", cache),
              patch.object(server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff") as deliver):
            with patch.object(review_actions, "prepare_submission_deliveries", side_effect=OSError("Delivery setup stopped.")):
                filed = self.new_item_http(body, finished=True)
            self.assertEqual(filed.status, 200, filed.body)
            original, = investigation.records(owner.id)
            self.assertEqual(the_list.records(owner.id), [])
            deliver.assert_not_called()
            with patch.object(server, "page_captures", serve.PageCaptures(self.root / ".review-link-empty-captures")):
                retry = self.new_item_http(body, finished=True)
                self.assertEqual(retry.status, 200, retry.body)
                self.assertEqual(json.loads(retry.body)["list_number"], json.loads(filed.body)["list_number"])
                saved = cast(dict[str, str], json.loads(retry.body))
                self.assertEqual(self.new_item_http(body, finished=True).status, 200)
                replacement = server.page_captures.start(capture, limit=FIXTURE_CAPTURE_LIMIT)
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
        assert isinstance(row.report, list_records.ListReport)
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

        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        for page, route, old_receipt in (
                ("list", new_item_dialog.PageRecipient.SELECTED, False),
                ("list", new_item_dialog.PageRecipient.SELECTED, True),
                ("review", new_item_dialog.PageRecipient.SELECTED, False),
                ("review", new_item_dialog.PageRecipient.PRODUCER, False)):
            with self.subTest(page=page, route=route, old_receipt=old_receipt):
                draft = replace(request, page=page, request_id="r6-" + uuid4().hex,
                                words=f"File from {page} with {route}. Old receipt: {old_receipt}.",
                                page_recipient=route)
                body = self.new_item_body(draft)
                with (patch.object(server, "review_cache", cache),
                      patch.object(server, "delivery_status", case.status),
                      capture_sender("send_message") as send):
                    with patch.object(review_actions, "prepare_submission_deliveries",
                                      side_effect=OSError("Delivery setup stopped.")):
                        if page == "list":
                            self.assertEqual(self.new_item_http(body, finished=True).status, 200)
                        else:
                            self.assertEqual(self.failed_new_item(body).status, 503)
                    filed, = (record for record in investigation.records(owner.id) if record.question == draft.words)
                    if old_receipt:
                        folder = self.submission_draft_folder(draft.request_id)
                        for location in (folder, folder.parent / ".draft-index" / folder.name):
                            receipt = location / "receipt.json"
                            fields = cast(dict[str, object], json.loads(receipt.read_bytes()))
                            del fields["draft_delivery_replay"]
                            _ = receipt.write_text(json.dumps(fields))
                    if page == "review":
                        studio_retry = self.new_item_http(
                            self.new_item_body(replace(draft, page="studio")), finished=True)
                        self.assertEqual(studio_retry.status, 409, studio_retry.body)
                        fields = cast(dict[str, object], json.loads(studio_retry.body))
                        self.assertEqual((fields["id"], fields["code"]), (filed.id, "already_filed"))
                        self.assertNotIn("key", fields)
                        send.assert_not_called()
                    edited = self.new_item_body(replace(draft, page="studio", words="Edited after the delivery stopped."))
                    retry = self.new_item_http(edited, finished=True)
                    self.assertEqual(retry.status, 409, retry.body)
                    fields = cast(dict[str, object], json.loads(retry.body))
                    self.assertEqual((fields["id"], fields["code"]), (filed.id, "already_filed"))
                    if page == "list" and not old_receipt:
                        self.assertEqual(fields["key"], f"investigation/{owner.id}/{filed.id}")
                        self.assertEqual(self.new_item_http(edited, finished=True).status, 409)
                        send.assert_called_once()
                    else:
                        self.assertNotIn("key", fields)
                        send.assert_not_called()
                        if page == "review":
                            self.assertEqual(self.repeat_new_item(body).status, 200)
                            send.assert_called_once()

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_a_page_can_save_after_the_server_restarts(self) -> None:
        token = self.server.new_item_token
        path = self.server.store_folder / serve.PAGE_TOKEN_FILE
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.request("/" + serve.PAGE_TOKEN_FILE).status, 404)
        journal = StringIO()
        with redirect_stderr(journal):
            self.assertEqual(serve.page_token(self.server.store_folder), token)
            self.assertEqual(journal.getvalue(), "")
            for damage in ("open to others", "cut"):
                with self.subTest(damage=damage):
                    if damage == "cut":
                        _ = path.write_text(token[:20], encoding="ascii")
                    else:
                        path.chmod(0o644)
                    changed = serve.page_token(self.server.store_folder)
                    self.assertNotEqual(changed, token)
                    self.assertEqual(path.read_text(encoding="ascii"), changed)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    token = changed
            path.unlink()
            path.mkdir()
            self.assertNotEqual(serve.page_token(self.server.store_folder), token)
        self.assertNotIn(token, journal.getvalue())

    def test_shared_dialog_opens_from_all_served_console_pages(self) -> None:
        from scripts.disks import disks_page
        from scripts.review_links import machines_page as console_machines_page
        from scripts.review_links.test_new_item_dialog import DialogFixture, capture_dialogs

        _ = write_config_fixture(conf.path("workflow"))
        owner = fixture_member("producer", name="console-owner")
        poc = self.root.parent / placement_disk.PAGE_NAME
        _ = poc.write_bytes(change_page.document("<h1>placement_disk</h1>"))
        jack_panel = self.root.parent / "jack-panel-hide.html"
        _ = jack_panel.write_bytes(change_page.document("<h1>Jack panel</h1>"))
        _ = write_config_fixture(conf.path("console"), "".join(
            f"page.{page}.owner={owner.id}\n" for page in sorted(page_frame.OWNER_PAGES))
            + f"placement_disk.file={poc}\njack_panel.file={jack_panel}\n")
        for name, leaf in (("aws_page", aws_page.PAGE_NAME), ("disks", disks_page.PAGE_NAME),
                           ("memory_feed", memory_files.PAGE_NAME)):
            folder = self.root / name
            folder.mkdir()
            _ = write_config_fixture(conf.path(name), f"output_folder={folder}\n")
            _ = (folder / leaf).write_bytes(change_page.document(f"<h1>{name}</h1>"))
        _ = change_page.console_folder(self.root)
        document = change_page.document("<h1>Console page</h1>")
        pages = {
            "accounts": accounts_page.PAGE_PATH,
            "alerts": alerts_page.PAGE_PATH,
            "aws": f"/aws_page/{aws_page.PAGE_NAME}",
            "builds": f"/memory_feed/{memory_files.PAGE_NAME}",
            "disks": f"/disks/{disks_page.PAGE_NAME}",
            "images": images.PAGE_PATH,
            "jack_panel": placement_disk.JACK_PANEL_PATH,
            "list": list_page.PAGE_PATH,
            "machines": console_machines_page.PAGE_PATH,
            "placement_disk": placement_disk.PAGE_PATH,
            "rebuilds": f"/console/{change_page.REBUILDS_NAME}",
            "review": review_page.PAGE_PATH,
            "settings": settings_page.PAGE_PATH,
            "studio": studio_page.PAGE_PATH,
            "workflow": workflow_page.PAGE_PATH,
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
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(accounts_page, "render_with_facts", return_value=accounts_page.AccountsRender(document, 0, 0)),
              patch.object(console_machines_page, "render", return_value=document),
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
                    owner_page = "studio" if page in ("list", "studio") else serve.CONSOLE_DOCUMENTS.get(path, page)
                    self.assertIn(f'data-page-owner="{owner_page}"'.encode(), response.body)
                    label = "New item" if owner_page == "list" else f"New item for {owner.name}"
                    self.assertIn(f'aria-label="{label}"'.encode(), response.body)
                    documents[index] = response.body.replace(b"</body>", probe + b"</body>")
                    fixtures[index] = DialogFixture(self.root)
        self.assertEqual(len(documents), len(pages))
        capture_dialogs(fixtures, pages=documents)
        for page, fixture in zip(pages, fixtures.values(), strict=True):
            with self.subTest(page=page):
                self.assertEqual(fixture.results, [])

    def test_alerts_page_serves_its_rows_and_saves_one_row_switch(self) -> None:
        owner = fixture_member("producer", name="console-owner")
        _ = write_config_fixture(conf.path("console"), f"page.alerts.owner={owner.id}\n")
        _ = write_config_fixture(conf.path(switch.FILE), f"{switch.KEY}={switch.NONE}\n")
        origin = f"http://127.0.0.1:{self.port}"
        page = self.request(alerts_page.PAGE_PATH)
        self.assertEqual(page.status, 200, page.body)
        self.assertIn(b'data-page-owner="alerts"', page.body)
        self.assertIn(b"data-alerts", page.body)
        self.assertEqual(self.post(alerts_page.PAGE_PATH, "alert=4&switch=on", origin=origin)[0], 403)
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        with patch.object(console_tune, "publish_setting", return_value=console_tune.Saved()) as publish:
            self.assertEqual(self.post(alerts_page.PAGE_PATH, "alert=4&switch=on", origin=origin),
                             (200, b'{"switch": "on"}'))
            for body in ("alert=4&switch=maybe", "alert=4&switch=on&switch=off", "switch=on", "alert=9&switch=on"):
                with self.subTest(body=body):
                    self.assertEqual(self.post(alerts_page.PAGE_PATH, body, origin=origin)[0], 400)
            self.assertEqual(self.post(alerts_page.PAGE_PATH, "alert=4&switch=off")[0], 403)
        publish.assert_called_once()
        self.assertEqual(publish.call_args.args, (switch.FILE, switch.KEY, "none"))
        with patch.object(console_tune, "publish_setting", return_value=console_tune.SaveFailed("tune refused")):
            self.assertEqual(self.post(alerts_page.PAGE_PATH, "alert=4&switch=off", origin=origin),
                             (503, b'{"reason": "tune refused"}'))
        mark = {"level": "urgent", "name": "1 alert active"}
        with (patch.object(alerts_page, "nav_alert", return_value=mark),
              patch.object(console, "for_you_payload", return_value={"available": True, "count": 0})):
            reply = self.request("/console/for-you.json?view=console")
        self.assertEqual(cast(dict[str, object], json.loads(reply.body))["alerts"], mark)

    def test_alerts_receiver_moves_the_live_duty_and_reports_a_staff_refusal(self) -> None:
        origin = f"http://127.0.0.1:{self.port}"
        duty = staff.Duty.AWS_NOTICES
        first = fixture_member("showrunner", name="first-receiver")
        second = fixture_member("producer", name="second-receiver")
        _ = write_config_fixture(conf.path("aws_target"), f"notification_recipient={duty}\n")
        _ = write_config_fixture(conf.path("production_backup"), "failure_alert_recipient=backup-alerts\n")
        _ = write_config_fixture(conf.path("prompt_ledger"), "alert_to=prompt-ledger-alerts\n")
        _ = write_config_fixture(conf.path("settings"), "local_key_notice_to=settings-key-notices\n")
        _ = write_config_fixture(conf.path("console"), "owner.default=missing-owner\n")
        unassigned = self.request(alerts_page.PAGE_PATH)
        self.assertIn(b'data-receiver="21" data-duty="aws-notices" data-holder="" data-current=""', unassigned.body)
        initial = urlencode({"alert": 21, "duty": duty, "recipient": first.id})
        self.assertEqual(self.post(alerts_page.PAGE_PATH, initial, origin=origin)[0], 403)
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            status, body = self.post(alerts_page.PAGE_PATH, initial, origin=origin)
        self.assertEqual((status, json.loads(body)), (200, {"receiver": first.name}))
        request = urlencode({"alert": 21, "duty": duty, "recipient": second.id})
        self.assertIn(b"first-receiver holds the duty aws-notices", self.request(alerts_page.PAGE_PATH).body)
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            self.assertEqual(self.post(alerts_page.PAGE_PATH, request)[0], 403)
            stale = request.replace("aws-notices", "backup-alerts")
            self.assertEqual(self.post(alerts_page.PAGE_PATH, stale, origin=origin)[0], 400)
            refused = request.replace(second.id, "missing-recipient")
            status, body = self.post(alerts_page.PAGE_PATH, refused, origin=origin)
            self.assertEqual((status, json.loads(body)), (400, {
                "reason": "missing-recipient: choose an active unit, showrunner, or producer by staff ID or unique name",
            }))
            self.assertIn(b"first-receiver holds the duty aws-notices", self.request(alerts_page.PAGE_PATH).body)
            status, body = self.post(alerts_page.PAGE_PATH, request, origin=origin)
        self.assertEqual((status, json.loads(body)), (200, {"receiver": second.name}))
        holder = staff.duty_holder(staff.snapshot(), duty)
        assert isinstance(holder, staff.StaffRow)
        self.assertEqual(holder.id, second.id)
        self.assertIn(b"second-receiver holds the duty aws-notices", self.request(alerts_page.PAGE_PATH).body)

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
                self.assertTrue(response.body.endswith(page_frame.STUDIO_DETAIL_END.encode()))

    def test_jack_panel_page_reads_its_file_on_each_request(self) -> None:
        owner = fixture_member("producer", name="console-owner")
        poc = self.root.parent / "jack-panel-hide.html"
        _ = write_config_fixture(conf.path("console"), f"page.jack_panel.owner={owner.id}\njack_panel.file={poc}\n")
        missing = self.request(placement_disk.JACK_PANEL_PATH)
        self.assertEqual(missing.status, 503, missing.body)
        self.assertIn(b"The Jack panel page is not available.", missing.body)
        for heading in (b"Jack panel", b"Jack panel revised"):
            with self.subTest(heading=heading):
                _ = poc.write_bytes(b'<!doctype html><html><head><title>POC</title></head><body>'
                                    + b'<aside aria-labelledby="title"><h1 id="title">' + heading + b'</h1></aside>'
                                    + b'<main id="stage"></main></body></html>')
                response = self.request(placement_disk.JACK_PANEL_PATH)
                self.assertEqual(response.status, 200, response.body)
                self.assertNotIn("content-security-policy", response.headers)
                panel, _, scene = response.body.partition(b'</aside>')
                self.assertIn(b'data-page-owner="jack_panel"', panel)
                self.assertIn(b'<h1 id="title">' + heading + b'</h1>', panel)
                self.assertIn(b'<main id="stage"></main>', scene)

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
        self.assert_no_saved_submission_page(review_items.source_path(item))
        self.assertEqual(details.assignment, request.assignment)

    def test_page_owner_dialog_files_for_the_selected_recipient(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        other = fixture_member("producer", name="another-recipient")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, other.id),
                          page="review", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            response = self.new_item_http(self.new_item_body(request), finished=True)
            send.assert_called_once_with(f"staff:{other.id}", change_page.SENDER, ANY)
        self.assertEqual(response.status, 200, response.body)
        saved = cast(dict[str, str], json.loads(response.body))
        item = cache.get().records[saved["key"]]
        self.assertEqual((item.owner, item.type), (other.id, review_items.ReviewType.INVESTIGATION))
        filed, = investigation.records(other.id)
        self.assertEqual(filed.question, request.words)
        self.assertEqual(investigation.records(owner.id), [])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the owner action tests.")
    def test_configured_and_server_only_owner_controls_read_the_current_test_owner(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        for stem in ("workflow", "aws_target", "cloud_gate", "build_targets", "machines"):
            _ = write_config_fixture(conf.path(stem))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(self.root / "targets")})))
        # Each opened form starts a page capture. A real Firefox waits its full limit when the server stops first.
        _ = self.enterContext(patch.object(serve, "page_screenshot", return_value=base64.b64decode(PNG)))
        shared = set(page_frame.OWNER_PAGES)
        prefix = f"i1716-{uuid4().hex[:8]}-4"
        member = fixture_member("test_producer", name=f"{prefix}-before")
        first = replace(member, ownership=staff.RecordedOwnership(1, "claude", "natedev"))
        current = replace(first, name=f"{prefix}-current", current_session=staff.StaffId(str(uuid4())),
                          ownership=staff.RecordedOwnership(2, "codex", "mac"))
        placement_source = self.root / "placement-fixture.html"
        _ = placement_source.write_bytes(change_page.document("<h1>Placement disk</h1>"))
        jack_source = self.root / "jack-fixture.html"
        _ = jack_source.write_bytes(change_page.document("<h1>Jack panel</h1>"))
        _ = write_config_fixture(conf.path("console"),
                                 "".join(f"page.{page}.owner={member.id}\n" for page in sorted(shared))
                                 + f"placement_disk.file={placement_source}\njack_panel.file={jack_source}\n")
        published = self.root / "published"
        published.mkdir()
        static_routes = {
            aws_page.PAGE_NAME: "aws", disks_page.PAGE_NAME: "disks", memory_files.PAGE_NAME: "builds",
        }
        for filename in static_routes:
            _ = (published / filename).write_bytes(change_page.document("<h1>Fixture</h1>"))
        folder = self.root / "console"
        folder.mkdir(exist_ok=True)
        _ = (folder / change_browser.MANIFEST).write_text('{"token":"fixture","initial":""}')

        routes = {**serve.CONSOLE_DOCUMENTS, **{f"/published/{leaf}": page for leaf, page in static_routes.items()}}
        routes[list_page.PAGE_PATH] = "studio"
        routes[studio_page.PAGE_PATH] = "studio"
        # A window that opens the old For you page changes to the Studio.
        del routes[for_you_page.PAGE_PATH]
        redirects = {
            list_page.PAGE_PATH: studio_page.PAGE_PATH,
            "/console/changes.html": review_page.PAGE_PATH,
            "/console/questions.html": review_page.PAGE_PATH,
            "/console/investigations.html": review_page.PAGE_PATH,
        }
        self.assertEqual(set(routes.values()) | {"list"}, shared)
        browser = shared_chrome(self)
        first_members = staff.StaffSnapshot((first,))
        current_members = staff.StaffSnapshot((current,))
        with (patch.object(staff, "local_snapshot", return_value=first_members),
              patch.object(staff, "snapshot", return_value=first_members),
              patch.object(staff, "authority_snapshot", return_value=current_members),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(aws_page, "output_folder", return_value=published),
              patch.object(disks_page, "output_folder", return_value=published),
              patch.object(memory_files, "configured_output_folder", return_value=published),
              patch.object(self.server.accounts_cache, "get", return_value=change_page.document("<h1>Accounts</h1>"))):
            for path, target in redirects.items():
                with self.subTest(redirect=path):
                    response = self.request(path)
                    self.assertEqual(response.status, 303, response.body)
                    self.assertEqual(urlsplit(response.headers["location"]).path, target)
                    self.assertNotIn(b"data-owner-new", response.body)
            for path in (review_page.PAGE_PATH + "?index=1", "/console/for-you.json"):
                with self.subTest(data_route=path):
                    response = self.request(path)
                    self.assertEqual(response.status, 200, response.body)
                    self.assertNotIn(b"data-owner-new", response.body)
            for mobile, width, height in ((False, 1440, 900), (True, 390, 844)):
                _ = browser.command("Emulation.setDeviceMetricsOverride",
                                    {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile}, browser.session)
                for path, page in sorted(routes.items()):
                    with self.subTest(path=path, mobile=mobile):
                        browser.navigate(f"http://127.0.0.1:{self.port}{path}")
                        result = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": """
(async (page, owner, name) => {
 const control = document.querySelector(`[data-page-owner="${page}"]`);
 const button = control?.querySelector('[data-owner-new]');
 if (!button || !control.textContent.includes(name)) throw Error('The current owner control is missing.');
 const fetchOriginal = window.fetch;
 let options;
 const response = new Promise(resolve => { options = resolve; });
 window.fetch = async (...args) => {
  const reply = await fetchOriginal(...args);
  const url = new URL(args[0], location.href);
  if (url.searchParams.get('page') === page) {
   void reply.clone().json().then(options);
  }
  return reply;
 };
 button.click();
 if (!document.querySelector('#review-new-item')?.open) throw Error('The owner action did not open.');
 const data = await Promise.race([response, new Promise(resolve => setTimeout(resolve, 5000))]);
 const selected = page === 'studio' ? data?.page_owner : data?.page_assignee;
 if (selected !== owner || !data.assignees?.some(row => row.id === owner && row.name === name)) {
  throw Error('The owner action did not select the current role.');
 }
 document.querySelector('#review-new-item [data-cancel]').click();
})""" + f"({json.dumps(page)}, {json.dumps(current.id)}, {json.dumps(current.name)})"}, browser.session)
                        self.assertNotIn("exceptionDetails", result, result)

    def test_a_live_named_page_owner_does_not_read_the_test_default_from_authority(self) -> None:
        member = fixture_member("producer", name="fixture-live-owner")
        default = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-4-default")
        _ = write_config_fixture(conf.path("console"),
                                 f"page.settings.owner={member.id}\nowner.default={default.id}\n")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((member, default))),
              patch.object(staff, "authority_snapshot", side_effect=OSError("Staff is unavailable.")) as authority):
            response = self.request(settings_page.PAGE_PATH)
        self.assertEqual(response.status, 200, response.body)
        self.assertIn(b'data-page-owner="settings"', response.body)
        self.assertIn(b'New item for fixture-live-owner', response.body)
        authority.assert_not_called()

    def test_settings_has_the_shared_owner_control(self) -> None:
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.settings.owner={morty.id}\n")
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            response = self.request(settings_page.PAGE_PATH)
            self.assertEqual(response.status, 200, response.body)
            self.assertIn(b'<main><div class="page-top"><div class="page-heading-actions" data-page-actions>'
                          + b'<div class="page-owner" data-page-owner="settings">', response.body,
                          "Settings has the shared owner control in its heading.")
            control = response.body.split(b'data-page-owner="settings">', 1)[1].split(b'</div>', 1)[0]
            self.assertRegex(control, rb'<span class="page-owner-name">.*>morty</span>')
            self.assertIn(b'data-owner-new aria-label="New item for morty"', control)
            self.assertEqual(response.body.count(b'<dialog id="review-new-item"'), 1)
            options = self.new_item_http(query="?page=settings")
            self.assertEqual(options.status, 200, options.body)
            fields = cast(dict[str, object], json.loads(options.body))
            self.assertEqual(fields["page_owner"], morty.id)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Settings browser test.")
    def test_browser_settings_opens_new_item_and_shows_the_page_capture(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.settings.owner={morty.id}\n")
        browser = shared_chrome(self)
        session = browser.session
        _ = browser.command("Emulation.setDeviceMetricsOverride",
                            {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False}, session)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=base64.b64decode(PNG)) as screenshot):
            browser.navigate(f"http://127.0.0.1:{self.port}{settings_page.PAGE_PATH}")
            result = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const check=(ok,message)=>{if(!ok) throw new Error(message);};
 const button=document.querySelector('.page-top [data-page-owner=settings] [data-owner-new]');
 check(button, 'The Settings heading has the New item button.');
 button.click();
 const dialog=document.querySelector('#review-new-item');
 check(dialog?.matches(':modal'), 'New item opens the shared dialog.');
 check(dialog.querySelector('[data-bug-page-state] dl').innerText.includes('Settings'),
  'The page details name Settings.');
 const shot=dialog.querySelector('[data-shot]');
 await new Promise((resolve,reject)=>{
  const observer=new MutationObserver(checkPreview);
  const timeout=setTimeout(()=>{observer.disconnect();reject(new Error('The preview did not load.'));},5000);
  function checkPreview(){
   if(shot.hidden) return;
   clearTimeout(timeout);observer.disconnect();resolve();
  }
  observer.observe(shot,{attributes:true});checkPreview();
 });
 await shot.querySelector('img').decode();
 dialog.querySelector('[data-cancel]').click();
 check(!dialog.open && document.activeElement===button, 'Cancel closes the dialog and restores focus.');
})();
"""}, session)
            self.assertNotIn("exceptionDetails", result, result)
            # The patch is shared by every server in the process; keep only the Settings page captures.
            captures = [call.args[2] for call in screenshot.call_args_list
                        if isinstance(call.args[2], new_item_dialog.LivePageCapture)
                        and call.args[2].request.place == settings_page.PAGE_PATH]
            self.assertEqual(len(captures), 1, screenshot.call_args_list)
            self.assertIn("<title>Settings</title>", captures[0].document)

    def test_a_save_after_the_test_end_gets_its_answer_at_once(self) -> None:
        fixture = type(self)("runTest")
        fixture.setUp()
        arrived, ended = threading.Event(), threading.Event()
        do_post, result = serve.ReviewLinksHandler.do_POST, send_hold.Holds.result
        waits: list[float] = []

        def late_post(handler: serve.ReviewLinksHandler) -> None:
            arrived.set()
            self.assertTrue(ended.wait(TEST_HANG_GUARD_SECS))
            do_post(handler)

        def record_wait(holds: send_hold.Holds, hold_id: str, *, wait: float
                        ) -> send_hold.HeldResponse | send_hold.HoldState:
            waits.append(wait)
            return result(holds, hold_id, wait=0)

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve.ReviewLinksHandler, "do_POST", late_post),
              patch.object(send_hold.Holds, "result", record_wait), ThreadPoolExecutor(1) as browser):
            reply = browser.submit(fixture.held_http, "POST", review_page.NEW_ITEM_PATH,
                                   json.dumps({"request_id": "r6-" + "a" * 32}).encode())
            self.assertTrue(arrived.wait(TEST_HANG_GUARD_SECS))
            fixture.tearDown()
            ended.set()
            _ = fixture.doCleanups()
            self.assertEqual(reply.result(TEST_HANG_GUARD_SECS)[0], 202)
        # The server also reads the state of the save before it writes the answer.
        self.assertEqual(set(waits), {0})

    def check_new_item_capture(self, *, width: int = 1440, zoom: bool = False, fallback: str | None = None) -> None:
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.settings.owner={morty.id}\n")
        _ = write_config_fixture(conf.path("review_links"),
                                 "new_item.max_capture_bytes=262144\nnew_item.max_capture_document_bytes=1048576\n")
        image = subprocess.check_output(
            ["magick", "-size", "2200x1400", "-seed", "1231", "xc:gray", "+noise", "Random",
             "-colorspace", "sRGB", "-fill", "#22a588", "-draw", "rectangle 850,500 1350,900",
             "-quality", "95", "jpeg:-"],
            timeout=TEST_HANG_GUARD_SECS,
        )
        render_settings = settings_page.render

        def settings_with_image(root: Path, settings: conf.ConfigRead, token: str) -> bytes:
            source = review_page.ATTACHMENT_PATH
            picture = (f'<a data-image-zoom href="{source}"><img src="{source}" width="160" alt="Fixture image"></a>')
            return page_frame.with_zoom(
                render_settings(root, settings, token).replace(b"</main>", picture.encode() + b"</main>", 1))

        def attachment(handler: serve.ReviewLinksHandler, _query: str) -> BinaryIO:
            return handler.attachment_response(image, "image/jpeg")

        browser = shared_chrome(self)
        session = browser.session
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(console, "read_pages", return_value=()),
              patch.object(console, "read_rebuilds", return_value=console.UnavailablePage()),
              patch.object(console, "for_you_payload", return_value={"available": True, "count": 0}),
              patch.object(settings_page, "render", side_effect=settings_with_image),
              patch.object(serve.ReviewLinksHandler, "review_attachment", autospec=True, side_effect=attachment)):
            _ = browser.command("Emulation.setDeviceMetricsOverride",
                                {"width": width, "height": 900, "deviceScaleFactor": 1, "mobile": False}, session)
            browser.navigate(f"http://127.0.0.1:{self.port}/console/?page=settings")
            expression = r"""
    (async (zoom, fallback) => {
     const check = (ok, message) => { if (!ok) throw new Error(message); };
     const frame = document.querySelector('iframe[data-console-page="settings"]');
     const launcher = () => frame?.contentDocument.querySelector('[data-owner-new]');
     if (!launcher() || frame.contentDocument.readyState !== 'complete') await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error('Settings did not load.')), 5000);
      frame?.addEventListener('load', () => { clearTimeout(timeout); resolve(); }, {once: true});
     });
     check(launcher(), 'Settings has a New item button.');
     const doc = frame.contentDocument, view = frame.contentWindow;
     if (fallback === 'document' || fallback === 'compressed') {
      const padding = document.createElement('div');
      padding.hidden = true;
      if (fallback === 'document') padding.textContent = 'x'.repeat(1048577);
      else {
       for (let index = 0; index < 6; index++) {
        const bytes = crypto.getRandomValues(new Uint8Array(65536));
        padding.textContent += btoa(String.fromCharCode(...bytes));
       }
      }
      document.body.append(padding);
     }
     // List 3193 removed the console popover. Reproduce the open window in the outer document.
     const overlay = document.createElement('aside');
     overlay.id = 'action-popover';
     overlay.textContent = 'For you';
     overlay.style.cssText = 'position:fixed;left:256px;bottom:24px;width:300px;padding:24px;background:rgb(65,93,141);z-index:9999';
     document.body.append(overlay);
     const panel = document.querySelector('#action-popover');
     check(!panel.hidden, 'For you opens before New item.');
     const {left, top} = panel.getBoundingClientRect();
     const background = getComputedStyle(panel).backgroundColor.match(/\d+/g).slice(0, 3).map(Number);
     let button = launcher(), zoomCenter;
     if (zoom) {
      doc.querySelector('[data-image-zoom]').click();
      const dialog = doc.querySelector('[data-image-zoom-dialog]');
      const image = dialog.querySelector('img');
      await image.decode();
      check(image.naturalWidth === 2200 && image.naturalHeight === 1400, 'Zoom loads the large JPEG.');
      await new Promise(resolve => view.requestAnimationFrame(() => view.requestAnimationFrame(resolve)));
      const box = image.getBoundingClientRect();
      const offset = frame.getBoundingClientRect();
      zoomCenter = [offset.left + box.left + box.width / 2, offset.top + box.top + box.height / 2];
      button = dialog.querySelector('[data-owner-new]');
     }
     button.focus({preventScroll: true});
     button.click();
     check(!panel.hidden, 'For you stays open when New item opens.');
     const dialog = doc.querySelector('#review-new-item[open]');
     const shot = dialog.querySelector('[data-shot]');
     await new Promise((resolve, reject) => {
      const observer = new MutationObserver(checkPreview);
      const timeout = setTimeout(() => {
       observer.disconnect();
       reject(new Error('The preview did not load.'));
      }, 16000);
      function checkPreview() {
       if (shot.hidden) return;
       clearTimeout(timeout);
       observer.disconnect();
       resolve();
      }
      observer.observe(shot, {attributes: true});
      checkPreview();
     });
     const image = shot.querySelector('img');
     await image.decode();
     const canvas = doc.createElement('canvas');
     canvas.width = image.naturalWidth;
     canvas.height = image.naturalHeight;
     const pixels = canvas.getContext('2d');
     pixels.drawImage(image, 0, 0);
     check(canvas.width === (fallback ? view.innerWidth : innerWidth) &&
           canvas.height === (fallback ? view.innerHeight : innerHeight), 'The PNG has the selected viewport size.');
     if (!fallback) {
      const color = pixels.getImageData(Math.round(left + 20), Math.round(top + 8), 1, 1).data;
      check(background.every((channel, index) => Math.abs(channel - color[index]) <= 1),
       'The PNG shows the For you panel.');
     }
     if (zoom) {
      const color = pixels.getImageData(...zoomCenter.map(Math.round), 1, 1).data;
      check([34, 165, 136].every((channel, index) => Math.abs(channel - color[index]) < 10),
       'The PNG shows the center of the zoom image. Pixel: ' + [...color]);
     }
     dialog.querySelector('[data-cancel]').click();
    })
    """
            arguments = json.dumps([zoom, fallback])
            result = browser.command("Runtime.evaluate",
                                     {"awaitPromise": True, "expression": f"{expression}(...{arguments})"}, session)
            self.assertNotIn("exceptionDetails", result, result)

    @unittest.skipUnless(
        shutil.which("google-chrome") and shutil.which("firefox") and shutil.which("magick"),
        "Chrome, Firefox and ImageMagick are required.")
    def test_browser_new_item_capture_shows_the_open_for_you_panel(self) -> None:
        self.check_new_item_capture()

    @unittest.skipUnless(
        shutil.which("google-chrome") and shutil.which("firefox") and shutil.which("magick"),
        "Chrome, Firefox and ImageMagick are required.")
    def test_browser_new_item_capture_of_a_wide_window_uses_the_page_viewport(self) -> None:
        self.check_new_item_capture(width=4200, fallback="viewport")

    @unittest.skipUnless(
        shutil.which("google-chrome") and shutil.which("firefox") and shutil.which("magick"),
        "Chrome, Firefox and ImageMagick are required.")
    def test_browser_new_item_capture_shows_the_zoom_image(self) -> None:
        self.check_new_item_capture(zoom=True)

    @unittest.skipUnless(
        shutil.which("google-chrome") and shutil.which("firefox") and shutil.which("magick"),
        "Chrome, Firefox and ImageMagick are required.")
    def test_browser_new_item_capture_of_a_large_document_uses_the_page_viewport(self) -> None:
        self.check_new_item_capture(fallback="document")

    @unittest.skipUnless(
        shutil.which("google-chrome") and shutil.which("firefox") and shutil.which("magick"),
        "Chrome, Firefox and ImageMagick are required.")
    def test_browser_new_item_capture_of_a_large_compressed_document_uses_the_page_viewport(self) -> None:
        self.check_new_item_capture(fallback="compressed")

    def test_settings_saves_at_once_and_changes_the_send_hold_time(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            status, held, saved = self.post_undo_time("7", token=self.server.new_item_token)
            self.assertEqual((status, held, saved["seconds"], saved["previous"]), (200, "", 7, 10))
            config = conf.read("review_links")
            self.assertEqual(config.whole("undo_seconds"), 10)
            self.assertEqual(settings_page.undo_seconds(self.root, config), 7)
            page = self.request(settings_page.PAGE_PATH)
            self.assertEqual(page.status, 200, page.body)
            self.assertIn(b'min="1" max="10" step="1" value="7" aria-valuetext="7 s"', page.body)
            self.assertIn(b'data-slider-value>7 s</output>', page.body)
            self.assert_undo_time_mark_is_hidden(page.body, 7)
            self.assertEqual(self.request("/" + settings_page.SETTINGS_FILE).status, 404)
            status, held, send = self.held_http("POST", images.PAGE_PATH, b"action=answer",
                                               headers={send_hold.HOLD_HEADER: "1"})
            self.assertEqual((status, held, send["seconds"]), (202, "held", 7))
            self.assertEqual(self.held_http("POST", f'{send_hold.HOLD_PATH}/{send["hold"]}/undo')[0], 200)
            self.assertEqual(self.held_http("POST", f'{send_hold.HOLD_PATH}/{saved["hold"]}/undo')[0], 200)
            self.assertEqual(settings_page.undo_seconds(self.root, config), 10)

    def test_settings_refuses_a_time_outside_the_slider_and_a_bad_token(self) -> None:
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            for refused in ("0", "11", "07", "7.0", "+7", "７", ""):
                with self.subTest(refused=refused):
                    self.assertEqual(self.post_undo_time(refused, token=self.server.new_item_token)[0], 400)
            self.assertEqual(self.post_undo_time("7", token="wrong")[0], 403)
            self.assertFalse((self.root / settings_page.SETTINGS_FILE).exists())

    def test_settings_saves_the_studio_closed_items_switch(self) -> None:
        switch = (b'<button type="submit" class="setting-switch" role="switch" aria-checked="%s" '
                  b'aria-label="Show closed items in The Studio" name="studio-closed" value="%s"')
        form = {"Content-Type": "application/x-www-form-urlencoded"}

        def post(value: str, token: str) -> tuple[int, object]:
            body = urlencode({"studio-closed": value, "token": token}).encode()
            status, _, saved = self.held_http("POST", settings_page.PAGE_PATH, body, headers=form)
            return status, saved

        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            # Item 1009: the switch is off until the user turns it on.
            self.assertIn(switch % (b"false", b"on"), self.request(settings_page.PAGE_PATH).body)
            self.assertIn(b'data-show-closed="false"', self.request(studio_page.PAGE_PATH).body)
            self.assertEqual(post("on", self.server.new_item_token), (200, {"show_closed": True}))
            self.assertTrue(settings_page.studio_shows_closed(self.root))
            self.assertIn(switch % (b"true", b"off"), self.request(settings_page.PAGE_PATH).body)
            # The saved switch reaches the cached Studio page at once.
            self.assertIn(b'data-show-closed="true"', self.request(studio_page.PAGE_PATH).body)
            self.assertEqual(post("maybe", self.server.new_item_token)[0], 400)
            self.assertEqual(post("off", "wrong")[0], 403)
            self.assertTrue(settings_page.studio_shows_closed(self.root))
            self.assertEqual(post("off", self.server.new_item_token), (200, {"show_closed": False}))
            self.assertFalse(settings_page.studio_shows_closed(self.root))

    def test_settings_saves_a_theme_that_marks_every_console_document(self) -> None:
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            page = self.request(settings_page.PAGE_PATH)
            self.assertEqual(page.status, 200, page.body)
            self.assertIn(b'<html lang="en"><head>', page.body)
            self.assertLess(page.body.index(b'id="theme"'), page.body.index(b'id="undo-time"'))
            self.assertRegex(page.body, rb'value="dark" aria-pressed="false">Dark</button>.*'
                             + rb'value="light" aria-pressed="false">Light</button>.*'
                             + rb'value="contrast" aria-pressed="false">High contrast</button>')
            body = urlencode({"theme": "contrast", "token": self.server.new_item_token}).encode()
            form = {"Content-Type": "application/x-www-form-urlencoded"}
            status, _, saved = self.held_http("POST", settings_page.PAGE_PATH, body, headers=form)
            self.assertEqual((status, saved), (200, {"theme": "contrast"}))
            self.assertEqual(settings_page.theme(self.root), settings_page.Theme.CONTRAST)
            for path in (settings_page.PAGE_PATH, "/console/"):
                with self.subTest(path=path):
                    response = self.request(path)
                    self.assertEqual(response.status, 200, response.body)
                    self.assertIn(b'<html data-theme="contrast" lang="en">', response.body)
                    self.assertTrue(response.body.endswith(page_frame.STUDIO_DETAIL_END.encode()))
            self.assertIn(b'value="contrast" aria-pressed="true">High contrast</button>',
                          self.request(settings_page.PAGE_PATH).body)
            refused = urlencode({"theme": "blue", "token": self.server.new_item_token}).encode()
            self.assertEqual(self.held_http("POST", settings_page.PAGE_PATH, refused, headers=form)[0], 400)
            expired = urlencode({"theme": "light", "token": "wrong"}).encode()
            self.assertEqual(self.held_http("POST", settings_page.PAGE_PATH, expired, headers=form)[0], 403)
            self.assertEqual(settings_page.theme(self.root), settings_page.Theme.CONTRAST)

    def test_studio_tag_undo_uses_the_saved_settings_time(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            status, held, saved = self.post_undo_time("8", token=self.server.new_item_token)
            self.assertEqual((status, held, saved["seconds"], saved["previous"]), (200, "", 8, 10))
            self.assertEqual(conf.read("review_links").whole("undo_seconds"), 10)
            page = self.request(studio_page.PAGE_PATH)
            self.assertEqual(page.status, 200)
            self.assertIn(b'data-undo-enabled="true"', page.body)
            self.assertIn(b'data-tag-undo-seconds="8"', page.body)

    def test_settings_undo_restores_the_previous_choice(self) -> None:
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            token = self.server.new_item_token
            _, _, first = self.post_undo_time("7", token=token)
            _, _, second = self.post_undo_time("8", token=token)
            stale = f'{send_hold.HOLD_PATH}/{first["hold"]}/undo'
            recent = f'{send_hold.HOLD_PATH}/{second["hold"]}/undo'
            self.assertEqual(self.held_http("POST", stale)[0], 404)
            self.assertEqual(self.held_http("POST", recent)[::2], (200, {"outcome": "undone", "seconds": 7}))
            self.assertEqual(self.held_http("POST", recent)[::2], (200, {"outcome": "undone", "seconds": 7}))
            self.assertEqual(settings_page.undo_seconds(self.root, conf.read("review_links")), 7)

    def test_settings_chooses_a_time_zone_and_undo_restores_it(self) -> None:
        before, chosen = "America/New_York", "UTC"
        token = self.server.new_item_token
        with (self.zone_fixture(before),
              patch.object(live_settings, "write_mac", return_value="mac: live now") as relay,
              patch.object(zone, "broadcast", return_value=(True, "2 sent")) as broadcast,
              patch.object(zone, "drain", return_value=[])):
            page = self.request(settings_page.PAGE_PATH)
            self.assertEqual(page.status, 200, page.body)
            self.assertLess(page.body.index(b'id="theme"'), page.body.index(b'id="time-zone"'))
            self.assertLess(page.body.index(b'id="time-zone"'), page.body.index(b'id="undo-time"'))
            self.assertIn(b'id="time-zone-picker" data-zone="America/New_York"', page.body)
            self.assertEqual(self.post_zone(chosen, "bad")[0], 403)
            self.assertEqual(self.post_zone("Los Angeles", token)[0], 400)
            relay.assert_not_called()
            try:
                status, saved = self.post_zone(chosen, token)
            finally:
                self.finish_zone_delivery()
            self.assertEqual((status, saved.get("zone"), saved.get("previous")), (200, chosen, before), saved)
            self.assertEqual(saved["label"], "UTC")
            self.assertIn(saved["previous_label"], ("EST", "EDT"))
            self.assertEqual(user_zone.user_zone_name(), chosen)
            self.assertIn(b'id="time-zone-picker" data-zone="UTC"',
                          self.request(settings_page.PAGE_PATH).body)
            undo = f'{send_hold.HOLD_PATH}/{saved["hold"]}/undo'
            try:
                self.assertEqual(self.held_http("POST", undo)[::2], (200, {"outcome": "undone"}))
            finally:
                self.finish_zone_delivery()
            self.assertEqual(self.held_http("POST", undo)[::2], (200, {"outcome": "undone"}))
            self.assertEqual(user_zone.user_zone_name(), before)
            self.assertEqual(relay.call_args_list, [
                call("user_zone", "zone", chosen, order=ANY), call("user_zone", "zone", before, order=ANY)])
            self.assertEqual(broadcast.call_count, 2)
            self.assertIn(before, live_settings.journal_path().read_text(encoding="utf-8"))

    def test_settings_zone_save_and_undo_reply_during_slow_delivery(self) -> None:
        before, chosen = "America/New_York", "Asia/Dubai"
        mac_started, release_mac = threading.Event(), threading.Event()
        broadcast_started, release_broadcast = threading.Event(), threading.Event()
        mac_reason = "mac: not live yet (fixture offline)"

        def slow_mac(*_args: object, **_kwargs: object) -> str:
            mac_started.set()
            _ = release_mac.wait(20)
            return mac_reason

        def slow_broadcast(*_args: object, **_kwargs: object) -> tuple[bool, str]:
            broadcast_started.set()
            _ = release_broadcast.wait(20)
            return False, "fixture notice failed"

        with (self.zone_fixture(before),
              patch.object(live_settings, "write_mac", side_effect=slow_mac) as relay,
              patch.object(zone, "broadcast", side_effect=slow_broadcast) as broadcast,
              patch.object(zone, "queue") as queue_mac,
              patch("scripts.lib.mac_wake.start"),
              patch.object(zone, "drain", side_effect=OSError("fixture drain failed")),
              patch.object(serve, "journal_line", wraps=serve.journal_line) as log):
            try:
                start = time.monotonic()
                status, saved = self.post_zone(chosen, self.server.new_item_token)
                save_seconds = time.monotonic() - start
                self.assertEqual(status, 200, saved)
                self.assertEqual(user_zone.user_zone_name(), chosen)
                self.assertIn("The Mac gets it when it is on.", str(saved["reason"]))
                self.assertTrue(mac_started.wait(TEST_HANG_GUARD_SECS))
                release_mac.set()
                self.assertTrue(broadcast_started.wait(TEST_HANG_GUARD_SECS))
                start = time.monotonic()
                undo = self.held_http("POST", f'{send_hold.HOLD_PATH}/{saved["hold"]}/undo')
                undo_seconds = time.monotonic() - start
                print(f"Zone save response {save_seconds:.3f} s. Zone Undo response {undo_seconds:.3f} s.")
                self.assertLess(save_seconds, 1.0)
                self.assertLess(undo_seconds, 1.0)
                self.assertEqual(undo[::2], (200, {"outcome": "undone"}))
                self.assertEqual(user_zone.user_zone_name(), before)
                self.assertEqual(relay.call_count, 1)
            finally:
                release_mac.set()
                release_broadcast.set()
                self.finish_zone_delivery()
            self.assertEqual(relay.call_args_list, [
                call("user_zone", "zone", chosen, order=ANY), call("user_zone", "zone", before, order=ANY)])
            self.assertEqual(broadcast.call_count, 2)
            self.assertEqual(queue_mac.call_count, 2)
            self.assertIn(call(mac_reason), log.call_args_list)
            self.assertIn(call("broadcast: fixture notice failed"), log.call_args_list)
            self.assertIn(call("zone delivery: fixture drain failed"), log.call_args_list)

    def test_settings_confirms_visible_state_after_folder_sync_failure(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        token = self.server.new_item_token
        sync_folder = atomic_file.sync_folder
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(atomic_file, "sync_folder", side_effect=OSError("Directory sync failed.")) as sync):
            status, _, saved = self.post_undo_time("7", token=token)
            self.assertEqual((status, saved["seconds"], saved["previous"]), (503, 7, 10))
            sync.assert_called_once_with(self.root)
            self.assert_undo_time_mark_is_hidden(self.request(settings_page.PAGE_PATH).body, 7)
            status, _, retry = self.post_undo_time("7", token=token)
            self.assertEqual((status, retry["hold"], retry["previous"]), (503, saved["hold"], 10))
            self.assertEqual(sync.call_count, 2)
            undo = f'{send_hold.HOLD_PATH}/{saved["hold"]}/undo'
            status, _, reply = self.held_http("POST", undo)
            self.assertEqual((status, reply["outcome"]), (503, "undone"))
            self.assertIn("could not confirm the save", str(reply["reason"]))
            self.assertEqual(sync.call_count, 3)
            self.assert_undo_time_mark_is_hidden(self.request(settings_page.PAGE_PATH).body, 10)
            self.assertEqual(self.held_http("POST", undo)[0], 503)
            self.assertEqual(sync.call_count, 4)
            sync.side_effect = sync_folder
            self.assertEqual(self.held_http("POST", undo)[::2], (200, {"outcome": "undone", "seconds": 10}))
            self.assertEqual(sync.call_count, 5)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Settings browser test.")
    def test_browser_settings_shows_only_the_confirmed_save_after_failed_syncs(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\nsave.retry_seconds=1\n")
        sync_folder = atomic_file.sync_folder
        settings_syncs = 0

        def sync(folder: Path) -> None:
            nonlocal settings_syncs
            if folder == self.server.store_folder:
                settings_syncs += 1
                if settings_syncs <= 2:
                    raise OSError("Directory sync failed.")
            sync_folder(folder)

        browser = shared_chrome(self)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(atomic_file, "sync_folder", side_effect=sync)):
            browser.navigate(f"http://127.0.0.1:{self.port}{settings_page.PAGE_PATH}")
            # A page capture can save while the Settings test runs.
            _ = self.server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
            result = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const form=document.getElementById('undo-time'),error=document.getElementById('settings-error');
 const input=form.querySelector('input[type=range]'),now=form.querySelector('.setting-slider-now');
 const tick=form.querySelector('.setting-slider-tick'),toast=()=>document.querySelector('[data-send-undo]');
 const until=async(ready,message)=>{
  const end=performance.now()+15000;
  while(!ready()){
   if(!error.hidden) throw new Error('A repeated save shows an error: '+error.textContent);
   if(performance.now()>end) throw new Error(message);
   await new Promise(requestAnimationFrame);
  }
 };
 const matchesSaved=seconds=>now.textContent==='Now '+seconds+' s' && input.value===String(seconds)
  && now.hidden && tick.hidden;
 input.value='7';
 input.dispatchEvent(new Event('change',{bubbles:true}));
 await until(toast,'The repeated save did not finish.');
 if(!matchesSaved(7) || form.dataset.saving || toast().querySelector('span').textContent!=='Saved.' ||
    toast().querySelector('button')?.textContent!=='Undo')
  throw new Error('The confirmed sync shows Saved with Undo.');
 toast().querySelector('button').click();
 await until(()=>!toast(),'Undo did not close the message.');
 if(!matchesSaved(10)) throw new Error('Undo restores the previous choice.');
})();
"""}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            self.assertGreaterEqual(settings_syncs, 3)
        self.assertEqual(settings_page.undo_seconds(self.root, conf.read("review_links")), 10)

    def test_an_invalid_slider_range_keeps_held_sends_and_undo_available(self) -> None:
        path = conf.path("review_links")
        _ = write_config_fixture(path, "undo_seconds=10\n")
        config = "".join(line for line in path.read_text().splitlines(keepends=True)
                         if not line.startswith(("undo_seconds_slider_min=", "undo_seconds_slider_max=")))
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            token = self.server.new_item_token
            for invalid in ("", "undo_seconds_slider_min=5\nundo_seconds_slider_max=5\n",
                            "undo_seconds_slider_min=1\nundo_seconds_slider_max=no\n"):
                with self.subTest(invalid=invalid):
                    _ = write_config_fixture(path, "undo_seconds_slider_min=1\nundo_seconds_slider_max=10\n")
                    status, _, saved = self.post_undo_time("7", token=token)
                    self.assertEqual(status, 200, saved)
                    _ = path.write_text(config + invalid, encoding="utf-8")
                    page = self.request(settings_page.PAGE_PATH)
                    self.assertEqual(page.status, 200)
                    self.assertIn(b'The undo_seconds_slider_min or undo_seconds_slider_max setting is missing or invalid.',
                                  page.body)
                    self.assertNotIn(b'type="range"', page.body)
                    self.assertEqual(self.post_undo_time("7", token=token)[0], 400)
                    status, held, send = self.held_http("POST", images.PAGE_PATH, b"action=answer",
                                                       headers={send_hold.HOLD_HEADER: "1"})
                    self.assertEqual((status, held, send["seconds"]), (202, "held", 10))
                    self.assertEqual(self.held_http("POST", f'{send_hold.HOLD_PATH}/{send["hold"]}/undo')[0], 200)
                    self.assertEqual(self.held_http("POST", f'{send_hold.HOLD_PATH}/{saved["hold"]}/undo')[0], 200)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the sidebar label test.")
    def test_collapsed_labels_are_visible_beside_the_scrolling_sidebar(self) -> None:
        pages = tuple(console.ConsolePage(f"page{index}", f"Page {index}", "inbox", f"Page {index}",
                                          console.UnavailablePage()) for index in range(16))
        browser = shared_chrome(self)
        _ = browser.command("Emulation.setDeviceMetricsOverride",
                            {"width": 1440, "height": 700, "deviceScaleFactor": 1, "mobile": False}, browser.session)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(console, "read_pages", return_value=pages),
              patch.object(console, "for_you_payload", return_value={"available": True, "count": 0})):
            browser.navigate(f"http://127.0.0.1:{self.port}/console/")
            result = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const check=(ok,message)=>{if(!ok) throw new Error(message);};
 const frame=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const sidebar=document.querySelector('.sidebar');
 const toggle=document.getElementById('nav-toggle');
 const settings=document.querySelector('[data-page=settings]');
 const label=document.getElementById('nav-tooltip');
 check(innerWidth===1440 && innerHeight===700,'The desktop viewport is 1440 x 700.');
 if(toggle.getAttribute('aria-expanded')==='true') toggle.click();
 check(sidebar.scrollHeight>sidebar.clientHeight,'The sidebar scrolls.');
 settings.focus();
 await frame();
 const bounds=label.getBoundingClientRect(), icon=settings.getBoundingClientRect();
 check(sidebar.scrollTop>0 && !label.hidden && label.textContent==='Settings',
  'Focus scrolls to Settings and shows its label.');
 label.style.pointerEvents='auto';
 check(bounds.left>sidebar.getBoundingClientRect().right && bounds.top<icon.bottom &&
  document.elementFromPoint(bounds.left+bounds.width/2,bounds.top+bounds.height/2)===label,
  'The label is visible outside the sidebar.');
 label.style.removeProperty('pointer-events');
 const first=document.querySelector('[data-page=page0]');
 first.focus();
 await frame();
 first.blur();
 settings.dispatchEvent(new PointerEvent('pointerenter'));
 check(label.hidden,'The label is hidden when its icon is outside the scroll area.');
 settings.dispatchEvent(new PointerEvent('pointerleave'));
 first.focus();
 check(!label.hidden && label.textContent==='Page 0 · Not available','The label returns to the focused icon.');
 toggle.click();
 check(label.hidden,'Expanding the sidebar hides the floating label.');
})();
"""}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the sidebar label test.")
    def test_collapsed_keyboard_focus_replaces_the_pointer_label(self) -> None:
        pages = tuple(console.ConsolePage(f"page{index}", f"Page {index}", "inbox", f"Page {index}",
                                          console.UnavailablePage()) for index in range(4))
        browser = shared_chrome(self)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(console, "read_pages", return_value=pages),
              patch.object(console, "for_you_payload", return_value={"available": True, "count": 0})):
            browser.navigate(f"http://127.0.0.1:{self.port}/console/")
            session = browser.session
            setup = browser.command("Runtime.evaluate", {"expression": r"""
(()=>{
 const toggle=document.getElementById('nav-toggle');
 if(toggle.getAttribute('aria-expanded')==='true') toggle.click();
 const first=document.querySelector('[data-page=page0]');
 first.focus();
 const center=entry=>{
  const bounds=entry.getBoundingClientRect();
  return {x:(bounds.left+bounds.right)/2,y:(bounds.top+bounds.bottom)/2};
 };
 return {first:center(first),last:center(document.querySelector('[data-page=page3]'))};
})();
""", "returnByValue": True}, session)
            points = cast(dict[str, dict[str, dict[str, float]]], setup["result"])["value"]
            _ = browser.command("Input.dispatchMouseEvent", {"type": "mouseMoved", **points["first"]}, session)
            keys = {"key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9}
            _ = browser.command("Input.dispatchKeyEvent", {"type": "rawKeyDown", **keys}, session)
            _ = browser.command("Input.dispatchKeyEvent", {"type": "keyUp", **keys}, session)
            result = browser.command("Runtime.evaluate", {"expression": r"""
(()=>{
 const first=document.querySelector('[data-page=page0]');
 const focused=document.activeElement, label=document.getElementById('nav-tooltip');
 if(!first.matches(':hover') || !focused.matches('[data-page=page1]:focus-visible') ||
    label.hidden || label.textContent!=='Page 1 · Not available')
  throw new Error('Tab replaces the label of the icon under the pointer.');
})();
"""}, session)
            self.assertNotIn("exceptionDetails", result, result)
            _ = browser.command("Input.dispatchMouseEvent", {"type": "mouseMoved", **points["last"]}, session)
            result = browser.command("Runtime.evaluate", {"expression": r"""
(()=>{
 const last=document.querySelector('[data-page=page3]');
 const focused=document.activeElement, label=document.getElementById('nav-tooltip');
 if(!last.matches(':hover') || !focused.matches('[data-page=page1]:focus-visible') ||
    label.hidden || label.textContent!=='Page 3 · Not available')
  throw new Error('A new pointer entry replaces the label of the focused icon.');
})();
"""}, session)
            self.assertNotIn("exceptionDetails", result, result)
            _ = browser.command("Input.dispatchKeyEvent", {"type": "rawKeyDown", **keys}, session)
            _ = browser.command("Input.dispatchKeyEvent", {"type": "keyUp", **keys}, session)
            result = browser.command("Runtime.evaluate", {"expression": r"""
(()=>{
 const last=document.querySelector('[data-page=page3]');
 const focused=document.activeElement, label=document.getElementById('nav-tooltip');
 if(!last.matches(':hover') || !focused.matches('[data-page=page2]:focus-visible') ||
    label.hidden || label.textContent!=='Page 2 · Not available')
  throw new Error('Tab replaces the pointer label again.');
})();
"""}, session)
            self.assertNotIn("exceptionDetails", result, result)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Settings browser test.")
    def test_browser_settings_shows_saved_after_undo_expires(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        elapsed = 0
        sync_folder = atomic_file.sync_folder

        def sync(folder: Path) -> None:
            nonlocal elapsed
            sync_folder(folder)
            elapsed += 7_000_000_000

        def undo_clock() -> int:
            return time.time_ns() + elapsed

        browser = shared_chrome(self)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(settings_page, "time", SimpleNamespace(time_ns=undo_clock)),
              patch.object(atomic_file, "sync_folder", side_effect=sync)):
            browser.navigate(f"http://127.0.0.1:{self.port}{settings_page.PAGE_PATH}")
            result = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const form=document.getElementById('undo-time');
 const saved=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   if(!form.dataset.saving){observer.disconnect();resolve();}
  });
  observer.observe(form,{attributes:true,attributeFilter:['data-saving']});
 });
 const input=form.querySelector('input[type=range]');
 input.value='5';
 input.dispatchEvent(new Event('change',{bubbles:true}));
 await saved;
 const toast=document.querySelector('[data-send-undo]');
 const caption=form.querySelector('.setting-slider-now'),tick=form.querySelector('.setting-slider-tick');
 if(caption.textContent!=='Now 5 s' || !caption.hidden || !tick.hidden || toast?.textContent!=='Saved.' ||
    toast.querySelector('button,[data-send-undo-bar]'))
  throw new Error('The save shows Saved without Undo after the deadline.');
})();
"""}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            self.assertEqual(settings_page.undo_seconds(self.root, conf.read("review_links")), 5)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Settings browser test.")
    def test_browser_settings_undo_uses_the_time_left_after_save(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        elapsed = 0
        sync_folder = atomic_file.sync_folder

        def sync(folder: Path) -> None:
            nonlocal elapsed
            sync_folder(folder)
            # The save of the choice is slow. The records of the send have their own folder.
            if folder == self.root:
                elapsed += 2_000_000_000

        def undo_clock() -> int:
            return time.time_ns() + elapsed

        browser = shared_chrome(self)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(settings_page, "time", SimpleNamespace(time_ns=undo_clock)),
              patch.object(atomic_file, "sync_folder", side_effect=sync)):
            browser.navigate(f"http://127.0.0.1:{self.port}{settings_page.PAGE_PATH}")
            result = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const form=document.getElementById('undo-time');
 const nativeFetch=window.fetch;
 let save,undo;
 window.fetch=(...args)=>{
  const response=nativeFetch(...args);
  const read=response.then(answer=>answer.clone().json()).catch(()=>null);
  if(String(args[0]).endsWith('/undo')) undo=read;
  else void read.then(reply=>{if(reply?.remaining_seconds!==undefined) save??=reply;});
  return response;
 };
 const toastAdded=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   const toast=document.querySelector('[data-send-undo]');
   if(toast){observer.disconnect();resolve(toast);}
  });
  observer.observe(document.body,{childList:true,subtree:true});
 });
 const input=form.querySelector('input[type=range]');
 input.value='5';
 input.dispatchEvent(new Event('change',{bubbles:true}));
 const toast=await toastAdded, reply=save;
 const duration=toast.getAnimations()[0].effect.getTiming().duration;
 if(reply.seconds!==5 || !(reply.remaining_seconds>2 && reply.remaining_seconds<=3))
  throw new Error('The server counts down from the saved deadline.');
 if(!(duration>1000 && duration<=reply.remaining_seconds*1000))
  throw new Error('The toast uses the remaining time from the save response.');
 toast.querySelector('button').click();
 if((await undo).outcome!=='undone') throw new Error('Undo restores the original choice.');
})();
"""}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            self.assertEqual(settings_page.undo_seconds(self.root, conf.read("review_links")), 10)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Settings browser test.")
    def test_browser_opens_settings_and_saves_with_undo_in_dark_mode(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        browser = shared_chrome(self)
        session = browser.session
        _ = browser.command("Emulation.setDeviceMetricsOverride",
                            {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False}, session)
        _ = browser.command("Emulation.setEmulatedMedia", {"features": [
            {"name": "prefers-color-scheme", "value": "dark"}]}, session)

        def evaluate(expression: str) -> None:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True}, session)
            self.assertNotIn("exceptionDetails", result, result)

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(console, "for_you_payload", return_value={"available": True, "count": 0})):
            browser.navigate(f"http://127.0.0.1:{self.port}/console/")
            evaluate(r"""
(async()=>{
 window.settingsCheck=(ok,message)=>{if(!ok) throw new Error(message);};
 window.settingsWhen=(root,find)=>new Promise((resolve,reject)=>{
  const observer=new MutationObserver(check);
  const timeout=setTimeout(()=>{observer.disconnect();reject(new Error('Settings did not update.'));},4000);
  function check(){
   if(!find()) return;
   clearTimeout(timeout);observer.disconnect();resolve();
  }
  observer.observe(root,{attributes:true,childList:true,subtree:true});check();
 });
 const link=document.querySelector('[data-page=settings]');
 link.click();
 const frame=document.querySelector('.workspace iframe[data-console-page=settings]');
 settingsCheck(link.getAttribute('aria-current')==='page' && frame && !frame.hidden,'Settings opens in the main area.');
 settingsCheck(link.parentElement.matches('.nav-bottom') && link===link.parentElement.lastElementChild,
  'Settings stays at the bottom of navigation.');
 if(!frame.contentDocument?.querySelector('#undo-time')) await new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
 window.settingsDocument=frame.contentDocument;
 const input=settingsDocument.querySelector('#undo-time input[type=range]');
 window.settingsNow=settingsDocument.querySelector('#undo-time .setting-slider-now');
 window.settingsTick=settingsDocument.querySelector('#undo-time .setting-slider-tick');
 settingsCheck(innerWidth===1440 && innerHeight===900 && matchMedia('(prefers-color-scheme:dark)').matches,
  'The browser uses the dark 1440 x 900 view.');
 settingsCheck(settingsDocument.querySelector('h1').textContent==='Settings' && input.min==='1' && input.max==='10'
  && input.step==='1' && input.value==='10' && settingsNow.textContent==='Now 10 s'
  && settingsNow.hidden && settingsTick.hidden,
  'Settings shows the Undo time slider at the saved time and hides the tick and caption.');
 input.value='4';
 input.dispatchEvent(new Event('input',{bubbles:true}));
 settingsCheck(settingsDocument.querySelector('#undo-time output').value==='4 s','The value follows the slider.');
 input.dispatchEvent(new Event('change',{bubbles:true}));
 await settingsWhen(document.body,()=>document.querySelector('[data-send-undo] button'));
 settingsCheck(settingsNow.textContent==='Now 4 s' && settingsNow.hidden && settingsTick.hidden,
  'The saved 4 s matches the slider, so the tick and caption stay hidden.');
 const toast=document.querySelector('[data-send-undo]');
 settingsCheck(toast.querySelector('span').textContent==='Saved.' && toast.querySelector('button').textContent==='Undo',
  'The shared Saved. message offers Undo.');
 settingsCheck(document.querySelector('[data-page=studio] [data-studio-count]').hidden,'Zero actions keep the Needs me count hidden.');
})();
""")
            if proof := os.environ.get("SETTINGS_PROOF"):
                picture = cast(dict[str, str], browser.command("Page.captureScreenshot", {"format": "png"}, session))
                _ = Path(proof).write_bytes(base64.b64decode(picture["data"]))
            evaluate(r"""
(async()=>{
 document.querySelector('[data-send-undo] button').click();
 settingsCheck(settingsNow.textContent==='Now 10 s','Undo restores the slider before the server replies.');
 settingsCheck(!document.querySelector('[data-send-undo] button'),'Undo removes the button at the press.');
 await settingsWhen(document.body,()=>!document.querySelector('[data-send-undo]'));
 settingsCheck(settingsNow.textContent==='Now 10 s','The confirmed time stays at 10 s.');
 settingsCheck(settingsNow.hidden && settingsTick.hidden,'Undo restores the saved time and keeps the tick and caption hidden.');
 settingsCheck(!document.querySelector('[data-send-undo]'),'Undo removes the saved message.');
})();
""")
            self.assertEqual(settings_page.undo_seconds(self.root, conf.read("review_links")), 10)

    def test_browser_settings_theme_changes_the_shell_and_the_page_at_once(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        browser = Chrome(self.root.parent)
        self.addCleanup(browser.close)
        session = browser.session
        _ = browser.command("Emulation.setDeviceMetricsOverride",
                            {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False}, session)
        _ = browser.command("Emulation.setEmulatedMedia", {"features": [
            {"name": "prefers-color-scheme", "value": "dark"}]}, session)

        def evaluate(expression: str) -> None:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True}, session)
            self.assertNotIn("exceptionDetails", result, result)

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(console, "for_you_payload", return_value={"available": True, "count": 0})):
            browser.navigate(f"http://127.0.0.1:{self.port}/console/?page=settings")
            evaluate(r"""
(async()=>{
 window.themeCheck=(ok,message)=>{if(!ok) throw new Error(message);};
 window.themeWhen=find=>new Promise((resolve,reject)=>{
  const started=performance.now();
  (function poll(){
   if(find()) resolve();
   else if(performance.now()-started>4000) reject(new Error('The theme did not change.'));
   else requestAnimationFrame(poll);
  })();
 });
 const frame=document.querySelector('.workspace iframe[data-console-page=settings]');
 // The buttons exist before the frame runs the theme script.
 if(frame.contentDocument?.readyState!=='complete' || !frame.contentDocument.querySelector('#theme button'))
  await new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
 window.themeDocument=frame.contentDocument;
 window.themeBackgrounds=()=>[getComputedStyle(document.body).backgroundColor,
  getComputedStyle(themeDocument.body).backgroundColor].join(' ');
 const form=themeDocument.getElementById('theme'), undo=themeDocument.getElementById('undo-time');
 themeCheck(form.compareDocumentPosition(undo) & Node.DOCUMENT_POSITION_FOLLOWING,'Theme is above Undo time.');
 window.themeChoices=[...form.querySelectorAll('button')];
 themeCheck(themeChoices.map(button=>button.textContent+':'+button.getAttribute('aria-pressed')).join(',')===
  'Dark:true,Light:false,High contrast:false','With no saved theme, the dark system mode selects Dark.');
 themeCheck(themeBackgrounds()==='rgb(16, 21, 30) rgb(18, 18, 17)','The pages follow the dark system mode.');
 themeChoices[1].click();
 await themeWhen(()=>themeBackgrounds()==='rgb(255, 255, 255) rgb(246, 245, 242)');
 themeCheck(document.documentElement.dataset.theme==='light' && themeChoices[1].getAttribute('aria-pressed')==='true',
  'Light changes the shell and Settings at once.');
 themeChoices[2].click();
 await themeWhen(()=>themeBackgrounds()==='rgb(0, 0, 0) rgb(0, 0, 0)');
 themeCheck(themeChoices[2].getAttribute('aria-pressed')==='true' && !themeDocument.getElementById('theme-error').textContent,
  'High contrast is selected with no error.');
})();
""")
            if proof := os.environ.get("THEME_PROOF"):
                picture = cast(dict[str, str], browser.command("Page.captureScreenshot", {"format": "png"}, session))
                _ = Path(proof).write_bytes(base64.b64decode(picture["data"]))
            # The page changes at the press and the save runs after it (List 3134), so wait for the saved file.
            deadline = time.monotonic() + 5
            while settings_page.theme(self.root) is not settings_page.Theme.CONTRAST and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(settings_page.theme(self.root), settings_page.Theme.CONTRAST)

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
            status, hold, fields = self.held_result(f"{send_hold.HOLD_PATH}/{hold_id}")
            self.assertEqual((status, hold), (200, ""), fields)
            send.assert_called_once_with(f"staff:{other.id}", change_page.SENDER, ANY)
        self.assertIn(cast(str, fields["key"]), cache.get().records)
        self.assertEqual(len(investigation.records(other.id)), 1)
        # A browser that lost the answer reads the same result again; an Undo is now too late.
        self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{hold_id}")[::2], (200, fields))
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
            status, _, fields = self.held_result(hold)
            self.assertEqual(status, 200, fields)
            self.assertEqual(self.held_http("POST", hold + "/send")[0], 409)
            send.assert_called_once_with(f"staff:{other.id}", change_page.SENDER, ANY)
        self.assertEqual(len(investigation.records(other.id)), 1)

    def test_new_item_filed_check_only_reads_published_receipts(self) -> None:
        case, owner, body = self.held_new_item()
        request_id = cast(str, json.loads(body)["request_id"])
        folder = self.submission_draft_folder(request_id)
        query = f"?request_id={request_id}"
        headers = {"X-New-Item-Route": "producer"}
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        with (patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            self.assertEqual(self.new_item_http(query=query).status, 403)
            self.assertEqual(self.new_item_http(query=query, headers=headers | {"Origin": "http://foreign.invalid"}).status, 403)
            self.assertEqual(self.new_item_http(query="?request_id=../other", headers=headers).status, 400)
            missing = self.new_item_http(query=query, headers=headers)
            self.assertEqual((missing.status, json.loads(missing.body)), (200, {"filed": False}))
            self.assertFalse(folder.exists())
            status, _, result = self.held_http("POST", review_page.NEW_ITEM_PATH, body,
                                               headers={send_hold.HOLD_HEADER: "1"})
            self.assertEqual(status, 202, result)
            hold = f"{send_hold.HOLD_PATH}/{result['hold']}"
            pending = self.new_item_http(query=query, headers=headers)
            self.assertEqual((pending.status, json.loads(pending.body)), (200, {"filed": False}))
            self.assertEqual(self.hold_states(), ["pending"])
            self.assertFalse(folder.exists())
            self.assertEqual(investigation.records(owner.id), [])
            send.assert_not_called()
            self.assertEqual(self.held_http("POST", hold + "/send")[0], 200)
            self.assertEqual(self.held_result(hold)[0], 200)
            records = investigation.records(owner.id)
            self.assertEqual(len(records), 1)
            filed = self.new_item_http(query=query, headers=headers)
            self.assertEqual((filed.status, json.loads(filed.body)), (200, {"filed": True}))
            self.assertEqual(investigation.records(owner.id), records)
            send.assert_called_once()

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the New item browser test.")
    def test_browser_new_item_discards_retry_for_a_question_filed_on_page_close(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _ = self.review_fixture()
        keeper = self.configure_list_keeper()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        # The opened form starts a page capture. A real Firefox waits its full limit when the server stops first.
        _ = self.enterContext(patch.object(serve, "page_screenshot", return_value=base64.b64decode(PNG)))
        self.server.verified_tailscale_address = self.server.bound_address
        browser = shared_chrome(self)
        url = f"http://127.0.0.1:{self.port}{studio_page.PAGE_PATH}"
        words = "Can the queue show the next check?"

        def evaluate(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {
                "expression": expression, "awaitPromise": True, "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        with capture_sender("send_message") as send:
            browser.navigate(url)
            held = evaluate(r"""
(async () => {
 const dialog = document.querySelector('#review-new-item');
 const form = dialog.querySelector('form');
 const producer = () => [...form.querySelectorAll('[name="recipient_id"]')]
  .find(input => input.value === __KEEPER__);
 document.querySelector('[data-owner-new]').click();
 if (!producer()) await new Promise(resolve => {
  const observer = new MutationObserver(() => {
   if (producer()) { observer.disconnect(); resolve(); }
  });
  observer.observe(dialog, {childList:true, subtree:true});
 });
 form.querySelector('[name="kind"][value="question"]').click();
 producer().click();
 if (form.elements.include_page.checked) form.elements.include_page.click();
 form.elements.words.value = __WORDS__;
 form.elements.words.dispatchEvent(new InputEvent('input', {bubbles:true}));
 const realFetch = window.fetch;
 const held = Promise.withResolvers();
 window.fetch = async (url, options) => {
  const response = await realFetch(url, options);
  if (response.headers.get('X-Send-Hold') === 'held') held.resolve(await response.clone().json());
  return response;
 };
 const send = form.querySelector('[type="submit"]');
 if (send.disabled) throw new Error('Send is disabled.');
 send.click();
 const result = await held.promise;
 return {hold:result.hold, request:JSON.parse(sessionStorage.getItem('console.new-item.submitted')).payload.request_id};
})()
""".replace("__KEEPER__", json.dumps(keeper.id)).replace("__WORDS__", json.dumps(words)))
            self.assertIsInstance(held, dict)
            draft = cast(dict[str, str], held)
            self.assertEqual(the_list.records(keeper.id), [])

            browser.navigate("about:blank")
            status, _, filed = self.held_result(f"{send_hold.HOLD_PATH}/{draft['hold']}")
            self.assertEqual(status, 200, filed)
            self.finish_new_item_posts()
            self.assertRegex(cast(str, filed["id"]), r"^Q[1-9][0-9]*$")
            saved_rows = the_list.records(keeper.id)
            self.assertEqual(len(saved_rows), 1)
            send_count = send.call_count
            for storage in ("submitted", "shipped List pointer"):
                with self.subTest(storage=storage):
                    browser.navigate(url)
                    if storage == "shipped List pointer":
                        _ = evaluate(f"""(() => {{
 sessionStorage.removeItem('console.new-item.submitted');
 sessionStorage.removeItem('console.list.pending-send.' + {json.dumps(draft["request"])});
 sessionStorage.removeItem('console.list.pending-send.state.' + {json.dumps(draft["request"])});
 sessionStorage.setItem('console.list.pending-send', {json.dumps(draft["request"])});
}})()""")
                    else:
                        _ = evaluate("""(async () => {
 while (sessionStorage.getItem('console.new-item.submitted') !== null)
  await new Promise(resolve => setTimeout(resolve, 20));
})()""")
                    lookups = [] if storage == "submitted" else [draft["request"]]
                    restored = evaluate(r"""
(async () => {
 const requestId = __ID__;
 const lookups = [];
 const actualFetch = window.fetch;
 window.fetch = (url, options) => {
  const id = new URL(url, location.href).searchParams.get('request_id');
  if (id) lookups.push(id);
  return actualFetch(url, options);
 };
 document.querySelector('[data-owner-new]').click();
 const dialog = document.querySelector('dialog:modal');
 const send = dialog.querySelector('[type="submit"]');
 const waiting = dialog.querySelector('[data-recipients-loading]');
 if (!waiting.hidden) await new Promise(resolve => {
  const observer = new MutationObserver(() => {
   if (waiting.hidden) { observer.disconnect(); resolve(); }
  });
  observer.observe(waiting, {attributes:true});
 });
 return {button:send.textContent, words:dialog.querySelector('textarea').value, lookups,
  separate:!dialog.querySelector('[data-later-draft]').hidden,
  submitted:sessionStorage.getItem('console.new-item.submitted') !== null,
  pointer:sessionStorage.getItem('console.list.pending-send.' + requestId) !== null};
})()
""".replace("__ID__", json.dumps(draft["request"])))
                    self.assertEqual(restored, {"button": "Send", "words": "", "separate": False, "submitted": False,
                                                "pointer": False, "lookups": lookups})
            self.finish_new_item_posts()
            self.assertEqual(the_list.records(keeper.id), saved_rows)
            self.assertEqual(send.call_count, send_count)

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
            self.assertEqual(self.held_result(result)[0], 200)
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
            repeated = self.held_http("POST", review_page.NEW_ITEM_PATH, body, headers=headers)
            self.assertEqual((repeated[0], repeated[1], repeated[2]["hold"]), (202, "held", request_id))
            self.assertEqual(self.hold_states(), ["released"])
            send.assert_called_once()
        self.assertEqual(len(investigation.records(other.id)), 1)

    def test_changed_words_keep_distinct_action_receipts(self) -> None:
        from scripts.review_links import receipt_alert
        from scripts.review_links.test_review_submissions import PNG

        case, question, row = self.filed_studio_team_question()
        other = fixture_member("producer", name="another-recipient")
        request_item = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, other.id),
                               page="review", request_id="r6-" + uuid4().hex,
                               page_recipient=new_item_dialog.PageRecipient.SELECTED)
        body = self.new_item_body(request_item)
        until = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        _ = the_list.park(row.keeper, row.item.id, until, source=list_records.PAGE_SOURCE)
        cache = self.server.review_cache
        shown = cache.get().body(question, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        revision = shown.split(b'name="revision" value="', 1)[1].split(b'"', 1)[0].decode()
        later = urlencode({"revision": revision, "later": until.isoformat(), "request": send_hold.new_hold_id()})
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\nsave.receipt_alert_minutes=60\n")
        item = the_list.add(row.keeper, "Two requests", owner=other.id, source="nate", changes={})
        request, token = list_page.signed_item_request(list_page.ListRecord(row.keeper, item), list_page.form_secret(self.root))
        fields = {"keeper": row.keeper, "id": item.id, "request": request, "token": token, "action": "tell", "until": ""}
        browser_key = request_item.request_id + uuid4().hex
        draft = cast(dict[str, object], json.loads(body))

        def check_changed_copy(hold: str, target: str) -> None:
            submission = new_item_dialog.read_submission_key(target)
            self.assertFalse(submission.request_id.startswith(request_item.request_id))
            server = self.server
            server.page_captures.missing_copy(browser_key, target)
            restored = serve.PageCaptures(self.root / serve.PAGE_CAPTURE_FOLDER)
            self.assertEqual(restored.target(browser_key), submission)
            evidence = serve.capture_evidence_key(submission)
            with review_submissions.scoped_submission(submission) as located:
                details = located.details

            def attachments() -> str:
                failure = restored.failures().get(evidence, item_details.NO_SCREENSHOT_FAILURE)
                return review_page.submission_assets(evidence, details, failure=failure)

            reason = "Your browser did not send a copy of the page."
            self.assertIn(reason, attachments())
            copy = {"token": server.new_item_token, "capture_key": browser_key, "page_capture": capture_fields()}
            start = time.time()
            with (patch.object(server, "page_captures", restored),
                  patch.object(shutil, "which", side_effect=fake_firefox),
                  patch.object(serve, "page_screenshot", return_value=base64.b64decode(PNG)),
                  patch.object(time, "time", return_value=start) as clock,
                  patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed())):
                self.assertEqual(self.new_item_http(json.dumps(copy).encode()).status, 202)
                self.assertEqual(self.page_capture_preview(browser_key).status, 200)
                clock.return_value = start + 601
                restored.expire()
                self.assertEqual(self.page_capture_preview(browser_key).status, 404)
                clock.return_value = start + 3601
                receipt_alert.check_saves(server.send_holds, stopped=False)
                self.assertNotIn(hold, server.send_holds.picture_waits())
                self.assertNotIn(reason, attachments())

        with capture_sender("send_message"), capture_sender("send_to_staff"):
            for path, bodies in (
                (review_page.NEW_ITEM_PATH, [body, json.dumps({**draft, "words": "Investigate the second layout."}).encode()]),
                (studio_page.PAGE_PATH, [urlencode({**fields, "words": text}).encode() for text in ("First.", "Second.")]),
                (review_page.PAGE_PATH, [(case.body(question, "later", text) + "&" + later).encode() for text in ("One.", "Two.")]),
            ):
                key = send_hold.new_hold_id()
                headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: key}
                if path == review_page.NEW_ITEM_PATH:
                    headers[send_hold.PICTURES_HEADER] = "1"
                    headers[send_hold.PAGE_COPY_HEADER] = browser_key
                else:
                    headers["Content-Type"] = "application/x-www-form-urlencoded"
                if path == review_page.PAGE_PATH:
                    headers[review_page.SAVE_ATTEMPT_HEADER] = uuid4().hex
                keys: list[str] = []
                for words in bodies * 2:
                    status, _, answer = self.held_http("POST", path, words, headers=headers)
                    self.assertEqual(status, 202, answer)
                    keys.append(cast(str, answer["hold"]))
                self.assertEqual(keys[0], key)
                self.assertNotEqual(keys[0], keys[1])
                self.assertEqual(keys[:2], keys[2:])
                for hold in keys[:2]:
                    endpoint = f"{send_hold.HOLD_PATH}/{hold}"
                    if path == review_page.PAGE_PATH:
                        saved = self.server.store_folder / send_hold.HOLD_FOLDER / f"{hold}.json"
                        pending = cast(send_hold.PendingFile, json.loads(saved.read_bytes()))
                        attempt = parse_qs(base64.b64decode(pending["body"]).decode())["failure_attempt"][0]
                        self.assertEqual(self.server.review_attempts.outcome(attempt, self.server.delivery_status),
                                         serve.ReviewSaveAttemptState.PENDING)
                    self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
                    status, _, reply = self.held_result(endpoint)
                    self.assertEqual(status, 200, reply)
                    if path == review_page.NEW_ITEM_PATH:
                        batch = self.server.send_holds.pictures(hold)
                        with self.subTest(hold=hold):
                            self.assertEqual(batch.get("page_copy_key"), browser_key)
                        if hold != key:
                            check_changed_copy(hold, str(reply["picture_submission"]))
                    if path == review_page.PAGE_PATH:
                        self.assertEqual(reply["words_saved"], True)
                        self.assertTrue(self.review_posts.wait_until_none_run())
                        repeated = self.held_http("POST", path, bodies[keys.index(hold)], headers=headers)
                        self.assertEqual((repeated[0], repeated[2].get("hold")), (200, hold), repeated)
                        self.assertEqual(self.held_result(endpoint)[2], reply)
        parked = the_list.feedback_requests(list_records.load(row.keeper, row.item.id))
        self.assertCountEqual([notice.form_words for notice in parked.values()], ["One.", "Two."])
        self.assertEqual(len(investigation.records(other.id)), 2)
        notices = the_list.feedback_requests(list_records.load(row.keeper, item.id))
        self.assertCountEqual([notice.words for notice in notices.values()], ["First.", "Second."])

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
            self.assertEqual(self.held_result(result)[::2],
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
            status, _, saved = self.held_result(hold)
            self.assertEqual(status, 200, saved)
            row, = the_list.records(morty.id)
            assert isinstance(row.report, list_records.ListReport)
            self.assertEqual((saved["list_number"], saved["key"]), (row.number, row.report.evidence_key))
            notice, = read_new_item_notices(notices)
            self.assertEqual(notice["rows"], [row.id])

            status, _, retry = self.held_http("POST", review_page.NEW_ITEM_PATH, body)
            self.assertEqual(status, 200, retry)
            self.assertEqual(retry, saved | {"version": retry["version"]})
            self.assertEqual(the_list.records(morty.id), [row])
            self.assertEqual(len(investigation.records(owner.id)), 1)
            self.assertEqual(read_new_item_notices(notices), [notice])

    def test_each_console_send_path_holds_a_marked_send_and_no_other_path_does(self) -> None:
        marked = {send_hold.HOLD_HEADER: "1"}
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\nnew_item.max_total_image_bytes=1\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        _ = self.enterContext(patch.object(change_browser, "browser_manifest", return_value=("token", "")))
        browser = f"/{change_page.CONSOLE_FOLDER}/changes.html"
        request = uuid4().hex
        signed = urlencode({"keeper": "keeper", "id": "L1", "action": "tell", "words": "Words", "until": "",
                            "request": request, "token": list_page.signed_token("token", "keeper", "L1", request)})
        paths = (review_page.PAGE_PATH, list_page.PAGE_PATH, studio_page.PAGE_PATH,
                 list_page.STUDIO_CARD_PATH, images.PAGE_PATH, review_page.NEW_ITEM_PATH,
                 new_item_dialog.NEW_ITEM_PATH, browser)
        requests = [(path, signed.encode() if path in (list_page.PAGE_PATH, studio_page.PAGE_PATH) else b"outcome=works")
                    for path in paths]
        requests.extend((path, b"{}" + b" " * (1024 * 1024)) for path in serve.NEW_ITEM_PATHS)
        for path, body in requests:
            with self.subTest(path=path, size=len(body)), patch.object(serve.ReviewLinksHandler, "_write_post") as write:
                status, hold, fields = self.held_http("POST", path, body, headers=marked)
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
            self.assertEqual(list_records.load(morty.id, item.id), item)
            undo = f"{send_hold.HOLD_PATH}/{fields['hold']}/undo"
            self.assertEqual(self.held_http("POST", undo)[::2], (200, {"outcome": "undone"}))
        deliver.assert_not_called()
        self.assertEqual(list_records.load(morty.id, item.id), item)

    def test_studio_held_ask_survives_change_review_join(self) -> None:
        morty, item = self.list_keeper_item("An item with a held question")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        members = staff.StaffSnapshot((morty,))
        for accessor in ("snapshot", "authority_snapshot"):
            _ = self.enterContext(patch.object(staff, accessor, return_value=members))
        folder = change_page.console_folder(self.root)
        manifest = folder / change_page.BROWSER_MANIFEST
        before = change_browser.browser_manifest(folder)[0]
        route = the_list.ListQuestionRouting(members).receiver(morty.id, item.producer)
        request, token = list_page.signed_item_request(list_page.ListRecord(morty.id, item), before,
                                                      ask_signature=route.signature)
        prefix, retry = list_page.ListFormRequestPrefix.parse(request)
        self.assertEqual(prefix.format() + retry, request)
        words = "Which check passed?"
        fields = {"keeper": morty.id, "id": item.id, "request": request, "token": token,
                  "action": "question", "words": words, "until": ""}
        headers = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
        status, hold, result = self.held_http("POST", studio_page.PAGE_PATH, urlencode(fields).encode(), headers=headers)
        self.assertEqual((status, hold), (202, "held"), result)
        hold_id = cast(str, result["hold"])

        source = self.root / "change-review - source.md"
        destination = self.root / "change-review - destination.md"
        remap = change_routing.ListRowRemap(destination, {source: {"C1": "C1"}, destination: {"C1": "C2"}}, {})
        updates = change_routing.remap_review_link_files(self.root, remap, [])
        _ = manifest.write_bytes(updates[manifest] or b"")
        self.assertNotEqual(change_browser.browser_manifest(folder)[0], before)

        status, hold, result = self.held_http("POST", studio_page.PAGE_PATH,
            urlencode(fields).encode(), headers={**headers, send_hold.REQUEST_HEADER: hold_id})
        self.assertEqual((status, hold, result["hold"]), (202, "held", hold_id))

        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        restarted = send_hold.Holds(self.server.store_folder / send_hold.HOLD_FOLDER,
                                    send_hold.replay_to(self.server.bound_address, self.port),
                                    record_replay=self.server.review_attempts.record_hold_replay)
        _ = self.enterContext(patch.object(self.server, "send_holds", restarted))
        restarted.recover()
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            endpoint = f"{send_hold.HOLD_PATH}/{hold_id}"
            self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
            status, _, result = self.held_result(endpoint)
            self.assertEqual(status, 200, result)
            send.assert_called_once()
        question, = list_records.load(morty.id, item.id).questions
        self.assertEqual(question.words, words)
        status, hold, result = self.held_http("POST", studio_page.PAGE_PATH, urlencode(fields).encode(), headers=headers)
        self.assertEqual((status, hold), (400, "refused"), result)
        self.assertEqual(result["reason"], "the List token does not match this page")
        fresh_token = list_page.request_token(self.root, morty.id, item.id, request)
        status, response = self.post(studio_page.PAGE_PATH, urlencode({**fields, "id": "L99999", "token": fresh_token}),
                                     headers={send_hold.REPLAY_HEADER: "1"})
        self.assertEqual((status, json.loads(response)), (503, {"pending": True}))
        status, response = self.post(studio_page.PAGE_PATH, hold_id, headers={
            send_hold.REPLAY_HEADER: "1", send_hold.LIST_COMMIT_HEADER: "0" * 64})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(response)["reason"], "The List send does not match an accepted hold.")

    def test_a_marked_send_without_one_exact_size_is_refused_and_not_held(self) -> None:
        configuration = conf.path("review_links")
        _ = write_config_fixture(configuration, "undo_seconds=60\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        oversized = new_item_dialog.read_new_item_limits().body_read_bytes + 1
        for case, headers, body, status, reason, override in (
            ("two sizes", ["Content-Length: 5", "Content-Length: 5"], b"", b"400",
             b"The send has no valid size.", ""),
            ("chunked", ["Content-Length: 5", "Transfer-Encoding: chunked"], b"", b"400",
             b"The send has no valid size.", ""),
            ("too large", [f"Content-Length: {oversized}"], b"", b"400", b"The send is empty or too large.", ""),
            ("short body", ["Content-Length: 100"], b"words", b"400", b"The send is incomplete.", ""),
            ("unusable limits", ["Content-Length: 100"], b"", b"400", b"The send is incomplete.",
             "undo_seconds=60\nnew_item.max_images=0\n"),
        ):
            with self.subTest(case=case):
                if override:
                    _ = write_config_fixture(configuration, override)
                answer = self.raw_held_post(headers, body)
                self.assertEqual(answer.split(b" ", 2)[1:2], [status], answer[:300])
                self.assertIn(reason, answer)
        self.assertEqual(list((self.root / send_hold.HOLD_FOLDER).glob("*.json")), [])
        answer = self.raw_held_post(["Content-Length: 5"], b"words")
        self.assertEqual(answer.split(b" ", 2)[1:2], [b"202"], answer[:300])
        stored, = (self.root / send_hold.HOLD_FOLDER).glob("*.json")
        pending = cast(send_hold.PendingFile, json.loads(stored.read_text()))
        self.assertEqual(base64.b64decode(pending["body"]), b"words")

        from scripts.review_links.test_review_submissions import PNG

        _, _, request = self.page_bug_fixture()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\nnew_item.max_images=0\n")
        picture = new_item_dialog.PastedImage("image/png", PNG)
        large = self.new_item_body(replace(request, images=(picture,))) + b" " * serve.FALLBACK_SAVE_BYTES
        code, marker, result = self.held_http("POST", review_page.NEW_ITEM_PATH, large,
                                               headers={send_hold.HOLD_HEADER: "1"})
        self.assertEqual((code, marker), (202, "held"), result)
        key = result["hold"]
        stored = self.root / send_hold.HOLD_FOLDER / f"{key}.json"
        pending = cast(send_hold.PendingFile, json.loads(stored.read_text()))
        self.assertEqual(base64.b64decode(pending["body"]), large)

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
            status, hold, answer = self.held_result(f"{send_hold.HOLD_PATH}/{fields['hold']}")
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
              patch.object(review_save_bug, "_send", return_value="sent to morty") as alert,
              patch.object(change_page, "send_to_staff", side_effect=OSError("The owner is offline."))):
            status, hold, fields = self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=marked)
            self.assertEqual((status, hold), (202, "held"))
            status, hold, answer = self.held_result(f"{send_hold.HOLD_PATH}/{fields['hold']}")
            self.assertEqual((status, hold, answer.get("answer")), (200, "", "not works: The proof failed."))
            self.assertEqual(answer.get("send_failure"), "Delivery failed: The owner is offline.")
            self.assertFalse(answer["delivery_pending"])
            self.assertIs(answer["words_saved"], True)
            # The held POST sends the alert after its reply.
            self.assertTrue(self.review_posts.wait_until_none_run())
        rows = {row["#"]: row for row in change_review.review_rows(case.fixture.review_list)}
        self.assertEqual(rows["C1"]["Verdict"], "not works: The proof failed.")
        items = the_list.records(keeper.id)
        reports = [item.report for item in items if isinstance(item.report, list_records.ListReport)]
        self.assertEqual([(report.kind, report.words) for report in reports],
                         [(list_records.ReportKind.CHANGE, 'The proof failed.')])
        alert.assert_called_once()
        self.assertIn('Delivery failed.', cast(str, alert.call_args.args[0]))
        self.assertEqual(investigation.records(keeper.id), [])
        self.assertEqual(len(items), 1)

    def test_a_held_send_after_the_test_body_writes_no_state(self) -> None:
        case = self.review_fixture(changes=1)
        keeper = fixture_member('producer', name='morty')
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        form = case.card_body(cache.get(), "page-owner/C1", "not works", "The proof failed.")
        marked = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(send_hold, "RELEASE_GRACE_SECONDS", 0.0),
              patch.object(change_page, "send_to_staff", side_effect=OSError("The owner is offline.")) as sender):
            status, hold, _fields = self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=marked)
            self.assertEqual((status, hold), (202, "held"))
            # The cleanup runs before the Undo time ends, as a test that ends at once does.
            self.finish_background_writes()
            time.sleep(1.5)
        sender.assert_not_called()
        self.assertEqual(investigation.records(keeper.id), [])

    def test_list_owner_control_and_sends_use_the_configured_producer(self) -> None:
        case = self.review_fixture()
        default = case.ready_submission_recipient()
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"),
                                 f"page.list.owner={morty.id}\npage.studio.owner={morty.id}\nowner.default={default.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        listing = self.request(studio_page.PAGE_PATH)
        self.assertEqual(listing.status, 200)
        self.assertIn(b'data-page-owner="studio"', listing.body)
        self.assertNotIn(b'data-list-new', listing.body)
        self.assertEqual(listing.body.count(b'data-owner-new aria-label='), 1)
        owner_control = listing.body.partition(b'data-page-owner="studio">')[2].partition(b"</div>")[0]
        self.assertRegex(owner_control, rb'data-color-text="role.producer"[^>]*>morty</span>')
        self.assertIn(b'aria-label="New item for morty"', owner_control)
        self.assertEqual(listing.body.count(b'<dialog id="review-new-item"'), 1)
        options = self.new_item_http(query="?page=list")
        self.assertEqual(options.status, 200)
        fields = cast(dict[str, object], json.loads(options.body))
        expected = [{"id": morty.id, "name": "morty", "proposal": True},
                    {"id": default.id, "name": default.name, "proposal": True}]
        self.assertEqual(fields["page_owner"], morty.id)
        self.assertCountEqual(cast(list[dict[str, object]], fields["recipients"]), expected)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={default.id}\nowner.default={default.id}\n")
        current_options = cast(dict[str, object], json.loads(self.new_item_http(query="?page=list").body))
        self.assertEqual(current_options["page_owner"], default.id)
        self.assertCountEqual(cast(list[dict[str, object]], current_options["recipients"]), expected)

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
                    row = list_records.load(producer.id, f"L{number}")
                    self.assertEqual((row.owner, row.producer), (recipient.id, recipient.id))
                    if kind == new_item_dialog.SubmissionKind.QUESTION:
                        self.assertEqual(row.reviews, (saved["key"],))
                    else:
                        assert isinstance(row.report, list_records.ListReport)
                        self.assertEqual(row.report.evidence_key, saved["key"])
                    send.assert_called_once_with(f"staff:{recipient.id}", change_page.SENDER, ANY)
        self.assertEqual(the_list.records(morty.id), [])

    def test_new_item_command_files_through_the_handler_and_makes_its_list_item(self) -> None:
        _ = self.check_new_item_command()

    def test_new_item_command_files_a_proposal_for_its_producer(self) -> None:
        _ = self.check_new_item_command(kind=new_item.ItemType.PROPOSAL, review_type=review_items.ReviewType.PROPOSAL,
                                        words="frame time graph")

    def test_new_item_command_reuses_the_draft_after_a_lost_reply(self) -> None:
        for change_mapping in (False, True):
            with self.subTest(change_mapping=change_mapping), self.lose_list_send_response() as responses:
                item = self.check_new_item_command(fail_retry=True, change_mapping=change_mapping)
                first, = responses
                self.assertEqual(first["list_number"], item.number)
                assert isinstance(item.report, list_records.ListReport)
                self.assertEqual(first["key"], item.report.evidence_key)

    def test_mac_caller_proof_files_one_item_with_the_original_author(self) -> None:
        case = self.review_fixture()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        prefix = f"i1716-{uuid4().hex[:8]}-4"
        _ = write_config_fixture(conf.path("machines"))
        producer = fixture_member("test_producer", name=f"{prefix}-producer")
        showrunner = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        unit = fixture_member("test_unit", name=f"{prefix}-charts", parent=showrunner.id)
        caller = fixture_member("test_producer", name=f"{prefix}-caller")
        caller = staff.publish_owner(caller, caller.current_session, "codex", "mac", started_at=datetime.now(timezone.utc))
        owner = staff.resolve_native_owner(staff.snapshot(), caller.current_session)
        assert isinstance(owner, staff.StaffOwner)
        keeper = self.configure_list_keeper()
        _ = conf.path("producer_map").write_text(f"{unit.id} = {producer.id}\n", encoding="utf-8")
        options = new_item.Options(self.server.new_item_token, ())
        draft = "r6-" + uuid4().hex
        body = new_item.request_body(options, new_item.ItemType.BUG, producer.id, "The chart has a gap.",
                                     unit.id, draft, new_item_dialog.PageRecipient.PRODUCER,
                                     caller=new_item.FilingCaller.from_owner(owner))

        with (patch.object(self.server, "review_cache", cache), patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_to_staff"), self.lose_list_send_response() as replies):
            with self.assertRaises(RemoteDisconnected):
                _ = self.new_item_http(body, finished=True)
            _ = staff.publish_owner(caller, staff.StaffId(str(uuid4())), "claude", "mac", started_at=datetime.now(timezone.utc))
            response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(json.loads(response.body)["list_number"], replies[0]["list_number"])
            fresh_draft = body.replace(draft.encode(), ("r6-" + uuid4().hex).encode())
            stale = self.new_item_http(fresh_draft, finished=True)
            self.assertEqual(stale.status, 409, stale.body)
            self.assertIn(b"no longer the current owner", stale.body)
            self.assertNotIn(b"generation", stale.body)
        item, = the_list.records(keeper.id)
        self.assertEqual((item.owner, item.producer, item.unit), (unit.id, producer.id, unit.name))
        self.assertEqual(item.requested_by, caller.id)
        self.assertIn(caller.name, "\n".join(event.source for event in item.log))
        author = cast(dict[str, object], json.loads((self.submission_draft_folder(draft) / "list-filing.json").read_text()))
        self.assertEqual(author["author"], caller.id)

    def test_enhancement_command_files_and_prefixes_the_list_title_with_long_words(self) -> None:
        first_line = "Show the next check in the row."
        _ = self.check_new_item_command(
            kind=new_item.ItemType.ENHANCEMENT, review_type=review_items.ReviewType.INVESTIGATION,
            words=first_line + "\n" + "x" * 40_001,
            prefix="Enhancement: ")

    def test_feature_command_files_a_feature_and_prefixes_the_list_title(self) -> None:
        first_line = "Add a button that opens the run log."
        item = self.check_new_item_command(
            kind=new_item.ItemType.FEATURE, review_type=review_items.ReviewType.INVESTIGATION,
            words=first_line + "\n" + "x" * 40_001,
            prefix="Feature: ")
        self.assertIs(list_records.item_type(item), list_records.ItemType.FEATURE)

    def test_enhancement_command_reuses_the_draft_after_a_lost_reply(self) -> None:
        words = "Show the next check in the row."
        with self.lose_list_send_response() as responses:
            item = self.check_new_item_command(
                fail_retry=True, kind=new_item.ItemType.ENHANCEMENT, review_type=review_items.ReviewType.INVESTIGATION,
                words=words, prefix="Enhancement: ")
        first, = responses
        assert isinstance(item.report, list_records.ListReport)
        self.assertEqual((first["list_number"], first["key"]), (item.number, item.report.evidence_key))

    def test_new_item_command_reuses_a_draft_filed_without_a_notice(self) -> None:
        with self.lose_list_send_response() as responses:
            item = self.check_new_item_command(fail_retry=True, legacy_notice=True)
        first, = responses
        assert isinstance(item.report, list_records.ListReport)
        self.assertEqual((first["list_number"], first["key"]), (item.number, item.report.evidence_key))

    def test_new_item_command_saves_the_link_with_the_row(self) -> None:
        with patch.object(the_list, "link", side_effect=OSError("No space left on device")) as link:
            item = self.check_new_item_command()
        link.assert_not_called()
        assert isinstance(item.report, list_records.ListReport)
        evidence = investigation.list_evidence_record(item.report.evidence_key)
        destination = evidence.list_destination
        assert isinstance(destination, list_destination.ListDestination)
        self.assertEqual(list_records.load(destination.keeper, f"L{destination.number}"), item)

    def test_restart_recovers_a_list_notice_after_the_row_exists(self) -> None:
        self.check_list_notice_recovery(stop_before_row=False)

    def test_restart_recovers_a_list_row_after_its_number_is_reserved(self) -> None:
        for scenario in ("active", "retired", "authority unavailable", "staff unavailable with answered marker"):
            with self.subTest(scenario=scenario):
                self.check_list_notice_recovery(stop_before_row=True, retire_producer=scenario == "retired",
                                                authority_unavailable=scenario == "authority unavailable",
                                                answered_marker=scenario == "staff unavailable with answered marker")

    def test_restart_files_a_studio_question_before_claiming_its_notice(self) -> None:
        _ = self.enterContext(legacy_question_store())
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
                self.assertEqual(self.failed_new_item(body).status, 503)
            self.assertEqual(the_list.records(keeper.id), [])
            self.assertEqual(read_new_item_notices(log), [])
            pending, = review_submissions.pending_initial_deliveries(case.root)
            restarted = change_page.DeliveryStatus(case.root)
            with patch.object(restarted, "write_slots", side_effect=OSError("The notice claim stopped.")):
                review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            item, = the_list.records(keeper.id)
            source = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE,
                                                 f"submission/question/{pending.address.request_id}")
            self.assertEqual(item.native_question, source)
            self.assertIs(item.state, list_records.ItemState.WORKING)
            self.assertIs(the_list.question_item_exchanges(item)[0].answer, list_exchange.QuestionWithoutAnswer.OPEN)
            self.assertEqual(read_new_item_notices(log), [])
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            with patch.object(self.server, "delivery_status", restarted):
                self.assertEqual(self.repeat_new_item(body).status, 200)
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
        saved = self.staged_legacy_question(request)
        backup = self.root / "question-backup.md"
        save_row = the_list._save  # pyright: ignore[reportPrivateUsage]

        def remove_question_after_save(store: record_store.NumberedRecords, item: list_records.ListItem) -> None:
            save_row(store, item)
            _ = saved.path.rename(backup)

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO())):
            with patch.object(the_list, "_save", side_effect=remove_question_after_save):
                response = self.failed_new_item(self.new_item_body(request))
            self.assertEqual(response.status, 503, response.body)
            item, = the_list.records(keeper.id)
            self.assertIs(item.native_question, list_records.NoQuestionItem.ORDINARY)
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
            repeated = self.repeat_new_item(self.new_item_body(request))
            self.assertEqual(repeated.status, 200, repeated.body)
        typed, = the_list.records(keeper.id)
        self.assertEqual(typed.id, item.id)
        self.assertEqual(typed.native_question, list_records.NativeQuestionItem(
            list_records.QuestionItemKind.FROM_NATE, f"submission/question/{pending.address.request_id}"))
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
        saved = self.staged_legacy_question(request)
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

        native = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE,
                                             f"submission/question/{saved.request_id}")
        load = list_records.load
        confirmed: set[int] = set()

        def read_row(keeper_id: staff.StaffId, identity: str, *, sources: list[Path] | None = None) -> list_records.ListItem:
            row = load(keeper_id, identity, sources=sources)
            if row.native_question == native and not read_new_item_notices(log):
                confirmed.add(row.number)
            return row

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              new_item_notice_log(self.root, keeper.id) as log,
              patch.object(list_records, "load", side_effect=read_row)):
            response = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(response.status, 200, response.body)
        receipt = cast(dict[str, object], json.loads(response.body))
        row, = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(confirmed, {row.number})
        self.assertEqual(receipt["list_number"], row.number)
        self.assertEqual(the_list.review_reservation(reservation), list_destination.ListDestination(keeper.id, row.number))
        self.assertEqual(row.native_question, native)
        self.assertIs(row.state, list_records.ItemState.WORKING)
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
        saved = self.staged_legacy_question(request)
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
            response = self.failed_new_item(self.new_item_body(request))
            self.assertEqual(response.status, 503, response.body)
            self.assertEqual(self.repeat_new_item(self.new_item_body(request)), response)
            review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
            claim.assert_not_called()
        self.assertIn(f"Cannot confirm the question source for L{destination.number}.", errors.getvalue())
        self.assertEqual(read_new_item_notices(log), [])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [pending])
        self.assertFalse(reservation.exists())
        row, = the_list.records(destination.keeper, include_closed=True)
        self.assertEqual(row.number, destination.number)
        self.assertIsInstance(row.report, list_records.ListReport)
        self.assertIs(row.native_question, list_records.NoQuestionItem.ORDINARY)

    def test_studio_valid_route_requires_a_native_row_when_the_keeper_is_lost(self) -> None:
        self.check_studio_question_fallback_with_an_ordinary_report("valid")

    def test_studio_unavailable_route_requires_a_native_row_before_fallback(self) -> None:
        self.check_studio_question_fallback_with_an_ordinary_report("unavailable")

    def test_studio_skipped_route_requires_a_native_row_before_the_first_claim(self) -> None:
        self.check_studio_question_fallback_with_an_ordinary_report("skipped")

    def test_studio_defers_fallback_until_the_only_linked_question_row_reads(self) -> None:
        case = self.review_fixture()
        keeper = fixture_member("producer", name="recovering-keeper")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        review_key = review_items.submission_review_key(saved)
        number = the_list.add_review_item(keeper.id, "Choose a layout", item_type=list_records.ItemType.QUESTION, owner=owner.id, producer=owner.id, unit="",
            words=saved.words, evidence=review_page.PAGE_PATH + "#" + urlencode({"jump": review_key}),
            review_key=review_key, source="nate via New item", reservation=self.root / "legacy-number")
        destination = list_destination.ListDestination(keeper.id, number)
        key = f"submission/question/{saved.request_id}"
        native = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, key)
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

        _ = legacy_producer_fixture(keeper.id, "claude:sonnet:high")
        before = route.read_bytes()
        pending, = review_submissions.pending_initial_deliveries(case.root)
        restarted = change_page.DeliveryStatus(case.root)
        with (new_item_notice_log(self.root, keeper.id) as log,
              patch.object(restarted, "write_slots", wraps=restarted.write_slots) as claim):
            with (patch.object(list_records, "load", side_effect=list_records.ListError("The row read failed.")) as load,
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

    def test_studio_defers_fallback_for_a_broken_list_folder_symlink(self) -> None:
        case = self.review_fixture()
        keeper = fixture_member("producer", name="recovering-keeper")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        reservation = review_submissions.list_filing_reservation(saved)
        route = reservation.with_name("list-filing.json")
        before = route.read_bytes()
        original = saved.path.read_bytes()
        pending, = review_submissions.pending_initial_deliveries(case.root)
        folder = list_records.folder(keeper.id)
        folder.parent.mkdir(parents=True, exist_ok=True)
        target = self.root / "missing-list-folder"
        folder.symlink_to(target, target_is_directory=True)
        _ = legacy_producer_fixture(keeper.id, "claude:sonnet:high")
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
        saved = self.staged_legacy_question(request)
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
        self.assertEqual(the_list.review_reservation(reservation), list_destination.ListDestination(former.id, 1))
        self.assertEqual(len(read_new_item_notices(log)), 1)

    def test_numeric_studio_reservation_keeps_its_item_after_another_item_links(self) -> None:
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        review_actions.ensure_submission_list_item(saved.address)
        original, = the_list.records(keeper.id, include_closed=True)
        self.assertEqual(original.number, 1)
        reservation = review_submissions.list_filing_reservation(saved)
        _ = reservation.write_text("1\n")
        other = the_list.add(keeper.id, "Other item", owner=owner.id, source="nate", changes={})
        other = the_list.link(keeper.id, other.id, (review_items.submission_review_key(saved),), source="nate")
        self.assertEqual(other.number, 2)
        destination = list_destination.ListDestination(keeper.id, original.number)
        linked = list_destination.ListDestination(keeper.id, other.number)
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
                saved = self.staged_legacy_question(request)
                reservation = review_submissions.list_filing_reservation(saved)
                destination = list_destination.ListDestination(keeper.id, 1)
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
                self.assertEqual(item.native_question, list_records.NativeQuestionItem(
                    list_records.QuestionItemKind.FROM_NATE, f"submission/question/{saved.request_id}"))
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
        saved = self.staged_legacy_question(request)
        review_actions.ensure_submission_list_item(saved.address)
        row, = the_list.records(keeper.id, include_closed=True)
        reservation = review_submissions.list_filing_reservation(saved)
        destination = list_destination.ListDestination(keeper.id, row.number)
        before = reservation.read_bytes()
        alias = staff.StaffId("000-list-alias")
        alias_folder = list_records.folder(alias)
        alias_folder.parent.mkdir(parents=True)
        alias_folder.symlink_to(list_records.folder(keeper.id), target_is_directory=True)
        entry, = list_page.records(include_closed=True)
        self.assertEqual(entry.keeper, alias)
        file_source = answer_sources.file_source

        def readback(plan: answer_sources.FilingPlan, members: staff.StaffSnapshot,
                     reload: answer_sources.ReloadExchanges) -> list_destination.ListDestination | answer_sources.NoExchangeFiling:
            filed = file_source(plan, members, reload)
            self.assertIsInstance(filed, list_destination.ListDestination)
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

    def test_studio_rechecks_a_skipped_question_route_before_the_first_claim(self) -> None:
        self.check_studio_question_route_recovery(save_fallback=True)

    def test_studio_keeps_a_claimed_review_only_question_after_the_keeper_returns(self) -> None:
        case = self.review_fixture()
        keeper = fixture_member("producer", name="recovering-keeper")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        owner = fixture_member("producer", name="layout-owner")
        _ = legacy_producer_fixture(keeper.id, "claude:sonnet:high")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        reservation = review_submissions.list_filing_reservation(saved)
        marker = reservation.with_name("first-message.json")
        pending = marker.read_bytes()
        with new_item_notice_log(self.root, keeper.id) as log, redirect_stderr(StringIO()):
            review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
            self.assertFalse(marker.exists())
            self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.NoListFiling)
            _ = legacy_producer_fixture(keeper.id, "")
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
            send.assert_called_once_with(f"staff:{producer.id}", change_page.SENDER, ANY)
            self.assertNotIn("the_list.py update", cast(str, send.call_args.args[2]))
            send.reset_mock()
            restarted = change_page.DeliveryStatus(case.root)
            change_page.recover_pending(restarted)
            review_actions.recover_submission_deliveries(restarted, review_page.PAGE_PATH)
            send.assert_called_once_with(f"staff:{assignee.id}", change_page.SENDER, ANY)
            message = cast(str, send.call_args.args[2])
            self.assertEqual(message.count("the_list.py update"), 1)
            row, = the_list.records(morty.id)
            saved_id = cast(dict[str, str], json.loads(filed.body))["id"]
            assert isinstance(row.report, list_records.ListReport)
            list_reply = review_submissions.list_reply(str(row.report.submission_scope))
            assert list_reply is not None and list_reply.guide
            self.assertTrue(message.endswith("Nate's words:\n" + request.words + "\n\n" + list_reply.guide + "\n"
                                             + the_list.question_answer_command(morty.id, row.id, saved_id)), message)
            self.assertEqual(message.count(list_reply.guide), 1)
            send.reset_mock()
            change_page.recover_pending(change_page.DeliveryStatus(case.root))
            send.assert_not_called()

    def test_the_timer_gets_a_first_message_only_after_a_failed_claim(self) -> None:
        case = self.review_fixture()
        producer = fixture_member("producer", name="dwight")
        keeper = self.map_list_recipient(producer.id)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\npage.review.owner={producer.id}\n")
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=3600\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        prepare = review_actions.prepare_submission_deliveries
        for page in ("review", "list"):
            for fails in (False, True):
                with self.subTest(page=page, fails=fails):
                    status = change_page.DeliveryStatus(case.root)
                    kept: list[Path] = []
                    before: list[int] = []
                    ended = threading.Event()

                    def claim(saved: review_submissions.SavedSubmission, words: str, current: change_page.DeliveryStatus, *,
                              evidence_page: str, members: staff.StaffSnapshot | staff.ReadStaffAuthority,
                              claims: ExitStack | None = None, seen: list[int] = before, failed: bool = fails,
                              markers: list[Path] = kept, done: threading.Event = ended) -> review_actions.SubmissionDeliveries:
                        seen.append(len(markers))
                        done.set()
                        if failed:
                            raise OSError("The claim failed.")
                        return prepare(saved, words, current, evidence_page=evidence_page, members=members, claims=claims)

                    request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, producer.id),
                                      page=page, request_id="r6-" + uuid4().hex, words=f"Check the {page} message {fails}.")
                    with (patch.object(self.server, "review_cache", cache), patch.object(self.server, "delivery_status", status),
                          patch.object(status, "keep_first_message", kept.append),
                          patch.object(review_actions, "prepare_submission_deliveries", claim),
                          capture_sender("send_message"), redirect_stderr(StringIO())):
                        reply = self.new_item_http(self.new_item_body(request))
                        self.assertEqual(reply.status, 202 if fails and page == "review" else 200, reply.body)
                        self.assertTrue(ended.wait(TEST_HANG_GUARD_SECS))
                        self.finish_new_item_posts()
                        self.assertEqual(before, [0])
                        self.assertEqual(len(kept), int(fails))

    def test_list_draft_retries_after_failed_delivery_setup(self) -> None:
        _ = self.enterContext(legacy_question_store())
        from scripts.review_links.test_review_submissions import PNG

        image = base64.b64decode(PNG)

        def sent_message(delivery: change_page.MessageDelivery, status: change_page.DeliveryStatus) -> str:
            assert isinstance(delivery.page, change_page.ReviewMessagePage)
            reply = delivery.page.saved.get("scoped_reply")
            assert reply is not None
            prefix, separator, command = delivery.message.rpartition("\n")
            self.assertEqual(command, change_page.reply_command(reply["key"]))
            exchange = review_submissions.current_reply_details(reply["key"]).reply_exchange
            self.assertEqual(change_page.scoped_reply_exchange(reply), exchange)
            self.assertNotIn(exchange, delivery.message)
            record = status.path(delivery.page, delivery.row).read_text(encoding="utf-8")
            self.assertFalse(any(name in record for name in ("token_sha256", *reply_proofs.SUBMISSION_FIELDS)))
            return change_page.scoped_reply_message(reply["key"], prefix + separator).text

        def capture_body(request: new_item_dialog.NewItemRequest, *, stage_legacy: bool = False) -> tuple[str, bytes]:
            capture_key = self.server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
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
                with self.isolated_tidy():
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
                    other_doc = case.fixture.production_copy("other")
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
                        self.assertEqual(self.failed_new_item(body).status, 503)
                        failed_body = body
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
                                self.lose_reply(active, status, fields)
                            else:
                                respond(active, status, fields)

                        with (patch.object(handler, "json_response", lose_response),
                              self.assertRaises(RemoteDisconnected)):
                            _ = self.new_item_http(later_body, finished=True)
                        self.assertTrue(delivered_id)
                        delivery, = deliveries
                        send.assert_called_once_with(
                            f"staff:{later_owner.id}", change_page.SENDER,
                            sent_message(delivery, case.status),
                            key=change_page.review_delivery_key(delivery.page.review_list, delivery.row, delivery.attempt),
                            recipient_key=later_owner.id)
                        self.assertEqual(register.call_count, 2)
                        if scenario == "transfer-two-reopen":
                            sources += (later_owner,)

                    target = owner
                    transfer_at_lock = None
                    if scenario.startswith("transfer"):
                        parent_doc = case.fixture.production_copy("successor")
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
                        binding = index / f"binding-owner-{later_owner.id}"
                        marker = binding.rename(index / f"page-list-{later_owner.id}")
                        other_body = self.new_item_body(replace(request, recipient_id=later_owner.id))

                        def check_retry() -> None:
                            refused = self.failed_new_item(other_body)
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
                        self.assertIn(self.repeat_new_item(other_body).status, (200, 409))
                        self.assertIn(self.repeat_new_item(failed_body).status, (200, 409))
                        self.assertEqual(update_registration.question_records_for_owner(later_owner.id, strict=True),
                                         [other_record])
                        self.assertEqual(len(update_registration.question_records_for_owner(target.id, strict=True)), 1)
                        self.assertEqual(send.call_count, 2)
                        continue
                    sent_to = later_owner if later_owner is not None else target
                    delivery, = deliveries
                    send.assert_called_once_with(
                        f"staff:{sent_to.id}", change_page.SENDER, sent_message(delivery, case.status),
                        key=change_page.review_delivery_key(delivery.page.review_list, delivery.row, delivery.attempt),
                        recipient_key=sent_to.id)
                    captures = 2 if later_owner is not None or scenario == "config-reopen" else 1
                    self.assertEqual(register.call_count, captures + len(original_images))

                    # The first save is still open. Its repeat adds no second copy of an item.
                    repeated_first = self.repeat_new_item(failed_body)
                    self.assertIn(repeated_first.status, (200, 409), repeated_first.body)
                    self.assertEqual(update_registration.question_records_for_owner(target.id, strict=True), records)
                    if scenario == "config-reopen":
                        # It went to the first owner, so it is its own item.
                        kept, = update_registration.question_records_for_owner(owner.id, strict=True)
                        self.assertEqual(kept.item["text"], original.item["text"])
                    # A save for another first owner is another item, so it has its own message.
                    self.assertEqual(send.call_count, 2 if scenario in ("config-reopen", "transfer-two-reopen") else 1)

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
            _ = cache.create_submission(request)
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

    def test_long_legacy_list_title_still_recovers_the_filing(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        keeper = self.map_list_recipient(owner.id)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        _ = write_config_fixture(conf.path("the_list"), "max_chars.title=201\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        title = "Find the cause ".ljust(201, "x")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id),
                          page="list", request_id="r2-" + uuid4().hex, words=title)
        migrated = replace(request, request_id="r6-" + request.request_id[3:])

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as send):
            first = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(first.status, 200, first.body)
            saved = cast(dict[str, object], json.loads(first.body))
            row, = the_list.records(keeper.id)
            _ = the_list.save_title(keeper.id, row.id, uuid4().hex, row.title, title)
            _ = write_config_fixture(conf.path("the_list"), "max_chars.title=200\n")
            for attempt, expected_status in ((request, 200), (migrated, 409)):
                with self.subTest(draft=attempt.request_id):
                    retry = self.new_item_http(self.new_item_body(attempt), finished=True)
                    self.assertEqual(retry.status, expected_status, retry.body)
                    fields = cast(dict[str, object], json.loads(retry.body))
                    self.assertEqual({key: fields[key] for key in ("id", "key", "list_number")},
                                     {key: saved[key] for key in ("id", "key", "list_number")})
                    if expected_status == 409:
                        self.assertEqual(fields["code"], "already_filed")
        send.assert_called_once()
        self.assertEqual([record.id for record in investigation.records(owner.id)], [saved["id"]])
        current, = the_list.records(keeper.id)
        self.assertEqual((current.number, current.title), (saved["list_number"], title))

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
        assert isinstance(row.report, list_records.ListReport)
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
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\npage.list.owner={owner.id}\n")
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
        self.assert_no_saved_submission_page(investigation.review_record_path(other.id, chosen_record.id))
        owner_record, = investigation.records(owner.id)
        self.assertEqual(owner_record.id, owner_item["id"])
        assert isinstance(owner_record.submission, new_item_dialog.ReviewSubmission)
        self.assert_no_saved_submission_page(investigation.review_record_path(owner.id, owner_record.id))

    def test_f019_page_owner_send_reuses_standard_item_for_same_recipient(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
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
        self.assert_no_saved_submission_page(investigation.review_record_path(owner.id, item.id))

    def test_f023_remote_owner_replies_to_question_in_sender_store(self) -> None:
        self.check_reply_from_another_machine(new_item_dialog.SubmissionKind.QUESTION)

    def test_f026_remote_owner_replies_to_bug_in_sender_store(self) -> None:
        self.check_reply_from_another_machine(new_item_dialog.SubmissionKind.BUG)

    def test_f026_remote_owner_replies_to_feedback_in_sender_store(self) -> None:
        self.check_reply_from_another_machine(new_item_dialog.SubmissionKind.INVESTIGATION)

    def test_f024_question_retry_after_lost_response_reuses_one_sender_record(self) -> None:
        case = self.review_fixture()
        _ = self.enterContext(patch.object(change_page, "send_to_staff"))
        # A New item with no List item has the full key command.
        _ = self.enterContext(patch.object(review_submissions, "list_reply", return_value=None))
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

        def lose_response(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object], *,
                          hold: send_hold.HoldHeader | None = None) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200 and not lost:
                lost.append(str(fields["key"]))
                self.lose_reply(active, status, fields)
                return
            respond(active, status, fields, hold=hold)
            if active.path == review_page.NEW_ITEM_PATH and status == 200:
                order.append("receipt")

        with (patch.object(self.server, "review_cache", cache), patch.object(self.server, "delivery_status", case.status),
              patch.object(review_submissions, "local_machine", return_value="mac"),
              patch.object(record_store, "local_machine", return_value="mac"),
              patch.object(handler, "json_response", lose_response),
              patch.object(change_page, "deliver_with_outcome", side_effect=record_delivery)):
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
            # A machine can still have the key of an old version. The server never sends that file.
            _ = (self.root / reply_tokens.KEY_NAME).write_bytes(b"fixture key")
            self.assertEqual(self.request("/" + reply_tokens.KEY_NAME).status, 404)
            outbound = change_page.outbound_review_message(first)
            check_receipt(self.new_item_http(body, finished=True))
            self.assertEqual([delivery.attempt for delivery in actual_deliveries], [first.attempt])

            deliver_result = real_delivery
            transport_error = "Transport refused."
            with (patch.object(change_page, "send_to_staff",
                               side_effect=change_page.FinalSendFailure(transport_error)) as send,
                  patch.object(case.status, "record_result_locked", side_effect=OSError("Cannot save delivery result."))):
                check_receipt(self.new_item_http(body, finished=True))
                send.assert_called_once()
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
            self.assertEqual(order, ["receipt", owner.id, showrunner])
            key = change_page.review_delivery_key(first.page.review_list, first.row, first.attempt)
            self.assertEqual(send.call_args_list[:-1], [call(owner.id, change_page.SENDER, outbound.text, key=key)])
            alert = cast(str, send.call_args.args[2])
            self.assertIn(f"Recipient: {owner.id}", alert)
            self.assertIn("Tries: 1", alert)
            self.assertIn(f"Last error: {transport_error}", alert)

            actual_deliveries.clear()
            with patch.object(change_page, "send_to_staff") as send:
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
            assert isinstance(first.page, change_page.ReviewMessagePage)
            command = first.page.saved.get("scoped_reply")
            assert command is not None
            self.assertTrue(review_submissions.answer(command["key"], "The owner replied.", owner.id))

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
            self.assertEqual(list(self.outside.parent.rglob(reply_tokens.KEY_NAME)), [self.root / reply_tokens.KEY_NAME])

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
            # Each send reads the staff one time. With no active List producer the question has its full key command,
            # so its delivery does not read the staff.
            self.assertEqual(staff_call.call_args_list, [call(["show", "--snapshot", "--gzip"])] * 2)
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
            self.assertIs(original.reply_proof, reply_tokens.MISSING_REPLY_PROOF)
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
            self.assertIs(details.reply_proof, reply_tokens.MISSING_REPLY_PROOF)
            self.assertNotEqual(original.reply_exchange, details.reply_exchange)
            delivery = cast(change_page.MessageDelivery, deliver.call_args.args[0])
            self.assertNotIn(details.reply_exchange, delivery.message)
            text = change_page.outbound_review_message(delivery).text
            self.assertNotIn(details.reply_exchange, text)
            self.assertIn(f" answer-question --item submission/question/{owner.id}/", text)
            self.assertTrue(text.endswith(" --machine mac --text '<your answer>'"), text)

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
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        place = "/console/review.html?show=all#owner=builds"
        url = f"http://127.0.0.1:{self.port}{place}"
        render_url = f"http://127.0.0.1:{self.port}/console/capture-render/?token=fixture-render-token"
        image = base64.b64decode(PNG)
        report_folder = case.root / "page-states"
        with (patch.object(self.server, "root", case.root), patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), patch.object(change_page, "send_to_staff") as send,
              patch.object(review_submissions, "this_machine", return_value="natedev"),
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(secrets, "token_urlsafe", return_value="fixture-render-token"),
              patch.object(serve, "page_screenshot", return_value=image) as capture,
              redirect_stderr(StringIO()) as log):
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
                    with self.subTest("The report delivery opens its List item in the console"):
                        message = cast(str, send.call_args.args[2])
                        self.assertIn("Evidence on the List", message)
                        target = urlsplit(next(line for line in message.splitlines() if line.startswith("http://")))
                        self.assertEqual(target.path, "/console/")
                        query = parse_qs(target.query)
                        self.assertEqual(query["page"], ["studio"])
                        studio_place = urlsplit(query["at.studio"][0])
                        self.assertEqual(studio_place.path, studio_page.PAGE_PATH)
                        self.assertEqual(parse_qs(studio_place.fragment),
                                         parse_qs(urlsplit(saved["list_url"]).fragment))
                    item = cache.get().records[saved["key"]]
                    origin = review_items.submission_origin(item)
                    assert isinstance(origin, new_item_dialog.ReviewSubmission)
                    self.assertEqual(origin.evidence, data)
                    path = report_folder / (origin.request_id + ".json")
                    record = cast(dict[str, object], json.loads(path.read_text()))
                    self.assertIsNotNone(datetime.fromisoformat(str(record["filed_at"])).utcoffset())
                    self.assertEqual(record, {
                        "request_id": origin.request_id, "item_key": item.key, "filed_at": record["filed_at"],
                        "machine": "natedev", "url": url,
                        **({"viewport": asdict(viewport)} if checked else {}),
                        "render_seconds": 2.4, "notices": ["Could not load brain."],
                        "script_errors": [asdict(error) for error in state.script_errors],
                        "page_data": {"title": "Review", "rows": [["Item", "State"], ["Console", "Open"]]},
                        "screenshot": review_submissions.PAGE_SCREENSHOT.id if checked else None,
                        "words": f"{request.words}\n\n{new_item_dialog.MOCKUP_FIRST}",
                    })
                    before = path.stat()
                    retry = {**fields, "page_state": asdict(replace(state, render_seconds=3.5))}
                    again = self.new_item_http(json.dumps(retry).encode(), finished=True)
                    self.assertEqual(again.status, 200, again.body)
                    self.assertEqual(json.loads(again.body)["key"], saved["key"])
                    self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))
                    self.assertEqual(json.loads(path.read_text()), record)
                    self.assert_no_saved_submission_page(review_items.source_path(item))
                    self.assertEqual(log.getvalue().splitlines().count(
                        f"review-links New item Send {origin.request_id} from review"), 1)
                    self.assertEqual(self.request("/page-states/" + path.name).status, 404)
                    self.assertEqual(capture.call_count, int(checked))
            capture.assert_called_once_with(
                "/test/firefox", render_url,
                live_capture(new_item_dialog.PageCaptureRequest(place, 1280, 800, True)))
        self.assertEqual(len(list(report_folder.glob("*.json"))), 2)
        self.assertEqual(len(investigation.records(owner.id)), 2)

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
                body = gzip.decompress(reply.body)
                self.assertIn(f'<meta name="builds-page-version" content="{version}">'.encode(),
                              body)
                self.assertTrue(body.endswith(page_frame.STUDIO_DETAIL_END.encode()))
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

    def test_only_the_published_aws_path_matches_the_console_page(self) -> None:
        output = self.root / "AWS reports"
        output.mkdir()
        leaf = aws_page.PAGE_NAME
        _ = (output / leaf).write_text("<h1>AWS</h1>", encoding="utf-8")
        _ = write_config_fixture(conf.path("aws_page"), f"output_folder={output}\n")
        self.assertEqual(serve.published_console_page(self.root, f"/AWS reports/{leaf}"), "aws")
        self.assertEqual(serve.capture_page_key(self.root, f"/AWS%20reports/{leaf}"), "aws")
        self.assertEqual(self.request(f"/AWS%20reports/{leaf}").body,
                         page_frame.complete_detail(b"<h1>AWS</h1>"))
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
        image = base64.b64decode(PNG)
        rendered: list[tuple[HttpReply, HttpReply]] = []
        log = StringIO()
        render_path = "/console/capture-render/"
        render_target = f"{render_path}?token=fixture-render-token"

        def render(_firefox: str, render_url: str, _capture: new_item_dialog.LivePageCapture) -> bytes:
            address = urlsplit(render_url)
            rendered.append((self.request(address.path + "?" + address.query), self.request(address.path)))
            return image

        with (redirect_stderr(log), patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(secrets, "token_urlsafe", return_value="fixture-render-token"),
              patch.object(serve, "page_screenshot", side_effect=render) as capture,
              patch.object(change_page, "send_to_staff") as deliver):
            self.assertEqual(self.request(place).status, 200)
            capture_key = self.start_page_capture(place, 1280, 800)
            self.assertEqual(self.page_capture_preview(capture_key).body, image)
            fields = {**asdict(request), "token": self.server.new_item_token,
                      "capture_key": capture_key}
            response = self.new_item_http(json.dumps(fields).encode(), finished=True)
        self.assertEqual(response.status, 200, response.body)
        deliver.assert_called_once()
        capture.assert_called_once_with(
            "/test/firefox", f"http://127.0.0.1:{self.port}{render_target}",
            live_capture(new_item_dialog.PageCaptureRequest(place, 1280, 800, True)))
        (authorized, logged), = rendered
        self.assertEqual(authorized.status, 200)
        self.assertIn(f"const source={json.dumps(url)}".encode(), authorized.body)
        self.assertIn(f'"GET {render_path} HTTP/1.1" 200', log.getvalue())
        self.assertNotIn("fixture-render-token", log.getvalue())
        self.assertEqual(logged.status, 404)
        self.assertEqual(self.request(render_target).status, 404)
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
        limit = 256
        configuration = conf.path("review_links")
        self.addCleanup(configuration.write_bytes, configuration.read_bytes())
        _ = write_config_fixture(configuration, f"new_item.max_page_url_chars={limit}\n")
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
        self.assertEqual(record["page_data"], {"title": "Review", "rows": [["Item", "State"]]})
        self.assertNotIn(b"<h3>Page data</h3>", cache.get().body(result["key"]))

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

    def test_r2_bug_with_an_expired_or_failed_capture_keeps_the_saved_page_state(self) -> None:
        folder, cache, request = self.page_bug_fixture(screenshot=True)
        state = request.page_state
        assert state is not None and state.viewport is not None
        server = self.server
        failed = server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
        self.assertTrue(failed)
        self.assertIsNone(server.page_captures.complete(failed, new_item_dialog.NO_PAGE_SCREENSHOT))
        with patch.object(serve, "PAGE_CAPTURE_TTL_SECONDS", 0):
            expired = server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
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
                    item = cache.get().records[result["key"]]
                    details = review_items.submission_origin(item)
                    assert isinstance(details, new_item_dialog.ReviewSubmission)
                    self.assert_no_saved_submission_page(review_items.source_path(item))
                    self.assertEqual((details.page_state, details.evidence, details.images),
                                     (attempt.page_state, attempt.evidence, ()))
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
        render_url = f"http://127.0.0.1:{self.port}/console/capture-render/?token=fixture-render-token"
        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(secrets, "token_urlsafe", return_value="fixture-render-token"),
              patch.object(serve, "page_screenshot", return_value=image) as screenshot,
              patch.object(change_page, "send_to_staff") as deliver):
            ready = self.start_page_capture()
            self.assertEqual(self.page_capture_preview(ready).body, image)
            pending = server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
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
                screenshot.assert_called_with("/test/firefox", render_url, live_capture())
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

    def test_changed_draft_words_keep_the_bound_screenshot(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture(screenshot=True)
        draft = "r6-" + uuid4().hex
        key = draft + uuid4().hex
        image = base64.b64decode(PNG)
        captures = self.server.page_captures
        self.assertEqual(captures.reserve(key, serve.PageCapturePending(live_capture()), limit=FIXTURE_CAPTURE_LIMIT),
                         serve.CaptureReservation.STARTED)
        self.assertIsNone(captures.complete(key, new_item_dialog.PageScreenshot(
            image, new_item_dialog.PageViewport(876, 640, True))))
        headers = {send_hold.REQUEST_HEADER: send_hold.new_hold_id()}
        with patch.object(change_page, "send_to_staff"):
            for words in ("The menu overlaps.", "The header overlaps."):
                fields = {**asdict(request), "token": self.server.new_item_token, "request_id": draft,
                          "capture_key": key, "words": words}
                status, _, reply = self.held_http("POST", review_page.NEW_ITEM_PATH, json.dumps(fields).encode(),
                                                  headers=headers)
                self.assertEqual(status, 200, reply)
                attachment = self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
                    {"key": reply["key"], "id": review_submissions.PAGE_SCREENSHOT.id}))
                self.assertEqual(attachment, HttpReply(200, "image/png", image))
        self.assertEqual(len(cache.get().records), 2)
        self.assertCountEqual([record.question for record in investigation.records(request.recipient_id)],
                              [f"{words}\n\n{new_item_dialog.MOCKUP_FIRST}"
                               for words in ("The menu overlaps.", "The header overlaps.")])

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
            unbound = server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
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
        padding = b" " * (1024 * 1024)
        body = json.dumps(fields).encode() + padding
        studio_retry = json.dumps({**fields, "page": "studio"}).encode() + padding
        configuration = conf.path("review_links")
        self.addCleanup(configuration.write_bytes, configuration.read_bytes())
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
            total = conf.read("review_links").whole("new_item.max_total_image_bytes")
            _ = write_config_fixture(configuration, "new_item.max_total_image_bytes=1\n")
            retry = self.new_item_http(studio_retry, finished=True)
            self.assertEqual(retry.status, 200, retry.body)
            confirmed = cast(dict[str, str], json.loads(retry.body))
            self.assertEqual(confirmed["key"], lost["key"])
            fresh = replace(attempt, request_id="r6-" + uuid4().hex)
            fresh_body = json.dumps({**asdict(fresh), "token": token,
                                     "capture_key": fresh.request_id + uuid4().hex,
                                     "defer_capture": capture_fields(page_capture)}).encode() + padding
            refused = self.new_item_http(fresh_body, finished=True)
            self.assertEqual((refused.status, json.loads(refused.body)),
                             (400, {"error": "Invalid New item request size."}))
            _ = write_config_fixture(configuration, f"new_item.max_total_image_bytes={total}\n")
            original_limit = self.new_item_http(body, finished=True)
            self.assertEqual(original_limit.status, retry.status, original_limit.body)
            self.assertEqual(json.loads(original_limit.body)["key"], confirmed["key"])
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
            assert isinstance(row.report, list_records.ListReport)
            self.assertEqual(row.report.evidence_key, confirmed["key"])
            deliver.assert_called_once()

    def test_question_attachments_in_item_detail(self) -> None:
        from scripts.review_links import moved_saves
        from scripts.review_links.test_pasted_image import PNG as preview
        from scripts.review_links.test_review_submissions import EVIDENCE, PNG, identify_fixture_image

        _, cache, request = self.page_bug_fixture()
        keeper = self.map_list_recipient(request.recipient_id)
        server = self.server
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\npage.review.owner={request.recipient_id}\n")
        image = base64.b64decode(PNG)
        prefix = "There is no screenshot of the page that you sent this from."

        def detail(identity: str) -> str:
            answer = server.kept_item_detail(identity) or server.item_details.read(identity, time.monotonic())
            assert isinstance(answer, item_details.ItemDetail)
            return answer.body().decode()

        def version(identity: str) -> str:
            body = server.studio_cache.read("").body.decode()
            row = body.split(f'data-key="{identity}"', 1)[1]
            return row.split('data-list-card-version="', 1)[1].split('"', 1)[0]

        with (patch.object(change_page, "send_to_staff"),
              patch.object(review_submissions, "_identify_image", side_effect=identify_fixture_image),
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "page_screenshot", return_value=preview)):
            for case in ("none", "ready", "pasted", "late", "message", "damaged", "damaged time"):
                with self.subTest(case=case):
                    draft = replace(request, kind=new_item_dialog.SubmissionKind.QUESTION, request_id="r6-" + uuid4().hex,
                                    page_recipient=new_item_dialog.PageRecipient.PRODUCER,
                                    page_state=None, evidence=new_item_dialog.NoEvidence(),
                                    images=(new_item_dialog.PastedImage("image/png", PNG),) if case == "pasted" else ())
                    fields = {**asdict(draft), "token": server.new_item_token}
                    hold = send_hold.new_hold_id()
                    headers = {send_hold.REQUEST_HEADER: hold}
                    if case in ("late", "message"):
                        headers.update({send_hold.PICTURES_HEADER: "1", send_hold.PAGE_COPY_HEADER: draft.request_id + uuid4().hex})
                    elif case != "none":
                        key = self.start_page_capture()
                        self.assertEqual(self.page_capture_preview(key).body, preview)
                        fields["capture_key"] = key
                    status, _, reply = self.held_http("POST", review_page.NEW_ITEM_PATH, json.dumps(fields).encode(), headers=headers)
                    self.assertEqual(status, 200, reply)
                    if case != "ready":
                        _ = cache.get()
                    identity = f"{keeper.id}/L{reply['list_number']}"
                    if case in ("damaged", "damaged time"):
                        store = list_records.item_store(keeper.id)
                        item_id = f"L{reply['list_number']}"
                        header, body = store.read(item_id)
                        registration = header["question_registration"]
                        if case == "damaged time":
                            metadata = update_registration.read_question_metadata(item_id, registration)
                            submission = cast(dict[str, object], metadata.fields["review_submission"])
                            submission["evidence"] = new_item_dialog.evidence_fields(replace(EVIDENCE, captured_at="invalid"))
                            header["question_registration"] = json.dumps(metadata)
                        else:
                            header["question_registration"] = registration.replace("image.png", "bad.png")
                        store.write(item_id, header, body)
                        with redirect_stderr(StringIO()) as errors:
                            content = self.studio_detail(keeper.id, list_records.load(keeper.id, item_id)).body.decode()
                        self.assertIn(draft.words, content)
                        self.assertNotIn("<h3>Attachments</h3>", content)
                        self.assertEqual(errors.getvalue().count(f"{item_id}: Question attachments"), 1)
                        continue
                    if case == "none":
                        self.assertNotIn("<h3>Attachments</h3>", detail(identity))
                        continue
                    if case == "late":
                        path = f"/console/save-picture?hold={hold}&number=1&name=Screenshot.png"
                        options = {"Content-Type": "image/png"}
                        self.assertNotIn(prefix, detail(identity))
                        before = version(identity)
                        server.page_captures.missing_copy(headers[send_hold.PAGE_COPY_HEADER], str(reply["picture_submission"]))
                        with self.subTest(step="Studio version"):
                            self.assertNotEqual(before, version(identity))
                        with self.subTest(step="missing"):
                            missing = detail(identity).partition("<h3>Attachments</h3>")[2].partition("</section>")[0]
                            self.assertIn(prefix + " Your browser did not send a copy of the page.", missing)
                        status, _, result = self.held_http("POST", path, image, headers=options)
                        self.assertEqual((status, result["result"]), (200, "stored"))
                        # Publish the current List stamp with the earlier Review copy.
                        snapshot = cache.retained()
                        question = snapshot.records[str(reply["key"])]
                        source = review_items.source_path(question)
                        refreshed = review_page.refresh_list_handoffs(
                            snapshot, {source: record_store.file_stamp(source)}, review_root=cache.root)
                        _ = cache.publish_item(refreshed, question.key, question, refreshed.members)
                    if case == "message":
                        picture = review_submissions.save_picture_bytes("image/png", image)
                        target = new_item_dialog.read_submission_key(str(reply["picture_submission"]))
                        _ = moved_saves.save_message(server.delivery_status, str(reply["key"]),
                                                     "screenshot/" + target.request_id, "Screenshot", str(picture))
                    content = detail(identity)
                    self.assertNotIn(prefix, content)
                    attachments = content.partition("<h3>Attachments</h3>")[2].partition("</section>")[0]
                    sources = attachments.split('src="')[1:]
                    self.assertEqual(len(sources), 2 if case == "pasted" else 1)
                    self.assertEqual(content.count("<img "), len(sources))
                    expected = [preview] if case == "ready" else [image]
                    if case == "pasted":
                        expected.append(preview)
                    pictures = [self.request(html.unescape(tag.partition('"')[0])) for tag in sources]
                    self.assertCountEqual(pictures, [HttpReply(200, "image/png", data) for data in expected])

    def test_page_screenshot_failure_in_item_detail(self) -> None:
        from scripts.review_links.test_review_submissions import PNG, identify_fixture_image

        _, cache, request = self.page_bug_fixture(screenshot=True)
        keeper = self.map_list_recipient(request.recipient_id)
        server = self.server
        prefix = "There is no screenshot of the page that you sent this from."
        workers: list[Callable[[], None]] = []

        _ = write_config_fixture(conf.path("machines"))
        machine = machines.this_machine()

        def timeout(command: Sequence[str], **options: object) -> None:
            limit = options["timeout"]
            assert isinstance(limit, (int, float))
            raise subprocess.TimeoutExpired(command, limit)

        def versions() -> dict[str, str]:
            body = server.studio_cache.read("").body.decode()
            return {row.split('data-key="', 1)[1].split('"', 1)[0]:
                    row.split('data-list-card-version="', 1)[1].split('"', 1)[0]
                    for row in body.split('<tbody data-list-item')[1:]}

        bind = server.page_captures.bind

        def fail_before_bind(key: str, draft: str, target: new_item_dialog.ScopedSubmissionKey
                             ) -> new_item_dialog.SubmissionScreenshot | serve.UnavailableBoundCapture:
            with patch.object(serve, "page_screenshot", side_effect=OSError("Firefox failed")):
                server.capture_queued_page(key, "/test/firefox", f"http://127.0.0.1:{self.port}/", live_capture())
            return bind(key, draft, target)

        def hold_capture(name: str, operation: Callable[[], None]) -> bool:
            self.assertEqual(name, "Page capture")
            workers.append(operation)
            return True

        def detail(identity: str) -> str:
            answer = server.item_details.read(identity, time.monotonic())
            assert isinstance(answer, item_details.ItemDetail)
            return answer.body().decode()

        with (patch.object(change_page, "send_to_staff"),
              patch.object(server, "start_capture_worker", side_effect=hold_capture),
              patch.object(capture_profile, "remove_left_profiles")):
            for failure, reason in (
                    ("off", ""), ("before Send", ""), ("retry succeeds", ""),
                    ("retry fails", f"Firefox on {machine} stopped with an error."),
                    ("no copy", "Your browser did not send a copy of the page."),
                    ("before bind", f"Firefox on {machine} stopped with an error."),
                    ("timeout", f"{machine} did not finish it in 7 seconds."),
                    ("error", f"Firefox on {machine} stopped with an error."),
                    ("queue", "Too many screenshots waited before it."),
                    ("missing", f"The screenshot program did not start on {machine}."),
                    ("no PNG", f"Firefox on {machine} gave no usable screenshot."),
                    ("full", "Too many screenshots were open at that time.")):
                with self.subTest(failure=failure), patch.object(
                        shutil, "which", return_value=None, side_effect=None if failure == "missing" else fake_firefox):
                    state = request.page_state
                    assert state is not None
                    attempt = replace(request, request_id="r6-" + uuid4().hex,
                                      page_state=replace(state, include_screenshot=failure != "off"))
                    key = attempt.request_id + uuid4().hex
                    fields = {**asdict(attempt), "token": server.new_item_token}
                    if failure == "full":
                        for number in range(FIXTURE_CAPTURE_LIMIT):
                            self.assertTrue(server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT), number)
                    if failure != "off":
                        fields.update(capture_key=key, defer_capture=None if failure == "no copy" else capture_fields())
                    if failure in ("before Send", "retry succeeds", "retry fails"):
                        _ = server.page_captures.reserve(key, serve.PageCapturePending(live_capture()), limit=1)
                        with patch.object(serve, "page_screenshot", side_effect=OSError("Firefox failed")):
                            server.capture_queued_page(key, "/test/firefox", f"http://127.0.0.1:{self.port}/", live_capture())
                        if failure == "before Send":
                            fields["defer_capture"] = asdict(FIXTURE_CAPTURE)
                    if failure == "before bind":
                        _ = server.page_captures.reserve(key, serve.PageCapturePending(live_capture()), limit=1)
                        fields["defer_capture"] = asdict(FIXTURE_CAPTURE)
                    with (patch.object(server.page_captures, "bind", side_effect=fail_before_bind)
                          if failure == "before bind" else nullcontext()):
                        response = self.new_item_http(json.dumps(fields).encode(), finished=True)
                    self.assertEqual(response.status, 200, response.body)
                    saved = cast(dict[str, str], json.loads(response.body))
                    _ = cache.get()
                    row = next(item for item in the_list.records(keeper.id)
                               if isinstance(item.report, list_records.ListReport) and item.report.evidence_key == saved["key"])
                    identity = list_page.ListRecord(keeper.id, row).key
                    if workers:
                        self.assertNotIn(prefix, detail(identity))
                        self.assertIsNotNone(server.kept_item_detail(identity))
                        before = versions() if failure == "timeout" else {}
                        run = workers.pop()
                        if failure == "retry succeeds":
                            with (patch.object(serve, "page_screenshot", return_value=base64.b64decode(PNG)),
                                  patch.object(review_submissions, "_identify_image", side_effect=identify_fixture_image)):
                                run()
                        elif failure == "queue":
                            with patch.object(server.capture_slot, "acquire", return_value=False):
                                run()
                        else:
                            errors = {"timeout": timeout, "retry fails": OSError("Firefox failed"),
                                      "error": subprocess.CalledProcessError(1, "firefox")}
                            with (patch.object(serve, "run_process_group", side_effect=errors.get(failure)),
                                  patch.object(serve, "PAGE_CAPTURE_FIREFOX_SECONDS", 7) if failure == "timeout" else nullcontext()):
                                run()
                        if failure == "timeout":
                            with self.subTest(check="Studio versions"):
                                after = versions()
                                self.assertNotEqual(before.pop(identity), after.pop(identity))
                                self.assertTrue(before)
                                self.assertEqual(before, after)
                    kept = server.kept_item_detail(identity)
                    content = kept.body().decode() if kept else detail(identity)
                    if failure == "retry succeeds":
                        attachment = self.request(review_page.ATTACHMENT_PATH + "?" + urlencode(
                            {"key": saved["key"], "id": review_submissions.PAGE_SCREENSHOT.id}))
                        self.assertEqual(attachment, HttpReply(200, "image/png", base64.b64decode(PNG)))
                    if not reason:
                        self.assertNotIn(prefix, content)
                        continue
                    line = f'<p class="description-empty">{prefix} {reason}</p>'
                    attachments = content.partition("<h3>Attachments</h3>")[2].partition("</section>")[0]
                    self.assertEqual(attachments, line)
                    if failure == "error":
                        query = urlencode({"item-state": row.id, "keeper": keeper.id})
                        reply = self.request(list_page.PAGE_PATH + "?" + query)
                        self.assertEqual(reply.status, 200, reply.body)
                        action = cast(dict[str, str], json.loads(reply.body))
                        self.assertIn(line, action["detail_html"])
                    if failure == "timeout":
                        with patch.object(server, "page_captures", serve.PageCaptures(self.root / serve.PAGE_CAPTURE_FOLDER)):
                            server.recover_page_captures()
                            self.assertIn(line, detail(identity))

    def test_missing_page_copy_in_picture_batch(self) -> None:
        from scripts.review_links import receipt_alert
        from scripts.review_links.test_review_submissions import PNG, identify_fixture_image

        _, cache, request = self.page_bug_fixture()
        _ = write_config_fixture(conf.path("review_links"), "save.receipt_alert_minutes=60\n")
        keeper = self.map_list_recipient(request.recipient_id)
        server = self.server
        folder = self.root / serve.PAGE_CAPTURE_FOLDER
        _ = write_config_fixture(conf.path("machines"))
        prefix = "There is no screenshot of the page that you sent this from."
        line = f"{prefix} Your browser did not send a copy of the page."
        firefox = f"{prefix} Firefox on {machines.this_machine()} stopped with an error."

        def detail(identity: str) -> str:
            answer = server.kept_item_detail(identity) or server.item_details.read(identity, time.monotonic())
            assert isinstance(answer, item_details.ItemDetail)
            return answer.body().decode()

        def check_alerts(stopped: bool = False) -> None:
            receipt_alert.check_saves(server.send_holds, stopped=stopped)

        def post_copy(key: str, *, failed: bool = False, retry: bool = False) -> None:
            body = {"token": server.new_item_token, "page_capture": capture_fields(), "capture_key": key}
            with (patch.object(shutil, "which", side_effect=fake_firefox),
                  patch.object(serve, "page_screenshot", return_value=base64.b64decode(PNG),
                               side_effect=OSError("Firefox failed") if failed else None)):
                payload = json.dumps(body).encode()
                if retry:
                    with patch.object(server.send_holds, "_write", side_effect=OSError("disk full")):
                        self.assertEqual(self.new_item_http(payload).status, 503)
                self.assertEqual(self.new_item_http(payload).status, 202)
                self.assertEqual(self.page_capture_preview(key).status, 404 if failed else 200)

        def overlap_picture(key: str, path: str, data: bytes) -> None:
            holds = server.send_holds
            record = holds.record_page_copy
            receipt = holds.picture_receipt_turn
            reached = threading.Event()
            responses: list[tuple[int, str, dict[str, object]]] = []

            def picture() -> None:
                try:
                    responses.append(self.held_http("POST", path, data, headers={"Content-Type": "image/png"}))
                finally:
                    reached.set()

            @contextmanager
            def at_receipt(hold: str, batch: send_hold.PictureBatch) -> Generator[send_hold.PictureBatch]:
                # If the copy owns the turn, the receipt cannot finish until the copy continues.
                if getattr(holds, "page_copy_turn", threading.Lock()).locked():
                    reached.set()
                with receipt(hold, batch) as current:
                    yield current
                reached.set()

            def after_read(copy_key: str) -> tuple[str, ...]:
                submissions = record(copy_key)
                _ = worker.submit(picture)
                self.assertTrue(reached.wait(TEST_HANG_GUARD_SECS))
                return submissions

            with (patch.object(holds, "picture_receipt_turn", at_receipt),
                  patch.object(holds, "record_page_copy", after_read), ThreadPoolExecutor(1) as worker):
                if data:
                    body = {"token": server.new_item_token, "page_capture": capture_fields(), "capture_key": key}
                    with patch.object(shutil, "which", side_effect=fake_firefox):
                        self.assertEqual(self.new_item_http(json.dumps(body).encode()).status, 202)
                else:
                    post_copy(key)
            (status, _, result), = responses
            self.assertEqual((status, result["result"]), (200, "stored" if data else "unreadable"))

        with (patch.object(change_page, "send_to_staff"),
              patch.object(review_submissions, "_identify_image", side_effect=identify_fixture_image)):
            for case in ("empty", "image failed", "retry", "expired", "prior reason", "interrupted", "stop", "late",
                         "during capture", "overlap", "retry at reserve", "queue", "resume"):
                with self.subTest(case=case):
                    hold = send_hold.new_hold_id()
                    draft = replace(request, request_id="r6-" + uuid4().hex)
                    headers = {send_hold.REQUEST_HEADER: hold, send_hold.PICTURES_HEADER: "1",
                               "X-Save-Page-Copy": draft.request_id + uuid4().hex}
                    status, _, reply = self.held_http("POST", review_page.NEW_ITEM_PATH, self.new_item_body(draft), headers=headers)
                    self.assertEqual(status, 200, reply)
                    _ = cache.get()
                    row = next(item for item in the_list.records(keeper.id)
                               if isinstance(item.report, list_records.ListReport) and item.report.evidence_key == reply["key"])
                    identity = list_page.ListRecord(keeper.id, row).key
                    self.assertNotIn(line, detail(identity))
                    path = f"/console/save-picture?hold={hold}&number=1&name=Screenshot.png"
                    options = {"Content-Type": "image/png"}
                    key = headers["X-Save-Page-Copy"]
                    if case in ("during capture", "overlap", "retry at reserve", "queue", "resume"):
                        target = new_item_dialog.read_submission_key(str(reply["picture_submission"]))
                        captures = server.page_captures

                        def reserve_copy() -> serve.CaptureReservation:
                            return captures.reserve(key, serve.PageCapturePending(live_capture()),
                                                    limit=FIXTURE_CAPTURE_LIMIT, failure_items=(target,))

                        self.assertEqual(reserve_copy(), serve.CaptureReservation.STARTED)
                        error = item_details.UnavailableScreenshot(item_details.ScreenshotFailure.FIREFOX)
                        if case == "overlap":
                            overlap_picture(key, path, base64.b64decode(PNG))
                            _ = captures.complete(key, error)
                            for store in (captures, serve.PageCaptures(folder)):
                                with patch.object(server, "page_captures", store), self.subTest(restart=store is not captures):
                                    answer = server.item_detail_build(identity)
                                    assert isinstance(answer, item_details.ItemDetail)
                                    content = answer.body().decode()
                                    self.assertIn('alt="Attachment 1"', content)
                                    self.assertNotIn(prefix, content)
                            continue
                        if case == "during capture":
                            status, _, result = self.held_http("POST", path, base64.b64decode(PNG), headers=options)
                            self.assertEqual((status, result["result"]), (200, "stored"))
                            _ = captures.complete(key, error)
                            with patch.object(server, "page_captures", serve.PageCaptures(folder)):
                                content = detail(identity)
                                self.assertIn('alt="Attachment 1"', content)
                                self.assertNotIn(prefix, content)
                            continue
                        if case == "resume":
                            def run_worker(name: str, operation: Callable[[], None]) -> bool:
                                self.assertEqual(name, "Page capture")
                                operation()
                                return True

                            with (patch.object(server, "page_captures", serve.PageCaptures(folder)),
                                  patch.object(server, "start_capture_worker", side_effect=run_worker),
                                  patch.object(shutil, "which", side_effect=fake_firefox),
                                  patch.object(serve, "page_screenshot", side_effect=OSError("Firefox failed"))):
                                server.retry_page_attachments()
                                self.assertIn(firefox, detail(identity))
                            with patch.object(server, "page_captures", serve.PageCaptures(folder)):
                                self.assertIn(firefox, detail(identity))
                            continue
                        if case == "retry at reserve":
                            # The first worker fails just before the second request reserves the key.
                            _ = captures.complete(key, error)
                            self.assertIn(firefox, detail(identity))
                            _ = reserve_copy()
                            with self.subTest(step="retry pending"):
                                self.assertIn(firefox, detail(identity))
                        with (patch.object(time, "time", return_value=time.time() + serve.PAGE_CAPTURE_TTL_SECONDS)
                              if case == "queue" else nullcontext()):
                            with patch.object(server.capture_slot, "acquire", return_value=False):
                                server.capture_queued_page(key, "/test/firefox", "/", live_capture())
                        queue = f"{prefix} Too many screenshots waited before it."
                        self.assertIn(queue, detail(identity))
                        if case == "retry at reserve":
                            with patch.object(server, "page_captures", serve.PageCaptures(folder)):
                                restored = server.item_detail_build(identity)
                                assert isinstance(restored, item_details.ItemDetail)
                                content = restored.body().decode()
                                self.assertIn(queue, content)
                                self.assertNotIn(firefox, content)
                        continue
                    if case in ("image failed", "retry"):
                        post_copy(key, failed=True)
                        with self.subTest(step="closed page"):
                            self.assertIn(firefox, detail(identity))
                        if case == "retry":
                            post_copy(key)
                            with self.subTest(step="before picture"):
                                self.assertIn(firefox, detail(identity))
                            status, _, result = self.held_http("POST", path, base64.b64decode(PNG), headers=options)
                            self.assertEqual((status, result["result"]), (200, "stored"))
                            content = detail(identity)
                            self.assertNotIn(prefix, content)
                            self.assertEqual(content.count('alt="Attachment '), 1)
                            self.assertEqual(content.count("<img "), 1)
                            continue
                        post_copy(key, failed=True)
                    if case == "expired":
                        start = time.time()
                        with patch.object(time, "time", return_value=start) as clock:
                            post_copy(key, retry=True)
                            clock.return_value = start + 601
                            server.page_captures.expire()
                            self.assertEqual(self.page_capture_preview(key).status, 404)
                            clock.return_value = start + 3601
                            with (patch.object(server, "page_captures", serve.PageCaptures(folder)),
                                  patch.object(receipt_alert, "send_to_staff", return_value=change_page.DeliveryConfirmed())):
                                check_alerts()
                                self.assertNotIn(hold, server.send_holds.picture_waits())
                                self.assertNotIn(line, detail(identity))
                        continue
                    if case in ("late", "stop", "prior reason"):
                        if case == "prior reason":
                            target = new_item_dialog.read_submission_key(str(reply["picture_submission"]))
                            server.page_captures.unavailable(
                                draft.request_id + uuid4().hex, target, item_details.ScreenshotFailure.FULL)
                        alert = send_hold.StoredAlert(since=0, sent="prior")
                        _ = server.send_holds.update_picture_alert(hold, alert)
                        if case == "stop":
                            check_alerts(stopped=True)
                        check_alerts()
                        if case == "stop":
                            self.assertEqual(server.send_holds.pictures(hold).get("alert"), alert)
                        if case == "prior reason":
                            reason = "Too many screenshots were open at that time."
                            with self.subTest(step="alert"):
                                self.assertIn(reason, detail(identity))
                            post_copy(key)
                            self.assertIn(reason, detail(identity))
                            continue
                        self.assertNotIn(hold, server.send_holds.picture_waits())
                    else:
                        if case in ("empty", "interrupted"):
                            options["X-No-Page-Copy"] = "1"
                        if case == "interrupted":
                            with patch.object(server.send_holds, "record_picture", side_effect=OSError("disk full")):
                                self.assertEqual(self.held_http("POST", path, b"", headers=options)[0], 503)
                            with patch.object(server, "page_captures", serve.PageCaptures(folder)):
                                self.assertIn(line, detail(identity))
                                self.assertEqual(self.held_http("POST", path, b"", headers=options)[0], 200)
                        else:
                            self.assertEqual(self.held_http("POST", path, b"", headers=options)[0], 200)
                    expected = firefox if case == "image failed" else line
                    if case == "image failed":
                        self.assertNotIn(line, detail(identity))
                    self.assertIn(expected, detail(identity))
                    with patch.object(server, "page_captures", serve.PageCaptures(folder)):
                        restored = server.item_detail_build(identity)
                        assert isinstance(restored, item_details.ItemDetail)
                        self.assertIn(expected, restored.body().decode())
                        if case == "late":
                            status, _, result = self.held_http("POST", path, base64.b64decode(PNG), headers=options)
                            self.assertEqual((status, result["result"]), (200, "stored"))
                            self.assertNotIn(line, detail(identity))
                    if case == "late":
                        with patch.object(server, "page_captures", serve.PageCaptures(folder)):
                            restored = server.item_detail_build(identity)
                            assert isinstance(restored, item_details.ItemDetail)
                            content = restored.body().decode()
                            self.assertNotIn(line, content)
                            self.assertIn('alt="Attachment 1"', content)

            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\nsave.receipt_alert_minutes=60\n")
            for method, order in (("alert", (0, 1)), ("alert", (1, 0)), ("empty", (0, 1)), ("empty", (1, 0)),
                                  ("null", (0, 1)), ("Firefox", (0, 1)), ("partial retry", (0, 1)),
                                  ("overlap", (0, 1))):
                with self.subTest(method=method, order=order):
                    state = request.page_state
                    assert state is not None
                    draft = replace(request, request_id="r6-" + uuid4().hex,
                                    page_state=replace(state, include_screenshot=method == "null"))
                    key = draft.request_id + uuid4().hex
                    headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: send_hold.new_hold_id()}
                    if method != "null":
                        headers.update({send_hold.PICTURES_HEADER: "1", send_hold.PAGE_COPY_HEADER: key})
                    holds: list[str] = []
                    identities: list[str] = []
                    for words in ("First layout.", "Second layout."):
                        body = self.new_item_body(replace(draft, words=words))
                        if method == "null":
                            fields = cast(dict[str, object], json.loads(body))
                            body = json.dumps({**fields, "capture_key": key, "defer_capture": None}).encode()
                        status, _, reply = self.held_http("POST", review_page.NEW_ITEM_PATH, body, headers=headers)
                        self.assertEqual(status, 202, reply)
                        hold = str(reply["hold"])
                        holds.append(hold)
                        endpoint = f"{send_hold.HOLD_PATH}/{hold}"
                        self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
                        status, _, reply = self.held_result(endpoint)
                        self.assertEqual(status, 200, reply)
                        _ = cache.get()
                        row = next(item for item in the_list.records(keeper.id)
                                   if isinstance(item.report, list_records.ListReport) and item.report.evidence_key == reply["key"])
                        identities.append(list_page.ListRecord(keeper.id, row).key)
                    self.assertNotEqual(identities[0], identities[1])
                    paths = [f"/console/save-picture?hold={hold}&number=1&name=Screenshot.png" for hold in holds]
                    for index in order:
                        if method == "alert":
                            _ = server.send_holds.update_picture_alert(holds[index], send_hold.StoredAlert(since=0, sent="prior"))
                            check_alerts()
                        elif method == "empty":
                            options = {"Content-Type": "image/png", "X-No-Page-Copy": "1"}
                            self.assertEqual(self.held_http("POST", paths[index], b"", headers=options)[0], 200)
                    if method in ("Firefox", "partial retry", "overlap"):
                        post_copy(key, failed=True)
                    expected = firefox if method in ("Firefox", "partial retry", "overlap") else line
                    for identity in identities:
                        with self.subTest(item=identity):
                            self.assertIn(expected, detail(identity))
                    check_alerts(stopped=True)
                    with patch.object(server, "page_captures", serve.PageCaptures(folder)):
                        server.page_captures.expire()
                        for identity in identities:
                            restored = server.item_detail_build(identity)
                            assert isinstance(restored, item_details.ItemDetail)
                            with self.subTest(restart=identity):
                                self.assertIn(expected, restored.body().decode())
                        if method == "null":
                            continue
                        if method in ("partial retry", "overlap"):
                            if method == "overlap":
                                overlap_picture(key, paths[0], b"")
                            else:
                                self.assertEqual(self.held_http("POST", paths[0], b"", headers={"Content-Type": "image/png"})[0], 200)
                                post_copy(key)
                            status, _, result = self.held_http("POST", paths[1], base64.b64decode(PNG),
                                                              headers={"Content-Type": "image/png"})
                            self.assertEqual((status, result["result"]), (200, "stored"))
                            with self.subTest(step="retry"):
                                self.assertIn(firefox, detail(identities[0]))
                                self.assertNotIn(prefix, detail(identities[1]))
                            with patch.object(server, "page_captures", serve.PageCaptures(folder)):
                                for index, identity in enumerate(identities):
                                    restored = server.item_detail_build(identity)
                                    assert isinstance(restored, item_details.ItemDetail)
                                    self.assertEqual(firefox in restored.body().decode(), index == 0)
                            continue
                        if method in ("alert", "Firefox"):
                            status, _, result = self.held_http("POST", paths[order[0]], base64.b64decode(PNG),
                                                              headers={"Content-Type": "image/png"})
                            self.assertEqual((status, result["result"]), (200, "stored"))
                            self.assertNotIn(expected, detail(identities[order[0]]))
                            self.assertIn(expected, detail(identities[order[1]]))
                        post_copy(key)
                        if method == "Firefox":
                            status, _, result = self.held_http("POST", paths[order[1]], base64.b64decode(PNG),
                                                              headers={"Content-Type": "image/png"})
                            self.assertEqual((status, result["result"]), (200, "stored"))
                        for identity in identities:
                            self.assertNotIn(expected, detail(identity))
                        server.page_captures.discard(key)

    def test_deferred_capture_failure_keeps_the_item_and_page_data(self) -> None:
        document_limit = 4096
        _, cache, request = self.page_bug_fixture()
        keeper = self.map_list_recipient(request.recipient_id)
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        configuration = conf.path("review_links")
        self.addCleanup(configuration.write_bytes, configuration.read_bytes())
        _ = write_config_fixture(configuration,
                                 f"new_item.max_capture_document_bytes={document_limit}\npage_capture.max_active=1\n")
        self.assertTrue(self.server.page_captures.start(live_capture(FIXTURE_CAPTURE), limit=1))
        keys: set[str] = set()
        with (patch.object(change_page, "send_to_staff") as deliver,
              patch.object(shutil, "which", side_effect=fake_firefox),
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
                                                          "x" * (document_limit + 1))),
                        ("full", capture_fields(replace(FIXTURE_CAPTURE, place=path)))):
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
                        capture_request = (replace(FIXTURE_CAPTURE, place=path) if failure == "full"
                                           else new_item_dialog.UnavailableCapture.UNAVAILABLE)
                        self.assertEqual(details.capture_intent, new_item_dialog.DeferredCaptureIntent(
                            key, attempt.request_id, capture_request))
                        self.assertEqual(self.page_capture_preview(key).status, 404)
                        retry = self.new_item_http(body, finished=True)
                        self.assertEqual(retry.status, 200, retry.body)
                        confirmed = cast(dict[str, str], json.loads(retry.body))
                        self.assertEqual((confirmed["id"], confirmed["key"]), (saved["id"], saved["key"]))
            launch.assert_not_called()
            self.assertEqual(deliver.call_count, 14)
            self.assertEqual(the_list.records(request.recipient_id), [])
            rows = the_list.records(keeper.id)
            self.assertEqual(len(rows), 14)
            self.assertEqual({row.owner for row in rows}, {request.recipient_id})
            self.assertEqual({row.report.evidence_key for row in rows
                              if isinstance(row.report, list_records.ListReport)}, keys)

    def test_restart_recovers_a_staged_snapshot_before_the_receipt_exists(self) -> None:
        from scripts.review_links.test_review_submissions import PNG, identify_fixture_image

        folder, cache, request = self.page_bug_fixture()
        server = self.server
        attempt = replace(request, request_id="r6-" + uuid4().hex,
                          images=(new_item_dialog.PastedImage("image/png", PNG),))
        key = attempt.request_id + uuid4().hex
        body = json.dumps({**asdict(attempt), "token": server.new_item_token, "capture_key": key,
                           "defer_capture": capture_fields()}).encode()
        image = base64.b64decode(PNG)
        configuration = conf.path("review_links")
        self.addCleanup(configuration.write_bytes, configuration.read_bytes())
        with (patch.object(change_page, "send_to_staff") as deliver,
              patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(server, "launch_page_capture") as launch,
              patch.object(review_submissions, "_identify_image", side_effect=identify_fixture_image),
              patch.object(serve, "page_screenshot", return_value=image)):
            with patch.object(server, "process_committed_capture"):
                response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            saved_key = cast(dict[str, str], json.loads(response.body))["key"]
            details = review_items.submission_origin(cache.get().records[saved_key])
            assert isinstance(details, new_item_dialog.ReviewSubmission)
            self.assertEqual(len(details.images), 1)
            receipt = review_submissions.image_folder(details).parent / "receipt.json"
            _ = receipt.rename(receipt.with_name("pending.json"))
            store = self.root / serve.PAGE_CAPTURE_FOLDER
            self.assertEqual(details.capture_intent, new_item_dialog.DeferredCaptureIntent(key, attempt.request_id, FIXTURE_CAPTURE))
            self.assertEqual((store / key).read_bytes().partition(b"\n")[2], FIXTURE_DOCUMENT.encode())
            _ = write_config_fixture(configuration,
                "# whole: 1..4\nnew_item.max_images=1\n# whole: 1..5242880\nnew_item.max_image_bytes=1\n")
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
            empty_store = self.root / "empty-capture-store"
            self.assertFalse(empty_store.exists())
            with (patch.object(server, "page_captures", serve.PageCaptures(empty_store)),
                  patch.object(server, "launch_bound_attachment")):
                server.recover_page_captures()
                screenshot = new_item_dialog.PageScreenshot(image, new_item_dialog.PageViewport(876, 640, True))
                self.assertEqual(server.page_captures.bound_work(), ((key, screenshot, target),))
            report, = folder.glob("*.json")
            self.assertEqual(json.loads(report.read_text())["screenshot"], review_submissions.PAGE_SCREENSHOT.id)
            self.assertEqual(len(investigation.records(request.recipient_id)), 1)
            fresh = self.new_item_http(self.new_item_body(replace(attempt, request_id="r6-" + uuid4().hex)),
                                       finished=True)
            self.assertEqual(fresh.status, 400, fresh.body)
            deliver.assert_called_once()

    def test_two_saved_images_open_after_the_intake_count_drops(self) -> None:
        from scripts.review_links.test_review_submissions import PNG, identify_fixture_image

        _, cache, request = self.page_bug_fixture()
        keeper = fixture_member("producer", name="morty")
        configuration = conf.path("review_links")
        original = configuration.read_bytes()
        self.addCleanup(configuration.write_bytes, original)
        for filed in (False, True):
            with (self.subTest(filed=filed),
                  self.without_review_page(),
                  patch.object(change_page, "send_to_staff") as deliver,
                  patch.object(review_submissions, "_identify_image", side_effect=identify_fixture_image)):
                _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id if filed else 'missing'}\n")
                _ = configuration.write_bytes(original)
                attempt = replace(request, request_id="r2-" + uuid4().hex,
                                  images=(new_item_dialog.PastedImage("image/png", PNG),) * 2)
                if not filed:
                    # Recreate a bug saved before New item required a List destination.
                    _ = review_submissions.submit(attempt)
                reply = self.new_item_http(self.new_item_body(attempt), finished=True)
                self.assertEqual(reply.status, 200, reply.body)
                receipt = cast(dict[str, str], json.loads(reply.body))
                key = receipt["key"]
                _ = write_config_fixture(configuration, "# whole: 1..4\nnew_item.max_images=1\n")
                reopened_cache = review_page.ReviewSnapshotCache(cache.root, start_worker=False)
                self.addCleanup(reopened_cache.close)
                with patch.object(self.server, "review_cache", reopened_cache):
                    record = reopened_cache.get().records[key]
                    saved = review_items.submission_origin(record)
                    assert isinstance(saved, new_item_dialog.ReviewSubmission)
                    self.assertEqual(len(saved.images), 2)
                    detail = b""
                    item_key = ""
                    if filed:
                        item, = the_list.records(keeper.id)
                        item_key = f"{keeper.id}/{item.id}"
                        receipt_url = urlsplit(receipt["list_url"])
                        self.assertEqual(receipt_url.path, studio_page.PAGE_PATH)
                        self.assertEqual(parse_qs(receipt_url.fragment), {"item": [item_key]})
                        self.assertIn(item.title.encode(), self.request(receipt_url.path).body)
                        detail = self.studio_detail(keeper.id, item).body
                    else:
                        self.assertNotIn("list_url", receipt)
                        self.assertEqual(the_list.records(keeper.id), [])
                    for image in saved.images:
                        fields = {"key": key, "id": image.id}
                        query = "?" + urlencode(fields)
                        paths = (review_page.ATTACHMENT_PATH + query, "/console/attachment" + query)
                        if filed:
                            scoped = "/console/review/attachment?" + urlencode({
                                **fields, "list-copy": review_page.list_review_copy(record)})
                            self.assertIn(html.escape(scoped, quote=True).encode(), detail)
                            paths += (scoped,)
                        for path in paths:
                            with self.subTest(path=path):
                                attachment = self.request(path)
                                self.assertEqual(attachment, HttpReply(200, "image/png", base64.b64decode(PNG)))
                    fresh = self.new_item_http(self.new_item_body(replace(attempt, request_id="r2-" + uuid4().hex)),
                                               finished=True)
                    self.assertEqual(fresh.status, 400, fresh.body)
                    deliver.assert_called_once()
                    if item_key:
                        with self.subTest("Open the Studio receipt after reload"):
                            if not shutil.which("google-chrome"):
                                self.skipTest("Chrome is required to follow the receipt.")
                            self.assert_studio_receipt_opens_item(shared_chrome(self), receipt["list_url"], item_key)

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
        settings = conf.read("review_links")
        per_image = settings.whole("new_item.max_image_bytes")
        total = settings.whole("new_item.max_total_image_bytes")
        images = tuple(new_item_dialog.PastedImage("image/png", base64.b64encode(byte * size).decode())
                       for byte, size in ((b"A", per_image), (b"B", per_image), (b"C", total - 2 * per_image)))
        request = replace(request, images=images, evidence=data, page_state=state,
                          words="Preserve the image budget\n" + "😀" * 20_000)
        payload = self.new_item_body(request)
        former_limit = total * 4 // 3 + 256 * 1024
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
        self.assertNotIn(b"<summary>Page details</summary>", body)
        self.assertNotIn(b"<h3>Page data</h3>", body)
        self.assertIn(b'data-image-zoom href=', body)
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
            capture_key = server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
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
        assert isinstance(row.report, list_records.ListReport)
        self.assertEqual((row.report.kind, row.report.evidence_key), (list_records.ReportKind.INVESTIGATION, key))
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
        stored: list[bytes] = []
        first_image = base64.b64decode(PNG)
        second_image = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a4WQAAAAASUVORK5CYII=")

        def send(image: bytes, *, fails: bool = False) -> HttpReply:
            key = server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
            viewport = new_item_dialog.PageViewport(876, 640, True)
            _ = server.page_captures.complete(key, new_item_dialog.PageScreenshot(image, viewport))
            fields = {**asdict(request), "token": server.new_item_token, "capture_key": key}
            body = json.dumps(fields).encode()
            if not fails:
                return self.new_item_http(body, finished=True)
            stored.append(body)
            return self.failed_new_item(body)

        with (patch.object(server, "review_cache", cache),
              patch.object(server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff") as deliver):
            with patch.object(investigation, "write_record", side_effect=OSError("The native write stopped.")):
                first = send(first_image, fails=True)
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
                repeated = self.repeat_new_item(stored[0])
                self.assertEqual((repeated.status, json.loads(repeated.body)["key"]), (200, fields["key"]))
            deliver.assert_called_once()
        self.assertEqual(len(investigation.records(owner.id)), 1)
        self.assertEqual(the_list.records(owner.id), [])
        row, = the_list.records(keeper.id)
        self.assertEqual(row.owner, owner.id)
        assert isinstance(row.report, list_records.ListReport)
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
        self.assertEqual(len(investigation.records(request.recipient_id)), 1)

    def test_edited_send_resumes_publication_of_the_first_bug(self) -> None:
        folder, cache, request = self.page_bug_fixture()
        request = replace(request, request_id="r6-" + uuid4().hex)
        with patch.object(change_page, "send_to_staff") as send:
            with patch.object(cache, "publish_item", side_effect=OSError("Publication interrupted.")):
                failed = self.failed_new_item(self.new_item_body(request))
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
            repeated = self.repeat_new_item(self.new_item_body(request))
            self.assertEqual((repeated.status, json.loads(repeated.body)["id"]), (200, first.id))
            send.assert_called_once()
            self.assertEqual(investigation.records(request.recipient_id), [first])
            report, = folder.glob("*.json")
            self.assertEqual(json.loads(report.read_text())["words"], f"{request.words}\n\n{new_item_dialog.MOCKUP_FIRST}")
            resent = replace(edited, request_id="r6-" + uuid4().hex)
            confirmed = self.new_item_http(self.new_item_body(resent), finished=True)
            self.assertEqual(confirmed.status, 200)
        self.assertEqual(send.call_count, 2)

    def test_native_new_item_retries_the_saved_notice_after_delivery_failure(self) -> None:
        _folder, _cache, request = self.page_bug_fixture()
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
        first_delivery = next(call for call in send.call_args_list if call.kwargs.get("purpose") != "alert")
        retry.assert_called_once_with(*first_delivery.args, **first_delivery.kwargs)

    def test_new_item_releases_the_claim_when_screenshot_save_fails(self) -> None:
        _, _, request = self.page_bug_fixture(screenshot=True)
        server = self.server
        status = server.delivery_status
        key = server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
        body = json.dumps({**asdict(request), "token": server.new_item_token, "capture_key": key}).encode()

        def fail_save(*_args: object, **_kwargs: object) -> None:
            self.assertEqual(len(status.request_attempts), 1)
            raise OSError("The screenshot save failed.")

        with (patch.object(server, "resume_page_capture"), patch.object(server, "finish_bug_evidence"),
              patch.object(change_page, "send_to_staff") as send):
            with patch.object(server.page_captures, "file", side_effect=fail_save) as save:
                failed = self.failed_new_item(body)
            self.assertEqual(failed.status, 503, failed.body)
            save.assert_called_once()
            self.assertEqual(status.request_attempts, {})
            send.assert_not_called()
            retry = self.repeat_new_item(body)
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
                failed = self.failed_new_item(body)
            self.assertEqual(failed.status, 503, failed.body)
            self.assertEqual(status.request_attempts, {})
            send.assert_not_called()
            first, = investigation.records(request.recipient_id)
            retry = self.repeat_new_item(body)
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
                    key = maker.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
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
                            retry = self.failed_new_item(json.dumps(fields).encode())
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
                    if damage == "unreadable claimed record":
                        repeated = self.repeat_new_item(json.dumps(fields).encode())
                        self.assertEqual((repeated.status, json.loads(repeated.body)["id"]), (200, saved["id"]))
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

    @unittest.skipUnless(shutil.which("firefox") and shutil.which("magick"), "Firefox and ImageMagick are required.")
    def test_page_capture_renders_the_snapshot_at_the_browser_size(self) -> None:
        compressed_limit = 4096
        _ = write_config_fixture(conf.path("review_links"), f"new_item.max_capture_bytes={compressed_limit}\n")
        document = """<!doctype html><html data-capture-scroll="0 400">
        <meta http-equiv="refresh" content="0; url=/console/review.html">
        <style>body{margin:0;background:red}dialog::backdrop{background:transparent}</style>
        <body onload="document.body.style.background='red'">
        <script>document.documentElement.removeAttribute('data-capture-scroll')</script>
        <div style="height:400px"></div><div style="height:1000px;background:blue"></div>
        <dialog open data-capture-modal="0" style="width:80px;height:60px;background:lime">Loaded window</dialog>
        </body></html>"""
        document += "<!--" + ("x" * compressed_limit) + "-->"
        self.server.verified_tailscale_address = "127.0.0.1"
        key = self.start_page_capture(document=document)
        image = self.page_capture_preview(key)
        self.assertEqual((image.status, image.content_type), (200, "image/png"))
        self.assertEqual(image.body[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual((int.from_bytes(image.body[16:20]), int.from_bytes(image.body[20:24])), (876, 640))
        pixels = subprocess.run(
            ["magick", "-", "-format", "%[hex:p{10,10}] %[hex:p{407,310}]", "info:"],
            input=image.body, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(pixels.stdout.split(), [b"0000FFFF", b"00FF00FF"])

    def test_page_capture_refuses_a_document_over_the_decompressed_limit(self) -> None:
        document_limit = 4096
        _ = write_config_fixture(conf.path("review_links"), f"new_item.max_capture_document_bytes={document_limit}\n")
        self.server.verified_tailscale_address = "127.0.0.1"
        document = "x" * (document_limit + 1)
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

        stalls: list[str] = []

        def capture_in_active_browser(command: Sequence[str], *, timeout: float,
                                      pass_fds: Sequence[int]) -> subprocess.CompletedProcess[str]:
            # Chrome keeps the page active in screenshot mode. Firefox does not.
            profile = command[command.index("--profile") + 1]
            size = command[command.index("--window-size") + 1]
            output = command[command.index("--screenshot") + 1]
            started = time.monotonic()
            try:
                # Chrome aborts when TMPDIR is too long for its singleton socket, as on the Linux guest.
                with browser_socket_environment() as environment:
                    result = run_process_group(
                        ["google-chrome", "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                         "--no-first-run", f"--user-data-dir={profile}", f"--window-size={size}",
                         f"--screenshot={output}", command[-1]],
                        timeout=timeout, env=environment, pass_fds=pass_fds,
                    )
            except subprocess.TimeoutExpired:
                stalls.append(browser_stall_text("Chrome --screenshot did not finish", "--screenshot",
                                                 time.monotonic() - started, f"Chrome alive at the {timeout:g} s limit"))
                raise
            if result.returncode != 0:
                stalls.append(browser_stall_text("Chrome --screenshot failed", "--screenshot",
                                                 time.monotonic() - started, f"Chrome exited {result.returncode}"))
            return result

        self.server.verified_tailscale_address = "127.0.0.1"
        with (patch.object(shutil, "which", side_effect=fake_firefox),
              patch.object(serve, "run_process_group", side_effect=capture_in_active_browser)):
            key = self.start_page_capture(document=document)
            image = self.page_capture_preview(key)
        self.assertEqual((image.status, image.content_type), (200, "image/png"), "; ".join(stalls))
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
                    if kind is new_item_dialog.SubmissionKind.QUESTION:
                        with self.subTest("The Question delivery opens its saved Studio card"):
                            message = cast(str, send.call_args.args[2])
                            heading, separator, evidence = message.partition("\n\nEvidence in Studio\n")
                            self.assertTrue(heading and separator)
                            target = urlsplit(evidence.splitlines()[0])
                            self.assertEqual(target.path, "/console/")
                            self.assertEqual(parse_qs(target.query), {
                                "page": ["studio"],
                                "at.studio": ["/console/studio/card?" + urlencode({"body": key})],
                            })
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
        capture_key = server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
        fields = {**asdict(request), "token": original_token, "capture_key": capture_key}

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
        with self.isolated_tidy():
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

    def test_restart_uses_the_original_token_after_native_cleanup_fails(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        _, cache, request = self.page_bug_fixture(screenshot=True)
        request = replace(request, request_id="r6-" + uuid4().hex)
        server = self.server
        capture_key = server.page_captures.start(live_capture(), limit=FIXTURE_CAPTURE_LIMIT)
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
            failed = self.failed_new_item(body)
            self.assertEqual(failed.status, 503, failed.body)
            self.assertEqual(investigation.records(request.recipient_id), [])
            self.assertEqual(list(folder.glob("*.json")), [])
            deliver.assert_not_called()
            self.assertEqual(self.page_capture_preview(capture_key), preview)
            response = self.repeat_new_item(body)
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
                failed = self.failed_new_item(json.dumps(fields).encode())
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
            repeated = self.repeat_new_item(json.dumps(fields).encode())
            self.assertEqual((repeated.status, json.loads(repeated.body)["key"]), (200, key), repeated.body)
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
            body = json.dumps(fields).encode()
            send = worker.submit(self.failed_new_item, body)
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
        with patch.object(change_page, "send_to_staff") as deliver:
            repeated = self.repeat_new_item(body)
            self.assertEqual(repeated.status, 200, repeated.body)
            saved, = investigation.records(request.recipient_id)
            self.assertEqual(saved.question.partition("\n\n")[0], request.words)
            deliver.assert_called_once()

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
            origin = new_item_dialog.ReviewSubmission(request.request_id, "", request.evidence, ())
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
                    self.assert_no_saved_submission_page(review_items.source_path(item))
                    send.assert_called_once_with(f"staff:{morty.id}", change_page.SENDER, ANY)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Scheduled browser test.")
    def test_browser_saves_a_scheduled_new_item(self) -> None:
        _ = self.review_fixture(changes=1)
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        keeper = self.configure_list_keeper()
        producer = fixture_member("producer", name="dwight")
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n# whole: 1..\nmax_tags=3\n")
        self.server.verified_tailscale_address = self.server.bound_address
        browser = shared_chrome(self)
        sent = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))
        session = browser.session
        proof = os.environ.get("LIST_SCHEDULE_PROOF")

        def width(pixels: int) -> None:
            _ = browser.command("Emulation.setDeviceMetricsOverride",
                                {"width": pixels, "height": 900, "deviceScaleFactor": 1, "mobile": False}, session)

        def evaluate(expression: str) -> None:
            result = browser.command("Runtime.evaluate", {"awaitPromise": True, "userGesture": True,
                                     "returnByValue": True, "expression": expression}, session)
            self.assertNotIn("exceptionDetails", result, result)

        def picture(name: str) -> None:
            if proof:
                evaluate("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))")
                result = cast(dict[str, str], browser.command("Page.captureScreenshot", {"format": "png"}, session))
                _ = (Path(proof) / (name + ".png")).write_bytes(base64.b64decode(result["data"]))

        width(1440)
        _ = browser.command("Emulation.setEmulatedMedia", {"features": [
            {"name": "prefers-color-scheme", "value": "dark"}]}, session)
        with (patch.dict(os.environ, USER_ZONE="Asia/Bangkok"),
              patch.object(the_list, "now", return_value=datetime(2026, 12, 22, 8, tzinfo=timezone.utc)),
              patch.object(unrouted_alert, "message_outcome", return_value=(sent, "")),
              capture_sender("send_message")):
            browser.navigate(f"http://127.0.0.1:{self.port}/console/?page=images")
            evaluate(r"""
(async () => {
 const until = async (test, message) => {
  for (const end = performance.now() + __GUARD_MS__; performance.now() < end;) {
   const value = test();
   if (value) return value;
   await new Promise(resolve => requestAnimationFrame(resolve));
  }
  throw new Error(message);
 };
 const frame = name => document.querySelector('iframe[data-console-page="' + name + '"]');
 const images = await until(() => {
  const doc = frame('images')?.contentDocument;
  return doc?.readyState === 'complete' && doc.location.href !== 'about:blank' && doc;
 }, 'The console did not load the Images page.');
 const nav = document.querySelector('[data-page="studio"]');
 nav.click();
 const dialog = await until(() => {
  const doc = frame('studio')?.contentDocument;
  return doc?.defaultView?.reviewNewItem && doc.querySelector('#review-new-item');
 }, 'The console did not load the Studio dialog.');
 const studio = dialog.ownerDocument.querySelector('[data-owner-new]');
 studio.click();
 const recipients = dialog.querySelector('[data-recipients]');
 const producer = () => [...recipients.querySelectorAll('input')].find(input => input.value === __PRODUCER__);
 if (!producer()) await new Promise(resolve => {
  const observer = new MutationObserver(() => {
   if (producer()) { observer.disconnect(); resolve(); }
  });
  observer.observe(recipients, {childList:true});
 });
 producer().click();
 dialog.ownerDocument.defaultView.Date.now=()=>Date.parse('2026-12-22T08:00:00Z');
 dialog.querySelector('[name="kind"][value="scheduled"]').click();
 const words = dialog.querySelector('[name="words"]');
 const send = dialog.querySelector('[type="submit"]');
 function submit(text) {
  words.value = text;
  words.dispatchEvent(new InputEvent('input', {bubbles:true}));
  if (send.disabled) throw new Error('The dialog disabled Scheduled Send.');
  send.click();
  if (dialog.open) throw new Error('Send did not close the dialog.');
 }
 const find = selector => dialog.querySelector(selector);
 const date = find('[data-schedule-date]'), time = find('[data-later-time]'), repeat = find('[data-repeat]');
 const check = (ok,message) => {if (!ok) throw new Error(message);};
 const choose = value => {repeat.value=value;repeat.dispatchEvent(new Event('change'));};
 const day = n => {date.click();find('[data-date="2026-12-'+n+'"]').click();};
 check(date.textContent==='Dec 23, 2026' && time.value==='09:00' && find('[data-schedule-zone]').textContent==='GMT+07',
       'The first start must use tomorrow morning in the server zone.');
 check([time,repeat].every(control=>getComputedStyle(control).fontSize===getComputedStyle(date).fontSize),
       'The New item date, time and repeat controls use the same font size.');
 words.value='Check the disk space of the build machine and tell me the result.';
 words.dispatchEvent(new InputEvent('input',{bubbles:true}));
 day(22);
 check(send.disabled && find('[data-schedule-status]').textContent==='Select a time in the future.',
       'The form must refuse a past time.');
 day(24);
 time.value='1';time.dispatchEvent(new InputEvent('input',{bubbles:true}));
 check(send.disabled && find('[data-schedule-status]').textContent==='Type a 24-hour time, for example 09:00.',
       'An incomplete time must say which time to type.');
 time.value='09:00';time.dispatchEvent(new InputEvent('input',{bubbles:true}));
 check(!send.disabled,'The new start must enable Send.');
 const done=async()=>{
  const editor=find('[data-custom-repeat]');
  const closed=new Promise(resolve=>editor.addEventListener('close',resolve,{once:true}));
  editor.querySelector('[data-done]').click();
  await closed;
 };
 const savedRule=()=>JSON.parse(sessionStorage.getItem('console.new-item.edit.page:studio')).schedule.repeat;
 window.scheduleProof={find,check,choose,day,date,time,repeat,send,done,dialog,until,submit,frame,images,savedRule};
})();
""".replace("__PRODUCER__", json.dumps(producer.id)).replace("__GUARD_MS__", str(TEST_HANG_GUARD_SECS * 1000)))
            picture("scheduled")
            width(390)
            evaluate("""{
 const {dialog,check,repeat}=scheduleProof;
 const box=repeat.getBoundingClientRect();
 check(box.left>=0 && box.right<=390 && dialog.scrollWidth<=dialog.clientWidth,'The controls must fit the phone.');
}""")
            picture("phone")
            width(1440)
            evaluate("scheduleProof.date.click()")
            picture("calendar")
            evaluate("""{
 const {find,check}=scheduleProof;
 const last=find('[data-date="2026-12-31"]');
 last.focus();
 last.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true,cancelable:true}));
 const calendar=find('[data-calendar]').getBoundingClientRect();
 check(find('[data-date="2027-01-01"]').matches(':focus') && calendar.top>=0 &&
       calendar.bottom<=last.ownerDocument.defaultView.innerHeight,'January must fit after ArrowRight.');
}""")
            picture("january")
            evaluate("""{
 const {find,time,check}=scheduleProof;
 find('[data-later-month-step="-1"]').click();
 check(find('[data-date="2026-12-21"]').disabled,'Earlier dates must stay disabled.');
 find('[data-date="2026-12-24"]').click();
 time.focus();time.click();
}""")
            picture("time")
            evaluate("""{
 const {find,time,check}=scheduleProof;
 find('[data-later-times] [aria-selected=true]').nextElementSibling.click();
 check(time.value==='09:15','Select the next time.');
 time.value='0900';time.dispatchEvent(new Event('input',{bubbles:true}));time.blur();
 check(time.value==='09:00','Use the typed time.');
}""")
            if proof:
                evaluate("scheduleProof.repeat.showPicker()")
                picture("repeat")
                for event in ("keyDown", "keyUp"):
                    _ = browser.command("Input.dispatchKeyEvent", {"type": event, "key": "Escape",
                                        "code": "Escape", "windowsVirtualKeyCode": 27}, session)
            evaluate("""{
 const {choose,day,repeat,check,find}=scheduleProof;
 for(const [key,label] of [['daily','Daily'],['weekly','Weekly on Friday'],
  ['monthly','Monthly on the last Friday'],['yearly','Annually on December 25'],
  ['weekdays','Every weekday (Monday to Friday)']]){
  choose(key);day(25);
  check(repeat.selectedOptions[0].textContent===label,'The date must give '+label);
  day(24);
 }
 choose('none');choose('custom');
 const every=find('[data-repeat-interval]');
 every.value='2';every.dispatchEvent(new Event('input',{bubbles:true}));
 find('[data-weekday=MO]').click();
 check(find('[data-repeat-end-date]').value==='2027-03-25' && find('[data-repeat-end-date]').disabled &&
  find('[data-repeat-count]').disabled,'An open series shows the end choices.');
}""")
            picture("weeks")
            evaluate("""(async()=>{
 const {choose,day,repeat,check,find,send,done}=scheduleProof;
 await done();
 check(scheduleProof.savedRule()==='FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH','Keep both weekdays in the draft.');
 check(repeat.selectedOptions[0].textContent==='Every 2 weeks on Monday and Thursday','Show the saved days.');
 day(25);check(send.disabled,'A custom rule must keep its days.');day(24);
 choose('custom');
 check(find('[data-repeat-interval]').value==='2' && find('[data-weekday=MO]').ariaPressed==='true','Restore Custom.');
 const unit=find('[data-repeat-frequency]');
 unit.value='MONTHLY';unit.dispatchEvent(new Event('change',{bubbles:true}));
})();""")
            picture("months")
            evaluate(r"""
(async()=>{
 const {dialog,find,done,choose,check,repeat,send,until,submit,frame,images}=scheduleProof;
 find('[data-custom-repeat] [value=count]').click();
 await done();
 check(scheduleProof.savedRule()==='FREQ=MONTHLY;INTERVAL=2;BYMONTHDAY=24;COUNT=13','Keep the day and the count.');
 check(repeat.selectedOptions[0].textContent==='Every 2 months on day 24 for 13 occurrences','Show the day and count.');
 choose('custom');
 find('[data-repeat-month-day]').value='weekday';
 find('[data-custom-repeat] [value=date][type=radio]').click();
 await done();
 check(scheduleProof.savedRule()==='FREQ=MONTHLY;INTERVAL=2;BYDAY=4TH;UNTIL=20270325T165959Z',
       'Keep the fourth Thursday and the end of the local day.');
 check(repeat.selectedOptions[0].textContent==='Every 2 months on the fourth Thursday until Mar 25, 2027',
       'Show the monthly day and end date.');
 choose('custom');
 find('[data-custom-repeat] [value=count]').click();
 find('[data-repeat-count]').value='731';
 await done();
 const instruction='Check the long series.';
 submit(instruction);
 // The dialog reads the user zone again before it enables Send.
 await until(()=>dialog.open && find('.new-item-error').textContent && !send.disabled,'The server did not explain the refusal.');
 check(find('.new-item-error').textContent.includes('The repeat exceeds the series limit of 730 runs.') &&
       find('[name=words]').value===instruction && scheduleProof.date.textContent==='Dec 24, 2026' &&
       scheduleProof.time.value==='09:00' &&
       repeat.selectedOptions[0].textContent==='Every 2 months on the fourth Thursday for 731 occurrences',
       'Restore the instruction and schedule after the server refuses the series.');
 choose('none');
 submit('Check the Scheduled item.');
 await until(() => document.querySelector('[data-send-undo] button'), 'The Undo button did not appear.');
 const toast = await until(() => document.querySelector('[data-report-receipt]'), 'The receipt did not appear.');
 if (dialog.open || toast.querySelector('button') || !toast.textContent.includes('List item 1.\nStarts: ') ||
     !toast.textContent.includes('\nDoes not repeat')) throw new Error(toast.textContent);
 if (toast.querySelector('a')) throw new Error('The Scheduled receipt must use plain text.');
 await until(() => frame('studio').contentDocument?.querySelector(
  '[data-list-item][data-key="' + CSS.escape(__ITEM__) + '"]'), 'Studio did not show the saved item.');
 if (frame('images').contentDocument !== images) throw new Error('The receipt loaded the other page again.');
})();
""".replace("__ITEM__", json.dumps(f"{keeper.id}/L1")))
            evaluate("""
(async()=>{
 const {frame,until,check}=scheduleProof;
 const studio=frame('studio');
 const reload=async()=>{
  const loaded=new Promise(resolve=>studio.addEventListener('load',resolve,{once:true}));
  studio.contentWindow.location.reload();
  await loaded;
  return until(()=>studio.contentDocument.querySelector('dialog[open] [data-schedule]:not([hidden])')
   ?.closest('dialog'),'The draft did not open.');
 };
 studio.contentDocument.querySelector('[data-owner-new]').click();
 const dialog=await until(()=>studio.contentDocument.querySelector('dialog[open] [data-kind=scheduled] input:enabled')
   ?.closest('dialog'),'The next draft did not open.');
 dialog.querySelector('[data-kind=scheduled] input').click();
 const type=(field,text)=>{field.value=text;field.dispatchEvent(new Event('input',{bubbles:true}));};
 type(dialog.querySelector('[name=words]'),'Keep the unfinished start.');
 dialog.querySelector('[data-schedule-date]').click();
 for(let i=0;i<2;i++) dialog.querySelector('[data-later-month-step="1"]').click();
 dialog.querySelector('[data-date="2027-02-15"]').click();
 const time=dialog.querySelector('[data-later-time]');
 type(time,'16:00');type(time,'1');
 const resumed=await reload();
 check(resumed.querySelector('[data-schedule-date]').textContent==='Feb 15, 2027' &&
       resumed.querySelector('[data-later-time]').value==='1' && resumed.querySelector('[type=submit]').disabled,
       'Reload must keep the date and incomplete time.');
 resumed.querySelector('[data-cancel]').click();
 const words='Check the old item. Start 2000-11-30T09:00Z.';
 sessionStorage.setItem('console.new-item.submitted',JSON.stringify({payload:{
  request_id:'s1-'+crypto.randomUUID().replaceAll('-',''),page:'studio',page_recipient:'producer',
  recipient_id:__PRODUCER__,kind:'scheduled',words}}));
 const refused=await reload();
 await until(()=>refused.querySelector('.new-item-error').textContent.includes('future'),'The old start needs a refusal.');
 check(refused.querySelector('[name=words]').value===words && !refused.querySelector('[data-schedule-date]').textContent &&
       !refused.querySelector('[data-later-time]').value && refused.querySelector('[type=submit]').disabled,
       'The old instruction needs a new date and time.');
})();
""".replace("__PRODUCER__", json.dumps(producer.id)))
            self.finish_new_item_posts()
        item, = the_list.records(keeper.id)
        self.assertEqual((item.id, item.title, item.producer), ("L1", "Check the Scheduled item.", producer.id))
        self.assertIsNotNone(item.schedule)
        draft = item.new_item_draft_id
        assert isinstance(draft, review_submissions.NewItemDraft)
        filed = self.new_item_http(query=f"?request_id={draft.id.value}", headers={"X-New-Item-Route": "producer"})
        self.assertEqual((filed.status, json.loads(filed.body)), (200, {"filed": True}))

    def test_scheduled_hold_checks_start_and_repeat_and_recovers_a_filed_draft(self) -> None:
        _ = self.review_fixture()
        keeper = self.configure_list_keeper()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        request = {"token": self.server.new_item_token, "kind": "scheduled", "page": "list",
                   "page_recipient": "producer", "recipient_id": keeper.id, "request_id": "s1-" + uuid4().hex}
        headers = {send_hold.HOLD_HEADER: "1"}
        stale = json.dumps({**request, "token": "expired", "words": "Check. Start 2099-01-01T12:00Z."}).encode()
        status, _, error = self.held_http("POST", review_page.NEW_ITEM_PATH, stale, headers=headers)
        self.assertEqual((status, error.get("code")), (403, "stale_token"))
        self.assertEqual(self.hold_states(), [])
        for words in ("Check. Start 2000-01-01T12:00Z.", "Check. Start 2099-01-01T12:00Z. Repeat hourly."):
            body = json.dumps({**request, "words": words}).encode()
            direct = self.new_item_http(body, finished=True)
            self.assertEqual(direct.status, 400, direct.body)
            for path in (review_page.NEW_ITEM_PATH, new_item_dialog.NEW_ITEM_PATH):
                status, _, fields = self.held_http("POST", path, body, headers=headers)
                self.assertEqual(status, 202, fields)
                endpoint = f"{send_hold.HOLD_PATH}/{fields['hold']}"
                saved = self.server.store_folder / send_hold.HOLD_FOLDER / f"{fields['hold']}.json"
                pending = cast(send_hold.PendingFile, json.loads(saved.read_bytes()))
                self.assertEqual(base64.b64decode(pending["body"]), body)
                self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
                status, _, result = self.held_result(endpoint)
                self.assertEqual((status, result), (400, json.loads(direct.body)))
                for confirmation in range(2):
                    self.assertEqual(self.held_http("POST", endpoint + "/confirm")[0], 200, confirmation)
                self.assertEqual(self.held_http("GET", endpoint)[::2], (400, result))
        self.assertCountEqual(self.hold_states(), ["released"] * 6)
        body = json.dumps({**request, "words": "Check. Start 2099-01-01T12:00Z."}).encode()
        saved = self.new_item_http(body, finished=True)
        self.assertEqual(saved.status, 200, saved.body)
        with patch.object(the_list, "now", return_value=datetime(2100, 1, 1, tzinfo=timezone.utc)):
            status, _, fields = self.held_http("POST", review_page.NEW_ITEM_PATH, body, headers=headers)
            self.assertEqual(status, 202, fields)
            hold = f"{send_hold.HOLD_PATH}/{fields['hold']}"
            self.assertEqual(self.held_http("POST", hold + "/send")[0], 200)
            status, _, replay = self.held_result(hold)
            self.assertEqual((status, replay), (200, json.loads(saved.body)))
        self.assertEqual(len(the_list.records(keeper.id)), 1)

        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n# whole: 1..\nmax_tags=3\n")
        instruction = "Start Monday and read the Repeat report."
        selected = {**request, "words": instruction, "zone": "Asia/Bangkok", "start": "2099-11-30T09:00", "repeat": ""}
        self.enterContext(patch.dict(os.environ, {"USER_ZONE": "Asia/Bangkok"}))
        old_zone = json.dumps({**selected, "zone": "UTC", "request_id": "s1-" + uuid4().hex}).encode()
        reply = self.new_item_http(old_zone, finished=True)
        self.assertEqual((reply.status, json.loads(reply.body)),
                         (400, {"error": "The time zone is now Asia/Bangkok. Check the start time. Then select Send."}))
        for change in ({"zone": "Unknown/Here"}, {"repeat": "FREQ=BAD"}, {"start": "2000-01-01T09:00"},
                       {"start": "2099-02-30T09:00"}, {"repeat": "FREQ=DAILY;COUNT=731"},
                       {"repeat": "FREQ=MONTHLY;BYMONTHDAY=1"}):
            with self.subTest(change=change):
                body = json.dumps({**selected, **change, "request_id": "s1-" + uuid4().hex}).encode()
                reply = self.new_item_http(body, finished=True)
                self.assertEqual(reply.status, 400, reply.body)
        for rule in ("", "FREQ=DAILY;COUNT=13"):
            with self.subTest(rule=rule):
                fields = {**selected, "repeat": rule, "request_id": "s1-" + uuid4().hex}
                body = json.dumps(fields).encode()
                saved = self.new_item_http(body, finished=True)
                self.assertEqual(saved.status, 200, saved.body)
                retry = self.new_item_http(body, finished=True)
                self.assertEqual((retry.status, json.loads(retry.body)), (200, json.loads(saved.body)))
                item = list_records.load(keeper.id, cast(dict[str, str], json.loads(saved.body))["id"])
                self.assertEqual(item.title, instruction)
                self.assertIsInstance(item.schedule, list_records.ScheduledSeries if rule else list_records.ScheduledRun)
                start = item.schedule.first if isinstance(item.schedule, list_records.ScheduledSeries) else item.schedule
                assert isinstance(start, list_records.ScheduledRun)
                self.assertEqual(start.start.isoformat(), "2099-11-30T09:00:00+07:00")
                for change in ({"zone": "UTC"}, {"start": "2099-12-01T09:00"}, {"repeat": "FREQ=YEARLY"}):
                    conflict = self.new_item_http(json.dumps({**fields, **change}).encode(), finished=True)
                    self.assertEqual(conflict.status, 409, conflict.body)
        self.assertEqual(len(the_list.records(keeper.id)), 3)

    def test_task_and_scheduled_choices_by_model(self) -> None:
        case = self.review_fixture()
        producer = fixture_member("producer", name="dwight")
        morty = fixture_member("producer", name="morty")
        unit = case.fixture.unit
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n# whole: 1..\nmax_tags=3\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        sent = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))
        for model, task_state, scheduled_type in ((list_settings.Model.OLD, "New", "Task"),
                                                  (list_settings.Model.NEW, "Working", "Scheduled")):
            list_settings.write_model(list_records.folder(morty.id), model)
            with (self.subTest(model=model), patch.object(self.server, "review_cache", cache),
                  patch.object(self.server, "delivery_status", case.status), capture_sender("send_message"),
                  patch.object(unrouted_alert, "message_outcome", return_value=(sent, ""))):
                task = new_item_dialog.NewItemRequest(
                    "r6-" + uuid4().hex, "task", producer.id, "Read the page.", new_item_dialog.NoEvidence(), page="list",
                    page_recipient=new_item_dialog.PageRecipient.PRODUCER, assignment=new_item_dialog.ChosenAssignee(unit.id))
                reply = self.new_item_http(self.new_item_body(task), finished=True)
                self.assertEqual(reply.status, 200, reply.body)
                row = list_records.load(morty.id, f"L{json.loads(reply.body)['list_number']}")
                self.assertEqual((list_records.item_type(row), row.state, row.owner), ("Task", task_state, unit.id))
                request = {"token": self.server.new_item_token, "kind": "scheduled", "page": "list",
                           "page_recipient": "producer", "request_id": "s1-" + uuid4().hex,
                           "recipient_id": producer.id, "assignee_id": unit.id,
                           "words": "Check the page. Start 2099-11-30T09:00Z."}
                reply = self.new_item_http(json.dumps(request).encode(), finished=True)
                self.assertEqual(reply.status, 200, reply.body)
                saved = cast(dict[str, str], json.loads(reply.body))
                row = list_records.load(morty.id, saved["id"])
                self.assertEqual((list_records.item_type(row), row.state, row.owner), (scheduled_type, "Scheduled", unit.id))

    def test_scheduled_new_item_keeps_the_selected_producer_and_assignee(self) -> None:
        case = self.review_fixture()
        producer = fixture_member("producer", name="dwight")
        morty = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={morty.id}\n")
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n# whole: 1..\nmax_tags=3\n")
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
            item = list_records.load(morty.id, saved["id"])
            self.assertTrue(saved["receipt"].endswith(f" Producer: dwight. List item {item.number}."), saved["receipt"])
            self.assertEqual((item.producer, item.owner, item.unit), (producer.id, case.fixture.unit.id, case.fixture.unit.name))
            repeated = cast(dict[str, str], json.loads(self.new_item_http(body, finished=True).body))
            self.assertEqual(repeated["id"], saved["id"])
            changed = json.dumps({**request, "assignee_id": None}).encode()
            self.assertEqual(self.new_item_http(changed, finished=True).status, 409)
            self.assertEqual(notify.call_count, 2)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], f"staff:{case.fixture.unit.id}")
            self.assertTrue(cast(str, send.call_args.args[2]).endswith("\n\nNate's words:\n" + request["words"]))
        self.assertEqual(the_list.records(morty.id), [item])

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

    def test_scheduled_notice_sends_once_per_recipient_and_alerts_after_the_receipt(self) -> None:
        body, producer, showrunner, receipt = self.scheduled_notice_fixture()
        sent = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))
        attempts: list[tuple[str, str]] = []

        def deliver(recipient: str, _sender: str, _message: str, *options: str
                    ) -> tuple[send_result.ConfirmedSendOutcome | send_result.UnconfirmedSendOutcome, str]:
            attempts.append((recipient, options[options.index("--key") + 1]))
            # The notice of a Scheduled item that nate files passes the review hold at once.
            self.assertIn("--urgent", options)
            if recipient == producer:
                return send_result.UnconfirmedSendOutcome(), "The notice failed."
            return sent, ""

        with (patch.object(unrouted_alert, "message_outcome", side_effect=deliver),
              patch.object(unrouted_alert, "send_message") as alert):
            reply = self.new_item_http(body, finished=True)
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual([recipient for recipient, _ in attempts], [producer, showrunner])
        self.assertEqual(len({key for recipient, key in attempts if recipient == producer}), 1)
        saved = cast(dict[str, object], json.loads(receipt.read_text()))
        self.assertEqual(saved["confirmed"], [showrunner])
        alert.assert_called_once()
        self.assertIn(producer, cast(str, alert.call_args.args[2]))

    def test_exhausted_notice_alerts_and_sends_the_other_notice(self) -> None:
        from scripts.message.send import RELAY_FAILED
        from scripts.review_links import delivery_stops

        body, producer, showrunner, receipt = self.scheduled_notice_fixture()
        failed = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("failed", RELAY_FAILED, ""))
        sent = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "", ""))
        with (patch.object(unrouted_alert, "message_outcome", side_effect=[(failed, RELAY_FAILED), (sent, "")]) as send,
              patch.object(delivery_stops, "record") as stop,
              patch.object(unrouted_alert, "send_message") as alert):
            reply = self.new_item_http(body, finished=True)
        self.assertEqual(reply.status, 200, reply.body)
        self.assertEqual([attempt.args[0] for attempt in send.call_args_list], [producer, showrunner])
        self.assertEqual(cast(dict[str, object], json.loads(receipt.read_text()))["confirmed"], [showrunner])
        stop.assert_called_once_with(1, ANY, 1)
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
                with (patch.object(unrouted_alert, "message_outcome", side_effect=[rejected, (sent, "")])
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
                            recover_list.assert_called_once_with(
                                restarted.store_folder, send_notice=restarted.deliver_list_notice,
                                stopping=ANY, held=restarted.list_request_held)
                    self.assertEqual([call.args[0] for call in first.call_args_list], [producer, showrunner])
                    retry.assert_called_once_with(*first.call_args_list[0].args)
                    self.assertEqual(retry.call_args.args[0], producer)
                self.assertEqual(cast(dict[str, object], json.loads(receipt.read_text()))["confirmed"],
                                 [showrunner, producer])

    def test_scheduled_new_item_with_none_tells_the_producer_to_assign_it(self) -> None:
        producer = fixture_member("producer", name="bob")
        keeper = self.configure_list_keeper()
        self.server.verified_tailscale_address = self.server.bound_address
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n# whole: 1..\nmax_tags=3\n")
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
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n# whole: 1..\nmax_tags=3\n")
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
                  patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed())):
                response = self.new_item_http(body, finished=True)
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(copy_saved_before_send, [True])
            send.assert_not_called()
            list_page.recover_pending(self.root)
            send.assert_called_once_with(f"staff:{case.fixture.unit.id}", change_page.SENDER, ANY)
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
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n# whole: 1..\nmax_tags=3\n")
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
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()) as send):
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
        _ = write_config_fixture(conf.path("the_list"), "series_run_limit=730\n# whole: 1..\nmax_tags=3\n")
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
                return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader(
                    "skipped", "postmaster confirmed delivery of entry fixture", "")), ""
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
                                item = list_records.load(morty.id, str(result["id"]))
                                self.assertEqual((item.owner, item.producer, item.state, item.log[0].source),
                                                 (owner, morty.id if owner == morty.id else producer.id,
                                                  list_records.ItemState.SCHEDULED, "nate via /new_item"))
                                origin = item.new_item_draft_id
                                assert isinstance(origin, review_submissions.NewItemDraft)
                                self.assertEqual((origin.id.value, item.evidence), (scheduled["request_id"], ""))
                                series = item.schedule
                                assert isinstance(series, list_records.ScheduledSeries)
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
                                "r6-" + uuid4().hex,
                                "enhancement" if kind == "enhancement" else "feature" if kind == "feature" else "task" if kind == "task"
                                else new_item_dialog.SubmissionKind(kind), owner,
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
                            interrupted = self.failed_new_item(native_body)
                            self.assertEqual(interrupted.status, 503, interrupted.body)
                            if failure == "index claim write and local claim loss":
                                (folder / "pending.json").unlink()
                            assert_wrong_scheduled_draft(draft)
                    if recovery == "base draft key" and not failure:
                        assert_wrong_scheduled_draft(draft)
                    recovered = (self.repeat_new_item(native_body) if failure
                                 else self.new_item_http(native_body, finished=True))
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
            unrelated_list = next(list_records.folder(morty.id).glob("L*.md"))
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

            def add_after_intervening_item(keeper: staff.StaffId, title: str, *, owner: list_records.ItemOwner,
                                          source: str, changes: the_list.ItemChanges,
                                          requested_by: list_records.ListRequester,
                                          new_item_draft_id: review_submissions.ListDraftOrigin,
                                          assignee_copy: the_list.ScheduledAssigneeCopy | the_list.NoScheduledAssigneeCopy,
                                          assignment_notices: the_list.AssignmentNotices,
                                          before_save: Callable[[int], None] | None) -> list_records.ListItem:
                if not intervening:
                    other = add(keeper, "Intervening item", owner=owner, source=source, changes={})
                    intervening.append(other.id)
                return add(keeper, title, owner=owner, source=source, changes=changes,
                           requested_by=requested_by,
                           new_item_draft_id=new_item_draft_id, assignee_copy=assignee_copy,
                           assignment_notices=assignment_notices, before_save=before_save)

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
                        reply = self.failed_new_item(body)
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
                    reply = self.repeat_new_item(body)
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
                        stored = json.dumps(submitted).encode()
                        failed = self.failed_new_item(stored)
                    self.assertEqual(failed.status, 503, failed.body)
                    existing, = {item.id for item in the_list.records(morty.id)} - before
                    draft_folder = self.submission_draft_folder(draft)
                    shutil.rmtree(draft_folder)
                    evidence = "Keep the source report."
                    if lose_index_receipt:
                        (index_folder(draft_folder) / "receipt.json").unlink()
                        _ = the_list.update(morty.id, existing, {"evidence": evidence}, source="morty")
                    damaged = list_records.folder(morty.id) / "L9999.md"
                    _ = damaged.write_bytes(b"\xff")
                    attempts_before_retry = attempts.copy()
                    with ExitStack() as restore:
                        _ = restore.callback(damaged.unlink)
                        if retry_kind in ("record without draft field", "damaged body"):
                            store = record_store.NumberedRecords(morty.id, "list", "L", "list item", list_records.ListError)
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
                        retry = (self.repeat_new_item(stored) if retry_body == stored
                                 else self.new_item_http(retry_body, finished=True))
                    if retry_kind in ("record without draft field", "damaged body"):
                        self.assertEqual(retry.status, 503, retry.body)
                        self.assertEqual(attempts, attempts_before_retry)
                        self.assertEqual({item.id for item in the_list.records(morty.id)}, before | {existing})
                        self.assertEqual(list_records.load(morty.id, existing).evidence, evidence)
                        continue
                    response = cast(dict[str, object], json.loads(retry.body))
                    self.assertEqual(response["id"], existing)
                    if retry_kind == "original":
                        self.assertEqual(retry.status, 200, retry.body)
                        self.assertIn("Starts:", str(response["readback"]))
                        self.assertIn("Producer: producer", str(response["receipt"]))
                    else:
                        self.assertEqual((retry.status, response["code"]), (409, "already_filed"))
                        repeated = self.repeat_new_item(stored)
                        self.assertEqual((repeated.status, json.loads(repeated.body)["id"]), (200, existing))
                    self.assertEqual({item.id for item in the_list.records(morty.id)}, before | {existing})
                    if lose_index_receipt:
                        recovered_item = list_records.load(morty.id, existing)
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
                        for send in (self.failed_new_item, self.repeat_new_item):
                            failed = send(body)
                            self.assertEqual(failed.status, 503, failed.body)
                            self.assertEqual({item.id for item in the_list.records(morty.id)}, before)
                    retry = self.repeat_new_item(body)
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
        _ = legacy_producer_fixture(producer.id, "test-profile")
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
        publication_lock = threading.Lock()
        published: dict[str, review_page.ReviewSnapshot] = {}
        replies_seen: set[str] = set()
        pack = review_page.pack_snapshot

        def observe_publication(snapshot: review_page.ReviewSnapshot, index: str, started: float) -> review_page.ReviewSnapshot:
            result = pack(snapshot, index, started)
            with publication_lock:
                published[result.version] = result
            return result

        def see_published(active: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object]) -> None:
            if active.path == review_page.NEW_ITEM_PATH and status == 200:
                key = str(fields['key'])
                self.assertIn(key, cache.get().records)
                with publication_lock:
                    snapshot = published[str(fields['version'])]
                    self.assertIn(key, snapshot.records)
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
              patch.object(review_page, 'pack_snapshot', observe_publication),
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
                    if kind in (new_item_dialog.SubmissionKind.INVESTIGATION, new_item_dialog.SubmissionKind.PROPOSAL):
                        fields.add('studio_report')
                    if kind in (new_item_dialog.SubmissionKind.BUG, new_item_dialog.SubmissionKind.INVESTIGATION,
                                new_item_dialog.SubmissionKind.PROPOSAL):
                        fields.update(('list_number', 'list_owner', 'list_producer', 'list_url'))
                        self.assertEqual((saved['list_owner'], saved['list_producer']), (owner.name, owner.name))
                        keeper = fixture_member('producer', name='morty')
                        row = list_records.load(keeper.id, f"L{saved['list_number']}")
                        assert isinstance(row.report, list_records.ListReport)
                        self.assertEqual(row.report.evidence_key, saved['key'])
                        self.assertEqual((row.number, row.owner, row.producer),
                                         (saved['list_number'], owner.id, owner.id))
                    self.assertEqual(set(saved), fields)
                    prefix = {'question': 'Q', 'proposal': 'P', 'investigation': 'I', 'bug': 'I'}[kind.value]
                    self.assertRegex(str(saved['id']), '^' + prefix + r'[1-9][0-9]*$')
                    snapshot = cache.get()
                    origin = review_items.submission_origin(snapshot.records[str(saved['key'])])
                    assert isinstance(origin, new_item_dialog.ReviewSubmission)
                    self.assertEqual(origin.evidence, evidence)
                    self.assertNotIn(origin.reply_exchange.encode(), replies[0].body + snapshot.index_response() + snapshot.page)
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
        assert isinstance(row.report, list_records.ListReport)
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
        self.assertEqual(set(saved), {"id", "key", "version", "reply_owner"})
        self.assertEqual(saved["reply_owner"], owner.id)
        row, = the_list.records(keeper.id)
        assert isinstance(row.report, list_records.ListReport)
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
                reply = self.failed_new_item(self.new_item_body(request))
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
            repeated = self.repeat_new_item(self.new_item_body(request))
            self.assertEqual(repeated.status, 200, repeated.body)
            send.assert_called_once()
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
            target = rebuilt.records[key].moved_report
            assert isinstance(target, list_destination.ListDestination)
            fields = cast(dict[str, object], json.loads(response.body))
            self.assertEqual(fields['list_number'], target.number)
            destination = review_page.filed_item_target(target, rebuilt.item_targets).studio_url()
            self.assertEqual((card.status, card.headers.get('location')), (303, destination))
            self.assertEqual(fields['studio_report'], destination)
            case.assert_studio_report(rebuilt, key, destination)
            row = list_records.load(target.keeper, f"L{target.number}")
            self.assertEqual(list_records.item_type(row), list_records.ItemType.PROPOSAL)
            self.assertIn(request.words.encode(), self.studio_detail(target.keeper, row).body)

    def test_new_item_proposal_records_the_requester_and_selected_unit(self) -> None:
        case = self.review_fixture()
        recipient = fixture_member("producer", name="proposal-producer")
        unit = case.fixture.unit
        caller = fixture_member("unit", name="proposal-requester", parent=case.fixture.showrunner_id)
        author = new_item.current_filing_caller(caller.current_session, staff.snapshot())
        keeper = self.configure_list_keeper()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        options = new_item.Options(self.server.new_item_token, ())
        read_chain = investigation.owner_chain

        def selected_chain(owner: staff.StaffId, members: staff.StaffSnapshot) -> tuple[staff.StaffId, ...]:
            chain = read_chain(owner, members)
            # The selected route requires the recipient in the assignee's owner chain.
            return (*chain, recipient.id) if owner == unit.id else chain

        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(investigation, "owner_chain", side_effect=selected_chain),
              patch.object(change_page, "send_to_staff") as send):
            for routing, owner, words in (
                (new_item_dialog.PageRecipient.PRODUCER, unit.id, "Show the frame time graph."),
                (new_item_dialog.PageRecipient.SELECTED, recipient.id, "Show the memory use graph."),
            ):
                with self.subTest(routing=routing):
                    send.reset_mock()
                    body = new_item.request_body(options, new_item.ItemType.PROPOSAL, recipient.id, words,
                                                 unit.id, "r6-" + uuid4().hex, routing,
                                                 caller=new_item.filing_identity(author))
                    response = self.new_item_http(body, finished=True)
                    self.assertEqual(response.status, 200, response.body)
                    saved = cast(dict[str, object], json.loads(response.body))
                    deliveries = send.call_count
                    retry = self.new_item_http(body, finished=True)
                    self.assertEqual(retry.status, 200, retry.body)
                    self.assertEqual(json.loads(retry.body)["list_number"], saved["list_number"])
                    self.assertGreater(deliveries, 0)
                    self.assertEqual(send.call_count, deliveries)
                    item = list_records.load(keeper.id, f"L{saved['list_number']}")
                    self.assertEqual(item.requested_by, caller.id)
                    self.assertEqual((item.owner, item.producer, item.unit), (owner, recipient.id, unit.name))
                    assert isinstance(item.report, list_records.ListReport)
                    self.assertEqual((item.report.kind, item.report.evidence_key),
                                     (list_records.ReportKind.PROPOSAL, saved["key"]))
        self.assertEqual(len(the_list.records(keeper.id)), 2)

    def test_new_item_proposal_requires_a_list_keeper_before_delivery(self) -> None:
        case = self.review_fixture(list_keeper=False)
        document = case.fixture.production.parent / "producer.md"
        _ = document.write_text(f"# Producer\n- **Proposals:** {document.parent / 'proposals'}\n")
        owner = fixture_member("producer", name="proposal-owner", doc=staff.LiveDoc(local_machine(), document))
        request = case.submission_request(new_item_dialog.SubmissionKind.PROPOSAL, owner.id)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        unavailable = review_submissions.ListFilingUnavailable("The List has no active producer.")
        with (patch.object(self.server, "review_cache", cache), patch.object(
                review_submissions, "_plan_list_filing", return_value=unavailable),
              patch.object(change_page, "send_to_staff") as deliver):
            response = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(response.status, 400, response.body)
        self.assertIn(b"The List has no active producer", response.body)
        deliver.assert_not_called()
        self.assertEqual(list(document.parent.glob("proposals/*.md")), [])


if __name__ == "__main__":
    _ = unittest.main()
