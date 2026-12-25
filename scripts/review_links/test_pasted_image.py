"""Tests for images pasted into console words boxes (List 707)."""
from __future__ import annotations

import base64
import html
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import delivery_state, staff, workflow
from scripts.review_links import change_browser, change_page, list_page, page_frame, pasted_image, review_link, review_page
from scripts.review_links import review_submissions, staff_names
from scripts.review_links.browser_test_support import firefox_probe_results

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg==")


def identify_png(extension: str, path: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess([extension, str(path)], 0, b"PNG\n", b"")


class PastedImageTests(unittest.TestCase):
    attachments: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = root / "config"
        settings.mkdir()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(settings)})))
        _ = write_config_fixture(conf.path("review_links"), "review_attachments_root=attachments\n")
        snapshot = root / "reviews"
        snapshot.mkdir()
        _ = self.enterContext(patch.object(review_link, "review_root", return_value=snapshot))
        _ = self.enterContext(patch.object(review_submissions, "_identify_image", side_effect=identify_png))
        self.attachments = root / "attachments"

    def test_a_pasted_image_is_saved_once_under_its_digest(self) -> None:
        data = base64.b64encode(PNG).decode()
        saved = review_submissions.save_pasted_image("image/png", data)
        self.assertEqual(saved.parent, self.attachments / "pasted")
        self.assertRegex(saved.name, r"^[0-9a-f]{20}\.png$")
        self.assertEqual(saved.read_bytes(), PNG)
        self.assertEqual(review_submissions.save_pasted_image("image/png", data), saved)
        self.assertEqual(review_submissions.pasted_image_file(saved.name), saved)
        self.assertEqual(review_submissions.save_picture_bytes("image/png", PNG), saved)

    def test_a_pasted_image_must_be_a_listed_type_that_matches_its_data(self) -> None:
        data = base64.b64encode(PNG).decode()
        with self.assertRaisesRegex(review_submissions.SubmissionError, "Paste PNG, JPEG, GIF or WebP"):
            _ = review_submissions.save_pasted_image("image/bmp", data)
        with self.assertRaisesRegex(review_submissions.SubmissionError, "is a PNG, not a GIF"):
            _ = review_submissions.save_pasted_image("image/gif", data)
        with self.assertRaisesRegex(review_submissions.SubmissionError, "invalid"):
            _ = review_submissions.save_pasted_image("image/png", "not base64!")
        self.assertFalse((self.attachments / "pasted").exists())

    def test_only_a_digest_name_reads_a_pasted_image(self) -> None:
        for name in ("../secret.png", "a.png", "0" * 20 + ".txt", "0" * 64 + ".png", "0" * 20 + ".png"):
            self.assertIsNone(review_submissions.pasted_image_file(name), name)

    @staticmethod
    def preview(name: str) -> str:
        url = f"/console/pasted-image?name={name}"
        return (f'<a href="{url}" target="_blank" rel="noopener" data-image-zoom title="Magnify">'
                + f'<img src="{url}" alt="Pasted image" loading="lazy"></a>')

    def test_saved_words_show_the_picture_and_no_image_line(self) -> None:
        saved = review_submissions.save_picture_bytes("image/png", PNG)
        line, picture = f"Image: {saved}", self.preview(saved.name)
        missing = '<span class="saved-picture-missing">Picture not found</span>'
        for words, text, shown in (
            # The two forms that the old saved questions have.
            (f"{line}\n\nthis whole area is shaded \n\nwhy?", "this whole area is shaded \n\nwhy?", picture),
            (f"L7 & L8.\n{line}\nCheck it.", "L7 &amp; L8.\nCheck it.", picture),
            (f"First.\n\n{line}\n\nSecond.", "First.\n\nSecond.", picture),
            (f"Both.\r\n{line}\r\n{line}\n", "Both.", picture * 2),
            (line, "", picture),
            (f"Image:\nPicture 1 (shot (2).png) {saved}", "", picture),
            (f"Why?\nPicture 1 (a.png) {saved}\nPicture 2 (b.png) {saved}", "Why?", picture * 2),
            (f"Lost.\nImage: /old/pasted/{'0' * 20}.png", "Lost.", missing),
        ):
            with self.subTest(words=words):
                self.assertEqual(pasted_image.render_words(words, html.escape),
                                 f'{text}<span class="saved-pictures">{shown}</span>')

    def test_code_blocks_and_other_paths_stay_as_text(self) -> None:
        path = review_submissions.save_picture_bytes("image/png", PNG)
        for words in (
            f"```\nImage: {path}\n```", f"`Image: {path}`", str(path), f"See {path}",
            f"Image: https://example.invalid/pasted/{path.name}", "Image: /tmp/pasted/notes.png", f"Image: /tmp/{path.name}",
        ):
            with self.subTest(words=words):
                self.assertEqual(pasted_image.render_words(words, html.escape), html.escape(words))
                self.assertEqual(pasted_image.render_joined_words(words, html.escape), html.escape(words))

    def test_each_page_shows_the_picture_of_saved_words(self) -> None:
        saved = review_submissions.save_picture_bytes("image/png", PNG)
        words = f"See this.\nImage: {saved}"
        joined = " ".join(words.split())
        # An older record keeps the follow-up on one line. The Waiting reason is always on one line.
        for shown in (
            change_browser.followup_sections({"text": "Which side?", "since": "2026-12-01T10:00", "followups": [{"followup": joined, "reply": words}]}),
            change_browser.answer_html(words), change_page.question_html(delivery_state.AnsweredQuestion("Q1", words, words)),
            list_page.item_text_html(words), list_page.item_text_html(words, paragraphs=True),
            review_page.waiting_reason_html(joined),
        ):
            with self.subTest(shown=shown):
                self.assertIn("See this.", shown)
                self.assertIn(self.preview(saved.name), shown)
                self.assertNotIn("Image: ", shown)
                self.assertNotIn(str(saved), shown)
        self.assertEqual(pasted_image.without_images(f"See this. Image: {saved} Fix it."), "See this.\nFix it.")
        later = f"Image:\nPicture 1 (shot (2).png) {saved}"
        self.assertEqual(pasted_image.without_images(later), "")
        self.assertEqual(review_page.waiting_reason_html(" ".join(later.split())), review_page.waiting_reason_html(f"Image: {saved}"))

    def test_the_marker_of_a_picture_only_question_never_shows(self) -> None:
        picture = '<span class="saved-pictures">Picture</span>'
        for words, shown in (("Image:", picture), ("Image: \n", picture),
                             ("Image:\nPicture 1 (a.png) The picture exceeds 5 bytes.", "Picture 1 (a.png) The picture exceeds 5 bytes.")):
            with self.subTest(words=words):
                self.assertEqual(pasted_image.render_words(words, html.escape), shown)
                self.assertEqual(pasted_image.render_joined_words(words, html.escape), shown)
        self.assertEqual(pasted_image.without_images("Image:"), "")

    def test_the_marker_after_a_label_or_a_heading_never_shows(self) -> None:
        picture = '<span class="saved-pictures">Picture</span>'
        for words, shown in (("Gate: Move it.\nImage:", "Gate: Move it." + picture), ("question: Image:", "question:" + picture),
                             ("Not fixed: Image: Picture 1 (a.png) No space.", "Not fixed:\nPicture 1 (a.png) No space."),
                             ("Use the word Image: here.", "Use the word Image: here."), ("What is Image:", "What is Image:"),
                             ("```\nImage:\n```", "```\nImage:\n```")):
            with self.subTest(words=words):
                self.assertEqual(pasted_image.render_joined_words(words, html.escape), shown)

    def test_the_latest_status_after_not_fixed_shows_the_picture(self) -> None:
        saved = review_submissions.save_picture_bytes("image/png", PNG)
        shown = list_page.field_html("latest_status", f"Not fixed: Image: {saved}", datetime.now(UTC),
                                     staff_names.StaffNames(staff.StaffSnapshot(())), definition=workflow.FIXED)
        self.assertNotIn(str(saved), shown)
        self.assertIn(self.preview(saved.name), shown)

    def test_a_picture_after_an_open_fence_shows(self) -> None:
        saved = review_submissions.save_picture_bytes("image/png", PNG)
        shown = pasted_image.render_words(f"```text\nImage: {saved}", html.escape)
        self.assertEqual(shown, f'```text<span class="saved-pictures">{self.preview(saved.name)}</span>')

    def test_assets_are_added_once_before_the_head_ends(self) -> None:
        page = b"<html><head><title>x</title></head><body></body></html>"
        once = pasted_image.with_assets(page)
        self.assertEqual(once.count(b"window.pasteImageReady"), 2)
        self.assertLess(once.index(b"window.pasteImageReady"), once.index(b"</head>"))
        self.assertEqual(pasted_image.with_assets(once), once)
        self.assertEqual(pasted_image.with_assets(b"<p>fragment</p>"), b"<p>fragment</p>")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the paste behavior")
    def test_a_paste_shows_a_preview_and_keeps_the_image_line_out_of_the_words(self) -> None:
        path = "/srv/attachments/pasted/" + "a" * 20 + ".png"
        setup = """<script>const realFetch=window.fetch.bind(window), posts=[];
window.fetch=(url,options)=>{
 if(url!=='/console/pasted-image') return realFetch(url,options);
 posts.push(options.body);
 return window.savePasted ? window.savePasted(options) : Response.json({}, {status:400});
};</script>"""
        probe = r"""<form id="form"><textarea id="words" name="words" data-paste-image>Look at this.</textarea><textarea data-paste-image id="schedule">Later</textarea></form>
<textarea id="title"></textarea><textarea id="drawn" data-paste-image>Seen
Image: __PATH__
</textarea>
<script>(async () => {
 const failures = [], check = (ok, text) => { if (!ok) failures.push(text); };
 const paste = (box, file) => {
  const data = new DataTransfer(); data.items.add(file);
  box.focus(); box.setSelectionRange(box.value.length, box.value.length);
  const event = new ClipboardEvent('paste', {bubbles: true, cancelable: true});
  Object.defineProperty(event, 'clipboardData', {value: data});
  box.dispatchEvent(event);
 };
 const words = document.getElementById('words'), title = document.getElementById('title');
 const png = new File([Uint8Array.from(atob('__PNG__'), c => c.charCodeAt(0))], 'shot.png', {type: 'image/png'});
 let inputs = 0; words.addEventListener('input', () => inputs++);
 const upload = () => {
  paste(words, png);
  const local = words.nextElementSibling.querySelector('[data-upload="pending"] img');
  check(local?.src.startsWith('blob:') && local.getClientRects().length, 'the local image appears at the paste');
 };
 const reads=[], read=File.prototype.arrayBuffer;
 File.prototype.arrayBuffer=function(){reads.push(this.name);return read.call(this);};
 upload();
 const sends=[],pictures=[], failuresReported=[];
 addEventListener('console-save-failed',event=>failuresReported.push(event.detail));
 const uploadFetch=window.fetch;
 window.fetch=async(url,options)=>{
  if(url==='/answer'){
   const headers=new Headers(options.headers);
   sends.push({count:headers.get('X-Save-Pictures'),id:headers.get('X-Undo-Request'),words:new URLSearchParams(options.body).get('words')});
   return Response.json({saved:true});
  }
  if(url.endsWith('/confirm')) return Response.json({});
  if(url.startsWith('/console/save-picture?')){
   const query=new URL(url,location.href).searchParams;
   pictures.push({hold:query.get('hold'),number:query.get('number'),name:query.get('name'),bytes:new Uint8Array(options.body)});
   if(query.get('name')==='a.bmp' && pictures.filter(row=>row.name==='a.bmp').length===1) return new Response('Forbidden',{status:403});
   return Response.json({result:'stored'});
  }
  return uploadFetch(url,options);
 };
 let sent;
 const finish=async()=>{
  await sent;
  while(saveOutbox.active.size) await new Promise(requestAnimationFrame);
 };
 const submit=(value,selection)=>heldFetch('/answer',{method:'POST',body:new URLSearchParams({words:value}),
  onRequestId:id=>stagePastedPictures(id,selection),onStored:stored=>{words.form.hidden=stored;}});
 words.form.addEventListener('submit',event=>{
  event.preventDefault();
  sent=submit(words.value,selectPastedPictures(words));
 });
 await new Promise(requestAnimationFrame);
 check(!reads.length && !pictures.length,'Paste leaves the file in the box.');
 words.form.requestSubmit();
 check(sends.length===1 && sends[0].words==='Look at this.' && !words.form.getClientRects().length &&
       !reads.length && !pictures.length,'The form leaves before a picture read.');
 await finish();
 check(sends[0].count==='1' && pictures.length===1 && pictures[0].hold===sends[0].id && pictures[0].number==='1' &&
       btoa(String.fromCharCode(...pictures[0].bytes))==='__PNG__','The outbox sends the picture with its original bytes.');
 words.form.hidden=false;
 check(!document.hasUnresolvedImagePaste(words),'The box releases the sent picture.');
 words.value='Look at this.\nImage: __PATH__\n';
 check(words.value === 'Look at this.\nImage: __PATH__\n', 'the box value gets one image line: ' + JSON.stringify(words.value));
 check(words.textLength === 'Look at this.'.length, 'the box shows only the words (List 2553)');
 check(new FormData(document.getElementById('form')).get('words') === words.value, 'a form send takes the image line');
 const drawn = document.getElementById('drawn');
 check(drawn.textLength === 'Seen'.length && drawn.value === 'Seen\nImage: __PATH__\n' &&
       !drawn.nextElementSibling.hidden, 'a box drawn with an image line shows its words and a preview');
 check(pictures.length===1,'The outbox sends the image once.');
 check(inputs >= 1, 'the box sends an input event');
 const previews = words.nextElementSibling;
 check(previews?.matches('[data-paste-image-previews]') && !previews.hidden, 'the preview row shows');
 const photo = previews?.querySelector('img');
 check(photo?.getAttribute('src') === '__URL__', 'the preview reads the saved image');
 const link = photo?.closest('a[data-image-zoom]');
 check(link?.getAttribute('href') === '__URL__' && link.target === '_blank', 'the preview links to the image');
 const zoom = document.querySelector('[data-image-zoom-dialog]');
 const level = () => zoom?.querySelector('[data-image-zoom-level]').textContent;
 const press = key => zoom?.dispatchEvent(new KeyboardEvent('keydown', {key, bubbles: true, cancelable: true}));
 link?.click();
 check(zoom?.open && zoom.querySelector('img').src === link?.href && level() === 'Fit',
       'a click opens the shared zoom at Fit');
 press('+');
 check(level() === '1.5×', 'the + key magnifies one step');
 press('-');
 check(level() === 'Fit', 'the - key makes it smaller');
 press('Escape');
 check(!zoom?.open && document.activeElement === link, 'Escape closes the zoom and returns focus to the preview');
 paste(title, png);
 await new Promise(r => setTimeout(r, 50));
 check(title.value === '' && !document.hasUnresolvedImagePaste(title) && pictures.length===1, 'a box without the mark takes no image');
 paste(words, new File(['x'], 'a.bmp', {type: 'image/bmp'}));
 await new Promise(r => setTimeout(r, 50));
 check(previews.nextElementSibling.textContent === 'Paste PNG, JPEG, GIF or WebP images.', 'a BMP is refused');
 const deleter = previews.querySelector('.paste-image-remove');
 check(deleter?.getAttribute('aria-label') === 'Delete image', 'each preview has a delete control');
 const before = inputs;
 deleter?.click();
 check(words.value === 'Look at this.', 'delete removes the image line: ' + JSON.stringify(words.value));
 check(inputs > before && previews.hidden && !previews.children.length, 'delete hides the preview');
 upload();
 const schedule=document.querySelector('#schedule');
 paste(schedule,new File(['later'],'s'.repeat(250),{type:'image/png'}));
 const choice=selectPastedPictures(schedule);
 await new Promise(requestAnimationFrame);
 sent=submit(schedule.value,choice);
 await finish();
 check(sends[1].count==='1' && pictures.length===2 && pictures[1].name==='s'.repeat(200) &&
       pictures[1].hold===sends[1].id && document.hasUnresolvedImagePaste(words),'The scope choice keeps only the schedule picture.');
 words.form.hidden=false;
 words.form.requestSubmit();
 await finish();
 check(sends.length===3 && sends[2].words==='Look at this.' && sends[2].count==='2' &&
       pictures.length===5 && pictures.slice(2).every(row=>row.hold===sends[2].id) &&
       pictures.slice(2).map(row=>row.number).sort().join()==='1,2,2' && pictures[4].name==='a.bmp' && !failuresReported.length,
       'A refused picture goes again without a report.');
 words.form.hidden=false;
 words.form.requestSubmit();
 await finish();
 check(sends[3].count===null && pictures.length===5,'A second message has no old pictures.');
 words.form.hidden=false;
 upload();
 const revoked=[],revoke=URL.revokeObjectURL;
 URL.revokeObjectURL=url=>{revoked.push(url);revoke(url);};
 const blob=previews.querySelector('img').src;
 previews.querySelector('[data-upload] .paste-image-remove').click();
 await new Promise(requestAnimationFrame);
 check(revoked.includes(blob),'removing the local preview releases the object URL');
 URL.revokeObjectURL=revoke;
 words.value = 'Again\nImage: __PATH__\n';
 words.dispatchEvent(new Event('input', {bubbles: true}));
 check(!previews.hidden && words.textLength === 'Again'.length, 'a set image line shows its preview, not its path');
 words.value = '';
 await new Promise(r => setTimeout(r, 1200));
 check(previews.hidden && !previews.children.length, 'a cleared box hides its previews');
 paste(words, new File(['x'], 'wrong.bmp', {type:'image/bmp'}));
 check(!words.value, 'A refused picture cannot supply the words.');
 words.value = '';
 upload();
 const batch = selectPastedPictures(words)();
 check(words.value === 'Image:' && !words.textLength, 'The submitted draft keeps its value during the save.');
 batch.restore();
 check(words.value === 'Image:' && !words.textLength && previews.querySelector('[data-upload=pending]'),
       'Undo restores the picture without showing the marker.');
 words.value = '';
 words.value = 'Image:';
 check(!words.textLength && !words.value, 'A restored draft has no marker without a picture.');
 const saved = '/srv/attachments/pasted/' + 'b'.repeat(20) + '.png';
 const stored = async () => { while (document.hasUnresolvedImagePaste(words)) await new Promise(requestAnimationFrame); };
 let draft = '';
 words.addEventListener('input', () => { draft = words.value; });
 window.savePasted = () => Response.json({path: saved});
 words.value = 'Keep this.';
 const stale = posts.length;
 upload();
 await stored();
 check(posts.length === stale + 1 && draft === 'Keep this.\nImage: ' + saved + '\n' && words.textLength === 'Keep this.'.length,
       'The draft gets the saved path before Send: ' + JSON.stringify(draft));
 words.value = draft;
 check(previews.querySelector('img')?.src.includes('b'.repeat(20)), 'A restored draft shows the picture.');
 words.setRangeText('\n\n', words.textLength, words.textLength, 'end');
 words.value = draft;
 check(words.textLength === 'Keep this.'.length + 2 && words.selectionStart === words.textLength && words.value === draft,
       'A restored draft keeps the line breaks that the user typed at the end.');
 words.value = 'Keep this.';
 upload();
 const early = words.value, choiceBeforeSave = selectPastedPictures(words);
 await stored();
 const late = choiceBeforeSave();
 check(early === 'Keep this.' && late.pictures[0] === png && words.value === early,
       'A selected picture stays with its send when the upload ends first.');
 words.value = '';
 schedule.value = '';
 title.setAttribute('data-paste-image', 'title');
 paste(title, new File(['x'], 'wrong.bmp', {type:'image/bmp'}));
 check(document.hasUnresolvedImagePaste(), 'A refused file with its box holds the page.');
 title.remove();
 check(!document.hasUnresolvedImagePaste(), 'A refused file without a box on the page holds a page reload.');
 await fetch('/accounts', {method: 'POST', body: JSON.stringify(failures)});
})();</script>"""
        url = pasted_image.PATH + "?name=" + "a" * 20 + ".png"
        probe = (probe.replace("__PNG__", base64.b64encode(PNG).decode()).replace("__PATH__", path)
                 .replace("__URL__", url))
        page = ("<!doctype html><html><head>" + setup + "<script>" + page_frame.HELD_SEND_SCRIPT
                + "</script></head><body>" + probe + "</body></html>").encode()
        self.assertEqual(firefox_probe_results(page_frame.with_zoom(pasted_image.with_assets(page))), [[]])


if __name__ == "__main__":
    _ = unittest.main()
