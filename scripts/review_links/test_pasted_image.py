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

from scripts.build_queue import memory_feed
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
        for words in (b"", b"window.pasteImageReady &lt;script data-console-pasted-image&gt;"):
            with self.subTest(words=words):
                page = b"<html><head><title>x</title></head><body><p>" + words + b"</p></body></html>"
                once = pasted_image.with_assets(page)
                self.assertEqual(once.count(b"<script data-console-pasted-image>"), 1)
                head, body = once.split(b"</head>", 1)
                self.assertEqual(head.count(b"window.pasteImageReady"), 2)
                self.assertLess(once.index(b"window.pasteImageReady"), once.index(b"</head>"))
                self.assertIn(b"<p>" + words + b"</p>", body)
                self.assertEqual(pasted_image.with_assets(once), once)
        self.assertEqual(pasted_image.with_assets(b"<p>fragment</p>"), b"<p>fragment</p>")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the paste behavior")
    def test_a_paste_adds_the_image_line_and_a_preview_that_zooms_and_deletes(self) -> None:
        path = "/srv/attachments/pasted/" + "a" * 20 + ".png"
        setup = ("<script>const realFetch=window.fetch.bind(window);const posts=[];"
                 + "window.fetch=(url,options)=>{if(url!=='" + pasted_image.PATH + "') return realFetch(url,options);"
                 + "posts.push(JSON.parse(options.body));"
                 + "return Promise.resolve(new Response(JSON.stringify({path:'" + path + "'}),{status:200}));};</script>")
        probe = r"""<form id="review"><textarea id="words" name="feedback" data-paste-image>Look at this.</textarea></form>
<textarea id="title"></textarea>
<form id="studio"><textarea name="words" data-paste-image>Check the image.</textarea>
<textarea data-studio-schedule data-paste-image>Start this work.</textarea></form>
<form id="mockups"><textarea name="feedback" data-paste-image>Check the image.</textarea></form>
<form id="questions"><textarea name="feedback" data-paste-image>Check the answer.</textarea></form>
<form id="builds">__BUILDS_WORDS__</form>
<script>(async () => {
 const failures = [], check = (ok, text) => { if (!ok) failures.push(text); };
 const builds = document.getElementById('kill-words');
 builds.value = 'Check the run.';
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
 for (let i = 0; i < 50 && !words.nextElementSibling?.querySelector('img'); i++) await new Promise(r => setTimeout(r, 20));
 const sentReviewWords = () => new FormData(words.form).get('feedback');
 check(words.value === 'Look at this.', 'Review shows only the words: ' + JSON.stringify(words.value));
 check(sentReviewWords()?.trimEnd() === 'Look at this.\nImage: __PATH__', 'Review sends one image line');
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
 const waiting = document.createElement('div');
 waiting.innerHTML = window.pasteImageWords.render('Check the legend.\nImage: __CODE_PATH__', text => text);
 document.body.append(waiting);
 for (const [name, previewLink] of [['Editor', link], ['Waiting reason', waiting.querySelector('a')]]) {
  previewLink?.click();
  check(zoom?.open && zoom.querySelector('img').src === previewLink?.href && level() === 'Fit',
        name + ': a click opens the shared zoom at Fit');
  press('+');
  check(level() === '1.5×', name + ': the + key magnifies one step');
  press('-');
  check(level() === 'Fit', name + ': the - key makes it smaller');
  press('Escape');
  check(!zoom?.open && document.activeElement === previewLink, name + ': Escape returns focus to the preview');
 }
 waiting.remove();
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
 check(sentReviewWords() === 'Look at this.', 'Review deletes only the image line');
 check(inputs > before && previews.hidden && !previews.children.length, 'delete hides the preview');
 const clearCases = [
  ['shared write', () => window.pasteImageWords.write(words, ''), 'Again\n'],
  ['direct assignment', () => { words.value = ''; }, 'Again\n'],
  ['direct assignment of an image-only draft', () => { words.value = ''; }, ''],
 ];
 for (const [name, clear, text] of clearCases) {
  words.value = text + 'Image: __PATH__\n';
  words.dispatchEvent(new Event('input', {bubbles: true}));
  check(!previews.hidden, name + ': a typed image line shows its preview');
  clear();
  check(previews.hidden && !previews.children.length && sentReviewWords() === '',
        name + ': clearing removes the preview and the image line');
 }
 const buildsPayload = () => ({words: window.pasteImageWords.read($("kill-words"))});
 function $(id) { return document.getElementById(id); }
 const boxes = [
  ['Studio item', $('studio').elements.words, box => new FormData(box.form).get('words')],
  ['Studio schedule', document.querySelector('[data-studio-schedule]'), box => window.pasteImageWords.read(box)],
  ['Mockups', $('mockups').elements.feedback, box => new FormData(box.form).get('feedback')],
  ['Questions', $('questions').elements.feedback, box => new FormData(box.form).get('feedback')],
  ['Builds', $('kill-words'), () => buildsPayload().words],
  ['Review fenced code', words, sentReviewWords, 'Example:\n```text\nImage: __CODE_PATH__\n```'],
 ];
 for (const [page, box, sendWords, example] of boxes) {
  if (example) {
   window.pasteImageWords.write(box, example);
   check(box.value === example && sendWords(box) === example &&
         !box.nextElementSibling?.querySelector('img'), page + ' restores the code without a preview');
   window.pasteImageWords.write(box, '');
   const openExample = example.slice(0, -4);
   box.value = openExample;
   box.dispatchEvent(new Event('input', {bubbles: true}));
   check(box.value === openExample, page + ' keeps the code while the user types the closing fence');
   box.value += example.slice(-4);
   box.dispatchEvent(new Event('input', {bubbles: true}));
   check(box.value === example && sendWords(box) === example &&
         !box.nextElementSibling?.querySelector('img'), page + ' keeps typed code without a preview');
  }
  const ownWords = box.value;
  paste(box, png);
  for (let i = 0; i < 50 && !box.nextElementSibling?.querySelector('img[src="__URL__"]'); i++) await new Promise(r => setTimeout(r, 20));
  check(box.value === (example ?? ownWords), page + ' shows only the words: ' + JSON.stringify(box.value));
  const group = box.nextElementSibling;
  check(group?.querySelector('a[data-image-zoom] img')?.getAttribute('src') === '__URL__', page + ' shows the shared preview');
  const draft = sendWords(box);
  check(draft?.trimEnd() === (example ?? ownWords) + '\nImage: __PATH__', page + ' sends the image line with the words');
  if (draft) {
   window.pasteImageWords.write(box, draft);
   check(box.value === (example ?? ownWords) && sendWords(box) === draft, page + ' restores the preview and the original payload');
  }
  if (example) {
   const openExample = example.slice(0, -4);
   box.value = openExample;
   box.dispatchEvent(new Event('input', {bubbles: true}));
   const storage = window.pasteImageWords.draftStorage('unfinished-code-test');
   const edited = sendWords(box);
   storage.save('review', edited, edited);
   window.pasteImageWords.write(box, '');
   const restored = storage.restore().find(([key]) => key === 'review')?.[1];
   if (restored) window.pasteImageWords.write(box, restored);
   check(box.value === openExample && group?.querySelectorAll('img').length === 1 &&
         group?.querySelector('img')?.getAttribute('src') === '__URL__' && sendWords(box) === edited,
         page + ': the unfinished draft restores the code and one attachment');
   storage.remove('review');
   if (draft) window.pasteImageWords.write(box, draft);
  }
  group?.querySelector('.paste-image-remove')?.click();
  check(sendWords(box) === (example ?? ownWords), page + ' deletes only the image line');
 }
 await fetch('/accounts', {method: 'POST', body: JSON.stringify(failures)});
})();</script>"""
        url = pasted_image.PATH + "?name=" + "a" * 20 + ".png"
        code_path = "/srv/attachments/pasted/" + "b" * 20 + ".png"
        builds = (Path(__file__).parents[1] / "build_queue" / "memory_live.html").read_text(encoding="utf-8")
        start = builds.index('<textarea id="kill-words"')
        end = builds.index("</textarea>", start) + len("</textarea>")
        probe = (probe.replace("__PNG__", base64.b64encode(PNG).decode()).replace("__PATH__", path)
                 .replace("__CODE_PATH__", code_path).replace("__BUILDS_WORDS__", builds[start:end])
                 .replace("__URL__", url))
        page = ("<!doctype html><html><head>" + setup + "</head><body>" + probe + "</body></html>").encode()
        with self.subTest(page="Shared paste boxes"):
            self.assertEqual(firefox_probe_results(page_frame.with_zoom(pasted_image.with_assets(page))), [[]])
        with self.subTest(page="Builds Kill reload"):
            self.check_builds_reload(setup, path, url)

    def check_builds_reload(self, setup: str, path: str, url: str) -> None:
        with patch.dict(os.environ, {"USER_ZONE": "America/New_York"}):
            page = memory_feed.page_document(60)
        probe = r"""<script>
(async () => {
 const failures=[], check=(ok, text)=>{ if (!ok) failures.push(text); };
 const box=$('kill-words'), dialog=$('kill-dialog'), reloadKey='kill-reload-proof';
 const restored=sessionStorage.getItem(reloadKey);
 const words='Words before reload.', sent=words+'\nImage: __PATH__';
 const draft=()=>window.pasteImageWords.read(box);
 const preview=()=>box.nextElementSibling?.querySelector('img')?.getAttribute('src');
 const report=()=>fetch('/results', {method:'POST',body:JSON.stringify(failures)});
 const row=document.createElement('table');
 row.innerHTML='<tr><td data-kill-ref="proof"><button class="kill-run" type="button">Kill</button></td></tr>';
 document.body.append(row);
 const open=(reference='proof')=>{
  row.querySelector('td').dataset.killRef=reference;
  latest={walk:[],outside_queue:[{kill_ref:reference,age_seconds:5}]};
  killInfo={offers:{[reference]:{step:'Fixture',pid:900,message:'Fixture only.'}},token:'fixture'};
  row.querySelector('button').click();
  check(dialog.open, 'The Kill confirmation opens.');
 };
 const pasteImage=()=>{
  const clipboard=new DataTransfer();
  clipboard.items.add(new File(['fixture'], 'proof.png', {type:'image/png'}));
  const paste=new ClipboardEvent('paste',{bubbles:true,cancelable:true});
  Object.defineProperty(paste,'clipboardData',{value:clipboard});
  box.dispatchEvent(paste);
 };
 try {
  if (restored!==null) {
   failures.push(...JSON.parse(restored));
   check(performance.getEntriesByType('navigation')[0].type==='reload', 'Builds performs a full reload.');
   check(!dialog.open, 'A reload leaves the confirmation closed.');
   check(box.value===words && draft()===sent && preview()==='__URL__',
         'Builds restores the words and image: '+JSON.stringify({words:box.value,draft:draft(),preview:preview()}));
   open();
   check(box.value===words && draft()===sent, 'Reopening the same run keeps the draft.');
   $('kill-cancel').click();
   open();
   check(box.value==='' && draft()==='', 'Cancel clears the draft for the next confirmation.');
   const fetchImage=window.fetch;
   const lateCases=[
    ['Cancel and open a different run',()=>{$('kill-cancel').click();open('other');}],
    ['Rewrite the same words',()=>window.pasteImageWords.write(box,words)],
    ['Clear by assigning an empty value',()=>{box.value='';}],
   ];
   for(const [name,reset] of lateCases){
    const started=posts.length;
    let release;
    window.fetch=async(url,options)=>{
     if(url!=='/console/pasted-image') return fetchImage(url,options);
     const reply=await fetchImage(url,options);
     const body=await reply.json();
     await new Promise(resolve=>{release=resolve;});
     return {ok:reply.ok,json:async()=>body};
    };
    window.pasteImageWords.write(box,words);
    pasteImage();
    for(let i=0;i<50 && !release;i++) await new Promise(resolve=>setTimeout(resolve,20));
    if(!release) throw new Error(name+': the upload did not start.');
    reset();
    const expected=box.value;
    release();
    await new Promise(resolve=>setTimeout(resolve,0));
    const saved=window.pasteImageWords.draftStorage('builds-kill').restore();
    check(posts.length===started+1 && draft()===expected && !preview() &&
          !saved.some(([,record])=>record.words.includes('__PATH__')),
          name+': the late upload reached the box or saved draft: '+JSON.stringify({draft:draft(),saved}));
    window.fetch=fetchImage;
   }
   await report();
   return;
  }
  open();
  box.focus();
  document.execCommand('insertText',false,words);
  pasteImage();
  for (let i=0; i<50 && !preview(); i++) await new Promise(resolve=>setTimeout(resolve,20));
  check(box.value===words && draft()===sent && preview()==='__URL__',
        'Builds has the words and image before reload.');
  sessionStorage.setItem(reloadKey,JSON.stringify(failures));
  location.reload();
 } catch (error) {
  failures.push(String(error));
  await report();
 }
})();
</script>""".replace("__PATH__", path).replace("__URL__", url)
        page = page.replace('</head>', setup + '</head>', 1).replace('</body>', probe + '</body>', 1)
        self.assertEqual(firefox_probe_results(page_frame.with_zoom(pasted_image.with_assets(page.encode()))), [[]])


if __name__ == "__main__":
    _ = unittest.main()
