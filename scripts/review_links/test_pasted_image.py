"""Tests for images pasted into console words boxes (List 707)."""
from __future__ import annotations

import base64
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links import page_frame, pasted_image, review_link, review_submissions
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
        setup = ("<script>const realFetch=window.fetch.bind(window);const posts=[];let reply,started;"
                 + "window.fetch=(url,options)=>{if(url!=='" + pasted_image.PATH + "') return realFetch(url,options);"
                 + "posts.push(JSON.parse(options.body));"
                 + "started();return new Promise(resolve=>{reply=resolve;});};</script>")
        probe = r"""<form id="form"><textarea id="words" name="words" data-paste-image>Look at this.</textarea></form>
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
 const upload = async () => {
  const request = new Promise(resolve => { started = resolve; });
  paste(words, png);
  const local = words.nextElementSibling.querySelector('[data-upload="pending"] img');
  check(local?.src.startsWith('blob:') && local.getClientRects().length, 'the local image appears at the paste');
  await request;
 };
 await upload();
 const sends=[],pictures=[];
 const uploadFetch=window.fetch;
 window.fetch=async(url,options)=>{
  if(url==='/answer'){
   const rows=JSON.parse(decodeURIComponent(options.headers.get('X-Save-Pictures')));
   sends.push({rows,words:new URLSearchParams(options.body).get('words')});
   return Response.json({saved:true});
  }
  if(url.endsWith('/confirm')) return Response.json({});
  if(url.startsWith('/console/save-picture?')){
   pictures.push({id:new URL(url,location.href).searchParams.get('id'),bytes:new Uint8Array(options.body)});
   return Response.json({result:'stored'});
  }
  return uploadFetch(url,options);
 };
 let sent;
 const finish=async()=>{
  await sent;
  while(saveOutbox.active.size) await new Promise(requestAnimationFrame);
 };
 words.form.addEventListener('submit',event=>{
  event.preventDefault();
  sent=heldFetch('/answer',{method:'POST',body:new URLSearchParams(new FormData(words.form))});
 });
 words.form.requestSubmit();
 check(sends.length===1 && sends[0].words==='Look at this.','Send starts while the upload is pending.');
 await finish();
 check(sends[0].rows.length===1 && pictures.length===1 && pictures[0].id===sends[0].rows[0].id &&
       btoa(String.fromCharCode(...pictures[0].bytes))==='__PNG__','The outbox sends the picture with its original bytes.');
 reply(Response.json({path:'__PATH__'}));
 words.value='';
 words.value='Look at this.';
 await upload();
 const saved = new Promise(resolve => words.addEventListener('input', resolve, {once:true}));
 reply(Response.json({path:'__PATH__'}));
 await saved;
 await new Promise(requestAnimationFrame);
 check(sends.length===1 && pictures.length===1,'The old upload did not send the words or picture twice.');
 check(words.value === 'Look at this.\nImage: __PATH__\n', 'the box value gets one image line: ' + JSON.stringify(words.value));
 check(words.textLength === 'Look at this.'.length, 'the box shows only the words (List 2553)');
 check(new FormData(document.getElementById('form')).get('words') === words.value, 'a form send takes the image line');
 const drawn = document.getElementById('drawn');
 check(drawn.textLength === 'Seen'.length && drawn.value === 'Seen\nImage: __PATH__\n' &&
       !drawn.nextElementSibling.hidden, 'a box drawn with an image line shows its words and a preview');
 check(posts.length === 2 && posts[0].media_type === 'image/png' && posts[0].base64_data === '__PNG__',
       'the image goes to the server once');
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
 check(title.value === '' && posts.length === 2, 'a box without the mark takes no image');
 paste(words, new File(['x'], 'a.bmp', {type: 'image/bmp'}));
 await new Promise(r => setTimeout(r, 50));
 check(previews.nextElementSibling.textContent === 'Paste PNG, JPEG, GIF or WebP images.', 'a BMP is refused');
 const deleter = previews.querySelector('.paste-image-remove');
 check(deleter?.getAttribute('aria-label') === 'Delete image', 'each preview has a delete control');
 const before = inputs;
 deleter?.click();
 check(words.value === 'Look at this.', 'delete removes the image line: ' + JSON.stringify(words.value));
 check(inputs > before && previews.hidden && !previews.children.length, 'delete hides the preview');
 await upload();
 const failed = new Promise(resolve => {
  const observer = new MutationObserver(() => { observer.disconnect(); resolve(); });
  observer.observe(previews, {attributes:true, subtree:true, attributeFilter:['data-upload']});
 });
 reply(Response.json({error:'Upload refused.'}, {status:400}));
 await failed;
 check(previews.querySelector('[data-upload="failed"]')?.textContent.includes('Upload refused.') &&
       words.value === 'Look at this.', 'a failed preview keeps the words and shows the reason');
 words.form.requestSubmit();
 await finish();
 check(sends.length===2 && sends[1].words==='Look at this.' && sends[1].rows.length===2 &&
       pictures.length===3,'The refused and failed pictures leave the words intact.');
 const revoked=[],revoke=URL.revokeObjectURL;
 URL.revokeObjectURL=url=>{revoked.push(url);revoke(url);};
 const blob=previews.querySelector('img').src;
 const failedTile=previews.querySelector('[data-upload]');
 failedTile.remove();
 await new Promise(requestAnimationFrame);
 check(revoked.includes(blob),'removing the failed preview releases the object URL');
 URL.revokeObjectURL=revoke;
 words.value = 'Again\nImage: __PATH__\n';
 words.dispatchEvent(new Event('input', {bubbles: true}));
 check(!previews.hidden && words.textLength === 'Again'.length, 'a set image line shows its preview, not its path');
 words.value = '';
 await new Promise(r => setTimeout(r, 1200));
 check(previews.hidden && !previews.children.length, 'a cleared box hides its previews');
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
