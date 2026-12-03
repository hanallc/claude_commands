"""Test image registration, the Mockups page, deletes and feedback in private folders."""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Iterator
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from typing import ClassVar, Literal, cast, override
from unittest.mock import call, patch
from urllib.parse import parse_qs, urlencode

from scripts.console_text.test_support import accepting_console_text
from scripts.review_links.browser_test_support import Chrome, assert_status_states, firefox_probe_results, firefox_until_complete, newer_script_reload_results
from scripts.review_links.test_staff_names import without_role_colors
from scripts.lib import atomic_file, conf, file_lock, machines, process_start
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.user_zone import shown_time
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import review_hold, send, send_result
from scripts.notify import review
from scripts.production import delivery_state, staff, the_list, unrouted_alert
from scripts.review_links.test_page_question import FakeQuestionTransport, question_outcome
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import change_page, console, image_store, images, list_page, page_frame, serve
from scripts.review_links import question_record, send_hold
from scripts.review_links.server_test_support import started_review_server

SEND_MESSAGE = change_page.send_message
PNG = bytes.fromhex('89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c63606060f80f00010401005fe5c34b0000000049454e44ae426082')


class ImagesFixture(unittest.TestCase):
    temporary: Path = Path()
    root: Path = Path()
    shot: Path = Path()
    owner: staff.StaffRow | None = None
    sent: list[tuple[str, str, str]] = []
    status: change_page.DeliveryStatus = change_page.DeliveryStatus(Path())

    @override
    def setUp(self) -> None:
        self.temporary = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="images-test-")))
        configuration = self.temporary / "config"
        configuration.mkdir()
        _ = write_config_fixture(configuration / "change_review.conf")
        _ = write_config_fixture(configuration / "machines.conf")
        _ = write_config_fixture(configuration / "console.conf",
            "page.images.url=python:scripts.review_links.images:page_url\n"
            + "page.images.items=python:scripts.review_links.images:waiting_images\n")
        settings = configuration / "review_links.conf"
        _ = write_config_fixture(
            settings, "delivery_pause_seconds=0\ndelivery_tries=3\nserver_port=8765\nmax_chars.image_title=80\n")
        self.root = self.temporary / "snapshots"
        self.status = change_page.DeliveryStatus(self.root)
        # A private showrunner state root keeps server startup recovery off the live List.
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(configuration), "REVIEW_LINKS_ROOT": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1",
            "SHOWRUNNER_STATE_DIR": str(self.temporary / "showrunner-state"),
            "XDG_STATE_HOME": str(self.temporary / "xdg-state"),
            "STAFF_FILE": str(self.temporary / "staff.json"), "USER_ZONE": "America/New_York"})))
        runner = fixture_member("showrunner", name="shot-runner")
        self.owner = fixture_member("unit", name="shot-owner", parent=runner.id)
        self.shot = self.temporary / "before.png"
        _ = self.shot.write_bytes(PNG)
        self.sent = []
        self.enterContext(accepting_console_text())
        _ = self.enterContext(patch.object(change_page, "send_message", side_effect=self.capture))
        _ = self.enterContext(patch.object(change_page, "send_question", side_effect=self.capture_question))

    def submit(self, body: str) -> None:
        delivery = images.submit(self.root, body, self.status)
        if not isinstance(delivery, images.ImageAnswerSent):
            change_page.deliver(delivery, self.status)

    def capture(self, recipient: str, sender: str, message: str, **_delivery: str) -> None:
        self.sent.append((recipient, sender, message))

    def capture_question(self, recipient: staff.StaffId, message: str, _message_id: str
                         ) -> tuple[send_result.ConfirmedSendOutcome, str]:
        owner = staff.snapshot().by_id(recipient)
        assert owner is not None
        self.capture(f"session:{owner.current_session}", change_page.SENDER, message)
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

    def list_item(self) -> tuple[staff.StaffRow, staff.StaffRow, the_list.ListItem]:
        keeper = self.configure_list()
        producer = fixture_member("producer", name="shot-producer")
        item = the_list.add(keeper.id, "Check the picture", owner=keeper.id, source="nate",
                            changes={"producer": producer.id, "state": the_list.ItemState.WORKING,
                                     "marks": frozenset({the_list.ItemMark.NEEDS_ME}),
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
                self.assertTrue(firefox_until_complete(f"http://127.0.0.1:{server.server_port}/", complete,
                                                       window_size=(1200, 900), timeout=timeout),
                                "Firefox did not post the probe result.")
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
        _ = output.write_text("$ verify\nAll <checks> passed & ready\n")

        def chrome(arguments: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            page = Path(arguments[-1].removeprefix("file://"))
            self.assertIn("All &lt;checks&gt; passed &amp; ready", page.read_text())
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

    def test_staff_image_owners_have_role_colors_and_unknown_owners_stay_plain(self) -> None:
        _ = (self.temporary / "config/statusline.conf").write_text("role.unit-director=#ffaf02\n")
        record = self.register()
        body = images.render(self.status).decode()
        self.assertRegex(body, r'data-color-text="role.unit-director"[^>]*>shot-owner</span>')
        self.assertRegex(body, r'\(<span[^>]*data-color-text="role.unit-director" style="color:#ffaf02">unit</span>\)</dd>')
        unknown = record.copy()
        unknown["owner"] = "missing-owner"
        self.assertIn('Unknown session: missing-owner</dd>', images.card(unknown, "private", staff.snapshot(), 2))

    def test_register_copies_the_image_into_a_folder_that_the_record_owns(self) -> None:
        record = self.register()
        folder = self.root / image_store.IMAGES_FOLDER / record["id"]
        self.assertEqual(sorted(path.name for path in folder.iterdir()), [image_store.RECORD, "image.png"])
        self.assertEqual((folder / "image.png").read_bytes(), PNG)
        self.assertEqual(image_store.read_record(folder), record)
        self.assertEqual(record["subject"], "Phase console-images")
        self.shot.unlink()
        self.assertEqual(images.records(self.root), [record])
        images.delete(self.root, record["id"])
        self.assertFalse(folder.exists())
        self.assertEqual(images.records(self.root), [])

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

    def test_caption_reader_gets_each_image_layout(self) -> None:
        caption = "Here is the result."
        after = self.temporary / "after.png"
        _ = after.write_bytes(PNG)
        failures = (review.RuleFailure("console-standard-11", caption),
                    review.RuleFailure("console-standard-12", caption))
        key = review.QuestionKey("image caption", caption)
        with patch.object(review, "review_question", return_value=review.QuestionAccepted(caption)) as reader:
            _ = self.register(caption)
            reader.assert_called_once_with(key, caption, console_kind="image caption", caption_layout="single picture")
            reader.reset_mock()
            _ = images.register(after, caption, self.owner_id(), "Change sdlc/C9", before=self.shot)
            reader.assert_called_once_with(key, caption, console_kind="image caption", caption_layout="before and after pair")

        before = images.records(self.root)
        command = ["register", "--image", str(self.shot), "--two-halves", "--owner", self.owner_id(),
                   "--change", "sdlc/C9", "--title", caption]
        errors = StringIO()
        with (patch.object(review, "review_question",
                           return_value=review.QuestionReviewFailed(caption, (), failures)) as reader,
              redirect_stderr(errors)):
            self.assertEqual(images.main(command), 1)
        self.assertRegex(errors.getvalue(), "console-standard-11: .*console-standard-12:")
        reader.assert_called_once_with(key, caption, console_kind="image caption", caption_layout="picture with two halves")
        self.assertEqual(images.records(self.root), before)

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
        self.assertIn("document.getElementById('image-' + start.get('image'))", source)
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
        self.assertIn("saveTimeoutWords(error) || 'Not sent: '", source)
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
        image_store.write_record(images.images_root(self.root) / older["id"], older)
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
 check(restored.querySelector('[data-image-status]').textContent === 'Not sent: The owner is unavailable.',
       'failed feedback keeps its status');
 const fetchPage = window.fetch.bind(window);
 let failedRefresh = false, holdNextRefresh = false, oldRefreshReady = false, oldRefreshReleased = false;
 let releaseOldRefresh;
 const holdOldRefresh = new Promise(resolve => {releaseOldRefresh = resolve;});
 window.fetch = async (path, options) => {
  const isRefresh = new URL(path, location.href).pathname === location.pathname && options?.cache === 'no-store';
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
  form.requestSubmit(form.querySelector('button[value="feedback"]'));
 };
 submitFeedback('Retry after refresh fails.');
 for (let step = 0; step < 100 && !failedRefresh; step++) await wait(20);
 check(failedRefresh, 'the refresh after refused feedback fails');
 check(restored.elements.feedback.value === 'Retry after refresh fails.', 'both failures keep the draft');
 check(restored.querySelector('[data-image-status]').textContent === 'Not sent: The owner is unavailable.',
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
 let fade;
 for (let step = 0; step < 100 && !fade; step++) {
  fade = departingCard.getAnimations()[0];
  if (!fade) await wait(5);
 }
 if (!fade) throw new Error('The card must fade after the server confirms feedback.');
 fade.pause();
 fade.currentTime = fade.effect.getTiming().duration / 2;
 check([...departingForm.querySelectorAll('button')].every(button => button.disabled),
       'The card disables all form buttons during the fade.');
 feedbackButton.click();
 departingForm.requestSubmit(feedbackButton);
 fade.finish();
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
                if self.path.split("?", 1)[0] != images.PAGE_PATH:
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
                if probe_complete.is_set():
                    # The shared Firefox closes the tab after the checks; the page then sends its held feedback.
                    self.send_response(204)
                    self.end_headers()
                    return
                fields = parse_qs(payload, keep_blank_values=True)
                posts.append(fields)
                words = fields["feedback"][0]
                refused = words in ("Please retry.", "Retry after refresh fails.", "Keep until next feedback.")
                if words == "Routine feedback.":
                    fixture.submit(payload)
                self.send_response(503 if refused else 200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                receipt = {"reason": "The owner is unavailable."} if refused else {"state": "done"}
                _ = self.wfile.write(json.dumps(receipt).encode())

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        self.run_firefox(BrowserProbe, probe_complete, release=probe_complete.set)
        self.assertEqual(results, [[]], "The browser must complete every check without a failure.")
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
  if (String(path).startsWith('/send-hold/'))
   return Response.json({reason: 'The image send failed.'}, {status: 503});
  if (options.method !== 'POST') return new Promise(() => {});
  posts.push(new URLSearchParams(options.body));
  return Response.json({hold: 'a'.repeat(24), seconds: 30}, {status: 202, headers: {'X-Send-Hold': 'held'}});
 };
 try {
  const card = document.querySelector('[data-images] article'), form = card.querySelector('form');
  const status = form.querySelector('[data-image-status]');
  const group = () => document.querySelector('[data-image-groups] a[href="#' + card.id + '"]');
  form.elements.feedback.value = 'Too dark.';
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
   check(text.textContent === 'Sent to ' + delivered + '.' && button.textContent === 'Undo',
         'The toast names the receivers and offers Undo.');
   check(text.textContent === 'Sent to ' + receiver + '.', 'The image button and toast name the same receiver.');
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
  await until(() => status.textContent === 'Not sent: The image send failed.', 'The card did not show the failure.');
  check(card.getClientRects().length && group() && form.elements.feedback.value === 'Too dark.',
        'A failed send restores the card, its group and its words.');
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
        names = {f"session:{member.current_session}": member.name for member in members.rows}
        receivers = [names[recipient] for recipient, _, message in self.sent if "Too dark." in message]
        self.assertIn(producer.name, receivers)
        self.assertEqual(approval["receiver"], " and ".join(receivers))
        self.assertEqual(approval["toast"], f"Sent to {approval['receiver']}.")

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
  if(options.method==='POST'){
   posts++;
   request=options.headers.get('X-Undo-Request');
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
  card().querySelector('textarea').value='Keep these words.';
  approval().click();
  await staleRead.promise;
  await frames();
  if(card()?.getClientRects().length || approval()?.disabled===false)
   failures.push('A snapshot made before approval admission shows or enables the card.');
  approval()?.click();
  if(posts!==1) failures.push('The old snapshot allows a second approval.');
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
 let reads=0,posts=0,request='';
 window.fetch=async(path,options={})=>{
  if(String(path).startsWith('/send-hold/')){
   const {signal}=options;
   signal.throwIfAborted();
   return new Promise((_,reject)=>signal.addEventListener('abort',()=>reject(signal.reason),{once:true}));
  }
  if(options.method==='POST'){
   posts++;
   request=options.headers.get('X-Undo-Request');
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
  check(posts===1,'The old button cannot start a second send.');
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

    def test_card_shows_the_title_look_for_details_image_and_actions(self) -> None:
        record = self.register("Look at <the> cards", look_for=("Check <the> count.", "Look for a gap."))
        record["registered_at"] = "2026-11-15T03:09:00+00:00"
        image_store.write_record(self.root / image_store.IMAGES_FOLDER / record["id"], record)
        card = images.card(record, "token", staff.snapshot(), 3)
        path = f"/images/{record['id']}/image.png"
        token = images.request_token("token", record["id"])
        self.assertEqual(without_role_colors(card), (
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
            + f'<textarea id="feedback-{record['id']}" name="feedback" rows="3" autocomplete="off" data-paste-image></textarea>'
            + '<div class="review-actions"><div class="review-action-group"><span>Closes the item</span><div>'
            + '<button data-send-receiver="shot-owner" aria-label="Approved, shot-owner"'
            + ' type="submit" name="action" value="approved">Approved</button>'
            + '<button data-send-receiver="shot-owner" aria-label="Send Feedback, shot-owner"'
            + ' type="submit" name="action" value="feedback">Send Feedback</button>'
            + '</div></div><div class="review-action-group"><span>The item returns to you</span><div>'
            + '<button data-send-receiver="shot-owner" aria-label="Ask question, shot-owner"'
            + ' type="submit" name="action" value="question">Ask question</button></div></div></div>'
            + '<span role="status" data-image-status hidden></span></form></article>'))
        with patch.dict(os.environ, {"USER_ZONE": "Europe/Berlin"}):
            self.assertIn(">Nov 15, 2026, 04:09<", images.card(record, "token", staff.snapshot(), 3))

    def test_delete_removes_the_image_at_once_and_sends_no_message(self) -> None:
        record = self.register()
        kept = self.register("Kept shot")
        body = urlencode({"image": record["id"],
                          "token": images.request_token(images.console_token(self.root), record["id"])})
        self.submit(body)
        self.assertFalse((self.root / image_store.IMAGES_FOLDER / record["id"]).exists())
        self.assertEqual(images.records(self.root), [kept])
        self.assertEqual(self.sent, [])
        with self.assertRaisesRegex(question_record.AnswerRefused, f"no image {record['id']}"):
            self.submit(body)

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
        other = self.register("Other cards")
        newer = self.register("Cards")
        self.sent.clear()
        self.assertEqual(images.replace_older_copies(self.root, newer), (older["id"],))
        self.assertEqual({record["id"] for record in images.records(self.root)},
                         {asked["id"], answering["id"], other["id"], newer["id"]})
        self.assertEqual(image_store.read_answers(directory, older["id"]).get("replaced_by"), newer["id"])
        token = images.request_token(images.console_token(self.root), older["id"])
        body = urlencode({"image": older["id"], "token": token, "action": "feedback", "feedback": "Too dark."})
        with self.assertRaisesRegex(question_record.AnswerRefused, f"replaced by a newer copy, {newer['id']}"):
            self.submit(body)
        self.assertEqual(self.sent, [])
        self.assertEqual(images.replace_older_copies(self.root, newer), ())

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

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_browser_shows_the_title_at_the_limit_in_dark_mode(self) -> None:
        title = "W" * 80
        _ = self.register(title, look_for=("Check the spacing above each button.",))
        _ = self.add_legacy_caption()
        probe = b'''<script>
(async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 const painted=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 try{
  document.documentElement.dataset.theme='dark';
  frameElement.style.width='1382px';
  await painted();
  const points=document.querySelector('.image-look-for');
  const title=points.closest('article').querySelector('.image-title');
  const legacy=[...document.querySelectorAll('.image-title')].find(heading=>heading!==title);
  const style=getComputedStyle(title);
  check(innerWidth===1382 && title.textContent==='W'.repeat(80),'The full title shows at 1382 px.');
  check(style.fontWeight==='400' && getComputedStyle(legacy).fontWeight==='400' && style.fontSize==='17px',
        'Both titles use normal weight and the List font size.');
  check(style.color==='rgb(240, 239, 236)' && getComputedStyle(points).color==='rgb(195, 194, 183)',
        'The dark theme uses secondary text for the bullet list.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        page = images.render(self.status)
        self.assertEqual(firefox_probe_results(page.replace(b'</body>', probe + b'</body>')), [[]])

    def feedback_body(self, record: image_store.ImageRecord, feedback: str, action: str = "feedback") -> str:
        token = images.request_token(images.console_token(self.root), record["id"])
        return urlencode({"image": record["id"], "token": token, "feedback": feedback, "action": action})

    def test_only_feedback_requests_a_new_picture(self) -> None:
        for action, first, feedback, lines in (
                ("approved", "your image is approved.", "", ()),
                ("approved", "your image is approved.", "  The counts are right. ", ("Feedback: The counts are right.",)),
                ("feedback", "your image is not approved. The feedback follows.", "  The counts are wrong. ",
                 ("Feedback: The counts are wrong.",))):
            with self.subTest(action=action, feedback=feedback):
                self.sent.clear()
                request = ("Show the user a new picture unless the feedback asks you to skip it.",) if action == "feedback" else ()
                record = self.register("After: the panel.")
                self.submit(self.feedback_body(record, feedback, action))
                self.assertEqual([message for _, _, message in self.sent], ["\n".join((
                    f"From the user (via the Mockups page): {first}", *lines,
                    f"Image: http://127.0.0.1:8765/images/{record['id']}/image.png",
                    "Title: After: the panel.", "For: Phase console-images", *request,
                    "After you act on it, delete the image: "
                    + f"~/.claude/scripts/lib/py ~/.claude/scripts/review_links/images.py delete --id {record['id']}"))])
                self.assertIn("feedback_at", image_store.read_record(self.root / image_store.IMAGES_FOLDER / record["id"]))
                self.assertNotIn(record["id"], images.render(self.status).decode())

    def test_linked_answers_save_before_delivery_and_survive_owner_delete(self) -> None:
        morty = self.configure_list()
        producer = fixture_member("producer", name="shot-producer")
        owner = self.owner
        assert owner is not None
        for action, subject in (("approved", "--phase"), ("feedback", "--change")):
            with self.subTest(action=action):
                item = the_list.add(morty.id, "Check the picture", owner=morty.id, source="nate",
                                    changes={"producer": producer.id, "state": the_list.ItemState.DELIVERED})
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
                    saved = the_list.load(morty.id, item.id)
                    self.assertIs(saved.state, the_list.ItemState.DELIVERED if action == "approved"
                                  else the_list.ItemState.WORKING)
                    self.assertTrue(any(isinstance(entry.what, str) and words in entry.what for entry in saved.log))
                    self.assertIn(words, message)
                    self.assertIn(f"List item: {item.id}", message)
                    self.assertIn("Title: Check the rows\nLook for:\n- Keep the second row.", message)
                    if recipient_key == producer.id and not producer_online:
                        raise RuntimeError("producer offline")
                    if (recipient_key, key) in received:
                        return "skipped"
                    received.append((recipient_key, key))
                    if action == "approved" and recipient == f"session:{owner.current_session}":
                        images.delete(self.root, record["id"])
                    return None

                body = self.feedback_body(record, words, action)
                with patch.object(change_page, "send_message", side_effect=receive):
                    if action == "feedback":
                        with self.assertRaisesRegex(images.AnswerNotSent, "producer offline"):
                            self.submit(body)
                        saved = the_list.load(morty.id, item.id)
                        producer_online = True
                        self.submit(body)
                        self.assertEqual(the_list.load(morty.id, item.id), saved)
                        images.delete(self.root, record["id"])
                    else:
                        self.submit(body)
                self.assertEqual([target for target, _ in received], [owner.id, producer.id])
                self.assertEqual(len({key for _, key in received}), 1)
                self.assertEqual(images.records(self.root), [])
                saved = the_list.load(morty.id, item.id)
                self.assertTrue(any(isinstance(entry.what, str) and words in entry.what for entry in saved.log))

    def test_registration_saves_the_legacy_list_keeper(self) -> None:
        keeper, producer, item = self.list_item()
        legacy = staff.StaffId("legacy-list")
        the_list.folder(legacy).parent.mkdir()
        _ = the_list.folder(keeper.id).rename(the_list.folder(legacy))
        record = images.register(self.shot, "Check", self.owner_id(), "Phase check", list_item=item.id)
        self.assertEqual(record.get("list_keeper"), legacy)
        self.submit(self.feedback_body(record, "Check the width."))
        self.assertIs(the_list.load(legacy, item.id).state, the_list.ItemState.WORKING)
        self.assertEqual(self.sent[-1][0], f"session:{producer.current_session}")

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
        self.assertEqual([recipient for recipient, _ in calls], [self.owner_id(), *([producer.id] * 4)])
        self.assertEqual(len({key for _, key in calls}), 1)
        saved = the_list.load(keeper.id, item.id)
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
            with self.assertRaisesRegex(question_record.AnswerRefused, "The List producer changed"):
                self.submit(body)
            self.assertEqual(calls, [])
            self.assertEqual(the_list.load(keeper.id, item.id), moved)
            with self.assertRaises(FileNotFoundError):
                _ = image_store.read_answers(images.images_root(self.root), record["id"])

            _ = the_list.update(keeper.id, item.id, {"producer": producer.id}, source="morty")
            with self.assertRaisesRegex(images.AnswerNotSent, "has not confirmed"):
                self.submit(body)
            self.assertIn(record["id"], images.render(self.status).decode())
            before_retry = calls.copy()
            saved = the_list.load(keeper.id, item.id)
            with self.assertRaisesRegex(question_record.AnswerRefused, "The receivers changed"):
                self.submit(body)
            self.assertEqual(calls, before_retry)
            self.assertEqual(the_list.load(keeper.id, item.id), saved)
            _ = the_list.update(keeper.id, item.id, {"producer": keeper.id}, source="morty")
            refreshed = images.render(self.status).decode()
            self.assertRegex(refreshed, rf'<template data-image-answer-route="{re.escape(shown[1])}"'
                             + rf' data-send-receiver="{re.escape(producer.name)}"'
                             + rf' data-answer-action="feedback"[^>]+data-answer-words="{re.escape(words)}"')
            fields = parse_qs(body)
            fields["recipients"] = [json.dumps([producer.id])]
            online = True
            self.submit(urlencode(fields, doseq=True))
        self.assertEqual([recipient for recipient, _ in calls], [self.owner_id(), *([producer.id] * 4)])
        self.assertEqual(len({key for _, key in calls}), 1)
        self.assertNotIn(record["id"], images.render(self.status).decode())

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_browser_keeps_the_failed_draft_for_an_unavailable_picture(self) -> None:
        _, producer, item = self.list_item()
        for refusal in ("replaced", "List save"):
            with self.subTest(refusal=refusal):
                record = images.register(self.shot, refusal, self.owner_id(), "Phase check", list_item=item.id)
                page = images.render(self.status)
                identity = record["id"]
                token = images.request_token(images.console_token(self.root), identity)
                body = urlencode({"image": identity, "token": token, "action": "feedback",
                                  "feedback": "Keep the width.\nUse a darker border.",
                                  "producer": producer.id})
                if refusal == "replaced":
                    replacement = images.register(self.shot, refusal, self.owner_id(), "Phase check", list_item=item.id)
                    if (images.images_root(self.root) / identity).exists():
                        _ = images.replace_older_copies(self.root, replacement)
                    with self.assertRaisesRegex(question_record.AnswerRefused, "was replaced by a newer copy") as error:
                        self.submit(body)
                    status = 400
                else:
                    images.delete(self.root, identity)
                    with (patch.object(the_list, "save_image_answer", side_effect=OSError("The List is unavailable.")),
                          self.assertRaisesRegex(images.AnswerNotSent, "Could not save the answer on") as error):
                        self.submit(body)
                    self.assertEqual(image_store.read_answers(images.images_root(self.root), identity)["attempts"], {})
                    status = 503
                self.check_unavailable_draft(page, identity, status, str(error.exception))

    def check_unavailable_draft(self, page: bytes, identity: str, status: int, reason: str) -> None:
        fresh = json.dumps(images.render(self.status).decode()).replace("<", r"\u003c")
        setup = r"""<script>
const realFetch = window.fetch.bind(window), posts = [];
let release;
window.fetch = async (url, options) => {
  if (String(url).split('?')[0] === location.pathname) {
    if (options.method === 'POST') {
      posts.push(options.body.toString());
      if (posts.length === 1) {
        await new Promise(resolve => { release = resolve; });
        return new Response(JSON.stringify({reason:REASON}), {status:STATUS});
      }
      throw Error('The browser sent another answer for the removed picture.');
    }
    return new Response(FRESH);
  }
  return realFetch(url, options);
};
</script>""".replace("FRESH", fresh).replace("REASON", json.dumps(reason)).replace("STATUS", str(status))
        probe = r"""<script>
(async () => {
 const failures = [], check = (result, text) => { if (!result) failures.push(text); };
 const form = () => document.getElementById('feedback-'+IMAGE)?.form;
 const notice = () => document.querySelector('[data-image-draft-notice="'+IMAGE+'"]');
 const stored = () => JSON.parse(sessionStorage.getItem('images.answer-drafts:' + location.pathname) || '[]');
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
   form().querySelector('[value=feedback]').click();
   await until('The first send starts.', () => release);
   check(!!form()?.getClientRects().length, 'The card stays visible until the send is confirmed.');
   const original = find('[data-images]');
   release();
   await until('The refresh reads the removal.', () => find('[data-images]') !== original);
   check(!form(), 'The unavailable picture has no editor.');
   check(notice()?.querySelector('textarea').value === words, 'The notice keeps the draft words.');
   check(notice()?.querySelector('[role=status]').textContent.includes('Not sent: ' + REASON), 'The notice keeps the failure.');
   check(stored().some(([id, draft]) => id === IMAGE && draft.words === words), 'The draft stays in storage.');
   check(posts.length === 1, 'The browser sends the answer once.');
   notice()?.querySelector('button').click();
   check(!notice() && !stored().some(([id]) => id === IMAGE), 'Discard clears only this draft.');
   check(posts.length === 1, 'Discard does not send the draft.');
 } catch(error) { failures.push(String(error)); }
 await realFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();</script>""".replace("IMAGE", json.dumps(identity)).replace("REASON", json.dumps(reason))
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
 const path = '/srv/attachments/pasted/aaaaaaaaaaaaaaaaaaaa.png';
 const firstPayload = 'Keep the title.\nImage: ' + path + '\nUse a darker border.';
 const failures = [], check = (ok, text) => { if (!ok) failures.push(text); };
 const realFetch = window.fetch.bind(window);
 const fresh = FRESH;
 const update = () => document.dispatchEvent(new Event('visibilitychange'));
 const version = document.querySelector('[data-page-status]').dataset.scriptVersion;
 window.fetch = async (url, options) => {
   if (url !== location.pathname) return realFetch(url, options);
   if (options?.method === 'POST') {
     sessionStorage.setItem('probe-feedback', new URLSearchParams(options.body).get('feedback'));
     return new Response('{"state":"done"}');
   }
   return new Response(phase === 'sending' ? fresh : fresh.replace(
     'data-script-version="' + version + '"', 'data-script-version="new-script"'));
 };
 if (!phase) {
   first.value = firstPayload;
   second.value = secondWords;
   first.closest('article').hidden = true;
   second.closest('article').hidden = true;
   sessionStorage.setItem('probe-phase', 'sending');
   update();
   return;
 }
 if (phase === 'sending') {
   check(first.value === firstWords, 'The first draft survives the script reload.');
   check(second?.value === secondWords, 'The second live draft survives the script reload.');
   check(first.nextElementSibling.querySelector('a[data-image-zoom] img'), 'The restored draft shows its image.');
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
 check(sessionStorage.getItem('probe-feedback') === firstPayload, 'The owner receives the original image line.');
 check(second?.value === secondWords, 'The second draft remains after the send.');
 await realFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();</script>""".replace("FIRST", first["id"]).replace("SECOND", second["id"]).replace("FRESH", fresh)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_picture_guard_blocks_two_saved_retries_and_keeps_each_error(self) -> None:
        removed, other = self.register("Removed shot"), self.register("Other shot")
        identity = removed["id"]
        images.delete(self.root, identity)
        with patch.object(change_page, "send_message", side_effect=RuntimeError("owner offline")):
            for words in ("Keep the title.", "Keep the caption."):
                with self.assertRaises(images.AnswerNotSent):
                    self.submit(self.feedback_body(removed, words))
        page = images.render(self.status).decode()
        fresh = json.dumps(page).replace("<", r"\u003c")
        probe = r"""<script>
(async () => {
 const failures = [], check = (ok, message) => { if (!ok) failures.push(message); };
 const realFetch = fetch.bind(window), posts = [];
 const retries = () => [...document.querySelectorAll('[data-removed-image="REMOVED"] button[value=retry]')];
 const retry = words => retries().find(button => button.closest('[data-saved-image-answer]').textContent.includes(words));
 const status = button => button.form.querySelector('[data-image-status]').textContent;
 const submit = button => button.form.dispatchEvent(new SubmitEvent('submit', {
   bubbles:true, cancelable:true, submitter:button
 }));
 const until = async (message, ready) => {
   for (let step = 0; step < 65; step++) {
     if (ready()) return;
     await new Promise(resolve => setTimeout(resolve, 30));
   }
   throw new Error(message);
 };
 const list = () => document.querySelector('[data-images]');
 window.fetch = (url, options) => {
   if (url !== location.pathname) return realFetch(url, options);
   if (options?.method !== 'POST') return Promise.resolve(new Response(FRESH));
   return new Promise(resolve => posts.push({body: options.body, resolve}));
 };
 const refuse = (post, reason) => post.resolve(new Response(JSON.stringify({reason}), {status:503}));
 const title = 'Keep the title.', caption = 'Keep the caption.';
 const other = () => document.getElementById('feedback-OTHER');
 try {
   submit(retry(title));
   check(retries().every(button => button.disabled), 'Retry disables every submit for its picture.');
   submit(retry(caption));
   check(posts.length === 1, 'Retry blocks a second submit in code.');
   check(!other().form.querySelector('button[value=question]').disabled, 'Another picture can still submit.');
   other().value = 'Which check passed?';
   submit(other().form.querySelector('button[value=question]'));
   check(posts.some(post => post.body.get('image') === 'OTHER'), 'Another picture starts a request.');
   const before = list();
   refuse(posts[0], 'Title retry failed.');
   refuse(posts[1], 'Question failed.');
   await until('The other request refreshes the list.', () => before !== list());
   check(status(retry(title)) === 'Not sent: Title retry failed.', 'The refresh keeps the Retry error.');
   check(status(retry(caption)) === 'Not sent yet', 'Another attempt keeps its own status.');
   check(other().value === 'Which check passed?', 'The live form keeps its draft.');
   const previous = list();
   submit(retry(caption));
   submit(retry(title));
   check(posts.length === 3, 'The second Retry also blocks the first.');
   check(status(retry(title)) === 'Not sent: Title retry failed.', 'The first Retry error stays during the second Retry.');
   check(!posts[2].body.has('feedback'), 'Retry sends only the saved attempt.');
   refuse(posts[2], 'Caption retry failed.');
   await until('The second error refreshes the list.', () => previous !== list());
   check(status(retry(caption)) === 'Not sent: Caption retry failed.', 'The refresh keeps the second Retry error.');
   check(status(retry(title)) === 'Not sent: Title retry failed.', 'The refresh still shows the earlier Retry error.');
   check(retries().every(button => !button.disabled), 'The forms can submit again after failure.');
   submit(retry(title));
   check(status(retry(title)) === 'Not sent: Title retry failed.', 'The error stays until the new Retry has a result.');
   refuse(posts[3], 'Title retry still failed.');
   await until('The third error refreshes the list.', () => status(retry(title)) === 'Not sent: Title retry still failed.');
 } catch (error) { failures.push(String(error)); }
 await realFetch('/results', {method:'POST', body:JSON.stringify(failures)});
})();</script>""".replace("REMOVED", identity).replace("OTHER", other["id"]).replace("FRESH", fresh)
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
        self.assertEqual((recipient, sender), (f"session:{self.owner.current_session}", "images"))
        self.assertEqual(message, "\n".join((
            "From the user (via the Mockups page): your image is not approved. The feedback follows.",
            "Feedback: The counts are wrong.",
            f"Image: http://127.0.0.1:8765/images/{record['id']}/image.png",
            "Title: Panel counts", "Look for:", "- Check the counts.", "- Check their order.",
            "For: Phase console-images",
            "Show the user a new picture unless the feedback asks you to skip it.",
            "After you act on it, delete the image: "
            + f"~/.claude/scripts/lib/py ~/.claude/scripts/review_links/images.py delete --id {record['id']}")))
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
        self.assertEqual(send.call_count, 3)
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
            with self.assertRaisesRegex(question_record.AnswerRefused, "console-standard-5: Step B"):
                images.answer_question(self.root, identity, "Q1", reply)
            reader.assert_called_once_with(review.QuestionKey(f"reply/image/{identity}/Q1", ""), reply, console_kind="reply")
        self.assertEqual(store.questions(identity), before)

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
        outcomes: Iterator[Literal["pending", "skipped"]] = iter(("pending", "pending", "pending", "skipped"))

        def send(_recipient: str, _sender: str, _message: str, *, key: str,
                 recipient_key: str, **_options: bool) -> Literal["pending", "skipped"]:
            self.assertEqual(recipient_key, self.owner_id())
            attempts.append(key)
            return next(outcomes)

        with patch.object(change_page, "send_message", side_effect=send):
            with self.assertRaisesRegex(images.AnswerNotSent, "has not confirmed"):
                self.submit(body)
            images.answer_question(self.root, record["id"], "Q1", "The gate passed.")
            self.submit(body)
            self.submit(body)
        self.assertEqual(len(attempts), 4)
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

    def test_startup_resumes_an_image_question_after_the_sender_stops(self) -> None:
        record = self.register()
        delivery = images.ask_question(self.root, record["id"], "Which check passed?", self.status)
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
        record = self.register('Check <the> gate', look_for=('Check the first row.',))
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
        self.assertEqual(self.sent[0][0], 'session:'+self.owner.current_session)
        self.assertIn(f"Images {record['id']}: Ask question", self.sent[0][2])
        self.assertIn("Check <the> gate\nLook for:\n- Check the first row.\n", self.sent[0][2])
        self.assertIn(f"--id {record['id']} --question Q1 --text", self.sent[0][2])
        # An unrelated feedback mark must not prevent the answer from returning.
        stored['feedback_at'] = datetime.now(UTC).isoformat()
        image_store.write_record(folder, stored)
        with redirect_stdout(StringIO()) as output:
            code = images.main(['answer', '--id', record['id'], '--question', 'Q1', '--text', '<Passed> & checked'])
        self.assertEqual(code, 0)
        self.assertIn('answered '+record['id']+' Q1', output.getvalue())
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
        positions = [source.index(f'data-question="Q{number}"') for number in range(1, 11)]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('<h3>Answer</h3><p>First answer</p>', source)
        self.assertIn('<h3>Answer</h3><p>Second answer</p>', source)
        self.assertEqual(images.waiting_images(console.NewsRequest(self.root)), frozenset((record['id']+':Q10',)))

    def test_a_failed_question_send_keeps_the_record_and_retries_the_same_question(self) -> None:
        record = self.register()
        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", "owner offline")) as send,
              patch.object(change_page, "alert_delivery_failures")):
            self.ask(record)
        self.assertEqual(send.call_count, 3)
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
        change_page.recover_review_messages(self.status)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(len(image_store.ImageQuestionStore(images.images_root(self.root)).questions(record['id'])), 1)

    def test_recovery_refusals_keep_the_first_send_result_unknown(self) -> None:
        record = self.register()
        delivery = images.ask_question(self.root, record['id'], 'Which check passed?', self.status)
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
            self.assertEqual(send.call_count, 3)
            self.ask(record)
            self.assertEqual(send.call_count, 3)
        path = self.status.path(delivery.page, delivery.row)
        saved = change_page.read_question_attempt(path)
        self.assertEqual(saved.state, delivery_state.QuestionSendState.UNKNOWN)
        self.assertTrue(saved.earlier_unconfirmed)
        self.assertTrue(self.status.has_deferred_questions())
        self.assertNotIn("Question not delivered.", images.render(self.status).decode())
        with patch.object(change_page, "send_question", return_value=question_outcome("skipped")) as recover:
            change_page.recover_deferred_questions(self.status)
            change_page.recover_deferred_questions(self.status)
        recover.assert_called_once_with(saved.recipient_id, saved.message, saved.message_id)
        self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)
        self.assertEqual(len(self.sent), 1)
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
        self.assertEqual(self.sent, [])
        self.ask(record)
        self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('--question Q1', self.sent[0][2])
        self.assertNotIn('Question not delivered.', images.render(self.status).decode())
        questions = image_store.ImageQuestionStore(images.images_root(self.root)).questions(record['id'])
        self.assertEqual([question.question_id for question in questions], ['Q1'])

    def test_pending_send_retries_with_the_saved_message_id(self) -> None:
        record = self.register()
        with patch.object(change_page, 'send_question', return_value=question_outcome('pending')) as send:
            self.ask(record)
        path, = self.root.glob(change_page.DELIVERY_PREFIX + '*')
        attempt = change_page.read_question_attempt(path)
        self.assertEqual(attempt.state, delivery_state.QuestionSendState.UNKNOWN)
        self.assertEqual(send.call_args_list, [call(self.owner_id(), attempt.message, attempt.message_id)] * 3)
        self.assertTrue(self.status.has_deferred_questions())

        self.status = change_page.DeliveryStatus(self.root)
        with patch.object(change_page, 'send_question', return_value=question_outcome('skipped')) as recover:
            change_page.recover_review_messages(self.status)
            change_page.recover_review_messages(self.status)
        recover.assert_called_once_with(self.owner_id(), attempt.message, attempt.message_id)
        self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)

    def test_malformed_question_delivery_metadata_renders_as_unknown(self) -> None:
        record = self.register()
        other = self.register('An image without a question')
        delivery = images.ask_question(self.root, record['id'], 'Which check passed?', self.status)
        change_page.deliver(delivery, self.status)
        path = self.status.path(delivery.page, delivery.row)

        for saved in (None, {'source': str(delivery.page.review_list)}):
            with self.subTest(saved=saved):
                _ = path.write_text(json.dumps({'review_message': saved}))
                content = images.render(self.status).decode()
                self.assertIn(f'data-image="{record["id"]}"', content)
                self.assertIn(f'data-image="{other["id"]}"', content)
                self.assertNotIn('Question not delivered.', content)
                self.assertIn('<h3>Question Q1 — waiting for an answer</h3><p>Which check passed?</p>', content)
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
        with (patch.object(atomic_file, 'sync_folder', side_effect=OSError('Cannot sync the send mark.')),
              redirect_stderr(StringIO()) as output):
            change_page.deliver(delivery, self.status)
        path = self.status.path(delivery.page, delivery.row)
        self.assertIs(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.FAILED)
        self.assertIn("Cannot sync the send mark.", output.getvalue())
        change_page.recover_review_messages(self.status)
        self.assertEqual(self.sent, [])
        self.assertIn("Question not delivered.", images.render(self.status).decode())

    def test_startup_recovers_after_a_failed_failure_receipt(self) -> None:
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
        self.assertEqual(send.call_count, 3)
        self.assertTrue(self.status.has_deferred_questions())
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("Cannot write the failure.", errors.getvalue())
        self.status = change_page.DeliveryStatus(self.root)
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        with file_lock.exclusive(Path(cast(str, delivery.job.lock.name))):
            change_page.recover_review_messages(self.status)
        self.assertEqual(self.sent, [])

        change_page.recover_review_messages(self.status)
        questions = image_store.ImageQuestionStore(images.images_root(self.root)).questions(record['id'])
        self.assertEqual([question.question_id for question in questions], ['Q1'])
        self.assertEqual(len(self.sent), 1)
        self.assertIn('--question Q1', self.sent[0][2])

    def test_empty_questions_and_unknown_or_answered_ids_preserve_the_image(self) -> None:
        record = self.register()
        with self.assertRaisesRegex(question_record.AnswerRefused, 'Enter a question first'):
            self.ask(record, '  ')
        self.assertEqual((images.records(self.root), self.sent), ([record], []))
        self.ask(record)
        with redirect_stderr(StringIO()) as error:
            self.assertEqual(images.main(['answer', '--id', record['id'], '--question', 'Q9', '--text', 'Wrong']), 1)
        self.assertIn('Unknown question id', error.getvalue())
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
 form.requestSubmit(ask());
 check(form.querySelector('[data-image-status]').textContent === 'Enter a question first.',
       'An empty question gives its reason.');
 form.elements.feedback.value = 'Which check passed?';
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
 const actions = [...card().querySelectorAll('button[name="action"]:enabled')].map(button => button.value);
 check(actions.join() === 'approved,feedback,question', 'All three answer buttons return.');
 check(count() === '2', 'The owner count includes the returned card.');
 card().querySelector('form').elements.feedback.value = 'Which check failed?';
 card().querySelector('form').requestSubmit(ask());
 await whenPageShows('the card removed again', () => !card());
 check((await postFixture('/fixture-failure')).ok, 'The fixture records the delivery failure.');
 await refresh();
 await whenPageShows('the card with the failed question', card);
 check(count() === '2', 'The owner count includes the card after a delivery failure.');
 check(card().querySelector('[data-question="Q2"] [role="status"]').textContent ===
       'Question not delivered.', 'The card shows the delivery failure.');
 card().querySelector('form').elements.feedback.value = 'Which check failed?';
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
    def test_browser_removes_a_saved_question_after_an_incomplete_success_body(self) -> None:
        probe = r'''
async (find, whenPageShows, check) => {
 const form = find('Question fixture').querySelector('form');
 form.elements.feedback.value = 'Was the gate checked?';
 form.requestSubmit(form.querySelector('button[value="question"]'));
 await whenPageShows('the card removed', () => !find('Question fixture'));
 check(form.querySelector('[data-image-status]').textContent === '', 'The form had no error.');
 check((await fetch('/fixture-delivery', {method:'POST'})).ok, 'The fixture completes delivery.');
}'''
        requests = self.run_question_browser(self.question_probe(probe), response_body=b'{"state":')
        self.assertEqual([(request['action'], request['feedback']) for request in requests],
                         [(['question'], ['Was the gate checked?'])])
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
        failure = r'''
async (find, whenPageShows, check) => {
 const card = find('Question fixture'), form = card.querySelector('form');
 const notice = document.getElementById('image-action-failure');
 // A post without an action is the legacy delete.
 form.requestSubmit();
 await whenPageShows('the refresh failure', () => !notice.hidden);
 check(notice.textContent === 'Update failed: HTTP 503', 'The page notice shows the refresh error.');
 check(document.querySelector('[data-page-status]').dataset.state === 'Failed',
       'The refresh after an answer updates the feed status.');
 check(!card.isConnected, 'The deleted card stays out of the list.');
 check(form.querySelector('[data-image-status]').hidden, 'The removed card has no failure notice.');
 document.dispatchEvent(new Event('visibilitychange'));
 await whenPageShows('the cleared notice', () => notice.hidden);
 check(!find('Question fixture'), 'The refreshed list also leaves the deleted card out.');
}'''
        success = r'''
async (find, whenPageShows, check) => {
 const status = document.querySelector('[data-page-status]');
 const list = document.querySelector('[data-images]');
 const readAt = Number(status.dataset.readAt);
 const {ageLimit} = JSON.parse(status.dataset.statusOptions);
 const fetchPage = window.fetch.bind(window);
 let reads = 0, now = readAt;
 Date.now = () => now * 1000;
 window.fetch = async (url, options) => {
   const answer = await fetchPage(url, options);
   if (options?.method !== 'POST' && url === location.pathname) {
     check(answer.ok, 'The refresh returns HTTP 200.');
     reads++;
     const markup = (await answer.text()).replace(/data-read-at="[^"]+"/, 'data-read-at="' + now + '"');
     return new Response(markup, {status: answer.status});
   }
   return answer;
 };
 now += ageLimit + 2;
 for (const [id, timer] of pageIntervals) {
   if (timer.delay > 1000) clearInterval(id);
 }
 [...pageIntervals.values()].find(timer => timer.delay === 1000).run();
 check(status.dataset.state === 'Late', 'The old read becomes Late before the successful refresh.');
 find('Question fixture').querySelector('form').requestSubmit();
 await whenPageShows('the successful read', () =>
     reads > 0 && list !== document.querySelector('[data-images]') && !find('Question fixture'));
 for (let frame = 0; frame < 3; frame++) await new Promise(requestAnimationFrame);
 check(status.dataset.state === 'Live', 'The feed leaves Late after the HTTP 200 response.');
 check(status.querySelector('[data-status-age]').textContent === '0 s ago',
       'The refresh after delete records the new data time.');
}'''
        for probe, fail_first_refresh in ((failure, True), (success, False)):
            with self.subTest(fail_first_refresh=fail_first_refresh):
                requests = self.run_question_browser(self.question_probe(probe), fail_first_refresh=fail_first_refresh)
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
                             waiting_link: bool = False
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
                if (self.path == images.PAGE_PATH and fail_first_refresh and requests
                        and not first_refresh_failed.is_set()):
                    first_refresh_failed.set()
                    self.send_error(503, 'The fixture cannot read the page.')
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'image/png' if self.path.endswith('.png') else 'text/html; charset=utf-8')
                self.end_headers()
                if self.path.endswith('.png'):
                    _ = self.wfile.write(PNG)
                elif self.path == images.PAGE_PATH:
                    page = images.render(delivery_status).decode()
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
                else:
                    requests.append(parse_qs(payload))
                    result = images.submit(root, payload, delivery_status)
                    if isinstance(result, change_page.MessageDelivery):
                        delivery = result
                        body = response_body
                        is_first_delivery = len(requests) == 1
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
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

    def test_a_pair_is_one_record_in_one_folder_and_one_delete_removes_both(self) -> None:
        record = self.register_pair()
        folder = self.root / image_store.IMAGES_FOLDER / record["id"]
        self.assertEqual(sorted(path.name for path in folder.iterdir()), [image_store.RECORD, "after.webp", "before.png"])
        self.assertEqual(((folder / "before.png").read_bytes(), (folder / "after.webp").read_bytes()), (PNG, PNG[::-1]))
        self.assertEqual((record["file"], record.get("before")), ("after.webp", "before.png"))
        self.assertEqual(images.records(self.root), [record])
        images.delete(self.root, record["id"])
        self.assertFalse(folder.exists())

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
            + '<form method="post" data-image-form>', card)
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

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_image_pair_stays_side_by_side_at_1024_pixels(self) -> None:
        _ = self.register_pair()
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
  document.querySelector('[data-image-layout]').style.minHeight='300vh';
  const painted=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  const frozen=document.querySelector('.page-top'), groups=document.querySelector('[data-image-groups]');
  for(const top of [0,64,800]){
   scrollTo({top,behavior:'instant'});
   await painted();
   const [before,after]=[...document.querySelectorAll('.image-pair figure')].map(figure=>figure.getBoundingClientRect());
   if(innerWidth!==1024 || scrollY!==top || before.width===0 || after.width===0 ||
      before.top!==after.top || before.right>=after.left){
    failures.push('The Images pair must fit side by side at 1024 px and scroll position '+top+'.');
   }
  }
  const top=frozen.getBoundingClientRect();
  const parts=[...frozen.querySelectorAll('h1,.page-owner,[data-page-status]')];
  if(Math.abs(top.top)>=1 || parts.length!==3 || parts.some(element=>{
   const box=element.getBoundingClientRect();
   return box.height===0 || box.top<top.top || box.bottom>top.bottom;
  })){
   failures.push('At scroll position 800 the title, actions, and status stay in the frozen top.');
  }
  if(groups.getBoundingClientRect().top<top.bottom+15.5){
   failures.push('The image group index stays 16 px or more below the frozen top.');
  }
  const extra=document.createElement('div');
  extra.style.height='40px';
  frozen.append(extra);
  await painted();
  const groupStyle=getComputedStyle(groups), height=frozen.getBoundingClientRect().height;
  if(height<=top.height || Math.abs(parseFloat(groupStyle.top)-height-16)>0.5 ||
     Math.abs(parseFloat(groupStyle.maxHeight)-(innerHeight-32-height))>0.5){
   failures.push('The group index uses the new header height for its position and maximum height.');
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        self.assertEqual(firefox_probe_results(page.replace(b'</body>', probe + b'</body>')), [[]])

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
        self.assertFalse(folder.exists())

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


class ImagesServerTests(ImagesFixture):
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

    def test_paused_receiver_has_a_delivery_line_and_no_retry(self) -> None:
        _, producer, item = self.list_item()
        owner_session = f"session:{self.owner_id()}"
        producer_session = f"session:{producer.current_session}"
        pause_detail = "shot-owner is paused; held in fixture.md"
        held_line = b"shot-owner: held while paused; gets your words after resume"
        peer = machines.other_machine()
        local_root = self.temporary / "pause-holds"
        peer_root = self.temporary / "peer-pause-holds"
        local_receipts = review_hold.message_state_directory()
        peer_receipts = self.temporary / "peer-message-state"
        _ = self.enterContext(patch.object(review_hold, "_pause_root", return_value=local_root))
        server = self.review_server
        assert server is not None

        def wait_for_receipts() -> None:
            worker = server.image_pause_receipts.worker
            if worker is not None:
                worker.join(TEST_HANG_GUARD_SECS)
                self.assertFalse(worker.is_alive())

        def read_page() -> bytes:
            page_status, _, page = self.http("GET", images.PAGE_PATH)
            self.assertEqual(page_status, 200)
            wait_for_receipts()
            return page

        for removed, owner_detail, producer_fails, held, legacy in (
                (False, pause_detail, False, True, False),
                (True, pause_detail, False, True, False),
                (True, f"on {peer}: {pause_detail}", False, True, False),
                (True, pause_detail, False, True, True),
                (True, f"on {peer}: {pause_detail}", False, True, True),
                (True, pause_detail, True, True, False),
                (True, "held for the producer's batch", False, False, False),
                (False, "held for the producer's batch", False, False, False)):
            with self.subTest(removed=removed, owner_detail=owner_detail, producer_fails=producer_fails, legacy=legacy):
                remote = owner_detail.startswith("on ")
                root = peer_root if remote else local_root
                directory = peer_receipts if remote else local_receipts
                record = images.register(self.shot, "Check the border", self.owner_id(), "Phase check", list_item=item.id)
                identity = record["id"]
                token = images.request_token(images.console_token(self.root), identity)
                body = urlencode({"image": identity, "token": token, "action": "feedback", "feedback": "Dark border."})
                calls: list[str] = []
                producer_offline = producer_fails
                sent_at = datetime.now(UTC).replace(microsecond=0)
                # Use a distinct pause key for each fixture picture.
                since = sent_at - timedelta(minutes=1, microseconds=int(identity[:5], 16))
                continuation = f"agents-resume:{self.owner_id()}:{since.isoformat()}"
                hold = review_hold.DirectorPauseHold(self.owner_id(), continuation, review_hold.PausedDirector())
                block_peer = threading.Event()
                peer_started = threading.Event()
                peer_finish = threading.Event()
                peer_timed_out = threading.Event()

                def deliver(recipient: str, sender: str, words: str,
                            *options: str) -> tuple[send_result.ConfirmedSendOutcome, str]:
                    calls.append(recipient)
                    if recipient == owner_session:
                        if held:
                            key = options[options.index("--key") + 1]
                            saved = review_hold.ReviewMessage(sender, sent_at.timestamp(),
                                                              send.delivery_preview(words, urgent=True), key=key)
                            with patch.object(review_hold, "_pause_root", return_value=root):
                                if legacy:
                                    hold.keep((review_hold.PauseHeldMessage.incoming(saved),), sent_at.timestamp())
                                    directory.mkdir(parents=True, exist_ok=True)
                                    with (directory / "log.jsonl").open("a", encoding="utf-8") as log:
                                        _ = log.write(json.dumps({
                                            "key": key, "outcome": "kept", "text": words,
                                            "sender_native_id": saved.native_id, "time": sent_at.isoformat(),
                                            "detail": f"shot-owner is paused; held in {hold.path}",
                                        }) + "\n")
                                else:
                                    hold.keep_review_delivery(saved, sent_at.timestamp())
                        return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("kept", owner_detail, "")), ""
                    if producer_offline:
                        return send_result.ConfirmedSendOutcome(
                            send_result.OutcomeHeader("failed", "producer offline", "")), "producer offline"
                    return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("sent", "fixture delivered", "")), ""

                def read_peer(host: str, deliveries: set[review_hold.PauseReviewDelivery]
                              ) -> set[review_hold.PauseReviewDelivery]:
                    self.assertEqual(host, peer)
                    if block_peer.is_set():
                        peer_started.set()
                        if not peer_finish.wait(3):
                            peer_timed_out.set()
                    with patch.object(review_hold, "_pause_root", return_value=peer_root):
                        return review_hold.released_pause_reviews(deliveries, peer_receipts)

                with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
                      patch.object(send, "released_pause_reviews_on", side_effect=read_peer) as peer_reads,
                      patch.object(unrouted_alert, "message_outcome", side_effect=deliver)):
                    status, _, reply = self.http("POST", images.PAGE_PATH, body)
                    self.assertEqual(status, 200 if held and not producer_fails else 503, reply)
                    image_dir = images.images_root(self.root)
                    snapshot = image_store.read_answers(image_dir, identity)
                    key = next(iter(snapshot["attempts"]))
                    if legacy:
                        _ = snapshot["attempts"][key].pop("pause_hosts", None)
                        image_store.write_answers(image_dir, snapshot)
                    if removed:
                        images.delete(self.root, identity)
                    page = read_page()
                    if not remote and not legacy:
                        peer_reads.assert_not_called()
                    if removed:
                        page = page.split(f'data-removed-image="{identity}"'.encode(), 1)[1]
                        page = page.split(b"</article>", 1)[0]
                    elif not held:
                        page = page.split(f'data-image="{identity}"'.encode(), 1)[1].split(b"</article>", 1)[0]
                    self.assertIn(held_line if held else b"shot-owner: not sent yet", page)
                    producer_line = f"{producer.name}: {'not sent yet' if producer_fails else 'got it'}".encode()
                    self.assertIn(producer_line, page)
                    if removed:
                        self.assertEqual(b'value="retry"' in page, producer_fails or not held)
                    if held:
                        self.assertEqual(calls.count(owner_session), 1)
                    if producer_fails:
                        calls.clear()
                        producer_offline = False
                        retry = urlencode({"image": identity, "token": token, "action": "retry", "retry_key": key})
                        self.assertEqual(self.http("POST", images.PAGE_PATH, retry)[0], 200)
                        self.assertEqual(calls, [producer_session])
                        page = read_page()
                        card = page.split(f'data-removed-image="{identity}"'.encode(), 1)[1].split(b"</article>", 1)[0]
                        self.assertIn(held_line, card)
                        self.assertIn(f"{producer.name}: got it".encode(), card)
                        self.assertNotIn(b'value="retry"', card)
                    if held:
                        with patch.object(review_hold, "_pause_root", return_value=root):
                            _ = hold.continuation_notice()
                            hold.discard_accepted()
                        self.assertIn(held_line, read_page())
                        self.assertNotIn(self.owner_id(),
                                         image_store.read_answers(image_dir, identity)["attempts"][key]["confirmed"])
                        directory.mkdir(parents=True, exist_ok=True)
                        keys = cast(dict[str, object], review_hold.read_message_keys(directory))
                        keys[continuation] = {"once_accepted": True}
                        review_hold.write_message_keys(directory, keys)
                        if remote and not legacy:
                            block_peer.set()
                            try:
                                status, _, page = self.http("GET", images.PAGE_PATH)
                                self.assertEqual(status, 200)
                                self.assertTrue(peer_started.wait(3))
                                self.assertFalse(peer_timed_out.is_set(), "A page read waited for the peer receipt.")
                                self.assertIn(held_line, page)
                            finally:
                                peer_finish.set()
                                wait_for_receipts()
                        else:
                            self.assertIn(held_line, read_page())
                        page = read_page()
                        answer = image_store.read_answers(image_dir, identity)["attempts"][key]
                        self.assertEqual(set(answer["confirmed"]), {self.owner_id(), producer.id})
                        self.assertNotIn(held_line, page)
                        if removed:
                            self.assertNotIn(f'data-removed-image="{identity}"'.encode(), page)
                        else:
                            self.assertIn(b"shot-owner: got it", page)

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

    def test_snapshot_limits_closed_draft_proof_to_requested_removed_pictures(self) -> None:
        record = self.register("Closed picture")
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        words = "Use the lighter border."
        body = urlencode({"image": identity, "token": token, "action": "feedback", "feedback": words})
        self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 200)
        images.delete(self.root, identity)
        for request in ("untracked history", "wrong token", "tracked draft"):
            with self.subTest(request=request):
                historical = self.register("Older picture")["id"]
                images.delete(self.root, historical)
                parameters = ({} if request == "untracked history" else
                              {"draft": f"{identity}.{token if request == 'tracked draft' else token[::-1]}"})
                route = images.PAGE_PATH + ("?" + urlencode(parameters) if parameters else "")
                page = self.http("GET", route)[2].decode()
                closed = re.search(r'data-closed-drafts="([^"]*)"', page)
                assert closed is not None
                self.assertEqual(closed[1].split(), [token] if request == "tracked draft" else [])
                self.assertEqual(words in page, request == "tracked draft")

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

    def test_images_snapshot_restores_the_card_after_undo_or_send_failure(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        identity = self.register()["id"]
        marker = f'data-image="{identity}"'.encode()
        token = images.request_token(images.console_token(self.root), identity)
        for action in ("undo", "send"):
            with self.subTest(action=action):
                body = urlencode({"image": identity, "token": token, "action": "approved"})
                status, _, reply = self.http("POST", images.PAGE_PATH, body, held=True)
                self.assertEqual(status, 202)
                hold = cast(send_hold.HeldFields, json.loads(reply))["hold"]
                self.assertNotIn(marker, self.http("GET", images.PAGE_PATH)[2])
                with patch.object(change_page, "send_message", side_effect=RuntimeError("owner offline")):
                    self.assertEqual(self.http("POST", f"{send_hold.HOLD_PATH}/{hold}/{action}")[0], 200)
                    if action == "send":
                        self.assertEqual(self.http("GET", f"{send_hold.HOLD_PATH}/{hold}")[0], 503)
                self.assertIn(marker, self.http("GET", images.PAGE_PATH)[2])

    def test_replay_timeout_keeps_the_image_hidden_until_the_handler_finishes(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        identity = self.register()["id"]
        marker = f'data-image="{identity}"'.encode()
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode({"image": identity, "token": token, "action": "approved"})
        status, _, reply = self.http("POST", images.PAGE_PATH, body, held=True)
        self.assertEqual(status, 202)
        hold = cast(send_hold.HeldFields, json.loads(reply))["hold"]
        started, finish, handled = threading.Event(), threading.Event(), threading.Event()
        getresponse = HTTPConnection.getresponse
        do_post = serve.ReviewLinksHandler.do_POST

        def send(*_args: str, **_kwargs: str) -> None:
            started.set()
            if not finish.wait(TEST_HANG_GUARD_SECS):
                raise RuntimeError("The fixture did not release the send.")
            raise RuntimeError("The owner is offline.")

        def wait_for_replay(connection: HTTPConnection) -> HTTPResponse:
            if connection.timeout == send_hold.REPLAY_TIMEOUT_SECONDS:
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                raise TimeoutError("The replay response timed out.")
            return getresponse(connection)

        def handle(handler: serve.ReviewLinksHandler) -> None:
            try:
                do_post(handler)
            except BrokenPipeError:
                pass
            finally:
                if handler.headers.get(send_hold.REPLAY_HEADER) == "1":
                    handled.set()

        with (patch.object(change_page, "send_message", side_effect=send),
              patch.object(HTTPConnection, "getresponse", wait_for_replay),
              patch.object(serve.ReviewLinksHandler, "do_POST", handle)):
            try:
                self.assertEqual(self.http("POST", f"{send_hold.HOLD_PATH}/{hold}/send")[0], 200)
                self.assertEqual(self.http("GET", f"{send_hold.HOLD_PATH}/{hold}")[0], 503)
                self.assertNotIn(marker, self.http("GET", images.PAGE_PATH)[2])
            finally:
                finish.set()
                self.assertTrue(handled.wait(TEST_HANG_GUARD_SECS))
            self.assertIn(marker, self.http("GET", images.PAGE_PATH)[2])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_refresh_keeps_unavailable_drafts_until_discard(self) -> None:
        url = f"http://127.0.0.1:{self.port}{images.PAGE_PATH}"
        browser = Chrome(self.temporary)
        self.addCleanup(browser.close)
        other = self.register("Another picture")["id"]
        other_draft = "Keep this other draft."
        draft = "These words were not sent."
        directory = images.images_root(self.root)
        console_token = images.console_token(self.root)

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

        browser.navigate(url)
        edit(other, other_draft)
        read_records = images.records

        def read_without_complete_registration(root: Path, *, unavailable: set[str] | None = None
                                               ) -> list[image_store.ImageRecord]:
            if unavailable is not None:
                unavailable.add("test registration read")
            return read_records(root, unavailable=unavailable)

        def refresh() -> None:
            _ = run(r"""new Promise(resolve=>{
 const list=document.querySelector('[data-images]');
 const observer=new MutationObserver(()=>{
  if (!list.isConnected) {observer.disconnect(); resolve();}
 });
 observer.observe(list.parentElement,{childList:true});
 document.dispatchEvent(new Event('visibilitychange'));
})""")

        def reload_for_script_version() -> None:
            # Let the script reload after the editors save their drafts.
            _ = run(r"""(()=>{
 for (const field of document.querySelectorAll('[data-image-form] textarea')) field.defaultValue=field.value;
})()""")
            with patch.object(images, "SCRIPT_VERSION", "discard-probe"):
                browser.loaded.clear()
                _ = run("document.dispatchEvent(new Event('visibilitychange'))")
                deadline = time.monotonic() + 15
                while not browser.loaded:
                    _ = browser.read(deadline)
                self.assertEqual(run("document.querySelector('[data-page-status]').dataset.scriptVersion"),
                                 "discard-probe")

        def inspect_draft(picture: str) -> object:
            return run(r"""(()=>{
 const root=document.querySelector('[data-images]');
 const card=document.getElementById('feedback-'+PICTURE)?.closest('article');
 const notice=document.querySelector('[data-image-draft-notice="'+PICTURE+'"]');
 const savedCard=root.querySelector('[data-removed-image="'+PICTURE+'"]');
 const saved=JSON.parse(sessionStorage.getItem('images.answer-drafts:'+location.pathname) || '[]');
 return {cards:root.querySelectorAll('article').length,
         title:card?.querySelector('h2').textContent ?? null,
         words:card?.querySelector('textarea').value ?? null,
         readonly:card?.querySelector('textarea').readOnly ?? null,
         notice:notice?.querySelector('textarea').value ?? null,
         buttons:[...card?.querySelectorAll('button') ?? []].map(button=>button.textContent),
         retry:savedCard?.querySelector('button[value=retry]')?.textContent ?? null,
         savedWords:savedCard?.querySelector('.image-answer-words')?.textContent.split('\n').slice(1).join('\n') ?? null,
         held:root.textContent.includes('held while paused; gets your words after resume'),
         other:document.getElementById('feedback-'+OTHER)?.value,
         stored:saved.map(([id,draft])=>[id,draft.words])};
})()""".replace("PICTURE", json.dumps(picture)).replace("OTHER", json.dumps(other)))

        kept_drafts = [[other, other_draft]]
        for source in ("removed", "removed without an answer record", "replaced", "inactive", "confirmed", "confirmed then removed",
                       "confirmed then removed with an unmatched retry", "removed with a saved retry",
                       "confirmed with an open question", "confirmed with a card render error", "held"):
            with self.subTest(source=source):
                record = self.register("Target picture")
                target = record["id"]
                render_error = source == "confirmed with a card render error"
                if render_error:
                    record["registered_at"] = "2020-01-01T00:00:00+00:00"
                    image_store.write_record(directory / target, record)
                browser.navigate(url)
                edit(target, draft)
                token = images.request_token(console_token, target)
                saved_retry = source == "removed with a saved retry"
                replacement_id = ""
                unmatched_retry = source == "confirmed then removed with an unmatched retry"
                held = source == "held"
                live = source == "confirmed with an open question" or render_error
                if saved_retry or unmatched_retry:
                    _ = run(r"""(()=>{
 const key='images.answer-drafts:'+location.pathname;
 const drafts=JSON.parse(sessionStorage.getItem(key));
 drafts.find(([id])=>id===PICTURE)[1].retryAction='feedback';
 sessionStorage.setItem(key,JSON.stringify(drafts));
})()""".replace("PICTURE", json.dumps(target)))
                    browser.navigate(url)
                if source == "removed":
                    images.delete(self.root, target)
                elif source == "removed without an answer record":
                    shutil.rmtree(directory / target)
                elif source == "replaced":
                    replacement = self.register("Target picture")
                    replacement_id = replacement["id"]
                    _ = images.replace_older_copies(self.root, replacement)
                elif source == "inactive":
                    record["feedback_at"] = datetime.now(UTC).isoformat()
                    image_store.write_record(directory / target, record)
                elif saved_retry:
                    body = urlencode({"image": target, "token": token, "action": "feedback", "feedback": draft})
                    with patch.object(change_page, "send_message", side_effect=RuntimeError("owner offline")):
                        self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 503)
                    images.delete(self.root, target)
                else:
                    if live:
                        first = images.ask_question(self.root, target, "Which check passed?", self.status)
                        change_page.deliver(first, self.status)
                        images.answer_question(self.root, target, "Q1", "The first check passed.")
                    body = urlencode({"image": target, "token": token, "action": "approved", "feedback": "Looks good."})
                    if held:
                        handoff = send_result.ConfirmedSendOutcome(
                            send_result.OutcomeHeader("kept", "shot-owner is paused; held in fixture.md", ""))
                        with (patch.object(change_page, "send_message", new=SEND_MESSAGE),
                              patch.object(unrouted_alert, "message_outcome", return_value=(handoff, ""))):
                            self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 200)
                    else:
                        self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 200)
                    if live:
                        second = images.ask_question(self.root, target, "Which check is next?", self.status)
                        with (patch.dict(os.environ, {"XDG_STATE_HOME": str(self.temporary / "xdg-state")}),
                              patch.object(change_page, "send_question",
                                           return_value=question_outcome("refused", "owner offline"))):
                            change_page.deliver(second, self.status)
                        page = self.http("GET", images.PAGE_PATH)[2].decode()
                        self.assertIn(f'data-image="{target}"', page)
                        self.assertIn('data-question="Q2"', page)
                        confirmed = re.search(r'data-confirmed-drafts="([^"]+)"', page)
                        assert confirmed is not None
                        confirmed_drafts = cast(dict[str, object], json.loads(html.unescape(confirmed[1])))
                        self.assertIn(token, confirmed_drafts)
                    elif source == "confirmed then removed" or unmatched_retry:
                        images.delete(self.root, target)

                if live:
                    kept_drafts.append([target, draft])
                notice = not live and not saved_retry
                stored = kept_drafts + ([[target, draft]] if notice else [])
                expected = {
                    "cards": len(kept_drafts) + int(saved_retry or held or source == "replaced"),
                    "title": "Target picture" if live else None,
                    "words": draft if live else None,
                    "readonly": False if live else None,
                    "notice": draft if notice else None,
                    "buttons": ["Approved", "Send Feedback", "Ask question"] if live else [],
                    "retry": "Retry" if saved_retry else None,
                    "savedWords": draft if saved_retry else None,
                    "held": held,
                    "other": other_draft,
                    "stored": stored,
                }
                if render_error:
                    added = datetime.fromisoformat(record["registered_at"])

                    def fail_target_time(value: datetime) -> str:
                        if value == added:
                            raise ValueError("The time zone is unavailable.")
                        return shown_time(value)

                    with patch.object(images, "shown_time", side_effect=fail_target_time):
                        refresh()
                    self.assertEqual(run(r"""(()=>{
 const root=document.querySelector('[data-images]');
 const unavailable=root.querySelector(':scope > [role=status]')?.textContent ?? '';
 return [unavailable.includes('image '+PICTURE), !!JSON.parse(root.dataset.confirmedDrafts)[TOKEN]?.length];
})()""".replace("PICTURE", json.dumps(target)).replace("TOKEN", json.dumps(token))), [True, True])
                    after_error = cast(dict[str, object], inspect_draft(target))
                    self.assertEqual(after_error["stored"], kept_drafts)
                # Test the retry without a complete registration snapshot.
                registration = (patch.object(images, "records", side_effect=read_without_complete_registration)
                                if saved_retry or unmatched_retry else nullcontext())
                with registration:
                    refresh()
                    self.assertEqual(inspect_draft(target), expected)
                    browser.navigate(url)
                    self.assertEqual(inspect_draft(target), expected)
                    if notice:
                        refresh()
                        self.assertEqual(inspect_draft(target), expected)
                        reload_for_script_version()
                        self.assertEqual(inspect_draft(target), expected)
                if notice:
                    _ = run(f'document.querySelector(\'[data-image-draft-notice="{target}"] button\').click()')
                    self.assertEqual(inspect_draft(target), {**expected, "notice": None, "stored": kept_drafts})
                if replacement_id:
                    images.delete(self.root, replacement_id)
                if saved_retry:
                    retry = run(r"""(()=>{
 const button=document.querySelector('[data-removed-image="'+PICTURE+'"] button[value=retry]');
 return new URLSearchParams(new FormData(button.form, button)).toString();
})()""".replace("PICTURE", json.dumps(target)))
                    assert isinstance(retry, str)
                    self.assertEqual(self.http("POST", images.PAGE_PATH, retry)[0], 200)
                    refresh()
                    self.assertEqual(inspect_draft(target), {
                        **expected, "cards": len(kept_drafts), "retry": None, "savedWords": None,
                    })

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_approved_images_stay_hidden_through_stale_refreshes_and_reload(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        first, second = (self.register(title)["id"] for title in ("First picture", "Second picture"))
        stale = images.render(self.status)
        browser = Chrome(self.temporary)
        self.addCleanup(browser.close)
        url = f"http://127.0.0.1:{self.port}{images.PAGE_PATH}"

        def run(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                    "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        _ = browser.command("Page.addScriptToEvaluateOnNewDocument", {"source": r"""
const imageCard = id => document.getElementById('image-' + id);
const visibleImages = () => [...document.querySelectorAll('[data-images] article[data-image]')]
 .filter(card => card.getClientRects().length).map(card => card.dataset.image);
function whenImage(test) {
 return new Promise(resolve => {
  const check = () => { if (test()) { observer.disconnect(); resolve(); } };
  const observer = new MutationObserver(check);
  observer.observe(document.body, {subtree:true, childList:true, attributes:true});
  check();
 });
}
async function approveImage(id) {
 const card = imageCard(id);
 const originalFetch = window.fetch;
 const held = Promise.withResolvers();
 window.fetch = async (...args) => {
  const response = await originalFetch(...args);
  if (response.headers.get('X-Send-Hold') === 'held') held.resolve(await response.clone().json());
  return response;
 };
 card.querySelector('[value=approved]').click();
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
"""}, browser.session)
        browser.navigate(url)
        first_hold = run(f"approveImage({json.dumps(first)})")
        self.assertIsInstance(first_hold, str)
        self.assertEqual(run("refreshImages()"), [second])
        snapshot = self.http("GET", images.PAGE_PATH)[2]
        self.assertNotIn(f'data-image="{first}"'.encode(), snapshot)
        self.assertIn(f'data-image="{second}"'.encode(), snapshot)

        second_hold = run(f"approveImage({json.dumps(second)})")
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
                self.assertEqual(self.http("GET", f"{send_hold.HOLD_PATH}/{hold}")[0], 200)

        self.assertEqual(run("refreshImages()"), [])
        with patch.object(images, "render", return_value=stale):
            self.assertEqual(run("refreshImages()"), [])
        self.assertEqual(len(self.sent), 2)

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
                self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 503)
            images.delete(self.root, identity)
        browser = Chrome(self.temporary)
        self.addCleanup(browser.close)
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
 if(button.form.elements.feedback) button.form.elements.feedback.value='Keep the title.';
 button.click();
 const {hold}=await held.promise;
 if(!BLOCK_REPLY) await new Promise(resolve=>requestAnimationFrame(resolve));
 return hold;
})()""".replace("BLOCK_REPLY", "false" if retry or expire else "true").replace("ACTION", "retry" if retry else "approved")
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
            with patch.object(send_hold, "RESULT_KEEP_SECONDS", -1.0):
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
        self.assertEqual(self.http("GET", path)[0], 404 if expire else 200)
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
        self.assertEqual(len(self.sent), 1)

    def check_owner_delete_after_answer(self, *, lose_reply: bool) -> None:
        """Send Not approved with words, let the owner delete the picture, and check that the card goes (L837)."""
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        identity = self.register()["id"]
        browser = Chrome(self.temporary)
        self.addCleanup(browser.close)

        def run(expression: str) -> object:
            result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                     "returnByValue": True}, browser.session)
            self.assertNotIn("exceptionDetails", result, result)
            return cast(dict[str, object], result["result"]).get("value")

        browser.navigate(f"http://127.0.0.1:{self.port}{images.PAGE_PATH}")
        hold = run(r"""(async()=>{
 const request=fetch, held=Promise.withResolvers();
 window.fetch=async (...args)=>{
  const response=await request(...args);
  if(response.headers.get('X-Send-Hold')==='held'){
   held.resolve(await response.clone().json());
   if(LOSE_REPLY) throw new TypeError('Failed to fetch');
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
        deadline = time.monotonic() + 5
        while not self.sent and time.monotonic() < deadline:
            _ = threading.Event().wait(0.05)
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
    def test_removed_picture_leaves_no_draft_card_at_each_width(self) -> None:
        identity = self.register()["id"]
        browser = Chrome(self.temporary)
        self.addCleanup(browser.close)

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
 const stored=sessionStorage.getItem('images.answer-drafts:'+location.pathname);
 const notice=document.querySelector('[data-image-draft-notice]');
 return [root.querySelectorAll('article,button').length, JSON.parse(stored)[0][1].words,
         notice?.querySelector('textarea').value, Math.round(root.getBoundingClientRect().width)];
})()""")
                self.assertIsInstance(shown, list)
                controls, stored, notice, width = cast(list[object], shown)
                self.assertEqual((controls, stored, notice), (0, "Keep these words.", "Keep these words."))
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

    def test_a_saved_question_stays_off_the_page_before_and_after_startup_recovery(self) -> None:
        record = self.register()
        delivery = images.ask_question(self.root, record['id'], 'Which check passed?', self.status)
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        _ = delivery.job.release()
        started, release, completed = threading.Event(), threading.Event(), threading.Event()
        recover = change_page.recover_pending

        def recover_after_first_read(status: change_page.DeliveryStatus) -> None:
            started.set()
            if release.wait(TEST_HANG_GUARD_SECS):
                recover(status)

        def list_recovered(_ledger: Path, **_options: object) -> None:
            completed.set()

        with (patch.object(change_page, 'recover_pending', side_effect=recover_after_first_read),
              patch.object(change_page.change_review, 'lists_directory', return_value=self.temporary / 'empty'),
              patch.object(list_page, 'recover_pending', side_effect=list_recovered),
              serve.ReviewLinksServer(('127.0.0.1', 0), self.root) as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
            thread.start()
            self.port = server.server_port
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
                self.assertNotIn(f'data-image="{record["id"]}"'.encode(), content)
                self.assertNotIn(b'Sending to the owner.', content)
                self.assertNotIn(b'Question not delivered.', content)
                self.assertEqual(len(self.sent), 1)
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

    def test_server_deletes_the_image_and_refuses_a_bad_token(self) -> None:
        record = self.register()
        status, _, body = self.http("POST", images.PAGE_PATH, urlencode({"image": record["id"], "token": "wrong"}))
        self.assertEqual(status, 400)
        self.assertEqual(cast(dict[str, str], json.loads(body)), {"reason": "the image token does not match this page"})
        token = images.request_token(images.console_token(self.root), record["id"])
        status, _, body = self.http("POST", images.PAGE_PATH, urlencode({"image": record["id"], "token": token}))
        self.assertEqual((status, cast(dict[str, str], json.loads(body))), (200, {"state": "done"}))
        self.assertEqual(images.records(self.root), [])
        self.assertEqual(self.sent, [])
        status, _, _ = self.http("GET", images.image_path(record))
        self.assertEqual(status, 404)

    def test_server_sends_feedback_and_answers_503_when_it_reaches_no_one(self) -> None:
        record = self.register()
        token = images.request_token(images.console_token(self.root), record["id"])
        body = urlencode({"image": record["id"], "token": token, "feedback": "Too dark.", "action": "feedback"})
        with patch.object(change_page, "send_message", side_effect=RuntimeError("session gone")):
            status, _, answer = self.http("POST", images.PAGE_PATH, body)
        self.assertEqual((status, cast(dict[str, str], json.loads(answer))),
                         (503, {"reason": "shot-owner did not get the message (session gone). Try again."}))
        status, _, answer = self.http("POST", images.PAGE_PATH, body)
        self.assertEqual((status, cast(dict[str, str], json.loads(answer))), (200, {"state": "done"}))
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn(record["id"], self.http("GET", images.PAGE_PATH)[2].decode())

    def test_image_answer_reports_the_failed_producer_or_list_save(self) -> None:
        _, producer, item = self.list_item()
        record = images.register(self.shot, "Check", self.owner_id(), "Phase check", list_item=item.id)
        token = images.request_token(images.console_token(self.root), record["id"])
        body = urlencode({"image": record["id"], "token": token, "feedback": "Too dark.", "action": "feedback"})
        with patch.object(the_list, "save_image_answer", side_effect=OSError("disk unavailable")):
            status, _, answer = self.http("POST", images.PAGE_PATH, body)
        self.assertEqual(status, 503)
        self.assertIn(f"Could not save the answer on {item.id}", answer.decode())
        self.assertNotIn("the owner did not get", answer.decode())
        self.assertEqual(self.sent, [])

        def send(_recipient: str, _sender: str, _message: str, *, key: str,
                 recipient_key: str, **_options: bool) -> None:
            self.assertTrue(key)
            if recipient_key == producer.id:
                raise RuntimeError("producer offline")

        with patch.object(change_page, "send_message", side_effect=send):
            status, _, answer = self.http("POST", images.PAGE_PATH, body)
        self.assertEqual(status, 503)
        self.assertIn(producer.name, answer.decode())
        self.assertNotIn("the owner did not get", answer.decode())

    def test_answer_to_an_already_deleted_picture_reaches_its_owner_and_list(self) -> None:
        keeper, producer, item = self.list_item()
        record = images.register(self.shot, "Check", self.owner_id(), "Phase check", list_item=item.id)
        token = images.request_token(images.console_token(self.root), record["id"])
        images.delete(self.root, record["id"])
        words = "Keep the title.\nUse a darker border."
        body = urlencode({"image": record["id"], "token": token, "feedback": words, "action": "feedback",
                          "feedback_round": images.feedback_round(set())})
        status, _, answer = self.http("POST", images.PAGE_PATH, body)
        self.assertEqual(status, 200)
        self.assertNotIn("notice", answer.decode())
        saved = the_list.load(keeper.id, item.id)
        self.assertIs(saved.state, the_list.ItemState.WORKING)
        self.assertIsInstance(saved.log[-1].what, str)
        self.assertIn(words, cast(str, saved.log[-1].what))
        self.assertEqual([recipient for recipient, _, _ in self.sent],
                         [f"session:{self.owner.current_session}" if self.owner is not None else "",
                          f"session:{producer.current_session}"])
        for _, _, message in self.sent:
            self.assertIn(words, message)
            self.assertIn("Show the user a new picture unless the feedback asks you to skip it.", message.splitlines())

    def test_held_linked_picture_answer_can_be_undone_or_released_once(self) -> None:
        keeper, producer, item = self.list_item()
        record = images.register(self.shot, "Check", self.owner_id(), "Phase check", list_item=item.id)
        identity = record["id"]
        images.delete(self.root, identity)
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode({"image": identity, "token": token, "action": "feedback", "feedback": "Keep the title."})
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")

        def hold() -> str:
            status, _, answer = self.http("POST", images.PAGE_PATH, body, held=True)
            self.assertEqual(status, 202, answer)
            saved = cast(dict[str, str], json.loads(answer))
            self.assertEqual(the_list.load(keeper.id, item.id), item)
            self.assertEqual(self.sent, [])
            return f"{send_hold.HOLD_PATH}/{saved['hold']}"

        undone = hold()
        self.assertEqual(self.http("POST", undone + "/undo")[0], 200)
        self.assertEqual(self.http("GET", undone)[0], 404)
        released = hold()
        self.assertEqual(self.http("POST", released + "/send")[0], 200)
        status, _, answer = self.http("GET", released)
        self.assertEqual(status, 200, answer)
        self.assertNotIn(b"notice", answer)
        self.assertEqual(self.http("GET", released)[2], answer)
        saved = the_list.load(keeper.id, item.id)
        self.assertIs(saved.state, the_list.ItemState.WORKING)
        self.assertEqual(sum(isinstance(entry.what, str) and "Keep the title." in entry.what
                             for entry in saved.log), 1)
        self.assertEqual(len(self.sent), 2)

        picture = images.register(self.shot, "Check the held route", self.owner_id(), "Phase check", list_item=item.id)
        words = "Keep the notes."
        picture_token = images.request_token(images.console_token(self.root), picture["id"])
        held_body = urlencode({"image": picture["id"], "token": picture_token, "action": "feedback",
                               "feedback": words, "producer": producer.id,
                               "recipients": json.dumps([self.owner_id(), producer.id]),
                               "feedback_round": images.feedback_round(set())})
        status, _, response = self.http("POST", images.PAGE_PATH, held_body, held=True)
        self.assertEqual(status, 202, response)
        receipt = cast(dict[str, str], json.loads(response))
        hold_path = f"{send_hold.HOLD_PATH}/{receipt['hold']}"
        calls: list[tuple[str, str]] = []

        def send(_target: str, _sender: str, message: str, *, key: str, recipient_key: str, **_options: bool) -> None:
            calls.append((recipient_key, key))
            self.assertIn(words, message)
            if recipient_key == producer.id:
                raise RuntimeError("The producer is offline.")

        with patch.object(change_page, "send_message", side_effect=send):
            self.assertEqual(self.http("POST", images.PAGE_PATH, held_body)[0], 503)
            before_release = calls.copy()
            self.assertEqual([recipient for recipient, _ in before_release], [self.owner_id(), *([producer.id] * 3)])
            self.assertEqual(self.http("POST", hold_path + "/send")[0], 200)
            status, _, response = self.http("GET", hold_path)
            self.assertEqual(status, 400, response)
            self.assertIn(b"The receivers changed.", response)
            self.assertEqual(calls, before_release)

    def test_reload_shows_the_saved_answer_and_retries_only_the_missing_recipient(self) -> None:
        keeper, producer, item = self.list_item()
        record = images.register(self.shot, "Check <the> rows", self.owner_id(), "Phase check",
                                 look_for=("Check <the> count.",), list_item=item.id)
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        images.delete(self.root, identity)
        name = "a" * 20 + ".png"
        path = "/srv/attachments/pasted/" + name
        words = f"Keep <this> & the title.\nUse a darker border.\nImage: {path}"
        body = urlencode({"image": identity, "token": token, "feedback": words, "action": "feedback"})
        calls: list[tuple[str, str]] = []
        online = False

        def send(_recipient: str, _sender: str, message: str, *, key: str,
                 recipient_key: str, **_options: bool) -> None:
            calls.append((recipient_key, key))
            self.assertIn(words, message)
            if recipient_key == producer.id and not online:
                raise RuntimeError("producer offline")

        with patch.object(change_page, "send_message", side_effect=send):
            self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 503)
            saved = the_list.load(keeper.id, item.id)
            key = calls[0][1]
            page = self.http("GET", images.PAGE_PATH)[2].decode()
            self.assertIn('<h2 class="image-title">Check &lt;the&gt; rows</h2>'
                          + '<ul class="image-look-for"><li>Check &lt;the&gt; count.</li></ul>', page)
            self.assertIn("Not sent yet", page)
            self.assertIn("Keep &lt;this&gt; &amp; the title.\nUse a darker border.", page)
            self.assertNotIn(path, page)
            self.assertIn(f'href="/console/pasted-image?name={name}"', page)
            self.assertIn(f'name="retry_key" value="{key}"', page)
            self.assertIn(">Retry</button>", page)
            button = re.search(r'<button[^>]+aria-label="Retry, ([^"]+)"[^>]+value="retry"', page)
            assert button is not None

            directory = images.images_root(self.root)
            legacy = image_store.read_answers(directory, identity)
            del legacy["attempts"][key]["words"]
            _ = legacy.pop("heading")
            image_store.write_answers(directory, legacy)
            legacy_page = self.http("GET", images.PAGE_PATH)[2].decode()
            self.assertIn("Keep &lt;this&gt; &amp; the title.", legacy_page)
            self.assertNotIn(path, legacy_page)
            self.assertIn(f'href="/console/pasted-image?name={name}"', legacy_page)
            self.assertIn(f'<h2 class="image-title">Removed picture {identity}</h2>', legacy_page)

            online = True
            retry = {"image": identity, "token": token, "action": "retry", "retry_key": key}
            shown = html.unescape(button[1])
            before = calls.copy()
            _ = staff.rename(producer.id, "renamed-producer")
            stale = {**retry, "receiver": shown, "recipients": json.dumps([producer.id])}
            self.assertEqual(self.http("POST", images.PAGE_PATH, urlencode(stale))[0], 400)
            self.assertEqual(calls, before)
            refreshed = self.http("GET", images.PAGE_PATH)[2].decode()
            button = re.search(r'<button[^>]+aria-label="Retry, ([^"]+)"[^>]+value="retry"', refreshed)
            assert button is not None
            shown = html.unescape(button[1])
            verified = {**stale, "receiver": shown}
            status, _, answer = self.http("POST", images.PAGE_PATH, urlencode(verified))
            self.assertEqual(status, 200, answer)
            self.assertNotIn(b"notice", answer)
            self.assertEqual(self.http("POST", images.PAGE_PATH, urlencode(retry))[0], 200)

        self.assertEqual(calls, [(self.owner_id(), key), *([(producer.id, key)] * 4)])
        delivered = staff.snapshot().by_id(staff.StaffId(calls[-1][0]))
        assert delivered is not None
        self.assertEqual(html.unescape(button[1]), delivered.name)
        self.assertEqual(the_list.load(keeper.id, item.id), saved)
        self.assertNotIn(key, self.http("GET", images.PAGE_PATH)[2].decode())
        _ = staff.rename(producer.id, producer.name)

        interrupted = images.register(self.shot, "Check the interrupted answer", self.owner_id(),
                                      "Phase check", list_item=item.id)
        images.delete(self.root, interrupted["id"])
        original_write = image_store.write_answers

        def fail_recipient_write(directory: Path, answers: image_store.ImageAnswers) -> None:
            if any(answer["recipients"] for answer in answers["attempts"].values()):
                raise OSError("The recipient write failed.")
            original_write(directory, answers)

        interrupted_token = images.request_token(images.console_token(self.root), interrupted["id"])
        interrupted_body = urlencode({"image": interrupted["id"], "token": interrupted_token,
                                      "action": "feedback", "feedback": words})
        with patch.object(image_store, "write_answers", side_effect=fail_recipient_write):
            self.assertEqual(self.http("POST", images.PAGE_PATH, interrupted_body)[0], 503)
        intent = image_store.read_answers(images.images_root(self.root), interrupted["id"])
        interrupted_key, = intent["attempts"]
        self.assertEqual(intent["attempts"][interrupted_key]["recipients"], [])
        _ = the_list.update(keeper.id, item.id, {"producer": keeper.id}, source="morty")

        _ = images.register(self.shot, "Another picture for the item", self.owner_id(), "Phase check", list_item=item.id)
        older = images.register(self.shot, "An older link", self.owner_id(), "Phase check", list_item=item.id)
        del older["list_keeper"]
        image_store.write_record(images.images_root(self.root) / older["id"], older)
        with patch.object(the_list, "load", wraps=the_list.load) as reads:
            page = self.http("GET", images.PAGE_PATH)[2].decode()
        reads.assert_called_once_with(keeper.id, item.id)
        pending = re.search(r'<button [^>]*aria-label="Retry, ([^"]+)"[^>]*value="retry"'
                            + r' data-image-answer-recipients="([^"]+)"', page)
        assert pending is not None
        fields = {"image": interrupted["id"], "token": interrupted_token, "action": "retry",
                  "retry_key": interrupted_key, "recipients": html.unescape(pending[2])}
        self.assertEqual(self.http("POST", images.PAGE_PATH, urlencode(fields))[0], 200)
        names = {f"session:{member.current_session}": member.name for member in staff.snapshot().rows}
        self.assertEqual(html.unescape(pending[1]), " and ".join(names[recipient] for recipient, _, _ in self.sent))
        self.assertEqual(html.unescape(pending[1]), f"shot-owner and {producer.name}")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the picture form")
    def test_removed_pictures_keep_saved_retries_and_unmatched_drafts(self) -> None:
        first, second = self.register("First shot"), self.register("Second shot")
        words = "Keep the title."
        image_name = "a" * 20 + ".png"
        attached_words = f"{words}\nImage: /srv/attachments/pasted/{image_name}"
        round_id = images.feedback_round(set())
        picture_ids = [first["id"], second["id"]]
        drafts: list[tuple[str, dict[str, str]]] = []
        with patch.object(change_page, "send_message", side_effect=RuntimeError("owner offline")):
            for record, sent_words, draft_action in ((first, attached_words, "feedback"), (second, words, "approved")):
                identity = record["id"]
                token = images.request_token(images.console_token(self.root), identity)
                body = urlencode({"image": identity, "token": token, "action": "feedback",
                                  "feedback": sent_words, "feedback_round": round_id})
                self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 503)
                if record is first:
                    images.delete(self.root, identity)
                drafts.append((identity, {"words": attached_words, "token": token, "round": round_id,
                                          "retryAction": draft_action, "retryRound": round_id}))
        seed = """<script>
if (!sessionStorage.getItem('probe-phase')) {
  sessionStorage.setItem('images.answer-drafts:' + location.pathname, JSON.stringify(DRAFTS));
}
</script>""".replace("DRAFTS", json.dumps(drafts))
        probe = r"""<script>
(async () => {
 const ids = IDS, failures = [];
 const draft = id => document.getElementById('feedback-' + id);
 const retry = id => [...document.querySelectorAll('button[value=retry]')]
   .find(button => button.form.elements.image.value === id);
 const check = (ok, text) => { if (!ok) failures.push(text); };
 const phase = sessionStorage.getItem('probe-phase');
 if (!phase) {
   check(ids.every(id => document.querySelectorAll('[data-removed-image="' + id +
         '"],[data-image="' + id + '"]').length === 1), 'Each picture has one card after deletion.');
   check(ids.every(id => !draft(id)), 'Removed pictures have no draft editor.');
   check(ids.every(id => retry(id)?.closest('[data-saved-image-answer]').textContent.includes('Keep the title.')),
         'Each saved attempt keeps its words and Retry.');
   const draftWords = () => new Map(JSON.parse(sessionStorage.getItem('images.answer-drafts:' + location.pathname) || '[]'));
   check(!draftWords().has(ids[0]), 'The saved attempt keeps the matching words.');
   const notice = document.querySelector('[data-image-draft-notice="'+ids[1]+'"]');
   check(notice?.querySelector('textarea').value === 'Keep the title.' && draftWords().has(ids[1]),
         'A different action leaves the draft in a notice.');
   check(notice?.querySelector('[data-paste-image-name]')?.dataset.pasteImageName === IMAGE_NAME &&
         draftWords().get(ids[1])?.words === ATTACHED_WORDS, 'The notice shows the preview and keeps the full draft.');
   for (const id of ids) {
     retry(id).click();
     for (let step = 0; step < 80 && retry(id); step++) {
       await new Promise(resolve => setTimeout(resolve, 50));
     }
     check(!retry(id), 'The confirmed retry leaves the page.');
   }
   check(ids.every(id => !draft(id)), 'Retry does not create an editor.');
   check(draftWords().has(ids[1]), 'Retry does not clear a draft for a different action.');
   document.querySelector('[data-image-draft-notice="'+ids[1]+'"] button')?.click();
   check(!draftWords().has(ids[1]), 'Discard clears the draft.');
   sessionStorage.setItem('probe-phase', JSON.stringify(failures));
   location.reload();
   return;
 }
 failures.push(...JSON.parse(phase));
 check(ids.every(id => !draft(id)) && !document.querySelector('[data-image-draft-notice]'),
       'The discarded draft stays clear after reload.');
 await fetch('/results', {method:'POST', body:JSON.stringify(failures)});
})().catch(error => fetch('/results', {method:'POST', body:JSON.stringify([String(error)])}));
</script>""".replace("IDS", json.dumps(picture_ids)).replace("IMAGE_NAME", json.dumps(image_name)).replace(
            "ATTACHED_WORDS", json.dumps(attached_words))
        results: list[list[str]] = []
        complete = threading.Event()
        fixture = self
        read_records = images.records
        deleted_during_read = threading.Event()

        def read_then_delete(root: Path, *, unavailable: set[str] | None = None) -> list[image_store.ImageRecord]:
            current = read_records(root, unavailable=unavailable)
            if not deleted_during_read.is_set():
                self.assertIn(second, current)
                images.delete(root, second["id"])
                deleted_during_read.set()
            return current

        class Probe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/complete":
                    _ = complete.wait(TEST_HANG_GUARD_SECS)
                    self.send_payload(204, "", b"")
                elif self.path == "/":
                    self.send_payload(200, "text/html", f'<iframe src="{images.PAGE_PATH}"></iframe>'
                                      .encode() + b'<img hidden src="/complete">')
                elif self.path.split("?", 1)[0] == images.PAGE_PATH:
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
                else:
                    self.send_payload(*fixture.http("POST", self.path, body))

            def send_payload(self, status: int, kind: str, payload: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.end_headers()
                _ = self.wfile.write(payload)

        with patch.object(images, "records", side_effect=read_then_delete):
            self.run_firefox(Probe, complete, release=complete.set)
        self.assertTrue(deleted_during_read.is_set())
        self.assertEqual(results, [[]])
        self.assertEqual(len(self.sent), 2)

    def test_retry_recovers_an_answer_after_an_interrupted_delete(self) -> None:
        record = self.register()
        identity = record["id"]
        token = images.request_token(images.console_token(self.root), identity)
        body = urlencode({"image": identity, "token": token, "action": "feedback", "feedback": "Keep the title."})
        with patch.object(change_page, "send_message", side_effect=RuntimeError("owner offline")):
            self.assertEqual(self.http("POST", images.PAGE_PATH, body)[0], 503)

        def stop_delete(folder: Path) -> None:
            (folder / image_store.RECORD).unlink()
            raise OSError("Delete stopped.")

        with patch.object(shutil, "rmtree", side_effect=stop_delete):
            with self.assertRaisesRegex(OSError, "Delete stopped"):
                images.delete(self.root, identity)
        directory = images.images_root(self.root)
        self.assertTrue((directory / identity).is_dir())
        key, = image_store.read_answers(directory, identity)["attempts"]
        page = self.http("GET", images.PAGE_PATH)[2].decode()
        self.assertIn(f"Removed picture {identity}", page)
        self.assertIn(f'name="retry_key" value="{key}"', page)
        self.assertIn("Keep the title.", page)
        retry = urlencode({"image": identity, "token": token, "action": "retry", "retry_key": key})
        self.assertEqual(self.http("POST", images.PAGE_PATH, retry)[0], 200)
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
