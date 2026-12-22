"""Exercise separate picture sends on a temporary Studio server."""
from __future__ import annotations

import base64
import json
import threading
from http.client import RemoteDisconnected
from pathlib import Path
from typing import cast, final
from unittest.mock import patch
from urllib.parse import quote, urlencode
from uuid import uuid4

from scripts.lib import conf
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import the_list
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import (
    change_page, list_page, new_item_dialog, pasted_image, review_link, review_page, review_submissions, send_hold, serve,
)
from scripts.review_links.review_links_test_support import (
    ReviewLinksServerFixture, capture_sender, setUpModule as setUpModule,
)
from scripts.review_links.server_test_support import started_review_server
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
        rows = [{"id": send_hold.new_hold_id(), "name": name, "number": number, "count": len(names)}
                for number, name in enumerate(names, 1)]
        headers = {send_hold.REQUEST_HEADER: hold, send_hold.PICTURES_HEADER: quote(json.dumps(rows))}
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
            self.assertEqual(self.held_http("POST", f"/send-hold/{hold}/confirm", b"")[0], 200)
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
                for index, (data, media, expected) in enumerate((
                        (base64.b64decode(PNG), "image/png", "stored"),
                        (b"", "image/png", "could not read"),
                        (b"", "image/png", "exceeds"),
                        (b"bmp", "image/bmp", "PNG, JPEG"))):
                    row = rows[index]
                    route = pasted_image.PICTURE_PATH + "?" + urlencode({"hold": hold, "id": row["id"], "name": names[index]})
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
                self.assertEqual(len(the_list.records(keeper.id)), 1)
                with patch.object(send_hold, "result_keep_seconds", return_value=0):
                    restarted.send_holds.expire()
                self.assertFalse(restarted.send_holds.has_hold(hold))
            finally:
                restarted.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)
