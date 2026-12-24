"""Exercise separate picture sends on a temporary Studio server."""
from __future__ import annotations

import base64
import json
import shutil
import threading
from contextlib import redirect_stderr
from dataclasses import replace
from http.client import RemoteDisconnected
from io import StringIO
from pathlib import Path
from typing import cast, final
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from scripts.build_queue import admission_wire, kill_action
from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import list_records, producer_map, the_list
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import (
    change_page, image_store, images, list_page, new_item_dialog, pasted_image, picture_saves, review_link, review_page,
    review_submissions, send_hold, serve,
)
from scripts.review_links.review_links_test_support import (
    ReviewLinksServerFixture, capture_fields, capture_sender, setUpModule as setUpModule,
)
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.test_page_question import FakeQuestionTransport
from scripts.review_links.test_review_submissions import PNG, identify_fixture_image


@final
class PictureSaveTests(ReviewLinksServerFixture):
    def test_words_reach_the_producer_before_restart_and_pictures_arrive_once(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        producer = fixture_member("producer", name="dwight")
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\npage.review.owner={owner.id}\n")
        _ = write_config_fixture(conf.path("review_links"), "# whole: 1..4\nnew_item.max_images=4\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = new_item_dialog.NewItemRequest(
            "r6-" + uuid4().hex, "task", producer.id, "Move the gate.", new_item_dialog.NoEvidence(), page="list",
            page_recipient=new_item_dialog.PageRecipient.PRODUCER, assignment=new_item_dialog.ProducerAssigns())
        hold = send_hold.new_hold_id()
        names = ("gate №1.png", "empty.png", "large.png", "map.bmp", "absent.png")
        headers = {send_hold.REQUEST_HEADER: hold, send_hold.PICTURES_HEADER: str(len(names))}
        with (patch.object(self.server, "review_cache", cache), patch.object(self.server, "delivery_status", case.status),
              capture_sender("send_message") as sent):
            status, _, reply = self.held_http("POST", review_page.NEW_ITEM_PATH, self.new_item_body(request), headers=headers)
            self.assertEqual(status, 200, reply)
            self.assertEqual(sent.call_count, 1)
            self.assertIn(request.words, cast(str, sent.call_args.args[2]))
            scoped = new_item_dialog.read_submission_key(str(reply["picture_submission"]))
            with review_submissions.scoped_submission(scoped) as item:
                self.assertEqual(item.details.images, ())
                self.assertIn(request.words, item.saved().words)
            status, _, reply = self.held_http("POST", f"/send-hold/{hold}/confirm", b"")
            self.assertEqual((status, reply), (200, {"keep_seconds": send_hold.result_keep_seconds()}))
        self.server.shutdown()
        self.finish_background_writes()
        attachment_root = review_link.review_root()
        with (patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              started_review_server(("127.0.0.1", 0), self.root) as restarted,
              patch.object(review_link, "review_root", return_value=attachment_root),
              patch.object(review_submissions, "_identify_image", side_effect=identify_fixture_image),
              capture_sender("send_message") as notices):
            self.port = restarted.server_port
            thread = threading.Thread(target=restarted.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                for invalid in ("0", "-1", "6", "one"):
                    route = pasted_image.PICTURE_PATH + "?" + urlencode({"hold": hold, "number": invalid, "name": "a"})
                    self.assertEqual(self.held_http("POST", route, b"")[0], 400)
                self.assertEqual(notices.call_count, 0)
                for index, (data, media, expected) in enumerate((
                        (base64.b64decode(PNG), "image/png", "stored"),
                        (b"", "image/png", "could not read"),
                        (b"", "image/png", "exceeds"),
                        (b"bmp", "image/bmp", "PNG, JPEG"))):
                    route = pasted_image.PICTURE_PATH + "?" + urlencode({"hold": hold, "number": index + 1, "name": names[index]})
                    options = {"Content-Type": media}
                    if index == 2:
                        options["X-Picture-Too-Large"] = "1"
                    if index == 0:
                        with self.list_stop():
                            self.assertEqual(self.held_http("POST", route, data, headers=options)[0], 503)
                        with patch.object(serve.ReviewLinksHandler, "json_response", return_value=None):
                            with self.assertRaises(RemoteDisconnected):
                                _ = self.held_http("POST", route, data, headers=options)
                    status, _, answer = self.held_http("POST", route, data, headers=options)
                    self.assertEqual(status, 200, answer)
                    self.assertEqual(answer["result"], "stored" if index == 0 else "unreadable")
                    if index == 0:
                        self.assertEqual(Path(str(answer["path"])).read_bytes(), data)
                    else:
                        self.assertIn(expected, str(answer["reason"]))
                    self.assertEqual(self.held_http("POST", route, data, headers=options)[2], answer)
                    self.assertEqual(notices.call_count, index + 1)
                    message = cast(str, notices.call_args.args[2])
                    self.assertIn(names[index], message)
                    if index:
                        self.assertIn(str(answer["reason"]), message)
                with review_submissions.scoped_submission(scoped) as item:
                    self.assertEqual(len(item.details.images), 1)
                    self.assertEqual(item.saved().words.count(request.words), 1)
                listed, = the_list.records(keeper.id)
                missing = [notice.words for notice in the_list.feedback_requests(listed).values() if "Picture " in notice.words]
                self.assertEqual(len(missing), 3)
                for name, line in zip(names[1:], missing):
                    self.assertIn(name, line)
                with patch.object(send_hold, "result_keep_seconds", return_value=0):
                    restarted.send_holds.expire()
                self.assertFalse(restarted.send_holds.has_hold(hold))
            finally:
                restarted.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)

    def test_preview_and_discard_leave_no_save_to_repeat(self) -> None:
        self.server.verified_tailscale_address = self.server.bound_address
        token = self.server.new_item_token
        with patch.object(shutil, "which", return_value=None):
            for fields, expected in (({"page_capture": capture_fields()}, 503), ({"discard_capture": uuid4().hex}, 200)):
                body = json.dumps({"token": token, **fields}).encode()
                status, _, reply = self.held_http("POST", review_page.NEW_ITEM_PATH, body)
                self.assertEqual(status, expected, reply)
                self.assertEqual(self.hold_states(), [])

    def test_numbered_pictures_reach_each_destination_once(self) -> None:
        self.server.verified_tailscale_address = self.server.bound_address
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "Move the gate", owner=keeper.id, source="nate", changes={"producer": keeper.id})
        row = case.question()
        filing = review_submissions.submit(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id))
        data = base64.b64decode(PNG)
        source = self.root / "gate.png"
        _ = source.write_bytes(data)
        directory = images.images_root(self.root)
        question = image_store.register_file(source, directory, owner=owner.id, subject="Gate")["id"]
        transport = FakeQuestionTransport()
        with patch.object(change_page, "send_question", new=transport.send):
            delivery = images.ask_question(self.root, question, "Move the gate?", self.server.delivery_status)
            change_page.deliver(delivery, self.server.delivery_status)
        self.assertEqual(len(transport.receipts), 1)
        run = kill_action.OutsideKillCandidate(42, "fixture", "build")
        result = kill_action.KillResult(reference=run.reference, kill_number=1, step=run.step, pid=42,
                                        stop=kill_action.StopState.STOPPED, delivery=kill_action.DeliveryState.SENT,
                                        time="10:00 EST", recipient_name=owner.name, recipient_role=owner.kind)
        action = kill_action.SavedKillAction(uuid4().hex, run, result, owner.id, "Stop the build.",
                                             kill_action.FinishedStop(), kill_action.OutsideCommandTree())
        record = self.root / ".review-link-build-kill" / f"{run.reference}.json"
        _ = record.write_text(admission_wire.encode_record(action))
        holds = self.server.send_holds
        cases: tuple[tuple[str, str, dict[str, str], dict[str, object]], ...] = (
                ("submission", review_page.NEW_ITEM_PATH, {}, {"picture_submission": filing.key}),
                ("list", list_page.PAGE_PATH, {"keeper": keeper.id, "id": item.id}, {}),
                ("review", review_page.PAGE_PATH, {"row": row}, {}),
                ("question", images.PAGE_PATH, {"image": question, "action": "question", "feedback": "Move the gate?"}, {}),
                ("kill", kill_action.PATH, {"reference": run.reference, "kill_number": "0"}, {"result": result}),
                ("pending", images.PAGE_PATH, {}, {}),
                ("delivered", images.PAGE_PATH, {}, {}))
        alert_labels = {"list": f"{item.id} Move the gate", "question": question, "kill": "Builds Kill " + run.reference}
        unknown = send_hold.UnknownDestination(kind="unknown", path="/elsewhere")
        self.assertEqual(picture_saves.alert_owner(self.root, unknown), (producer_map.NO_ROW, "/elsewhere"))
        # A missing record has no owner. A read fault goes up, so the next check tries again.
        listed = send_hold.ListPicture(kind="list", keeper=keeper.id, item="L999")
        parts = filing.key.split("/")
        absent = "/".join((*parts[:3], "Q999", *parts[4:]))
        missing: tuple[tuple[send_hold.PictureDestination, str], ...] = (
            (listed, "L999"),
            (send_hold.QuestionPicture(kind="question", image="absent", question="absent"), "absent"),
            (send_hold.ReviewPicture(kind="review", row=f"question/{owner.id}/absent.md"), f"question/{owner.id}/absent.md"),
            (send_hold.FiledSubmission(kind="submission", submission=absent), absent))
        for target, name in missing:
            with self.subTest(missing=target["kind"]), redirect_stderr(StringIO()):
                self.assertEqual(picture_saves.alert_owner(self.root, target), (producer_map.NO_ROW, name))
        with patch.object(list_records, "load", side_effect=PermissionError("not readable")), self.assertRaises(PermissionError):
            _ = picture_saves.alert_owner(self.root, listed)
        # A damaged row that is not related to the Review save does not stop its alert.
        other = the_list.folder(keeper.id) / f"{item.id}.md"
        whole = other.read_bytes()
        _ = other.write_text("Unreadable List row.")
        with redirect_stderr(StringIO()):
            self.assertEqual(picture_saves.alert_owner(self.root, send_hold.ReviewPicture(kind="review", row=row)),
                             (producer_map.NO_ROW, row))
        _ = other.write_bytes(whole)
        for kind, path, fields, reply in cases:
            with (self.subTest(destination=kind), capture_sender("send_message") as sent,
                  patch.object(review_submissions, "_identify_image", side_effect=identify_fixture_image)):
                answer: images.SavedImageAnswer | None = None
                if kind in ("pending", "delivered"):
                    image = image_store.register_file(source, directory, owner=owner.id, subject="Gate")["id"]
                    current = images.ImageRecipientReading.CURRENT
                    answer = images.save_answer(self.root, image, "feedback", "Move the gate.", None,
                                                current, current, current, None)
                    answer.release()
                    answer = replace(answer, claim=None)
                    fields = {"image": image, "action": "feedback"}
                    reply = {"picture_answer": answer.key}
                    if kind == "delivered":
                        images.deliver_saved_answer(answer)
                        self.assertEqual(sent.call_count, 1)
                hold = send_hold.new_hold_id()
                body = urlencode(fields).encode() or b"{}"
                with holds.direct(path, {send_hold.PICTURES_HEADER: "2"}, body, hold) as save:
                    assert isinstance(save, send_hold.DirectSave)
                    save.result = send_hold.HeldResponse(200, "application/json", json.dumps(reply).encode())
                holds.confirm(hold)
                recipient, label = picture_saves.alert_owner(self.root, holds.pictures(hold)["target"])
                if kind in alert_labels:
                    self.assertEqual((recipient, label), (keeper.id if kind == "list" else owner.id, alert_labels[kind]))
                elif kind in ("pending", "delivered"):
                    self.assertEqual((recipient, label), (owner.id, fields["image"]))
                else:
                    self.assertIn(recipient, (owner.id, keeper.id), label)
                self.assertIn(hold, holds.picture_waits())
                for number, content, expected in ((1, data, "stored"), (2, b"", "unreadable")):
                    url = pasted_image.PICTURE_PATH + "?" + urlencode(
                        {"hold": hold, "number": number, "name": f"gate{number}.png"})
                    headers = {"Content-Type": "image/png"}
                    with patch.object(holds, "record_picture", side_effect=OSError("stop before the result")):
                        self.assertEqual(self.held_http("POST", url, content, headers=headers)[0], 503)
                    status, _, response = self.held_http("POST", url, content, headers=headers)
                    self.assertEqual((status, response.get("result")), (200, expected), response)
                    self.assertEqual(self.held_http("POST", url + "x", b"", headers=headers)[2], response)
                self.assertNotIn(hold, holds.picture_waits())
                if kind == "pending":
                    assert answer is not None
                    self.assertEqual(sent.call_count, 0)
                    images.deliver_saved_answer(answer)
                self.assertEqual(sent.call_count, {"pending": 1, "delivered": 3}.get(kind, 2))
                messages = "\n".join(cast(str, call.args[2]) for call in sent.call_args_list)
                for name in ("gate1.png", "gate2.png"):
                    self.assertEqual(messages.count(name), 1, messages)
                if kind == "kill":
                    self.assertEqual(sent.call_args.args[0], f"staff:{owner.id}")
                if kind == "question":
                    view = images.image_review(self.server.delivery_status, image_store.read_record(directory / question))
                    saved, = view.record.get("questions", [])
                    self.assertIn("gate1.png", saved["words"])
                    self.assertIn("gate2.png", saved["words"])
                    self.assertIn("could not read", saved["words"])
