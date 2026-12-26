"""Test image registration, the Mockups page, deletes and feedback in private folders."""
from __future__ import annotations

import base64
import builtins
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Buffer, Callable, Iterator
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from functools import partial
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.client import HTTPConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from typing import ClassVar, Literal, cast, override
from unittest.mock import patch
from urllib.parse import SplitResult, parse_qs, urlencode, urlsplit

from scripts.production import list_design, list_records, list_settings, record_store
from scripts.console_text import check as console_text
from scripts.console_text.test_support import ConsoleEditingReviewer, accepting_console_text
from scripts.review_links.browser_test_support import (
    PROBE_SAVE_NOTICE, Chrome, assert_status_states, firefox_probe_results, firefox_until_complete, newer_script_reload_results,
    shared_chrome,
)
from scripts.review_links.test_staff_names import without_role_colors
from scripts.lib import atomic_file, conf, file_lock, process_start
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import review_hold, roster, send_result
from scripts.message.courier_result_test_support import SAVED, SUBMITTED
from scripts.notify import review
from scripts.production import delivery_state, goal, list_exchange, staff, the_list, unrouted_alert
from scripts.review_links.test_page_question import FakeQuestionTransport, question_outcome
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import change_page, console, image_store, images, list_page, page_frame, serve
from scripts.review_links import pasted_image, question_record, review_items, review_submissions, send_hold, settings_page
from scripts.review_links.server_test_support import ReviewLinksTestServer, started_review_server

SEND_MESSAGE = change_page.send_message
PNG = bytes.fromhex('89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c63606060f80f00010401005fe5c34b0000000049454e44ae426082')


class CountedAnswerReader(io.FileIO):
    """Count bytes at the raw file layer for text and binary readers."""

    def __init__(self, path: Path, counts: dict[Path, int]) -> None:
        super().__init__(path, "rb")
        self.path: Path = path
        self.counts: dict[Path, int] = counts

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        data = super().read(size) or b""
        self.counts[self.path] += len(data)
        return data

    @override
    def readall(self) -> bytes:
        data = super().readall()
        self.counts[self.path] += len(data)
        return data

    @override
    def readinto(self, buffer: Buffer, /) -> int | None:
        size = super().readinto(buffer)
        self.counts[self.path] += size or 0
        return size


class ImagesFixture(unittest.TestCase):
    temporary: Path = Path()
    root: Path = Path()
    shot: Path = Path()
    owner: staff.StaffRow | None = None
    mockups_owner: staff.StaffRow | None = None
    sent: list[tuple[str, str, str]] = []
    status: change_page.DeliveryStatus = change_page.DeliveryStatus(Path())

    @override
    def setUp(self) -> None:
        self.temporary = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="images-test-")))
        configuration = self.temporary / "config"
        configuration.mkdir()
        _ = write_config_fixture(configuration / "models.conf")
        _ = write_config_fixture(configuration / "change_review.conf")
        write_session_retries_fixture(configuration)
        settings = configuration / "review_links.conf"
        _ = write_config_fixture(
            settings, "server_port=8765\nmax_chars.image_title=80\n")
        self.root = self.temporary / "snapshots"
        self.status = change_page.DeliveryStatus(self.root)
        # A private showrunner state root keeps server startup recovery off the live List.
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.temporary), "CONF_DIR": str(configuration), "REVIEW_LINKS_ROOT": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1",
            "SHOWRUNNER_STATE_DIR": str(self.temporary / "showrunner-state"),
            "XDG_STATE_HOME": str(self.temporary / "xdg-state"),
            "STAFF_FILE": str(self.temporary / "staff.json"), "USER_ZONE": "America/New_York"})))
        runner = fixture_member("showrunner", name="shot-runner")
        self.owner = fixture_member("unit", name="shot-owner", parent=runner.id)
        self.mockups_owner = fixture_member("unit", name="mockups-owner", parent=runner.id)
        _ = write_config_fixture(configuration / "console.conf",
            "page.images.url=python:scripts.review_links.images:page_url\n"
            + "page.images.items=python:scripts.review_links.images:waiting_images\n"
            + f"page.images.owner={self.mockups_owner.id}\n")
        self.shot = self.temporary / "before.png"
        _ = self.shot.write_bytes(PNG)
        self.sent = []
        self.enterContext(accepting_console_text())
        _ = self.enterContext(patch.object(change_page, "send_message", side_effect=self.capture))
        _ = self.enterContext(patch.object(change_page, "send_question", side_effect=self.capture_question))

    @property
    def mockups_owner_id(self) -> staff.StaffId:
        assert self.mockups_owner is not None
        return self.mockups_owner.id

    def submit(self, body: str) -> None:
        delivery = images.submit(self.root, body, self.status)
        if not isinstance(delivery, images.ImageAnswerSent):
            change_page.deliver(delivery, self.status)

    def feedback_body(self, record: image_store.ImageRecord, feedback: str, action: str = "feedback") -> str:
        token = images.request_token(images.console_token(self.root), record["id"])
        return urlencode({"image": record["id"], "token": token, "feedback": feedback, "action": action})

    def capture(self, recipient: str, sender: str, message: str, **_delivery: str) -> None:
        self.sent.append((recipient, sender, message))

    def capture_question(self, recipient: staff.StaffId, message: str, _message_id: str
                         ) -> tuple[send_result.ConfirmedSendOutcome, str]:
        owner = staff.snapshot().by_id(recipient)
        assert owner is not None
        self.capture(f"staff:{owner.id}", change_page.SENDER, message)
        return question_outcome()

    def owner_id(self) -> staff.StaffId:
        assert self.owner is not None
        return self.owner.id

    def register(self, title: str = "The Images navigation",
                 *, look_for: tuple[str, ...] = ()) -> image_store.ImageRecord:
        return images.register(self.shot, title, self.owner_id(), "Phase console-images", look_for=look_for)

    def configure_list(self) -> staff.StaffRow:
        self.enterContext(patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.temporary / "state")}))
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(self.temporary / "config" / "console.conf", f"page.list.owner={keeper.id}\n")
        return keeper

    def list_item(self) -> tuple[staff.StaffRow, staff.StaffRow, list_records.ListItem]:
        keeper = self.configure_list()
        producer = fixture_member("producer", name="shot-producer")
        item = the_list.add(keeper.id, "Check the picture", owner=keeper.id, source="nate",
                            changes={"producer": producer.id, "state": list_records.ItemState.WORKING,
                                     "marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                                     "needs_me_sentence": "Check the picture."})
        return keeper, producer, item

    def run_firefox(self, handler: type[BaseHTTPRequestHandler], complete: threading.Event, *, timeout: int = 45,
                    release: Callable[[], None] = lambda: None) -> None:
        """Show the probe page in the shared Firefox until complete; release frees held requests before the server stops."""
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            # Join the handlers before the fixture folder is deleted.
            server.daemon_threads = False
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                firefox_until_complete(f"http://127.0.0.1:{server.server_port}/", complete,
                                       window_size=(1200, 900), timeout=timeout)
            finally:
                release()
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)


class ImagesNewsTests(ImagesFixture):
    def pages(self) -> tuple[console.ConsolePage, ...]:
        return tuple(page for page in console.read_pages() if page.identity == "images")

    def test_the_first_visit_records_waiting_images_without_a_new_mark(self) -> None:
        record = self.register()
        self.assertEqual(console.news(self.root, self.pages(), "changes"), ())
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset((record["id"],)))
        seen = cast(dict[str, list[str]], json.loads((self.root / change_page.CONSOLE_FOLDER / console.SEEN_NAME).read_text()))
        self.assertEqual(seen["images"], [record["id"]])

    def test_a_new_image_marks_images_until_the_user_opens_the_page(self) -> None:
        pages = self.pages()
        self.assertEqual(console.news(self.root, pages, "changes"), ())
        _ = self.register()
        self.assertEqual(console.news(self.root, pages, "changes"), ("images",))
        self.assertEqual(console.news(self.root, pages, "images"), ())
        self.assertEqual(console.news(self.root, pages, "changes"), ())

    def test_feedback_and_temporary_change_images_give_no_new_mark(self) -> None:
        pages = self.pages()
        self.assertEqual(console.news(self.root, pages, "changes"), ())
        answered = self.register("Answered image")
        answered["feedback_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        image_store.write_record(images.images_root(self.root) / answered["id"], answered)
        change = image_store.register_change(self.shot)
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset())
        self.assertEqual(console.news(self.root, pages, "changes"), ())
        body = images.render(self.status).decode()
        self.assertNotIn(answered["id"], body)
        self.assertNotIn(change, body)
        waiting = self.register("Waiting image")
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset((waiting["id"],)))
        self.assertIn(waiting["id"], images.render(self.status).decode())
        self.assertEqual(console.news(self.root, pages, "changes"), ("images",))


class ChangeImageTests(ImagesFixture):
    def test_change_images_do_not_appear_on_the_images_page(self) -> None:
        identity = image_store.register_change(self.shot)
        self.assertEqual(images.records(self.root), [])
        self.assertNotIn(identity, images.render(self.status).decode())
        self.assertTrue(image_store.change_image(self.root, identity).startswith("/change-images/"))

    def test_output_registers_a_dark_terminal_image_with_a_private_profile(self) -> None:
        output = self.temporary / "output.txt"
        content = b"$ verify\r\nAll <checks> passed & ready\r"
        _ = output.write_bytes(content)

        def chrome(arguments: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            page = Path(arguments[-1].removeprefix("file://"))
            self.assertIn("All &lt;checks&gt; passed &amp; ready", page.read_text())
            self.assertIn(b"$ verify\nAll &lt;checks&gt; passed &amp; ready\n", page.read_bytes())
            self.assertIn("background:#161b22", page.read_text())
            profile = next(value.split("=", 1)[1] for value in arguments if value.startswith("--user-data-dir="))
            self.assertTrue(Path(profile).is_relative_to(page.parent))
            if "--dump-dom" in arguments:
                self.assertIn("Math.ceil(document.body.getBoundingClientRect().height)", page.read_text())
                return subprocess.CompletedProcess(arguments, 0, "<title>output-size:92</title>", "")
            self.assertIn("--window-size=640,160", arguments)
            shot = next(value.split("=", 1)[1] for value in arguments if value.startswith("--screenshot="))
            _ = Path(shot).write_bytes(PNG)
            return subprocess.CompletedProcess(arguments, 0, "", "")

        with patch("scripts.review_links.image_store.run_process_group", side_effect=chrome) as run:
            identity = image_store.register_output(output)
        self.assertEqual(run.call_count, 2)
        self.assertTrue(image_store.change_image(self.root, identity))
        arguments = cast(list[str], run.call_args.args[0])
        self.assertFalse(Path(arguments[-1].removeprefix("file://")).parent.exists())

        pipe = self.temporary / "output.pipe"
        os.mkfifo(pipe)
        writer = [sys.executable, "-c", "from pathlib import Path; import sys; "
                  + "Path(sys.argv[1]).write_bytes(bytes.fromhex(sys.argv[2]))", str(pipe), content.hex()]
        with subprocess.Popen(writer) as process:
            try:
                with patch("scripts.review_links.image_store.run_process_group", side_effect=chrome):
                    captured = image_store.register_output(pipe)
                _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(process.returncode, 0)
            finally:
                if process.returncode is None:
                    process.terminate()
        self.assertTrue(image_store.change_image(self.root, captured))

    def test_output_sizes_wrapped_lines_with_a_minimum_height_and_a_cap(self) -> None:
        output = self.temporary / "wrapped.txt"
        _ = output.write_text("x" * 300 + "\n" + "short\n" * 5)
        for content, height in ((70, 160), (160, 160), (246, 246), (5000, 4096)):
            with self.subTest(content=content):
                def chrome(arguments: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    self.assertIn("--force-device-scale-factor=1", arguments)
                    if "--dump-dom" in arguments:
                        self.assertIn("--window-size=1440,600", arguments)
                        return subprocess.CompletedProcess(arguments, 0,
                            f"<title>output-size:{content}</title>", "")
                    self.assertIn(f"--window-size=1440,{height}", arguments)
                    shot = next(value.split("=", 1)[1] for value in arguments if value.startswith("--screenshot="))
                    _ = Path(shot).write_bytes(PNG)
                    return subprocess.CompletedProcess(arguments, 0, "", "")

                with patch("scripts.review_links.image_store.run_process_group", side_effect=chrome) as run:
                    identity = image_store.register_output(output)
                self.assertEqual(run.call_count, 2)
                self.assertTrue(image_store.change_image(self.root, identity))


class ImagesTests(ImagesFixture):
    def routes_for(self, *recipients: staff.StaffId) -> tuple[list[staff.StaffId], list[str]]:
        """Route an answer for recipients with no staff row; give the routed recipients and the saved recipients."""
        attempt = cast(image_store.ImageAnswer, cast(object, {"message": "Use a darker border.",
                                                              "recipients": list(recipients), "confirmed": []}))
        saved = cast(image_store.ImageAnswers, cast(object, {"attempts": {"answer-key": attempt}}))
        with patch.object(image_store, "write_answers"):
            routes = images._image_delivery_routes(  # pyright: ignore[reportPrivateUsage]
                self.temporary, saved, attempt, "answer-key", recheck_waits=False)
        return list(routes), list(attempt["recipients"])

    def test_an_answer_with_no_available_recipient_goes_to_the_mockups_page_owner(self) -> None:
        gone, producer = (staff.StaffId("00000000-0000-4000-8000-0000000000d1"),
                          staff.StaffId("00000000-0000-4000-8000-0000000000d2"))
        self.assertEqual(self.routes_for(gone, producer), ([self.mockups_owner_id], [self.mockups_owner_id]))

    def test_an_answer_with_no_route_and_no_page_owner_waits_with_its_recipient(self) -> None:
        gone = staff.StaffId("00000000-0000-4000-8000-0000000000d1")
        with (patch.object(images, "mockups_owner", return_value=staff.StaffId("")),
              patch.object(review_submissions, "page_owner", return_value=review_submissions.PageOwnerUnavailable())):
            self.assertEqual(self.routes_for(gone), ([], [gone]))

    def test_unknown_image_owners_stay_plain(self) -> None:
        record = self.register()
        unknown = record.copy()
        unknown["owner"] = "missing-owner"
        self.assertIn('Unknown session: missing-owner</dd>', images.card(unknown, "private", staff.snapshot(), 2))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_selecting_an_image_at_viewport_top_clears_the_frozen_header(self) -> None:
        _ = self.register()
        owner = self.owner
        assert owner is not None
        page = page_frame.with_owner(images.render(self.status), "images", owner,
                                     staff.StaffSnapshot((owner,)), lambda: "")
        probe = b'''<script>
(async()=>{
 const failures=[];
 try{
  frameElement.style.width='1024px';
  frameElement.style.height='800px';
  const painted=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  document.querySelector('[data-image-layout]').style.minHeight='2400px';
  const target=document.querySelector('[data-images] article');
  const header=document.querySelector('.page-top');
  await painted();
  scrollTo({top:target.getBoundingClientRect().top+scrollY,behavior:'instant'});
  await painted();
  if(Math.abs(target.getBoundingClientRect().top)>=1 || header.getBoundingClientRect().bottom<30 ||
     matchMedia('(prefers-reduced-motion: reduce)').matches){
   throw new Error('The image must start at viewport y=0 under the header with motion enabled.');
  }
  const moved=new Promise(resolve=>{
   const done=()=>{clearTimeout(timer);removeEventListener('scrollend',done);resolve();};
   const timer=setTimeout(done,1500);
   addEventListener('scrollend',done,{once:true});
  });
  document.querySelector('[data-image-groups] a').click();
  await moved;
  await painted();
  const gap=target.getBoundingClientRect().top-header.getBoundingClientRect().bottom;
  if(gap< -1 || gap>5) failures.push('The selected image must clear the header. Gap: '+gap+' px.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        self.assertEqual(firefox_probe_results(page.replace(b'</body>', probe + b'</body>')), [[]])

    def test_only_single_mockups_accept_videos(self) -> None:
        for suffix in (".webm", ".mp4"):
            video = self.temporary / ("demo" + suffix)
            _ = video.write_bytes(b"video")
            owner = self.owner_id()
            with redirect_stdout(StringIO()):
                self.assertEqual(images.main(["register", "--image", str(video), "--title", "Watch the wire",
                                              "--owner", owner, "--phase", "example"]), 0)
            self.assertTrue(list(images.images_root(self.root).glob("*/image" + suffix)))
            with self.assertRaisesRegex(ValueError, "single Mockups"):
                _ = images.register(self.shot, "Pair", owner, "Example", before=video)
            with self.assertRaisesRegex(ValueError, "single Mockups"):
                _ = images.register(video, "Pair", owner, "Example", before=self.shot)
            with self.assertRaisesRegex(ValueError, "single Mockups"):
                _ = images.register(self.shot, "Sequence", owner, "Example", sequence=((self.shot, "One"), (video, "Two")))
            with self.assertRaisesRegex(ValueError, "single Mockups"):
                _ = images.register(video, "Halves", owner, "Example", two_halves=True)
            with self.assertRaisesRegex(ValueError, "single Mockups"):
                _ = image_store.register_change(video)

    def test_register_copies_the_image_into_a_folder_that_the_record_owns(self) -> None:
        record = self.register()
        folder = self.root / image_store.IMAGES_FOLDER / record["id"]
        self.assertEqual(sorted(path.name for path in folder.iterdir()), [image_store.RECORD, "image.png"])
        self.assertEqual((folder / "image.png").read_bytes(), PNG)
        self.assertEqual(image_store.read_record(folder), record)
        self.assertEqual(record["subject"], "Phase console-images")
        self.shot.unlink()
        self.assertEqual(images.records(self.root), [record])
        record_bytes = (folder / image_store.RECORD).read_bytes()
        images.delete(self.root, record["id"])
        self.assertEqual((folder / "image.png").read_bytes(), PNG)
        self.assertEqual((folder / image_store.REMOVED).read_bytes(), b"")
        self.assertEqual((folder / image_store.RECORD).read_bytes(), record_bytes)
        with patch.object(image_store, "read_record", wraps=image_store.read_record) as read:
            self.assertEqual(images.records(self.root), [])
            self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset())
            self.assertNotIn(record["id"].encode(), images.render(self.status))
            read.assert_not_called()
            self.assertEqual(images.records(self.root, include_removed=True), [record])
            read.assert_called_once_with(folder)

    def test_register_refuses_bad_input_and_leaves_no_folder(self) -> None:
        text = self.temporary / "notes.txt"
        _ = text.write_text("not an image")
        cases = ((text, "Cards", self.owner_id(), "use one of"),
                 (self.temporary / "absent.png", "Cards", self.owner_id(), "no such image file"),
                 (self.shot, "  ", self.owner_id(), "one nonempty line"),
                 (self.shot, "Cards\nPanel", self.owner_id(), "one nonempty line"),
                 (self.shot, "Cards", staff.StaffId("absent-owner"), "no staff record"))
        for image, title, owner, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                _ = images.register(image, title, owner, "Change sdlc/C1")
        with self.assertRaisesRegex(ValueError, "Each --look-for value must be one nonempty line."):
            _ = self.register(look_for=("First line\nSecond line",))
        self.assertEqual(list((self.root / image_store.IMAGES_FOLDER).glob("*")) if (self.root / image_store.IMAGES_FOLDER).exists() else [], [])

    def test_register_refuses_a_caption_and_stores_the_revision(self) -> None:
        command = ["register", "--image", str(self.shot), "--owner", self.owner_id(), "--change", "sdlc/C9"]
        errors = StringIO()
        with redirect_stderr(errors):
            self.assertEqual(images.main([*command, "--title", "Read /tmp/proof.png."]), 1)
        self.assertIn("Revise the image caption draft. omit-file-path: /tmp/proof.png", errors.getvalue())
        self.assertEqual(images.records(self.root), [])

        caption = "The larger cards show both labels."
        with redirect_stdout(StringIO()):
            self.assertEqual(images.main([*command, "--title", caption]), 0)
        self.assertEqual([record["title"] for record in images.records(self.root)], [caption])

    def test_register_stores_a_caption_with_six_sentences_on_separate_lines(self) -> None:
        record = images.register(self.shot, "The card shows both labels.", self.owner_id(), "Change sdlc/C9",
                                 look_for=("The date appears first.", "The name appears below the date."),
                                 review_brief={"purpose": "Identify the card.",
                                               "changes": "The card shows the date.",
                                               "decision": "Approve the date position."})
        self.assertEqual(images.records(self.root), [record])

    def test_corrected_caption_skips_only_the_sentence_limit_and_model(self) -> None:
        refused = review.QuestionReviewFailed("", ("Name the card.",))
        with patch.object(review, "review_question", return_value=refused) as reader:
            with self.assertRaisesRegex(ValueError, "Name the card"):
                _ = self.register("Cards")
            with self.assertRaisesRegex(ValueError, 'Replace "On main"'):
                _ = self.register("On main the card shows a date.")
            with self.assertRaisesRegex(ValueError, "omit-file-path: /tmp/card.png"):
                _ = self.register("Read /tmp/card.png.")
            self.assertEqual(images.records(self.root), [])
            record = self.register("The date card", look_for=("Open it. Select a date. Press Save. The card closes.",))
            reader.assert_called_once()
        self.assertEqual(images.records(self.root), [record])

    def test_a_title_limit_refusal_is_the_one_refusal(self) -> None:
        """List 2237: the title limit refusal also gives the review, and the next title that keeps the limit is stored."""
        refused = review.QuestionReviewFailed("", ("Name the card.",))
        with patch.object(review, "review_question", return_value=refused) as reader:
            with self.assertRaises(ValueError) as error:
                _ = images.register(self.shot, "Cards " + "x" * 400, self.owner_id(), "Change sdlc/C9")
            self.assertIn("Put the details in --look-for lines.", str(error.exception))
            self.assertIn("Name the card.", str(error.exception))
            self.assertEqual(images.records(self.root), [])
            record = images.register(self.shot, "The cards show both labels", self.owner_id(), "Change sdlc/C9")
            reader.assert_called_once()
        self.assertEqual(images.records(self.root), [record])

    def test_register_refuses_the_wrong_item_and_the_brief_with_the_model_review(self) -> None:
        title = "Item 585 (no control clears top priority): On main shows a dash"
        with (patch.object(review, "review_question") as reader,
              patch.object(review, "rewrite_console_text") as rewrite,
              self.assertRaises(ValueError) as error):
            _ = images.register(self.shot, title, self.owner_id(), "Change sdlc/C9", list_item="L2929",
                                review_brief={"changes": "A whole-item change has no merge."})
        for word in ("Item 585", "On main", "whole-item", "merge", "what Nate does and sees on the screen"):
            self.assertIn(word, str(error.exception))
        reader.assert_called_once()
        rewrite.assert_not_called()
        self.assertEqual(images.records(self.root), [])

    def test_caption_reader_gets_all_card_lines_together(self) -> None:
        _, _, item = self.list_item()
        title = f"List {item.number} shows the newest picture first"
        after = self.temporary / "after.png"
        _ = after.write_bytes(PNG)
        with patch.object(review, "review_question", return_value=review.QuestionAccepted(title)) as reader:
            _ = images.register(self.shot, title, self.owner_id(), "Change sdlc/C9", list_item=item.id,
                                sequence=((self.shot, "Open the list"), (after, "Select the first picture")),
                                look_for=("The date above the picture",),
                                review_brief={"purpose": "Find the latest picture.", "changes": "Dates appear above pictures.",
                                              "decision": "Approve the date position."})
        reader.assert_called_once()
        self.assertEqual(reader.call_args.kwargs["console_kind"], "image caption")
        self.assertEqual(cast(str, reader.call_args.args[1]).splitlines(), [
            title, "Look for: The date above the picture", "Name: Open the list", "Name: Select the first picture",
            "Purpose: Find the latest picture.", "Changes: Dates appear above pictures.", "Decision: Approve the date position."])

    def test_caption_reader_gets_each_image_layout(self) -> None:
        caption = "Here is the result."
        after = self.temporary / "after.png"
        _ = after.write_bytes(PNG)
        failures = (review.RuleFailure("console-standard-11", caption),
                    review.RuleFailure("console-standard-12", caption))
        def key(layout: str, *paths: Path) -> review.QuestionKey:
            return console_text.draft_key("image-caption", str(self.root / image_store.IMAGES_FOLDER),
                                          self.owner_id(), "", layout, *(str(path.resolve()) for path in paths))

        with patch.object(review, "review_question", return_value=review.QuestionAccepted(caption)) as reader:
            _ = self.register(caption)
            reader.assert_called_once_with(key("single picture", self.shot), caption,
                                           console_kind="image caption", caption_layout="single picture")
            reader.reset_mock()
            _ = images.register(after, caption, self.owner_id(), "Change sdlc/C9", before=self.shot)
            reader.assert_called_once_with(key("before and after pair", after, self.shot), caption,
                                           console_kind="image caption", caption_layout="before and after pair")

        before = images.records(self.root)
        command = ["register", "--image", str(self.shot), "--two-halves", "--owner", self.owner_id(),
                   "--change", "sdlc/C9", "--title", caption]
        errors = StringIO()
        with (patch.object(review, "review_question",
                           return_value=review.QuestionReviewFailed(caption, (), failures)) as reader,
              redirect_stderr(errors)):
            self.assertEqual(images.main(command), 1)
            self.assertEqual(images.records(self.root), before)
            revised = "Both halves show the current layout."
            with redirect_stdout(StringIO()):
                self.assertEqual(images.main([*command[:-1], revised]), 0)
        self.assertRegex(errors.getvalue(), "console-standard-11: .*console-standard-12:")
        reader.assert_called_once_with(key("picture with two halves", self.shot), caption,
                                       console_kind="image caption", caption_layout="picture with two halves")
        self.assertIn(revised, [record["title"] for record in images.records(self.root)])

    def test_register_reports_the_limit_and_length_of_a_long_title(self) -> None:
        errors = StringIO()
        with redirect_stderr(errors):
            code = images.main(["register", "--image", str(self.shot), "--title", "A" * 81,
                                "--owner", self.owner_id(), "--phase", "image-card"])
        self.assertEqual(code, 1)
        self.assertEqual(errors.getvalue(),
                         "images: --title has 81 characters. The limit is 80. Put the details in --look-for lines.\n")
        self.assertFalse(images.images_root(self.root).exists())

    def test_command_stores_the_title_and_look_for_lines_prints_links_and_deletes(self) -> None:
        output = StringIO()
        with redirect_stdout(output):
            code = images.main(["register", "--image", str(self.shot), "--title", "List cards",
                                "--look-for", "The count above the table", "--look-for", " The owner label ",
                                "--owner", self.owner_id(), "--change", "sdlc/C9"])
        self.assertEqual(code, 0)
        record = images.records(self.root)[0]
        stored = cast(dict[str, object], json.loads(
            (images.images_root(self.root) / record["id"] / image_store.RECORD).read_text()))
        self.assertEqual(stored["title"], "List cards")
        self.assertEqual(stored["look_for"], ["The count above the table", "The owner label"])
        self.assertEqual(stored["caption"], "List cards\nLook for:\n- The count above the table\n- The owner label")
        self.assertEqual(record["subject"], "Change sdlc/C9")
        self.assertEqual(output.getvalue().splitlines(), [
            f"registered {record['id']}: http://127.0.0.1:8765/images/{record['id']}/image.png",
            "Image link: http://127.0.0.1:8765/console/?page=images&at.images="
            + f"%2Fconsole%2Fimages.html%23image%3D{record['id']}"])
        errors = StringIO()
        with redirect_stderr(errors):
            self.assertEqual(images.main(["delete", "--id", "000000000000"]), 1)
        self.assertIn("no image 000000000000", errors.getvalue())
        with redirect_stdout(StringIO()):
            self.assertEqual(images.main(["delete", "--id", record["id"]]), 0)
        self.assertEqual(images.records(self.root), [])
        with redirect_stderr(StringIO()) as errors:
            self.assertEqual(images.main(["delete", "--id", record["id"]]), 1)
        self.assertEqual(errors.getvalue(), f"images: no image {record['id']}\n")

    def test_page_lists_oldest_first_with_owner_subject_group_links_and_signed_forms(self) -> None:
        older, newer = self.register("Older shot"), self.register("Newer shot")
        older_folder = self.root / image_store.IMAGES_FOLDER / older["id"]
        older["registered_at"] = (datetime.now(UTC) - timedelta(days=9)).isoformat(timespec="seconds")
        image_store.write_record(older_folder, older)
        settings = self.temporary / "config/review_links.conf"
        _ = write_config_fixture(settings, "card_fade_out_ms=365\ncard_fade_in_ms=725\n")
        with patch.object(conf, "read", wraps=conf.read) as read:
            source = images.render(self.status).decode()
        self.assertEqual(sum(call.args == ("review_links",) for call in read.call_args_list), 1)
        self.assertEqual(source.count(page_frame.BUTTON_STATES), 1)
        self.assertEqual(source.count(page_frame.ZOOM_STYLE), 1)
        self.assertEqual(source.count(page_frame.ZOOM_SCRIPT), 1)
        self.assertEqual(source.count(page_frame.MOTION_SCRIPT), 1)
        self.assertEqual(source.count(page_frame.REFRESH_SCRIPT), 1)
        self.assertRegex(source, r'data-refresh-seconds="[1-9][0-9.]*"')
        self.assertIn('data-card-fade-out-ms="365" data-card-fade-in-ms="725"', source)
        self.assertIn("prefers-reduced-motion: reduce", source)
        self.assertLess(source.index(older["id"]), source.index(newer["id"]))
        self.assertIn('<nav data-image-groups data-page-top-offset aria-label="Image groups"></nav>', source)
        self.assertIn("last.owner === card.dataset.owner", source)
        self.assertIn("link.href = '#' + row.card.id;", source)
        self.assertIn("document.getElementById('image-' + linkedImage())", source)
        self.assertIn(f'<article id="image-{older["id"]}"', source)
        self.assertIn("Newer shot", source)
        self.assertIn("shot-owner (unit)", without_role_colors(source))
        self.assertIn("Phase console-images", source)
        self.assertIn(f'src="/images/{newer['id']}/image.png"', source)
        token = images.request_token(images.console_token(self.root), newer["id"])
        self.assertIn(f'name="token" value="{token}"', source)
        self.assertNotIn('data-image-filter', source)
        self.assertNotIn('image-window', source)
        self.assertNotIn("start.get('show')", source)
        self.assertIn("card.remove();", source)
        self.assertIn("await motion.removeCard(card, apply);", source)
        self.assertIn("const undone = error instanceof SendUndone;", source)
        self.assertIn("showActionFailure(status, message);", source)
        self.assertIn("pageSaveLine(error)", source)
        self.assertIn("new FormData(form, event.submitter)", source)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_page_status_uses_the_real_images_loader(self) -> None:
        older = self.register("Older shot")
        _ = self.register("Newer shot")
        older_folder = self.root / image_store.IMAGES_FOLDER / older["id"]
        older["registered_at"] = (datetime.now(UTC) - timedelta(days=9)).isoformat(timespec="seconds")
        image_store.write_record(older_folder, older)
        source = images.render(self.status).decode()
        self.assertIn('</h1><p class="page-status"', source)
        self.assertLess(source.index('data-page-status '), source.index('<div data-image-layout'))
        assert_status_states(self, source, conf.read("review_links").number("page_refresh_seconds"))

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_updates_keep_zoom_and_feedback_working_after_an_older_script_reloads(self) -> None:
        older = self.register()
        older["registered_at"] = (datetime.now(UTC) - timedelta(days=9)).isoformat(timespec="seconds")
        directory = images.images_root(self.root)
        image_store.write_record(directory / older["id"], older)
        image_store.write_answers(directory, image_store.new_answers(older))
        current = images.render(self.status).decode()
        marker = f'data-script-version="{images.SCRIPT_VERSION}"'
        self.assertEqual(current.count(marker), 1)
        probe = """<script>
(async () => {
 const wait = ms => new Promise(done => setTimeout(done, ms));
 const report = failures => fetch('/results', {method: 'POST', body: JSON.stringify(failures)});
 const list = () => document.querySelector('[data-images]');
 if (document.querySelector('[data-page-status]').dataset.scriptVersion === 'older-script') {
  document.dispatchEvent(new Event('visibilitychange'));
  await wait(5000);
  await report(['an update from a newer script did not reload the page']);
  return;
 }
 const failures = [], check = (ok, text) => { if (!ok) failures.push(text); };
 const before = list();
 document.dispatchEvent(new Event('visibilitychange'));
 for (let step = 0; step < 100 && list() === before; step++) await wait(20);
 check(list() !== before, 'the update puts in a new list');
 const card = list().querySelector('article');
 check(!document.querySelector('[data-image-filter], #image-window'), 'the page has no age filter');
 check(!card.hidden && Date.now() - Date.parse(card.querySelector('time').dateTime) > 7*86400000,
       'the image older than seven days stays visible after an update');
 const link = card.querySelector('a[data-image-zoom]');
 const zoom = document.querySelector('[data-image-zoom-dialog]');
 link.click();
 check(zoom.open, 'a plain click opens the zoom after the list changes');
 check(document.activeElement === zoom, 'the zoom takes focus');
 check(zoom.getAttribute('role') === 'dialog' && zoom.getAttribute('aria-modal') === 'true', 'the zoom is modal');
 check(zoom.getAttribute('aria-label') === link.querySelector('img').alt, 'the image names the zoom');
 await zoom.querySelector('img').decode();
 check(zoom.querySelector('img').getBoundingClientRect().width === 1, 'the zoom keeps the natural size limit');
 zoom.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true}));
 check(!zoom.open && document.activeElement === link, 'Escape closes the zoom and returns focus');
 for (const modified of [{shiftKey:true}, {ctrlKey:true}, {metaKey:true}, {altKey:true}, {button:1}]) {
  let allowed = false;
  const stopNavigation = event => {allowed = !event.defaultPrevented; event.preventDefault();};
  document.addEventListener('click', stopNavigation, {once:true});
  link.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, ...modified}));
  check(allowed && !zoom.open, 'modified clicks keep the link action');
 }
 link.click();
 const level = () => zoom.querySelector('[data-image-zoom-level]').textContent;
 const tool = name => zoom.querySelector(`[data-image-zoom-tool="${name}"]`);
 check(level() === 'Fit' && tool('smaller').disabled && !tool('larger').disabled, 'the zoom opens at Fit');
 check(tool('open').href === link.href && tool('open').target === '_blank', 'the zoom opens the image in a new tab');
 zoom.querySelector('img').click();
 check(zoom.open && level() === '1.5×' && !tool('smaller').disabled, 'an image click magnifies one step');
 for (let step = 0; step < 5; step++) tool('larger').click();
 check(level() === '4×' && tool('larger').disabled && document.activeElement === zoom,
       'the steps end at 4x and the turned off tool returns focus to the zoom');
 zoom.dispatchEvent(new KeyboardEvent('keydown', {key:'-', bubbles:true, cancelable:true}));
 check(level() === '3×', 'the - key makes the image smaller');
 tool('close').click();
 check(!zoom.open && document.activeElement === link, 'the close tool closes the zoom and returns focus');
 link.click();
 check(level() === 'Fit', 'the zoom opens at Fit again');
 zoom.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true}));
 link.click();zoom.click();
 check(!zoom.open, 'a backdrop click closes the zoom');
 link.click();zoom.dispatchEvent(new Event('cancel', {cancelable:true}));
 check(!zoom.open, 'the native cancel event closes the zoom');
 const actions = [['approved', ''], ['feedback', 'Too dark.'],
                  ['question', 'Which check passed?'], ['feedback', 'Please retry.']];
 for (const [action, words] of actions) {
  const previous = list();
  const form = previous.querySelector('form');
  form.elements.feedback.value = words;
  form.elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
  form.requestSubmit(form.querySelector(`button[value="${action}"]`));
  for (let step = 0; step < 100 && list() === previous; step++) await wait(20);
  check(list() !== previous, action + ' refreshes the cards after the POST');
  check(!form.isConnected, action + ' replaces the old form');
  check(list().querySelector('article')?.id === card.id, action + ' shows the card that the server kept');
  if (words !== 'Please retry.') {
   const status = list().querySelector('[data-image-status]');
   check(status.hidden && !status.textContent, action + ' leaves no action status.');
  }
 }
 const restored = list().querySelector('form');
 check(restored.elements.feedback.value === 'Please retry.', 'failed feedback keeps its draft');
 check(restored.querySelector('[data-image-status]').textContent.startsWith('The owner is unavailable.'),
       'failed feedback keeps its status');
 const fetchPage = window.fetch.bind(window);
 let failedRefresh = false, holdNextRefresh = false, oldRefreshReady = false, oldRefreshReleased = false;
 let releaseOldRefresh;
 const holdOldRefresh = new Promise(resolve => {releaseOldRefresh = resolve;});
 window.fetch = async (path, options) => {
  const isRefresh = path === location.pathname && options?.cache === 'no-store';
  const hold = isRefresh && holdNextRefresh;
  if (hold) holdNextRefresh = false;
  const response = await fetchPage(path, options);
  if (isRefresh && !response.ok) setTimeout(() => {failedRefresh = true;}, 0);
  if (!hold) return response;
  const body = await response.text();
  oldRefreshReady = true;
  await holdOldRefresh;
  setTimeout(() => {oldRefreshReleased = true;}, 0);
  return {ok: response.ok, text: async () => body};
 };
 const submitFeedback = words => {
  const form = list().querySelector('form');
  form.elements.feedback.value = words;
  form.elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
  form.requestSubmit(form.querySelector('button[value="feedback"]'));
 };
 submitFeedback('Retry after refresh fails.');
 for (let step = 0; step < 100 && !failedRefresh; step++) await wait(20);
 check(failedRefresh, 'the refresh after refused feedback fails');
 check(restored.elements.feedback.value === 'Retry after refresh fails.', 'both failures keep the draft');
 check(restored.querySelector('[data-image-status]').textContent.startsWith('The owner is unavailable.'),
       'both failures keep the POST error');
 holdNextRefresh = true;
 submitFeedback('Keep until next feedback.');
 for (let step = 0; step < 100 && !oldRefreshReady; step++) await wait(20);
 check(oldRefreshReady, 'the older refresh has a page with the card');
 const previous = list();
 const departingForm = previous.querySelector('form');
 const feedbackButton = departingForm.querySelector('button[value="feedback"]');
 submitFeedback('Routine feedback.');
 const departingCard = departingForm.closest('article');
 // List 3134: the card leaves at the press, and the send runs after it.
 check(!departingCard.getClientRects().length, 'The card leaves at the press.');
 check([...departingForm.querySelectorAll('button')].every(button => button.disabled),
       'The card disables all form buttons while the send runs.');
 feedbackButton.click();
 departingForm.requestSubmit(feedbackButton);
 for (let step = 0; step < 100 && list() === previous; step++) await wait(20);
 check(list() !== previous, 'routine feedback refreshes the list');
 check(!list().querySelector('article'), 'routine feedback leaves the card absent');
 releaseOldRefresh();
 for (let step = 0; step < 100 && !oldRefreshReleased; step++) await wait(20);
 check(oldRefreshReleased && !list().querySelector('article'), 'the older refresh cannot restore the card');
 const updated = list();
 document.dispatchEvent(new Event('visibilitychange'));
 for (let step = 0; step < 100 && list() === updated; step++) await wait(20);
 check(list() !== updated && !list().querySelector('article'), 'A later refresh still replaces the list.');
 check(list() !== null && location.pathname === '""" + images.PAGE_PATH + """', 'the page stays after Send Feedback');
 await report(failures);
})().catch(error => fetch('/results', {method:'POST', body:JSON.stringify([String(error)])}));
</script>"""
        gets: list[str] = []
        posts: list[dict[str, list[str]]] = []
        reports: list[str] = []
        results: list[list[str]] = []
        probe_complete = threading.Event()
        fixture = self

        class BrowserProbe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/probe-complete":
                    # Keep Firefox alive until the asynchronous checks report their result.
                    if not probe_complete.wait(20):
                        self.send_error(504, "The browser checks did not complete.")
                        return
                    self.send_response(204)
                    self.end_headers()
                    return
                if self.path == "/":
                    # A frame holds the page, as in the console, so its reload does not end the screenshot load.
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    _ = self.wfile.write(f'<iframe src="{images.PAGE_PATH}" width="1100" height="800"></iframe>'
                                         .encode() + b'<img src="/probe-complete" alt="" hidden>')
                    return
                if self.path.endswith("/image.png"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    _ = self.wfile.write(PNG)
                    return
                if self.path != images.PAGE_PATH:
                    self.send_error(404)
                    return
                gets.append(self.path)
                words = posts[-1]["feedback"][0] if posts else ""
                if words == "Retry after refresh fails.":
                    self.send_error(503, "The list is unavailable.")
                    return
                if len(gets) == 1:
                    page = current.replace(marker, 'data-script-version="older-script"')
                elif words == "Routine feedback.":
                    page = images.render(fixture.status).decode()
                else:
                    page = current
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                _ = self.wfile.write(page.replace("</body>", probe + "</body>").encode())

            def do_POST(self) -> None:
                payload = self.rfile.read(int(self.headers["Content-Length"])).decode()
                if self.path == "/results":
                    results.append(cast(list[str], json.loads(payload)))
                    probe_complete.set()
                    self.send_response(204)
                    self.end_headers()
                    return
                if self.path.endswith("/confirm") or probe_complete.is_set():
                    # The shared Firefox closes the tab after the checks; the page then sends its held feedback.
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    _ = self.wfile.write(b"{}")
                    return
                fields = parse_qs(payload, keep_blank_values=True)
                if self.path == page_frame.PAGE_SAVE_REPORT_PATH:
                    reports.append(fields["outcome"][0])
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    _ = self.wfile.write(json.dumps(PROBE_SAVE_NOTICE).encode())
                    return
                posts.append(fields)
                words = fields["feedback"][0]
                refused = words in ("Please retry.", "Retry after refresh fails.", "Keep until next feedback.")
                if words == "Routine feedback.":
                    fixture.submit(payload)
                self.send_response(400 if refused else 200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                receipt = ({"reason": "The owner is unavailable.", "code": send_hold.StoreError.code} if refused
                           else {"state": "done"})
                _ = self.wfile.write(json.dumps(receipt).encode())

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        self.run_firefox(BrowserProbe, probe_complete, release=probe_complete.set)
        self.assertEqual(results, [[]], "The browser must complete every check without a failure.")
        self.assertEqual(reports, [], "A refusal shows its reason without a second report.")
        self.assertEqual(len(gets), 12, "Load, update, reload, update, one refresh per POST, and the later update.")
        self.assertEqual([(post["action"], post["feedback"]) for post in posts], [
            (["approved"], [""]), (["feedback"], ["Too dark."]),
            (["question"], ["Which check passed?"]), (["feedback"], ["Please retry."]),
            (["feedback"], ["Retry after refresh fails."]), (["feedback"], ["Keep until next feedback."]),
            (["feedback"], ["Routine feedback."]),
        ])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_an_open_page_reloads_for_a_newer_script_after_a_visible_edit_or_save_ends(self) -> None:
        _ = write_config_fixture(self.temporary / "config/review_links.conf", "page_request_timeout_seconds=5\n")
        for caption in ("First shot", "Second shot", "Third shot"):
            _ = self.register(caption)
        current = images.render(self.status).decode()
        self.assertEqual(current.count(f'data-script-version="{images.SCRIPT_VERSION}"'), 1)
        newer = "(url,options)=>options?.cache==='no-store' ? Promise.resolve({ok:true,text:async()=>NEWER_PAGE}) : undefined"
        newer = newer.replace("NEWER_PAGE", json.dumps(current.replace(images.SCRIPT_VERSION, "newer-script"))
                              .replace("</", "<\\/"))
        place = "scrollTo({top:120,behavior:'instant'});"
        field = "document.querySelectorAll('[data-images] textarea')[1]"
        with self.subTest(hold="a visible draft"):
            self.assertEqual(newer_script_reload_results(
                current, newer=newer, place=place, start=f"type({field},'typed words');",
                end=f"type({field},'');"), [[]])
        with self.subTest(hold="none, for a hidden draft"):
            self.assertEqual(newer_script_reload_results(
                current, newer=newer, place=place, holds=False,
                start=f"type({field},'typed words');{field}.closest('article').hidden=true;"), [[]])
        with self.subTest(hold="an Approved save that never answers"):
            # The last card leaves and comes back below the viewport, so the scroll place stays.
            save = ("const form=[...document.querySelectorAll('[data-images] form[data-image-form]')].at(-1);"
                    + "form.requestSubmit(form.querySelector('[value=\"approved\"]'));")
            self.assertEqual(newer_script_reload_results(
                current, newer=newer, place=place, start=save, saves=True), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_undo_returns_the_card_and_says_edit_and_send_again(self) -> None:
        _ = self.register()
        owner = self.owner
        assert owner is not None
        name = "Shot owner " + "W" * 80
        members = staff.StaffSnapshot((replace(owner, name=name),))
        probe = r"""<script>
(async () => {
 const failures = [], check = (ok, text) => { if (!ok) failures.push(text); };
 const realFetch = window.fetch.bind(window), host = window.top.document, posts = [];
 let approval;
 const until = async (test, label) => {
  const end = performance.now() + 8000;
  while (!test()) {
   if (performance.now() > end) throw new Error(label);
   await new Promise(resolve => setTimeout(resolve, 20));
  }
 };
 window.fetch = async (path, options = {}) => {
  if (String(path).endsWith('/undo')) return Response.json({outcome: 'undone'});
  if (String(path).endsWith('/confirm')) return Response.json({});
  if (String(path).startsWith('/send-hold/'))
   return Response.json({reason: 'The image send failed.'}, {status: 400, headers: {'X-Send-Hold-Outcome':'result'}});
  if (options.method !== 'POST') return new Promise(() => {});
  posts.push(new URLSearchParams(options.body));
  return Response.json({hold: 'a'.repeat(24), seconds: 30}, {status: 202, headers: {'X-Send-Hold': 'held'}});
 };
 try {
  const card = document.querySelector('[data-images] article'), form = card.querySelector('form');
  const status = form.querySelector('[data-image-status]');
  const group = () => document.querySelector('[data-image-groups] a[href="#' + card.id + '"]');
  form.elements.feedback.value = 'Too dark.';
  form.elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
  const view = host.defaultView;
  check(view.innerWidth === 390 && view.matchMedia('(prefers-color-scheme: dark)').matches,
        'The browser uses the phone width and dark theme.');
  for (const action of ['feedback', 'approved', 'question']) {
   const send = form.querySelector('button[value="' + action + '"]');
   const receiver = send.getAttribute('aria-label')?.slice(send.textContent.length + 2);
   const delivered = action === 'question' ? __OWNER__ : __ANSWER_RECEIVERS__;
   form.requestSubmit(send);
   await until(() => host.querySelector('[data-send-undo] button'), 'The Undo toast did not show.');
   const toast = host.querySelector('[data-send-undo]'), text = toast.querySelector('span');
   check(!card.getClientRects().length && !group(), 'The card and its group leave when the toast appears.');
   check(!document.querySelector('[data-empty]').hidden, 'The empty message shows when the last card is held.');
   const button = toast.querySelector('button'), box = toast.getBoundingClientRect();
   const notice = action === 'question' ? 'Sent to ' + delivered + '.' : 'Sending.';
   check(text.textContent === notice && button.textContent === 'Undo',
         'The toast offers Undo before feedback has a result.');
   if (action === 'approved')
    approval = {body:posts.at(-1).toString(),receiver,toast:text.textContent};
   check(box.left >= 0 && box.right <= view.innerWidth && button.getBoundingClientRect().right < box.right,
         'The phone viewport shows the toast and its button.');
   const style = view.getComputedStyle(text);
   check(view.getComputedStyle(toast).backgroundColor === 'rgb(20, 27, 40)' &&
         style.color === 'rgb(228, 234, 244)', 'The toast uses its dark colors.');
   button.click();
   await until(() => status.textContent === 'Undone. Edit and send again.', 'The card did not say Undone.');
   check(card.isConnected && form.elements.feedback.value === 'Too dark.', 'After Undo the card returns with its words.');
   check(card.getClientRects().length && group() && document.activeElement === form.elements.feedback,
         'Undo shows the card and focuses its feedback field.');
  }
  check(posts.map(post => post.get('action')).join(',') === 'feedback,approved,question', 'Undo sends nothing more.');
  form.requestSubmit(form.querySelector('[value="question"]'));
  await until(() => host.querySelector('[data-send-undo] button'), 'The next Undo toast did not show.');
  host.querySelector('[data-send-undo]').getAnimations()[0].finish();
  await until(() => status.textContent.startsWith('The image send failed.'), 'The card did not show the failure.');
  check(card.getClientRects().length && group() && form.elements.feedback.value === 'Too dark.',
        'A failed send restores the card, its group and its words.');
  // The browser stores no copy of the last save.
  const store = Storage.prototype.setItem;
  Storage.prototype.setItem = function(key, value) {
   if (key.startsWith('console-save:')) throw new DOMException('Full', 'QuotaExceededError');
   store.call(this, key, value);
  };
  const last = form.querySelector('[value="question"]'), wait = form.querySelector('[data-save-wait]');
  await until(() => !last.disabled && !host.querySelector('[data-send-undo] button'), 'The failed send did not end.');
  form.requestSubmit(last);
  await until(() => host.querySelector('[data-send-undo] button'), 'The last Undo toast did not show.');
  check(!wait.hidden && wait.textContent === 'Sending your words. Keep this page open.', 'The wait has the save line.');
  host.querySelector('[data-send-undo] button').click();
  check(card.getClientRects().length && wait.hidden && !wait.textContent, 'The save line goes away at the press on Undo.');
  await until(() => status.textContent === 'Undone. Edit and send again.', 'The card did not say Undone after the wait.');
 } catch (error) {
  failures.push(String(error));
 }
 if (__LINKED__) failures.push(JSON.stringify(approval));
 await realFetch('/results', {method: 'POST', body: JSON.stringify(failures)});
})();
</script>"""
        with patch.object(staff, "snapshot", return_value=members):
            page = images.render(self.status).decode()
        page = page.replace("</body>", probe.replace("__OWNER__", json.dumps(name)).replace("__LINKED__", "false").replace(
            "__ANSWER_RECEIVERS__", json.dumps(name)) + "</body>")
        self.assertEqual(firefox_probe_results(page.encode(), window_size=(390, 860), dark=True), [[]])

        images.delete(self.root, images.records(self.root)[0]["id"])
        keeper, producer, item = self.list_item()
        self.assertNotEqual(keeper.id, producer.id)
        record = images.register(self.shot, "Check the List picture", owner.id, "Phase console-images", list_item=item.id)
        named_owner, = members.rows
        members = staff.StaffSnapshot((named_owner, keeper, producer))
        with patch.object(staff, "snapshot", return_value=members):
            page = images.render(self.status).decode()
        page = page.replace("</body>", probe.replace("__OWNER__", json.dumps(name)).replace("__LINKED__", "true").replace(
            "__ANSWER_RECEIVERS__", json.dumps(f"{name} and {producer.name}")) + "</body>")
        result, = firefox_probe_results(page.encode(), window_size=(390, 860), dark=True)
        *failures, captured = result
        self.assertEqual(failures, [])
        approval = cast(dict[str, str], json.loads(captured))
        fields = parse_qs(approval["body"])
        self.assertEqual(fields["image"], [record["id"]])
        self.assertEqual(fields["producer"], [producer.id])
        with patch.object(staff, "snapshot", return_value=members):
            self.submit(approval["body"])
        names = {f"staff:{member.id}": member.name for member in members.rows}
        receivers = [names[recipient] for recipient, _, message in self.sent if "Too dark." in message]
        self.assertIn(producer.name, receivers)
        self.assertEqual(approval["receiver"], " and ".join(receivers))
        self.assertEqual(approval["toast"], "Sending.")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_an_open_page_reloads_after_rollback_to_a_script_without_snapshot_order(self) -> None:
        _ = self.register()
        current = images.render(self.status).decode().replace('<body>', '<body style="min-height:1800px">', 1)
        rolled_back = re.sub(r' data-snapshot-(sequence|generation)="[^"]+"', '', current)
        rolled_back = rolled_back.replace(images.SCRIPT_VERSION, 'older-script')
        newer = "(url,options)=>options?.cache==='no-store' ? Promise.resolve(new Response(OLD_PAGE)) : undefined"
        newer = newer.replace('OLD_PAGE', json.dumps(rolled_back).replace('</', '<\\/'))
        self.assertEqual(newer_script_reload_results(current, newer=newer, holds=False, start='', place=(
            "scrollTo({top:120,behavior:'instant'});"
        )), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_answer_post_timeout_rejects_snapshots_from_before_admission(self) -> None:
        # Send Feedback takes the same timeout path as Approved (List 823).
        for action in ("approved", "feedback"):
            identity = self.register()["id"]
            with self.subTest(action=action):
                self.check_answer_post_timeout(identity, action)
            images.delete(self.root, identity)

    def check_answer_post_timeout(self, identity: str, action: str) -> None:
        initial = images.render(self.status).decode()
        stale = images.render(self.status).decode()
        released = images.render(self.status).decode()
        probe = r"""<script>
(async()=>{
 const failures=[],realFetch=window.fetch.bind(window);
 const frames=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const list=()=>document.querySelector('[data-images]');
 const card=()=>list().querySelector('article');
 const approval=()=>card()?.querySelector('[value="ACTION"]');
 const staleRead=Promise.withResolvers(),releaseRead=Promise.withResolvers();
 let posts=0,reads=0,request='';
 window.fetch=async(path,options={})=>{
  if(path.endsWith('/confirm')) return Response.json({});
  if(options.method==='POST'){
   posts++;
   if(posts>1){
    if(request!==new Headers(options.headers).get('X-Undo-Request')) failures.push('The retry changed the request ID.');
    return Response.json({reason:'Missing',keep_seconds:2592000},{status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
   }
   request=new Headers(options.headers).get('X-Undo-Request');
   options.signal.throwIfAborted();
   return new Promise((_,reject)=>options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true}));
  }
  const query=new URL(path,location.href).searchParams;
  if(++reads===1){staleRead.resolve();return new Response(STALE_PAGE);}
  releaseRead.resolve();
  const generation=document.querySelector('[data-page-status]').dataset.snapshotGeneration;
  if(!query.getAll('after-answer').includes(request+'@'+generation))
   failures.push('The snapshot does not ask about the timed-out approval and its server.');
  return new Response(RELEASED_PAGE.replace('APPROVAL_ID',request));
 };
 try{
  list().dataset.requestTimeoutSeconds='0.05';
  const field=card().querySelector('textarea');
  field.value='Keep these words.';
  field.dispatchEvent(new Event('input',{bubbles:true}));
  approval().click();
  await staleRead.promise;
  await frames();
  if(card()?.getClientRects().length || approval()?.disabled===false)
   failures.push('A snapshot made before approval admission shows or enables the card.');
  approval()?.click();
  if(posts!==2) failures.push('Only the original and its retry can send.');
  document.dispatchEvent(new Event('visibilitychange'));
  await releaseRead.promise;
  await frames();
  if(approval()?.disabled!==false || card().querySelector('textarea').value!=='Keep these words.')
   failures.push('A snapshot that follows the refused approval restores the card and its words.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        self.assertIn(f'data-image="{identity}"', stale)
        probe = probe.replace('ACTION', action)
        released = released.replace('data-handled-answers=""', 'data-handled-answers="APPROVAL_ID"', 1)
        for key, value in (('STALE_PAGE', stale), ('RELEASED_PAGE', released)):
            probe = probe.replace(key, json.dumps(value).replace('</', '<\\/'))
        self.assertEqual(firefox_probe_results(initial.replace('</body>', probe + '</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_approval_timeout_keeps_the_card_hidden_until_the_server_releases_it(self) -> None:
        identity = self.register()["id"]
        initial = images.render(self.status).decode()
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode({"image": identity, "token": token, "action": "approved"}).encode()
        held = images.render(self.status, held_bodies=lambda: (body,)).decode()
        released = images.render(self.status).decode()
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const realFetch=window.fetch.bind(window);
 const list=()=>document.querySelector('[data-images]');
 const changed=previous=>new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   if(!previous.isConnected){observer.disconnect();resolve();}
  });
  observer.observe(previous.parentElement,{childList:true});
 });
 const checking=Promise.withResolvers(),snapshot=Promise.withResolvers();
 const cardVisible=()=>list().querySelector('article').getClientRects().length;
 let reads=0,posts=0,results=0,request='';
 window.fetch=async(path,options={})=>{
  if(path.endsWith('/confirm')) return Response.json({});
  if(String(path).startsWith('/send-hold/')){
   if(++results===2){
    check(!cardVisible() && document.querySelector('[value=approved]').disabled,'Keep the card hidden until the result arrives.');
    return Response.json({reason:'Returned',keep_seconds:2592000},{status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
   }
   const {signal}=options;
   signal.throwIfAborted();
   return new Promise((_,reject)=>signal.addEventListener('abort',()=>reject(signal.reason),{once:true}));
  }
  if(options.method==='POST'){
   posts++;
   if(posts===2){
    check(new Headers(options.headers).get('X-Undo-Request')===request,'A missing hold keeps its request ID.');
    return Response.json({reason:'Returned',keep_seconds:2592000},{status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
   }
   request=new Headers(options.headers).get('X-Undo-Request');
   return Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  reads++;
  if(reads===1){checking.resolve();return snapshot.promise;}
  return new Response(RELEASED_PAGE.replace('APPROVAL_ID',request));
 };
 try{
  const first=list(),card=first.querySelector('article'),form=card.querySelector('form');
  first.dataset.requestTimeoutSeconds='0.05';
  form.elements.feedback.value='Keep my words.';
  form.elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
  const approval=form.querySelector('[value="approved"]');
  approval.click();
  const end=performance.now()+8000;
  while(!window.top.document.querySelector('[data-send-undo]')?.getAnimations().length){
   if(performance.now()>end) throw new Error('The Undo toast did not show.');
   await new Promise(resolve=>setTimeout(resolve,20));
  }
  window.top.document.querySelector('[data-send-undo]').getAnimations()[0].finish();
  await checking.promise;
  if(card.getClientRects().length || !approval.disabled)
   throw new Error('The timeout shows or enables the old card while the snapshot is pending.');
  approval.click();
  check(posts===2 && results===2,'Only the missing hold repeats the POST.');
  const during=changed(first);
  snapshot.resolve(new Response(HELD_PAGE));
  await during;
  check(!list().querySelector('form'),'The active hold snapshot has no image form.');
  const after=changed(list());
  document.dispatchEvent(new Event('visibilitychange'));
  await after;
  const restored=list().querySelector('form');
  check(restored.elements.feedback.value==='Keep my words.','The released card keeps the draft.');
  check(!restored.querySelector('[value="approved"]').disabled,'The released card enables approval.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        probe = probe.replace("HELD_PAGE", json.dumps(held).replace("</", "<\\/"))
        released = released.replace('data-handled-answers=""', 'data-handled-answers="APPROVAL_ID"', 1)
        probe = probe.replace("RELEASED_PAGE", json.dumps(released).replace("</", "<\\/"))
        self.assertEqual(firefox_probe_results(initial.replace("</body>", probe + "</body>").encode()), [[]])

    def test_register_links_both_runs_and_finishes_only_the_current_design(self) -> None:
        keeper = self.configure_list().id
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        item = the_list.add(keeper, "Check the picture", owner=keeper, source="nate",
                            changes={"state": list_records.ItemState.NEW, "item_type": list_records.ItemType.BUG},
                            mockup=list_design.MockupChoice.FIRST)
        _ = the_list.take_design(keeper, item.id, keeper, "old")
        active = the_list.restart_design(keeper, item.id, keeper, "old", "current")
        for run, view in (("old", "old"), ("current", "current"), ("old", "current")):
            with redirect_stdout(StringIO()):
                self.assertEqual(images.main([
                    "register", "--image", str(self.shot), "--title", f"Show the {view} view",
                    "--owner", self.owner_id(),
                    "--phase", "console-images", "--list-item", item.id, "--design-run", run,
                ]), 0)
            design = list_records.load(keeper, item.id).design
            if view == "old":
                self.assertEqual(design, active.design)
            else:
                self.assertIsInstance(design, list_records.DesignReady)
            if run == "current":
                self.assertEqual([record.get("list_item") for record in images.records(self.root)], [item.id, item.id])
        self.assertEqual([record.get("list_item") for record in images.records(self.root)], [item.id] * 3)

    def test_design_write_failure_keeps_the_picture_and_gives_a_retry(self) -> None:
        keeper = self.configure_list().id
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        item = the_list.add(keeper, "Review the picture", owner=keeper, source="nate",
                            changes={"state": list_records.ItemState.NEW, "item_type": list_records.ItemType.FEATURE},
                            mockup=list_design.MockupChoice.FIRST)
        active = the_list.take_design(keeper, item.id, keeper, "first")
        output, errors = StringIO(), StringIO()
        with (redirect_stdout(output), redirect_stderr(errors),
              patch.object(record_store.NumberedRecords, "write", side_effect=OSError("Disk full"))):
            result = images.main(["register", "--image", str(self.shot), "--title", "Show the first view",
                                  "--owner", self.owner_id(), "--phase", "console-images",
                                  "--list-item", item.id, "--design-run", "first"])
        self.assertEqual(result, 1)
        picture, = images.records(self.root)
        self.assertEqual(picture.get("list_item"), item.id)
        self.assertIn(f"registered {picture['id']}", output.getvalue())
        self.assertIn("Disk full", errors.getvalue())
        self.assertIn(f"design-ready --id {item.id} --run first --keeper {keeper}", errors.getvalue())
        self.assertEqual(list_records.load(keeper, item.id).design, active.design)

    def test_register_keeps_the_picture_when_design_cannot_start(self) -> None:
        keeper = self.configure_list().id
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        item = the_list.add(keeper, "Review the picture", owner=keeper, source="nate",
                            changes={"state": list_records.ItemState.WORKING, "item_type": list_records.ItemType.BUG})
        command = ["register", "--image", str(self.shot), "--owner", self.owner_id(),
                   "--phase", "console-images", "--list-item", item.id, "--title"]
        output = StringIO()
        with (redirect_stdout(output), redirect_stderr(output),
              patch.object(record_store.NumberedRecords, "write", side_effect=OSError("Disk full"))):
            self.assertEqual(images.main([*command, "Show the first view"]), 0)
        picture, = images.records(self.root)
        self.assertEqual((self.root / image_store.IMAGES_FOLDER / picture["id"] / "image.png").read_bytes(), PNG)
        self.assertIn(f"registered {picture['id']}", output.getvalue())
        self.assertEqual(output.getvalue().splitlines()[-1], f"images: {item.id}: Disk full")
        with redirect_stdout(StringIO()):
            self.assertEqual(images.main([*command, "Show the second view"]), 0)
        saved = list_records.load(keeper, item.id)
        self.assertIs(list_records.shown_step(saved), list_records.WorkStep.DESIGN)
        self.assertEqual([row.what.worker for row in saved.log if isinstance(row.what, list_records.StepStarted)
                          and row.what.step is list_records.WorkStep.DESIGN], [self.owner_id()])

    def test_register_command_saves_and_shows_the_brief_above_the_picture(self) -> None:
        _, _, item = self.list_item()
        title = "Group the pictures so the latest review is easier to find"
        with redirect_stdout(StringIO()):
            self.assertEqual(images.main([
                "register", "--image", str(self.shot), "--title", title, "--owner", self.owner_id(),
                "--phase", "console-images", "--list-item", item.id, "--purpose", " Find the latest review. ",
                "--changes", "Group <pictures> by date.", "--decision", "Approve the group names.",
            ]), 0)
        record, = images.records(self.root)
        self.assertEqual(record.get("review_brief"), {
            "purpose": "Find the latest review.",
            "changes": "Group <pictures> by date.",
            "decision": "Approve the group names.",
        })
        card = images.card(record, "token", staff.snapshot(), 3)
        before_picture = card.split("<img", 1)[0]
        self.assertIn(
            f'<h2 class="image-title image-title-with-brief">{title}</h2>'
            + f'<p class="image-list-item">List {item.number} · {item.title}</p>'
            + '<dl class="image-review-brief">'
            + '<div><dt>What is this for?</dt><dd>Find the latest review.</dd></div>'
            + '<div><dt>What changes?</dt><dd>Group &lt;pictures&gt; by date.</dd></div>'
            + '<div><dt>What do you decide?</dt><dd>Approve the group names.</dd></div></dl>',
            before_picture,
        )

    def test_card_skips_each_blank_or_missing_answer(self) -> None:
        _, _, item = self.list_item()
        legacy = images.register(self.shot, "Earlier picture", self.owner_id(), "Phase console-images",
                                 list_item=item.id)
        partial = images.register(self.shot, "Group the pictures to show the latest review", self.owner_id(),
                                  "Phase console-images", list_item=item.id,
                                  review_brief={"purpose": "Find the latest review.", "changes": " "})
        self.assertNotIn("review_brief", legacy)
        self.assertEqual(partial.get("review_brief"), {"purpose": "Find the latest review."})
        old_card = images.card(legacy, "token", staff.snapshot(), 3)
        self.assertNotIn('class="image-review-brief"', old_card)
        self.assertNotIn('class="image-list-item"', old_card)
        partial_card = images.card(partial, "token", staff.snapshot(), 3)
        self.assertIn("What is this for?", partial_card)
        self.assertNotIn("What changes?", partial_card)
        self.assertNotIn("What do you decide?", partial_card)

    def test_card_shows_the_title_look_for_details_image_and_actions(self) -> None:
        record = self.register("Look at <the> cards", look_for=("Check <the> count.", "Look for a gap."))
        record["registered_at"] = "2026-11-15T03:09:00+00:00"
        image_store.write_record(self.root / image_store.IMAGES_FOLDER / record["id"], record)
        card = images.card(record, "token", staff.snapshot(), 3)
        path = f"/images/{record['id']}/image.png"
        token = images.request_token("token", record["id"])
        markup = re.sub(r' data-owner-reference="[^"]*"', '', without_role_colors(card), count=1)
        self.assertEqual(markup, (
            f'<article id="image-{record['id']}" data-image="{record['id']}"'
            + f' data-owner="{record['owner']}" data-owner-name="shot-owner">'
            + '<h2 class="image-title">Look at &lt;the&gt; cards</h2>'
            + '<ul class="image-look-for"><li>Check &lt;the&gt; count.</li><li>Look for a gap.</li></ul>'
            + '<dl class="image-details">'
            + '<dt>Owner:</dt><dd>shot-owner (unit)</dd><dt>For  :</dt><dd>Phase console-images</dd>'
            + '<dt>Added:</dt><dd><time datetime="2026-11-15T03:09:00+00:00">Nov 14, 2026, 22:09</time></dd></dl>'
            + f'<a data-image-zoom href="{path}" target="_blank" rel="noopener"><img src="{path}" alt="Look at &lt;the&gt; cards" loading="lazy"></a>'
            + f'<form method="post" data-image-form><input type="hidden" name="image" value="{record['id']}">'
            + f'<input type="hidden" name="token" value="{token}">'
            + f'<input type="hidden" name="feedback_round" value="{images.feedback_round(set())}">'
            + f'<label for="feedback-{record['id']}">Feedback</label>'
            + f'<textarea id="feedback-{record['id']}" name="feedback" rows="3" autocomplete="off" data-paste-image="feedback-{record['id']}"></textarea>'
            + '<p class="answer-help" role="status" data-save-wait hidden></p>'
            + '<div class="review-actions"><div class="review-action-group"><span>Closes the item</span><div>'
            + '<button data-send-receiver="shot-owner" aria-label="Approved, shot-owner"'
            + ' type="submit" name="action" value="approved">Approved</button>'
            + '<button data-send-receiver="shot-owner" aria-label="Send Feedback, shot-owner"'
            + ' type="submit" name="action" value="feedback" disabled>Send Feedback</button>'
            + '</div></div><div class="review-action-group"><span>The item returns to you</span><div>'
            + '<button data-send-receiver="shot-owner" aria-label="Ask question, shot-owner"'
            + ' type="submit" name="action" value="question" disabled>Ask question</button></div></div></div>'
            + '<span role="status" data-image-status hidden></span></form></article>'))
        with patch.dict(os.environ, {"USER_ZONE": "Europe/Berlin"}):
            self.assertIn(">Nov 15, 2026, 04:09<", images.card(record, "token", staff.snapshot(), 3))

    def test_delete_hides_the_picture_at_once_and_sends_no_message(self) -> None:
        keeper, _, item = self.list_item()
        record = self.register()
        kept = self.register("Kept shot")
        before = the_list.update(keeper.id, item.id, {
            "next_step": f"Check /console/images.html#image={record['id']}.",
        }, source="nate")
        body = urlencode({"image": record["id"],
                          "token": images.request_token(images.console_token(self.root), record["id"])})
        self.submit(body)
        self.assertEqual(list_records.load(keeper.id, item.id), before)
        self.assertTrue((images.images_root(self.root) / record["id"] / record["file"]).is_file())
        self.assertEqual(images.records(self.root), [kept])
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset((kept["id"],)))
        self.assertEqual(self.sent, [])
        with self.assertRaisesRegex(question_record.AnswerRefused, f"no image {record['id']}"):
            self.submit(body)

    def test_clean_links_updates_item_fields_and_preserves_list_state(self) -> None:
        keeper, producer, item = self.list_item()
        record = self.register()
        kept = self.register("Kept shot")
        shutil.rmtree(images.images_root(self.root) / record["id"])
        images.delete(self.root, kept["id"])
        deleted_link = ("http://other.example:8123/console/?page=images&at.images="
                        + f"%2Fconsole%2Fimages.html%23image%3D{record['id']}")
        kept_link = f"/console/images.html#image={kept['id']}"
        full_link = f"https://pictures.example:7124/console/images.html#image={record['id']}"
        full = the_list.add(keeper.id, f"Check {full_link}", owner=keeper.id, source="nate",
                            changes={"producer": producer.id, "description": f"Check {full_link}"})
        report = list_records.ListReport(list_records.ReportKind.VALIDATION, "review/C1", f"Check {full_link}",
                                     validation_log=review_items.ValidationLogStart(1))
        destination = the_list.file_report(keeper.id, report, "Check the change", owner=keeper.id,
                                           producer=producer.id, unit="", source="nate")
        report_item = f"L{destination.number}"
        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": producer.current_session, "CODEX_THREAD_ID": ""}),
              redirect_stdout(StringIO())):
            self.assertEqual(the_list.goal_main(["set", full.id, "--keeper", keeper.id]), 0)
        before = the_list.update(keeper.id, item.id, {
            "next_step": f"Compare {deleted_link} with {kept_link}.",
        }, source="nate")
        delivered = the_list.add(keeper.id, "Delivered picture", owner=keeper.id, source="nate",
                                 changes={"state": list_records.ItemState.DELIVERED, "description": full_link})
        to_close = the_list.add(keeper.id, "Picture to close", owner=keeper.id, source="nate", changes={})
        closed = the_list.close(keeper.id, to_close.id, f"Check {full_link}", source="nate")
        with redirect_stdout(StringIO()):
            self.assertEqual(images.main(["clean-links", "--write"]), 0)
        changed = list_records.load(keeper.id, item.id)
        text = f"Compare (picture deleted) with {kept_link}."
        self.assertEqual(changed.next_step, text)
        update = changed.log[-1]
        self.assertEqual(update.what, list_records.FieldChange("Updated", {"next_step": text}))
        self.assertEqual(changed.log[:-1], before.log[:-1])
        self.assertEqual((update.time, update.source), (before.log[-1].time, before.log[-1].source))
        self.assertEqual((changed.unread_since, changed.updated, changed.marks),
                         (before.unread_since, before.updated, before.marks))
        with self.subTest(link="full page URL"):
            changed_full = list_records.load(keeper.id, full.id)
            self.assertEqual(changed_full.title, "Check (picture deleted)")
            self.assertEqual(changed_full.description, "Check (picture deleted)")
        with self.subTest(card="main goal"):
            self.assertIn(f"Main goal: {full.id} Check (picture deleted)", goal.read_card(producer.id))
        with self.subTest(states="Closed and Delivered"):
            saved_closed = list_records.load(keeper.id, closed.id)
            self.assertEqual((saved_closed.state, saved_closed.closing_words),
                             (list_records.ItemState.CLOSED, "Check (picture deleted)"))
            saved_delivery = list_records.load(keeper.id, delivered.id)
            self.assertEqual((saved_delivery.state, saved_delivery.description),
                             (list_records.ItemState.DELIVERED, "(picture deleted)"))
        with self.subTest(link="report words used as Description"):
            saved = list_records.load(keeper.id, report_item)
            self.assertEqual(saved.description, "")
            assert isinstance(saved.report, list_records.ListReport)
            self.assertEqual(saved.report.words, "Check (picture deleted)")
            self.assertEqual(the_list.item_description(saved), "Check (picture deleted)")

        for case, retry_words, expected_words, log_start in (
            ("retry after cleanup", report.words, "Check (picture deleted)", review_items.ValidationLogStart(2)),
            ("change the report words", "Check the new result.", "Check the new result.",
             review_items.ValidationLogStart(3)),
        ):
            with self.subTest(report=case):
                retry = replace(report, words=retry_words, validation_log=log_start)
                self.assertEqual(the_list.file_report(keeper.id, retry, "Check the change", owner=keeper.id,
                                                      producer=producer.id, unit="", source="nate",
                                                      retry=the_list.ReportRetry.UPDATE), destination)
                saved = list_records.load(keeper.id, report_item)
                self.assertEqual(saved.report, replace(report, words=expected_words, validation_log=log_start))

    def test_clean_links_rewrites_text_in_saved_log_entries(self) -> None:
        keeper, producer, item = self.list_item()
        live = self.register("Keep this picture")
        item = the_list.update(keeper.id, item.id, {"evidence": f"See {images.PAGE_PATH}#image={live['id']}"}, source="nate")
        moment = datetime.now(UTC)
        link = "http://example.test:8765/console/?page=images&at.images=%2Fconsole%2Fimages.html%23image%3Dabcdef123456"
        words = f"Check {link} again."
        cleaned = "Check (picture deleted) again."
        ask = list_records.Ask("A1", list_records.AskKind.GO, words, words, self.owner_id(), False, moment,
                           list_records.GoRequestDetails(producer.id, words, words))
        cleaned_ask = replace(ask, what=cleaned, why=cleaned,
                              details=list_records.GoRequestDetails(producer.id, cleaned, cleaned))
        accepted = list_records.AskGiven(moment, "go-1")
        withdrawn = list_records.AskWithdrawnState(moment)
        answer = list_records.ReturnedAnswerId("exchange", "answer")
        stamp = moment.isoformat()
        archived = question_record.Question("Q1", stamp, words)
        ask_fields = {"ask_id": "A1", "kind": "go", "what": words, "why": words, "target": self.owner_id(),
                      "config": False, "opened": stamp, "closed": "", "go_id": "", "state": "open",
                      "team": producer.id, "stops": words, "command": words}
        given = {**ask_fields, "state": "given", "closed": stamp, "go_id": "go-1"}
        rows: tuple[tuple[str, dict[str, object], list_records.LogContent], ...] = (
            ("field change", {"action": "Updated", "fields": {"blocked_by": [[99, words]]}},
             list_records.FieldChange("Updated", {"blocked_by": (list_records.ItemDependency(99, cleaned),)})),
            ("page parking", {"action": "Parked", "fields": {"parked_until": stamp, "needs_me_sentence": words},
                              "request": "park-1"},
             list_records.PageParkingChange("Parked", {"parked_until": moment, "needs_me_sentence": cleaned}, "park-1")),
            ("returned answer", {"action": "Returned answer", "source_key": "exchange", "exchange_id": "answer", "words": words},
             list_records.ReturnedAnswer(answer, cleaned)),
            ("ask opened", {"action": "Ask opened", "ask": ask_fields}, list_records.AskOpened(cleaned_ask)),
            ("ask withdrawn", {"action": "Ask withdrawn", "reason": words,
                               "ask": {**ask_fields, "state": "withdrawn", "closed": stamp, "withdrawn": True}},
             list_records.AskWithdrawn(replace(cleaned_ask, status=withdrawn), cleaned)),
            ("go given", {"action": "Go given", "ask": given}, list_records.GoGiven(replace(cleaned_ask, status=accepted))),
            ("go state changed", {"action": "Go state changed",
                                  "ask": {**given, "state": "done", "result": words, "result_at": stamp}},
             list_records.GoStateChanged(replace(cleaned_ask, status=list_records.GoDone(moment, "go-1", cleaned, moment)))),
            ("go returned", {"action": "Go returned", "ask": given, "reason": words},
             list_records.GoReturned(replace(cleaned_ask, status=accepted), cleaned)),
            ("go not delivered", {"action": "Go not delivered", "ask": given, "recipient": producer.id},
             list_records.GoNotDelivered(replace(cleaned_ask, status=accepted), producer.id)),
            ("change verdict", {"note": "Does not work (multiline) for change: " + json.dumps("First line.\n" + words),
                                "source": "nate via Review"}, list_records.ChangeVerdict("change", "First line.\n" + cleaned)),
            ("image answer", {"note": words, "source": "nate via Images",
                              "image_answer": {"key": "answer-1", "producer": producer.id}}, cleaned),
            ("tags", {"note": "Tags: /console/images.html#image=abcdef123456"},
             list_records.TagsChanged((list_records.Tag("(picture deleted)"),))),
            ("closed question", {"action": "Question closed with item", "question": question_record.stored(archived)},
             list_records.QuestionClosed(replace(archived, words=cleaned))),
            ("old note", {"note": words}, cleaned),
        )
        rows_on_disk = ["- " + json.dumps({"time": stamp, "source": "nate", **event}) for _, event, _ in rows]
        legacy = "Updated next_step: " + json.dumps("First line.\n" + link)
        rows_on_disk.append("- " + json.dumps({"time": moment.isoformat(), "source": "nate", "note": legacy}))
        for request, action in (("read-1", "read"), ("unpark-1", "unpark")):
            receipt = {"request": request, "action": action, "words": words, "form_words": words}
            if action == "unpark":
                receipt["unpark_no_change"] = "no_active_parking"
            rows_on_disk.append("- " + json.dumps({"time": stamp, "source": list_records.PAGE_SOURCE, "receipt": receipt}))
        schedule_words = ["start-now", "all", 0, "Review the result.", None, "", "", "First line.\n" + link]
        rows_on_disk.extend("- " + json.dumps({"time": stamp, "source": list_records.PAGE_SOURCE, "receipt": receipt})
                            for receipt in ({"request": "schedule-1", "action": "park", "words": json.dumps(schedule_words)},
                                            {"request": "question-1", "action": "question", "words": words, "question_id": "Q2"}))
        path = list_records.folder(keeper.id) / f"{item.id}.md"
        _ = path.write_text(path.read_text().rstrip("\n") + "\n" + "\n".join(rows_on_disk) + "\n")
        feedback = list_records.PageFeedback("feedback-1", words, form_words=words)
        _ = the_list.save_feedback(keeper.id, item.id, feedback)
        with redirect_stdout(StringIO()):
            self.assertEqual(images.main(["clean-links", "--write"]), 0)
        saved = list_records.load(keeper.id, item.id)
        log = saved.log
        for index, (name, _, expected) in enumerate(rows, start=len(item.log)):
            with self.subTest(event=name):
                self.assertEqual(log[index].what, expected)
        with self.subTest(event="old multiline field note"):
            entry = log[len(item.log) + len(rows)].what
            self.assertIsInstance(entry, list_records.FieldChange)
            assert isinstance(entry, list_records.FieldChange)
            self.assertEqual(entry.fields, {"next_step": "First line.\n(picture deleted)"})
        receipts = log[len(item.log) + len(rows) + 1:][:4]
        read_receipt, unpark_receipt, schedule_receipt, question_receipt = (entry.what for entry in receipts)
        with self.subTest(event="page receipt"):
            assert isinstance(read_receipt, list_records.PageRequest)
            self.assertEqual((read_receipt.words, read_receipt.form_words), (cleaned, cleaned))
        with self.subTest(event="unpark receipt"):
            assert isinstance(unpark_receipt, list_records.UnparkNoChangeReceipt)
            self.assertEqual((unpark_receipt.request.words, unpark_receipt.request.form_words), (cleaned, cleaned))
        with self.subTest(event="schedule receipt"):
            assert isinstance(schedule_receipt, list_records.PageRequest)
            self.assertEqual(json.loads(schedule_receipt.words)[-1], "First line.\n(picture deleted)")
        with self.subTest(event="question receipt"):
            assert isinstance(question_receipt, list_records.QuestionRequestReceipt)
            self.assertEqual(question_receipt.request.words, cleaned)
        with self.subTest(event="page feedback"):
            retried = the_list.save_feedback(keeper.id, item.id, feedback)
            self.assertEqual((retried.words, retried.form_words), (cleaned, cleaned))
            with self.assertRaisesRegex(list_records.ListError, "this request already has a different action or words"):
                _ = the_list.save_feedback(keeper.id, item.id, replace(feedback, words="Check the report again."))
            self.assertEqual(the_list.save_feedback(keeper.id, item.id, replace(feedback, words=cleaned)), retried)

    def test_a_page_read_waits_for_the_index_of_a_new_answer(self) -> None:
        # L477: a page read between the answer write and its index write lost the sent mark of a draft.
        record = self.register()
        directory = images.images_root(self.root)
        saved = image_store.new_answers(record)
        image_store.write_answers(directory, saved)
        index, = directory.glob(f"*{record['id']}.index")
        behind = index.read_bytes()
        saved["attempts"]["review:held"] = {"message": "Held.", "answered": [], "recipients": [], "confirmed": []}
        results: list[image_store.MockupsFeedback | ValueError] = []

        def read() -> None:
            try:
                results.append(image_store.read_page_answers(directory, record["id"]))
            except ValueError as error:
                results.append(error)

        with file_lock.exclusive(directory / image_store.LOCK):
            image_store.write_answers(directory, saved)
            current = index.read_bytes()
            atomic_file.write_bytes_atomic(index, behind, mode=0o600)
            reader = threading.Thread(target=read)
            reader.start()
            reader.join(0.2)
            atomic_file.write_bytes_atomic(index, current, mode=0o600)
        reader.join(TEST_HANG_GUARD_SECS)
        result, = results
        assert not isinstance(result, ValueError), result
        self.assertEqual(list(result["attempts"]), ["review:held"])

    def test_a_new_copy_replaces_only_an_older_unanswered_copy(self) -> None:
        # List 823: two copies of one picture looked like an answered card that came back.
        older = self.register("Cards")
        asked = self.register("Cards")
        change_page.deliver(images.ask_question(self.root, asked["id"], "Which row?", self.status), self.status)
        answering = self.register("Cards")
        directory = images.images_root(self.root)
        saved = image_store.new_answers(answering)
        saved["attempts"]["review:held"] = {"message": "Held.", "answered": [], "recipients": [], "confirmed": []}
        image_store.write_answers(directory, saved)
        removed = self.register("Cards")
        images.delete(self.root, removed["id"])
        other = self.register("Other cards")
        newer = self.register("Cards")
        keeper, _, item = self.list_item()
        before = the_list.update(keeper.id, item.id, {"evidence": f"See /console/images.html#image={older['id']}."},
                                 source="nate")
        self.sent.clear()
        self.assertEqual(images.replace_older_copies(self.root, newer), (older["id"],))
        self.assertTrue((directory / removed["id"] / removed["file"]).is_file())
        self.assertEqual(list_records.load(keeper.id, item.id), before)
        self.assertEqual({record["id"] for record in images.records(self.root)},
                         {asked["id"], answering["id"], other["id"], newer["id"]})
        self.assertEqual(image_store.read_answers(directory, older["id"]).get("replaced_by"), newer["id"])
        token = images.request_token(images.console_token(self.root), older["id"])
        body = urlencode({"image": older["id"], "token": token, "action": "feedback", "feedback": "Too dark."})
        self.submit(body)
        self.submit(body)
        (_, _, message), = self.sent
        self.assertIn(f"Feedback on picture {older['id']}.", message)
        self.assertIn("Feedback: Too dark.", message)
        self.assertNotIn(newer["id"], message)
        self.assertEqual(images.replace_older_copies(self.root, newer), ())

    def test_clean_links_counts_stale_links_and_repairs_each_keeper_once(self) -> None:
        keeper, _, item = self.list_item()
        first, second = self.register("Cards"), self.register("Cards")
        self.assertEqual(images.replace_older_copies(self.root, second), (first["id"],))
        newest = self.register("Cards")
        self.assertEqual(images.replace_older_copies(self.root, newest), (second["id"],))
        missing_link = "/console/images.html#image=abcde1234567"
        first_link = ("http://example.test:2468/console/?page=images&at.images="
                      + f"%2Fconsole%2Fimages.html%23image%3D{first['id']}")
        _ = the_list.update(keeper.id, item.id, {"next_step": f"Compare {first_link} with {missing_link}."}, source="nate")
        other = fixture_member("producer", name="former-keeper")
        _ = write_config_fixture(self.temporary / "config" / "console.conf", f"page.list.owner={other.id}\n")
        older = the_list.add(other.id, "Keep this item", owner=other.id, source="nate", changes={})
        _ = the_list.park(other.id, older.id, datetime.now(UTC) + timedelta(days=1),
                          source="nate", note=f"Check {missing_link} again.")
        paths = (list_records.folder(keeper.id) / f"{item.id}.md", list_records.folder(other.id) / f"{older.id}.md")
        before = tuple(path.read_bytes() for path in paths)
        expected = {f"{item.id} ({keeper.id}): 4 links", f"{older.id} ({other.id}): 1 link"}
        for options in ([], ["--write"]):
            with self.subTest(options=options), redirect_stdout(StringIO()) as output:
                self.assertEqual(images.main(["clean-links", *options]), 0)
                total, *rows = output.getvalue().splitlines()
                self.assertEqual(total, "5 links to 2 deleted pictures in 2 items")
                self.assertCountEqual(rows, expected)
                if not options:
                    self.assertEqual(tuple(path.read_bytes() for path in paths), before)
        newest_link = first_link.removesuffix(first["id"]) + newest["id"]
        self.assertEqual(list_records.load(keeper.id, item.id).next_step, f"Compare {newest_link} with (picture deleted).")
        self.assertEqual(list_records.load(other.id, older.id).log[-1].what, "Check (picture deleted) again.")
        after = tuple(path.read_bytes() for path in paths)
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(images.main(["clean-links", "--write"]), 0)
        self.assertEqual(output.getvalue(), "0 links to 0 deleted pictures in 0 items\n")
        self.assertEqual(tuple(path.read_bytes() for path in paths), after)
        with self.subTest(link="bare page URL to a replaced picture"):
            _ = the_list.update(keeper.id, item.id, {"evidence": f"See /console/images.html#image={first['id']}."},
                                source="nate")
            with redirect_stdout(StringIO()):
                self.assertEqual(images.main(["clean-links", "--write"]), 0)
            self.assertEqual(list_records.load(keeper.id, item.id).evidence, f"See /console/images.html#image={newest['id']}.")
        full_link = "https://pictures.example:7124/console/images.html#image=abcdef123456"
        _ = the_list.park(other.id, older.id, datetime.now(UTC) + timedelta(days=1), source="nate", note=full_link)
        with self.subTest(link="full page URL"), redirect_stdout(StringIO()) as output:
            self.assertEqual(images.main(["clean-links", "--write"]), 0)
            self.assertEqual(output.getvalue().splitlines(),
                             ["1 link to 1 deleted picture in 1 item", f"{older.id} ({other.id}): 1 link"])
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "review/C1", f"Check {full_link}")
        filed = the_list.file_report(other.id, report, "Check the change", owner=other.id, producer=other.id,
                                     unit="", source="nate")
        report_item = f"L{filed.number}"
        for options, expected_words in (([], report.words), (["--write"], "Check (picture deleted)")):
            with self.subTest(link="report words only", options=options), redirect_stdout(StringIO()) as output:
                self.assertEqual(images.main(["clean-links", *options]), 0)
                self.assertEqual(output.getvalue().splitlines(),
                                 ["1 link to 1 deleted picture in 1 item", f"{report_item} ({other.id}): 1 link"])
                self.assertEqual(list_records.load(other.id, report_item).report, replace(report, words=expected_words))
        _ = write_config_fixture(self.temporary / "config" / "the_list.conf", "max_tags=3\n")
        tagged = the_list.add(other.id, "Old tags", owner=other.id, source="nate", changes={})
        _ = the_list.park(other.id, tagged.id, datetime.now(UTC) + timedelta(days=1), source="nate", note=missing_link)
        path = list_records.folder(other.id) / f"{tagged.id}.md"
        legacy_tags = ("first", "second", "third", "fourth")
        tag_line = "tags: " + json.dumps(json.dumps(legacy_tags))
        _ = path.write_text(path.read_text().replace('tags: "[]"', tag_line, 1))
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(images.main(["clean-links", "--write"]), 0)
        self.assertEqual(output.getvalue().splitlines(),
                         ["1 link to 1 deleted picture in 1 item", f"{tagged.id} ({other.id}): 1 link"])
        saved = list_records.load(other.id, tagged.id)
        self.assertEqual(saved.log[-1].what, "(picture deleted)")
        self.assertEqual(tuple(tag.text for tag in saved.tags), legacy_tags)

    def test_clean_links_reports_a_failed_item_and_continues(self) -> None:
        keeper, _, first = self.list_item()
        item = the_list.add(keeper.id, "Damaged item", owner=keeper.id, source="nate", changes={})
        last = the_list.add(keeper.id, "Last good item", owner=keeper.id, source="nate", changes={})
        paths = tuple(list_records.folder(keeper.id) / f"{entry.id}.md" for entry in (first, item, last))
        picture = self.register()
        live = self.register("Keep this picture")
        _ = the_list.update(keeper.id, first.id, {"evidence": f"See {images.PAGE_PATH}#image={live['id']}"}, source="nate")
        identity = picture["id"]
        for entry in (first, item, last):
            _ = the_list.update(keeper.id, entry.id, {"next_step": f"See /console/images.html#image={identity}"},
                                source="nate")
        shutil.rmtree(images.images_root(self.root) / identity)
        original = tuple(path.read_bytes() for path in paths)
        damaged = f"Unreadable item with /console/images.html#image={identity}\n".encode()
        read_log_line = list_records.read_log_line
        for case, data, error_type in (("item read", damaged, None), ("Log KeyError", original[1], KeyError),
                                       ("Log TypeError", original[1], TypeError)):
            for path, saved in zip(paths, (original[0], data, original[2]), strict=True):
                _ = path.write_bytes(saved)

            def reread(line: str, number: int, read_schedule: Callable[[object], list_records.Schedule]) -> list_records.ItemChange:
                if error_type is not None and number == item.number and "(picture deleted)" in line:
                    raise error_type("The fixture Log entry cannot load.")
                return read_log_line(line, number, read_schedule)

            with (self.subTest(case=case), patch.object(list_records, "read_log_line", reread),
                  redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
                self.assertEqual(images.main(["clean-links", "--write"]), 1)
                self.assertEqual(output.getvalue().splitlines(), ["4 links to 1 deleted picture in 2 items",
                                 f"{first.id} ({keeper.id}): 2 links", f"{last.id} ({keeper.id}): 2 links"])
                self.assertIn(f"{item.id} ({keeper.id})", errors.getvalue())
                if error_type is not None:
                    self.assertIn("The fixture Log entry cannot load.", errors.getvalue())
                self.assertEqual(images.records(self.root), [live])
                self.assertEqual(paths[1].read_bytes(), data)
                for good in (first, last):
                    self.assertEqual(list_records.load(keeper.id, good.id).next_step, "See (picture deleted)")

    def test_clean_links_refuses_an_unrelated_or_missing_image_store(self) -> None:
        keeper, _, first = self.list_item()
        last = the_list.add(keeper.id, "Another item", owner=keeper.id, source="nate", changes={})
        paths = tuple(list_records.folder(keeper.id) / f"{item.id}.md" for item in (first, last))
        unreferenced = self.register("Picture in the unrelated store")
        for options in ([], ["--write"]):
            with self.subTest(store="no links", options=options), redirect_stdout(StringIO()) as output:
                self.assertEqual(images.main(["clean-links", *options]), 0)
                self.assertEqual(output.getvalue(), "0 links to 0 deleted pictures in 0 items\n")
        for item in (first, last):
            _ = the_list.update(keeper.id, item.id, {"evidence": "See /console/images.html#image=abcdef123456"}, source="nate")
        before = tuple(path.read_bytes() for path in paths)
        missing = self.temporary / "missing-store"
        self.assertEqual(images.records(self.root), [unreferenced])
        for root, reason in ((self.root, "No List picture link resolves to a live picture"),
                             (missing, "Mockups images folder is missing or is not a directory")):
            for options in ([], ["--write"]):
                with (self.subTest(root=root.name, options=options),
                      patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root)}),
                      redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
                    self.assertEqual(images.main(["clean-links", *options]), 1)
                    self.assertEqual(output.getvalue(), "")
                    self.assertIn(reason, errors.getvalue())
                    self.assertIn(str(images.images_root(root)), errors.getvalue())
                    self.assertEqual(tuple(path.read_bytes() for path in paths), before)

    def test_clean_links_refuses_an_empty_picture_folder(self) -> None:
        keeper, _, item = self.list_item()
        empty = images.images_root(self.root) / "abcdef123456"
        empty.mkdir(parents=True)
        _ = the_list.update(keeper.id, item.id, {"next_step": f"See {images.PAGE_PATH}#image=123456abcdef",
                            "evidence": f"See {images.PAGE_PATH}#image={empty.name}"}, source="nate")
        path = list_records.folder(keeper.id) / f"{item.id}.md"
        before = path.read_bytes()
        for with_live_link in (False, True):
            if with_live_link:
                live = self.register("Keep this picture")
                _ = the_list.add(keeper.id, "Keep the live link", owner=keeper.id, source="nate",
                                 changes={"evidence": f"See {images.PAGE_PATH}#image={live['id']}"})
            for options in ([], ["--write"]):
                with (self.subTest(with_live_link=with_live_link, options=options), redirect_stdout(StringIO()) as output,
                      redirect_stderr(StringIO()) as errors):
                    self.assertEqual(images.main(["clean-links", *options]), 1)
                    self.assertIn(f"{item.id} ({keeper.id})", errors.getvalue())
                    self.assertIn(f"Cannot read the picture record in {empty}", errors.getvalue())
                    self.assertEqual(output.getvalue(), "0 links to 0 deleted pictures in 0 items\n")
                    self.assertEqual(path.read_bytes(), before)
                _ = path.write_bytes(before)

    def test_clean_links_reports_an_images_folder_changed_during_cleanup(self) -> None:
        keeper, _, item = self.list_item()
        live = self.register("Keep this picture")
        note = f"Check {images.PAGE_PATH}#image={live['id']}."
        _ = the_list.park(keeper.id, item.id, datetime.now(UTC) + timedelta(days=1), source="nate", note=note)
        self.assertEqual(list_records.load(keeper.id, item.id).log[-1].what, note)
        path = list_records.folder(keeper.id) / f"{item.id}.md"
        before = path.read_bytes()
        directory = images.images_root(self.root)
        moved = directory.with_name("moved-images")
        resolve = image_store.picture_link_destination
        for replace_folder in (False, True):
            lookups = 0

            def move_during_lookup(folder: Path, identity: str) -> image_store.LivePicture | image_store.PictureUnavailable:
                nonlocal lookups
                if identity == live["id"]:
                    lookups += 1
                    if lookups == 2:
                        _ = folder.rename(moved)
                        if replace_folder:
                            folder.mkdir()
                return resolve(folder, identity)

            with (self.subTest(replace_folder=replace_folder),
                  patch.object(image_store, "picture_link_destination", move_during_lookup),
                  redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
                self.assertEqual(images.main(["clean-links", "--write"]), 1)
                self.assertEqual(lookups, 2)
                self.assertIn(f"{item.id} ({keeper.id})", errors.getvalue())
                self.assertIn(f"The Mockups images folder changed during cleanup at {directory}", errors.getvalue())
                self.assertEqual(output.getvalue(), "0 links to 0 deleted pictures in 0 items\n")
                self.assertEqual(path.read_bytes(), before)
            if moved.is_dir():
                if replace_folder:
                    directory.rmdir()
                _ = moved.rename(directory)
            _ = path.write_bytes(before)

    def test_delete_refuses_a_wrong_token_or_unknown_image(self) -> None:
        record = self.register()
        token = images.console_token(self.root)
        for body in (urlencode({"image": record["id"], "token": "wrong"}),
                     urlencode({"image": "000000000000", "token": images.request_token(token, "000000000000")}),
                     urlencode({"image": record["id"]}),
                     urlencode({"image": "../x", "token": "t"})):
            with self.subTest(body=body), self.assertRaises(question_record.AnswerRefused):
                self.submit(body)
        self.assertEqual(images.records(self.root), [record])

    def test_an_old_record_with_a_delete_request_reads_and_shows_the_answer_buttons(self) -> None:
        record = self.register()
        folder = self.root / image_store.IMAGES_FOLDER / record["id"]
        stored = cast(dict[str, object], json.loads((folder / image_store.RECORD).read_text()))
        stored["delete_request"] = {"state": "sent", "requested_at": record["registered_at"], "error": ""}
        _ = (folder / image_store.RECORD).write_text(json.dumps(stored))
        self.assertEqual(image_store.read_record(folder), record)
        page = images.render(self.status).decode()
        self.assertIn('<button data-send-receiver="shot-owner" aria-label="Approved, shot-owner"'
                      + ' type="submit" name="action" value="approved">Approved</button>', page)
        self.assertNotIn('value="delete"', page)

    def add_legacy_caption(self) -> str:
        record = self.register()
        path = images.images_root(self.root) / record["id"] / image_store.RECORD
        stored = cast(dict[str, object], json.loads(path.read_text()))
        _ = stored.pop("title")
        _ = stored.pop("look_for")
        caption = "Check <the> cards. " * 12 + "\nThe last line stays visible."
        stored["caption"] = caption
        _ = path.write_text(json.dumps(stored))
        return caption

    def test_an_old_caption_only_record_shows_the_full_title(self) -> None:
        caption = self.add_legacy_caption()
        page = images.render(self.status).decode()
        self.assertIn('<h2 class="image-title">' + html.escape(caption) + '</h2>', page)
        self.assertNotIn('<ul class="image-look-for">', page)

    def test_feedback_requests_a_new_picture_and_approved_words_bring_the_change_line(self) -> None:
        for action, first, feedback, lines, request in (
                ("approved", "your image is approved.", "", (), ()),
                ("approved", "your image is approved.", "  The counts are right. ", ("Feedback: The counts are right.",),
                 (change_page.PICTURE_CHANGE_LINE,)),
                ("feedback", "your image is not approved. The feedback follows.", "  The counts are wrong. ",
                 ("Feedback: The counts are wrong.",),
                 ("Show the user a new picture unless the feedback asks you to skip it.",))):
            with self.subTest(action=action, feedback=feedback):
                self.sent.clear()
                record = self.register("After: the panel.")
                self.submit(self.feedback_body(record, feedback, action))
                self.assertEqual([message for _, _, message in self.sent], ["\n".join((
                    f"From the user (via the Mockups page): {first}", *lines,
                    f"Image: http://127.0.0.1:8765/images/{record['id']}/image.png",
                    "Title: After: the panel.", "For: Phase console-images", *request))])
                self.assertIn("feedback_at", image_store.read_record(self.root / image_store.IMAGES_FOLDER / record["id"]))
                self.assertNotIn(record["id"], images.render(self.status).decode())

    def test_legacy_list_retry_needs_the_original_draft(self) -> None:
        keeper, _, item = self.list_item()
        record = images.register(self.shot, "Check the rows", self.owner_id(), "Phase check", list_item=item.id)
        identity = record["id"]
        directory = images.images_root(self.root)
        folder = directory / identity
        details = f"Image: http://127.0.0.1:8765/images/{identity}/image.png\nTitle: Check the rows"
        record["subject"] = "Phase check\n" + details
        image_store.write_record(folder, record)
        draft = image_store.AnswerDraft("feedback", "Change the rows.\nKeep the title.", None)
        key = draft.key(folder, record["registered_at"])
        message = images.answer_message(record, draft.action, draft.words)
        self.assertEqual(message.count(details), 2)
        saved = image_store.new_answers(record)
        saved["attempts"][key] = {"message": message, "answered": [], "recipients": [], "confirmed": []}
        image_store.write_answers(directory, saved)

        for missing in (None, image_store.AnswerDraft("feedback", details, None)):
            result = images.send_answer(self.root, identity, "retry", "", retry_key=key, draft=missing)
            self.assertTrue(result.pending)
            self.assertEqual(list_records.load(keeper.id, item.id), item)
            self.assertEqual(image_store.read_answers(directory, identity)["attempts"][key], saved["attempts"][key])
            self.assertFalse(self.sent)

        for _ in range(2):
            result = images.send_answer(self.root, identity, "retry", "", retry_key=key, draft=draft)
            self.assertTrue(result.draft_confirmed)
        expected = f"Image {identity}: {image_store.ANSWERS['feedback']}\n{draft.words}"
        events = list_records.load(keeper.id, item.id).log
        self.assertEqual([event.what for event in events if isinstance(event, list_records.ImageAnswerChange)], [expected])
        self.assertEqual(image_store.read_answers(directory, identity)["attempts"][key].get("words"), expected)
        self.assertEqual([sent for _, _, sent in self.sent], [message, message])

    def test_linked_answers_save_before_delivery_and_survive_owner_delete(self) -> None:
        morty = self.configure_list()
        producer = fixture_member("producer", name="shot-producer")
        owner = self.owner
        assert owner is not None
        for action, subject in (("approved", "--phase"), ("feedback", "--change")):
            with self.subTest(action=action):
                item = the_list.add(morty.id, "Check the picture", owner=morty.id, source="nate",
                                    changes={"producer": producer.id, "state": list_records.ItemState.DELIVERED})
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    self.assertEqual(images.main(["register", "--image", str(self.shot), "--title", "Check the rows",
                        "--look-for", "Keep the second row.", "--owner", self.owner_id(), subject, "test/C1", "--list-item", item.id]), 0)
                record, = images.records(self.root)
                self.assertEqual(record.get("list_item"), item.id)
                page = images.render(self.status).decode()
                self.assertIn('<h2 class="image-title">Check the rows</h2>'
                              + '<ul class="image-look-for"><li>Keep the second row.</li></ul>', page)
                words = "Check the two rows.\nKeep this text."
                received: list[tuple[str, str]] = []
                producer_online = action == "approved"

                def receive(recipient: str, _sender: str, message: str, *, key: str,
                            recipient_key: str, **_options: bool) -> Literal["skipped"] | None:
                    saved = list_records.load(morty.id, item.id)
                    self.assertIs(saved.state, list_records.ItemState.DELIVERED if action == "approved"
                                  else list_records.ItemState.WORKING)
                    self.assertTrue(any(isinstance(entry.what, str) and words in entry.what for entry in saved.log))
                    self.assertIn(words, message)
                    self.assertIn(f"List item: {item.id}", message)
                    self.assertIn("Title: Check the rows\nLook for:\n- Keep the second row.", message)
                    if recipient_key == producer.id and not producer_online:
                        raise RuntimeError("producer offline")
                    if (recipient_key, key) in received:
                        return "skipped"
                    received.append((recipient_key, key))
                    if action == "approved" and recipient == f"staff:{owner.id}":
                        images.delete(self.root, record["id"])
                    return None

                body = self.feedback_body(record, words, action)
                with patch.object(change_page, "send_message", side_effect=receive):
                    if action == "feedback":
                        with self.assertRaisesRegex(images.AnswerNotSent, "producer offline"):
                            self.submit(body)
                        saved = list_records.load(morty.id, item.id)
                        producer_online = True
                        self.submit(body)
                        self.assertEqual(list_records.load(morty.id, item.id), saved)
                        images.delete(self.root, record["id"])
                    else:
                        self.submit(body)
                self.assertEqual([target for target, _ in received], [owner.id, producer.id])
                self.assertEqual(len({key for _, key in received}), 1)
                self.assertEqual(images.records(self.root), [])
                saved = list_records.load(morty.id, item.id)
                self.assertTrue(any(isinstance(entry.what, str) and words in entry.what for entry in saved.log))

    def test_registration_saves_the_legacy_list_keeper(self) -> None:
        keeper, producer, item = self.list_item()
        legacy = staff.StaffId("legacy-list")
        list_records.folder(legacy).parent.mkdir()
        _ = list_records.folder(keeper.id).rename(list_records.folder(legacy))
        record = images.register(self.shot, "Check", self.owner_id(), "Phase check", list_item=item.id)
        self.assertEqual(record.get("list_keeper"), legacy)
        self.submit(self.feedback_body(record, "Check the width."))
        self.assertIs(list_records.load(legacy, item.id).state, list_records.ItemState.WORKING)
        self.assertEqual(self.sent[-1][0], f"staff:{producer.id}")

    def test_deleted_picture_keeps_the_pending_producer_send(self) -> None:
        keeper, producer, item = self.list_item()
        record = images.register(self.shot, "Check", self.owner_id(), "Phase check", list_item=item.id)
        calls: list[tuple[str, str]] = []
        online = False

        def send(_recipient: str, _sender: str, message: str, *, key: str,
                 recipient_key: str, **_options: bool) -> None:
            calls.append((recipient_key, key))
            self.assertIn("Keep these words.", message)
            if recipient_key == self.owner_id():
                images.delete(self.root, record["id"])
            elif not online:
                raise RuntimeError("producer offline")

        body = self.feedback_body(record, "Keep these words.")
        with patch.object(change_page, "send_message", side_effect=send):
            with self.assertRaisesRegex(images.AnswerNotSent, "producer offline"):
                self.submit(body)
            online = True
            self.submit(body)
            self.submit(body)
        self.assertEqual([recipient for recipient, _ in calls], [self.owner_id(), producer.id, producer.id])
        self.assertEqual(len({key for _, key in calls}), 1)
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual(sum(isinstance(entry.what, str) and "Keep these words." in entry.what
                             for entry in saved.log), 1)

    def test_unconfirmed_producer_leaves_the_card_and_retry_sends_only_to_the_producer(self) -> None:
        keeper, producer, item = self.list_item()
        record = images.register(self.shot, "Check", self.owner_id(), "Phase check", list_item=item.id)
        online = False
        calls: list[tuple[str, str]] = []

        def send(_recipient: str, _sender: str, _message: str, *, key: str,
                 recipient_key: str, **_options: bool) -> Literal["pending"] | None:
            calls.append((recipient_key, key))
            return "pending" if recipient_key == producer.id and not online else None

        words = "Keep it visible until delivery."
        markup = images.render(self.status).decode()
        shown = re.search(r'data-image-answer-route="([^"]+)"', markup)
        assert shown is not None
        body = self.feedback_body(record, words) + '&' + urlencode({
            "producer": shown[1], "feedback_round": images.feedback_round(set()),
            "recipients": json.dumps([self.owner_id(), producer.id]),
        })
        with patch.object(change_page, "send_message", side_effect=send):
            moved = the_list.update(keeper.id, item.id, {"producer": keeper.id}, source="morty")
            result = images.submit(self.root, body, self.status)
            assert isinstance(result, images.ImageAnswerSent)
            self.assertEqual(result.accepted, (self.owner_id(),))
            self.assertEqual([recipient for recipient, _ in calls], [self.owner_id()])
            self.assertEqual(list_records.load(keeper.id, item.id), moved)
            calls.clear()
            words = "Check the route after the producer returns."
            fields = parse_qs(body)
            fields["feedback"] = [words]
            body = urlencode(fields, doseq=True)

            _ = the_list.update(keeper.id, item.id, {"producer": producer.id}, source="morty")
            result = images.submit(self.root, body, self.status)
            assert isinstance(result, images.ImageAnswerSent)
            self.assertTrue(result.pending)
            self.assertIn(record["id"], images.render(self.status).decode())
            moved = the_list.update(keeper.id, item.id, {"producer": keeper.id}, source="morty")
            refreshed = images.render(self.status).decode()
            digest = sha256(words.encode("utf-16-le")).hexdigest()
            self.assertRegex(refreshed, rf'<template data-image-answer-route="{re.escape(shown[1])}"'
                             + rf' data-send-receiver="{re.escape(producer.name)}"'
                             + rf' data-answer-action="feedback"[^>]+data-answer-digest="{digest}"')
            online = True
            self.submit(body)
            self.assertEqual(list_records.load(keeper.id, item.id), moved)
        self.assertEqual([recipient for recipient, _ in calls], [self.owner_id(), *([producer.id] * 2)])
        self.assertEqual(len({key for _, key in calls}), 1)
        self.assertNotIn(record["id"], images.render(self.status).decode())

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_browser_keeps_words_for_a_removed_picture_until_send_succeeds(self) -> None:
        record = self.register()
        page = images.render(self.status)
        images.delete(self.root, record["id"])
        fresh = json.dumps(images.render(self.status).decode()).replace("<", r"\u003c")
        setup = r"""<script>
const realFetch = window.fetch.bind(window), posts = [];
let release;
window.fetch = async (url, options) => {
  if (url === location.pathname) {
    if (options.method === 'POST') {
      posts.push(options.body.toString());
      if (posts.length === 1) {
        await new Promise(resolve => { release = resolve; });
        return new Response(JSON.stringify({reason:'The producer is offline.'}), {status:400});
      }
      return new Response(JSON.stringify({state:'done', notice:'This picture was removed.'}));
    }
    return new Response(FRESH);
  }
  return realFetch(url, options);
};
</script>""".replace("FRESH", fresh)
        probe = r"""<script>
(async () => {
 const failures = [], check = (result, text) => { if (!result) failures.push(text); };
 const form = () => document.querySelector('[data-image-form]');
 const find = selector => document.querySelector(selector);
 const until = async (label, condition) => {
   for (let count = 0; count < 50; count++){
     if (condition()) return;
     await new Promise(resolve => setTimeout(resolve, 50));
   }
   throw Error(label);
 };
 const words = 'Keep the width.\nUse a darker border.';
 try {
   form().elements.feedback.value = words;
   form().elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
   form().querySelector('[value=feedback]').click();
   await until('The first send starts.', () => release);
   check(!form()?.getClientRects().length, 'The card leaves at the press, before the send is confirmed.');
   release();
   const original = form();
   await until('The refresh keeps the removed picture form.',
     () => form() && form() !== original && find('[data-image-status]').textContent.includes('offline'));
   check(form().elements.feedback.value === words, 'The refresh keeps the words.');
   form().querySelector('[value=feedback]').click();
   await until('The confirmed send removes the form.', () => !form());
   check(posts.length === 2 && posts[0] === posts[1], 'The retry submits the same request.');
   check(!find('[data-image-notice]') && !document.body.innerText.includes('was removed'),
     'The page shows no second message after the send.');
 } catch(error) { failures.push(String(error)); }
 await realFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();</script>"""
        markup = page.replace(b"<head>", b"<head>" + setup.encode()).replace(b"</body>", probe.encode() + b"</body>")
        self.assertEqual(firefox_probe_results(markup), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_script_reload_restores_each_draft_and_clears_only_the_sent_draft(self) -> None:
        first, second = self.register("First shot"), self.register("Second shot")
        page = images.render(self.status).decode()
        fresh = json.dumps(page).replace("<", r"\u003c")
        probe = r"""<script>
(async () => {
 const phase = sessionStorage.getItem('probe-phase');
 const first = document.querySelector('#feedback-FIRST'), second = document.querySelector('#feedback-SECOND');
 const firstWords = 'Keep the title.\nUse a darker border.', secondWords = 'Keep the second draft.';
 const failures = [], check = (ok, text) => { if (!ok) failures.push(text); };
 const realFetch = window.fetch.bind(window);
 const fresh = FRESH;
 const update = () => document.dispatchEvent(new Event('visibilitychange'));
 const version = document.querySelector('[data-page-status]').dataset.scriptVersion;
 window.fetch = async (url, options) => {
   if (url !== location.pathname) return realFetch(url, options);
   if (options?.method === 'POST') return new Response('{"state":"done"}');
   return new Response(phase === 'sending' ? fresh : fresh.replace(
     'data-script-version="' + version + '"', 'data-script-version="new-script"'));
 };
 if (!phase) {
   first.value = firstWords;
   second.value = secondWords;
   first.closest('article').hidden = true;
   second.closest('article').hidden = true;
   sessionStorage.setItem('probe-phase', 'sending');
   update();
   return;
 }
 if (phase === 'sending') {
   check(first.value === firstWords, 'The first draft survives the script reload.');
   check(second?.value === secondWords, 'The second draft survives when its picture is gone.');
   if (failures.length) {
     await realFetch('/results', {method:'POST', body:JSON.stringify(failures)});
     return;
   }
   const form = first.form;
   const before = document.querySelector('[data-images]');
   form.requestSubmit(form.querySelector('button[value=feedback]'));
   for (let count = 0; count < 60 && document.querySelector('[data-images]') === before; count++) {
     await new Promise(resolve => setTimeout(resolve, 50));
   }
   sessionStorage.setItem('probe-phase', 'sent');
   location.reload();
   return;
 }
 check(first.value === '', 'The confirmed draft stays clear after reload.');
 check(second?.value === secondWords, 'The second draft remains after the send.');
 await realFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();</script>""".replace("FIRST", first["id"]).replace("SECOND", second["id"]).replace("FRESH", fresh)
        remove_picture = ("""<script>
if (sessionStorage.getItem('probe-phase')) document.querySelector('#image-SECOND').remove();
</script>""").replace("SECOND", second["id"])
        markup = page.replace(f"<script>{images.SCRIPT}", remove_picture + f"<script>{images.SCRIPT}")
        self.assertEqual(firefox_probe_results(markup.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_removed_picture_drafts_reload_without_duplicate_cards(self) -> None:
        stale = self.register("Removed picture")
        saved = self.register("Picture with a saved answer")
        for number in (1, 2):
            self.submit(self.feedback_body(saved, f"Question {number}?", "question"))
            images.answer_question(self.root, saved["id"], f"Q{number}", f"Answer {number}.")
        images.delete(self.root, stale["id"])
        with patch.object(change_page, "send_message", side_effect=RuntimeError("owner offline")):
            with self.assertRaises(images.AnswerNotSent):
                self.submit(self.feedback_body(saved, "Use a darker border."))
        images.delete(self.root, saved["id"])
        drafts: list[tuple[str, dict[str, str]]] = []
        for record, words in ((stale, "Keep these words."), (saved, "Use a shorter title.")):
            identity = record["id"]
            token = images.request_token(images.console_token(self.root), identity)
            round_id = images.feedback_round({"Q1", "Q2"} if record == saved else set())
            drafts.append((identity, {"words": words, "token": token, "round": round_id, "title": record["title"]}))
        seed = (f"<script>history.replaceState(null, '', '#image={saved['id']}');"
                + "if (!sessionStorage.getItem('draft-probe')) {"
                + "sessionStorage.setItem('images.answer-drafts:'+location.pathname, "
                + json.dumps(json.dumps(drafts)) + ");}</script>").encode()
        probe = r"""<script>
(async () => {
 const [stale,saved] = IDS;
 const failures = [], check = (ok, message) => {if (!ok) failures.push(message);};
 const root = document.querySelector('[data-images]');
 const draft = document.getElementById('image-draft-'+stale);
 const card = root.querySelector('[data-removed-image="'+saved+'"]');
 const error = () => document.querySelector('[data-image-draft] [data-image-status]')?.textContent;
 check(draft?.querySelector('textarea')?.value === 'Keep these words.', 'The feedback form keeps the stale words.');
 check(draft?.querySelector('[value=feedback]') && !draft.innerText.includes('Discard draft'),
       'The feedback form can send the stale words.');
 check(root.querySelectorAll('article').length === 2, 'The linked removed picture and the draft each have one card.');
 check(card?.querySelector('img') && card.querySelector('[data-saved-image-answer]'), 'The picture shows the saved feedback.');
 check(card?.querySelector('textarea')?.value === 'Use a shorter title.', 'The different draft stays editable.');
 const fold = card?.querySelector('[data-log-toggle]');
 const earlier = fold && document.getElementById(fold.getAttribute('aria-controls'));
 const newest = card?.querySelector('[data-question="Q2"]');
 check(newest?.getClientRects().length && newest.textContent.includes('Answer 2.'), 'The newest answer is visible.');
 check(earlier?.hidden && earlier.querySelector('[data-question="Q1"]'), 'The earlier question starts folded.');
 fold?.click();
 check(earlier && !earlier.hidden, 'The fold opens on the card with the saved feedback.');
 const phase = sessionStorage.getItem('draft-probe');
 if (!phase) {
   const realFetch = window.fetch.bind(window);
   window.fetch = (url, options) => url.startsWith(location.pathname) && options?.method !== 'POST'
     ? Promise.resolve(new Response('', {status:503})) : realFetch(url, options);
   card.querySelector('[value=feedback]').click();
   for (let step = 0; step < 80 && !error()?.includes('offline'); step++) {
     await new Promise(resolve => setTimeout(resolve, 25));
   }
   check(error()?.startsWith('The owner is offline.'), 'The failed submission shows the error.');
   sessionStorage.setItem('draft-probe', JSON.stringify(failures));
   location.reload();
 } else {
   check(error()?.startsWith('The owner is offline.'), 'The reload restores the error from the failed submission.');
   await fetch('/results', {method:'POST',body:JSON.stringify([...JSON.parse(phase), ...failures])});
 }
})().catch(error => fetch('/results', {method:'POST',body:JSON.stringify([String(error)])}));
</script>""".replace("IDS", json.dumps([stale["id"], saved["id"]]))
        ordinary = images.render(self.status).split(f'<article data-removed-image="{saved["id"]}">'.encode(), 1)[1]
        self.assertIn(b'Earlier questions', ordinary.split(b'</article>', 1)[0])
        page = images.render(self.status, linked_image=saved["id"]).replace(b"<head>", b"<head>" + seed)
        self.assertEqual(firefox_probe_results(page.replace(b"</body>", probe.encode() + b"</body>"),
                                               post_page=lambda _: (400, b'{"reason":"The owner is offline."}')), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_grouped_feedback_keeps_the_older_saved_words_when_refresh_fails(self) -> None:
        record = self.register()
        identity = record["id"]
        with patch.object(change_page, "send_message", side_effect=RuntimeError("owner offline")):
            with self.assertRaises(images.AnswerNotSent):
                self.submit(self.feedback_body(record, "Use a darker border."))
        images.delete(self.root, identity)
        seed = """<script>
sessionStorage.setItem('images.answer-drafts:'+location.pathname, JSON.stringify(DRAFTS));
</script>""".replace("DRAFTS", json.dumps([[identity, {
            "words": "Use a shorter title.", "token": images.request_token(images.console_token(self.root), identity),
            "round": images.feedback_round(set()),
        }]]))
        probe = r"""<script>
(async () => {
 const realFetch = window.fetch.bind(window), failures = [];
 const card = document.querySelector('[data-removed-image]');
 const feedback = card.querySelector('[value=feedback]');
 const saved = card.querySelector('[data-saved-image-answer]');
 let refresh = false;
 window.fetch = (url, options) => {
   if (url === location.pathname && options?.method !== 'POST') {
     refresh = true;
     return Promise.resolve(new Response('', {status:503}));
   }
   return realFetch(url, options);
 };
 feedback.click();
 for (let step = 0; step < 80 && !refresh; step++) {
   await new Promise(resolve => setTimeout(resolve, 25));
 }
 if (!refresh) failures.push('The send must finish and request a refresh.');
 if (feedback.isConnected) failures.push('The sent draft must leave the card.');
 if (!saved.isConnected || !saved.getClientRects().length) {
   failures.push('The earlier saved words stay visible.');
 }
 await realFetch('/results', {method:'POST',body:JSON.stringify(failures)});
})().catch(error => fetch('/results', {method:'POST',body:JSON.stringify([String(error)])}));
</script>"""

        def post(data: bytes) -> tuple[int, bytes]:
            self.submit(data.decode())
            return 200, b'{"state":"done"}'

        page = images.render(self.status).replace(b"<head>", b"<head>" + seed.encode(), 1)
        self.assertEqual(firefox_probe_results(page.replace(b"</body>", probe.encode() + b"</body>"),
                                               post_page=post), [[]])
        self.assertEqual(len(self.sent), 1)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_picture_guard_blocks_a_second_submit_and_keeps_each_error(self) -> None:
        first = self.register("First picture")["id"]
        second = self.register("Second picture")["id"]
        page = images.render(self.status).decode()
        probe = r"""<script>
(async () => {
 const failures = [], check = (ok, message) => { if (!ok) failures.push(message); };
 const realFetch = window.fetch.bind(window), posts = [];
 const form = id => document.getElementById('feedback-' + id).form;
 const submit = button => button.form.dispatchEvent(new SubmitEvent('submit', {
   bubbles:true, cancelable:true, submitter:button
 }));
 const first = form('FIRST'), second = form('SECOND');
 const controls = ['feedback', 'question'].map(action => first.querySelector('button[value=' + action + ']'));
 check(controls.every(button => button.disabled), 'Empty words disable both sends.');
 first.elements.feedback.value = '   ';
 first.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 check(controls.every(button => button.disabled), 'Spaces disable both sends.');
 first.elements.feedback.value = 'Keep the title.';
 first.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 check(controls.every(button => !button.disabled), 'Words enable both sends.');
 second.elements.feedback.value = 'Use a darker border.';
 second.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 window.fetch = (url, options) => {
   if (url !== location.pathname) return realFetch(url, options);
   if (options?.method !== 'POST') return Promise.resolve(new Response(FRESH));
   return new Promise(resolve => posts.push({body: new URLSearchParams(options.body), resolve}));
 };
 submit(first.querySelector('button[value=feedback]'));
 check([...first.querySelectorAll('button')].every(button => button.disabled), 'The picture controls are disabled.');
 submit(first.querySelector('button[value=approved]'));
 const saved = Object.keys(localStorage).filter(key => key.startsWith('console-save:'))
   .map(key => JSON.parse(localStorage[key]));
 check(saved.some(entry => entry.item.includes('First picture') && entry.button === 'Send Feedback'),
       'The save identifies the picture and the button.');
 check(posts.length === 1, 'The picture accepts one submit at a time.');
 submit(second.querySelector('button[value=feedback]'));
 check(posts.length === 2, 'Another picture can submit.');
 for (const [index, post] of posts.entries()) {
   post.resolve(new Response(JSON.stringify({reason:'Fixture failure ' + index}), {status:400}));
 }
 for (let step = 0; step < 80 && first.isConnected; step++) {
   await new Promise(resolve => setTimeout(resolve, 25));
 }
 check(form('FIRST').querySelector('[data-image-status]').textContent.startsWith('Fixture failure 0'),
       'The first card keeps its error.');
 check(form('SECOND').querySelector('[data-image-status]').textContent.startsWith('Fixture failure 1'),
       'The second card keeps its error.');
 check(form('FIRST').elements.feedback.value === 'Keep the title.', 'The first card keeps its draft.');
 await realFetch('/results', {method:'POST',body:JSON.stringify(failures)});
})().catch(error => fetch('/results', {method:'POST',body:JSON.stringify([String(error)])}));
</script>""".replace("FIRST", first).replace("SECOND", second).replace("FRESH", json.dumps(page).replace("<", r"\u003c"))
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_each_picture_answer_leaves_at_the_press_and_returns_with_its_words_on_failure(self) -> None:
        # List 3134: each console page action is async (docs/console_pages.md).
        identities = [self.register(f"Picture {action}")["id"] for action in ("approved", "feedback", "question")]
        page = images.render(self.status).decode()
        probe = r"""<script>
(async () => {
 const failures = [], check = (ok, message) => { if (!ok) failures.push(message); };
 const realFetch = window.fetch.bind(window), posts = [];
 const form = id => document.getElementById('feedback-' + id).form;
 const shown = id => Boolean(form(id).closest('article').getClientRects().length);
 window.fetch = (url, options) => {
   if (url !== location.pathname) return realFetch(url, options);
   if (options?.method !== 'POST') return Promise.resolve(new Response(FRESH));
   return new Promise(resolve => posts.push(resolve));
 };
 for (const [action, id] of Object.entries(IDS)) {
   form(id).elements.feedback.value = 'Keep the title.';
   form(id).elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
   const button = form(id).querySelector('button[value=' + action + ']');
   button.form.dispatchEvent(new SubmitEvent('submit', {bubbles:true, cancelable:true, submitter:button}));
   check(!shown(id), 'The ' + action + ' card leaves at the press.');
   check(form(id).querySelector('[data-image-status]').hidden && form(id).querySelector('[data-save-wait]').hidden, 'The stored ' + action + ' save shows no status.');
 }
 check(posts.length === 3, 'Each press sends its answer.');
 for (const resolve of posts) resolve(new Response(JSON.stringify({reason:'Fixture failure'}), {status:400}));
 for (let step = 0; step < 80 && !Object.values(IDS).every(shown); step++) {
   await new Promise(resolve => setTimeout(resolve, 25));
 }
 for (const [action, id] of Object.entries(IDS)) {
   check(shown(id), 'The ' + action + ' card returns after the failure.');
   check(form(id).elements.feedback.value === 'Keep the title.', 'The ' + action + ' card keeps its words.');
   check(form(id).querySelector('[data-image-status]').textContent.startsWith('Fixture failure'),
         'The ' + action + ' card shows the failure.');
 }
 // The browser stores no copy of the next save.
 const store = Storage.prototype.setItem;
 Storage.prototype.setItem = function(key, value) {
   if (key.startsWith('console-save:')) throw new DOMException('Full', 'QuotaExceededError');
   store.call(this, key, value);
 };
 const id = IDS.feedback, status = () => form(id).querySelector('[data-image-status]');
 const wait = () => form(id).querySelector('[data-save-wait]');
 const send = () => form(id).querySelector('button[value=feedback]');
 for (let step = 0; step < 80 && send().disabled; step++) await new Promise(resolve => setTimeout(resolve, 25));
 send().click();
 check(posts.length === 4, 'The next press sends its answer.');
 check(shown(id) && form(id).elements.feedback.readOnly, 'The card stays closed in view.');
 check([...form(id).querySelectorAll('button')].every(button => Number(getComputedStyle(button).opacity) < 1), 'The buttons look off.');
 check(status().hidden && !wait().hidden && wait().textContent === 'Sending your words. Keep this page open.',
       'The closed box says why.');
 check(form(id).elements.feedback.compareDocumentPosition(wait()) & Node.DOCUMENT_POSITION_FOLLOWING &&
       wait().nextElementSibling.matches('.review-actions'), 'The line stands between the box and the buttons.');
 posts[3](new Response(JSON.stringify({reason:'Fixture failure'}), {status:400}));
 for (let step = 0; step < 80 && send().disabled; step++) await new Promise(resolve => setTimeout(resolve, 25));
 check(!form(id).elements.feedback.readOnly && status().textContent.startsWith('Fixture failure') &&
       wait().hidden && !wait().textContent, 'The refusal opens the box and replaces the reason.');
 send().click();
 const line = wait();
 check(posts.length === 5 && status().hidden && !line.hidden && line.textContent === 'Sending your words. Keep this page open.', 'The next wait shows the line.');
 posts[4](new Response(JSON.stringify({state:'done'})));
 for (let step = 0; step < 80 && line.isConnected; step++) await new Promise(resolve => setTimeout(resolve, 25));
 check(!line.isConnected && line.hidden && !line.textContent, 'The line goes away after the accepted save.');
 await realFetch('/results', {method:'POST',body:JSON.stringify(failures)});
})().catch(error => fetch('/results', {method:'POST',body:JSON.stringify([String(error)])}));
</script>""".replace("IDS", json.dumps(dict(zip(("approved", "feedback", "question"), identities)))).replace(
            "FRESH", json.dumps(page).replace("<", r"\u003c"))
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_an_answer_that_another_page_confirmed_leaves_as_after_a_save(self) -> None:
        identity = self.register()["id"]
        page = images.render(self.status).decode()
        probe = r"""<script>
(async () => {
 const failures = [], check = (ok, message) => { if (!ok) failures.push(message); };
 const realFetch = window.fetch.bind(window);
 const field = () => document.getElementById('feedback-IDENTITY');
 let posts = 0;
 window.fetch = async (url, options) => {
   if (String(url).endsWith('/confirm')) return Response.json({});
   if (url !== location.pathname) return realFetch(url, options);
   // The saved page of this test still has the card, so no refresh must end.
   if (options?.method !== 'POST') return new Promise(() => {});
   posts++;
   return Response.json({hold_state:'confirmed', reply:{answer:'', delivery_pending:false, detail_unavailable:true, state:'done'}},
                        {headers:{'X-Send-Hold-Outcome':'confirmed'}});
 };
 field().value = 'Keep the title.';
 field().dispatchEvent(new Event('input', {bubbles: true}));
 field().form.querySelector('button[value=feedback]').click();
 for (let step = 0; step < 80 && field(); step++) await new Promise(resolve => setTimeout(resolve, 25));
 check(!field(), 'The answered card leaves with its words.');
 check(!document.getElementById('image-action-failure').textContent, 'The page shows no failure.');
 check(posts === 1, 'The page sends the answer once.');
 await realFetch('/results', {method:'POST',body:JSON.stringify(failures)});
})().catch(error => fetch('/results', {method:'POST',body:JSON.stringify([String(error)])}));
</script>""".replace("IDENTITY", identity)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_an_unproved_answer_returns_with_its_words(self) -> None:
        identity = self.register()["id"]
        page = images.render(self.status).decode()
        probe = r"""<script>
(async () => {
 const failures = [], check = (ok, message) => { if (!ok) failures.push(message); };
 const realFetch = window.fetch.bind(window);
 const field = document.getElementById('feedback-IDENTITY');
 const status = field.form.querySelector('[data-image-status]');
 window.fetch = async (url, options) => {
   if (String(url).endsWith('/confirm')) return Response.json({});
   if (url !== location.pathname) return realFetch(url, options);
   if (options?.method !== 'POST') return new Promise(() => {});
   return Response.json({hold_state:'confirmed'}, {headers:{'X-Send-Hold-Outcome':'confirmed'}});
 };
 field.value = 'Keep the title.';
 field.dispatchEvent(new Event('input', {bubbles: true}));
 field.form.querySelector('button[value=feedback]').click();
 for (let step = 0; step < 80 && !status.textContent; step++) await new Promise(resolve => setTimeout(resolve, 25));
 check(status.textContent === REASON, 'The card shows the reason. ' + status.textContent);
 check(Boolean(field.closest('article')?.getClientRects().length), 'The card returns.');
 check(field.value === 'Keep the title.', 'The card keeps its words.');
 await realFetch('/results', {method:'POST',body:JSON.stringify(failures)});
})().catch(error => fetch('/results', {method:'POST',body:JSON.stringify([String(error)])}));
</script>""".replace("IDENTITY", identity).replace("REASON", json.dumps(page_frame.UNCONFIRMED_SAVE))
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_retry_changes_at_the_press_and_shows_a_failed_read(self) -> None:
        _ = self.register()
        page = images.render(self.status).decode()
        probe = r"""<script>
(async () => {
 const failures = [], check = (ok, message) => { if (!ok) failures.push(message); };
 const realFetch = window.fetch.bind(window);
 document.querySelector('[data-images]').insertAdjacentHTML('afterbegin',
   '<p role="status">Unavailable sources · image x. <button type="button" data-retry-image-read>Retry</button></p>');
 const retry = document.querySelector('[data-retry-image-read]');
 let finish;
 window.fetch = (url, options) => url === location.pathname && options?.method !== 'POST'
   ? new Promise(resolve => { finish = resolve; }) : realFetch(url, options);
 retry.click();
 check(retry.disabled, 'Retry changes at the press.');
 for (let step = 0; step < 80 && !finish; step++) await new Promise(resolve => setTimeout(resolve, 25));
 finish?.(new Response('', {status:503}));
 for (let step = 0; step < 80 && retry.disabled; step++) await new Promise(resolve => setTimeout(resolve, 25));
 check(!retry.disabled, 'Retry is available again after the failed read.');
 check(document.getElementById('image-action-failure').textContent.includes('Update failed: HTTP 503'),
       'The failed read shows itself.');
 await realFetch('/results', {method:'POST',body:JSON.stringify(failures)});
})().catch(error => fetch('/results', {method:'POST',body:JSON.stringify([String(error)])}));
</script>"""
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_ordinary_reload_restores_unsent_picture_words(self) -> None:
        record = self.register()
        probe = r"""<script>
(async () => {
 const feedback = document.getElementById('feedback-IMAGEID');
 const words = 'Keep the title.\nUse a darker border.';
 if (!sessionStorage.getItem('typed')) {
   feedback.value = words;
   feedback.dispatchEvent(new Event('input', {bubbles:true}));
   sessionStorage.setItem('typed', 'yes');
   location.reload();
   return;
 }
 const failures = feedback.value === words ? [] : ['The ordinary reload must restore the unsent words.'];
 await fetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();</script>""".replace("IMAGEID", record["id"])
        page = images.render(self.status).replace(b"</body>", probe.encode() + b"</body>")
        self.assertEqual(firefox_probe_results(page), [[]])

    def test_a_card_from_before_i21_that_posts_not_approved_gets_a_clear_refusal(self) -> None:
        record = self.register()
        with self.assertRaisesRegex(question_record.AnswerRefused, "^Not Approved was removed. Use Send Feedback.$"):
            self.submit(self.feedback_body(record, "", "not approved"))
        self.assertEqual(self.sent, [])
        self.assertIn(record["id"], images.render(self.status).decode())

    def test_feedback_goes_to_the_owner_session_and_hides_the_image_but_keeps_it(self) -> None:
        record = self.register("Panel counts", look_for=("Check the counts.", "Check their order."))
        self.submit(self.feedback_body(record, "  The counts are wrong.  "))
        assert self.owner is not None
        self.assertEqual(len(self.sent), 1)
        recipient, sender, message = self.sent[0]
        self.assertEqual((recipient, sender), (f"staff:{self.owner.id}", "images"))
        self.assertEqual(message, "\n".join((
            "From the user (via the Mockups page): your image is not approved. The feedback follows.",
            "Feedback: The counts are wrong.",
            f"Image: http://127.0.0.1:8765/images/{record['id']}/image.png",
            "Title: Panel counts", "Look for:", "- Check the counts.", "- Check their order.",
            "For: Phase console-images",
            "Show the user a new picture unless the feedback asks you to skip it.")))
        folder = self.root / image_store.IMAGES_FOLDER / record["id"]
        self.assertTrue((folder / "image.png").is_file())
        self.assertIn("feedback_at", image_store.read_record(folder))
        self.assertNotIn(record["id"], images.render(self.status).decode())
        images.delete(self.root, record["id"])
        self.assertEqual(images.records(self.root), [])

    def test_feedback_that_reaches_no_one_keeps_the_image_shown(self) -> None:
        record = self.register()
        with patch.object(change_page, "send_message", side_effect=RuntimeError("session gone")) as send:
            with self.assertRaisesRegex(images.AnswerNotSent, "session gone"):
                self.submit(self.feedback_body(record, "Wrong colors."))
        send.assert_called_once()
        self.assertEqual(images.records(self.root), [record])
        self.assertIn(record["id"], images.render(self.status).decode())

    def test_feedback_refuses_empty_text_and_an_unknown_action(self) -> None:
        record = self.register()
        token = images.request_token(images.console_token(self.root), record["id"])
        for body, reason in ((self.feedback_body(record, "   "), "enter feedback"),
                             (urlencode({"image": record["id"], "token": token, "action": "move"}), "use the form")):
            with self.subTest(reason=reason), self.assertRaisesRegex(question_record.AnswerRefused, reason):
                self.submit(body)
        self.assertEqual((images.records(self.root), self.sent), ([record], []))


# The question page records each interval timer, so a probe can control the timer that the page starts at load.
QUESTION_TIMERS = r"""
window.pageIntervals = new Map();
const startPageInterval = window.setInterval.bind(window), stopPageInterval = window.clearInterval.bind(window);
window.setInterval = (run, delay, ...values) => {
 const id = startPageInterval(run, delay, ...values);
 window.pageIntervals.set(id, {run, delay});
 return id;
};
window.clearInterval = id => {
 window.pageIntervals.delete(id);
 stopPageInterval(id);
};
"""


class ImageQuestionTests(ImagesFixture):
    def ask(self, record: image_store.ImageRecord, words: str = 'Which check passed?') -> None:
        self.submit(urlencode({'image': record['id'],
            'token': images.request_token(images.console_token(self.root), record['id']),
            'action': 'question', 'feedback': words}))

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser questions')
    def test_a_saved_question_shows_its_pasted_picture_and_not_the_path(self) -> None:
        saved = review_submissions.pasted_image_folder() / ('ab12' * 5 + '.png')
        saved.parent.mkdir(parents=True)
        _ = saved.write_bytes(PNG)
        record = self.register('Question with a picture')
        self.ask(record, f'Image: {saved}\n\nThis whole area is shaded.\n\nWhy is that?')
        images.answer_question(self.root, record['id'], 'Q1', 'The shade marks the changed part.')
        probe = r'''<script>(async () => {
 const failures = [], check = (ok, message) => {if (!ok) failures.push(message);};
 try {
  const question = document.querySelector('[data-image] .page-question');
  const text = question.innerText;
  check(text.includes('This whole area is shaded.') && text.includes('Why is that?'), 'The question keeps its words.');
  check(!text.includes('Image:') && !text.includes('/pasted/'), 'The question must not show the path of its picture.');
  const picture = question.querySelector('a[data-image-zoom] img');
  check(picture?.getAttribute('src') === '/console/pasted-image?name=PICTURE' && picture.checkVisibility()
    && picture.getBoundingClientRect().height > 50, 'The question must show its picture.');
 } catch (error) { failures.push(String(error)); }
 await fetch('/results', {method: 'POST', body: JSON.stringify(failures)});
})();</script></body>'''.replace('PICTURE', saved.name)
        page = pasted_image.with_assets(images.render(self.status)).replace(b'</body>', probe.encode())
        self.assertEqual(firefox_probe_results(page, window_size=(1440, 1000), dark=True), [[]])

    def test_image_reply_review_runs_before_the_write_lock(self) -> None:
        record = self.register()
        self.ask(record)
        identity = record["id"]
        store = image_store.ImageQuestionStore(images.images_root(self.root))
        before = store.questions(identity)
        reply = "Step B passed."
        failure = review.RuleFailure("console-standard-5", "Step B")
        with (patch.object(file_lock, "exclusive", wraps=file_lock.exclusive) as locked,
              patch.object(review, "review_question") as reader):
            def reject(*_args: object, **_kwargs: object) -> review.QuestionReviewFailed:
                locked.assert_not_called()
                return review.QuestionReviewFailed(reply, (), (failure,))

            reader.side_effect = reject
            # List 2495: the failed reply still saves at the first call.
            images.answer_question(self.root, identity, "Q1", reply)
            reader.assert_any_call(review.QuestionKey(f"reply/image/{identity}/Q1", ""), reply, console_kind="reply")
        self.assertNotEqual(store.questions(identity), before)

    def test_image_question_reply_rewrite_uses_the_answer_fields(self) -> None:
        record = self.register()
        self.ask(record)
        identity = record["id"]
        store = image_store.ImageQuestionStore(images.images_root(self.root))
        text = "The panel opens.\n\nBoth labels fit."
        runner = ConsoleEditingReviewer((
            {"title": "", "text": f"  {text}  \n"},
            {"verdict": "send", "title": "", "body": text, "action": None, "questions": [],
             "failed_rules": [], "preserves_original": True},
        ))
        _ = write_config_fixture(self.temporary / "config" / "notify.conf", "review_timeout_seconds=60\n")
        with (patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(self.temporary / "notify")}),
              patch.object(review, "review_question") as reader,
              patch.object(review, "GUIDE", self.temporary),
              patch.object(review, "reviewer_environment", return_value=({}, "claude2")),
              patch.object(review, "reviewer_binary", return_value=review.ResolvedReviewerBinary(Path("claude"))),
              patch.object(review, "run_process", new=runner)):
            images.answer_question(self.root, identity, "Q1", "Open /tmp/layout.toml. Both labels fit.")
            self.assertTrue(runner.prompts[1].endswith(f"\nDraft:\n{text}"))
            reader.assert_not_called()
        self.assertEqual(len(runner.prompts), 2)
        saved = store.questions(identity)[0].answer
        self.assertIsInstance(saved, question_record.Answer)
        assert saved is not None
        self.assertEqual(saved.text, text)

    def test_feedback_completion_keeps_an_answer_received_during_delivery_visible_and_new(self) -> None:
        for action in ('feedback', 'approved'):
            with self.subTest(action=action):
                record = self.register()
                pages = tuple(page for page in console.read_pages() if page.identity == 'images')
                self.assertEqual(console.news(self.root, pages, 'images'), ())
                self.ask(record)
                self.assertEqual(console.news(self.root, pages, 'changes'), ())

                def answer_during_delivery(recipient: str, sender: str, message: str, *,
                                           key: str, recipient_key: str, **_options: str) -> None:
                    self.assertTrue(key.startswith("review:"))
                    self.assertEqual(recipient_key, self.owner_id())
                    images.answer_question(self.root, record['id'], 'Q1', 'The gate passed.')
                    self.capture(recipient, sender, message)

                with patch.object(change_page, 'send_message', side_effect=answer_during_delivery):
                    _ = images.send_answer(self.root, record['id'], action, 'Check the gate.')
                stored = image_store.read_record(images.images_root(self.root) / record['id'])
                self.assertNotIn('feedback_at', stored)
                content = images.render(self.status).decode()
                self.assertIn(record['id'], content)
                self.assertIn('The gate passed.', content)
                self.assertIn(record['id']+':Q1', images.waiting_images(console.NewsRequest(self.root)))
                self.assertEqual(console.news(self.root, pages, 'changes'), ('images',))
                self.assertEqual(console.news(self.root, pages, 'images'), ())

    def test_late_picture_line_keeps_the_feedback_receipt(self) -> None:
        record = self.register()
        body = self.feedback_body(record, "Keep the gate.")
        self.submit(body)
        directory = images.images_root(self.root)
        key, = image_store.read_answers(directory, record["id"])["attempts"]
        line = "Picture 1 (gate.png) The browser could not read the picture."
        for _ in range(2):
            self.assertEqual(images.attach_answer_picture(self.root, record["id"], key, line), (self.owner_id(),))
        self.submit(body)
        answer, = image_store.read_answers(directory, record["id"])["attempts"].values()
        self.assertEqual(answer["message"].splitlines().count(line), 1)
        self.assertIn("Keep the gate.", answer["message"])
        self.assertEqual(len(self.sent), 1)

    def test_late_picture_goes_to_each_recipient_that_has_the_words(self) -> None:
        _keeper, producer, item = self.list_item()
        record = images.register(self.shot, "Picture for the item", self.owner_id(), "Phase console-images", list_item=item.id)
        self.submit(self.feedback_body(record, "Keep the gate."))
        directory = images.images_root(self.root)
        answers = image_store.read_answers(directory, record["id"])
        (key, attempt), = answers["attempts"].items()
        self.assertEqual(attempt["recipients"], [self.owner_id(), producer.id])
        for confirmed in ([self.owner_id(), producer.id], [self.owner_id()], []):
            with self.subTest(confirmed=confirmed):
                attempt["confirmed"] = list(confirmed)
                image_store.write_answers(directory, answers)
                line = f"Picture {len(confirmed) + 1} (gate.png) /gate.png"
                for _ in range(2):
                    self.assertEqual(images.attach_answer_picture(self.root, record["id"], key, line), tuple(confirmed))
                message = image_store.read_answers(directory, record["id"])["attempts"][key]["message"]
                self.assertEqual(message.splitlines().count(line), 1)

    def test_repeated_feedback_preserves_a_new_answer_without_resending(self) -> None:
        record = self.register()
        self.ask(record)
        self.sent.clear()
        keys: list[str] = []

        def send(recipient: str, sender: str, message: str, *options: str
                 ) -> tuple[send_result.ConfirmedSendOutcome, str]:
            self.assertEqual(options[options.index("--recipient-key") + 1], self.owner_id())
            key = options[options.index("--key") + 1]
            first = key not in keys
            if first:
                self.capture(recipient, sender, message)
            keys.append(key)
            return question_outcome("sent" if first else "skipped")

        body = urlencode({"image": record["id"], "action": "feedback", "feedback": "Check the gate.",
                          "token": images.request_token(images.console_token(self.root), record["id"])})
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", side_effect=send)):
            self.submit(body)
            images.answer_question(self.root, record["id"], "Q1", "The gate passed.")
            self.submit(body)
        self.assertEqual(len(keys), 1)
        self.assertEqual(len(self.sent), 1)
        saved = image_store.read_record(images.images_root(self.root) / record["id"])
        self.assertNotIn("feedback_at", saved)
        self.assertIn("The gate passed.", images.render(self.status).decode())

    def test_feedback_retry_keeps_an_answer_received_after_an_unconfirmed_send(self) -> None:
        record = self.register()
        self.ask(record)
        body = urlencode({"image": record["id"], "action": "feedback", "feedback": "Check the gate.",
                          "token": images.request_token(images.console_token(self.root), record["id"])})
        attempts: list[str] = []
        outcomes: Iterator[Literal["pending", "skipped"]] = iter(("pending", "skipped"))

        def send(_recipient: str, _sender: str, _message: str, *, key: str,
                 recipient_key: str, **_options: bool) -> Literal["pending", "skipped"]:
            self.assertEqual(recipient_key, self.owner_id())
            attempts.append(key)
            return next(outcomes)

        with patch.object(change_page, "send_message", side_effect=send):
            result = images.submit(self.root, body, self.status)
            assert isinstance(result, images.ImageAnswerSent)
            self.assertTrue(result.pending)
            images.answer_question(self.root, record["id"], "Q1", "The gate passed.")
            self.submit(body)
            self.submit(body)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(set(attempts)), 1)
        saved = image_store.read_record(images.images_root(self.root) / record["id"])
        self.assertNotIn("feedback_at", saved)
        self.assertIn(f'data-image="{record["id"]}"', images.render(self.status).decode())

    def test_new_approval_sends_once_after_an_answer_reopens_the_image(self) -> None:
        record = self.register()
        identity = record["id"]
        folder = images.images_root(self.root) / identity
        self.ask(record)
        self.sent.clear()
        token = images.console_token(self.root)
        keys: list[str] = []

        def approval() -> str:
            current = image_store.read_record(folder)
            card = images.card(current, token, staff.snapshot(), 3)
            fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', card))
            return urlencode({**fields, "action": "approved"})

        def send(recipient: str, sender: str, message: str, *options: str
                 ) -> tuple[send_result.ConfirmedSendOutcome, str]:
            key = options[options.index("--key") + 1]
            first = key not in keys
            if first:
                self.capture(recipient, sender, message)
            keys.append(key)
            return question_outcome("sent" if first else "skipped")

        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", side_effect=send)):
            first_post = approval()
            self.submit(first_post)
            self.assertIn("feedback_at", image_store.read_record(folder))
            images.answer_question(self.root, identity, "Q1", "The gate passed.")
            self.assertIn("The gate passed.", images.render(self.status).decode())
            self.submit(first_post)
            self.assertNotIn("feedback_at", image_store.read_record(folder))
            fresh_post = approval()
            self.submit(fresh_post)
            self.assertIn("feedback_at", image_store.read_record(folder))
            self.assertNotIn(identity, images.render(self.status).decode())
            self.submit(fresh_post)

        self.assertEqual(len(keys), 2)
        self.assertNotEqual(keys[0], keys[1])
        self.assertEqual(len(self.sent), 2)

    def test_confirmed_feedback_retry_hides_the_image_after_a_failed_write(self) -> None:
        record = self.register()
        self.ask(record)
        images.answer_question(self.root, record["id"], "Q1", "The gate passed.")
        body = urlencode({"image": record["id"], "action": "feedback", "feedback": "Check the gate.",
                          "token": images.request_token(images.console_token(self.root), record["id"])})
        folder = images.images_root(self.root) / record["id"]
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome",
                           return_value=question_outcome("sent")) as send):
            with (patch.object(image_store, "write_record", side_effect=OSError("The feedback write failed.")),
                  self.assertRaisesRegex(OSError, "The feedback write failed.")):
                self.submit(body)
            self.assertNotIn("feedback_at", image_store.read_record(folder))
            self.assertIn("The gate passed.", images.render(self.status).decode())
            self.submit(body)
        self.assertEqual(send.call_count, 1)
        self.assertIn("feedback_at", image_store.read_record(folder))
        self.assertNotIn(record["id"], images.render(self.status).decode())

    def test_startup_sends_a_started_image_question_again_with_one_message_id(self) -> None:
        record = self.register()
        delivery = images.ask_question(self.root, record["id"], "Which check passed?", self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        path = self.status.path(delivery.page, delivery.row)
        with (patch.object(change_page, "send_question", side_effect=SystemExit),
              self.assertRaises(SystemExit)):
            change_page.deliver(delivery, self.status)
        sending = change_page.read_question_attempt(path)
        self.assertEqual(sending.state, delivery_state.QuestionSendState.SENDING)
        transport = FakeQuestionTransport()
        with patch.object(change_page, "send_question", side_effect=transport.send):
            for _ in range(2):
                change_page.recover_review_messages(change_page.DeliveryStatus(self.root))
        self.assertEqual(transport.calls, [sending.message_id])
        restored = change_page.read_question_attempt(path)
        self.assertEqual(restored.state, delivery_state.QuestionSendState.SENT)
        self.assertEqual(restored.attempt_id, sending.attempt_id)

    def test_startup_closes_an_unsent_question_for_a_removed_picture(self) -> None:
        for keep_files in (False, True):
            with self.subTest(keep_files=keep_files):
                identity = self.register()["id"]
                delivery = images.ask_question(self.root, identity, "Which check passed?", self.status)
                assert isinstance(delivery, change_page.MessageDelivery)
                path = self.status.path(delivery.page, delivery.row)
                assert isinstance(delivery, change_page.PageQuestionSend)
                assert isinstance(delivery.job, change_page.QuestionJob)
                _ = delivery.job.release()
                folder = images.images_root(self.root) / identity
                if keep_files:
                    images.delete(self.root, identity)
                    self.assertTrue((folder / image_store.RECORD).is_file())
                    with self.assertRaisesRegex(question_record.AnswerRefused, f"no image {identity}"):
                        _ = images.ask_question(self.root, identity, "Which check passed?", self.status)
                    with self.assertRaisesRegex(question_record.AnswerRefused, f"no image {identity}"):
                        images.answer_question(self.root, identity, "Q1", "The gate passed.")
                else:
                    shutil.rmtree(folder)
                change_page.recover_review_messages(change_page.DeliveryStatus(self.root))
                saved = change_page.read_question_attempt(path)
                self.assertEqual(saved.state, delivery_state.QuestionSendState.UNKNOWN)
                self.assertIsInstance(saved.owner, delivery_state.NoQuestionSendOwner)
                self.assertEqual((saved.earlier_unconfirmed, saved.error), (False, ""))
                self.assertEqual(self.sent, [])

    def test_feedback_started_after_an_answer_still_hides_the_image(self) -> None:
        record = self.register()
        self.ask(record)
        images.answer_question(self.root, record['id'], 'Q1', 'The gate passed.')
        _ = images.send_answer(self.root, record['id'], 'feedback', 'Use a larger title.')
        stored = image_store.read_record(images.images_root(self.root) / record['id'])
        self.assertIn('feedback_at', stored)
        self.assertNotIn(record['id'], images.render(self.status).decode())
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset())

    def test_an_asked_image_leaves_the_page_and_its_answer_returns_as_new(self) -> None:
        record = self.register('Check <the> table', look_for=('Check the first row.',))
        pages = tuple(page for page in console.read_pages() if page.identity == 'images')
        self.assertEqual(console.news(self.root, pages, 'images'), ())
        self.ask(record)
        folder = images.images_root(self.root) / record['id']
        stored = image_store.read_record(folder)
        questions = image_store.ImageQuestionStore(images.images_root(self.root)).questions(record['id'])
        self.assertEqual([(question.question_id, question.words, question.answer) for question in questions],
                         [('Q1', 'Which check passed?', None)])
        self.assertTrue((folder / record['file']).is_file())
        card = images.render(self.status).decode()
        self.assertNotIn(f'data-image="{record["id"]}"', card)
        self.assertNotIn('Which check passed?', card)
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset())
        self.assertEqual(console.news(self.root, pages, 'changes'), ())
        assert self.owner is not None
        self.assertEqual(self.sent[0][0], f"staff:{self.owner.id}")
        self.assertIn(f"Images {record['id']}: Ask question", self.sent[0][2])
        self.assertIn("Check <the> table\nLook for:\n- Check the first row.\n"
                      + f"{change_page.PICTURE_CHANGE_LINE}\nWhich check passed?\n", self.sent[0][2])
        self.assertIn(f"--id {record['id']} --question Q1 --text", self.sent[0][2])
        saved = change_page.image_question_target(folder / image_store.RECORD, stored).saved(questions[0])
        self.assertTrue(saved.matches_message(self.sent[0][2]))
        # A question saved before the change line still matches its delivery.
        self.assertTrue(saved.matches_message(self.sent[0][2].replace(f"\n{change_page.PICTURE_CHANGE_LINE}", "")))
        # An unrelated feedback mark must not prevent the answer from returning.
        stored['feedback_at'] = datetime.now(UTC).isoformat()
        image_store.write_record(folder, stored)
        with redirect_stdout(StringIO()) as output:
            code = images.main(['answer', '--id', record['id'], '--question', 'Q1', '--text', '<Passed> & checked'])
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), 'answered Check <the> table\n')
        stored = image_store.read_record(folder)
        self.assertNotIn('feedback_at', stored)
        card = images.render(self.status).decode()
        self.assertIn('Which check passed?', card)
        self.assertIn('&lt;Passed&gt; &amp; checked', card)
        self.assertNotIn('waiting for an answer', card)
        for action in ('approved', 'feedback', 'question'):
            self.assertIn(f'name="action" value="{action}"', card)
        self.assertNotIn('value="not approved"', card)
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset((record['id']+':Q1',)))
        self.assertEqual(console.news(self.root, pages, 'changes'), ('images',))
        self.assertEqual(console.news(self.root, pages, 'images'), ())
        self.assertEqual(console.news(self.root, pages, 'changes'), ())
        self.assertEqual(len(self.sent), 1)

    def test_repeat_asks_send_once_and_a_later_question_gets_the_next_id(self) -> None:
        record = self.register()
        other = self.register('Second image')
        self.ask(record)
        self.ask(record)
        self.assertEqual(len(self.sent), 1)
        images.answer_question(self.root, record['id'], 'Q1', 'The first check.')
        self.ask(record, 'Which repair worked?')
        self.ask(other)
        store = image_store.ImageQuestionStore(images.images_root(self.root))
        self.assertEqual([question.question_id for question in store.questions(record['id'])], ['Q1', 'Q2'])
        self.assertEqual([question.question_id for question in store.questions(other['id'])], ['Q1'])
        self.assertEqual(len(self.sent), 3)

    def test_a_card_returns_after_all_its_questions_have_answers_in_numeric_order(self) -> None:
        record = self.register()
        for number in range(1, 11):
            self.ask(record, f'Question number {number}?')
        images.answer_question(self.root, record['id'], 'Q2', 'Second answer')
        images.answer_question(self.root, record['id'], 'Q1', 'First answer')
        source = images.render(self.status).decode()
        self.assertEqual(len(self.sent), 10)
        self.assertEqual(len(image_store.ImageQuestionStore(images.images_root(self.root)).questions(record['id'])), 10)
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset())
        self.assertNotIn(f'data-image="{record["id"]}"', source)
        for number in reversed(range(3, 11)):
            images.answer_question(self.root, record['id'], f'Q{number}', f'Answer number {number}.')
        source = images.render(self.status).decode()
        before_fold, fold = source.split('<div class="list-log-fold"', 1)
        fold_content = fold.split('</div>', 1)[0]
        self.assertEqual(re.findall(r'data-question="(Q\d+)"', before_fold), ['Q10'])
        self.assertEqual(re.findall(r'data-question="(Q\d+)"', fold_content), [f'Q{number}' for number in range(1, 10)])
        self.assertIn('<h3>Answer</h3><p>First answer</p>', source)
        self.assertIn('<h3>Answer</h3><p>Second answer</p>', source)
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset((record['id']+':Q10',)))

    def test_a_card_without_questions_has_no_fold(self) -> None:
        record = self.register()
        content = images.render(self.status).decode()
        card = content.split(f'<article id="image-{record["id"]}"', 1)[1].split('</article>', 1)[0]
        self.assertNotIn('data-question=', card)
        self.assertNotIn('data-log-toggle', card)

    def test_an_earlier_failed_question_stays_above_the_fold(self) -> None:
        record = self.register()
        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", "owner offline")),
              patch.object(change_page, "alert_delivery_failures")):
            self.ask(record, 'Which send failed?')
        self.ask(record, 'Which check is open?')
        self.ask(record, 'Which check has an answer?')
        self.ask(record, 'Which check is newest?')
        images.answer_question(self.root, record['id'], 'Q3', 'The earlier answer.')
        images.answer_question(self.root, record['id'], 'Q4', 'The newest answer.')

        content = images.render(self.status).decode()
        card = content.split(f'<article id="image-{record["id"]}"', 1)[1].split('</article>', 1)[0]
        visible, history = card.split('<div class="list-log-fold"', 1)
        self.assertEqual(re.findall(r'data-question="(Q\d+)"', visible), ['Q4', 'Q1'])
        self.assertIn('<h3>Answer</h3><p>The newest answer.</p>', visible)
        self.assertIn('<p>Which send failed?</p>' + change_page.question_failure_html(True), visible)
        self.assertIn('Earlier questions <b>2</b>', visible)
        self.assertEqual(re.findall(r'data-question="(Q\d+)"', history), ['Q2', 'Q3'])
        self.assertIn('<h3>Question — waiting for an answer</h3><p>Which check is open?</p>', history)
        self.assertIn('<h3>Answer</h3><p>The earlier answer.</p>', history)
        self.assertNotIn('data-question-delivery-failed', history)

    def test_a_failed_question_send_keeps_the_record_and_retries_the_same_question(self) -> None:
        record = self.register()
        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", "owner offline")) as send,
              patch.object(change_page, "alert_delivery_failures")):
            self.ask(record)
        send.assert_called_once()
        content = images.render(self.status).decode()
        self.assertEqual(content.count(change_page.question_failure_html(True)), 1)
        self.assertIn(f'data-image="{record["id"]}"', content)
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset((record['id'],)))
        paths = list(self.root.glob(change_page.DELIVERY_PREFIX+'*'))
        self.assertEqual(len(paths), 1)
        saved = change_page.read_question_attempt(paths[0])
        self.assertEqual(saved.state, delivery_state.QuestionSendState.FAILED)
        self.assertEqual(saved.error, 'owner offline')
        self.status: change_page.DeliveryStatus = change_page.DeliveryStatus(self.root)
        pending = images.ask_question(self.root, record['id'], 'Which check passed?', self.status)
        content = images.render(self.status).decode()
        self.assertNotIn(f'data-image="{record["id"]}"', content)
        self.assertIn(f'data-waiting-images="{record["id"]}"', content)
        change_page.deliver(pending, self.status)
        self.assertEqual(change_page.read_question_attempt(paths[0]).state, delivery_state.QuestionSendState.SENT)
        self.ask(record)
        self.assertEqual(len(self.sent), 1)
        questions = image_store.ImageQuestionStore(images.images_root(self.root)).questions(record['id'])
        self.assertEqual(len(questions), 1)
        self.assertEqual(questions[0].question_id, 'Q1')
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset())

    def test_a_failed_question_goes_again_until_the_owner_has_it(self) -> None:
        record = self.register()
        refused = question_outcome("refused", "owner offline")
        with (patch.object(change_page, "send_question",
                           side_effect=[refused, refused, question_outcome()]) as send,
              patch.object(change_page, "alert_delivery_failures") as alert, redirect_stderr(StringIO())):
            self.ask(record)
            self.assertTrue(change_page.has_unsent_questions(self.status))
            for _ in range(3):
                change_page.resend_questions(self.status)
        path, = self.root.glob(change_page.DELIVERY_PREFIX + '*')
        saved = change_page.read_question_attempt(path)
        self.assertEqual(saved.state, delivery_state.QuestionSendState.SENT)
        self.assertEqual([call.args for call in send.call_args_list],
                         [(self.owner_id(), saved.message, saved.message_id)] * 3)
        # The alert transport sends one message for one attempt ID.
        self.assertEqual({cast(str, call.kwargs["attempt"]) for call in alert.call_args_list}, {saved.attempt_id})
        self.assertFalse(change_page.has_unsent_questions(self.status))

    def test_an_answered_question_does_not_go_again(self) -> None:
        record = self.register()
        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", "owner offline")),
              patch.object(change_page, "alert_delivery_failures"), redirect_stderr(StringIO())):
            self.ask(record)
        images.answer_question(self.root, record['id'], 'Q1', 'The gate passed.')
        self.sent.clear()
        with patch.object(change_page, "send_question") as send:
            change_page.resend_questions(self.status)
            change_page.recover_review_messages(change_page.DeliveryStatus(self.root))
        send.assert_not_called()
        self.assertEqual(self.sent, [])
        self.assertFalse(change_page.has_unsent_questions(self.status))

    def test_startup_waits_for_the_sender_lock_before_recovery(self) -> None:
        record = self.register()
        delivery = images.ask_question(self.root, record['id'], 'Which check passed?', self.status)
        publish = change_page.publish_question_attempt

        def interrupt_after_send(path: Path, attempt: delivery_state.QuestionAttempt) -> None:
            if self.sent:
                raise OSError('Cannot write the send confirmation.')
            publish(path, attempt)

        with patch.object(change_page, 'publish_question_attempt', side_effect=interrupt_after_send):
            with self.assertRaisesRegex(OSError, 'Cannot write the send confirmation'):
                change_page.deliver(delivery, self.status)

        self.status = change_page.DeliveryStatus(self.root)
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        with file_lock.exclusive(Path(cast(str, delivery.job.lock.name))):
            change_page.recover_review_messages(self.status)
        sending = change_page.read_question_attempt(self.status.path(delivery.page, delivery.row))
        self.assertEqual(sending.attempt_id, delivery.attempt)
        self.assertEqual(sending.state, delivery_state.QuestionSendState.SENDING)
        self.assertEqual(len(self.sent), 1)
        content = images.render(self.status).decode()
        self.assertIn('Which check passed?', content)
        self.assertNotIn('Question not delivered.', content)
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset((record['id'],)))
        for _ in range(2):
            change_page.recover_review_messages(self.status)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(change_page.read_question_attempt(self.status.path(delivery.page, delivery.row)).state,
                         delivery_state.QuestionSendState.SENT)
        self.assertEqual(len(image_store.ImageQuestionStore(images.images_root(self.root)).questions(record['id'])), 1)

    def test_recovery_refusals_keep_the_first_send_result_unknown(self) -> None:
        record = self.register()
        delivery = images.ask_question(self.root, record['id'], 'Which check passed?', self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        publish = change_page.publish_question_attempt

        def fail_confirmation(path: Path, attempt: delivery_state.QuestionAttempt) -> None:
            if self.sent:
                raise OSError('Cannot write the send confirmation.')
            publish(path, attempt)

        with patch.object(change_page, 'publish_question_attempt', side_effect=fail_confirmation):
            with self.assertRaisesRegex(OSError, 'Cannot write the send confirmation'):
                change_page.deliver(delivery, self.status)

        self.status = change_page.DeliveryStatus(self.root)
        with patch.object(change_page, "send_question",
                          return_value=question_outcome("refused", "owner offline")) as send:
            change_page.recover_review_messages(self.status)
            self.ask(record)
            for call in send.call_args_list:
                self.assertEqual(call, send.call_args_list[0])
            send.assert_called()
        path = self.status.path(delivery.page, delivery.row)
        saved = change_page.read_question_attempt(path)
        self.assertEqual(saved.state, delivery_state.QuestionSendState.FAILED)
        self.assertTrue(saved.earlier_unconfirmed)
        questions = image_store.ImageQuestionStore(images.images_root(self.root)).questions(record['id'])
        self.assertEqual([question.question_id for question in questions], ['Q1'])

    def test_ready_write_failure_keeps_the_saved_question_and_shows_a_notice(self) -> None:
        record = self.register()
        publish = change_page.publish_question_attempt

        def fail_intent_update(path: Path, attempt: delivery_state.QuestionAttempt) -> None:
            if attempt.state is delivery_state.QuestionSendState.READY:
                raise OSError('Cannot update the send intent.')
            publish(path, attempt)

        with patch.object(change_page, 'publish_question_attempt', side_effect=fail_intent_update):
            self.ask(record)

        path, = self.root.glob(change_page.DELIVERY_PREFIX + '*')
        failed = change_page.read_question_attempt(path)
        self.assertEqual(failed.state, delivery_state.QuestionSendState.FAILED)
        self.assertEqual(failed.error, 'Cannot update the send intent.')
        self.assertEqual(self.sent, [])
        self.assertIn('Question not delivered.', images.render(self.status).decode())

        self.status = change_page.DeliveryStatus(self.root)
        change_page.recover_review_messages(self.status)
        self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('--question Q1', self.sent[0][2])
        self.assertNotIn('Question not delivered.', images.render(self.status).decode())
        questions = image_store.ImageQuestionStore(images.images_root(self.root)).questions(record['id'])
        self.assertEqual([question.question_id for question in questions], ['Q1'])

    def test_a_pending_send_goes_again_until_the_owner_has_it(self) -> None:
        record = self.register()
        with patch.object(change_page, 'send_question', return_value=question_outcome('pending')) as send:
            self.ask(record)
        path, = self.root.glob(change_page.DELIVERY_PREFIX + '*')
        attempt = change_page.read_question_attempt(path)
        self.assertEqual(attempt.state, delivery_state.QuestionSendState.UNKNOWN)
        send.assert_called_once_with(self.owner_id(), attempt.message, attempt.message_id)
        self.assertFalse(self.status.has_deferred_studio_notices())
        outcomes = [question_outcome('pending'), question_outcome('skipped')]
        with patch.object(change_page, 'send_question', side_effect=outcomes) as resend:
            for _ in range(3):
                change_page.resend_questions(self.status)
        self.assertEqual(resend.call_args_list, send.call_args_list * 2)
        self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)
        self.assertFalse(change_page.has_unsent_questions(self.status))

    def test_malformed_question_delivery_metadata_renders_as_unknown(self) -> None:
        record = self.register()
        other = self.register('An image without a question')
        delivery = images.ask_question(self.root, record['id'], 'Which check passed?', self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        change_page.deliver(delivery, self.status)
        path = self.status.path(delivery.page, delivery.row)

        for saved in (None, {'source': str(delivery.page.review_list)}):
            with self.subTest(saved=saved):
                _ = path.write_text(json.dumps({'review_message': saved}))
                content = images.render(self.status).decode()
                self.assertIn(f'data-image="{record["id"]}"', content)
                self.assertIn(f'data-image="{other["id"]}"', content)
                self.assertNotIn('Question not delivered.', content)
                self.assertIn('<h3>Question — waiting for an answer</h3><p>Which check passed?</p>', content)
                self.assertEqual(images.waiting_images(console.NewsRequest(self.root)),
                                 frozenset((record['id'], other['id'])))

    def test_an_unreadable_sender_with_a_held_lock_prevents_a_second_send(self) -> None:
        record = self.register()
        words = 'Which check passed?'
        delivery = images.ask_question(self.root, record['id'], words, self.status)
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        with patch.object(process_start, "process_start", return_value=process_start.Unreadable("Cannot read the sender.")):
            content = images.render(self.status).decode()
            self.assertIn(words, content)
            self.assertNotIn('Question not delivered.', content)
            self.assertNotIn('Resend is unavailable until the sender can be checked.', content)
            self.assertNotIn('Enter the same words and press Ask question to send it again.', content)
            self.ask(record, words)
            self.assertEqual(self.sent, [])
        _ = delivery.job.release()
        content = images.render(self.status).decode()
        self.assertNotIn('Question not delivered.', content)
        change_page.recover_review_messages(self.status)
        self.assertEqual(len(self.sent), 1)

    def test_a_failed_send_mark_records_failure_before_transport_runs(self) -> None:
        record = self.register()
        delivery = images.ask_question(self.root, record['id'], 'Which check passed?', self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        with (patch.object(atomic_file, 'sync_folder', side_effect=OSError('Cannot sync the send mark.')),
              redirect_stderr(StringIO()) as output):
            change_page.deliver(delivery, self.status)
        path = self.status.path(delivery.page, delivery.row)
        self.assertIs(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.FAILED)
        self.assertIn("Cannot sync the send mark.", output.getvalue())
        self.assertEqual(self.sent, [])
        self.assertIn("Question not delivered.", images.render(self.status).decode())
        change_page.resend_questions(self.status)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("Question not delivered.", images.render(self.status).decode())

    def test_startup_sends_again_after_a_failed_failure_receipt(self) -> None:
        record = self.register()
        delivery = images.ask_question(self.root, record['id'], 'Which check passed?', self.status)
        publish = change_page.publish_question_attempt

        def fail_result(path: Path, attempt: delivery_state.QuestionAttempt) -> None:
            if attempt.state is delivery_state.QuestionSendState.FAILED:
                raise OSError("Cannot write the failure.")
            publish(path, attempt)

        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", "owner offline")) as send,
              patch.object(change_page, "publish_question_attempt", side_effect=fail_result),
              redirect_stderr(StringIO()) as errors):
            change_page.deliver(delivery, self.status)
        send.assert_called_once()
        self.assertFalse(self.status.has_deferred_studio_notices())
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("Cannot write the failure.", errors.getvalue())
        alert, = self.sent
        self.assertIn("Change review delivery needs attention", alert[2])
        self.assertIn("owner offline", alert[2])
        self.status = change_page.DeliveryStatus(self.root)
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        with file_lock.exclusive(Path(cast(str, delivery.job.lock.name))):
            change_page.recover_review_messages(self.status)
        self.assertEqual(self.sent, [alert])

        for _ in range(2):
            change_page.recover_review_messages(self.status)
        questions = image_store.ImageQuestionStore(images.images_root(self.root)).questions(record['id'])
        self.assertEqual([question.question_id for question in questions], ['Q1'])
        self.assertEqual(len(self.sent), 2)
        self.assertIn("--question Q1", self.sent[1][2])

    def test_empty_questions_and_unknown_or_answered_ids_preserve_the_image(self) -> None:
        record = self.register()
        with self.assertRaisesRegex(question_record.AnswerRefused, 'Enter a question first'):
            self.ask(record, '  ')
        self.assertEqual((images.records(self.root), self.sent), ([record], []))
        self.ask(record)
        with redirect_stderr(StringIO()) as error:
            self.assertEqual(images.main(['answer', '--id', record['id'], '--question', 'Q9', '--text', 'Wrong']), 1)
        self.assertIn('Unknown question. Use --question Q1.', error.getvalue())
        images.answer_question(self.root, record['id'], 'Q1', 'First answer')
        before = images.records(self.root)
        with self.assertRaisesRegex(question_record.AnswerRefused, 'already has an answer'):
            images.answer_question(self.root, record['id'], 'Q1', 'Changed answer')
        self.assertEqual(images.records(self.root), before)
        self.assertTrue((images.images_root(self.root) / record['id'] / record['file']).is_file())

    def test_an_older_record_needs_no_question_field_or_migration(self) -> None:
        record = self.register()
        folder = images.images_root(self.root) / record['id']
        original = (folder / image_store.RECORD).read_bytes()
        self.assertEqual(image_store.ImageQuestionStore(images.images_root(self.root)).questions(record['id']), ())
        self.assertIn('Ask question', images.render(self.status).decode())
        self.assertEqual((folder / image_store.RECORD).read_bytes(), original)
        self.assertNotIn('questions', image_store.read_record(folder))

    def test_invalid_question_data_is_not_silently_dropped(self) -> None:
        record = self.register()
        folder = images.images_root(self.root) / record['id']
        fields = cast(dict[str, object], json.loads((folder / image_store.RECORD).read_text()))
        invalid_question: dict[str, object] = {}
        invalid_questions: tuple[object, ...] = (False, [invalid_question])
        for questions in invalid_questions:
            fields['questions'] = questions
            _ = (folder / image_store.RECORD).write_text(json.dumps(fields))
            with self.subTest(questions=questions), self.assertRaises(ValueError):
                _ = image_store.read_record(folder)


    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser questions')
    def test_a_direct_link_to_a_waiting_image_shows_only_the_wait_status(self) -> None:
        _ = self.register('Another image')
        probe = r'''
async (find, whenPageShows, check) => {
 const shown = element => !!element?.getClientRects().length;
 const status = document.querySelector('[data-image-waiting]');
 check(shown(status) && status.textContent === 'The owner will answer this',
       'The waiting link shows one line.');
 check(![...document.querySelectorAll('[data-images] button')].some(shown),
       'The waiting link shows no action buttons.');
 check(![...document.querySelectorAll('[data-image]')].some(shown), 'The waiting link shows no cards.');
 await fetch('/fixture-answer', {method:'POST'});
 document.dispatchEvent(new Event('visibilitychange'));
 await whenPageShows('the returned image', () => shown(find('Question fixture')));
 check(!shown(status), 'The waiting line clears when the answer returns.');
}'''
        _ = self.run_question_browser(self.question_probe(probe), waiting_link=True)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser questions')
    def test_browser_removes_the_card_and_recounts_until_the_owner_answers(self) -> None:
        _ = self.register('Another image')
        probe = r'''
async (find, whenPageShows, check) => {
 const postFixture = path => fetch(path, {method:'POST', signal:AbortSignal.timeout(20000)});
 const refresh = () => {
  const list = document.querySelector('[data-images]');
  const replaced = whenPageShows('the refreshed image list', () => !list.isConnected);
  document.dispatchEvent(new Event('visibilitychange'));
  return replaced;
 };
 const card = () => find('Question fixture');
 const ask = () => card().querySelector('button[value="question"]');
 const count = () => document.querySelector('.group-count')?.textContent;
 const form = card().querySelector('form');
 check(count() === '2', 'The owner count includes both images.');
 check(ask().disabled, 'An empty question cannot be sent.');
 form.elements.feedback.value = 'Which check passed?';
 form.elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
 form.requestSubmit(ask());
 check(form.isConnected, 'The card stays until the request saves.');
 await whenPageShows('the card removed', () => !card());
 check(count() === '1', 'The owner count drops as soon as the card leaves.');
 check((await postFixture('/fixture-delivery')).ok, 'The fixture completes delivery.');
 await refresh();
 check(!card() && count() === '1', 'Delivery alone leaves the card out of the count.');
 check((await postFixture('/fixture-answer')).ok, 'The fixture records the answer.');
 await Promise.all([whenPageShows('the answered card', card), refresh()]);
 const question = card().querySelector('.page-question').textContent;
 check(question.includes('Which check passed?') && question.includes('The gate passed.'),
       'The returned card shows the question and answer.');
 check(!question.includes('waiting for an answer'), 'The returned card clears the waiting line.');
 check(card().querySelector('img') !== null, 'The image returns with the answer.');
 check(!card().querySelector('[data-question] [role="status"]'), 'The answer has no delivery notice.');
 const actions = [...card().querySelectorAll('button[name="action"]')].map(button => button.value);
 check(actions.join() === 'approved,feedback,question', 'All three answer buttons return.');
 check(count() === '2', 'The owner count includes the returned card.');
 card().querySelector('form').elements.feedback.value = 'Which check failed?';
 card().querySelector('form').elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
 card().querySelector('form').requestSubmit(ask());
 await whenPageShows('the card removed again', () => !card());
 check((await postFixture('/fixture-failure')).ok, 'The fixture records the delivery failure.');
 await refresh();
 await whenPageShows('the card with the failed question', card);
 check(count() === '2', 'The owner count includes the card after a delivery failure.');
 check(card().querySelector('[data-question="Q2"] [role="status"]').textContent ===
       'Question not delivered.', 'The card shows the delivery failure.');
 card().querySelector('form').elements.feedback.value = 'Which check failed?';
 card().querySelector('form').elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
 card().querySelector('form').requestSubmit(ask());
 await whenPageShows('the card removed after resend', () => !card());
 check((await postFixture('/fixture-resend')).ok, 'The fixture records the successful resend.');
 await refresh();
 check(!card() && count() === '1', 'The successful resend keeps the card out of the count.');
}'''
        requests = self.run_question_browser(self.question_probe(probe))
        self.assertEqual([(request['action'], request['feedback']) for request in requests],
                         [(['question'], ['Which check passed?']), (['question'], ['Which check failed?']),
                          (['question'], ['Which check failed?'])])
        self.assertEqual(len(self.sent), 3)
        self.assertIn('Change review delivery needs attention', self.sent[1][2])
        self.assertIn('--question Q2', self.sent[2][2])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser questions')
    def test_earlier_questions_fold_under_the_newest_question_and_keep_their_state(self) -> None:
        history = self.register('Three questions')
        single = self.register('One question')
        for number in range(1, 4):
            self.ask(history, f'Question number {number}?')
        for number in (2, 3, 1):
            images.answer_question(self.root, history['id'], f'Q{number}', f'Answer number {number}.')
        self.ask(single, 'The only question?')
        images.answer_question(self.root, single['id'], 'Q1', 'The only answer.')

        probe = r'''
async (find, whenPageShows, check, controlRefresh) => {
 const refresh = controlRefresh();
 const card = () => find('Three questions');
 const buttons = () => [...card().querySelectorAll('button')].filter(
  control => control.textContent.includes('Earlier questions'));
 const button = () => buttons()[0];
 const shown = element => !!element.getClientRects().length;
 const questions = root => [...root.querySelectorAll('[data-question]')];
 const visible = () => questions(card()).filter(shown).map(question => question.dataset.question).join();
 check(visible() === 'Q3', 'The card starts with only Q3 visible.');
 check(questions(card())[0].textContent.includes('Answer number 3.'), 'The newest answer is visible.');
 check(questions(find('One question')).filter(shown).length === 1, 'The single question is visible.');
 check(!find('One question').querySelector('button[aria-controls]'), 'A single question has no fold.');
 check(buttons().length === 1, 'The card has one Earlier questions control.');
 const toggle = button();
 check(toggle?.textContent.includes('Earlier questions 2'), 'The fold shows the number of earlier questions.');
 if (!toggle) return;
 const panel = document.getElementById(toggle.getAttribute('aria-controls'));
 check(panel?.hidden && toggle.getAttribute('aria-expanded') === 'false', 'The fold starts closed.');
 if (!panel) return;
 check(questions(panel).map(question => question.dataset.question).join() === 'Q1,Q2',
       'The fold contains Q1 and Q2 in order.');
 toggle.click();
 check(visible() === 'Q3,Q1,Q2' && toggle.getAttribute('aria-expanded') === 'true',
       'A click shows the earlier questions.');
 toggle.focus();
 const previous = card();
 await refresh();
 await whenPageShows('the refreshed card', () => card() && card() !== previous);
 check(visible() === 'Q3,Q1,Q2' && button()?.getAttribute('aria-expanded') === 'true',
       'The refresh keeps the fold open.');
 check(document.activeElement === button(), 'The refresh keeps focus on the fold button.');
 button().click();
 check(visible() === 'Q3' && button().getAttribute('aria-expanded') === 'false',
       'A second click hides the earlier questions.');
 const closed = card();
 await refresh();
 await whenPageShows('the refreshed card with the closed fold', () => card() && card() !== closed);
 check(visible() === 'Q3' && button()?.getAttribute('aria-expanded') === 'false',
       'The refresh keeps the fold closed.');
}'''
        _ = self.run_question_browser(self.question_probe(probe))

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser questions')
    def test_browser_retries_one_picture_ask_after_the_reply(self) -> None:
        probe = r'''
async (find, whenPageShows, check) => {
 const form = () => find('Question fixture')?.querySelector('form');
 const first = form();
 const submit = () => form().requestSubmit(form().querySelector('button[value="question"]'));
 first.elements.feedback.value = 'Which check failed?';
 first.elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
 submit();
 await whenPageShows('the removed card', () => !form());
}'''
        keeper, _, item = self.list_item()
        picture = images.register(self.shot, 'Question fixture', self.owner_id(), 'Phase console-images', list_item=item.id)

        def reply() -> None:
            _ = the_list.save_message(keeper.id, item.id, sender=self.owner_id(), action=list_exchange.ConversationAction.REPLY,
                                      words="The window check failed.", reply_to="Q1", request="reply/Q1")

        with patch.object(self, "register", return_value=picture):
            requests = self.run_question_browser(self.question_probe(probe), after_save=reply)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(len(list_records.load(keeper.id, item.id).questions), 1)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser questions')
    def test_browser_removes_a_saved_question_after_an_incomplete_success_body(self) -> None:
        probe = r'''
async (find, whenPageShows, check) => {
 const form = find('Question fixture').querySelector('form');
 form.elements.feedback.value = 'Was the gate checked?';
 form.elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
 form.requestSubmit(form.querySelector('button[value="question"]'));
 await whenPageShows('the card removed', () => !find('Question fixture'));
 check(form.querySelector('[data-image-status]').textContent === '', 'The form had no error.');
 check((await fetch('/fixture-delivery', {method:'POST'})).ok, 'The fixture completes delivery.');
}'''
        requests = self.run_question_browser(self.question_probe(probe), response_body=b'{"state":')
        self.assertEqual([(request['action'], request['feedback']) for request in requests],
                         [(['question'], ['Was the gate checked?'])] * 2)
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(len(self.sent), 1)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser questions')
    def test_timed_refresh_keeps_focus_and_selection_on_another_image(self) -> None:
        _ = self.register('Feedback fixture')
        probe = r'''
async (find, whenPageShows, check, controlRefresh) => {
 const tickRefresh = controlRefresh();
 const other = find('Feedback fixture');
 const question = find('Question fixture').querySelector('form');
 question.elements.feedback.value = 'Is this ready?';
 question.elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
 question.requestSubmit(question.querySelector('button[value="question"]'));
 await whenPageShows('the refreshed list without the asked card', () => !other.isConnected && !find('Question fixture'));
 const draft = () => find('Feedback fixture').querySelector('textarea');
 const old = draft();
 old.value = 'Keep editing this draft';
 old.focus();
 old.setSelectionRange(2, 9, 'backward');
 await Promise.all([
  whenPageShows('the replacement draft field', () => !old.isConnected),
  tickRefresh()
 ]);
 const fresh = draft();
 check(document.activeElement === fresh, 'The timed refresh keeps focus on the other card.');
 check(fresh.value === 'Keep editing this draft', 'The timed refresh keeps the draft.');
 check(fresh.selectionStart === 2 && fresh.selectionEnd === 9 && fresh.selectionDirection === 'backward',
       'The timed refresh keeps the selection and its direction.');
 fresh.setSelectionRange(4, 4);
 document.dispatchEvent(new Event('visibilitychange'));
 await whenPageShows('the visibility refresh', () => !fresh.isConnected);
 check(document.activeElement === draft() && draft().selectionStart === 4 && draft().selectionEnd === 4,
       'The visibility refresh keeps the caret.');
 // The visibility refresh still has to present its result on two render frames.
 const visible = draft();
 await Promise.all([
  whenPageShows('a timed refresh after the active visibility refresh', () => !visible.isConnected),
  tickRefresh()
 ]);
 check((await fetch('/fixture-delivery', {method: 'POST'})).ok, 'The fixture completes delivery.');
}'''
        _ = self.run_question_browser(self.question_probe(probe))

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser questions')
    def test_a_failed_send_result_write_keeps_the_card_out_and_does_not_resend(self) -> None:
        probe = r'''
async (find, whenPageShows, check) => {
 const card = () => find('Question fixture');
 const form = card().querySelector('form');
 const button = form.querySelector('button[value="question"]');
 form.elements.feedback.value = 'Is this ready?';
 form.elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
 const body = new URLSearchParams(new FormData(form, button));
 form.requestSubmit(button);
 await whenPageShows('the card removed', () => !card());
 check((await fetch('/fixture-delivery', {method: 'POST'})).ok, 'The fixture interrupts the result write.');
 check(!card(), 'A failed result write does not return the card.');
 check((await fetch(location.pathname, {method:'POST', body})).ok, 'The repeated request succeeds.');
 await fetch('/fixture-answer', {method:'POST'});
 document.dispatchEvent(new Event('visibilitychange'));
 await whenPageShows('the answered card', card);
 check(document.querySelectorAll('[data-question]').length === 1, 'The repeated request preserves the question ID.');
 check(Number(document.querySelector('[data-images]').dataset.refreshSeconds) > 0, 'The page keeps its timed read after an answer.');
}'''
        requests = self.run_question_browser(self.question_probe(probe), fail_result_write=True)
        self.assertEqual([request['feedback'] for request in requests], [['Is this ready?'], ['Is this ready?']])
        self.assertEqual(len(self.sent), 1)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser questions')
    def test_successful_question_retries_the_first_failed_refresh(self) -> None:
        probe = r'''
async (find, whenPageShows, check, controlRefresh) => {
 const tickRefresh = controlRefresh();
 const card = () => find('Question fixture');
 const form = card().querySelector('form');
 const status = () => document.querySelector('[data-page-status]').dataset.state;
 form.elements.feedback.value = 'Is this ready?';
 form.elements.feedback.dispatchEvent(new Event('input', {bubbles: true}));
 form.requestSubmit(form.querySelector('button[value="question"]'));
 await whenPageShows('the first refresh error', () => status() === 'Failed');
 check(!card(), 'The refresh failure does not return a saved card.');
 await Promise.all([
  whenPageShows('the page status after it retries', () => status() === 'Live'),
  tickRefresh()
 ]);
 check(!card(), 'The successful refresh still leaves the card out.');
 check((await fetch('/fixture-delivery', {method: 'POST'})).ok, 'The fixture completes delivery.');
}'''
        _ = self.run_question_browser(self.question_probe(probe), fail_first_refresh=True)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser actions')
    def test_successful_delete_shows_refresh_failure_outside_the_removed_card(self) -> None:
        probe = r'''
async (find, whenPageShows, check) => {
 const card = find('Question fixture'), form = card.querySelector('form');
 const notice = document.getElementById('image-action-failure');
 // A post without an action is the legacy delete.
 form.requestSubmit();
 await whenPageShows('the refresh failure', () => !notice.hidden);
 check(notice.textContent === 'Update failed: HTTP 503', 'The page notice shows the refresh error.');
 check(!card.isConnected, 'The deleted card stays out of the list.');
 check(form.querySelector('[data-image-status]').hidden, 'The removed card has no failure notice.');
 document.dispatchEvent(new Event('visibilitychange'));
 await whenPageShows('the cleared notice', () => notice.hidden);
 check(!find('Question fixture'), 'The refreshed list also leaves the deleted card out.');
}'''
        requests = self.run_question_browser(self.question_probe(probe), fail_first_refresh=True)
        self.assertEqual([request.get('action') for request in requests], [None])

    @staticmethod
    def question_probe(check_page: str) -> str:
        return r'''
(async () => {
 const failures = [];
 const check = (ok, message) => {if (!ok) failures.push(message);};
 const find = title => [...document.querySelectorAll('[data-image]')]
  .find(card => card.querySelector('.image-title').textContent === title);
 const browserNow = performance.now.bind(performance);
 const waitLimit = 12000;
 const whenPageShows = (name, predicate) => new Promise((resolve, reject) => {
  const observer = new MutationObserver(read);
  const timeout = setTimeout(() => {
   observer.disconnect();
   reject(new Error('The page did not show ' + name + '.'));
  }, waitLimit);
  function stop() {
   observer.disconnect();
   clearTimeout(timeout);
  }
  function read() {
   try {
    if (!predicate()) return;
    stop();
    resolve();
   } catch (error) {
    stop();
    reject(error);
   }
  }
  observer.observe(document.body, {attributes: true, childList: true, characterData: true, subtree: true});
  read();
 });
 const controlRefresh = () => {
  // Capture only the image refresh timer. Leave the page status clock active.
  const period = Number(document.querySelector('[data-images]').dataset.refreshSeconds) * 1000;
  const startInterval = window.setInterval.bind(window);
  const stopInterval = window.clearInterval.bind(window);
  let nextId = 0, elapsed = 0, timer = null;
  performance.now = () => browserNow() + elapsed;
  window.setInterval = (run, delay) => {
   if (delay !== period) return startInterval(run, delay);
   timer = {id: --nextId, run};
   return timer.id;
  };
  window.clearInterval = id => {
   if (timer?.id === id) timer = null;
   else stopInterval(id);
  };
  // The page starts its timer at load, before this control exists.
  for (const [id, interval] of window.pageIntervals) {
   if (interval.delay !== period) continue;
   stopInterval(id);
   timer = {id, run: interval.run};
  }
  function startRefresh() {
   if (!timer) throw new Error('The page did not schedule a refresh.');
   const fetchFromPage = window.fetch;
   let started = false;
   window.fetch = (url, options) => {
    if (url === location.pathname && options?.cache === 'no-store') started = true;
    return fetchFromPage.call(window, url, options);
   };
   try {
    elapsed += period;
    timer.run();
   } finally {
    window.fetch = fetchFromPage;
   }
   return started;
  }
  return async () => {
   // An active refresh can skip a tick until it presents its result.
   const deadline = browserNow() + waitLimit;
   while (browserNow() < deadline) {
    if (startRefresh()) return;
    await new Promise(resolve => requestAnimationFrame(resolve));
   }
   throw new Error('The scheduled refresh did not start.');
  };
 };
 try {await (CHECK_PAGE)(find, whenPageShows, check, controlRefresh);}
 catch (error) {failures.push(String(error));}
 await fetch('/results', {method: 'POST', body: JSON.stringify(failures)});
})();'''.replace('CHECK_PAGE', check_page)

    def run_question_browser(self, probe: str, *, response_body: bytes = b'{"state":"done"}',
                             fail_first_refresh: bool = False, fail_result_write: bool = False,
                             waiting_link: bool = False, after_save: Callable[[], None] | None = None
                             ) -> list[dict[str, list[str]]]:
        record = self.register('Question fixture')
        root = self.root
        identity = record['id']
        if waiting_link:
            self.ask(record)
        place = images.PAGE_PATH + (f'#image={identity}' if waiting_link else '')
        delivery_status = self.status
        settings = self.temporary / 'config' / 'review_links.conf'
        _ = settings.write_text(settings.read_text().replace('page_refresh_seconds=15', 'page_refresh_seconds=5'))
        results: list[list[str]] = []
        requests: list[dict[str, list[str]]] = []
        complete = threading.Event()
        first_refresh_failed = threading.Event()
        first_delivery_released = threading.Event()
        first_delivery_done = threading.Event()
        second_delivery_done = threading.Event()
        resend_done = threading.Event()

        def fail_result_sync(folder: Path) -> None:
            for path in folder.glob(change_page.DELIVERY_PREFIX + "*"):
                if change_page.read_question_attempt(path).state is delivery_state.QuestionSendState.SENT:
                    raise OSError("Cannot sync the delivery result.")
            sync(folder)

        sync = atomic_file.sync_folder

        class Probe(BaseHTTPRequestHandler):
            timeout: ClassVar[float | None] = 5

            def do_GET(self) -> None:
                if self.path == '/complete':
                    _ = complete.wait(TEST_HANG_GUARD_SECS)
                    self.send_response(204)
                    self.end_headers()
                    return
                route = urlsplit(self.path)
                if (route.path == images.PAGE_PATH and fail_first_refresh and requests
                        and not first_refresh_failed.is_set()):
                    first_refresh_failed.set()
                    self.send_error(503, 'The fixture cannot read the page.')
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'image/png' if self.path.endswith('.png') else 'text/html; charset=utf-8')
                self.end_headers()
                if self.path.endswith('.png'):
                    _ = self.wfile.write(PNG)
                elif route.path == images.PAGE_PATH:
                    linked = parse_qs(route.query).get('image', [''])[0]
                    page = images.render(delivery_status, linked_image=linked).decode()
                    page = page.replace('<head>', f'<head><script>{QUESTION_TIMERS}</script>', 1)
                    _ = self.wfile.write(page.replace('</body>', f'<script>{probe}</script></body>').encode())
                else:
                    _ = self.wfile.write(('<iframe src="'+place+'" width="1100" height="800"></iframe>'
                                          +'<img hidden src="/complete">').encode())

            def do_POST(self) -> None:
                payload = self.rfile.read(int(self.headers.get('Content-Length', '0'))).decode()
                delivery: change_page.MessageDelivery | change_page.NoMessageDelivery = change_page.NoMessageDelivery()
                body = b'{"state":"done"}'
                is_first_delivery = False
                if self.path == '/results':
                    results.append(cast(list[str], json.loads(payload)))
                    complete.set()
                elif self.path == '/fixture-answer':
                    images.answer_question(root, identity, 'Q1', 'The gate passed.')
                elif self.path == '/fixture-delivery':
                    first_delivery_released.set()
                    if not first_delivery_done.wait(5):
                        self.send_error(504, 'The fixture delivery did not finish.')
                        return
                elif self.path == '/fixture-failure':
                    if not second_delivery_done.wait(5):
                        self.send_error(504, 'The fixture delivery did not finish.')
                        return
                elif self.path == '/fixture-resend':
                    if not resend_done.wait(5):
                        self.send_error(504, 'The fixture resend did not finish.')
                        return
                elif self.path == images.PAGE_PATH:
                    requests.append(parse_qs(payload))
                    result = images.submit(root, payload, delivery_status)
                    if isinstance(result, change_page.MessageDelivery):
                        delivery = result
                        is_first_delivery = len(requests) == 1
                        if is_first_delivery:
                            body = response_body
                        if is_first_delivery and after_save is not None:
                            after_save()
                            self.send_error(503, "Lost the save result.")
                            return
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                # The page reads the complete reply before the delivery ends.
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    _ = self.wfile.write(body)
                    self.wfile.flush()
                finally:
                    if is_first_delivery:
                        if first_delivery_released.wait(TEST_HANG_GUARD_SECS):
                            if fail_result_write:
                                with patch.object(atomic_file, "sync_folder", side_effect=fail_result_sync):
                                    change_page.deliver(delivery, delivery_status)
                            else:
                                change_page.deliver(delivery, delivery_status)
                            first_delivery_done.set()
                    elif isinstance(delivery, change_page.MessageDelivery) and delivery.row.endswith('/Q2') and not second_delivery_done.is_set():
                        with patch.object(change_page, "send_question",
                                          return_value=question_outcome("refused", "The owner is unavailable.")):
                            change_page.deliver(delivery, delivery_status)
                        second_delivery_done.set()
                    else:
                        change_page.deliver(delivery, delivery_status)
                        if isinstance(delivery, change_page.MessageDelivery) and delivery.row.endswith('/Q2'):
                            resend_done.set()

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        def release() -> None:
            complete.set()
            first_delivery_released.set()

        self.run_firefox(Probe, complete, timeout=60, release=release)
        self.assertEqual(results, [[]])
        return requests


class ImagePairTests(ImagesFixture):
    def register_pair(self, title: str = "Panel counts") -> image_store.ImageRecord:
        after = self.temporary / "after.webp"
        _ = after.write_bytes(PNG[::-1])
        return images.register(after, title, self.owner_id(), "Phase image-pairs", before=self.shot)

    def test_a_pair_uses_one_record_and_keeps_both_files_after_delete(self) -> None:
        record = self.register_pair()
        folder = self.root / image_store.IMAGES_FOLDER / record["id"]
        self.assertEqual(sorted(path.name for path in folder.iterdir()), [image_store.RECORD, "after.webp", "before.png"])
        self.assertEqual(((folder / "before.png").read_bytes(), (folder / "after.webp").read_bytes()), (PNG, PNG[::-1]))
        self.assertEqual((record["file"], record.get("before")), ("after.webp", "before.png"))
        self.assertEqual(images.records(self.root), [record])
        images.delete(self.root, record["id"])
        self.assertEqual(((folder / "before.png").read_bytes(), (folder / "after.webp").read_bytes()), (PNG, PNG[::-1]))
        self.assertEqual(images.records(self.root), [])

    def test_a_failed_pair_copy_removes_the_draft_and_publishes_no_record(self) -> None:
        after = self.temporary / "after.png"
        _ = after.write_bytes(PNG)
        copy = shutil.copyfile

        def copy_image(source: Path, target: Path) -> str:
            if source == after:
                raise OSError("the after image cannot be copied")
            return str(copy(source, target))

        with patch("scripts.review_links.image_store.shutil.copyfile", side_effect=copy_image), \
                self.assertRaisesRegex(OSError, "the after image cannot be copied"):
            _ = images.register(after, "Cards", self.owner_id(), "Phase image-pairs", before=self.shot)
        self.assertEqual(list((self.root / image_store.IMAGES_FOLDER).iterdir()), [])
        self.assertEqual(images.records(self.root), [])

    def test_a_pair_with_a_bad_before_image_leaves_no_folder(self) -> None:
        text = self.temporary / "notes.txt"
        _ = text.write_text("not an image")
        for before, reason in ((text, "use one of"), (self.temporary / "absent.png", "no such image file")):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                _ = images.register(self.shot, "Cards", self.owner_id(), "Phase image-pairs", before=before)
        self.assertFalse((self.root / image_store.IMAGES_FOLDER).exists())

    def test_a_record_whose_before_is_not_text_stays_off_the_page(self) -> None:
        record = self.register_pair()
        folder = self.root / image_store.IMAGES_FOLDER / record["id"]
        stored = cast(dict[str, object], json.loads((folder / image_store.RECORD).read_text()))
        stored["before"] = 7
        _ = (folder / image_store.RECORD).write_text(json.dumps(stored))
        with redirect_stderr(StringIO()) as errors:
            self.assertEqual(images.records(self.root), [])
        self.assertIn("invalid image record", errors.getvalue())

    def test_command_files_a_pair_and_refuses_a_half_pair(self) -> None:
        after = self.temporary / "after.png"
        _ = after.write_bytes(PNG)
        output = StringIO()
        with redirect_stdout(output):
            code = images.main(["register", "--before", str(self.shot), "--after", str(after), "--title", "Cards",
                                "--look-for", "Check the row count.",
                                "--owner", self.owner_id(), "--phase", "image-pairs"])
        self.assertEqual(code, 0)
        record = images.records(self.root)[0]
        self.assertEqual((record["title"], record["look_for"]), ("Cards", ["Check the row count."]))
        origin = f"http://127.0.0.1:8765/images/{record['id']}"
        self.assertEqual(output.getvalue().splitlines(), [
            f"registered {record['id']}: {origin}/before.png {origin}/after.png",
            "Image link: http://127.0.0.1:8765/console/?page=images&at.images="
            + f"%2Fconsole%2Fimages.html%23image%3D{record['id']}"])
        for options in (["--before", str(self.shot)], ["--image", str(self.shot), "--after", str(after)], []):
            with self.subTest(options=options), redirect_stderr(StringIO()) as errors, \
                    self.assertRaises(SystemExit):
                _ = images.main(["register", *options, "--title", "Cards", "--owner", self.owner_id(),
                                 "--phase", "image-pairs"])
            self.assertIn("give --image, two or more --image with one --name each, or --before and --after",
                          errors.getvalue())
        self.assertEqual(images.records(self.root), [record])

    def test_a_pair_card_shows_before_then_after_with_one_form(self) -> None:
        record = self.register_pair("Look at <the> counts")
        card = images.card(record, "token", staff.snapshot(), 3)
        before, after = (f"/images/{record['id']}/before.png", f"/images/{record['id']}/after.webp")
        self.assertTrue(card.startswith(f'<article id="image-{record['id']}" class="pair" data-image='))
        self.assertIn(
            '<div class="image-pair" data-image-zoom-group>'
            + '<figure><figcaption>Before</figcaption>'
            + f'<a data-image-zoom data-image-zoom-label="Before" href="{before}" target="_blank" rel="noopener">'
            + f'<img src="{before}" alt="Before: Look at &lt;the&gt; counts" loading="lazy"></a></figure>'
            + '<figure><figcaption>After</figcaption>'
            + f'<a data-image-zoom data-image-zoom-label="After" href="{after}" target="_blank" rel="noopener">'
            + f'<img src="{after}" alt="After: Look at &lt;the&gt; counts" loading="lazy"></a></figure></div>'
            + '<form method="post" data-image-form ', card)
        self.assertEqual((card.count("<form"), card.count('value="approved"'), card.count('value="feedback"'),
                          card.count("<h2"), card.count("<dl")), (1, 1, 1, 1, 1))
        page = images.render(self.status).decode()
        self.assertEqual(page.count(page_frame.ZOOM_STYLE), 1)
        self.assertEqual(page.count(page_frame.ZOOM_SCRIPT), 1)
        # Hover or keyboard focus shows an arrow button's tip; a turned-off button shows none.
        focus_tip = "[data-image-zoom-step]:not([disabled]):focus-visible [data-image-zoom-tip]{visibility:visible}"
        hover_tip = ("@media (hover:hover){[data-image-zoom-step]:not([disabled]):hover [data-image-zoom-tip]"
                     "{visibility:visible}}")
        self.assertIn(focus_tip, page_frame.ZOOM_STYLE)
        self.assertIn(hover_tip, page_frame.ZOOM_STYLE)
        self.assertNotIn("<figure>", images.card(self.register(), "token", staff.snapshot(), 3))
        # A narrow card stacks the pair, before on top.
        self.assertIn("@container (max-width:599px){.image-pair{grid-template-columns:minmax(0,1fr)}}", images.STYLE)
        self.submit(urlencode({"image": record["id"], "action": "question", "feedback": "What changed?",
                               "token": images.request_token(images.console_token(self.root), record["id"])}))
        page = images.render(self.status).decode()
        self.assertNotIn(before, page)
        self.assertNotIn(after, page)
        images.answer_question(self.root, record["id"], "Q1", "The counts now match.")
        page = images.render(self.status).decode()
        self.assertLess(page.index(before), page.index(after))
        self.assertIn("The counts now match.", page)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_the_arrow_keys_and_buttons_show_the_before_and_after_pictures_in_the_large_view(self) -> None:
        _ = self.register_pair()
        _ = self.register()
        probe = """<script>
(async () => {
 const failures = [], check = (ok, text) => { if (!ok) failures.push(text); };
 const zoom = document.querySelector('[data-image-zoom-dialog]');
 const label = zoom.querySelector('[data-image-zoom-badge]');
 const [before, after] = document.querySelectorAll('[data-image-zoom-group] a[data-image-zoom]');
 const press = key => zoom.dispatchEvent(new KeyboardEvent('keydown', {key, bubbles:true, cancelable:true}));
 const shows = (link, text, step) => {
  check(zoom.open && zoom.querySelector('img').src === link.href, step + ' shows the ' + text + ' picture');
  check(!label.hidden && label.textContent === text, step + ' badges the picture ' + text);
  check(zoom.getAttribute('aria-label') === link.querySelector('img').alt, step + ' names the zoom ' + text);
 };
 const [left, right] = zoom.querySelectorAll('[data-image-zoom-step]');
 const tip = button => button.querySelector('[data-image-zoom-tip]');
 const tipShown = button => getComputedStyle(tip(button)).visibility === 'visible';
 after.click();
 shows(after, 'After', 'A click on After');
 check(!left.hidden && !left.disabled && left.getAttribute('aria-label') === 'Show Before', 'The left button shows Before');
 check(!right.hidden && right.disabled, 'The right button is off on the last picture');
 check(getComputedStyle(right).opacity === '0.3', 'An off button is dim');
 check(left.getAttribute('aria-keyshortcuts') === 'ArrowLeft' && right.getAttribute('aria-keyshortcuts') === 'ArrowRight',
       'Each button names its key for a screen reader');
 check(tip(left).textContent === 'Press ← to show Before' && tip(left).querySelector('kbd').textContent === '←',
       'The left tip names the key and the picture');
 check(!tipShown(left), 'The tip is hidden until hover or focus');
 left.focus();
 left.click();
 shows(before, 'Before', 'A click on the left button');
 check(left.disabled && !right.disabled && tip(right).textContent === 'Press → to show After',
       'On the first picture the left button is off and the right tip names After');
 check(document.activeElement === zoom, 'A button that turns off returns focus to the large view');
 right.click();
 shows(after, 'After', 'A click on the right button');
 press('ArrowRight');
 shows(after, 'After', 'The right arrow on the last picture');
 press('ArrowLeft');
 shows(before, 'Before', 'The left arrow');
 press('ArrowLeft');
 shows(before, 'Before', 'The left arrow on the first picture');
 press('ArrowRight');
 shows(after, 'After', 'The right arrow');
 zoom.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowLeft', altKey:true, bubbles:true, cancelable:true}));
 shows(after, 'After', 'Alt and the left arrow');
 const list = document.querySelector('[data-images]');
 list.replaceWith(list.cloneNode(true));
 const [freshBefore, freshAfter] = document.querySelectorAll('[data-image-zoom-group] a[data-image-zoom]');
 press('ArrowLeft');
 shows(freshBefore, 'Before', 'The left arrow after a page refresh');
 press('Escape');
 check(!zoom.open && document.activeElement === freshAfter, 'Escape returns focus to the link that opened the zoom');
 const single = document.querySelector('article:not(.pair) a[data-image-zoom]');
 single.click();
 check(zoom.open && label.hidden && label.textContent === '', 'A single image has no badge');
 check(left.hidden && right.hidden, 'A single image has no arrow buttons');
 press('ArrowLeft');
 check(zoom.querySelector('img').src === single.href, 'The arrows keep a single image');
 press('Escape');
 const frame = document.createElement('iframe');
 frame.src = '/mac';
 await new Promise(done => { frame.onload = done; document.body.append(frame); });
 const mac = frame.contentDocument;
 mac.querySelector('[data-image-zoom-group] a[data-image-zoom]').click();
 const macTip = mac.querySelector('[data-image-zoom-step="1"] [data-image-zoom-tip]');
 check(macTip.textContent === 'Press ▶ to show After', 'On a Mac the tip names the ▶ key');
 await fetch('/results', {method:'POST', body:JSON.stringify(failures)});
})().catch(error => fetch('/results', {method:'POST', body:JSON.stringify([String(error)])}));
</script><img src="/probe-complete" alt="" hidden>"""
        rendered = images.render(self.status).decode()
        page = rendered.replace("</body>", probe + "</body>").encode()
        # Firefox has no userAgentData, so navigator.platform alone selects the Mac keys.
        mac_platform = "<script>Object.defineProperty(Navigator.prototype,'platform',{get:()=>'MacIntel'})</script>"
        mac_page = rendered.replace("<head>", "<head>" + mac_platform, 1).encode()
        results: list[list[str]] = []
        complete = threading.Event()

        class Probe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/probe-complete":
                    # Keep Firefox alive until the checks report their result.
                    if not complete.wait(20):
                        self.send_error(504, "The browser checks did not complete.")
                        return
                    self.send_response(204)
                    self.end_headers()
                    return
                pages = {"/": page, "/mac": mac_page}
                body, kind = (pages[self.path], "text/html; charset=utf-8") if self.path in pages else (PNG, "image/png")
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.end_headers()
                _ = self.wfile.write(body)

            def do_POST(self) -> None:
                payload = self.rfile.read(int(self.headers["Content-Length"])).decode()
                results.append(cast(list[str], json.loads(payload)))
                complete.set()
                self.send_response(204)
                self.end_headers()

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        self.run_firefox(Probe, complete, release=complete.set)
        self.assertEqual(results, [[]], "The browser must complete every check without a failure.")

    def test_pair_feedback_names_the_before_and_after_images(self) -> None:
        record = self.register_pair()
        token = images.request_token(images.console_token(self.root), record["id"])
        self.submit(urlencode({"image": record["id"], "token": token, "feedback": "Good.",
                                            "action": "feedback"}))
        lines = self.sent[0][2].splitlines()
        self.assertEqual(lines[1:4], ["Feedback: Good.",
                                      f"Before: http://127.0.0.1:8765/images/{record['id']}/before.png",
                                      f"After: http://127.0.0.1:8765/images/{record['id']}/after.webp"])
        self.assertNotIn(record["id"], images.render(self.status).decode())


class ImageSequenceTests(ImagesFixture):
    def sequence_files(self) -> tuple[Path, Path, Path]:
        second, third = self.temporary / "second.webp", self.temporary / "third.png"
        _ = second.write_bytes(PNG[::-1])
        _ = third.write_bytes(PNG + b"3")
        return self.shot, second, third

    def register_sequence(self, title: str = "Walk the console pages") -> image_store.ImageRecord:
        files = self.sequence_files()
        names = ("Studio: the List", "Review <changes>", "Builds")
        return images.register(files[0], title, self.owner_id(), "Phase image-sequence",
                               sequence=tuple(zip(files, names, strict=True)))

    def test_a_sequence_is_one_record_with_its_named_images_in_order(self) -> None:
        record = self.register_sequence()
        folder = self.root / image_store.IMAGES_FOLDER / record["id"]
        self.assertEqual(sorted(path.name for path in folder.iterdir()),
                         [image_store.RECORD, "image-1.png", "image-2.webp", "image-3.png"])
        self.assertEqual([(folder / name).read_bytes() for name in ("image-1.png", "image-2.webp", "image-3.png")],
                         [PNG, PNG[::-1], PNG + b"3"])
        self.assertEqual(record["file"], "image-1.png")
        self.assertEqual(record.get("sequence"), [{"file": "image-1.png", "name": "Studio: the List"},
                                                  {"file": "image-2.webp", "name": "Review <changes>"},
                                                  {"file": "image-3.png", "name": "Builds"}])
        self.assertEqual(images.records(self.root), [record])
        images.delete(self.root, record["id"])
        self.assertEqual([(folder / name).read_bytes() for name in ("image-1.png", "image-2.webp", "image-3.png")],
                         [PNG, PNG[::-1], PNG + b"3"])
        self.assertEqual(images.records(self.root), [])

    def test_a_record_with_a_bad_sequence_stays_off_the_page(self) -> None:
        record = self.register_sequence()
        path = self.root / image_store.IMAGES_FOLDER / record["id"] / image_store.RECORD
        stored = cast(dict[str, object], json.loads(path.read_text()))
        good = cast(list[dict[str, str]], stored["sequence"])
        for sequence in (good[:1], [good[1], good[0]], [good[0], {"file": "../image-2.webp", "name": "Review"}],
                         [good[0], {"file": "image-2.webp", "name": " "}], [good[0], good[0]], "image-1.png"):
            with self.subTest(sequence=sequence):
                _ = path.write_text(json.dumps({**stored, "sequence": sequence}))
                with redirect_stderr(StringIO()) as errors:
                    self.assertEqual(images.records(self.root), [])
                self.assertIn("invalid image sequence", errors.getvalue())

    def test_register_refuses_a_bad_sequence_and_leaves_no_folder(self) -> None:
        first, second, _ = self.sequence_files()
        pair = ((first, "Studio"), (second, "Review"))
        cases: tuple[tuple[tuple[tuple[Path, str], ...], Path | None, bool, str], ...] = (
            (((first, "Studio"),), None, False, "two or more images"),
            (pair, second, False, "two or more images"),
            (pair, None, True, "two halves"),
            (((first, "Studio"), (second, "Two\nlines")), None, False, "one nonempty line"),
            (((first, "Studio"), (second, "")), None, False, "one nonempty line"),
            (((first, "Studio"), (second, "x" * 81)), None, False, "at most 80 characters"),
        )
        for sequence, before, two_halves, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                _ = images.register(first, "Pages", self.owner_id(), "Phase image-sequence",
                                    sequence=sequence, before=before, two_halves=two_halves)
        with self.assertRaisesRegex(ValueError, "starts with the image"):
            _ = image_store.register_file(second, self.root / image_store.IMAGES_FOLDER, sequence=pair)
        self.assertFalse((self.root / image_store.IMAGES_FOLDER).exists())

    def test_command_files_a_sequence_and_refuses_names_that_do_not_match(self) -> None:
        files = self.sequence_files()
        output = StringIO()
        with redirect_stdout(output):
            code = images.main(["register", *(item for path, name in zip(files, ("Studio", "Review", "Builds"), strict=True)
                                              for item in ("--image", str(path), "--name", name)),
                                "--title", "Pages", "--owner", self.owner_id(), "--phase", "image-sequence"])
        self.assertEqual(code, 0)
        record = images.records(self.root)[0]
        origin = f"http://127.0.0.1:8765/images/{record['id']}"
        self.assertEqual(output.getvalue().splitlines()[0],
                         f"registered {record['id']}: {origin}/image-1.png {origin}/image-2.webp {origin}/image-3.png")
        for options in (["--image", str(files[0]), "--image", str(files[1]), "--name", "Studio"],
                        ["--image", str(files[0]), "--name", "Studio"],
                        ["--image", str(files[0]), "--image", str(files[1]), "--name", "Studio", "--name", "Review",
                         "--before", str(files[2])]):
            with self.subTest(options=options), redirect_stderr(StringIO()) as errors, self.assertRaises(SystemExit):
                _ = images.main(["register", *options, "--title", "Pages", "--owner", self.owner_id(),
                                 "--phase", "image-sequence"])
            self.assertIn("two or more --image with one --name each", errors.getvalue())
        self.assertEqual(images.records(self.root), [record])

    def test_a_sequence_card_shows_the_first_image_its_place_and_name_with_one_form(self) -> None:
        record = self.register_sequence("Look at <the> pages")
        card = images.card(record, "token", staff.snapshot(), 3)
        identity = record["id"]
        first, second = f"/images/{identity}/image-1.png", f"/images/{identity}/image-2.webp"
        self.assertTrue(card.startswith(f'<article id="image-{identity}" data-image='))
        self.assertIn(
            f'<div class="image-sequence" id="sequence-{identity}" data-image-sequence tabindex="0" role="group" '
            + 'aria-label="3 images; the left and right arrow keys move between them"><div class="sequence-bar">'
            + f'<button type="button" id="sequence-{identity}-previous" data-sequence-move="-1" '
            + 'aria-label="Show the previous image" aria-keyshortcuts="ArrowLeft" disabled>‹</button>'
            + '<span class="sequence-place" aria-live="polite"><b data-sequence-index>1</b> of 3</span>'
            + f'<button type="button" id="sequence-{identity}-next" data-sequence-move="1" '
            + 'aria-label="Show the next image" aria-keyshortcuts="ArrowRight">›</button>'
            + '<span class="sequence-name" data-sequence-name>Studio: the List</span>', card)
        self.assertIn(
            '<div data-image-zoom-group><a data-image-zoom data-image-zoom-label="1 of 3: Studio: the List" '
            + f'data-sequence-image="0" data-sequence-label="Studio: the List" href="{first}" target="_blank" '
            + f'rel="noopener"><img src="{first}" alt="1 of 3: Studio: the List: Look at &lt;the&gt; pages" '
            + 'loading="lazy"></a><a data-image-zoom data-image-zoom-label="2 of 3: Review &lt;changes&gt;" '
            + 'data-sequence-image="1" data-sequence-label="Review &lt;changes&gt;" hidden '
            + f'href="{second}"', card)
        self.assertIn(
            f'<li><button type="button" id="sequence-{identity}-1" data-sequence-show="1" '
            + 'aria-label="Show image 2 of 3: Review &lt;changes&gt;" aria-current="false">'
            + f'<img src="{second}" alt="" loading="lazy"></button></li>', card)
        self.assertEqual((card.count("<form"), card.count("<h2"), card.count("<dl"), card.count("data-image-zoom-group"),
                          card.count("<a data-image-zoom"), card.count("data-sequence-show=")), (1, 1, 1, 1, 3, 3))
        self.assertNotIn("<figure>", card)
        # A touch screen, or a narrow card, has no key hint.
        self.assertIn("@media (pointer:coarse){.sequence-hint{display:none}}", images.STYLE)
        self.assertIn("@container (max-width:479px){.sequence-hint{display:none}}", images.STYLE)

    def test_sequence_feedback_names_each_image(self) -> None:
        record = self.register_sequence()
        token = images.request_token(images.console_token(self.root), record["id"])
        self.submit(urlencode({"image": record["id"], "token": token, "feedback": "Good.", "action": "feedback"}))
        origin = f"http://127.0.0.1:8765/images/{record['id']}"
        self.assertEqual(self.sent[0][2].splitlines()[1:5], [
            "Feedback: Good.", f"Studio: the List: {origin}/image-1.png",
            f"Review <changes>: {origin}/image-2.webp", f"Builds: {origin}/image-3.png"])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_the_arrow_keys_buttons_and_small_pictures_move_through_a_sequence(self) -> None:
        _ = self.register_sequence()
        probe = """<script>
(async () => {
 const failures = [], check = (ok, text) => { if (!ok) failures.push(text); };
 const box = () => document.querySelector('[data-image-sequence]');
 const shows = (index, step) => {
  const links = [...box().querySelectorAll('[data-sequence-image]')];
  check(links.every((link, place) => link.hidden === (place !== index)), step + ': only image ' + (index + 1) + ' shows');
  check(box().querySelector('[data-sequence-index]').textContent === String(index + 1), step + ': the place is ' + (index + 1));
  check(box().querySelector('[data-sequence-name]').textContent === links[index].dataset.sequenceLabel,
        step + ': the name is the shown image name');
  check([...box().querySelectorAll('[data-sequence-show]')].map(item => item.getAttribute('aria-current')).join()
        === [0, 1, 2].map(place => String(place === index)).join(), step + ': the small picture of the shown image is marked');
  const [back, next] = box().querySelectorAll('[data-sequence-move]');
  check(back.disabled === (index === 0) && next.disabled === (index === 2), step + ': the end buttons are off');
 };
 const press = (target, key, extra = {}) =>
  target.dispatchEvent(new KeyboardEvent('keydown', {key, bubbles:true, cancelable:true, ...extra}));
 shows(0, 'At the start');
 box().focus();
 press(box(), 'ArrowRight');
 shows(1, 'The right arrow');
 press(box(), 'ArrowRight', {shiftKey:true});
 shows(1, 'Shift and the right arrow');
 press(box(), 'ArrowRight');
 press(box(), 'ArrowRight');
 shows(2, 'The right arrow at the end');
 const next = box().querySelector('[data-sequence-move="1"]');
 box().querySelector('[data-sequence-move="-1"]').click();
 shows(1, 'The previous button');
 next.focus();
 next.click();
 shows(2, 'The next button');
 check(document.activeElement === box(), 'A button that turns off gives focus to the sequence');
 box().querySelector('[data-sequence-show="0"]').click();
 shows(0, 'A small picture');
 press(box().querySelector('[data-sequence-show="0"]'), 'ArrowRight');
 shows(1, 'The right arrow on a small picture');
 const list = document.querySelector('[data-images]');
 document.dispatchEvent(new Event('visibilitychange'));
 for (let wait = 0; wait < 100 && document.querySelector('[data-images]') === list; wait++) {
  await new Promise(done => setTimeout(done, 50));
 }
 check(document.querySelector('[data-images]') !== list, 'The page refreshes');
 shows(1, 'After a page refresh');
 const zoom = document.querySelector('[data-image-zoom-dialog]');
 box().querySelector('[data-sequence-image="1"]').click();
 check(zoom.open && zoom.querySelector('[data-image-zoom-badge]').textContent === '2 of 3: Review <changes>',
       'The zoom names the place and the image');
 press(zoom, 'ArrowRight');
 check(zoom.querySelector('[data-image-zoom-badge]').textContent === '3 of 3: Builds', 'The zoom moves to a hidden image');
 press(zoom, 'Escape');
 await new Promise(done => setTimeout(done, 50));
 shows(2, 'After the zoom closes');
 check(document.activeElement === box().querySelector('[data-sequence-image="2"]'), 'Focus goes to the shown image');
 const frame = document.createElement('iframe');
 frame.src = '/mac';
 await new Promise(done => { frame.onload = done; document.body.append(frame); });
 check([...frame.contentDocument.querySelectorAll('[data-sequence-key]')].map(key => key.textContent).join() === '◀,▶',
       'On a Mac the hint names the ◀ and ▶ keys');
 await fetch('/results', {method:'POST', body:JSON.stringify(failures)});
})().catch(error => fetch('/results', {method:'POST', body:JSON.stringify([String(error)])}));
</script><img src="/probe-complete" alt="" hidden>"""
        rendered = images.render(self.status).decode()
        # A refresh reads the same page again, so its new list shows the first image until the script restores the place.
        page = rendered.replace("</body>", probe + "</body>").encode()
        mac_platform = "<script>Object.defineProperty(Navigator.prototype,'platform',{get:()=>'MacIntel'})</script>"
        mac_page = rendered.replace("<head>", "<head>" + mac_platform, 1).encode()
        results: list[list[str]] = []
        complete = threading.Event()

        class Probe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/probe-complete":
                    if not complete.wait(20):
                        self.send_error(504, "The browser checks did not complete.")
                        return
                    self.send_response(204)
                    self.end_headers()
                    return
                pages = {"/": page, "/mac": mac_page}
                body, kind = (pages[self.path], "text/html; charset=utf-8") if self.path in pages else (PNG, "image/png")
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.end_headers()
                _ = self.wfile.write(body)

            def do_POST(self) -> None:
                payload = self.rfile.read(int(self.headers["Content-Length"])).decode()
                results.append(cast(list[str], json.loads(payload)))
                complete.set()
                self.send_response(204)
                self.end_headers()

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        self.run_firefox(Probe, complete, release=complete.set)
        self.assertEqual(results, [[]], "The browser must complete every check without a failure.")


WHEN_IMAGE = r"""function whenImage(test) {
 return new Promise(resolve => {
  const check = () => { if (test()) { observer.disconnect(); resolve(); } };
  const observer = new MutationObserver(check);
  observer.observe(document.body, {subtree:true, childList:true, attributes:true});
  check();
 });
}
"""


VIDEO_PROBE = """
 const video = document.querySelector('video'), player = video.parentElement;
 const button = player.querySelector('button'), bar = player.querySelector('input');
 const once = (name, target = video) => new Promise((resolve, reject) => {
   const timer = setTimeout(() => reject(Error('No ' + name + ': ' + player.innerText)), HANG_GUARD_MS);
   target.addEventListener(name, () => { clearTimeout(timer); resolve(); }, {once:true});
 });
 const refresh = async () => {
   const list = document.querySelector('[data-images]');
   const changed = new Promise(resolve => {
     const observer = new MutationObserver(() => {
       if (!list.isConnected) { observer.disconnect(); resolve(); }
     });
     observer.observe(list.parentElement, {childList:true});
   });
   dispatchEvent(new MessageEvent('message', {source:window, origin:location.origin, data:'console-shown'}));
   await changed;
 };
 // The browser sets readyState before it sends the event that writes the length.
 const loaded = async (target = video) => {
   const length = target.parentElement.querySelector('time:last-child');
   if (!target.error && (target.readyState < 2 || length.textContent === '0:00')) await once('loadeddata', target);
 };
 window.probe = {video, player, button, bar, once, refresh, loaded};
""".replace("HANG_GUARD_MS", str(TEST_HANG_GUARD_SECS * 1000))


class ImagesServerFixture(ImagesFixture):
    port: int = 0
    holds: send_hold.Holds | None = None
    review_server: serve.ReviewLinksServer | None = None

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        with patch.object(change_page, "recover_pending"):
            server = self.enterContext(started_review_server(("127.0.0.1", 0), self.root))
        self.port = server.server_port
        self.holds = server.send_holds
        self.review_server = server
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, TEST_HANG_GUARD_SECS)
        self.addCleanup(server.shutdown)

    def http(self, method: str, path: str, body: str = "", *,
             held: bool = False, request_id: str = '') -> tuple[int, str, bytes]:
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        try:
            if method == "POST":
                headers = {"Content-Type": "application/x-www-form-urlencoded"}
                if held:
                    headers.update({send_hold.HOLD_HEADER: "1", "Origin": f"http://127.0.0.1:{self.port}"})
                    if request_id:
                        headers[send_hold.REQUEST_HEADER] = request_id
                elif path.startswith(send_hold.HOLD_PATH + "/"):
                    headers["Origin"] = f"http://127.0.0.1:{self.port}"
                connection.request("POST", path, body, headers)
            else:
                connection.request(method, path)
            response = connection.getresponse()
            return response.status, response.getheader("Content-Type") or "", response.read()
        finally:
            connection.close()

    def watch_deliveries(self, *identities: str) -> Callable[[str], None]:
        finished = {identity: threading.Event() for identity in identities}
        deliver_saved = images.deliver_saved_answer

        def deliver(saved: images.SavedImageAnswer) -> None:
            try:
                deliver_saved(saved)
            finally:
                finished.setdefault(saved.identity, threading.Event()).set()

        def wait_for_delivery(identity: str) -> None:
            self.assertTrue(finished.setdefault(identity, threading.Event()).wait(TEST_HANG_GUARD_SECS), f"Image {identity} delivery did not finish.")

        _ = self.enterContext(patch.object(images, "deliver_saved_answer", side_effect=deliver))
        return wait_for_delivery


class ImagesServerTests(ImagesServerFixture):
    def check_saved_hold(self, path: str) -> None:
        """Accept the saved result, or its confirmation. The page can confirm the result before this read."""
        status, _, reply = self.http("GET", path)
        self.assertTrue(status == 200 or (status == 404 and json.loads(reply)["hold_state"] == "confirmed"), (status, reply))

    def legacy_answer_post(self, body: str) -> tuple[int, str, bytes]:
        """Create a delivery state from before the server stored the request and replied after the save."""
        submit = images.submit

        def submit_legacy(root: Path, data: str, status: change_page.DeliveryStatus, *, save_only: bool
                          ) -> change_page.MessageDelivery | change_page.NoMessageDelivery | images.ImageAnswerSent:
            self.assertTrue(save_only)
            return submit(root, data, status)

        def apply_at_once(_handler: serve.ReviewLinksHandler, _route: SplitResult, apply: Callable[[], None]) -> None:
            apply()

        with (patch.object(images, "submit", side_effect=submit_legacy),
              patch.object(serve.ReviewLinksHandler, "store_direct", apply_at_once)):
            return self.http("POST", images.PAGE_PATH, body)

    def video_script(self, browser: Chrome, expression: str) -> object:
        result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                 "returnByValue": True, "userGesture": True}, browser.session,
                                 timeout=2 * TEST_HANG_GUARD_SECS)
        self.assertNotIn("exceptionDetails", result, result)
        return cast(dict[str, object], result["result"]).get("value")

    def failed_video(self) -> tuple[Callable[[str], object], Callable[..., None]]:
        """Show a video whose first load fails. The second function sets the blocked addresses."""
        video = Path(__file__).parent / "fixtures/mockup-video.webm"
        record = images.register(video, "Watch the signal", self.owner_id(), "Sample")
        browser = shared_chrome(self)
        run = partial(self.video_script, browser)

        def block(*urls: str) -> None:
            _ = browser.command("Network.setBlockedURLs", {"urls": list(urls)}, browser.session)

        _ = browser.command("Network.enable", {}, browser.session)
        self.addCleanup(block)
        block("*" + images.image_path(record))
        browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}#image={record['id']}")
        self.assertEqual(run("(async () => {" + VIDEO_PROBE + """
 if (!video.error) await once('error');
 return [video.error.code, video.readyState, video.hidden, player.querySelector('p').hidden,
         player.querySelector('time:last-child').textContent];
})()"""), [4, 0, False, True, "0:00"])
        return run, block

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_mockups_refresh_keeps_a_video_that_starts(self) -> None:
        run, block = self.failed_video()
        self.assertEqual(run("""(async () => {
 const {video, button, once, refresh} = probe, original = window.fetch;
 const failed = once('error');
 window.fetch = (url, options) => url !== video.src ? original(url, options) : new Promise(resolve => {
   probe.answer = () => { window.fetch = original; resolve(new Response(null, {status:206})); };
 });
 button.click();
 button.click();
 const stopped = video.paused && !video.starting;
 button.click();
 await failed;
 await refresh();
 return [stopped, document.querySelector('video') === video];
})()"""), [True, True])
        block()
        self.assertEqual(run("""(async () => {
 const {video, once, answer} = probe;
 const playing = once('playing');
 answer();
 await playing;
 return [document.querySelector('video') === video, video.paused, video.starting];
})()"""), [True, False, False])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_mockups_video_loads_again_after_a_failed_first_load(self) -> None:
        run, block = self.failed_video()
        self.assertEqual(run("""(async () => {
 const {video, refresh} = probe;
 video.currentTime = 0.5;
 await refresh();
 const kept = [document.querySelector('video') === video, video.readyState, video.currentTime];
 video.currentTime = 0;
 return kept;
})()"""), [True, 0, 0.5], "A failed player keeps the selected time.")
        block()
        self.assertEqual(run("""(async () => {
 const {video, refresh, loaded} = probe;
 await refresh();
 const fresh = probe.fresh = document.querySelector('video'), player = fresh.parentElement;
 if (fresh === video) return 'The failed player stays.';
 await loaded(fresh);
 return [fresh.error, fresh.hidden, player.querySelector('p').hidden,
         player.querySelector('time:last-child').textContent, fresh.paused];
})()"""), [None, False, True, "0:02", True])
        self.assertEqual(run("""(async () => {
 const {fresh, once, refresh} = probe;
 Object.defineProperty(fresh, 'error', {value:{code:MediaError.MEDIA_ERR_NETWORK}, configurable:true});
 fresh.dispatchEvent(new Event('error'));
 await refresh();
 delete fresh.error;
 return document.querySelector('video') === fresh;
})()"""), True, "A player with loaded data stays.")
        self.assertEqual(run("""(async () => {
 const {fresh, once, refresh} = probe, original = window.fetch;
 const shown = new Promise(resolve => new MutationObserver((_, observer) => {
   observer.disconnect(); resolve();
 }).observe(fresh.parentElement.querySelector('p'), {attributes:true}));
 window.fetch = (url, options) => url === fresh.src ? Promise.resolve(new Response(null, {status:404})) : original(url, options);
 Object.defineProperty(fresh, 'error', {value:{code:MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED}, configurable:true});
 fresh.dispatchEvent(new Event('error'));
 await shown;
 delete fresh.error;
 const text = fresh.parentElement.querySelector('p'), changes = [];
 const look = () => changes.push([document.querySelector('video') === fresh, fresh.hidden, text.hidden]);
 const observer = new MutationObserver(look);
 observer.observe(fresh, {attributes:true});
 await refresh();
 await new Promise(resolve => setTimeout(resolve, 100));
 observer.disconnect();
 look();
 window.fetch = original;
 const loaded = once('loadeddata', fresh);
 await refresh();
 await loaded;
 look();
 return changes;
})()"""), [[True, True, False], [True, False, True]], "The text stays until the server sends the file.")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_mockups_video_controls_and_refresh(self) -> None:
        video = Path(__file__).parent / "fixtures/mockup-video.webm"
        record = images.register(video, "Watch the signal", self.owner_id(), "Sample")
        browser = shared_chrome(self)
        browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}#image={record['id']}")
        run = partial(self.video_script, browser)

        self.assertEqual(run("(async () => {" + VIDEO_PROBE + """
 await loaded();
 return [video.paused, video.currentTime, video.readyState >= 2, button.ariaLabel, bar.ariaLabel,
         player.querySelector('time:last-child').textContent, !!document.querySelector('a[data-image-zoom]')];
})()"""), [True, 0, True, "Play", "Video time", "0:02", False])
        self.assertEqual(run("""(async () => {
 const {video, player, button, bar, once, refresh} = probe;
 if (video.preload !== 'metadata') return 'preload';
 Object.defineProperty(video, 'duration', {value:Infinity, configurable:true});
 for (const ends of [[], [1], [1, 4]]) {
   Object.defineProperty(video, 'seekable', {value:{length:ends.length, end:i=>ends[i]}, configurable:true});
   video.dispatchEvent(new Event('progress'));
   const last = ends.at(-1) || 0;
   if (Number(bar.max) !== last || player.querySelector('time:last-child').textContent !== '0:0'+last) return 'length';
 }
 delete video.duration;
 delete video.seekable;
 video.dispatchEvent(new Event('durationchange'));
 const seek = once('seeked');
 bar.value = 0.5;
 bar.dispatchEvent(new Event('input'));
 await seek;
 if (!video.paused || video.currentTime !== 0.5) return 'seek';
 // At rate 0 the video plays and does not reach its end.
 video.playbackRate = 0;
 const playing = once('playing');
 button.click();
 await playing;
 video.click();
 const start = video.currentTime;
 let reset = false;
 video.addEventListener('emptied', () => reset = true);
 await refresh();
 return [document.querySelector('video') === video, !reset, video.currentTime >= start,
         !video.paused, button.ariaLabel, player.matches(':popover-open')];
})()"""), [True, True, True, True, "Pause", True])
        for event in ("keyDown", "keyUp"):
            _ = browser.command("Input.dispatchKeyEvent", {"type": event, "key": "Escape", "code": "Escape",
                                "windowsVirtualKeyCode": 27}, browser.session)
        self.assertEqual(run("""(async () => {
 const {video, player, button, bar, once, refresh} = probe;
 if (player.matches(':popover-open') || video.paused) return 'Escape';
 const paused = once('pause');
 button.click();
 await paused;
 const place = video.currentTime;
 await refresh();
 if (!video.paused || video.currentTime !== place || button.ariaLabel !== 'Play') return 'pause';
 video.click();
 video.click();
 const ended = once('ended'), playing = once('playing');
 button.click();
 await playing;
 const moved = once('seeked');
 bar.value = 1.9;
 bar.dispatchEvent(new Event('input'));
 await moved;
 if (video.currentTime < 1.89 || video.paused || video.ended) return 'seek during play';
 video.playbackRate = 1;
 await ended;
 if (button.ariaLabel !== 'Play') return 'end';
 const replay = once('playing');
 button.click();
 await replay;
 return [video.currentTime < 1, !player.matches(':popover-open'), button.ariaLabel];
})()"""), [True, True, "Pause"])

        self.assertEqual(run("""(async () => {
 const {video} = probe;
 const card = video.closest('article'), original = window.fetch;
 const when = check => new Promise(resolve => {
   const observer = new MutationObserver(() => {
     if (check()) { observer.disconnect(); resolve(); }
   });
   observer.observe(document.body, {subtree:true, childList:true, attributes:true});
 });
 window.fetch = async (url, options) => {
   if (String(url).endsWith('/undo')) return Response.json({outcome:'undone'});
   if (options?.method === 'POST') return Response.json({hold:'a'.repeat(24), seconds:30},
       {status:202, headers:{'X-Send-Hold':'held'}});
   return original(url, options);
 };
 const toast = when(() => document.querySelector('[data-send-undo] button'));
 card.querySelector('button[value="approved"]').click();
 const place = video.currentTime;
 await toast;
 if (!video.paused || card.getClientRects().length) return 'hidden';
 const restored = when(() => !card.isConnected);
 document.querySelector('[data-send-undo] button').click();
 await restored;
 window.fetch = original;
 return [video.paused, video.currentTime === place, !!video.getClientRects().length];
})()"""), [True, True, True])
        self.assertEqual(run("""(async () => {
 const {video, button, bar, player, refresh} = probe;
 delete Element.prototype.moveBefore;
 for (const key of ['popover','showPopover','hidePopover','togglePopover']) delete HTMLElement.prototype[key];
 const matches = Element.prototype.matches;
 Element.prototype.matches = function(selector) {
   if (selector === ':popover-open') throw new SyntaxError(selector);
   return matches.call(this, selector);
 };
 const errors = [];
 window.addEventListener('error', event => errors.push(event.message));
 video.click();
 if (player.hasAttribute('popover')) return 'popover';
 for (const field of [button, bar, video]) {
   field.focus();
   await refresh();
   if (document.querySelectorAll('[data-images]').length !== 1) return 'duplicate lists';
   if (!field.id.includes(field.closest('article').dataset.image) || document.activeElement !== field) return 'focus';
   if (document.querySelectorAll('#'+field.id).length !== 1) return 'duplicate controls';
 }
 return errors;
})()"""), [])
        self.assertEqual(run("""(async () => {
 const {video, player, button, bar, once, refresh} = probe;
 const text = player.querySelector('p'), original = window.fetch;
 const fail = code => {
   Object.defineProperty(video, 'error', {value:{code}, configurable:true});
   video.dispatchEvent(new Event('error'));
 };
 probe.fail = fail;
 video.playbackRate = video.defaultPlaybackRate = 0;
 const seek = once('seeked');
 bar.value = 0.5;
 bar.dispatchEvent(new Event('input'));
 await seek;
 for (const code of [MediaError.MEDIA_ERR_NETWORK, MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED]) {
   if (video.paused) { const playing = once('playing'); button.click(); await playing; }
   window.fetch = async () => { throw new TypeError('The server restarts.'); };
   const paused = once('pause');
   fail(code);
   await paused;
   window.fetch = original;
   if (video.hidden || !text.hidden) return 'The text shows after a failed request: ' + code;
   if (!video.paused || button.ariaLabel !== 'Play') return 'The player does not stop: ' + code;
   const place = video.currentTime;
   await refresh();
   if (document.querySelector('video') !== video) return 'A refresh drops the place: ' + code;
   const loaded = once('loadstart'), again = once('playing');
   button.click();
   delete video.error;
   await loaded;
   await again;
   if (video.currentTime !== place) return 'Play starts again: ' + code;
 }
 return [video.hidden, text.hidden];
})()"""), [False, True])
        self.assertEqual(run("""(async () => {
 const {video, player, button, once, refresh, fail} = probe;
 const text = player.querySelector('p'), original = window.fetch, source = video.src;
 const textShown = () => new Promise(resolve => new MutationObserver((_, observer) => {
   observer.disconnect(); resolve();
 }).observe(text, {attributes:true}));
 const play = async () => {
   video.hidden = player.querySelector('.video-bar').hidden = !(text.hidden = true);
   const playing = once('playing');
   button.click();
   await playing;
 };
 let loads = 0, read;
 document.addEventListener('loadstart', () => loads++, true);
 window.fetch = (url, options) => { read = [url, options.headers.Range]; return original(url, options); };
 const loaded = once('loadedmetadata');
 fail(MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED);
 await loaded;
 delete video.error;
 window.fetch = original;
 if (read[0] !== source || read[1] !== 'bytes=0-0') return 'read';
 if (video.hidden || !text.hidden) return 'The text shows after the server comes back';
 const second = textShown();
 fail(MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED);
 await second;
 delete video.error;
 await refresh();
 await refresh();
 if (document.querySelector('video') !== video || !video.hidden) return 'A refresh drops the text';
 if (loads !== 1) return 'A failed file loads again: ' + loads;
 for (const status of [404, 416]) {
   await play();
   window.fetch = async () => new Response(null, {status});
   const missing = textShown();
   fail(MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED);
   await missing;
   delete video.error;
   window.fetch = original;
   if (!video.hidden || !video.paused || loads !== 1) return 'missing file: ' + status;
 }
 await play();
 const again = once('loadstart'), playing = once('playing');
 fail(MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED);
 await again;
 delete video.error;
 await playing;
 if (video.hidden || loads !== 2) return 'Play permits one more load';
 const list = document.querySelector('[data-images]'), seconds = list.dataset.requestTimeoutSeconds;
 list.dataset.requestTimeoutSeconds = '0.05';
 window.fetch = (_url, {signal}) => new Promise((_, reject) =>
   signal.addEventListener('abort', () => reject(signal.reason)));
 const paused = once('pause');
 fail(MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED);
 await paused;
 delete video.error;
 window.fetch = original;
 list.dataset.requestTimeoutSeconds = seconds;
 if (video.hidden || !text.hidden) return 'time limit';
 const unknown = textShown();
 video.src = location.pathname;
 await unknown;
 if (!video.hidden || text.hidden) return 'unknown format';
 const restored = once('loadeddata');
 video.src = source;
 await restored;
 await play();
 fail(MediaError.MEDIA_ERR_DECODE);
 if (!video.hidden || text.hidden || !video.paused) return 'failure';
 await refresh();
 const feedback = document.querySelector('textarea');
 feedback.value = 'Keep the signal.';
 feedback.dispatchEvent(new Event('input', {bubbles:true}));
 return [document.querySelector('video') === video, video.hidden, text.hidden];
})()"""), [True, True, False])
        images.delete(self.root, record["id"])
        self.assertEqual(run("""(async () => {
 const video = document.querySelector('video');
 await probe.refresh();
 const draft = document.querySelector('[data-image-draft]');
 return [document.querySelector('[data-linked-picture] video') === video, !!draft.querySelector('video'),
         draft.querySelector('textarea').value, document.querySelectorAll('video').length];
})()"""), [True, False, "Keep the signal.", 1])

    def test_held_approval_replies_before_a_slow_recipient_and_deduplicates_replays(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        _, producer, item = self.list_item()
        record = images.register(self.shot, "Check the layout", self.owner_id(), "Phase check", list_item=item.id)
        identity = record["id"]
        marker = f'data-image="{identity}"'.encode()
        body = self.feedback_body(record, "", "approved")
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        calls: list[tuple[str, str]] = []
        deliver_saved = images.deliver_saved_answer

        def send(_address: str, _sender: str, _message: str, *, key: str, recipient_key: str, **_options: bool) -> None:
            calls.append((recipient_key, key))
            if recipient_key == producer.id:
                started.set()
                if not release.wait(TEST_HANG_GUARD_SECS):
                    raise AssertionError("The test did not release the second recipient.")

        def deliver(saved: images.SavedImageAnswer) -> None:
            try:
                deliver_saved(saved)
            finally:
                finished.set()

        with (patch.object(change_page, "send_message", side_effect=send),
              patch.object(images, "deliver_saved_answer", side_effect=deliver)):
            try:
                status, _, reply = self.http("POST", images.PAGE_PATH, body, held=True)
                self.assertEqual(status, 202)
                hold = cast(send_hold.HeldFields, json.loads(reply))["hold"]
                path = f"{send_hold.HOLD_PATH}/{hold}"
                self.assertEqual(self.http("POST", path + "/send")[0], 200)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                status, _, reply = self.http("GET", path)
                self.assertEqual((status, json.loads(reply)), (200, {"state": "done"}))
                self.assertFalse(finished.is_set())
                self.assertNotIn(marker, self.http("GET", images.PAGE_PATH)[2])
                self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 200)
            finally:
                release.set()
                self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 200)
        self.assertEqual([recipient for recipient, _ in calls], [self.owner_id(), producer.id])
        self.assertEqual(len({key for _, key in calls}), 1)
        page = self.http("GET", images.PAGE_PATH)[2]
        self.assertNotIn(marker, page)
        self.assertNotIn(b"data-saved-image-answer><", page)

    def test_final_answer_failure_alerts_the_owner_showrunner_once(self) -> None:
        record = self.register()
        body = self.feedback_body(record, "", "approved")
        finished = threading.Event()
        deliver_saved = images.deliver_saved_answer
        assert self.owner is not None
        runner = staff.snapshot().parent_of(self.owner)
        assert runner is not None

        def deliver(saved: images.SavedImageAnswer) -> None:
            try:
                deliver_saved(saved)
            finally:
                finished.set()

        with (patch.object(change_page, "send_message", side_effect=change_page.FinalSendFailure("Offline.")) as send,
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as alert,
              patch.object(images, "deliver_saved_answer", side_effect=deliver)):
            self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 200)
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
            send.assert_called_once()
            self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 200)
            self.recover_mockups_feedback(due=True)
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], runner.id)
        self.assertEqual(alert.call_args.kwargs["purpose"], "alert")
        self.assertNotIn(f'data-image="{record["id"]}"'.encode(), self.http("GET", images.PAGE_PATH)[2])

    def test_recovery_retries_failed_and_unconfirmed_alert_after_producer_accepts(self) -> None:
        _, producer, item = self.list_item()
        record = images.register(self.shot, "Check the layout", self.owner_id(), "Phase check", list_item=item.id)
        saved = images.submit(self.root, self.feedback_body(record, "", "approved"), self.status, save_only=True)
        assert isinstance(saved, images.SavedImageAnswer)
        assert self.owner is not None
        runner = staff.snapshot().parent_of(self.owner)
        assert runner is not None

        def send(_address: str, _sender: str, _message: str, *, recipient_key: str, **_options: object) -> None:
            if recipient_key != producer.id:
                raise change_page.FinalSendFailure("Offline.")

        outcomes = [RuntimeError("Offline."), change_page.DeliveryUnconfirmed(), change_page.DeliveryConfirmed()]
        with (patch.object(change_page, "send_message", side_effect=send) as answers,
              patch.object(change_page, "send_to_staff", side_effect=outcomes) as alerts):
            images.deliver_saved_answer(saved)
            initial_sends = answers.call_count
            self.assertEqual([call.kwargs["recipient_key"] for call in answers.call_args_list].count(producer.id), 1)
            self.assertEqual(alerts.call_count, 1)
            self.recover_mockups_feedback(due=True)
            self.assertEqual(alerts.call_count, 2)
            self.recover_mockups_feedback(due=True)
            self.recover_mockups_feedback(due=True)
        self.assertEqual(answers.call_count, initial_sends)
        self.assertEqual(alerts.call_count, 3)
        for alert in alerts.call_args_list:
            self.assertEqual(alert.args[0], runner.id)
            self.assertEqual(alert.kwargs, {"key": f"{saved.key}:alert", "purpose": "alert"})

    def test_images_snapshot_acknowledges_only_an_earlier_approval(self) -> None:
        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=60\n')
        identity = self.register()['id']
        image = f'data-image="{identity}"'.encode()
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode({'image': identity, 'token': token, 'action': 'approved'})
        request_id = send_hold.new_hold_id()
        path = images.PAGE_PATH + '?' + urlencode({'after-answer': request_id})
        receipt = f'data-handled-answers="{request_id}"'.encode()
        posted = threading.Event()
        finish = serve.ReviewLinksServer.finish_image_request
        acknowledge = serve.ReviewLinksServer.handled_image_requests

        def notify(server: serve.ReviewLinksServer, request: str) -> None:
            finish(server, request)
            posted.set()

        def admit_during_read(server: serve.ReviewLinksServer, requested: list[str], sequence: int) -> tuple[str, ...]:
            self.assertEqual(self.http('POST', images.PAGE_PATH, body, held=True, request_id=request_id)[0], 202)
            self.assertTrue(posted.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(self.http('POST', f'{send_hold.HOLD_PATH}/{request_id}/undo')[0], 200)
            return acknowledge(server, requested, sequence)

        with (patch.object(serve.ReviewLinksServer, 'finish_image_request', new=notify),
              patch.object(serve.ReviewLinksServer, 'handled_image_requests', new=admit_during_read)):
            old = self.http('GET', path)[2]
        self.assertIn(image, old)
        self.assertNotIn(receipt, old)
        fresh = self.http('GET', path)[2]
        self.assertIn(image, fresh)
        self.assertIn(receipt, fresh)

        _ = write_config_fixture(conf.path('review_links'), 'undo_seconds=0\n')
        direct_id = send_hold.new_hold_id()
        posted.clear()
        with (patch.object(serve.ReviewLinksServer, 'finish_image_request', new=notify),
              patch.object(images, 'submit', side_effect=question_record.AnswerRefused('Approval refused.'))):
            self.assertEqual(self.http('POST', images.PAGE_PATH, body, held=True, request_id=direct_id)[0], 400)
            self.assertTrue(posted.wait(TEST_HANG_GUARD_SECS))
        direct = self.http('GET', images.PAGE_PATH + '?after-answer=' + direct_id)[2]
        self.assertIn(image, direct)
        self.assertIn(f'data-handled-answers="{direct_id}"'.encode(), direct)

    def test_images_snapshot_releases_an_approval_sent_to_a_server_that_restarted(self) -> None:
        server = self.review_server
        assert server is not None
        identity = self.register()['id']
        image = f'data-image="{identity}"'.encode()
        earlier = 'e' * 24
        current = page_frame.snapshot_generation()
        lost, in_flight, unknown = (send_hold.new_hold_id() for _ in range(3))
        server.start_image_request(in_flight)
        query = urlencode([('after-answer', f'{lost}@{earlier}'), ('after-answer', f'{in_flight}@{earlier}'),
                           ('after-answer', f'{unknown}@{current}')])
        page = self.http('GET', images.PAGE_PATH + '?' + query)[2]
        self.assertIn(image, page)
        self.assertIn(f'data-handled-answers="{lost}"'.encode(), page)

    def test_images_snapshot_restores_the_card_after_undo_and_retires_it_after_save(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        identity = self.register()["id"]
        marker = f'data-image="{identity}"'.encode()
        token = images.request_token(images.console_token(self.root), identity)
        replay_finished = threading.Event()
        do_post = serve.ReviewLinksHandler.do_POST

        def finish_replay(handler: serve.ReviewLinksHandler) -> None:
            do_post(handler)
            if handler.path == images.PAGE_PATH and handler.headers.get(send_hold.REPLAY_HEADER) == "1":
                replay_finished.set()

        for action in ("undo", "send"):
            with self.subTest(action=action):
                body = urlencode({"image": identity, "token": token, "action": "approved"})
                status, _, reply = self.http("POST", images.PAGE_PATH, body, held=True)
                self.assertEqual(status, 202)
                hold = cast(send_hold.HeldFields, json.loads(reply))["hold"]
                self.assertNotIn(marker, self.http("GET", images.PAGE_PATH)[2])
                with (patch.object(change_page, "send_message", side_effect=RuntimeError("owner offline")),
                      patch.object(serve.ReviewLinksHandler, "do_POST", finish_replay)):
                    self.assertEqual(self.http("POST", f"{send_hold.HOLD_PATH}/{hold}/{action}")[0], 200)
                    if action == "send":
                        status, _, reply = self.http("GET", f"{send_hold.HOLD_PATH}/{hold}")
                        self.assertEqual((status, json.loads(reply)), (200, {"state": "done"}))
                        self.assertTrue(replay_finished.wait(TEST_HANG_GUARD_SECS), "The replay handler did not finish.")
                self.assertEqual(marker in self.http("GET", images.PAGE_PATH)[2], action == "undo")

    def test_lost_replay_response_keeps_the_saved_image_hidden(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\nsave.retry_seconds=1\n")
        identity = self.register()["id"]
        marker = f'data-image="{identity}"'.encode()
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode({"image": identity, "token": token, "action": "approved"})
        status, _, reply = self.http("POST", images.PAGE_PATH, body, held=True)
        self.assertEqual(status, 202)
        hold = cast(send_hold.HeldFields, json.loads(reply))["hold"]
        handled = threading.Event()
        getresponse = HTTPConnection.getresponse
        do_post = serve.ReviewLinksHandler.do_POST

        def wait_for_replay(connection: HTTPConnection) -> HTTPResponse:
            response = getresponse(connection)
            if connection.timeout == send_hold.REPLAY_TIMEOUT_SECONDS:
                raise TimeoutError("The replay response timed out.")
            return response

        def handle(handler: serve.ReviewLinksHandler) -> None:
            try:
                do_post(handler)
            except BrokenPipeError:
                pass
            finally:
                if handler.headers.get(send_hold.REPLAY_HEADER) == "1":
                    handled.set()

        with (patch.object(HTTPConnection, "getresponse", wait_for_replay),
              patch.object(serve.ReviewLinksHandler, "do_POST", handle)):
            self.assertEqual(self.http("POST", f"{send_hold.HOLD_PATH}/{hold}/send")[0], 200)
            # The server repeats the request until its record shows the saved answer.
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            status, reply = 202, b""
            while status == 202 and time.monotonic() < deadline:
                status, _, reply = self.http("GET", f"{send_hold.HOLD_PATH}/{hold}")
            self.assertEqual(status, 200, reply)
            self.assertTrue(handled.wait(TEST_HANG_GUARD_SECS))
            self.assertNotIn(marker, self.http("GET", images.PAGE_PATH)[2])
        self.assertEqual(len(self.sent), 1)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_approval_in_another_tab_preserves_unsent_feedback(self) -> None:
        # Keep the Undo and replay path. The test checks the draft after delivery.
        _ = self.enterContext(patch.object(settings_page, "undo_seconds", return_value=1))
        identity = self.register()["id"]
        url = f"http://127.0.0.1:{self.port}{images.PAGE_PATH}"
        browser = shared_chrome(self)
        browser.navigate(url)
        token = images.request_token(images.console_token(self.root), identity)
        draft = "Keep these unsent words."

        def run(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                     "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        def edit(picture: str, words: str) -> None:
            _ = run(r"""(()=>{
 const field=document.getElementById('feedback-'+PICTURE);
 field.value=DRAFT;
 field.dispatchEvent(new Event('input',{bubbles:true}));
})()""".replace("PICTURE", json.dumps(picture)).replace("DRAFT", json.dumps(words)))

        edit(identity, draft)
        body = urlencode({"image": identity, "token": token, "action": "approved", "feedback": "Looks good."})
        self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 200)
        browser.navigate(url)
        inspect = r"""(()=>{
 const field=document.getElementById('feedback-'+PICTURE);
 return {words:field?.value, readonly:field?.readOnly,
         discard:document.body.textContent.includes('Discard draft')};
})()"""
        self.assertEqual(run(inspect.replace("PICTURE", json.dumps(identity))),
                         {"words": draft, "readonly": False, "discard": False})

        other = self.register("Another picture")["id"]
        other_draft = "Keep this other draft."
        browser.navigate(url)
        edit(other, other_draft)
        other_token = images.request_token(images.console_token(self.root), other)
        other_approval = urlencode({"image": other, "token": other_token, "action": "approved"})
        self.assertEqual(self.http("POST", images.PAGE_PATH, other_approval)[0], 200)

        for reason in ("approved in another tab", "legacy removal marker", "legacy folder removed", "replaced"):
            with self.subTest(reason=reason):
                target = identity
                if reason != "approved in another tab":
                    picture = image_store.register_file(self.shot, images.images_root(self.root),
                                                       reason, self.owner_id(), "Phase check")
                    target = picture["id"]
                    browser.navigate(url)
                    edit(target, draft)
                    if reason == "replaced":
                        newer = self.register(reason)
                        self.assertEqual(images.replace_older_copies(self.root, newer), (target,))
                    elif reason == "legacy removal marker":
                        (images.images_root(self.root) / target / image_store.REMOVED).touch()
                    else:
                        images.delete(self.root, target)
                        shutil.rmtree(images.images_root(self.root) / target)
                browser.navigate(url)
                self.assertEqual(run(inspect.replace("PICTURE", json.dumps(target))),
                                 {"words": draft, "readonly": False, "discard": False})
                self.sent.clear()
                result = run(r"""(async()=>{
 const field=document.getElementById('feedback-'+PICTURE);
 const finished = new Promise(resolve => {
  const list=document.querySelector('[data-images]');
  const observer=new MutationObserver(()=>{
   if (!list.isConnected) {observer.disconnect(); resolve();}
  });
  observer.observe(list.parentElement,{childList:true});
 });
 field.form.requestSubmit(field.form.querySelector('[value=feedback]'));
 await finished;
 return {present:!!document.getElementById('feedback-'+PICTURE),
         other:document.getElementById('feedback-'+OTHER)?.value};
})()""".replace("PICTURE", json.dumps(target)).replace("OTHER", json.dumps(other)))
                self.assertEqual(result, {"present": False, "other": other_draft})
                (_, _, message), = self.sent
                self.assertIn(f"Feedback on picture {target}.", message)
                self.assertIn(draft, message)
                browser.navigate(url)
                self.assertEqual(run(f"document.getElementById('feedback-'+{json.dumps(other)}).value"), other_draft)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_feedback_from_an_old_card_keeps_the_new_answer_open(self) -> None:
        # Keep the Undo and replay path. The test checks the draft after delivery.
        _ = self.enterContext(patch.object(settings_page, "undo_seconds", return_value=1))
        identity = self.register()["id"]
        browser = shared_chrome(self)
        browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}")
        token = images.request_token(images.console_token(self.root), identity)
        self.submit(urlencode({"image": identity, "token": token, "action": "question", "feedback": "Which check passed?"}))
        images.answer_question(self.root, identity, "Q1", "The width check passed.")
        self.sent.clear()
        probe = r"""(async()=>{
 const root=document.querySelector('[data-images]');
 const form=root.querySelector('form[data-image-form]');
 const oldRound=!root.querySelector('[data-question="Q1"]');
 form.elements.feedback.value='Use a darker border.';
 form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 const done=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   if (!root.isConnected) {observer.disconnect(); resolve();}
  });
  observer.observe(root.parentElement,{childList:true});
 });
 form.requestSubmit(form.querySelector('[value=feedback]'));
 await done;
 return {oldRound, answer:document.querySelector('[data-question="Q1"]')?.textContent,
         draft:document.querySelector('textarea[name=feedback]')?.value};
})()"""
        reply = browser.command("Runtime.evaluate", {"expression": probe, "awaitPromise": True,
                                                      "returnByValue": True}, browser.session)
        self.assertNotIn("exceptionDetails", reply, reply)
        result = cast(dict[str, object], cast(dict[str, object], reply["result"])["value"])
        self.assertIs(result["oldRound"], True)
        self.assertIn("The width check passed.", str(result["answer"]))
        self.assertEqual(result["draft"], "")
        (_, _, message), = self.sent
        self.assertIn(f"Feedback on picture {identity}.", message)
        self.assertIn("Use a darker border.", message)
        self.assertNotIn("feedback_at", image_store.read_record(images.images_root(self.root) / identity))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_read_only_draft_keeps_only_saved_images(self) -> None:
        # Keep the Undo and replay path. The test checks the draft after delivery.
        _ = self.enterContext(patch.object(settings_page, "undo_seconds", return_value=1))
        identity = self.register()["id"]
        url = f"http://127.0.0.1:{self.port}{images.PAGE_PATH}"
        browser = shared_chrome(self)
        browser.navigate(url)
        token = images.request_token(images.console_token(self.root), identity)

        def evaluate(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                     "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        edit = WHEN_IMAGE + r"""(async()=>{
 const png=PNG;
 const response=await fetch('/console/pasted-image',{
  method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({media_type:'image/png',base64_data:png})
 });
 const {path}=await response.json();
 if(!response.ok) throw new Error('The fixture image did not save.');
 const original=window.fetch;
 window.fetch=(url,options)=>url==='/console/pasted-image' ? Response.json({}, {status:400}) : original(url,options);
 const field=document.querySelector('[data-image-form] textarea');
 field.value='Keep these unsent words.\nImage: '+path;
 field.dispatchEvent(new Event('input',{bubbles:true}));
 const bytes=Uint8Array.from(atob(png),character=>character.charCodeAt(0));
 const clipboardData=new DataTransfer();
 clipboardData.items.add(new File([], 'empty.png', {type:'image/png'}));
 clipboardData.items.add(new File([bytes], 'pending.png', {type:'image/png'}));
 field.dispatchEvent(new ClipboardEvent('paste',{clipboardData,bubbles:true,cancelable:true}));
 await whenImage(()=>document.querySelector('[data-upload=failed]')?.getClientRects().length &&
  document.querySelector('[data-upload=pending] img')?.getClientRects().length);
  return field.value;
})()""".replace("PNG", json.dumps(base64.b64encode(PNG).decode()))
        draft = evaluate(edit)
        body = urlencode({"image": identity, "token": token, "action": "approved", "feedback": "Looks good."})
        self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 200)
        refresh = r"""new Promise(resolve=>{
 const list=document.querySelector('[data-images]');
 const observer=new MutationObserver(()=>{
  if(!list.isConnected){observer.disconnect();resolve();}
 });
 observer.observe(list.parentNode,{childList:true});
 document.dispatchEvent(new Event('visibilitychange'));
})"""
        _ = evaluate(refresh)
        # Approval keeps the draft editable. Use a read-only replacement to test the shared preview code.
        readonly = r"""(()=>{
 const previous=document.querySelector('[data-images]'),source=previous.querySelector('textarea');
 const root=previous.cloneNode(false),field=source.cloneNode(false);
 field.readOnly=true;
 root.append(field);
 field.value=source.value;
 previous.replaceWith(root);
 document.restorePastedImagePreviews(root);
})()"""
        self.assertEqual(evaluate("""[document.querySelector('[data-images] textarea').readOnly,
            document.querySelectorAll('[data-images] [data-upload=failed]').length,
            document.querySelectorAll('[data-images] [data-upload=pending]').length]"""), [False, 1, 1])
        _ = evaluate(readonly)
        inspect = r"""(async()=>{
 const root=document.querySelector('[data-images]'),field=root.querySelector('textarea');
 await root.querySelector('.paste-image-preview img').decode();
 return {words:field.value,readonly:field.readOnly,pictures:root.querySelectorAll('[data-image],form').length,
         uploadErrors:root.querySelectorAll('[data-upload=failed]').length,
         buttons:root.querySelectorAll('button').length,
         holdsInput:pageHoldsInput()};
})()"""
        expected = {"words": draft, "readonly": True, "pictures": 0, "uploadErrors": 0, "buttons": 0,
                    "holdsInput": False}
        self.assertEqual(evaluate(inspect), expected)
        browser.navigate(url)
        _ = evaluate(readonly)
        self.assertEqual(evaluate(inspect), expected)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_approved_images_stay_hidden_through_stale_refreshes_and_reload(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        first, second = (self.register(title)["id"] for title in ("First picture", "Second picture"))
        stale = images.render(self.status)
        browser = shared_chrome(self)
        url = f"http://127.0.0.1:{self.port}{images.PAGE_PATH}"

        def run(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                    "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        _ = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": WHEN_IMAGE + r"""
const imageCard = id => document.getElementById('image-' + id);
const visibleImages = () => [...document.querySelectorAll('[data-images] article[data-image]')]
 .filter(card => card.getClientRects().length).map(card => card.dataset.image);
async function submitImage(id, action) {
 const card = imageCard(id);
 const originalFetch = window.fetch;
 const held = Promise.withResolvers();
 window.fetch = async (...args) => {
  const response = await originalFetch(...args);
  if (response.headers.get('X-Send-Hold') === 'held') held.resolve(await response.clone().json());
  return response;
 };
 card.querySelector(`button[value="${action}"]`).click();
 const {hold} = await held.promise;
 window.fetch = originalFetch;
 await whenImage(() => !card.getClientRects().length);
 return hold;
}
function refreshImages() {
 return new Promise(resolve => {
  const parse = DOMParser.prototype.parseFromString;
  DOMParser.prototype.parseFromString = function (...args) {
   const page = parse.apply(this, args);
   if (page.querySelector('[data-images]')) {
    DOMParser.prototype.parseFromString = parse;
    queueMicrotask(() => resolve(visibleImages()));
   }
   return page;
  };
  document.dispatchEvent(new Event('visibilitychange'));
 });
}
async function pasteImage(id, png, scenario) {
 const refresh = scenario === 'refresh', fail = scenario === 'upload failure';
 const field = imageCard(id).querySelector('textarea');
 const originalFetch = window.fetch, actions = [], uploads = [];
 const stored = Promise.withResolvers();
 window.fetch = async (path, options) => {
  if (path === location.pathname && options?.method === 'POST')
   actions.push(new URLSearchParams(options.body).get('action'));
  // The picture has no saved path, so the outbox sends it after the words.
  if (path === '/console/pasted-image') return Response.json({}, {status:400});
  if (!String(path).startsWith('/console/save-picture?')) return originalFetch(path, options);
  uploads.push(path);
  if (fail && uploads.length === 1) return Response.json({}, {status:503});
  const response = await originalFetch(path, options);
  stored.resolve(await response.clone().json());
  return response;
 };
 const clipboardData = new DataTransfer();
 const bytes = Uint8Array.from(atob(png), character => character.charCodeAt(0));
 if (fail) {
  clipboardData.items.add(new File([], 'first.png', {type:'image/png'}));
  clipboardData.items.add(new File([], 'second.png', {type:'image/png'}));
 }
 clipboardData.items.add(new File([bytes], 'feedback.png', {type:'image/png'}));
 if (!refresh) field.value = 'Check the picture.';
 field.dispatchEvent(new ClipboardEvent('paste', {clipboardData, bubbles:true, cancelable:true}));
 const preview = () => imageCard(id).querySelector('[data-upload=pending] img');
 const errors = () => imageCard(id).querySelectorAll('[data-upload=failed]');
 await whenImage(() => preview()?.getClientRects().length && (!fail || errors().length === 2));
 if (refresh || fail) {
  await refreshImages();
  if (field.isConnected || !preview()?.getClientRects().length)
   throw new Error('The new card lost the local preview.');
 }
 if (fail) {
  if (errors().length !== 2 || !imageCard(id).querySelector('.paste-image-status').textContent)
   throw new Error('The new card lost the failed pictures.');
  errors()[0].querySelector('button').click();
  if (errors().length !== 1 || !errors()[0].textContent.includes('second.png'))
   throw new Error('Delete image must remove only the selected picture.');
  errors()[0].querySelector('button').click();
  if (errors().length || imageCard(id).querySelector('.paste-image-status').textContent !==
      'The picture is not saved yet, because the Studio refused it. It stays here and goes with your words when you press Send.')
   throw new Error('The card must show only the state of the picture that stays.');
 }
 await preview().decode();
 const card = imageCard(id), box = card.querySelector('textarea'), words = box.value;
 if (refresh && (box.textLength || new FormData(box.form).get('feedback') !== 'Image:'))
  throw new Error('The form must send the picture marker without showing it in the box.');
 if (actions.length || uploads.length) throw new Error('Paste sent a request before Send.');
 if (card.querySelector('button[value=feedback]').disabled)
  throw new Error('The feedback button must accept the pasted picture.');
 const deferred = submitImage(id, 'feedback');
 card.querySelector('button[value=question]').click();
 if (card.querySelector('[data-image-form]').getClientRects().length)
  throw new Error('Send did not hide the form at once.');
 const hold = await deferred;
 const result = await stored.promise;
 if (refresh && (box.value || box.textLength)) throw new Error('The save left a picture marker in the draft.');
 window.fetch = originalFetch;
 return {words, actions, hold, result, uploads};
}
"""}, browser.session)
        browser.navigate(f"{url}#image={first}")
        wait_for_delivery = self.watch_deliveries(first, second)
        first_hold = run(f"submitImage({json.dumps(first)}, 'approved')")
        self.assertIsInstance(first_hold, str)
        self.assertEqual(run("refreshImages()"), [second])
        snapshot = self.http("GET", images.PAGE_PATH)[2]
        self.assertNotIn(f'data-image="{first}"'.encode(), snapshot)
        self.assertIn(f'data-image="{second}"'.encode(), snapshot)

        second_hold = run(f"submitImage({json.dumps(second)}, 'approved')")
        self.assertIsInstance(second_hold, str)
        self.assertEqual(run("refreshImages()"), [])
        sending, finish = threading.Event(), threading.Event()

        def delayed_send(recipient: str, sender: str, words: str, **options: str) -> None:
            sending.set()
            if not finish.wait(TEST_HANG_GUARD_SECS):
                raise RuntimeError("The fixture did not release the image send.")
            self.capture(recipient, sender, words, **options)

        with patch.object(change_page, "send_message", side_effect=delayed_send):
            self.assertEqual(self.http("POST", f"{send_hold.HOLD_PATH}/{first_hold}/send")[0], 200)
            try:
                self.assertTrue(sending.wait(TEST_HANG_GUARD_SECS))
                snapshot = self.http("GET", images.PAGE_PATH)[2]
                self.assertNotIn(f'data-image="{first}"'.encode(), snapshot)
                self.assertNotIn(f'data-image="{second}"'.encode(), snapshot)
                self.assertEqual(run("refreshImages()"), [])
                browser.loaded.clear()
                _ = browser.command("Page.reload", {}, browser.session)
                deadline = time.monotonic() + 15
                while not browser.loaded:
                    _ = browser.read(deadline)
                self.assertEqual(run("visibleImages()"), [])
            finally:
                finish.set()
            for hold in (first_hold, second_hold):
                self.check_saved_hold(f"{send_hold.HOLD_PATH}/{hold}")

        self.assertEqual(run("refreshImages()"), [])
        self.assertTrue(run(f"imageCard({json.dumps(first)}) === null"))
        with patch.object(images, "render", return_value=stale):
            self.assertEqual(run("refreshImages()"), [])
        wait_for_delivery(first)
        wait_for_delivery(second)
        self.assertEqual(len(self.sent), 2)

        png = json.dumps(base64.b64encode(PNG).decode())
        _ = self.enterContext(patch.object(settings_page, "undo_seconds", return_value=1))
        for scenario in ("feedback and question", "upload failure", "refresh"):
            with self.subTest(image_paste=scenario):
                picture_id = self.register("Picture for feedback")["id"]
                identity = json.dumps(picture_id)
                browser.navigate(url)
                before = len(self.sent)
                result = cast(dict[str, object], run(f"pasteImage({identity}, {png}, {json.dumps(scenario)})"))
                self.assertEqual(result["actions"], ["feedback"])
                self.assertEqual(result["words"], "Image:" if scenario == "refresh" else "Check the picture.")
                hold = result["hold"]
                self.assertIsInstance(hold, str)
                uploads = cast(list[str], result["uploads"])
                self.assertEqual(len(uploads), 2 if scenario == "upload failure" else 1)
                self.assertEqual(uploads[-1], uploads[0])
                self.assertIn(f"hold={hold}", uploads[0])
                saved = cast(dict[str, str], result["result"])
                self.assertEqual(saved["result"], "stored")
                self.assertEqual(Path(saved["path"]).read_bytes(), PNG)
                wait_for_delivery(picture_id)
                feedback, picture = self.sent[before:]
                self.assertEqual(feedback[:2], self.sent[0][:2])
                self.assertEqual(picture[:2], (feedback[0], change_page.SENDER))
                prefix = "Feedback: Image:" if scenario == "refresh" else "Feedback: Check the picture."
                self.assertEqual(feedback[2].splitlines()[1], prefix)
                self.assertEqual(picture[2].splitlines(), [picture_id, f"Picture 1 (feedback.png) {saved['path']}"])

    def check_image_hold_reload(self, *, retry: bool, expire: bool = False, removed: bool = False) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        record = self.register()
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        round_id = images.feedback_round(set())
        if removed:
            delivery = images.ask_question(self.root, identity, "Which title?", self.status)
            change_page.deliver(delivery, self.status)
            images.answer_question(self.root, identity, "Q1", "The short title.")
            self.sent.clear()
        words = "Keep the title."
        if retry:
            body = urlencode({"image": identity, "token": token, "action": "feedback",
                              "feedback": words, "feedback_round": round_id})
            with patch.object(change_page, "send_message", side_effect=RuntimeError("owner offline")):
                self.assertEqual(self.legacy_answer_post(body)[0], 503)
            images.delete(self.root, identity)
        browser = shared_chrome(self)
        url = f"http://127.0.0.1:{self.port}{images.PAGE_PATH}"

        def run(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                     "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        browser.navigate(url)
        if retry:
            draft = {"words": words, "token": token, "round": round_id,
                     "retryAction": "feedback", "retryRound": round_id}
            stored = json.dumps([[identity, draft]])
            _ = run(f"sessionStorage.setItem('images.answer-drafts:'+location.pathname,JSON.stringify({stored}))")
            browser.navigate(url)
        script = r"""(async()=>{
 const request=fetch, held=Promise.withResolvers();
 window.fetch=async (...args)=>{
  const response=await request(...args);
  if(response.headers.get('X-Send-Hold')==='held'){
   held.resolve(await response.clone().json());
   if(BLOCK_REPLY) return new Promise(()=>{});
  }
  return response;
 };
 const button=document.querySelector('button[value="ACTION"]');
 if(button.form.elements.feedback){
  button.form.elements.feedback.value='Keep the title.';
  button.form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 }
 button.click();
 const {hold}=await held.promise;
 if(!BLOCK_REPLY) await new Promise(resolve=>requestAnimationFrame(resolve));
 return hold;
})()""".replace("BLOCK_REPLY", "false" if retry or expire else "true").replace("ACTION", "feedback" if retry else "approved")
        wait_for_delivery = self.watch_deliveries(identity)
        hold = run(script)
        self.assertIsInstance(hold, str)
        path = f"{send_hold.HOLD_PATH}/{hold}"
        if removed:
            images.delete(self.root, identity)
        if expire:
            self.assertEqual(self.http("POST", path + "/send")[0], 200)
            self.assertEqual(self.http("GET", path)[0], 200)
            # The replay handler keeps the hold active for a short time after its reply, and expire skips an active hold.
            deadline = time.monotonic() + 5
            with patch.object(send_hold, "result_keep_seconds", return_value=-1):
                assert self.holds is not None
                while self.http("GET", path)[0] != 404 and time.monotonic() < deadline:
                    self.holds.expire()
            self.assertEqual(self.http("GET", path)[0], 404)
        browser.loaded.clear()
        _ = browser.command("Page.reload", {}, browser.session)
        deadline = time.monotonic() + 15
        while not browser.loaded:
            _ = browser.read(deadline)
        self.assertEqual(run("document.querySelectorAll('[data-images] form').length"), 0)
        if expire:
            self.assertEqual(self.http("GET", path)[0], 404)
        else:
            self.check_saved_hold(path)
        self.assertEqual(run(r"""(async()=>{
 const stored=()=>JSON.parse(sessionStorage.getItem('images.answer-drafts:'+location.pathname) || '[]');
 if(stored().length){
  const list=document.querySelector('[data-images]');
  await new Promise((resolve,reject)=>{
   const timeout=setTimeout(()=>reject(new Error('The image list did not refresh.')),5000);
   const observer=new MutationObserver(()=>{
    if(!list.isConnected){clearTimeout(timeout);observer.disconnect();resolve();}
   });
   observer.observe(list.parentElement,{childList:true});
   document.dispatchEvent(new Event('visibilitychange'));
  });
 }
 return {drafts:stored().length, forms:document.querySelectorAll('[data-images] form').length};
})()"""), {"drafts": 0, "forms": 0})
        wait_for_delivery(identity)
        self.assertEqual(len(self.sent), 1)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_reload_follows_the_sent_words_of_a_picture(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        for action, refusal in (("feedback", ""), ("feedback", "The test refuses it."), ("question", "The test refuses it.")):
            with self.subTest(action=action, refusal=refusal):
                self.check_picture_reload(action, refusal)

    def check_picture_reload(self, action: str, refusal: str) -> None:
        browser = shared_chrome(self)
        words = "Use a darker border."
        identity = self.register()["id"]
        started, release = threading.Event(), threading.Event()
        submit = images.submit

        def run(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                     "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        def wait(condition: str) -> None:
            self.assertIs(run("""(async()=>{
 const end=performance.now()+8000;
 while(!(CONDITION)){
  if(performance.now()>end) return false;
  await new Promise(resolve=>setTimeout(resolve,25));
 }
 return true;
})()""".replace("CONDITION", condition)), True, condition)

        def answer(root: Path, body: str, status: change_page.DeliveryStatus, *, save_only: bool,
                   ) -> change_page.MessageDelivery | change_page.NoMessageDelivery | images.ImageAnswerSent | images.SavedImageAnswer:
            self.assertTrue(save_only)
            started.set()
            _ = release.wait(TEST_HANG_GUARD_SECS)
            if refusal:
                raise question_record.AnswerRefused(refusal)
            return submit(root, body, status, save_only=True)

        shown = "[...document.querySelectorAll('textarea[name=feedback]')].map(field=>field.value).join('')"
        with patch.object(images, "submit", side_effect=answer) as submitted:
            try:
                browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}")
                _ = run("""(()=>{
 const form=document.querySelector('#image-IDENTITY form[data-image-form]'),field=form.elements.feedback;
 field.value=WORDS;
 field.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('button[value=ACTION]').click();
})()""".replace("IDENTITY", identity).replace("WORDS", json.dumps(words)).replace("ACTION", action))
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                browser.loaded.clear()
                _ = browser.command("Page.reload", {}, browser.session)
                deadline = time.monotonic() + 20
                while not browser.loaded:
                    _ = browser.read(deadline)
                self.assertEqual(run(shown), "")
                release.set()
                if refusal:
                    wait(f"{shown}==={json.dumps(words)}")
                else:
                    wait("!sessionStorage.getItem('images.answer-drafts:'+location.pathname)")
                    self.assertEqual(run(shown), "")
                submitted.assert_called_once()
            finally:
                release.set()
        _ = run("sessionStorage.clear()")
        images.delete(self.root, identity)

    def check_owner_delete_after_answer(self, *, lose_reply: bool) -> None:
        """Send Not approved with words, let the owner delete the picture, and check that the card goes (L837)."""
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        identity = self.register()["id"]
        browser = shared_chrome(self)

        def run(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                     "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}")
        wait_for_delivery = self.watch_deliveries(identity)
        hold = run(r"""(async()=>{
 const request=fetch, held=Promise.withResolvers();
 let lose=LOSE_REPLY;
 window.fetch=async (...args)=>{
  const response=await request(...args);
  if(response.headers.get('X-Send-Hold')==='held'){
   held.resolve(await response.clone().json());
   if(lose){lose=false; throw new TypeError('Failed to fetch');}
  }
  return response;
 };
 const form=document.querySelector('[data-image-form]');
 form.elements.feedback.value='This is fine. Show the settings page mockup.';
 form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('button[value="feedback"]').click();
 return (await held.promise).hold;
})()""".replace("LOSE_REPLY", "true" if lose_reply else "false"))
        self.assertIsInstance(hold, str)
        if lose_reply:
            self.assertEqual(self.http("POST", f"{send_hold.HOLD_PATH}/{hold}/send")[0], 200)
        wait_for_delivery(identity)
        self.assertTrue(self.sent)
        images.delete(self.root, identity)
        state = cast(dict[str, object], run(r"""(async()=>{
 const stored=()=>JSON.parse(sessionStorage.getItem('images.answer-drafts:'+location.pathname) || '[]');
 const cards=()=>[...document.querySelectorAll('[data-images] article')];
 const end=performance.now()+8000;
 while(performance.now()<end && (cards().length || stored().length)){
  document.dispatchEvent(new Event('visibilitychange'));
  await new Promise(resolve=>setTimeout(resolve,200));
 }
 return {cards:cards().map(card=>card.querySelector('h2')?.textContent ?? ''), drafts:stored().length,
         empty:document.querySelector('[data-empty]').textContent};
})()"""))
        self.assertEqual(state, {"cards": [], "drafts": 0, "empty": "No images registered."})

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_card_without_a_picture_keeps_the_page_width(self) -> None:
        identity = self.register()["id"]
        browser = shared_chrome(self)

        def run(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                     "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}")
        _ = run(r"""(()=>{
 const form=document.querySelector('[data-image-form]');
 form.elements.feedback.value='Keep these words.';
 form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
})()""")
        images.delete(self.root, identity)
        for viewport in (1440, 1000, 390):
            with self.subTest(viewport=viewport):
                _ = browser.command("Emulation.setDeviceMetricsOverride",
                                    {"width": viewport, "height": 900, "deviceScaleFactor": 1, "mobile": False}, browser.session)
                browser.loaded.clear()
                _ = browser.command("Page.reload", {}, browser.session)
                deadline = time.monotonic() + 15
                while not browser.loaded:
                    _ = browser.read(deadline)
                shown = run(r"""(()=>{
 const root=document.querySelector('[data-images]');
 const draft=root.querySelector('article[data-image-draft]');
 return [root.querySelectorAll('article').length, draft.querySelector('textarea').value,
         Math.round(draft.getBoundingClientRect().width)];
})()""")
                self.assertIsInstance(shown, list)
                cards, words, width = cast(list[object], shown)
                self.assertEqual((cards, words), (1, "Keep these words."))
                self.assertGreaterEqual(cast(int, width), min(680, viewport - 64))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_owner_delete_after_a_sent_answer_removes_the_card(self) -> None:
        self.check_owner_delete_after_answer(lose_reply=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_owner_delete_after_a_lost_answer_reply_removes_the_card(self) -> None:
        self.check_owner_delete_after_answer(lose_reply=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_approval_recovers_when_reload_precedes_the_hold_reply(self) -> None:
        self.check_image_hold_reload(retry=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_expired_retry_clears_the_confirmed_draft(self) -> None:
        self.check_image_hold_reload(retry=True, expire=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_expired_approval_reads_the_saved_image_state(self) -> None:
        self.check_image_hold_reload(retry=False, expire=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_expired_approval_for_a_removed_picture_clears_the_submitted_round(self) -> None:
        self.check_image_hold_reload(retry=False, expire=True, removed=True)

    def test_startup_sends_an_unsent_image_question(self) -> None:
        record = self.register()
        delivery = images.ask_question(self.root, record['id'], 'Which check passed?', self.status)
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        _ = delivery.job.release()
        started, release, completed = threading.Event(), threading.Event(), threading.Event()
        recover = change_page.recover_pending

        def recover_after_first_read(status: change_page.DeliveryStatus, *, stopping: Callable[[], bool]) -> None:
            started.set()
            if release.wait(TEST_HANG_GUARD_SECS):
                recover(status, stopping=stopping)

        def list_recovered(_ledger: Path, **_options: object) -> None:
            completed.set()

        with (patch.object(change_page, 'recover_pending', side_effect=recover_after_first_read),
              patch.object(change_page.change_review, 'lists_directory', return_value=self.temporary / 'empty'),
              patch.object(list_page, 'recover_pending', side_effect=list_recovered),
              ReviewLinksTestServer(('127.0.0.1', 0), self.root) as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
            thread.start()
            self.port: int = server.server_port
            try:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                code, _, content = self.http('GET', images.PAGE_PATH)
                self.assertEqual(code, 200)
                self.assertNotIn(f'data-image="{record["id"]}"'.encode(), content)
                self.assertNotIn(b'Question not delivered.', content)
                self.assertRegex(content, rb'data-refresh-seconds="[1-9][0-9.]*"')
                self.assertEqual(self.sent, [])
                news_path = f'/{change_page.CONSOLE_FOLDER}/{console.NEWS_NAME}'
                self.assertEqual(self.http('POST', news_path, 'open=images')[0], 200)
                seen_path = self.root / change_page.CONSOLE_FOLDER / console.SEEN_NAME
                self.assertEqual(cast(dict[str, list[str]], json.loads(seen_path.read_text()))['images'], [])

                release.set()
                self.assertTrue(completed.wait(TEST_HANG_GUARD_SECS))
                code, _, content = self.http('GET', images.PAGE_PATH)
                self.assertEqual(code, 200)
                self.assertRegex(content, rb'data-refresh-seconds="[1-9][0-9.]*"')
                self.assertNotIn(b'Question not delivered.', content)
                self.assertEqual(len(self.sent), 1)
                self.assertIn('--question Q1', self.sent[0][2])
            finally:
                release.set()
                _ = completed.wait(TEST_HANG_GUARD_SECS)
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)

    def test_server_shows_the_page_serves_the_image_and_hides_the_record(self) -> None:
        record = self.register()
        status, kind, body = self.http("GET", images.PAGE_PATH)
        self.assertEqual((status, kind), (200, "text/html; charset=utf-8"))
        self.assertIn(record["id"], body.decode())
        status, kind, body = self.http("GET", images.image_path(record))
        self.assertEqual((status, kind, body), (200, "image/png", PNG))
        status, _, _ = self.http("GET", f"/{image_store.IMAGES_FOLDER}/{record['id']}/{image_store.RECORD}")
        self.assertEqual(status, 404)

    def test_server_serves_both_images_of_a_pair(self) -> None:
        after = self.temporary / "after.png"
        _ = after.write_bytes(PNG)
        record = images.register(after, "Cards", self.owner_id(), "Phase image-pairs", before=self.shot)
        for file in ("before.png", "after.png"):
            with self.subTest(file=file):
                self.assertEqual(self.http("GET", images.image_path(record, file)), (200, "image/png", PNG))

    def test_server_hides_the_image_and_refuses_a_bad_token(self) -> None:
        record = self.register()
        status, _, body = self.http("POST", images.PAGE_PATH, urlencode({"image": record["id"], "token": "wrong"}))
        self.assertEqual(status, 400)
        self.assertEqual(cast(dict[str, str], json.loads(body)), {"reason": "the image token does not match this page"})
        token = images.request_token(images.console_token(self.root), record["id"])
        status, _, body = self.http("POST", images.PAGE_PATH, urlencode({"image": record["id"], "token": token}))
        self.assertEqual((status, cast(dict[str, str], json.loads(body))), (200, {"state": "done"}))
        self.assertEqual(images.records(self.root), [])
        self.assertNotIn(record["id"].encode(), self.http("GET", images.PAGE_PATH)[2])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.http("GET", images.image_path(record)), (200, "image/png", PNG))
        status, _, body = self.http("GET", images.PAGE_PATH + "?" + urlencode({"image": record["id"]}))
        self.assertEqual(status, 200)
        self.assertIn(f'id="image-{record["id"]}"'.encode(), body)
        self.assertIn(b'data-linked-picture>', body)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_removed_and_replaced_picture_links_open_in_the_browser(self) -> None:
        removed = self.register("Kept picture")
        token = images.request_token(images.console_token(self.root), removed["id"])
        self.submit(urlencode({"image": removed["id"], "token": token, "action": "approved"}))
        images.delete(self.root, removed["id"])
        first = self.register("Current picture")
        second = self.register("Current picture")
        self.assertEqual(images.replace_older_copies(self.root, second), (first["id"],))
        current = self.register("Current picture")
        self.assertEqual(images.replace_older_copies(self.root, current), (second["id"],))
        browser = shared_chrome(self)
        for link, target, read_only in ((removed, removed, True), (first, current, False)):
            with self.subTest(link=link["id"]):
                browser.navigate("about:blank")
                browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}#image={link['id']}")
                selector = json.dumps(f"#image-{target['id']}")
                expression = r"""(async () => {
 const selector = SELECTOR;
 const card = await new Promise((resolve, reject) => {
   const timeout = setTimeout(() => { observer.disconnect(); reject(Error('Picture missing')); }, 4000);
   const observer = new MutationObserver(find);
   observer.observe(document.body, {childList: true, subtree: true, attributes: true});
   function find() {
     const node = document.querySelector(selector);
     if (!node || node.hidden) return;
     clearTimeout(timeout);
     observer.disconnect();
     resolve(node);
   }
   find();
 });
 const picture = card.querySelector('img');
 await picture.decode();
 return {
   path: picture.getAttribute('src'),
   readOnly: !card.querySelector('form'),
   groupCount: document.querySelector('[data-image-groups] .group-count').textContent,
 };
})()""".replace("SELECTOR", selector)
                response = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                           "returnByValue": True}, browser.session)
                self.assertNotIn("exceptionDetails", response, response)
                self.assertEqual(cast(dict[str, object], response["result"]).get("value"),
                                 {"path": images.image_path(target), "readOnly": read_only, "groupCount": "1"})

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_hidden_picture_links_open_with_saved_retry_drafts(self) -> None:
        removed = self.register("Removed picture")
        images.delete(self.root, removed["id"])
        answered = self.register("Answered picture")
        token = images.request_token(images.console_token(self.root), answered["id"])
        self.submit(urlencode({"image": answered["id"], "token": token, "action": "approved"}))
        drafts: list[tuple[str, dict[str, str]]] = []
        for record in (removed, answered):
            identity = record["id"]
            token = images.request_token(images.console_token(self.root), identity)
            round_id = images.feedback_round(set())
            drafts.append((identity, {"words": "Keep the title.", "token": token, "round": round_id,
                                      "retryAction": "feedback", "retryRound": round_id}))
        browser = shared_chrome(self)
        seed = """if (location.pathname === PAGE) {
  sessionStorage.setItem('images.answer-drafts:' + location.pathname, JSON.stringify(DRAFTS));
}""".replace("PAGE", json.dumps(images.PAGE_PATH)).replace("DRAFTS", json.dumps(drafts))
        _ = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": seed}, browser.session)
        for record in (removed, answered):
            with self.subTest(picture=record["title"]):
                identity = record["id"]
                browser.navigate("about:blank")
                browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}#image={identity}")
                expression = r"""(async () => {
 const identity = IDENTITY;
 const picture = await new Promise((resolve, reject) => {
   const timeout = setTimeout(() => { observer.disconnect(); reject(Error('Picture missing')); }, 4000);
   const observer = new MutationObserver(find);
   observer.observe(document.body, {childList: true, subtree: true});
   function find() {
     const image = document.querySelector('#image-' + identity + '[data-linked-picture] img');
     if (!image) return;
     clearTimeout(timeout);
     observer.disconnect();
     resolve(image);
   }
   find();
 });
 await picture.decode();
 return [picture.getAttribute('src'), document.getElementById('feedback-' + identity).value];
})()""".replace("IDENTITY", json.dumps(identity))
                result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                         "returnByValue": True}, browser.session)
                self.assertNotIn("exceptionDetails", result, result)
                self.assertEqual(cast(dict[str, object], result["result"]).get("value"),
                                 [images.image_path(record), "Keep the title."])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_missing_picture_link_scrolls_to_the_saved_retry_draft(self) -> None:
        identity = self.register()["id"]
        shutil.rmtree(images.images_root(self.root) / identity)
        token = images.request_token(images.console_token(self.root), identity)
        round_id = images.feedback_round(set())
        draft = {"words": "Keep the title.", "token": token, "round": round_id,
                 "retryAction": "feedback", "retryRound": round_id}
        drafts = [(identity, draft)]
        for title, fields in (("Empty feedback", {"error": "Enter feedback first."}),
                              ("Empty question", {"error": "Enter a question first.", "words": "  "}),
                              ("Unsent words", {"words": "Keep the border."}),
                              ("Approval", {"retryAction": "approved", "retryRound": round_id})):
            missing = self.register(title)["id"]
            shutil.rmtree(images.images_root(self.root) / missing)
            drafts.append((missing, {"words": "", "round": round_id,
                                     "token": images.request_token(images.console_token(self.root), missing), **fields}))
        _ = self.register("Open picture")
        browser = shared_chrome(self)
        seed = """if (location.pathname === PAGE) {
  sessionStorage.setItem('images.answer-drafts:' + location.pathname, JSON.stringify(DRAFTS));
  window.draftScrolls = [];
  const scroll = Element.prototype.scrollIntoView;
  Element.prototype.scrollIntoView = function(...options) {
    if (this.id.startsWith('image-draft-')) {
      draftScrolls.push([this.id, this.closest('[data-images]').dataset.linkedImageRequest]);
    }
    return scroll.apply(this, options);
  };
}""".replace("PAGE", json.dumps(images.PAGE_PATH)).replace("DRAFTS", json.dumps(drafts))
        _ = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": seed}, browser.session)
        browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}#image={identity}")
        expression = r"""(async () => {
 const identity = IDENTITY;
 await new Promise((resolve, reject) => {
   const timeout = setTimeout(() => { observer.disconnect(); reject(Error('No answer for the link')); }, 4000);
   const observer = new MutationObserver(find);
   observer.observe(document.body, {childList: true, subtree: true});
   function find() {
     const list = document.querySelector('[data-images]');
     if (list.dataset.linkedImageRequest !== identity) return;
     clearTimeout(timeout);
     observer.disconnect();
     resolve();
   }
   find();
 });
 const draft = document.getElementById('image-draft-' + identity);
 const open = document.querySelector('[data-image] form[data-image-form]');
 const errors = [];
 for (const action of ['feedback', 'question']) {
   open.querySelector('button[value="'+action+'"]').click();
   errors.push(open.querySelector('[data-image-status]').innerText);
   draft.querySelector('textarea').dispatchEvent(new Event('input', {bubbles:true}));
   const stored = JSON.parse(sessionStorage.getItem('images.answer-drafts:' + location.pathname));
   errors.push(stored.some(([id]) => id === open.elements.image.value));
 }
 const restored = MISSING.map(id => document.getElementById('image-draft-'+id)?.querySelector('textarea').value ?? null);
 return [draft.querySelector('textarea').value, draftScrolls, restored, errors];
})()""".replace("IDENTITY", json.dumps(identity)).replace("MISSING", json.dumps([key for key, _ in drafts[1:]]))
        result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                     "returnByValue": True}, browser.session)
        self.assertNotIn("exceptionDetails", result, result)
        self.assertEqual(cast(dict[str, object], result["result"]).get("value"),
                         ["Keep the title.", [[f"image-draft-{identity}", identity]],
                          [None, None, "Keep the border.", ""],
                          ["", False, "", False]])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_sequence_keeps_one_set_of_controls_when_it_restores_a_retry_draft(self) -> None:
        second = self.temporary / "second.png"
        third = self.temporary / "third.png"
        for path in (second, third):
            _ = path.write_bytes(PNG)
        record = images.register(self.shot, "Walk the pages", self.owner_id(), "Phase image-sequence",
                                 sequence=((self.shot, "First"), (second, "Second"), (third, "Third")))
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        round_id = images.feedback_round(set())
        draft = {"words": "Keep the sequence.", "token": token, "round": round_id,
                 "retryAction": "feedback", "retryRound": round_id}
        browser = shared_chrome(self)
        seed = """if (location.pathname === PAGE) {
  sessionStorage.setItem('images.answer-drafts:' + location.pathname, JSON.stringify(DRAFTS));
}""".replace("PAGE", json.dumps(images.PAGE_PATH)).replace("DRAFTS", json.dumps([[identity, draft]]))
        _ = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": seed}, browser.session)
        browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}#image={identity}")
        images.delete(self.root, identity)
        expression = r"""(async () => {
 const identity = IDENTITY;
 const linked = await new Promise((resolve, reject) => {
   const timeout = setTimeout(() => { observer.disconnect(); reject(Error('Linked sequence missing')); }, 4000);
   const observer = new MutationObserver(find);
   observer.observe(document.body, {childList: true, subtree: true});
   function find() {
     const card = document.getElementById('image-' + identity);
     if (!card?.hasAttribute('data-linked-picture')) return;
     clearTimeout(timeout);
     observer.disconnect();
     resolve(card);
   }
   find();
   document.dispatchEvent(new Event('visibilitychange'));
 });
 const next = linked.querySelector('[data-sequence-move="1"]');
 next.click();
 const second = linked.querySelector('[data-sequence-image]:not([hidden])').dataset.sequenceLabel;
 next.click();
 const third = linked.querySelector('[data-sequence-image]:not([hidden])').dataset.sequenceLabel;
 const draft = document.getElementById('image-draft-' + identity);
 return [document.querySelectorAll('[data-image-sequence]').length, second, third,
         draft.querySelector('textarea').value];
})()""".replace("IDENTITY", json.dumps(identity))
        result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                     "returnByValue": True}, browser.session)
        self.assertNotIn("exceptionDetails", result, result)
        self.assertEqual(cast(dict[str, object], result["result"]).get("value"),
                         [1, "Second", "Third", "Keep the sequence."])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_pause_handoff_removes_retry_and_keeps_words_for_resume(self) -> None:
        record = self.register("Check the border")
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode({"image": identity, "token": token, "action": "feedback", "feedback": "Use a darker border."})
        owner = staff.pause(self.owner_id(), "Test pause")
        pause = owner.paused
        assert isinstance(pause, staff.Paused)
        hold = review_hold.DirectorPauseHold(owner.id, pause.resume_key(owner.id), review_hold.PausedDirector())
        calls: list[str] = []

        def deliver(_recipient: str, sender: str, words: str,
                    *options: str) -> tuple[send_result.ConfirmedSendOutcome, str]:
            key = options[options.index("--key") + 1]
            calls.append(key)
            now = datetime.now(UTC).timestamp()
            held = review_hold.ReviewMessage(sender, now, words, key=key)
            hold.keep((review_hold.PauseHeldMessage.incoming(held),), now)
            result = send_result.send_outcome(0, "KEPT: The hold has the words.\nSEND_HANDOFF: resume\n")
            assert isinstance(result, send_result.ConfirmedSendOutcome)
            return result, ""

        def post(_data: bytes) -> tuple[int, bytes]:
            with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
                  patch.object(unrouted_alert, "message_outcome", side_effect=deliver)):
                status, _, result = self.legacy_answer_post(body)
            result_data = cast(dict[str, object], json.loads(result))
            result_data["retry"] = b'value="retry"' in self.http("GET", images.PAGE_PATH)[2]
            return status, json.dumps(result_data).encode()

        probe = r"""<script>
(async () => {
 const failures = [], check = (ok, message) => {if (!ok) failures.push(message);};
 const reply = await fetch(location.pathname, {method:'POST',body:'send'});
 const result = await reply.json();
 check(reply.ok && result.waits?.[0]?.wait === 'resume', 'The pause hold accepts the answer.');
 check(!document.querySelector('[data-image-pause-notice]'), 'The page has no pause status line.');
 check(result.retry === false, 'A pause hold offers no Retry.');
 await fetch('/results', {method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = images.render(self.status).replace(b"</body>", probe.encode() + b"</body>")
        with patch.object(review_hold, "_pause_root", return_value=self.temporary / "pause-holds"):
            self.assertEqual(firefox_probe_results(page, post_page=post), [[]])
            _ = hold.continuation_notice()
            self.assertEqual(hold.sealed_path.read_text(encoding="utf-8").count("Use a darker border."), 1)
        self.assertEqual(len(calls), 1)
        source = self.http("GET", images.PAGE_PATH)[2]
        self.assertNotIn(f'data-image="{identity}"'.encode(), source)
        self.assertNotIn(b'value="retry"', source)

    def test_server_keeps_legacy_feedback_until_it_can_recover_delivery(self) -> None:
        record = self.register()
        token = images.request_token(images.console_token(self.root), record["id"])
        body = urlencode({"image": record["id"], "token": token, "feedback": "Too dark.", "action": "feedback"})
        with patch.object(change_page, "send_message", side_effect=RuntimeError("session gone")):
            status, _, answer = self.legacy_answer_post(body)
        self.assertEqual((status, cast(dict[str, str], json.loads(answer))),
                         (503, {"reason": "shot-owner did not get the message (session gone). "
                                          + "Your answer is saved and waits. You do not need to do anything.",
                                "saved": True}))
        status, _, answer = self.legacy_answer_post(body)
        self.assertEqual((status, json.loads(answer)),
                         (200, {"state": "done", "accepted": ["shot-owner"]}))
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn(record["id"], self.http("GET", images.PAGE_PATH)[2].decode())

    def test_recovery_routes_feedback_from_a_gone_owner_to_the_item_producer(self) -> None:
        _, producer, item = self.list_item()
        record = images.register(self.shot, "Check the header", self.owner_id(), "Phase check", list_item=item.id)
        words = "Keep the darker border."
        original = staff.snapshot

        def without_owner() -> staff.StaffSnapshot:
            members = original()
            return replace(members, rows=tuple(row for row in members.rows if row.id != self.owner_id()))

        with patch.object(change_page, "send_message", return_value="pending"):
            self.assertEqual(self.legacy_answer_post(self.feedback_body(record, words))[0], 202)
        with patch.object(staff, "snapshot", side_effect=without_owner):
            self.recover_mockups_feedback()
            self.recover_mockups_feedback()
        (recipient, _, message), = self.sent
        self.assertEqual(recipient, f"staff:{producer.id}")
        self.assertIn(record["id"], message)
        self.assertIn(words, message)
        self.assertIn("has no staff record.", message)
        saved = image_store.read_answers(images.images_root(self.root), record["id"])
        attempt, = saved["attempts"].values()
        self.assertEqual(attempt["confirmed"], [producer.id])
        self.assertIn("feedback_at", image_store.read_record(images.images_root(self.root) / record["id"]))

    def picture_worker(self) -> tuple[staff.StaffRow, roster.RosterEntry]:
        worker = fixture_member("worker", name="shot-worker", parent=self.owner_id())
        self.assertNotIsInstance(worker.exited, staff.Exited)
        entry = roster.RosterEntry(
            "natedev", "codex", "worker", worker.name, "closed", roster.CannotReceiveMessages("closed"),
            str(self.temporary), roster.NoShowrunner(), roster.NoDirector(), roster.NotAWorker(),
            thread=roster.CodexThread(worker.current_session), worker_closure=roster.WorkerClosure.CONFIRMED)
        return worker, entry

    def test_closed_picture_owner_routes_feedback_to_the_item_producer(self) -> None:
        worker, entry = self.picture_worker()
        _, producer, item = self.list_item()
        record = images.register(self.shot, "Check the header", worker.id, "Phase check", list_item=item.id)

        def deliver(recipient: str, sender: str, message: str, **delivery: str) -> None:
            if recipient == f"session:{worker.current_session}":
                raise change_page.FinalSendFailure(roster.cannot_receive_message_text(entry))
            self.capture(recipient, sender, message, **delivery)

        with (patch.object(roster, "roster", return_value=roster.Roster([entry], [])),
              patch.object(change_page, "send_message", side_effect=deliver)):
            status, _, response = self.legacy_answer_post(self.feedback_body(record, "Keep the header."))
        self.assertEqual(status, 200, response)
        (recipient, _, message), = self.sent
        self.assertEqual(recipient, f"staff:{producer.id}")
        self.assertIn("Keep the header.", message)
        self.assertIn("Mockups sent this feedback to you because a recipient is unavailable.", message)
        self.assertIn("shot-worker is unavailable (closed).", message)
        self.assertNotIn(f'data-image="{record["id"]}"'.encode(), self.http("GET", images.PAGE_PATH)[2])

    def test_recovery_keeps_the_producer_confirmation_after_the_worker_closes(self) -> None:
        worker, entry = self.picture_worker()
        _, producer, item = self.list_item()
        first = images.register(self.shot, "Check the header", worker.id, "Phase check", list_item=item.id)
        second = images.register(self.shot, "Check the border", worker.id, "Phase check", list_item=item.id)
        attempts = ((first, "Keep the header.", "feedback"), (first, "Use the shorter title.", "feedback"),
                    (second, "", "approved"))
        directory = images.images_root(self.root)

        def deliver(recipient: str, sender: str, message: str, **delivery: str) -> None:
            if recipient == f"session:{worker.current_session}":
                raise RuntimeError(roster.cannot_receive_message_text(entry))
            self.capture(recipient, sender, message, **delivery)

        open_entry = replace(entry, status="running; pane 5", reach=roster.Messageable(f"codex:{worker.current_session}"),
                             worker_closure=roster.WorkerClosure.UNCONFIRMED)
        with (patch.object(roster, "roster", return_value=roster.Roster([open_entry], [])),
              patch.object(change_page, "send_message", side_effect=deliver)):
            for record, words, action in attempts:
                status, _, response = self.legacy_answer_post(self.feedback_body(record, words, action))
                self.assertEqual(status, 503, response)
        for record in (first, second):
            saved = image_store.read_answers(directory, record["id"])
            self.assertTrue(saved["attempts"])
            for attempt in saved["attempts"].values():
                self.assertEqual(attempt["recipients"], [worker.id, producer.id])
                self.assertEqual(attempt["confirmed"], [producer.id])
        self.assertEqual(len(self.sent), 3)
        self.sent.clear()

        with (patch.object(roster, "roster", return_value=roster.Roster([entry], [])),
              patch.object(change_page, "send_message", side_effect=deliver)):
            self.recover_mockups_feedback()
            self.recover_mockups_feedback()

        self.assertEqual(self.sent, [])
        page = self.http("GET", images.PAGE_PATH)[2]
        for record in (first, second):
            saved = image_store.read_answers(directory, record["id"])
            for attempt in saved["attempts"].values():
                self.assertEqual(attempt["recipients"], [producer.id])
                self.assertEqual(attempt["confirmed"], [producer.id])
            self.assertIn("feedback_at", image_store.read_record(directory / record["id"]))
            self.assertNotIn(f'data-image="{record["id"]}"'.encode(), page)

    def test_recovery_closes_removed_pictures_after_the_owner_route_fails(self) -> None:
        worker, entry = self.picture_worker()
        _, producer, item = self.list_item()
        entry = replace(entry, status="done; pane 5",
                        reach=roster.Messageable(f"worker:fixture/{worker.name}"),
                        worker_closure=roster.WorkerClosure.UNCONFIRMED)
        first = images.register(self.shot, "Check the header", worker.id, "Phase check", list_item=item.id)
        second = images.register(self.shot, "Check the border", worker.id, "Phase check", list_item=item.id)
        answers = ((first, "Keep the header.", "feedback"), (first, "Use the shorter title.", "feedback"),
                   (second, "", "approved"))
        directory = images.images_root(self.root)
        owner_route_fails = False
        producer_sends: list[str] = []
        reason = "FAILED: the conversation has no proved Claude process generation"

        def deliver(recipient: str, _sender: str, message: str, *_options: str
                    ) -> tuple[send_result.ConfirmedSendOutcome | send_result.UnconfirmedSendOutcome, str]:
            if recipient == f"session:{worker.current_session}":
                if not owner_route_fails:
                    return send_result.send_outcome(5, "PENDING: No receipt yet."), ""
                return send_result.send_outcome(3, reason), reason
            self.assertEqual(recipient, f"staff:{producer.id}")
            producer_sends.append(message)
            return send_result.send_outcome(0, "SENT: Confirmed."), ""

        with (patch.object(roster, "roster", return_value=roster.Roster([entry], [])),
              patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", side_effect=deliver)):
            for record, words, action in answers:
                status, _, response = self.legacy_answer_post(self.feedback_body(record, words, action))
                self.assertEqual(status, 202, response)
            for record in (first, second):
                identity = record["id"]
                for attempt in image_store.read_answers(directory, identity)["attempts"].values():
                    self.assertEqual(attempt["recipients"], [worker.id, producer.id])
                    self.assertEqual(attempt["confirmed"], [producer.id])
                images.delete(self.root, identity)
                self.assertIn(f'data-image-answer-pending="{identity}"'.encode(), self.http("GET", images.PAGE_PATH)[2])
            producer_sends.clear()
            owner_route_fails = True
            self.recover_mockups_feedback()
            self.recover_mockups_feedback()

        self.assertEqual(producer_sends, [])
        page = self.http("GET", images.PAGE_PATH)[2]
        for record in (first, second):
            identity = record["id"]
            for attempt in image_store.read_answers(directory, identity)["attempts"].values():
                self.assertEqual(attempt["recipients"], [producer.id])
                self.assertEqual(attempt["confirmed"], [producer.id])
            self.assertNotIn(f'data-image-answer-pending="{identity}"'.encode(), page)

    def test_recovery_keeps_sending_to_the_producer_after_the_owner_route_fails(self) -> None:
        worker, entry = self.picture_worker()
        entry = replace(entry, status="done; pane 5",
                        reach=roster.Messageable(f"worker:fixture/{worker.name}"),
                        worker_closure=roster.WorkerClosure.UNCONFIRMED)
        _ = self.enterContext(patch.object(roster, "roster", return_value=roster.Roster([entry], [])))
        _, producer, item = self.list_item()
        record = images.register(self.shot, "Check the header", worker.id, "Phase check", list_item=item.id)
        directory = images.images_root(self.root)
        identity = record["id"]
        with patch.object(change_page, "send_message", return_value="pending"):
            status, _, response = self.legacy_answer_post(self.feedback_body(record, "Keep the header."))
            self.assertEqual(status, 202, response)

        def deliver(recipient: str, sender: str, message: str, **delivery: str) -> None:
            self.assertEqual(recipient, f"staff:{producer.id}")
            self.capture(recipient, sender, message, **delivery)

        with patch.object(change_page, "send_message",
                          side_effect=[change_page.FinalSendFailure("FAILED: The owner cannot take messages."), "pending"]):
            self.recover_mockups_feedback()
        attempt, = image_store.read_answers(directory, identity)["attempts"].values()
        self.assertEqual(attempt["recipients"], [producer.id])
        self.assertEqual(attempt["confirmed"], [])

        with patch.object(change_page, "send_message", side_effect=deliver):
            self.recover_mockups_feedback(due=True)
            self.recover_mockups_feedback(due=True)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Keep the header.", self.sent[0][2])
        self.assertNotIn(f'data-image="{identity}"'.encode(), self.http("GET", images.PAGE_PATH)[2])

    def test_recovery_delays_each_attempt_and_continues_after_an_exception(self) -> None:
        assert self.review_server is not None
        self.review_server.next_code_check = float("inf")
        first, second = self.register("First screen"), self.register("Second screen")
        first, second = sorted((first, second), key=lambda record: record["id"])
        with patch.object(change_page, "send_message", return_value="pending"):
            for record in (first, second):
                self.assertEqual(self.legacy_answer_post(self.feedback_body(record, "Keep this."))[0], 202)
        directory = images.images_root(self.root)
        first_key, = image_store.read_answers(directory, first["id"])["attempts"]
        address = (first["id"], first_key)
        retries: dict[tuple[str, str], images.FeedbackRetry] = {}
        maintenance = image_store.AnswerMaintenance()
        original = images.send_answer
        first_index = directory / f".review-link-image-page-answers-{first['id']}.index"
        second_index = directory / f".review-link-image-page-answers-{second['id']}.index"
        first_index.unlink()
        second_index.unlink()
        write_atomic = atomic_file.write_locked_atomic

        def publish(path: Path, content: str | bytes, *, mode: int | None = None) -> None:
            if path == first_index:
                raise PermissionError(path)
            write_atomic(path, content, mode=mode)

        def deliver(root: Path, identity: str, answer: str, feedback: str, *,
                    retry_key: str, recovering: bool) -> images.ImageAnswerSent:
            if identity == first["id"]:
                raise RuntimeError("The fixture interrupted a send.")
            return original(root, identity, answer, feedback, retry_key=retry_key, recovering=recovering)

        with (patch.object(images, "send_answer", side_effect=deliver) as send,
              patch.object(atomic_file, "write_locked_atomic", side_effect=publish),
              patch.object(images, "monotonic") as clock):
            for now, calls, due in ((0, 2, 5), (4, 2, 5), (5, 3, 15), (15, 4, 35),
                                    (35, 5, 75), (75, 6, 155), (155, 7, 315),
                                    (315, 8, 615), (614, 8, 615), (615, 9, 915)):
                clock.return_value = now
                self.assertFalse(images.recover_answers(self.root, retries, maintenance))
                self.assertEqual(send.call_count, calls)
                self.assertEqual(retries[address].due, due)
        self.assertFalse(first_index.exists())
        self.assertTrue(second_index.exists())
        self.assertEqual(len(self.sent), 1)

    def test_held_answers_name_the_wait_and_offer_no_retry(self) -> None:
        for code, header, wait in (
                (0, "KEPT: The batch has the words.\nSEND_HANDOFF: batch", "batch"),
                (0, "SKIPPED: The batch already has the words.\nSEND_HANDOFF: batch", "batch"),
                (1, "QUEUED: The owner is offline.", "queued")):
            with self.subTest(header=header):
                identity = self.register()["id"]
                token = images.request_token(images.console_token(self.root), identity)
                body = urlencode({"image": identity, "token": token, "action": "feedback", "feedback": "Use a darker border."})
                with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
                      patch.object(unrouted_alert, "message_outcome", return_value=(send_result.send_outcome(code, header), "")) as wire):
                    status, _, payload = self.legacy_answer_post(body)
                    wire.assert_called_once()
                self.assertEqual(status, 200, payload)
                self.assertEqual(json.loads(payload),
                                 {"state": "done", "accepted": ["shot-owner"],
                                  "waits": [{"recipient": "shot-owner", "wait": wait}]})
                page = self.http("GET", images.PAGE_PATH)[2]
                self.assertNotIn(f'data-image="{identity}"'.encode(), page)
                self.assertNotIn(b'value="retry"', page)

    def test_pending_answers_keep_the_draft_until_send_proves_acceptance(self) -> None:
        for code, header in (
                (5, "PENDING: The sender has not attempted delivery."),
                (6, "RETRY: The delivery is in progress."),
                (0, "SKIPPED: The key is already held for shot-owner."),
                (SAVED.exit_code, SAVED.text), (SUBMITTED.exit_code, SUBMITTED.text)):
            with self.subTest(header=header):
                identity = self.register()["id"]
                directory = images.images_root(self.root)
                token = images.request_token(images.console_token(self.root), identity)
                words = "Use a darker border."
                body = urlencode({"image": identity, "token": token, "action": "feedback", "feedback": words})
                with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
                      patch.object(unrouted_alert, "message_outcome",
                                   return_value=(send_result.send_outcome(code, header), "")) as wire):
                    status, _, payload = self.legacy_answer_post(body)
                    wire.assert_called_once()
                self.assertEqual(status, 202, payload)
                self.assertEqual(json.loads(payload), {"state": "pending", "reason": images.ANSWER_PENDING})
                self.assertNotIn("feedback_at", image_store.read_record(directory / identity))
                attempt, = image_store.read_answers(directory, identity)["attempts"].values()
                self.assertEqual(attempt["confirmed"], [])
                self.assertIn(words, attempt.get("words", ""))
                self.assertIn(f'data-image="{identity}"'.encode(), self.http("GET", images.PAGE_PATH)[2])

    def test_repeat_guard_hold_keeps_feedback_pending_until_send_accepts_it(self) -> None:
        record = self.register()
        identity = record["id"]
        key_token = images.request_token(images.console_token(self.root), identity)
        directory = images.images_root(self.root)
        replies = ((send_result.send_outcome(4, "HELD: repeat guard"), ""),
                   (send_result.send_outcome(0, "SENT: Delivered."), ""))
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", side_effect=replies)):
            status, _, payload = self.legacy_answer_post(self.feedback_body(record, "Keep the border."))
            self.assertEqual(status, 202, payload)
            self.assertEqual(json.loads(payload), {
                "state": "pending", "reason": images.ANSWER_PENDING,
                "waits": [{"recipient": "shot-owner", "wait": "held"}],
            })
            page = self.http("GET", images.PAGE_PATH)[2]
            self.assertIn(b"does not have your message yet.", page)
            self.assertNotIn(b'value="retry"', page)
            key, = image_store.read_answers(directory, identity)["attempts"]
            check = urlencode({"image": identity, "token": key_token, "action": "check", "retry_key": key})
            status, _, payload = self.legacy_answer_post(check)
        self.assertEqual(status, 200, payload)
        self.assertEqual(json.loads(payload), {"state": "done", "accepted": ["shot-owner"]})
        self.assertNotIn("waits", image_store.read_answers(directory, identity)["attempts"][key])

    def test_the_latest_answer_without_a_wait_keeps_the_earlier_wait(self) -> None:
        record = self.register()
        replies = ((send_result.send_outcome(0, "SKIPPED: Key accepted.\nSEND_HANDOFF: queued"), ""),
                   (send_result.send_outcome(0, "SENT: Delivered."), ""))
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", side_effect=replies)):
            status, _, payload = self.legacy_answer_post(self.feedback_body(record, "First answer."))
            self.assertEqual(status, 200, payload)
            self.assertEqual(json.loads(payload)["waits"], [{"recipient": "shot-owner", "wait": "queued"}])
            earlier = self.http("GET", images.PAGE_PATH)[2]
            self.assertRegex(earlier, rb'data-answer-waits="[^"]*is offline\. It gets your message when it is online again\.')
            status, _, payload = self.legacy_answer_post(self.feedback_body(record, "Second answer."))
        self.assertEqual(status, 200, payload)
        page = self.http("GET", images.PAGE_PATH)[2]
        self.assertRegex(page, rb'data-answer-waits="[^"]*is offline\. It gets your message when it is online again\.')
        unread = send_result.send_outcome(0, f"SKIPPED: {send_result.HANDOFF_UNREAD}")
        delivered = send_result.send_outcome(0, "SENT: Delivered.")
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", side_effect=((unread, ""), (delivered, "")))):
            self.recover_mockups_feedback(due=True)
            wait_page = self.http("GET", images.PAGE_PATH)[2]
            self.assertRegex(wait_page, rb'data-answer-waits="[^"]*is offline\. It gets your message when it is online again\.')
            self.recover_mockups_feedback(due=True)
        page = self.http("GET", images.PAGE_PATH)[2]
        self.assertIn(b'data-answer-waits="{}"', page)

    def test_permission_error_keeps_the_linked_card_and_saved_retry_available(self) -> None:
        record = self.register()
        identity = record["id"]
        directory = images.images_root(self.root)
        path = images.PAGE_PATH + "?" + urlencode({"image": identity})
        token = images.request_token(images.console_token(self.root), identity)
        with patch.object(change_page, "send_message", side_effect=RuntimeError("Owner offline.")):
            status, _, payload = self.legacy_answer_post(self.feedback_body(record, "Keep the border."))
        self.assertEqual(status, 503, payload)
        key, = image_store.read_answers(directory, identity)["attempts"]
        real_read = image_store.read_record

        def read(folder: Path) -> image_store.ImageRecord:
            if folder == directory / identity:
                raise PermissionError(folder)
            return real_read(folder)

        with patch.object(image_store, "read_record", side_effect=read):
            status, _, page = self.http("GET", path)
            self.assertEqual(status, 200, page)
            self.assertIn(f'id="image-{identity}"'.encode(), page)
            self.assertIn(f"Unreadable picture {identity}".encode(), page)
            self.assertIn(b"Keep the border.", page)
            retry = urlencode({"image": identity, "token": token, "action": "retry", "retry_key": key})
            status, _, payload = self.legacy_answer_post(retry)
        self.assertEqual(status, 200, payload)
        (_, _, message), = self.sent
        self.assertIn("Keep the border.", message)

    def test_answer_index_reads_again_only_after_an_answer_write(self) -> None:
        record = self.register()
        identity = record["id"]
        directory = images.images_root(self.root)
        token = images.console_token(self.root)
        image_store.write_answers(directory, image_store.new_answers(record))
        with patch.object(image_store, "read_page_answers", wraps=image_store.read_page_answers) as read:
            self.assertEqual(images.page_feedback(directory, token)[0].pending, {})
            self.assertEqual(images.page_feedback(directory, token)[0].pending, {})
            read.assert_called_once_with(directory, identity)
            read.reset_mock()
            with patch.object(change_page, "send_message", return_value="pending"):
                status, _, payload = self.legacy_answer_post(self.feedback_body(record, "Keep the border."))
            self.assertEqual(status, 202, payload)
            self.assertIn(identity, images.page_feedback(directory, token)[0].pending)
            self.assertIn(identity, images.page_feedback(directory, token)[0].pending)
            read.assert_called_once_with(directory, identity)

    def test_picture_routes_bound_index_reads_and_keep_replacement_links(self) -> None:
        server = self.review_server
        assert server is not None
        server.next_code_check = float("inf")
        keeper, _, item = self.list_item()
        current = self.register("Current picture")
        directory = images.images_root(self.root)
        older = "0123456789ab"
        _ = the_list.update(keeper.id, item.id, {"evidence": f"See {images.PAGE_PATH}#image={older}"}, source="nate")
        saved = image_store.new_answers(current)
        saved["id"] = older
        saved["replaced_by"] = current["id"]
        saved["attempts"]["pending"] = {
            "message": "Keep the border.", "answered": [], "recipients": [], "confirmed": [],
        }
        saved["attempts"]["large-legacy"] = {
            "message": "Old delivery words " * 16384, "answered": [], "recipients": ["owner"], "confirmed": ["owner"],
        }
        for number in range(2048):
            saved["attempts"][f"delivered-{number}"] = {
                "message": "Old delivery words", "answered": [], "recipients": ["owner"], "confirmed": ["owner"],
            }
        source = directory / f".review-link-image-answers-{older}.json"
        index = directory / f".review-link-image-page-answers-{older}.index"
        replacement = directory / f".review-link-image-replacement-{older}.index"
        studio = "/console/studio.html?" + urlencode({"item": f"{keeper.id}/{item.id}", "detail": "1"})
        counts = dict.fromkeys((source, index, replacement), 0)
        real_open = io.open
        maintenance = image_store.AnswerMaintenance()
        confirmed_source = directory / f".review-link-image-answers-{current['id']}.json"
        confirmed_index = directory / f".review-link-image-page-answers-{current['id']}.index"

        def track_open(file: int | str | Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                       errors: str | None = None, newline: str | None = None, closefd: bool = True,
                       opener: Callable[[str, int], int] | None = None) -> object:
            if not isinstance(file, int) and (opened := Path(file)) in counts and mode in ("r", "rt", "rb"):
                raw = CountedAnswerReader(opened, counts)
                if buffering == 0:
                    return raw
                buffer = io.BufferedReader(raw)
                if mode == "rb":
                    return buffer
                return io.TextIOWrapper(buffer, encoding=encoding, errors=errors, newline=newline)
            return real_open(file, mode, buffering, encoding, errors, newline, closefd, opener)

        def check_routes(state: str, *, fallback: bool = False, feedback: bool = True, fresh: bool = False,
                         confirmed: tuple[image_store.DraftMatch, ...] = ()) -> None:
            for route, expected, shown in (
                (images.PAGE_PATH, b"Keep the border.", feedback),
                (f"{images.PAGE_PATH}?image={older}", f'data-linked-image="{current["id"]}"'.encode(), not fallback),
                (f"{images.PAGE_PATH}?after-answer=first@previous", b"Keep the border.", feedback),
                (studio, b"item-picture-thumbnails", not fallback),
            ):
                with self.subTest(state=state, route=route):
                    if fresh:
                        image_store.write_answers(directory, saved)
                    if index.exists():
                        index.touch()
                    if confirmed:
                        confirmed_index.touch()
                    counts.update(dict.fromkeys(counts, 0))
                    with patch.object(io, "open", track_open), patch.object(builtins, "open", track_open):
                        status, _, page = self.http("GET", route)
                    self.assertEqual(status, 200, page)
                    self.assertEqual(expected in page, shown)
                    if route.endswith("first@previous"):
                        self.assertIn(b'data-handled-answers="first"', page)
                    if fallback and route == studio:
                        self.assertIn(f"#image={older}".encode(), page)
                    if fallback and route.endswith(f"image={older}"):
                        self.assertIn(f"replacement for image {older}".encode(), page)
                    self.assertLessEqual(counts[source], 64)
                    self.assertLessEqual(counts[index], 1024)
                    self.assertLessEqual(counts[replacement], 128)
                    if route == studio:
                        self.assertEqual(counts[index], 0)
                    if confirmed:
                        self.assertEqual(counts[confirmed_source], 0)
                        self.assertLessEqual(counts[confirmed_index], 4096)
                        self.assertNotIn(b"Large confirmed feedback", page)
                        if route == studio:
                            self.assertEqual(counts[confirmed_index], 0)
                        else:
                            self.assertGreater(counts[confirmed_index], 0)
                            for draft in confirmed:
                                self.assertIn(draft.words_digest.encode(), page)
                            self.assertIn(b'data-answer-digest=', page)
                    total_index = counts[index] + counts.get(confirmed_index, 0)
                    print(f"{state} {urlsplit(route).path} {urlsplit(route).query}: "
                          + f"{counts[source]} answer bytes, {total_index} index bytes, "
                          + f"{counts[replacement]} legacy replacement bytes", flush=True)

        _ = source.write_text(json.dumps(saved), encoding="utf-8")
        self.assertGreater(source.stat().st_size, 500_000)
        with patch.object(io, "open", track_open), patch.object(builtins, "open", track_open):
            self.assertEqual(len(source.read_bytes()), counts[source])
        check_routes("legacy before repair", fallback=True, feedback=False)
        _ = maintenance.refresh(directory)
        self.assertEqual(list(directory.glob(f"*{older}.json")), [source])
        check_routes("legacy after one repair pass")
        index.unlink()
        check_routes("legacy missing index", feedback=False)
        _ = maintenance.refresh(directory)
        check_routes("legacy index restored")

        replacement.unlink()
        check_routes("current answer", fresh=True)
        index.unlink()
        check_routes("current answer missing index", feedback=False)
        _ = maintenance.refresh(directory)
        header, _, data = index.read_bytes().partition(b"\n")
        size = int(header.split()[1], 16)
        metadata = cast(dict[str, object], json.loads(data[:size]))
        metadata["attempts"] = {}
        damaged = json.dumps(metadata, separators=(",", ":")).encode()
        _ = index.write_bytes(header.split()[0] + f" {len(damaged):016x} ".encode() + header.split()[2]
                              + b"\n" + damaged)
        check_routes("current answer damaged metadata", feedback=False)
        _ = maintenance.refresh(directory)
        check_routes("current answer repaired")
        sealed = index.read_bytes()
        _ = index.write_bytes(sealed[:-1] + b"!")
        check_routes("current answer damaged display", feedback=False)
        _ = maintenance.refresh(directory)
        check_routes("current answer display restored")

        with source.open("r+b") as stream:
            _ = stream.truncate(source.stat().st_size - 1)
        check_routes("truncated answer", fallback=True, feedback=False)
        with patch.object(image_store, "read_answers", wraps=image_store.read_answers) as read:
            _ = maintenance.refresh(directory)
            _ = maintenance.refresh(directory)
            read.assert_called_once_with(directory, older)
        image_store.write_answers(directory, saved)
        self.assertEqual(maintenance.refresh(directory).retry_keys[older], ("pending",))

        saved["attempts"]["pending"]["message"] = "Hidden pending words " * 16384
        image_store.write_answers(directory, saved)
        self.assertGreater(index.stat().st_size, 300_000)
        token = images.request_token(images.console_token(self.root), older)
        hold = urlencode({"image": older, "token": token, "action": "feedback"}).encode()
        counts.update(dict.fromkeys(counts, 0))
        with patch.object(io, "open", track_open), patch.object(builtins, "open", track_open):
            held = images.render(server.delivery_status, held_bodies=lambda: (hold,))
        self.assertNotIn(b"Hidden pending words", held)
        self.assertEqual(counts[source], 0)
        self.assertGreater(counts[index], 0)
        self.assertLessEqual(counts[index], 1024)
        print(f"held Mockups feedback: {counts[index]} index bytes", flush=True)

        saved["attempts"]["pending"]["message"] = "Keep the border."
        history = image_store.new_answers(current)
        confirmed: list[image_store.DraftMatch] = []
        for number in range(8):
            words = f"{number} " + "Large confirmed feedback 🟦 " * 4096
            round_id = images.feedback_round({"Q1"}) if number % 2 else images.feedback_round(set())
            draft = image_store.AnswerDraft("feedback", words, round_id)
            key = draft.key(directory / current["id"], current["registered_at"])
            if number % 2:
                key += f"/{round_id}"
            history["attempts"][key] = {
                "message": "Delivered.", "words": f"Image {current['id']}: {images.ANSWERS['feedback']}\n{words}",
                "answered": [], "recipients": [self.owner_id()], "confirmed": [self.owner_id()],
            }
            confirmed.append(draft.match_fields())
        image_store.write_answers(directory, history)
        self.assertEqual(list(directory.glob(f"*{current['id']}.json")), [confirmed_source])
        self.assertGreater(confirmed_source.stat().st_size, 1_000_000)
        counts.update(dict.fromkeys((confirmed_source, confirmed_index), 0))
        check_routes("large confirmed drafts", fresh=True, confirmed=tuple(confirmed))

    def test_full_studio_refreshes_a_replacement_after_mockups_warms_the_header(self) -> None:
        keeper, _, item = self.list_item()
        former = self.register("Former target")
        current = self.register("Current target")
        directory = images.images_root(self.root)
        older = "0123456789ab"
        _ = the_list.update(keeper.id, item.id, {"evidence": f"See {images.PAGE_PATH}#image={older}"}, source="nate")
        saved = image_store.new_answers(former)
        saved["id"] = older
        saved["replaced_by"] = former["id"]
        image_store.write_answers(directory, saved)

        linked = self.http("GET", f"{images.PAGE_PATH}?image={older}")[2]
        self.assertIn(f'data-linked-image="{former["id"]}"'.encode(), linked)
        key = f"{keeper.id}/{item.id}"
        row = re.compile(rf'<tbody data-list-item data-key="{key}"[^>]*data-list-card-version="([^"]+)"'.encode())
        studio = "/console/studio.html"

        def studio_row_version() -> bytes:
            status, _, markup = self.http("GET", studio)
            self.assertEqual(status, 200, markup)
            found = row.search(markup)
            assert found is not None
            return found[1]

        previous = studio_row_version()
        self.assertEqual(studio_row_version(), previous)
        source = directory / f".review-link-image-answers-{older}.json"
        assert self.review_server is not None
        self.assertIn(source, self.review_server.studio_cache.read("").stamps)
        directory_stamp = directory.stat().st_mtime_ns
        original = source.read_bytes()
        revised = original.replace(former["id"].encode(), current["id"].encode())
        self.assertNotEqual(revised, original)
        _ = source.write_bytes(revised)
        self.assertEqual(directory.stat().st_mtime_ns, directory_stamp)
        self.assertNotEqual(studio_row_version(), previous)
        detail = self.http("GET", studio + "?" + urlencode({"item": key, "detail": "1"}))[2]
        self.assertIn(f'data-list-picture="{current["id"]}"'.encode(), detail)

    def test_server_loads_legacy_feedback_before_a_mockups_request(self) -> None:
        record = self.register()
        directory = images.images_root(self.root)
        saved = image_store.new_answers(record)
        saved["attempts"]["pending"] = {
            "message": "Keep the old border.", "answered": [], "recipients": [], "confirmed": [],
        }
        path = directory / f".review-link-image-answers-{record['id']}.json"
        _ = path.write_text(json.dumps(saved), encoding="utf-8")
        with (patch.object(change_page, "recover_pending"),
              started_review_server(("127.0.0.1", 0), self.root) as server):
            other = self.register("Another picture")
            image_store.write_answers(directory, image_store.new_answers(other))
            with patch.object(image_store, "read_answers", side_effect=AssertionError("Whole answer read")):
                page = images.render(server.delivery_status)
        self.assertIn(b"Keep the old border.", page)

    def test_removed_feedback_scan_retries_unreadable_answers_and_skips_completed_answers(self) -> None:
        completed = self.register("Completed picture")
        self.assertEqual(self.legacy_answer_post(self.feedback_body(completed, "Delivered."))[0], 200)
        images.delete(self.root, completed["id"])
        removed = self.register("Removed picture")
        identity = removed["id"]
        directory = images.images_root(self.root)
        with patch.object(change_page, "send_message", side_effect=change_page.FinalSendFailure("Offline.")):
            self.assertEqual(self.legacy_answer_post(self.feedback_body(removed, "Keep the border."))[0], 503)
        images.delete(self.root, identity)
        real_read = image_store.read_page_answers
        accessible = False

        def read(folder: Path, picture: str) -> image_store.MockupsFeedback:
            if picture == identity and not accessible:
                raise PermissionError("Fixture denies the answer read.")
            return real_read(folder, picture)

        with patch.object(image_store, "read_page_answers", side_effect=read) as reader:
            first = self.http("GET", images.PAGE_PATH)[2]
            self.assertIn(f"answers for image {identity}".encode(), first)
            stamp = directory.stat().st_mtime_ns
            accessible = True
            reader.reset_mock()
            next_page = self.http("GET", images.PAGE_PATH)[2]
            self.assertEqual(directory.stat().st_mtime_ns, stamp)
            reader.assert_called_once_with(directory, identity)
        self.assertNotIn(b"Unavailable sources", next_page)
        self.assertNotIn(b"Completed picture", next_page)
        self.assertIn(b"Keep the border.", next_page)
        self.assertNotIn(b'value="retry"', next_page)

    def test_restored_picture_accepts_new_feedback_and_delivers_the_saved_feedback(self) -> None:
        record = self.register()
        identity = record["id"]
        directory = images.images_root(self.root)
        record_path = directory / identity / image_store.RECORD
        original = record_path.read_bytes()
        record_path.unlink()
        previous = self.feedback_body(record, "Keep the border.")
        with patch.object(change_page, "send_message", side_effect=change_page.FinalSendFailure("Offline.")):
            self.assertEqual(self.legacy_answer_post(previous)[0], 503)
        saved = image_store.read_answers(directory, identity)
        self.assertEqual(saved["registered_at"], "")
        key, = saved["attempts"]
        _ = record_path.write_bytes(original)
        new = self.feedback_body(record, "Use the short title.")
        self.assertEqual(self.legacy_answer_post(new)[0], 200)
        self.recover_mockups_feedback()
        self.assertEqual(self.legacy_answer_post(previous)[0], 200)

        saved = image_store.read_answers(directory, identity)
        self.assertEqual(saved["registered_at"], record["registered_at"])
        self.assertEqual(saved["attempts"][key]["confirmed"], [self.mockups_owner_id])
        new_delivery, saved_delivery = self.sent
        assert self.owner is not None
        self.assertEqual(new_delivery[0], f"staff:{self.owner.id}")
        self.assertIn("Use the short title.", new_delivery[2])
        self.assertEqual(saved_delivery[0], f"staff:{self.mockups_owner_id}")
        self.assertIn("Keep the border.", saved_delivery[2])

    def recover_mockups_feedback(self, *, due: bool = False) -> None:
        server = self.review_server
        assert server is not None
        if due:
            server.image_answer_retries.clear()
        server.next_code_check = 0
        serve.ReviewLinksServer.service_actions(server)
        worker = server.image_answer_recovery
        assert worker is not None
        worker.join(TEST_HANG_GUARD_SECS)
        self.assertFalse(worker.is_alive())

    def test_waiting_question_feedback_recovers_without_a_browser(self) -> None:
        record = self.register()
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        directory = images.images_root(self.root)
        with patch.object(change_page, "send_message", return_value="pending"):
            self.assertEqual(self.legacy_answer_post(self.feedback_body(record, "Keep the border."))[0], 202)
        question = urlencode({"image": identity, "token": token, "action": "question", "feedback": "Which check passed?"})
        self.assertEqual(self.legacy_answer_post(question)[0], 200)
        key, = image_store.read_answers(directory, identity)["attempts"]
        with patch.object(change_page, "send_message", side_effect=change_page.FinalSendFailure("Offline.")):
            self.recover_mockups_feedback()
        attempt = image_store.read_answers(directory, identity)["attempts"][key]
        self.assertEqual(attempt["confirmed"], [])
        page = self.http("GET", images.PAGE_PATH)[2]
        self.assertIn(b"Keep the border.", page)
        self.assertNotIn(b'value="retry"', page)
        self.assertNotIn(b"Not sent yet", page)
        self.assertNotIn(f'id="feedback-{identity}"'.encode(), page)

        queued = send_result.send_outcome(1, "QUEUED: The owner is offline.")
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", return_value=(queued, "")) as send):
            self.recover_mockups_feedback(due=True)
            self.recover_mockups_feedback()
        send.assert_called_once()
        arguments = cast(tuple[str, ...], send.call_args.args)
        self.assertIn(key, arguments)
        self.assertIn("Keep the border.", arguments[2])
        self.assertEqual(image_store.read_answers(directory, identity)["attempts"][key]["confirmed"], [self.owner_id()])
        page = self.http("GET", images.PAGE_PATH)[2]
        self.assertNotIn(f'data-image-answer-pending="{identity}"'.encode(), page)
        self.assertRegex(page, rb'data-answer-waits="[^"]*is offline\. It gets your message when it is online again\.')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_refresh_reads_recovery_without_posting_feedback(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\npage_refresh_seconds=60\n")
        record = self.register()
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        with patch.object(change_page, "send_message", side_effect=change_page.FinalSendFailure("Offline.")):
            self.assertEqual(self.legacy_answer_post(self.feedback_body(record, "Keep the border."))[0], 503)
        browser = shared_chrome(self)
        browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}?image={identity}")
        state = """(() => {
 const card = document.querySelector('[data-image]');
 return [!!card?.querySelector('[data-image-answer-pending]'), !!card?.querySelector('button[value=retry]'),
         !!card?.querySelector('textarea')];
})()"""
        result = browser.command("Runtime.evaluate", {"expression": state, "returnByValue": True}, browser.session)
        self.assertEqual(cast(dict[str, object], result["result"]).get("value"), [True, False, True])
        self.recover_mockups_feedback()
        question = urlencode({"image": identity, "token": token, "action": "question", "feedback": "Which check passed?"})
        self.assertEqual(self.legacy_answer_post(question)[0], 200)
        result = browser.command("Runtime.evaluate", {"expression": """(async () => {
 const list = document.querySelector('[data-images]');
 const realFetch = window.fetch;
 const posts = [];
 window.fetch = (url, options) => {
   if (options?.method === 'POST') posts.push(url);
   return realFetch(url, options);
 };
 const changed = new Promise((resolve, reject) => {
   const timer = setTimeout(() => { observer.disconnect(); reject(Error('No refresh.')); }, 5000);
   const observer = new MutationObserver(() => {
     if (!list.isConnected) { clearTimeout(timer); observer.disconnect(); resolve(); }
   });
   observer.observe(list.parentElement, { childList: true });
 });
 window.dispatchEvent(new MessageEvent('message', {source:window, origin:location.origin, data:'console-shown'}));
 await changed;
 return [posts.length, !!document.querySelector('[data-image-answer-pending]')];
})()""", "awaitPromise": True, "returnByValue": True}, browser.session)
        self.assertNotIn("exceptionDetails", result, result)
        self.assertEqual(cast(dict[str, object], result["result"]).get("value"), [0, False])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_refresh_and_reload_show_the_queued_pictures_wait(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\npage_refresh_seconds=60\n")
        linked = self.register("Studio filter layout")
        other = self.register("Studio action layout")
        queued = send_result.send_outcome(1, "QUEUED: The owner is offline.")
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", return_value=(queued, ""))):
            status, _, payload = self.legacy_answer_post(self.feedback_body(linked, "Keep the filters."))
        self.assertEqual(status, 200, payload)
        identity = linked["id"]
        browser = shared_chrome(self)
        url = f"http://127.0.0.1:{self.port}{images.PAGE_PATH}?image={identity}#image={identity}"
        browser.navigate(url)
        result = browser.command("Runtime.evaluate", {"expression": r"""(async () => {
 const notice = document.getElementById('image-action-failure');
 const before = notice.textContent;
 const list = document.querySelector('[data-images]');
 const card = list.querySelector('[data-image="OTHER"]');
 const field = card.querySelector('textarea[name=feedback]');
 field.value = 'Keep the action layout.';
 field.dispatchEvent(new Event('input', {bubbles: true}));
 const refreshed = new Promise((resolve, reject) => {
   const timer = setTimeout(() => { observer.disconnect(); reject(Error('No refresh.')); }, 5000);
   const observer = new MutationObserver(() => {
     if (!list.isConnected) { clearTimeout(timer); observer.disconnect(); resolve(); }
   });
   observer.observe(list.parentElement, {childList: true});
 });
 card.querySelector('button[value=feedback]').click();
 await refreshed;
 return [before, notice.textContent];
})()""".replace("OTHER", other["id"]), "awaitPromise": True, "returnByValue": True}, browser.session)
        self.assertNotIn("exceptionDetails", result, result)
        self.assertEqual(cast(dict[str, object], result["result"])["value"],
                         ["shot-owner is offline. It gets your message when it is online again.", ""])
        self.assertIn("Keep the action layout.", self.sent[-1][2])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_retires_a_saved_answer_and_shows_the_handoff_wait(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        identity = self.register("Studio top controls")["id"]
        browser = shared_chrome(self)
        url = f"http://127.0.0.1:{self.port}{images.PAGE_PATH}?image={identity}"
        browser.navigate(url)
        words = "Use a darker border."
        finished = threading.Event()
        deliver_saved = images.deliver_saved_answer

        def deliver(saved: images.SavedImageAnswer) -> None:
            try:
                deliver_saved(saved)
            finally:
                finished.set()

        def run(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                     "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        send_and_read = r"""(async()=>{
 const list=document.querySelector('[data-images]');
 const button=list.querySelector(BUTTON);
 const updated=new Promise((resolve,reject)=>{
  const timer=setTimeout(()=>{observer.disconnect(); reject(Error('The page did not refresh.'));},5000);
  const observer=new MutationObserver(()=>{
   if (!list.isConnected) {clearTimeout(timer); observer.disconnect(); resolve();}
  });
  observer.observe(list.parentElement,{childList:true});
 });
 button.click();
 await updated;
 return {cards: [...document.querySelectorAll('[data-images] article')].filter(card=>card.getClientRects().length).length,
         draft: sessionStorage.getItem('images.answer-drafts:'+location.pathname),
         notice: document.getElementById('image-action-failure').textContent};
})()"""

        _ = run("""(()=>{
 const field=document.querySelector('textarea[name=feedback]');
 field.value=WORDS;
 field.dispatchEvent(new Event('input',{bubbles:true}));
})()""".replace("WORDS", json.dumps(words)))
        with (patch.object(change_page, "send_message", return_value="pending"),
              patch.object(images, "deliver_saved_answer", side_effect=deliver)):
            pending = run(send_and_read.replace("BUTTON", json.dumps('button[value=feedback]')))
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(pending, {"cards": 0, "draft": None, "notice": ""})

        read_wait = "document.getElementById('image-action-failure').textContent"
        reply = send_result.send_outcome(0, "KEPT: The batch has the words.\nSEND_HANDOFF: batch")
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", return_value=(reply, "")) as wire):
            self.recover_mockups_feedback()
            wire.assert_called_once()
        refreshed = run(send_and_read.replace(" const button=list.querySelector(BUTTON);", "").replace(
            " button.click();",
            """ window.dispatchEvent(new MessageEvent('message', {source:window, origin:location.origin,
             data:'console-shown'}));"""))
        assert isinstance(refreshed, dict)
        self.assertEqual(cast(dict[str, object], refreshed).get("notice"),
                         "shot-owner gets your message with its next group of messages.")
        browser.navigate(url)
        self.assertEqual(run(read_wait), "shot-owner gets your message with its next group of messages.")
        self.recover_mockups_feedback(due=True)
        browser.navigate(url)
        self.assertEqual(run(read_wait), "")
        self.assertIn(words, self.sent[-1][2])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_browser_retries_unconfirmed_feedback_with_the_same_words(self) -> None:
        _ = self.register()
        page = images.render(self.status)
        probe = r"""<script>
(async () => {
 const words = 'Keep the darker border.';
 const realFetch = window.fetch.bind(window);
 const responses = [
   [202, '{"state":"pen'],
   [200, '{"state":"do'],
   [202, '{"state":"done"}'],
   [202, '{"state":"pending"}'],
   [200, '{"state":"done","saved":true}'],
 ];
 const failures = [], requests = [];
 const field = document.querySelector('[data-images] textarea[name=feedback]');
 const button = field.form.querySelector('button[value=feedback]');
 const card = field.closest('article');
 window.fetch = async (url, options) => {
   if (url.endsWith('/confirm')) return Response.json({});
   if (url !== location.pathname) return realFetch(url, options);
   if (options?.method !== 'POST') return new Response(responses.length ? SOURCE : SAVED);
   requests.push(new Headers(options.headers).get('X-Undo-Request'));
   if (new URLSearchParams(options.body).get('feedback') !== words)
     failures.push('The request lost the feedback.');
   if (requests.length > 1 && (card.getClientRects().length || !button.disabled ||
       field.value !== words || !field.readOnly || !field.form.querySelector('[data-image-status]').hidden))
     failures.push('The retry must keep the draft and hide the card without an error.');
   const [status, body] = responses.shift();
   return new Response(body, {status, headers:{'Content-Type':'application/json'}});
 };
 try {
   field.value = words;
   field.dispatchEvent(new Event('input', {bubbles:true}));
   button.click();
   const end = performance.now() + 12000;
   while (card.isConnected && performance.now() < end) {
     await new Promise(resolve => setTimeout(resolve, 50));
     dispatchEvent(new Event('online'));
   }
   if (requests.length !== 5 || !requests[0] || new Set(requests).size !== 1)
     failures.push('One press must keep the same request ID through four retries.');
   if (card.isConnected || field.value) failures.push('Remove the card and clear the draft after confirmation.');
 } catch(error) { failures.push(String(error)); }
 await realFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();
</script>"""
        probe = probe.replace("SOURCE", json.dumps(page.decode()).replace("<", r"\u003c"))
        _ = images.delete(self.root, images.records(self.root)[0]["id"])
        probe = probe.replace("SAVED", json.dumps(images.render(self.status).decode()).replace("<", r"\u003c"))
        self.assertEqual(firefox_probe_results(page.replace(b"</body>", probe.encode() + b"</body>")), [[]])

    def test_retry_reports_the_wait_from_an_earlier_recipient(self) -> None:
        _, producer, item = self.list_item()
        record = images.register(self.shot, "Check", self.owner_id(), "Phase check", list_item=item.id)
        identity = record["id"]
        directory = images.images_root(self.root)
        body = self.feedback_body(record, "Keep the darker border.")
        held = send_result.send_outcome(0, "KEPT: Send has the words.\nSEND_HANDOFF: resume"), ""
        failed = send_result.send_outcome(3, "FAILED: The producer is offline."), ""
        queued = send_result.send_outcome(1, "QUEUED: The producer is offline."), ""
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", side_effect=(held, failed, queued)) as wire):
            status, _, payload = self.legacy_answer_post(body)
            self.assertEqual(status, 503, payload)
            (key, attempt), = image_store.read_answers(directory, identity)["attempts"].items()
            self.assertEqual(attempt["confirmed"], [self.owner_id()])
            self.assertEqual(attempt.get("waits"), {self.owner_id(): send_result.HandoffWait.RESUME})
            token = images.request_token(images.console_token(self.root), identity)
            retry = urlencode({"image": identity, "token": token, "action": "retry", "retry_key": key})
            for _ in range(2):
                status, _, payload = self.legacy_answer_post(retry)
                self.assertEqual(status, 200, payload)
                self.assertEqual(json.loads(payload),
                                 {"state": "done", "accepted": ["shot-owner", producer.name],
                                  "waits": [{"recipient": "shot-owner", "wait": "resume"},
                                            {"recipient": producer.name, "wait": "queued"}]})
            self.assertEqual(wire.call_count, 3)
            self.assertEqual(wire.call_args.args[0], f"staff:{producer.id}")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_sends_a_restored_draft_after_both_picture_records_disappear(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        keeper, _producer, item = self.list_item()
        record = images.register(self.shot, "Check", self.owner_id(), "Phase check", list_item=item.id)
        identity = record["id"]
        directory = images.images_root(self.root)
        browser = shared_chrome(self)
        url = f"http://127.0.0.1:{self.port}{images.PAGE_PATH}"
        browser.navigate(url)

        def run(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                     "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        words = "Keep the darker border."
        signed = run("""(() => {
 const field = document.querySelector('[data-images] textarea[name=feedback]');
 field.value = WORDS;
 field.dispatchEvent(new Event('input', {bubbles:true}));
 return field.form.dataset.ownerReference;
})()""".replace("WORDS", json.dumps(words)))
        assert isinstance(signed, str) and signed
        with self.assertRaises(FileNotFoundError):
            _ = image_store.read_answers(directory, identity)
        (directory / identity / image_store.RECORD).unlink()
        with self.assertRaises(FileNotFoundError):
            _ = the_list.change_backfill_referenced_numbers(())
        body = self.feedback_body(record, words)
        self.assertEqual(self.http("POST", images.PAGE_PATH, body + "&" + urlencode({"owner_reference": signed + "x"}))[0], 400)
        self.assertEqual(self.sent, [])
        browser.navigate(url)
        self.assertEqual(run("""(() => {
 const field = document.querySelector('[data-images] textarea');
 return [field.value, field.form.dataset.ownerReference];
})()"""), [words, signed])
        self.assertEqual(run("""(async () => {
 const field = document.querySelector('[data-images] textarea');
 const form = field.form;
 form.querySelector('button[value=feedback]').click();
 for (let step = 0; step < 100 && document.querySelector('[data-images] textarea'); step++) {
   await new Promise(resolve => setTimeout(resolve, 50));
 }
 return !document.querySelector('[data-images] textarea');
})()"""), True)
        (recipient, _, message), = self.sent
        assert self.owner is not None
        self.assertEqual(recipient, f"staff:{self.owner.id}")
        self.assertIn(f"Feedback on picture {identity}.", message)
        self.assertIn(words, message)
        self.assertEqual(list_records.load(keeper.id, item.id), item)
        saved = image_store.read_answers(directory, identity)
        self.assertEqual(saved.get("list_item"), item.id)
        self.assertEqual(saved.get("list_keeper"), keeper.id)
        self.assertIn(int(item.id[1:]), the_list.change_backfill_referenced_numbers(()))

    def test_feedback_from_a_card_without_a_reference_retries_to_the_mockups_unit(self) -> None:
        record = self.register()
        identity = record["id"]
        directory = images.images_root(self.root)
        shutil.rmtree(directory)
        words = "Keep the darker border."
        with patch.object(change_page, "send_message", side_effect=RuntimeError("Unit offline.")):
            status, _, payload = self.legacy_answer_post(self.feedback_body(record, words))
        self.assertEqual(status, 503, payload)
        (key, attempt), = image_store.read_answers(directory, identity)["attempts"].items()
        self.assertEqual(attempt["recipients"], [self.mockups_owner_id])
        self.assertIn(words, attempt.get("words", ""))
        view = self.http("GET", images.PAGE_PATH)[2]
        self.assertIn(b'data-image-answer-pending', view)
        token = images.request_token(images.console_token(self.root), identity)
        retry = urlencode({"image": identity, "token": token, "action": "retry", "retry_key": key})
        for _ in range(2):
            status, _, payload = self.legacy_answer_post(retry)
            self.assertEqual(status, 200, payload)
        (recipient, _, message), = self.sent
        self.assertEqual(recipient, f"staff:{self.mockups_owner_id}")
        self.assertIn(f"Feedback on picture {identity}.", message)
        self.assertIn(words, message)

    def test_signed_feedback_reaches_the_owner_when_the_picture_or_list_record_is_unavailable(self) -> None:
        keeper, _producer, item = self.list_item()
        directory = images.images_root(self.root)
        for damage in ("picture", "List"):
            with self.subTest(damage=damage):
                self.sent.clear()
                record = images.register(self.shot, damage, self.owner_id(), "Phase check", list_item=item.id)
                identity = record["id"]
                page = self.http("GET", images.PAGE_PATH)[2].decode()
                form = page.split(f'id="image-{identity}"', 1)[1]
                reference = re.search(r'data-owner-reference="([^"]+)"', form)
                assert reference is not None
                if damage == "picture":
                    _ = (directory / identity / image_store.RECORD).write_text("{", encoding="utf-8")
                else:
                    item_path = the_list.change_backfill_item_path(keeper.id, item.id)
                    item_path.unlink()
                words = "Keep the darker border."
                body = self.feedback_body(record, words) + "&" + urlencode({"owner_reference": html.unescape(reference[1])})
                if damage == "picture":
                    with patch.object(change_page, "send_message", side_effect=RuntimeError("Owner offline.")):
                        status, _, payload = self.legacy_answer_post(body)
                    self.assertEqual(status, 503, payload)
                    page = self.http("GET", images.PAGE_PATH)[2]
                    self.assertIn(f"Unreadable picture {identity}".encode(), page)
                    self.assertNotIn(f"Removed picture {identity}".encode(), page)
                    (key,) = image_store.read_answers(directory, identity)["attempts"]
                    body = urlencode({"image": identity, "action": "retry", "retry_key": key,
                                      "token": images.request_token(images.console_token(self.root), identity)})
                for _ in range(2):
                    status, _, payload = self.legacy_answer_post(body)
                    self.assertEqual(status, 200, payload)
                (recipient, _, message), = self.sent
                assert self.owner is not None
                self.assertEqual(recipient, f"staff:{self.owner.id}")
                self.assertIn(f"Feedback on picture {identity}.", message)
                self.assertIn(words, message)
                saved = image_store.read_answers(directory, identity)
                self.assertEqual((saved.get("list_item"), saved.get("list_keeper")), (item.id, keeper.id))
                if damage == "picture":
                    self.assertIn(f"Picture {identity} is unreadable.", message)
                    self.assertNotIn("was removed", message)
                    self.assertEqual(list_records.load(keeper.id, item.id), item)
                else:
                    self.assertFalse(the_list.change_backfill_item_path(keeper.id, item.id).exists())

    def test_queued_answer_is_accepted_during_its_repeat_window(self) -> None:
        from scripts.message import send

        recipient = self.owner_id()
        key = "mockups-queued-answer"
        stamp = datetime.now(UTC).isoformat()
        reply = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader(
            "skipped", send.key_window_skip_reason(key, recipient, stamp, 52560000), ""))
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(send, "read_key_states", side_effect=AssertionError("Unexpected receipt read.")),
              patch.object(unrouted_alert, "message_outcome", return_value=(reply, ""))):
            for paused in (False, True):
                with self.subTest(paused=paused):
                    if paused:
                        _ = staff.pause(recipient, "Test pause")
                    assert self.owner is not None
                    delivery = images.ImageAnswerDelivery("An ordinary queued answer.", routes={
                        recipient: images.ImageDeliveryAddress(f"staff:{self.owner.id}")})
                    self.assertEqual(delivery.send(recipient, images.SENDER, key),
                                     change_page.DeliveryConfirmed(already_accepted=True))

    def test_retry_accepts_a_handoff_without_reading_the_large_log(self) -> None:
        from scripts.message import send

        record = self.register()
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode({"image": identity, "token": token, "feedback": "Too dark.", "action": "feedback"})
        with patch.object(change_page, "send_message", return_value="pending"):
            self.assertEqual(self.legacy_answer_post(body)[0], 202)
            images.delete(self.root, identity)
            saved = image_store.read_answers(images.images_root(self.root), identity)
            retry_key = next(iter(saved["attempts"]))
            retry = urlencode({"image": identity, "token": token, "action": "retry", "retry_key": retry_key})
            key = retry_key.partition("/")[0]
            state = review_hold.message_state_directory()
            state.mkdir(parents=True, exist_ok=True)
        log = state / "log.jsonl"
        with log.open("wb") as stream:
            _ = stream.seek(512 * 1024 * 1024)
            _ = stream.write(b"invalid JSON\n")
        read = Path.open

        def forbid_log(path: Path, *args: object, **kwargs: object) -> object:
            self.assertNotEqual(path, log)
            return cast(Callable[..., object], read)(path, *args, **kwargs)

        stamp = datetime.now(UTC).isoformat()
        skip = send.key_window_skip_reason(key, self.owner_id(), stamp, 52560000)
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(send, "STATE", state),
              patch.object(Path, "open", new=forbid_log),
              patch.object(unrouted_alert, "message_outcome", return_value=(
                  send_result.send_outcome(0, f"SKIPPED: {skip}"), ""))):
            self.assertEqual(self.legacy_answer_post(retry)[0], 200)
        self.assertNotIn(b'value="retry"', self.http("GET", images.PAGE_PATH)[2])

    def test_staff_queue_receipt_confirms_a_mockups_handoff(self) -> None:
        from scripts.message import send

        for name in ("staff", "send", "machines"):
            _ = write_config_fixture(conf.path(name))
        member = fixture_member("test_producer", name="i1716-7dc8cd8f-4-producer")
        owner = staff.publish_owner(member, member.current_session, "claude", "natedev", started_at=datetime.now(UTC))
        state = review_hold.message_state_directory()

        def queue(options: send.Options, *_args: object, owner: staff.StaffOwner) -> send.Result:
            acceptance = options.acceptance
            assert isinstance(acceptance, send.StaffTransportAcceptance)
            acceptance.start()
            queued = send.Result("queued", "The session is offline.")
            logged = send.Message(owner.staff_id, images.SENDER, "", "", options.key, sent_header="")
            stamp = datetime.now(UTC)
            send.record_acceptance(logged, stamp)
            send.log(replace(logged, to=owner.native_address), queued, stamp)
            acceptance.save_proof("accepted")
            return queued

        def wire(recipient: str, sender: str, message: str, *options: str) -> tuple[send_result.ConfirmedSendOutcome, str]:
            parsed = send.parse(["--to", recipient, "--from", sender, "--text", message, *options])
            result = send.send_with_membership(parsed)
            return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader(result.outcome, result.detail, "")), ""

        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
              patch.object(unrouted_alert, "message_outcome", side_effect=wire),
              patch.object(send, "machine", return_value="natedev"), patch.object(send, "STATE", state),
              patch.object(send, "_send_with_review", side_effect=queue) as transport):
            for paused in (False, True):
                key = f"mockups-staff-queue-{paused}"
                delivery = images.ImageAnswerDelivery("Use a darker border.", routes={
                    owner.id: images.ImageDeliveryAddress(f"staff:{owner.id}", owned=True)})
                with self.subTest(paused=paused):
                    if paused:
                        _ = staff.pause(owner.id, "Test pause")
                    self.assertEqual(delivery.send(owner.id, images.SENDER, key), change_page.DeliveryConfirmed())
                    self.assertIs(delivery.waits[owner.id], send_result.HandoffWait.QUEUED)
                    self.assertTrue(staff.delivery_recorded(owner.id, key))
                    self.assertEqual(delivery.send(owner.id, images.SENDER, key),
                                     change_page.DeliveryConfirmed(already_accepted=True))
        self.assertEqual(transport.call_count, 2)

    def test_retry_recovers_a_sent_relay_without_sending_again(self) -> None:
        from scripts.message import send

        record = self.register()
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode({"image": identity, "token": token, "feedback": "Too dark.", "action": "feedback"})
        state = review_hold.message_state_directory()
        with (patch.object(change_page, "send_message", new=SEND_MESSAGE), patch.object(send, "STATE", state),
              patch.object(unrouted_alert, "message_outcome", return_value=(send_result.UnconfirmedSendOutcome(), "")) as wire):
            self.assertEqual(self.legacy_answer_post(body)[0], 202)
            images.delete(self.root, identity)
            saved = image_store.read_answers(images.images_root(self.root), identity)
            retry_key = next(iter(saved["attempts"]))
            retry = urlencode({"image": identity, "token": token, "action": "retry", "retry_key": retry_key})
            key = retry_key.partition("/")[0]
            stamp = datetime.now(UTC)
            logged = send.Message(self.owner_id(), images.SENDER, "", "", key, sent_header="")
            send.record_acceptance(logged, stamp)
            assert self.owner is not None
            send.log(replace(logged, to=f"staff:{self.owner.id}"), send.Result("sent", "relay socket"), stamp)
            skip = send.key_window_skip_reason(key, self.owner_id(), stamp.isoformat(), 52560000)
            wire.return_value = (send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("skipped", skip, "")), "")
            wire.reset_mock()
            self.assertEqual(self.legacy_answer_post(retry)[0], 200)
            wire.assert_called_once()
        self.assertNotIn(b'value="retry"', self.http("GET", images.PAGE_PATH)[2])

    def test_image_answer_refuses_a_failed_list_save(self) -> None:
        keeper, _, item = self.list_item()
        record = images.register(self.shot, "Check", self.owner_id(), "Phase check", list_item=item.id)
        token = images.request_token(images.console_token(self.root), record["id"])
        body = urlencode({"image": record["id"], "token": token, "feedback": "Too dark.", "action": "feedback"})
        wait_for_delivery = self.watch_deliveries(record["id"])
        failures: list[tuple[int, str]] = []
        report = serve.ReviewLinksHandler.browser_failure

        def capture(handler: serve.ReviewLinksHandler, status: int, reason: str, error: Exception) -> None:
            failures.append((status, reason))
            report(handler, status, reason, error)

        with (patch.object(serve.ReviewLinksHandler, "browser_failure", capture),
              patch.object(send_hold, "result_wait", return_value=0),
              patch.object(the_list, "save_image_answer", side_effect=OSError("disk unavailable"))):
            status, _, answer = self.http("POST", images.PAGE_PATH, body)
            self.assertEqual(status, 202, answer)
            self.assertEqual(self.sent, [])
        code, reason = failures[0]
        self.assertEqual(code, 503)
        self.assertIn(f"Could not save the answer on {item.id}", reason)
        self.assertNotIn("the owner did not get", reason)
        key = cast(dict[str, str], json.loads(answer))["hold"]
        assert self.holds is not None
        result = self.holds.result(key, wait=TEST_HANG_GUARD_SECS)
        assert isinstance(result, send_hold.HeldResponse), result
        self.assertEqual(result.status, 200, result.body)
        wait_for_delivery(record["id"])
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual(sum(isinstance(entry.what, str) and "Too dark." in entry.what for entry in saved.log), 1)
        self.assertEqual(len(self.sent), 2)

    def test_a_removed_legacy_picture_sends_owner_feedback_without_a_list_write(self) -> None:
        keeper, _producer, item = self.list_item()
        directory = images.images_root(self.root)
        for missing in (False, True):
            with self.subTest(folder_missing=missing):
                record = image_store.register_file(self.shot, directory, "Check", self.owner_id(),
                                                   "Phase check", list_item=item.id)
                folder = directory / record["id"]
                with self.assertRaises(FileNotFoundError):
                    _ = image_store.read_answers(directory, record["id"])
                if missing:
                    images.delete(self.root, record["id"])
                    shutil.rmtree(folder)
                else:
                    (folder / image_store.REMOVED).touch()
                self.sent.clear()
                words = "Keep the title.\nUse a darker border."
                identity = record["id"]
                token = images.request_token(images.console_token(self.root), identity)
                body = urlencode({"image": identity, "token": token, "feedback": words, "action": "feedback"})
                status, _, answer = self.legacy_answer_post(body)
                self.assertEqual(status, 200, answer)
                self.assertEqual(list_records.load(keeper.id, item.id), item)
                (recipient, _, message), = self.sent
                assert self.owner is not None
                self.assertEqual(recipient, f"staff:{self.owner.id}")
                self.assertIn(f"Feedback on picture {record['id']}.", message)
                self.assertIn(words, message)

    def test_held_linked_picture_answer_can_be_undone_or_released_once(self) -> None:
        keeper, _, item = self.list_item()
        record = images.register(self.shot, "Check", self.owner_id(), "Phase check", list_item=item.id)
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode({"image": identity, "token": token, "action": "feedback", "feedback": "Keep the title."})
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")

        def hold() -> str:
            status, _, answer = self.http("POST", images.PAGE_PATH, body, held=True)
            self.assertEqual(status, 202, answer)
            saved = cast(dict[str, str], json.loads(answer))
            self.assertEqual(list_records.load(keeper.id, item.id), item)
            self.assertEqual(self.sent, [])
            return f"{send_hold.HOLD_PATH}/{saved['hold']}"

        undone = hold()
        self.assertEqual(self.http("POST", undone + "/undo")[0], 200)
        self.assertEqual(self.http("GET", undone)[0], 404)
        wait_for_delivery = self.watch_deliveries(identity)
        released = hold()
        self.assertEqual(self.http("POST", released + "/send")[0], 200)
        status, _, answer = self.http("GET", released)
        self.assertEqual(status, 200, answer)
        self.assertNotIn(b"notice", answer)
        self.assertEqual(self.http("GET", released)[2], answer)
        wait_for_delivery(identity)
        saved = list_records.load(keeper.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.WORKING)
        self.assertEqual(sum(isinstance(entry.what, str) and "Keep the title." in entry.what
                             for entry in saved.log), 1)
        self.assertEqual(len(self.sent), 2)

    def test_reload_shows_the_saved_answer_and_retries_only_the_missing_recipient(self) -> None:
        keeper, producer, item = self.list_item()
        record = images.register(self.shot, "Check <the> rows", self.owner_id(), "Phase check",
                                 look_for=("Check <the> count.",), list_item=item.id)
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        words = "Keep <this> & the title.\nUse a darker border."
        body = urlencode({"image": identity, "token": token, "feedback": words, "action": "feedback"})
        calls: list[tuple[str, str]] = []
        online = False

        def send(_recipient: str, _sender: str, message: str, *, key: str,
                 recipient_key: str, **_options: bool) -> None:
            calls.append((recipient_key, key))
            self.assertIn(words, message)
            if recipient_key == self.owner_id():
                images.delete(self.root, identity)
            if recipient_key == producer.id and not online:
                raise RuntimeError("producer offline")

        with patch.object(change_page, "send_message", side_effect=send):
            self.assertEqual(self.legacy_answer_post(body)[0], 503)
            saved = list_records.load(keeper.id, item.id)
            key = calls[0][1]
            page = self.http("GET", images.PAGE_PATH)[2].decode()
            self.assertIn('<h2 class="image-title">Check &lt;the&gt; rows</h2>'
                          + '<ul class="image-look-for"><li>Check &lt;the&gt; count.</li></ul>', page)
            self.assertIn(images.ANSWER_PENDING, page)
            self.assertIn("Keep &lt;this&gt; &amp; the title.\nUse a darker border.", page)
            self.assertNotIn('value="retry"', page)

            directory = images.images_root(self.root)
            legacy = image_store.read_answers(directory, identity)
            del legacy["attempts"][key]["words"]
            _ = legacy.pop("heading")
            image_store.write_answers(directory, legacy)
            legacy_page = self.http("GET", images.PAGE_PATH)[2].decode()
            self.assertIn("Keep &lt;this&gt; &amp; the title.", legacy_page)
            self.assertIn(f'<h2 class="image-title">Removed picture {identity}</h2>', legacy_page)

            online = True
            retry = {"image": identity, "token": token, "action": "retry", "retry_key": key}
            before = calls.copy()
            _ = staff.rename(producer.id, "renamed-producer")
            self.recover_mockups_feedback()
            self.assertEqual(calls, before + [(producer.id, key)])
            self.assertEqual(self.legacy_answer_post(urlencode(retry))[0], 200)

        self.assertEqual(calls, [(self.owner_id(), key), (producer.id, key), (producer.id, key)])
        self.assertEqual(list_records.load(keeper.id, item.id), saved)
        self.assertNotIn(key, self.http("GET", images.PAGE_PATH)[2].decode())
        _ = staff.rename(producer.id, producer.name)

        interrupted = images.register(self.shot, "Check the interrupted answer", self.owner_id(),
                                      "Phase check", list_item=item.id)
        original_write = image_store.write_answers

        def fail_recipient_write(directory: Path, answers: image_store.ImageAnswers) -> None:
            if any(answer["recipients"] for answer in answers["attempts"].values()):
                raise OSError("The recipient write failed.")
            original_write(directory, answers)

        interrupted_token = images.request_token(images.console_token(self.root), interrupted["id"])
        interrupted_body = urlencode({"image": interrupted["id"], "token": interrupted_token,
                                      "action": "feedback", "feedback": words})
        with patch.object(image_store, "write_answers", side_effect=fail_recipient_write):
            self.assertEqual(self.legacy_answer_post(interrupted_body)[0], 503)
        intent = image_store.read_answers(images.images_root(self.root), interrupted["id"])
        interrupted_key, = intent["attempts"]
        self.assertEqual(intent["attempts"][interrupted_key]["recipients"], [])
        images.delete(self.root, interrupted["id"])
        _ = the_list.update(keeper.id, item.id, {"producer": keeper.id}, source="morty")

        _ = images.register(self.shot, "Another picture for the item", self.owner_id(), "Phase check", list_item=item.id)
        older = images.register(self.shot, "An older link", self.owner_id(), "Phase check", list_item=item.id)
        del older["list_keeper"]
        image_store.write_record(images.images_root(self.root) / older["id"], older)
        with patch.object(list_records, "load", wraps=list_records.load) as reads:
            page = self.http("GET", images.PAGE_PATH)[2].decode()
        reads.assert_called_once_with(keeper.id, item.id)
        self.assertIn(f'data-image-answer-pending="{interrupted["id"]}"', page)
        self.sent.clear()
        self.recover_mockups_feedback()
        names = {f"staff:{member.id}": member.name for member in staff.snapshot().rows}
        self.assertEqual([names[recipient] for recipient, _, _ in self.sent], ["shot-owner", producer.name])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_recovery_clears_only_the_matching_draft_after_reload(self) -> None:
        first, second, third = (self.register(title) for title in ("First shot", "Second shot", "Third shot"))
        words = "Keep café.\nUse the blue border. 🟦"
        round_id = images.feedback_round(set())
        picture_ids = [first["id"], second["id"], third["id"]]
        drafts: list[tuple[str, dict[str, str]]] = []
        with patch.object(change_page, "send_message", side_effect=RuntimeError("owner offline")):
            for record, draft_action, draft_words in (
                    (first, "feedback", words), (second, "approved", words), (third, "feedback", words + " Keep the title.")):
                identity = record["id"]
                token = images.request_token(images.console_token(self.root), identity)
                body = urlencode({"image": identity, "token": token, "action": "feedback",
                                  "feedback": words, "feedback_round": round_id})
                self.assertEqual(self.legacy_answer_post(body)[0], 503)
                images.delete(self.root, identity)
                drafts.append((identity, {"words": draft_words, "token": token, "round": round_id,
                                          "retryAction": draft_action, "retryRound": round_id}))
        seed = """<script>
if (!sessionStorage.getItem('probe-phase')) {
  sessionStorage.setItem('images.answer-drafts:' + location.pathname, JSON.stringify(DRAFTS));
}
</script>""".replace("DRAFTS", json.dumps(drafts))
        probe = r"""<script>
(async () => {
 const ids = IDS, words = WORDS, failures = [];
 const draft = id => document.getElementById('feedback-' + id);
 const check = (ok, text) => { if (!ok) failures.push(text); };
 const phase = sessionStorage.getItem('probe-phase');
 if (!phase) {
   check(ids.every((id, i) => draft(id)?.value === words[i]), 'Each draft starts with its saved words.');
   await fetch('/recover', {method:'POST', body:''});
   sessionStorage.setItem('probe-phase', JSON.stringify(failures));
   location.reload();
   return;
 }
 failures.push(...JSON.parse(phase));
 check(!draft(ids[0]), 'The confirmed draft stays clear after reload.');
 check(draft(ids[1])?.value === words[1], 'The other action keeps its draft.');
 check(draft(ids[2])?.value === words[2], 'The draft with different words survives reload.');
 await fetch('/results', {method:'POST', body:JSON.stringify(failures)});
})().catch(error => fetch('/results', {method:'POST', body:JSON.stringify([String(error)])}));
</script>""".replace("IDS", json.dumps(picture_ids)).replace("WORDS", json.dumps([draft["words"] for _, draft in drafts]))
        results: list[list[str]] = []
        complete = threading.Event()
        fixture = self

        class Probe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/complete":
                    _ = complete.wait(TEST_HANG_GUARD_SECS)
                    self.send_payload(204, "", b"")
                elif self.path == "/":
                    self.send_payload(200, "text/html", f'<iframe src="{images.PAGE_PATH}"></iframe>'
                                      .encode() + b'<img hidden src="/complete">')
                elif self.path == images.PAGE_PATH:
                    _, kind, page = fixture.http("GET", self.path)
                    page = page.replace(b"<head>", b"<head>" + seed.encode(), 1)
                    self.send_payload(200, kind, page.replace(b"</body>", probe.encode() + b"</body>"))
                else:
                    self.send_error(404)

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                if self.path == "/results":
                    results.append(cast(list[str], json.loads(body)))
                    self.send_payload(204, "", b"")
                    complete.set()
                elif self.path == "/recover":
                    fixture.recover_mockups_feedback()
                    self.send_payload(204, "", b"")
                else:
                    self.send_error(404)

            def send_payload(self, status: int, kind: str, payload: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.end_headers()
                _ = self.wfile.write(payload)

        self.run_firefox(Probe, complete, release=complete.set)
        self.assertEqual(results, [[]])
        self.assertEqual(len(self.sent), len(drafts))

    def test_retry_recovers_an_answer_after_an_interrupted_legacy_delete(self) -> None:
        record = self.register()
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode({"image": identity, "token": token, "action": "feedback", "feedback": "Keep the title."})
        with patch.object(change_page, "send_message", side_effect=RuntimeError("owner offline")):
            self.assertEqual(self.legacy_answer_post(body)[0], 503)

        directory = images.images_root(self.root)
        (directory / identity / image_store.RECORD).unlink()
        self.assertTrue((directory / identity).is_dir())
        key, = image_store.read_answers(directory, identity)["attempts"]
        page = self.http("GET", images.PAGE_PATH)[2].decode()
        self.assertIn(f"Removed picture {identity}", page)
        self.assertIn(f'data-image-answer-pending="{identity}"', page)
        self.assertIn("Keep the title.", page)
        retry = urlencode({"image": identity, "token": token, "action": "retry", "retry_key": key})
        self.assertEqual(self.legacy_answer_post(retry)[0], 200)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn(key, self.http("GET", images.PAGE_PATH)[2].decode())

    def test_sweep_keeps_old_images(self) -> None:
        record = self.register()
        folder = self.root / image_store.IMAGES_FOLDER
        os.utime(folder, (0, 0))
        _ = serve.sweep_snapshots(self.root, datetime.now(UTC).timestamp())
        self.assertTrue((folder / record["id"] / "image.png").is_file())


if __name__ == "__main__":
    _ = unittest.main()
