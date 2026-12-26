"""Paste an image into a console words box, and show the saved picture with the words.

The box shows local thumbnails. The server stores each picture after the paste, so a draft keeps its path.
The outbox sends a picture that has no path yet after the words.
Each page shows saved words with render_words. The saved words keep the path for the recipient.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable

from scripts.lib import conf
from scripts.review_links import new_item_dialog, page_frame, review_submissions, save_fault

PATH = "/console/pasted-image"
PICTURE_PATH = "/console/save-picture"
ATTRIBUTE = "data-paste-image"
LINE_PREFIX = "Image: "

_FOLDER = "/pasted/"
_NAME = r"[0-9a-f]{20}\.(?:png|jpeg|gif|webp)"
_FILE = rf"{_FOLDER}({_NAME})"
_FILE_IN_LINE = _FOLDER + _NAME
# The box writes the first form. The server writes the second form for a picture that arrives after the words.
_IMAGE_START = rf"(?:{LINE_PREFIX}|Picture [0-9]+ \([^\n]*?\) )(?=/)"
_IMAGE_LINE = re.compile(rf"{_IMAGE_START}[^\n]*{_FILE}\s*")
_PICTURE_START = re.compile(r"Picture [0-9]+ \(")
_IMAGE_IN_LINE = re.compile(rf"([ \t]*)(?<!\S)({_IMAGE_START}\S*{_FILE_IN_LINE})(?!\S)([ \t]*)")
# A record can join the marker of a picture without words to a label.
_MARKER_IN_LINE = re.compile(rf"(?m)(?:^|(?<=:))([ \t]*)({LINE_PREFIX.strip()})(?:[ \t]*$|([ \t]+)(?={_PICTURE_START.pattern}))")
# The page script finds the lines that _split removes.
LINE_PATTERN = rf"^(?:{review_submissions.PICTURE_MARKER.pattern}|{_IMAGE_LINE.pattern})$"

_PICTURE_MISSING = '<span class="saved-picture-missing">Picture not found</span>'

STYLE = "<style>" + new_item_dialog.PASTE_IMAGE_PREVIEW_STYLE + """
.paste-image-previews,.saved-pictures{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.paste-image-previews[hidden]{display:none}
.paste-image-preview[data-reason]{outline:2px solid var(--error,#ef7372)}
.saved-picture-missing{color:var(--ink-2,inherit)}
:is(.paste-image-preview,.saved-pictures) a{display:block}
:is(.paste-image-preview,.saved-pictures) a img{display:block;height:56px;max-width:120px;object-fit:cover;
 border:1px solid var(--line,#555);border-radius:6px}
.paste-image-status{margin:4px 0;font-size:13px;color:var(--ink-2,inherit)}
.paste-image-status:empty{display:none}
</style>"""

# The List, Review and Images join words that return to a draft.
WORDS_SCRIPT = "// These words stand for a picture without words.\nconst pictureWords=" + json.dumps(LINE_PREFIX.rstrip()) + r""";
// Empty words end an upload. The picture words show an empty box and keep the upload.
function showWords(box,text){
 box.value=text || (document.hasUnresolvedImagePaste?.(box) ? pictureWords : '');
}
const appendWords=(current,returned)=>{
 const parts=[current,returned].filter(Boolean),words=parts.filter(part=>part!==pictureWords);
 return words.length ? words.join('\n\n') : parts[0] ?? '';
};
"""

_SCRIPT = r"""<script>(() => {
__SAVE_FAULT__if (window.pasteImageReady) return;
window.pasteImageReady = true;
const {path: PATH, prefix: PREFIX, imageBytes: LIMIT, imageSide: SIDE, imagePixels: PIXELS, types: TYPES} = __SETTINGS__;
const NAME = /\/([0-9a-f]{20}\.(?:png|jpeg|gif|webp))$/;
const BOX = 'textarea[__ATTRIBUTE__]';
const parts = new WeakMap();
const shown = new Set();
// The record of each draft that has a picture to save. Its key is the draft, so the picture stays when a new box replaces the old one.
// A box without a draft key is its own key.
const unsavedParts = new Map();
const draftKey = box => box.getAttribute('__ATTRIBUTE__') || box;
// The box keeps its image paths here, out of the words that it shows (List 2553).
// Its value is the shown words and one image line for each path, so the page code reads and writes both.
const images = new WeakMap();
const pictureOnly = PREFIX.trimEnd();
// Keep the submitted value until the form compares it with the draft or the user edits the box.
const sentPictureOnly = new WeakSet();
const marked = box => box instanceof HTMLTextAreaElement && box.hasAttribute('__ATTRIBUTE__');
const nativeValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value');
function imageLine(line) {
 return line.startsWith(PREFIX) && NAME.test(line.slice(PREFIX.length).trim());
}
function withImages(words, paths) {
 if (!paths.length) return words;
 const text = words.replace(/\n+$/, '');
 return (text && text + '\n') + paths.map(path => PREFIX + path).join('\n') + '\n';
}
function storeValue(box, text) {
 const lines = String(text).split('\n'), paths = lines.filter(imageLine).map(line => line.slice(PREFIX.length).trim());
 images.set(box, paths);
 // The image lines end the value, so the words lose the line break before them.
 const words = lines.filter(line => !imageLine(line)).join('\n');
 const shown = paths.length ? words.replace(/\n+$/, '') : words === pictureOnly ? '' : words;
 // A write moves the caret, so line breaks at the end that the value cannot carry stay in the box.
 if (!paths.length || nativeValue.get.call(box).replace(/\n+$/, '') !== shown) nativeValue.set.call(box, shown);
}
Object.defineProperty(HTMLTextAreaElement.prototype, 'value', {
 configurable: true, enumerable: nativeValue.enumerable,
 get() {
  if (!marked(this)) return nativeValue.get.call(this);
  takeUpload(this);
  const words = nativeValue.get.call(this);
  const value = withImages(words, images.get(this) || []);
  if (!value.trim() && (sentPictureOnly.has(this) || unsavedParts.get(draftKey(this))?.previews.querySelector('[data-upload]')))
   return pictureOnly;
  return value;
 },
 set(text) {
  if (!marked(this)) { nativeValue.set.call(this, text); return; }
  sentPictureOnly.delete(this);
  if (text === '') {
   for (const tile of unsaved(parts.get(this))) uploads.get(tile).discard();
  }
  storeValue(this, text);
  preview(this);
  // Empty words from a new box do not stop the upload, so the box takes it after the write.
  takeUpload(this);
 },
});
const uploads = new WeakMap();
function unsaved(found) {
 if (!found) return [];
 return [...found.previews.querySelectorAll('[data-upload]'), ...found.errors.children].filter(tile => uploads.has(tile));
}
// Each box of a draft gives the pictures of the draft, also if a different box shows them.
// A verdict on a closed change has no box and no pictures.
const draftPictures = box => box ? unsaved(unsavedParts.get(draftKey(box))) : [];
// A refused file without a box on the page has no draft and no upload, so it does not hold the page.
document.hasUnresolvedImagePaste = box => box ? draftPictures(box).length > 0 :
 [...unsavedParts.values()].some(found => found.box.isConnected || found.previews.querySelector('[data-upload]'));
// The words of one draft go to the box of a different draft, so its unsaved pictures go there too.
document.movePastedPictures = (key, box) => {
 const pictures = unsaved(unsavedParts.get(key)).map(tile => uploads.get(tile).take());
 if (pictures.length) addPreviews(box, pictures);
};
// The selection holds the files, so an upload that ends before the send does not lose one.
window.selectPastedPictures = box => {
 const selected = draftPictures(box).map(tile => uploads.get(tile));
 if (!selected.length) return;
 return () => {
  const onlyPicture = !nativeValue.get.call(box).trim() && box.value.startsWith(pictureOnly);
  const pictures = selected.map(upload => upload.take()).filter(Boolean);
  if (onlyPicture && !images.get(box)?.length) sentPictureOnly.add(box);
  if (!pictures.length) return;
  const restore = () => {
   sentPictureOnly.delete(box);
   addPreviews(box, pictures);
  };
  return {rows: saveOutbox.describe(pictures, LIMIT), pictures, restore};
 };
};
window.stagePastedPictures = (id, selection) => {
 const batch = selection?.();
 if (batch) saveOutbox.stage(id, batch.rows, batch.pictures, batch.restore);
};
// Review and Images submit one feedback field synchronously.
window.takePastedPictures = body => {
 const event = window.event;
 if (event?.type !== 'submit') return;
 const box = event.target.elements?.feedback;
 if (marked(box) && new URLSearchParams(body).get('feedback') === box.value)
  return window.selectPastedPictures(box)?.();
};
// A form read takes the box value with its image lines.
document.addEventListener('formdata', event => {
 for (const box of event.target.querySelectorAll('textarea[__ATTRIBUTE__][name]'))
  if (!box.disabled && box.value !== nativeValue.get.call(box)) event.formData.set(box.name, box.value);
}, true);
// A box that the server drew with image lines shows only its words.
function adopt(root) {
 for (const box of root.querySelectorAll?.('textarea[__ATTRIBUTE__]') || [])
  if (!images.has(box)) { storeValue(box, nativeValue.get.call(box)); preview(box); }
}
new MutationObserver(records => {
 for (const record of records) {
  for (const node of record.addedNodes) {
   if (marked(node) && node.parentNode) adopt(node.parentNode); else if (node.nodeType === 1) adopt(node);
  }
 }
 for (const [key, found] of unsavedParts) {
  // No new box can take the pictures of a box without a draft key.
  if (key === found.box && !key.isConnected) for (const tile of unsaved(found)) uploads.get(tile).discard();
  else {
   offerUpload(found);
   if (found.box.isConnected) found.previews.dispatchEvent(new Event('box-on-page'));
  }
 }
}).observe(document, {childList: true, subtree: true});
adopt(document);
// Give the pictures that are not saved to a new box of the same draft. The box that has them keeps them while it is on the page.
function takeUpload(box) {
 const found = unsavedParts.get(draftKey(box));
 if (!found || found.box.isConnected || !box.isConnected || box.readOnly || box.disabled) return;
 moveParts(found, box);
}
function offerUpload(found) {
 if (!found.box.isConnected) for (const box of document.querySelectorAll(BOX)) if (draftKey(box) === draftKey(found.box)) takeUpload(box);
}
function moveParts(found, box) {
 if (found.box === box) return;
 const own = parts.get(box);
 for (const node of [own?.previews, own?.status, own?.errors]) node?.remove();
 parts.delete(found.box);
 unsavedParts.delete(draftKey(found.box));
 unsavedParts.set(draftKey(box), found);
 found.box = box;
 found.names = null;
 parts.set(box, found);
 box.after(found.previews, found.status, found.errors);
 preview(box);
}
function partsOf(box) {
 let found = parts.get(box);
 if (found) {
  if (found.previews.parentNode !== box.parentNode) box.after(found.previews, found.status, found.errors);
  return found;
 }
 const previews = document.createElement('div');
 previews.className = 'paste-image-previews';
 previews.dataset.pasteImagePreviews = '';
 previews.hidden = true;
 const status = document.createElement('p');
 status.className = 'paste-image-status';
 status.setAttribute('role', 'status');
 const errors = document.createElement('div');
 errors.className = 'paste-image-errors';
 box.after(previews, status, errors);
 found = {box, previews, status, errors, names: ''};
 parts.set(box, found);
 return found;
}
// A cloned form has only copies of the pictures. Draw its saved pictures again.
document.restorePastedImagePreviews = root => {
 root.querySelectorAll('.paste-image-previews,.paste-image-status,.paste-image-errors').forEach(node => node.remove());
 for (const box of root.querySelectorAll(BOX)) preview(box);
};
function pastedNames(box) {
 return (images.get(box) || []).map(path => NAME.exec(path)?.[1]).filter(Boolean);
}
function preview(box) {
 const names = pastedNames(box);
 if (!names.length && !parts.has(box)) return;
 const found = partsOf(box), key = (box.readOnly || box.disabled) + ':' + names.join(',');
 if (found.names === key) return;
 found.names = key;
 const local = [...found.previews.querySelectorAll('[data-upload]')];
 found.previews.replaceChildren(...names.map(name => {
  const url = PATH + '?name=' + encodeURIComponent(name);
  const tile = imageTile(url, () => deleteImage(box, name), box.readOnly || box.disabled);
  tile.dataset.pasteImageName = name;
  return tile;
 }), ...local);
 found.previews.hidden = !found.previews.childElementCount;
 if (names.length) shown.add(box); else shown.delete(box);
}
function imageTile(url, discard, readOnly = false) {
 const preview = document.createElement('span');
 preview.className = 'paste-image-preview';
 // A click opens the shared image zoom of the page (page_frame.py).
 const link = document.createElement('a');
 link.href = url;
 link.target = '_blank';
 link.rel = 'noopener';
 link.dataset.imageZoom = '';
 link.title = 'Magnify';
 const photo = document.createElement('img');
 photo.src = url;
 photo.alt = 'Pasted image';
 photo.loading = 'lazy';
 link.append(photo);
 preview.append(link);
 if (readOnly) return preview;
 const remove = document.createElement('button');
 remove.type = 'button';
 remove.className = 'paste-image-remove';
 remove.textContent = '×';
 remove.setAttribute('aria-label', 'Delete image');
 remove.title = 'Delete image';
 remove.addEventListener('click', discard);
 preview.append(remove);
 return preview;
}
function setImages(box, paths) {
 images.set(box, paths);
 box.dispatchEvent(new Event('input', {bubbles: true}));
}
function deleteImage(box, name) {
 setImages(box, (images.get(box) || []).filter(path => NAME.exec(path)?.[1] !== name));
 box.focus();
}
function readImage(file) {
 return new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.addEventListener('load', () => resolve(reader.result.split(',', 2)[1]));
  reader.addEventListener('error', () => reject(reader.error));
  reader.readAsDataURL(file);
 });
}
// Return the saved path, or the text that says why there is none. The picture then stays in the box, and Send gives it to the outbox.
async function uploadImage(file, signal, nextTry) {
 let body;
 try { body = JSON.stringify({media_type: file.type, base64_data: await readImage(file)}); }
 catch { return {refusal: 'The picture is not saved, because this device cannot read it. Delete it and paste it again.'}; }
 while (!signal.aborted) {
  let fault = 'no_answer';
  try {
   const response = await fetch(PATH, {method: 'POST', signal, headers: {'Content-Type': 'application/json'}, body});
   if (response.ok) return {path: (await response.json()).path};
   if (response.status < 500)
    return {refusal: 'The picture is not saved yet, because the Studio refused it. It stays here and goes with your words when you press Send.'};
   fault = response.headers.get('__FAULT_HEADER__') || 'other';
  } catch {}
  if (fault === 'no_answer' && navigator.onLine === false) fault = 'no_network';
  if (!signal.aborted) await nextTry(fault);
 }
 return {};
}
// A page can clear a box without an input event after a send, so the previews follow the box while they show.
setInterval(() => { for (const box of shown) box.isConnected ? preview(box) : shown.delete(box); }, 1000);
document.addEventListener('input', event => sentPictureOnly.delete(event.target), true);
document.addEventListener('input', event => {
 const box = event.target.closest?.('textarea[__ATTRIBUTE__]');
 if (box) preview(box);
});
function imageRefusal(file) {
 if (!TYPES.includes(file.type)) return 'Paste PNG, JPEG, GIF or WebP images.';
 if (!file.size || file.size > LIMIT) return `Paste an image of at most ${LIMIT} bytes.`;
 return '';
}
// Upload in the paste order, so the saved lines keep that order.
function addPreviews(box, files) {
 const waiting = unsavedParts.get(draftKey(box));
 if (!waiting && !files.length) return;
 // One box has all the pictures of a draft that are not saved. The box where the user pastes takes them.
 if (waiting && box.isConnected) moveParts(waiting, box);
 const found = waiting ?? partsOf(box);
 unsavedParts.set(draftKey(box), found);
 let before;
 for (const file of files) before = addPreview(found, file, before);
 offerUpload(found);
}
function showUploadStatus({previews, status, errors}) {
 status.textContent = (errors.firstElementChild ?? previews.querySelector('[data-reason]'))?.dataset.reason || '';
}
function addPreview(found, file, before) {
 const {previews, errors} = found;
 const refusal = imageRefusal(file);
 const url = refusal ? '' : URL.createObjectURL(file);
 const tile = refusal ? document.createElement('div') : imageTile(url, discard);
 const controller = new AbortController();
 let path = '';
 function discard(event) {
  if (!uploads.delete(tile)) return;
  controller.abort();
  if (url) URL.revokeObjectURL(url);
  tile.remove();
  previews.hidden = !previews.childElementCount;
  showUploadStatus(found);
  if (!unsaved(found).length) unsavedParts.delete(draftKey(found.box));
  if (event) found.box.dispatchEvent(new Event('input', {bubbles: true}));
 }
 if (refusal) {
  tile.dataset.upload = 'failed';
  tile.dataset.reason = refusal;
  const remove = document.createElement('button');
  remove.type = 'button';
  remove.textContent = 'Delete image';
  remove.addEventListener('click', discard);
  tile.append(file.name, remove);
  errors.append(tile);
  showUploadStatus(found);
 } else {
  tile.dataset.upload = 'pending';
  previews.append(tile);
  previews.hidden = false;
 }
 function take() {
  if (uploads.has(tile)) { discard(); return file; }
  const paths = images.get(found.box) || [];
  if (!path || !paths.includes(path)) return;
  setImages(found.box, paths.filter(other => other !== path));
  return file;
 }
 function showFailure(reason) {
  tile.dataset.reason = reason;
  showUploadStatus(found);
 }
 // Without a box on the page, the next try waits for the same box or a new box.
 async function nextTry(fault) {
  showFailure(notSavedText('picture', fault, false));
  await new Promise(resolve => setTimeout(resolve, 5000));
  if (!found.box.isConnected) await new Promise(resolve => previews.addEventListener('box-on-page', resolve, {once: true}));
 }
 async function save() {
  await before;
  const saved = await uploadImage(file, controller.signal, nextTry);
  if (!uploads.has(tile)) return;
  if (!saved.path) {
   showFailure(saved.refusal);
   return;
  }
  path = saved.path;
  // The draft can change while no box is on the page, so the old form reads it first.
  if (!found.box.isConnected) found.box.dispatchEvent(new Event('read-draft'));
  discard();
  setImages(found.box, [...(images.get(found.box) || []), path]);
 }
 uploads.set(tile, {discard, take});
 return refusal ? before : save();
}
function attach(box, files) {
 addPreviews(box, files);
 if (files.length) box.dispatchEvent(new Event('input', {bubbles: true}));
}
// The crop tool (page_frame.py) adds its picture as a pasted picture. An empty list moves the unsaved pictures to the box.
document.pastedPictures = {add: attach, bytes: LIMIT, side: SIDE, pixels: PIXELS};
document.addEventListener('paste', event => {
 const box = event.target.closest?.(BOX);
 if (!box || box.disabled || box.readOnly) return;
 const files = [...(event.clipboardData?.files || [])].filter(file => file.type.startsWith('image/'));
 if (!files.length) return;
 event.preventDefault();
 attach(box, files);
});
})();</script>"""


def render_words(words: str, render_text: Callable[[str], str]) -> str:
    """Show saved words with a preview below them in place of each pasted image line. Keep code blocks as written."""
    text, names, waits = _split(words)
    pictures = "".join(map(_picture_html, names)) or ("Picture" if waits else "")
    shown = render_text(text) if text.strip() or not pictures else ""
    return shown + (f'<span class="saved-pictures">{pictures}</span>' if pictures else "")


def render_joined_words(words: str, render_text: Callable[[str], str]) -> str:
    """Show words that a record saved on one line or after a label, such as a log line."""
    return render_words(_on_own_lines(words), render_text)


def without_images(words: str) -> str:
    """Return the words without their pasted image lines."""
    return _split(_on_own_lines(words))[0]


def _on_own_lines(words: str) -> str:
    """Put each image and each marker of a joined text on its own line."""
    for pattern in (_IMAGE_IN_LINE, _MARKER_IN_LINE):
        in_code = _code_places(words)

        def own_line(found: re.Match[str], in_code: Callable[[int], bool] = in_code) -> str:
            if in_code(found.start(2)):
                return found[0]
            return ("\n" if found[1] else "") + found[2] + ("\n" if found[3] else "")

        words = pattern.sub(own_line, words)
    return words


def _split(words: str) -> tuple[str, list[str], bool]:
    """Return the text, the name of each picture, and if a picture has no line yet."""
    if LINE_PREFIX.strip() not in words and _FOLDER not in words:
        return words, [], False
    in_code = _code_places(words)
    kept: list[str] = []
    names: list[str] = []
    marked = noted = after_image = False
    position = 0
    for line in words.split("\n"):
        start, position = position, position + len(line) + 1
        if not in_code(start):
            image = _IMAGE_LINE.fullmatch(line)
            if image is not None:
                names.append(image[1])
            marker = review_submissions.PICTURE_MARKER.fullmatch(line) is not None
            if image is not None or marker:
                marked = marked or marker
                after_image = True
                continue
            noted = noted or _PICTURE_START.match(line) is not None
        # An image line between two blank lines leaves one blank line.
        if after_image and not line.strip() and kept and not kept[-1].strip():
            continue
        after_image = False
        kept.append(line)
    if not names and not marked:
        return words, [], False
    return "\n".join(kept).strip("\r\n"), names, marked and not names and not noted


def _code_places(words: str) -> Callable[[int], bool]:
    """Tell if a position is in a code block."""
    blocks = [block.span() for block in page_frame.CODE_BLOCK.finditer(words)]
    return lambda position: any(start <= position < end for start, end in blocks)


def _picture_html(name: str) -> str:
    if review_submissions.pasted_image_file(name) is None:
        return _PICTURE_MISSING
    url = f"{PATH}?name={name}"
    return (f'<a href="{url}" target="_blank" rel="noopener" data-image-zoom title="Magnify">'
            + f'<img src="{url}" alt="Pasted image" loading="lazy"></a>')


def assets(config: conf.ConfigRead | None = None) -> str:
    """Return the style and the shared paste script for a console page."""
    limits = new_item_dialog.read_new_item_limits(config)
    settings = {"path": PATH, "prefix": LINE_PREFIX, "imageBytes": limits.image_bytes,
                "imageSide": review_submissions.PICTURE_SIDE_PIXELS, "imagePixels": review_submissions.PICTURE_AREA_PIXELS,
                "types": list(new_item_dialog.IMAGE_FORMATS)}
    script = (_SCRIPT.replace("__SETTINGS__", json.dumps(settings)).replace("__ATTRIBUTE__", ATTRIBUTE)
              .replace("__FAULT_HEADER__", save_fault.HEADER).replace("__SAVE_FAULT__", save_fault.SCRIPT))
    return STYLE + script


def with_assets(content: bytes, config: conf.ConfigRead | None = None) -> bytes:
    """Add the paste style and script to one served console document."""
    if b"window.pasteImageReady" in content or b"</head>" not in content:
        return content
    return content.replace(b"</head>", assets(config).encode() + b"</head>", 1)
