"""Check the List that Studio serves during a real stop."""
from __future__ import annotations

import json
import os
import threading
from collections import Counter
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_copy.manifest import Store
from scripts.list_stop import admission, backup, list_stop
from scripts.lib.user_zone import user_zone
from scripts.production import change_review, list_records, list_settings, obsolete_records, record_store, staff, the_list, update_registration
from scripts.review_links import change_page, for_you_page, list_page, question_record, review_actions, review_items, review_page, review_submissions, send_hold, serve, studio_page
from scripts.review_links.old_reply_test_support import put_old_proof_in_note
from scripts.review_links.server_test_support import ReviewLinksTestServer
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture


class StopViewTests(ReviewLinksServerFixture):
    keeper: staff.StaffId = staff.StaffId("")
    identity: str = ""
    live: Path = Path()
    port: int

    @override
    def setUp(self) -> None:
        super().setUp()
        home = self.root.parent
        self.enterContext(patch.dict(os.environ, {"HOME": str(home)}))
        _ = conf.path("workflow").write_bytes((conf.repository_root() / "config/workflow.conf").read_bytes())
        _ = write_config_fixture(conf.path("statusline"), f"rebuild.cache={home / 'rebuild-cache'}\n")
        (home / "rebuild-cache").touch()
        _ = write_config_fixture(conf.path("review_links"), "page_request_timeout_seconds=1\n")
        _ = write_config_fixture(conf.path("list_stop"), (
            f"drain_limit_seconds=2\nwait_poll_seconds=0.02\nbackup_folder={home / 'backups'}\n"
            f"store.list={record_store.state_root()}\n"))
        self.server.verified_tailscale_address = "127.0.0.1"

    def prepare_item(self) -> None:
        owner, item = self.list_keeper_item("Original title")
        members = staff.StaffSnapshot((owner,))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        _ = self.enterContext(patch.object(staff, "authority_snapshot", return_value=members))
        self.keeper, self.identity = owner.id, item.id
        self.live = list_records.folder(owner.id)
        self.edit("Original")

    def edit(self, label: str) -> None:
        store = list_records.item_store(self.keeper)
        path = self.live / f"{self.identity}.md"
        fields, body = store.read(self.identity, path=path)
        fields["report"] = json.dumps(["Task", "task/" + label, "Check the layout."])
        store.write(self.identity, {**fields, "title": label + " title", "description": label + " details"},
                    body, path=path)
        the_list.publish_list_replacements((path,))

    def check_pages(self, label: str) -> None:
        page = self.request(studio_page.PAGE_PATH, headers={"Sec-Fetch-Mode": "navigate"})
        self.assertEqual(page.status, 200, page.body[:200])
        self.assertNotIn(b"List rows awaiting an index update", page.body)
        self.assertIn((label + " title").encode(), page.body)
        item = list_records.load(self.keeper, self.identity)
        detail = self.studio_detail(self.keeper, item)
        self.assertIn((label + " details").encode(), detail.body)

    def test_scan_reads_the_view_once(self) -> None:
        self.prepare_item()
        with patch.object(record_store, "current_list_view", wraps=record_store.current_list_view) as view:
            for scan in (the_list.list_projections, the_list.refresh_list_projections):
                view.reset_mock()
                self.assertTrue(scan().rows)
                view.assert_called_once_with()

    def test_pages_and_held_edit_across_release(self) -> None:
        self.prepare_item()
        self.check_pages("Original")
        family = list_settings.Family.CHANGES
        with list_stop.list_stop("Change the title") as stop:
            stop.back_up()
            self.addCleanup(backup.remove, stop.record.backup)
            copy = Store("list", stop.record.backup / "list")
            before = backup.scan(copy)
            handoffs = record_store.file_stamp(the_list.handoff_index_path())
            stop.start_change()
            self.edit("Final")
            list_settings.write_routes(self.live, {family: list_settings.Route.MOVED})
            list_settings.write_model(self.live, list_settings.Model.NEW)
            for stage in (admission.StopState.CHANGING, admission.StopState.CHECKING, admission.StopState.SWITCHED):
                with self.subTest(stage=stage):
                    if stage is admission.StopState.CHECKING:
                        stop.start_check()
                    elif stage is admission.StopState.SWITCHED:
                        stop.switch()
                    self.check_pages("Original")
                    target, = the_list.handoff_list_records(("task/Original",))
                    self.assertEqual(target.item.title, "Original title")
                    folder = list_records.folder(self.keeper)
                    self.assertIs(list_settings.read_routes(folder)[family], list_settings.Route.SOURCE)
                    self.assertIs(list_settings.read_model(folder), list_settings.Model.OLD)
        query = urlencode({"keeper": self.keeper, "tag-fields": self.identity})
        reply = self.request(f"{studio_page.PAGE_PATH}?{query}")
        self.assertEqual(reply.status, 200)
        signed = cast(list_page.SignedTagRequest, json.loads(reply.body))
        body = urlencode({**signed, "keeper": self.keeper, "id": self.identity, "action": "add-tag",
                          "words": "layout", "until": ""}).encode()
        code, marker, result = self.held_http("POST", studio_page.PAGE_PATH, body,
                                            headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual((code, marker), (202, "held"), result)
        self.assertEqual(backup.scan(copy), before)
        self.assertEqual(record_store.file_stamp(the_list.handoff_index_path()), handoffs)
        self.assertEqual(list_stop.main(["release"]), 0)
        hold = str(result["hold"])
        _ = self.server.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS)
        self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{hold}")[0], 200)
        self.check_pages("Final")
        folder = list_records.folder(self.keeper)
        self.assertIs(list_settings.read_routes(folder)[family], list_settings.Route.MOVED)
        self.assertIs(list_settings.read_model(folder), list_settings.Model.NEW)
        saved = list_records.load(self.keeper, self.identity)
        self.assertEqual([entry.what for entry in saved.log if isinstance(entry.what, list_records.TagsChanged)],
                         [list_records.TagsChanged((list_records.Tag("layout"),))])

    def test_pages_after_the_tool_stops_and_recovery_resumes(self) -> None:
        self.prepare_item()
        settings = list_stop.read_settings()
        folder = settings.backup_folder / "interrupted"
        with admission.drained(settings.drain_limit):
            stop = list_stop.ListStop(settings, admission.StopRecord("Interrupted", admission.StopState.STOPPED, folder))
            stop.back_up()
            self.addCleanup(backup.remove, folder)
            stop.start_change()
            self.edit("Partial")
        # The tool lost its locks before it could check the change.
        self.check_pages("Original")
        with patch.object(backup, "restore", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            with list_stop.saved_stop() as saved:
                saved.recover()
        self.check_pages("Original")
        self.assertEqual(list_stop.main(["recover"]), 0)
        self.check_pages("Original")
        self.assertEqual(list_records.folder(self.keeper), self.live)
        # Mark the live save as the server does. A navigation can reuse a page before an external edit.
        with self.server.studio_cache.saving():
            self.edit("Recovered")
        self.check_pages("Recovered")

    def test_read_crosses_a_change_and_restart(self) -> None:
        from scripts.review_links.test_review_submissions import request

        self.prepare_item()
        saved = review_submissions.submit(request(review_submissions.SubmissionKind.INVESTIGATION, recipient=self.keeper))
        _ = put_old_proof_in_note(saved)
        alias = self.live.parent.parent / "alias"
        alias.mkdir()
        (alias / "list").symlink_to(self.live)
        with list_stop.list_stop("Restart") as stop:
            stop.back_up()
            self.addCleanup(backup.remove, stop.record.backup)
            build = self.server.studio_cache.build

            def change_during_read(query: str) -> bytes:
                if stop.record.state is admission.StopState.BACKED_UP:
                    stop.start_change()
                    self.edit("Final")
                return build(query)

            with patch.object(self.server.studio_cache, "build", change_during_read):
                self.check_pages("Original")
            self.assertEqual(list_records.load(staff.StaffId("alias"), self.identity).title, "Original title")
            stop.start_check()
            stop.switch()
        store = next(store for store in stop.settings.stores if store.name == "list")
        before = backup.scan(store)
        with patch.object(serve, "loaded_module_stamps", return_value={}):
            server = self.enterContext(ReviewLinksTestServer(("127.0.0.1", 0), self.root, initialize_review=True))
        server.verified_tailscale_address = "127.0.0.1"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, TEST_HANG_GUARD_SECS)
        self.addCleanup(server.shutdown)
        self.port = server.server_port
        self.check_pages("Original")
        self.assertEqual(backup.scan(store), before)
        self.assertEqual(list_stop.main(["release"]), 0)
        self.check_pages("Final")

    def test_unread_import_and_sequence_hold(self) -> None:
        self.prepare_item()
        _, target = self.list_keeper_item("Second item")
        _ = the_list.update(self.keeper, self.identity, {"related_to": (target.number,)}, source="morty")
        source = list_records.load(self.keeper, self.identity)
        with the_list.locked_store(self.keeper) as locked:
            number, = the_list.reserve_change_backfill_numbers(self.keeper, 1, {source.id, target.id})
            item = obsolete_records.closed_item(obsolete_records.Destination(
                "linus/C1", number, self.keeper, True, "Saved work", "2026-01-01", "2026-01-03", self.keeper))
            the_list.save_item(locked.records(), item)
            the_list.index_closed_imports(self.keeper, [item.id])
            moment = the_list.now()
            question = question_record.Question("Q1", moment.isoformat(), "Ready?",
                                                question_record.Answer("Yes.", moment.isoformat()))
            reply = list_records.ItemChange(moment, list_records.QuestionAnswered("Q1"), self.keeper)
            the_list.save_item(locked.records(), replace(item, updated=moment, unread_since=moment,
                                                        questions=(question,), log=(*item.log, reply)))
        self.assertTrue(list_records.unread_answer_ids(list_records.load(self.keeper, item.id)))
        before = the_list.list_projections(defer_imports={})
        self.assertIn(number, [row.number for row in before.rows])
        with list_stop.list_stop("Sequence") as stop:
            stop.back_up()
            self.addCleanup(backup.remove, stop.record.backup)
            stop.start_change()
            scan = the_list.list_projections(defer_imports={})
            self.assertEqual({row.number for row in scan.rows}, {row.number for row in before.rows})
            stop.start_check()
            stop.switch()
        status, marker, result = self.post_sequence_hold(self.keeper, source, target.number)
        self.assertEqual((status, marker), (202, "held"), result)
        hold = str(result["hold"])
        self.assertEqual([entry.hold for entry in self.server.send_holds.sequence_unlinks()[self.live]], [hold])
        self.assertEqual(list_stop.main(["release"]), 0)
        _ = self.server.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS)
        self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{hold}")[0], 200)
        self.assertEqual(list_records.load(self.keeper, source.id).related_to, ())

    def test_question_link_and_held_answer(self) -> None:
        case = self.review_fixture()
        self.addCleanup(self.server.review_cache.close)
        _ = write_config_fixture(conf.path("list_stop"), (
            f"drain_limit_seconds=2\nwait_poll_seconds=0.02\nbackup_folder={case.root.parent / 'backups'}\n"
            f"store.list={record_store.state_root()}\n"))
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        (case.root.parent / "rebuild-cache").touch()
        _ = conf.path("workflow").write_bytes((conf.repository_root() / "config/workflow.conf").read_bytes())
        question = case.file_refusal(case.fixture.unit)
        key = review_items.question_record_key(question)
        link = update_registration.question_link(question)
        sent = threading.Event()

        def capture(recipient: str, sender: str, message: str, **options: str) -> None:
            case.fixture.capture_message(recipient, sender, message, **options)
            sent.set()

        with (patch.object(self.server, "root", case.root), patch.object(self.server, "delivery_status", case.status),
              patch.object(self.server.review_cache, "root", case.root),
              patch.object(change_page, "send_message", side_effect=capture)):
            with list_stop.list_stop("Question") as stop:
                stop.back_up()
                self.addCleanup(backup.remove, stop.record.backup)
                stop.start_change()
                saved = link.read_bytes()
                link.unlink()
                route = the_list.exchange_reservation(key)
                assert isinstance(route, the_list.ExchangeDestination)
                item = f"{route.destination.keeper}/L{route.destination.number}"
                query = urlencode({"body": key, "view": review_page.ReviewBodyView.STUDIO_INLINE.value, "item": item})
                card = self.request(f"{review_page.PAGE_PATH}?{query}")
                self.assertEqual(card.status, 200, card.body[:200])
                self.assertIn(b"Move the file", card.body)
                snapshot = self.server.review_cache.get()
                self.assertIn(key, snapshot.records)
                self.assertEqual(json.loads(self.request("/console/for-you.json").body)["count"], 1)
                self.assertIn(b"Move the file", self.request(for_you_page.PAGE_PATH).body)
                body = case.refusal_answer(snapshot, key, "Keep it").encode()
                _ = link.write_bytes(saved)
                stop.start_check()
                stop.switch()
            marked = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
            status, marker, result = self.held_http("POST", review_page.PAGE_PATH, body, headers=marked)
            self.assertEqual((status, marker), (202, "held"), result)
            self.assertEqual(list_stop.main(["release"]), 0)
            hold = str(result["hold"])
            _ = self.server.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS)
            self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{hold}")[0], 200)
            self.assertEqual(update_registration.read_question_record(question.path, question.owner).status, "closed")
            self.assertTrue(sent.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(len(case.fixture.messages), 1)

    def test_held_press_waits_for_the_page_build_after_the_release(self) -> None:
        """The first build after a List stop can take longer than one send of the hold."""
        case, _, row = self.filed_studio_team_question(changes=3)
        _ = write_config_fixture(conf.path("list_stop"), (
            f"drain_limit_seconds=2\nwait_poll_seconds=0.02\nbackup_folder={case.root.parent / 'backups'}\n"
            f"store.list={record_store.state_root()}\n"))
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\nsave.retry_seconds=1\n")
        _ = conf.path("workflow").write_bytes((conf.repository_root() / "config/workflow.conf").read_bytes())
        path, production = case.fixture.review_list, case.fixture.production
        review, studio, direct = "page-owner/C1", "page-owner/C2", "page-owner/C3"
        change_review.save_item_link(path, "C2", row.item.id, production)
        _ = the_list.link(row.keeper, row.item.id, (studio,), source="test")

        def build() -> review_page.ReviewSnapshotCache:
            """Do the build of the snapshot worker, which this test does not start."""
            cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
            self.addCleanup(cache.close)
            return cache

        words = "The page is empty."
        old = build()
        change = review_page.read_linked_changes(case.root, {studio}, staff.snapshot(), zone=user_zone())[studio]
        target = review_actions.read_linked_change_target(f"{row.keeper}/{row.item.id}", change)
        fields = review_page.linked_change_fields(change, target, old.get().browser)
        forms = {review: (review_page.PAGE_PATH, case.card_body(old.get(), review, "not works", words)),
                 studio: (list_page.STUDIO_CARD_PATH, urlencode({**fields, "outcome": "not works", "feedback": words}))}
        direct_form = case.card_body(old.get(), direct, "not works", words)
        holds = {key: send_hold.new_hold_id() for key in forms}
        retained, refused = old.retained, threading.Semaphore(0)

        def read() -> review_page.ReviewSnapshot:
            try:
                return retained()
            except review_page.SnapshotNotReady:
                refused.release()
                raise

        with (patch.object(self.server, "root", case.root), patch.object(self.server, "review_cache", old),
              patch.object(old, "retained", read),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent,
              patch.object(change_page, "feature_review_id", return_value=""),
              patch.object(change_review, "end_row_scratch", return_value=[])):
            with list_stop.list_stop("Presses") as stop:
                stop.back_up()
                self.addCleanup(backup.remove, stop.record.backup)
                stop.start_change()
                stop.start_check()
                stop.switch()
            for index, (key, (address, form)) in enumerate(forms.items()):
                headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: holds[key],
                           review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}"}
                status, body = self.post(address, form, origin=f"http://127.0.0.1:{self.port}", headers=headers)
                self.assertEqual(status, 202, body)
            self.assertEqual(list_stop.main(["release"]), 0)
            for key, hold in holds.items():
                with self.subTest(key=key):
                    self.assertTrue(self.server.send_holds.send_now(hold))
                    for _ in range(2):
                        self.assertTrue(refused.acquire(timeout=TEST_HANG_GUARD_SECS), "The hold did not send again.")
                    sent.assert_not_called()
                    with patch.object(self.server, "review_cache", build()):
                        status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{hold}")
                    self.assertEqual(status, 200, result)
                    saved = review_page.read_linked_changes(case.root, {key}, staff.snapshot(), zone=user_zone())[key].source
                    assert isinstance(saved, review_items.ChangeSource)
                    self.assertEqual(change_review.current_verdict(saved.row).words, "not works: " + words)
                    told = Counter(cast(str, call.args[0]) for call in sent.call_args_list)
                    self.assertEqual(set(told.values()), {1})
                    sent.reset_mock()
            with self.subTest("a press with no Undo"):
                hold = send_hold.new_hold_id()
                headers = {send_hold.REQUEST_HEADER: hold, review_page.SAVE_ATTEMPT_HEADER: f"{len(forms):032x}"}
                status, body = self.post(review_page.PAGE_PATH, direct_form, origin=f"http://127.0.0.1:{self.port}", headers=headers)
                self.assertEqual((status, json.loads(body)), (503, {"pending": True}))
                sent.assert_not_called()
                with patch.object(self.server, "review_cache", build()):
                    status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{hold}")
                self.assertEqual(status, 200, result)
                saved = review_page.read_linked_changes(case.root, {direct}, staff.snapshot(), zone=user_zone())[direct].source
                assert isinstance(saved, review_items.ChangeSource)
                self.assertEqual(change_review.current_verdict(saved.row).words, "not works: " + words)
                self.assertEqual(set(Counter(cast(str, call.args[0]) for call in sent.call_args_list).values()), {1})

    def test_press_applies_after_another_save_adds_a_column(self) -> None:
        """A new empty column of the table is no change of the row. A new word on the card is a change."""
        case, _, row = self.filed_studio_team_question(changes=3)
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        path, production = case.fixture.review_list, case.fixture.production
        review, studio, edited = "page-owner/C1", "page-owner/C2", "page-owner/C3"
        change_review.save_item_link(path, "C2", row.item.id, production)
        _ = the_list.link(row.keeper, row.item.id, (studio,), source="test")
        cache = self.server.review_cache
        words = "The page is empty."
        change = review_page.read_linked_changes(case.root, {studio}, staff.snapshot(), zone=user_zone())[studio]
        target = review_actions.read_linked_change_target(f"{row.keeper}/{row.item.id}", change)
        fields = review_page.linked_change_fields(change, target, cache.get().browser)
        forms = {key: (review_page.PAGE_PATH, case.card_body(cache.get(), key, "not works", words)) for key in (review, edited)}
        forms[studio] = (list_page.STUDIO_CARD_PATH, urlencode({**fields, "outcome": "not works", "feedback": words}))
        self.assertNotIn(change_review.URGENCY, change_review.review_snapshot(path).pending[0])
        _ = change_review.mark_row(path, "C3", datetime.now(user_zone()), production)
        self.assertEqual([saved["#"] for saved in change_review.review_snapshot(path).pending if saved[change_review.URGENCY]], ["C3"])

        with (patch.object(self.server, "root", case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              patch.object(change_page, "feature_review_id", return_value=""),
              patch.object(change_review, "end_row_scratch", return_value=[])):
            for index, (key, (address, form)) in enumerate(forms.items()):
                with self.subTest(key=key):
                    headers = {send_hold.REQUEST_HEADER: send_hold.new_hold_id(), review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}"}
                    status, body = self.post(address, form, origin=f"http://127.0.0.1:{self.port}", headers=headers)
                    self.assertEqual(status, 200, body)
                    reply = cast(dict[str, object], json.loads(body))
                    self.assertEqual(reply.get("applied", True), key != edited, reply)
                    saved = review_page.read_linked_changes(case.root, {key}, staff.snapshot(), zone=user_zone())[key].source
                    assert isinstance(saved, review_items.ChangeSource)
                    self.assertEqual(change_review.current_verdict(saved.row).words, "" if key == edited else "not works: " + words)

    def test_delivered_keeps_drafts_for_an_unreadable_record(self) -> None:
        self.prepare_item()
        _ = (self.live / "L2.md").write_text("Missing header")
        with list_stop.list_stop("Delivered") as stop:
            stop.back_up()
            self.addCleanup(backup.remove, stop.record.backup)
            stop.start_change()
            reply = self.request(serve.LEGACY_DELIVERED_PATH, headers={"Accept": "*/*"})
            self.assertEqual(reply.status, 200)
            self.assertIn(f'data-delivered-key="{self.keeper}/{self.identity}"'.encode(), reply.body)
            self.assertNotIn(b"data-script-version", reply.body)
            stop.start_check()
            stop.switch()
        self.assertEqual(list_stop.main(["release"]), 0)
