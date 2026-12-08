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
    def test_a_paste_adds_the_image_line_and_a_preview_that_zooms_and_deletes(self) -> None:
        path = "/srv/attachments/pasted/" + "a" * 20 + ".png"
        setup = ("<script>const realFetch=window.fetch.bind(window);const posts=[];let rejectUpload=false;"
                 + "window.fetch=(url,options)=>{if(url!=='" + pasted_image.PATH + "') return realFetch(url,options);"
                 + "posts.push(JSON.parse(options.body));"
                 + "if(rejectUpload) return Promise.resolve(new Response("
                 + "JSON.stringify({error:'The image was not saved. Try again.'}),{status:503}));"
                 + "return Promise.resolve(new Response(JSON.stringify({path:'" + path + "'}),{status:200}));};</script>")
        probe = r"""<textarea id="words" data-paste-image>Look at this.</textarea><textarea id="title"></textarea>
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
 paste(words, png);
 for (let i = 0; i < 50 && !words.value.includes('Image:'); i++) await new Promise(r => setTimeout(r, 20));
 check(words.value === 'Look at this.\nImage: __PATH__\n', 'the box gets one image line: ' + JSON.stringify(words.value));
 check(posts.length === 1 && posts[0].media_type === 'image/png' && posts[0].base64_data === '__PNG__',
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
 check(title.value === '' && posts.length === 1, 'a box without the mark takes no image');
 paste(words, new File(['x'], 'a.bmp', {type: 'image/bmp'}));
 await new Promise(r => setTimeout(r, 50));
 check(previews.nextElementSibling.textContent === 'Paste PNG, JPEG, GIF or WebP images.', 'a BMP is refused');
 const deleter = previews.querySelector('.paste-image-remove');
 check(deleter?.getAttribute('aria-label') === 'Delete image', 'each preview has a delete control');
 const before = inputs;
 deleter?.click();
 check(words.value === 'Look at this.\n', 'delete removes the image line: ' + JSON.stringify(words.value));
 check(inputs > before && previews.hidden && !previews.children.length, 'delete hides the preview');
 words.value = 'Again\nImage: __PATH__\n';
 words.dispatchEvent(new Event('input', {bubbles: true}));
 check(!previews.hidden, 'a typed image line shows its preview');
 words.value = '';
 await new Promise(r => setTimeout(r, 1200));
 check(previews.hidden && !previews.children.length, 'a cleared box hides its previews');
 rejectUpload = true;
 const idle = new Promise(resolve => document.addEventListener('paste-image-idle', resolve, {once:true}));
 paste(words, png);
 await idle;
 const error = words.parentElement.querySelector('.paste-image-error:last-child');
 check(error?.querySelector('span').textContent === 'shot.png: The image was not saved. Try again.',
       'a failed paste shows the file name and the server error');
 check([...error?.querySelectorAll('button') || []].map(button => button.textContent).join(',') === 'Retry,Delete image',
       'a failed paste shows Retry and Delete image');
 await fetch('/accounts', {method: 'POST', body: JSON.stringify(failures)});
})();</script>"""
        url = pasted_image.PATH + "?name=" + "a" * 20 + ".png"
        probe = (probe.replace("__PNG__", base64.b64encode(PNG).decode()).replace("__PATH__", path)
                 .replace("__URL__", url))
        page = ("<!doctype html><html><head>" + setup + "</head><body>" + probe + "</body></html>").encode()
        self.assertEqual(firefox_probe_results(page_frame.with_zoom(pasted_image.with_assets(page))), [[]])


if __name__ == "__main__":
    _ = unittest.main()
