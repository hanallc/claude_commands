"""Paste an image into a console words box. The box gets one "Image: <path>" line, so the image goes with the words."""
from __future__ import annotations

import json

from scripts.review_links import new_item_dialog

PATH = "/console/pasted-image"
ATTRIBUTE = "data-paste-image"
LINE_PREFIX = "Image: "

STYLE = "<style>" + new_item_dialog.PASTE_IMAGE_PREVIEW_STYLE + """
.paste-image-previews{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.paste-image-previews[hidden]{display:none}
.paste-image-preview a{display:block}
.paste-image-preview a img{display:block;height:56px;max-width:120px;object-fit:cover;
 border:1px solid var(--line,#555);border-radius:6px}
.paste-image-status{margin:4px 0;font-size:13px;color:var(--ink-2,inherit)}
.paste-image-status:empty{display:none}
</style>"""

_SCRIPT = r"""<script>(() => {
if (window.pasteImageReady) return;
window.pasteImageReady = true;
const {path: PATH, prefix: PREFIX, imageBytes: LIMIT, types: TYPES} = __SETTINGS__;
const NAME = /\/([0-9a-f]{20}\.(?:png|jpeg|gif|webp))$/;
const parts = new WeakMap();
const shown = new Set();
function partsOf(box) {
 let found = parts.get(box);
 if (found?.previews.isConnected) return found;
 const previews = document.createElement('div');
 previews.className = 'paste-image-previews';
 previews.dataset.pasteImagePreviews = '';
 previews.hidden = true;
 const status = document.createElement('p');
 status.className = 'paste-image-status';
 status.setAttribute('role', 'status');
 box.after(previews, status);
 found = {previews, status, names: ''};
 parts.set(box, found);
 return found;
}
function pastedNames(box) {
 return box.value.split('\n').filter(line => line.startsWith(PREFIX))
  .map(line => NAME.exec(line.slice(PREFIX.length).trim())?.[1]).filter(Boolean);
}
function preview(box) {
 const names = pastedNames(box);
 if (!names.length && !parts.has(box)) return;
 const found = partsOf(box), key = names.join(',');
 if (found.names === key) return;
 found.names = key;
 found.previews.replaceChildren(...names.map(name => {
  const url = PATH + '?name=' + encodeURIComponent(name);
  const preview = document.createElement('span');
  preview.className = 'paste-image-preview';
  preview.dataset.pasteImageName = name;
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
  const remove = document.createElement('button');
  remove.type = 'button';
  remove.className = 'paste-image-remove';
  remove.textContent = '×';
  remove.setAttribute('aria-label', 'Delete image');
  remove.title = 'Delete image';
  remove.addEventListener('click', () => deleteImage(box, name));
  preview.append(link, remove);
  return preview;
 }));
 found.previews.hidden = !names.length;
 if (names.length) shown.add(box); else shown.delete(box);
}
function deleteImage(box, name) {
 const kept = box.value.split('\n').filter(line =>
  !(line.startsWith(PREFIX) && NAME.exec(line.slice(PREFIX.length).trim())?.[1] === name));
 box.value = kept.join('\n');
 box.dispatchEvent(new Event('input', {bubbles: true}));
 box.focus();
}
// A page can clear a box without an input event after a send, so the previews follow the box while they show.
setInterval(() => { for (const box of shown) box.isConnected ? preview(box) : shown.delete(box); }, 1000);
function insert(box, text) {
 const start = box.selectionStart ?? box.value.length, end = box.selectionEnd ?? start;
 const before = box.value.slice(0, start), after = box.value.slice(end);
 const lead = before && !before.endsWith('\n') ? '\n' : '', tail = after.startsWith('\n') ? '' : '\n';
 box.setRangeText(lead + text + tail, start, end, 'end');
 box.dispatchEvent(new Event('input', {bubbles: true}));
}
function readImage(file) {
 return new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.addEventListener('load', () => resolve(reader.result.split(',', 2)[1]));
  reader.addEventListener('error', () => reject(new Error('Could not read the pasted image.')));
  reader.readAsDataURL(file);
 });
}
function acceptsImage(box) {
 return box instanceof HTMLTextAreaElement && box.matches('[__ATTRIBUTE__]') &&
  !box.matches(':disabled,[readonly]');
}
async function attachImages(target, files, append = false) {
 const box = target();
 if (!acceptsImage(box)) return false;
 const {status} = partsOf(box);
 if (files.some(file => !TYPES.includes(file.type))) { status.textContent = 'Paste PNG, JPEG, GIF or WebP images.'; return false; }
 if (files.some(file => !file.size || file.size > LIMIT)) {
  status.textContent = `Paste an image of at most ${LIMIT} bytes.`;
  return false;
 }
 status.textContent = 'Saving the image…';
 try {
  for (const file of files) {
   const response = await fetch(PATH, {method: 'POST', headers: {'Content-Type': 'application/json'},
                                        body: JSON.stringify({media_type: file.type, base64_data: await readImage(file)})});
   const reply = await response.json().catch(() => null);
   if (!response.ok || typeof reply?.path !== 'string') throw new Error(reply?.error || 'The image was not saved.');
   const current = target();
   if (!acceptsImage(current)) throw new Error('The feedback box is unavailable.');
   if (append) current.setSelectionRange(current.value.length, current.value.length);
   insert(current, PREFIX + reply.path);
  }
  status.textContent = '';
  return true;
 } catch (error) {
  status.textContent = error.message;
  return false;
 } finally {
  preview(box);
 }
}
window.pasteImage = {accepts: acceptsImage, attach: attachImages, preview,
 status: box => parts.get(box)?.status.textContent || ''};
document.addEventListener('input', event => {
 const box = event.target.closest?.('textarea[__ATTRIBUTE__]');
 if (box) preview(box);
});
document.addEventListener('paste', event => {
 const box = event.target.closest?.('textarea[__ATTRIBUTE__]');
 if (!acceptsImage(box)) return;
 const files = [...(event.clipboardData?.files || [])].filter(file => file.type.startsWith('image/'));
 if (!files.length) return;
 event.preventDefault();
 void attachImages(() => box, files);
});
})();</script>"""


def assets() -> str:
    """Return the style and the shared paste script for a console page."""
    limits = new_item_dialog.read_new_item_limits()
    settings = {"path": PATH, "prefix": LINE_PREFIX, "imageBytes": limits.image_bytes,
                "types": list(new_item_dialog.IMAGE_FORMATS)}
    script = _SCRIPT.replace("__SETTINGS__", json.dumps(settings)).replace("__ATTRIBUTE__", ATTRIBUTE)
    return STYLE + script


def with_assets(content: bytes) -> bytes:
    """Add the paste style and script to one served console document."""
    if b"window.pasteImageReady" in content or b"</head>" not in content:
        return content
    return content.replace(b"</head>", assets().encode() + b"</head>", 1)
